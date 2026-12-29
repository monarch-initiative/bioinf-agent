"""
data_pins — is the data a production run binds the data the pipeline was built with?

`check_bound_inputs(anchors, inputs)` compares what a run BINDS ({param: path}) with
what the pipeline was BUILT with (`PipelineRecord.inputs`, one {param, path, kind,
sha256, size_bytes} per parameter). Pinned here:

  * DIRECTION. Bound input → anchor, never the reverse: a file the pipeline was built
    with that this run does not bind is not a divergence.
  * "Nothing pins this" (unanchored) and "this is the wrong artifact" (diverged) are
    different facts and never collapse into one another.
  * CONSERVATISM. A divergence needs a recorded anchor AND a real observation that
    differ; when the content cannot be compared the verdict is `unverified`, never a
    quiet pass.
  * LOCUS. On the cluster nothing is hashed: content compares only through the
    `<path>.source.sha256` sidecar, a cluster that could not be asked is not a
    missing file, and a path nothing is at there is not called a changed artifact.
  * ONE PATH, TWO PARAMETERS. A FASTA and the index whose prefix it is are each
    compared as what they were built as, here and on the cluster.
"""
from __future__ import annotations

import hashlib

from agent.skills import data_pins as dp


def _anchor(path, *, sha256=None, size_bytes=None, kind="file", param="ref") -> list[dict]:
    return [{"param": param, "path": str(path), "kind": kind, "sha256": sha256, "size_bytes": size_bytes}]


# ---------------------------------------------------------------------------
# The direction — bound input → anchor, never the reverse.
# ---------------------------------------------------------------------------

def test_a_built_with_file_this_run_does_not_bind_is_not_a_divergence(tmp_path):
    used = tmp_path / "used.gtf"
    used.write_text("x")
    anchors = (_anchor(used, sha256=hashlib.sha256(b"x").hexdigest(), size_bytes=1, param="gtf")
               + _anchor("/refs/never_bound.gtf", sha256="f" * 64, size_bytes=9, param="other"))
    r = dp.check_bound_inputs(anchors, {"gtf": str(used)})
    assert r["status"] == dp.VERIFIED, r
    assert r["counts"][dp.DIVERGED] == 0


def test_an_input_the_pipeline_was_not_built_with_is_unanchored_not_diverged(tmp_path):
    p = tmp_path / "mystery.bam"
    p.write_bytes(b"BAM")
    r = dp.check_bound_inputs([], {"in": str(p)})
    assert r["findings"][0]["verdict"] == dp.UNANCHORED
    assert r["status"] == dp.UNVERIFIED


# ---------------------------------------------------------------------------
# Content — the actual rebind.
# ---------------------------------------------------------------------------

def test_swapping_the_bytes_under_a_pinned_path_is_caught(tmp_path):
    """Same path, different artifact."""
    p = tmp_path / "genome.fa"
    p.write_text(">v44\n")
    built = hashlib.sha256(b">v44\n").hexdigest()
    anchors = _anchor(p, sha256=built, size_bytes=5)
    assert dp.check_bound_inputs(anchors, {"ref": str(p)})["status"] == dp.VERIFIED

    p.write_text(">v39\n")                       # the rebind
    r = dp.check_bound_inputs(anchors, {"ref": str(p)})
    assert r["status"] == dp.DIVERGED
    assert "different artifact" in r["findings"][0]["reason"]
    assert r["findings"][0]["observed_sha256"] != built


def test_a_pinned_path_that_vanished_is_a_divergence(tmp_path):
    gone = tmp_path / "gone.fa"
    r = dp.check_bound_inputs(_anchor(gone, sha256="a" * 64, size_bytes=3), {"ref": str(gone)})
    assert r["status"] == dp.DIVERGED
    assert "not on disk" in r["findings"][0]["reason"]


def test_an_anchor_with_no_recorded_hash_is_compared_by_size_and_never_rounded_up(tmp_path):
    """A file anchored by size alone (above the hash cap): an agreeing size is
    `unverified` with the bytes stated as not compared, a different size diverges."""
    p = tmp_path / "x.txt"
    p.write_text("hi")
    same = dp.check_bound_inputs(_anchor(p, size_bytes=2), {"x": str(p)})
    assert same["findings"][0]["verdict"] == dp.UNVERIFIED
    assert "bytes were not compared" in same["findings"][0]["reason"]
    assert same["status"] == dp.UNVERIFIED

    moved = dp.check_bound_inputs(_anchor(p, size_bytes=999), {"x": str(p)})
    assert moved["status"] == dp.DIVERGED
    assert "size changed" in moved["findings"][0]["reason"]


# ---------------------------------------------------------------------------
# One path, two parameters — a FASTA, and the index built beside it.
# ---------------------------------------------------------------------------

def _fasta_and_its_index(fa) -> tuple[list[dict], list[dict]]:
    as_file = _anchor(fa, sha256=hashlib.sha256(fa.read_bytes()).hexdigest(), size_bytes=fa.stat().st_size,
                      param="genome")
    return as_file, _anchor(fa, kind="prefix", param="index")


def test_a_file_and_the_index_whose_prefix_it_is_are_each_compared_as_built(tmp_path):
    """bwa's index sits beside the FASTA under the FASTA's own path, so one parameter
    names that path as a file and another as a prefix. The file is compared by content
    and the index as a family, whichever of the two the record lists first."""
    fa = tmp_path / "g.fa"
    fa.write_text(">1\nACGT\n")
    (tmp_path / "g.fa.bwt").write_text("i")
    as_file, as_family = _fasta_and_its_index(fa)
    bound = {"genome": str(fa), "index": str(fa)}
    for anchors in (as_file + as_family, as_family + as_file):
        r = dp.check_bound_inputs(anchors, bound)
        by_slot = {f["slot"]: f for f in r["findings"]}
        assert (by_slot["genome"]["verdict"], by_slot["genome"]["built_as"]) == (dp.MATCH, "genome"), by_slot
        assert (by_slot["index"]["verdict"], by_slot["index"]["built_as"]) == (dp.UNVERIFIED, "index"), by_slot
        assert "family" in by_slot["index"]["reason"] and "family" not in by_slot["genome"]["reason"]

    fa.write_text(">1\nTTTT\n")                 # another genome under the same name
    for anchors in (as_file + as_family, as_family + as_file):
        r = dp.check_bound_inputs(anchors, bound)
        assert r["status"] == dp.DIVERGED, r
        assert {f["slot"]: f["verdict"] for f in r["findings"]} == {"genome": dp.DIVERGED, "index": dp.UNVERIFIED}


def test_a_path_bound_under_another_parameters_name_is_compared_with_what_was_built_there(tmp_path):
    p = tmp_path / "g.fa"
    p.write_text(">1\nACGT\n")
    as_file, _ = _fasta_and_its_index(p)
    r = dp.check_bound_inputs(as_file, {"reference": str(p)})
    assert (r["findings"][0]["verdict"], r["findings"][0]["built_as"]) == (dp.MATCH, "genome"), r


def test_on_the_cluster_a_file_that_is_also_an_indexs_prefix_is_read_as_the_file(monkeypatch):
    """The launch asks the cluster for the file's own sidecar hash, and does not settle
    for "some file of that family is there"."""
    from pipeline_fixtures import probe_description, record_of

    from agent.skills import run_production as rp
    from agent.skills.pipeline_record import BoundInput
    fa = "/work/refs/g.fa"
    rec = record_of(probe_description(
        {"sim": {"run": "tool sim {genome} > {sample}.fq", "out": {"fq": "{sample}.fq"}},
         "map": {"run": "tool map {index} {sim.fq} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
        params={"genome": {"file": fa}, "index": {"prefix": fa}}),
        inputs=[BoundInput(param="index", path=fa, kind="prefix", sha256=None, size_bytes=None),
                BoundInput(param="genome", path=fa, kind="file", sha256="a" * 64, size_bytes=10)])
    asked = {"files": [], "families": []}

    def observe(env, paths, *, timeout):
        asked["files"] += paths
        return {p: {"exists": True, "sha256": "a" * 64, "is_dir": False, "size_bytes": 10} for p in paths}

    def families(env, prefixes, *, timeout):
        asked["families"] += prefixes
        return {"ok": True, "missing": []}

    monkeypatch.setattr(rp, "_observe_cluster", observe)
    monkeypatch.setattr(rp, "_remote_prefixes_exist", families)
    r = rp._reference_check(rec, {"genome": fa, "index": fa}, locus="cluster", env={}, timeout=5)
    assert asked == {"files": [fa], "families": []}, asked
    by_slot = {f["slot"]: f for f in r["findings"]}
    assert (by_slot["genome"]["verdict"], by_slot["genome"]["built_as"]) == (dp.MATCH, "genome"), by_slot
    assert (by_slot["index"]["verdict"], by_slot["index"]["built_as"]) == (dp.UNVERIFIED, "index"), by_slot
    assert r["counts"] == {dp.MATCH: 1, dp.DIVERGED: 0, dp.UNANCHORED: 0, dp.UNVERIFIED: 1}

    monkeypatch.setattr(rp, "_observe_cluster", lambda env, paths, *, timeout: {
        p: {"exists": True, "sha256": "b" * 64, "is_dir": False, "size_bytes": 10} for p in paths})
    changed = rp._reference_check(rec, {"genome": fa, "index": fa}, locus="cluster", env={}, timeout=5)
    assert changed["status"] == dp.DIVERGED, changed


def test_on_the_cluster_an_index_named_only_by_its_prefix_is_looked_for_as_a_family(monkeypatch):
    from pipeline_fixtures import probe_description, record_of

    from agent.skills import run_production as rp
    from agent.skills.pipeline_record import BoundInput
    prefix = "/work/refs/idx/g"
    rec = record_of(probe_description(
        {"map": {"run": "tool map {index} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
        params={"index": {"prefix": prefix}}),
        inputs=[BoundInput(param="index", path=prefix, kind="prefix", sha256=None, size_bytes=None)])
    asked = {"files": [], "families": []}
    there = {"missing": []}

    def observe(env, paths, *, timeout):
        asked["files"] += paths
        return {p: {"exists": False, "sha256": ""} for p in paths}

    def families(env, prefixes, *, timeout):
        asked["families"] += prefixes
        return {"ok": not there["missing"], "missing": there["missing"]}

    monkeypatch.setattr(rp, "_observe_cluster", observe)
    monkeypatch.setattr(rp, "_remote_prefixes_exist", families)
    (found,) = rp._reference_check(rec, {"index": prefix}, locus="cluster", env={}, timeout=5)["findings"]
    assert asked == {"files": [], "families": [prefix]}, asked
    assert (found["exists"], found["verdict"]) == (True, dp.UNVERIFIED), found
    there["missing"] = [prefix]
    (gone,) = rp._reference_check(rec, {"index": prefix}, locus="cluster", env={}, timeout=5)["findings"]
    assert gone["exists"] is False and "nothing is at this path on the cluster" in gone["reason"], gone


# ---------------------------------------------------------------------------
# Locus — on the cluster, content compares only through the sidecar.
# ---------------------------------------------------------------------------

def test_the_cluster_sidecar_makes_the_remote_check_more_than_existence():
    """The `<path>.source.sha256` sidecar is a `head -n1`, so content IS comparable
    at the cluster locus without ever hashing a reference on a head node."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)
    kw = dict(locus="cluster", remote_presence={"/work/g.fa": True})
    assert dp.check_bound_inputs(anchors, {"r": "/work/g.fa"},
                                 remote_sha256={"/work/g.fa": "a" * 64}, **kw)["status"] == dp.VERIFIED
    assert dp.check_bound_inputs(anchors, {"r": "/work/g.fa"},
                                 remote_sha256={"/work/g.fa": "b" * 64}, **kw)["status"] == dp.DIVERGED
    # no sidecar: say so, don't pass
    r = dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, remote_sha256={}, **kw)
    assert r["status"] == dp.UNVERIFIED and "sidecar" in r["findings"][0]["reason"]


def test_an_unreachable_cluster_is_not_a_missing_file():
    """`exists: None` means the cluster could not be asked; it is never turned into a
    finding about the file."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)
    r = dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, locus="cluster",
                              remote_presence={"/work/g.fa": None})
    assert r["status"] == dp.UNVERIFIED
    assert r["counts"][dp.DIVERGED] == 0
    assert r["findings"][0]["exists"] is None


def test_a_built_with_path_with_nothing_at_it_on_the_cluster_is_unverified_and_says_so():
    """The anchor is a fact about the machine that built the pipeline. Nothing at that
    path on the cluster is not a changed artifact: the comparison says it could not
    compare and why, and the launch's own path check is what refuses a missing input."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)
    r = dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, locus="cluster",
                              remote_presence={"/work/g.fa": False})
    assert r["status"] == dp.UNVERIFIED and r["counts"][dp.DIVERGED] == 0
    row = r["findings"][0]
    assert row["exists"] is False and "nothing is at this path on the cluster" in row["reason"]
