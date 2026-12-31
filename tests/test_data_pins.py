"""
data_pins — is the data a production run binds the data the pipeline was built with?

`check_bound_inputs(anchors, inputs)` compares what a run BINDS ({param: path}) with
what the pipeline was BUILT with (`PipelineRecord.inputs`, one {param, path, kind,
sha256, size_bytes, listing} per parameter). Pinned here:

  * DIRECTION. Bound input → anchor, never the reverse: a file the pipeline was built
    with that this run does not bind is not a divergence.
  * "Nothing pins this" (unanchored) and "this is the wrong artifact" (diverged) are
    different facts and never collapse into one another.
  * CONSERVATISM. A divergence needs a recorded anchor AND a real observation that
    differ; when nothing can be compared the verdict is `unverified`, never a quiet
    pass.
  * NO ROUNDING UP. An anchor with no content hash (a file above the hash cap, a
    directory, a family of files) is compared by what it does hold, sizes and names:
    unchanged is `same_size`, never `match`; changed is `diverged`.
  * LOCUS. On the cluster nothing is hashed: content compares only through the
    `<path>.source.sha256` sidecar, a cluster that could not be asked is not a
    missing file, and a path nothing is at there is not called a changed artifact.
  * ONE PATH, TWO PARAMETERS. A FASTA and the index whose prefix it is are each
    compared as what they were built as, here and on the cluster.
  * ONE LISTING. A family's or a directory's files are listed the same way here and
    by the command the cluster runs (`listing_for_path`, `_remote_listings`).
"""
from __future__ import annotations

import hashlib
import os
import subprocess

import pytest

from agent.models.core_data import LISTING_MAX_FILES, listing_for_path, listing_of
from agent.skills import data_pins as dp


def _anchor(path, *, sha256=None, size_bytes=None, kind="file", param="ref", listing=None) -> list[dict]:
    return [{"param": param, "path": str(path), "kind": kind, "sha256": sha256, "size_bytes": size_bytes,
             "listing": listing.model_dump() if listing is not None else None}]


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
    assert r["status"] == dp.UNANCHORED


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
    `same_size` with the bytes stated as not read, never a match; a different size
    diverges."""
    p = tmp_path / "x.txt"
    p.write_text("hi")
    same = dp.check_bound_inputs(_anchor(p, size_bytes=2), {"x": str(p)})
    assert same["findings"][0]["verdict"] == dp.SAME_SIZE
    assert "the bytes were not read" in same["findings"][0]["reason"]
    assert same["status"] == dp.SAME_SIZE and same["counts"][dp.MATCH] == 0
    assert dp.summarize(same) == "0 matched, 1 unchanged by size (bytes not read)"

    moved = dp.check_bound_inputs(_anchor(p, size_bytes=999), {"x": str(p)})
    assert moved["status"] == dp.DIVERGED
    assert "size changed" in moved["findings"][0]["reason"]


def test_one_roll_up_and_it_never_rounds_up():
    def status(*verdicts):
        return dp.status_of([{"verdict": v} for v in verdicts])[0]
    assert status() == dp.NOT_ATTEMPTED
    assert status(dp.MATCH, dp.MATCH) == dp.VERIFIED
    assert status(dp.MATCH, dp.SAME_SIZE) == dp.SAME_SIZE
    assert status(dp.MATCH, dp.SAME_SIZE, dp.UNANCHORED) == dp.UNANCHORED
    assert status(dp.MATCH, dp.SAME_SIZE, dp.UNANCHORED, dp.UNVERIFIED) == dp.UNVERIFIED
    assert status(dp.MATCH, dp.SAME_SIZE, dp.UNANCHORED, dp.UNVERIFIED, dp.DIVERGED) == dp.DIVERGED


# ---------------------------------------------------------------------------
# A directory, and a family of files — compared by every file's name and size.
# ---------------------------------------------------------------------------

def test_a_directory_is_compared_by_its_files_names_and_sizes(tmp_path):
    d = tmp_path / "cache"
    (d / "sub").mkdir(parents=True)
    (d / "a.tbl").write_text("aaaa")
    (d / "sub" / "b.tbl").write_text("bb")
    anchors = _anchor(d, kind="directory", listing=listing_for_path(d))
    same = dp.check_bound_inputs(anchors, {"cache": str(d)})
    assert (same["status"], same["findings"][0]["verdict"]) == (dp.SAME_SIZE, dp.SAME_SIZE), same
    assert same["findings"][0]["reason"] == ("the same 2 file(s) by name and size as at the build (6 bytes); "
                                             "their bytes were not read")

    (d / "sub" / "b.tbl").write_text("b")                       # cut short
    cut = dp.check_bound_inputs(anchors, {"cache": str(d)})["findings"][0]
    assert cut["verdict"] == dp.DIVERGED and cut["reason"] == (
        "its files changed since the build: 2 file(s), 6 bytes then; 2 file(s), 5 bytes now"), cut

    (d / "sub" / "b.tbl").write_text("bb")
    (d / "sub" / "b.tbl").rename(d / "sub" / "c.tbl")           # the same sizes under another name
    renamed = dp.check_bound_inputs(anchors, {"cache": str(d)})["findings"][0]
    assert renamed["verdict"] == dp.DIVERGED and "a file was renamed" in renamed["reason"], renamed

    (d / "sub" / "c.tbl").rename(d / "sub" / "b.tbl")
    (d / "new.tbl").write_text("")                              # an empty file added
    added = dp.check_bound_inputs(anchors, {"cache": str(d)})["findings"][0]
    assert added["verdict"] == dp.DIVERGED and "3 file(s), 6 bytes now" in added["reason"], added


def test_a_directory_swapped_for_a_file_or_listed_at_neither_time_is_said(tmp_path):
    d = tmp_path / "cache"
    d.mkdir()
    (d / "a").write_text("a")
    as_dir = _anchor(d, kind="directory", listing=listing_for_path(d))
    f = tmp_path / "plain"
    f.write_text("x")
    swapped = dp.check_bound_inputs(_anchor(f, kind="directory", listing=listing_for_path(d)), {"cache": str(f)})
    assert swapped["status"] == dp.DIVERGED and "a directory at the build; a file is at this path now" in \
        swapped["findings"][0]["reason"]
    # a directory of more files than are listed keeps no listing: nothing to compare, said so
    unlisted = dp.check_bound_inputs(_anchor(d, kind="directory"), {"cache": str(d)})
    assert unlisted["status"] == dp.UNVERIFIED and "were not listed at the build" in unlisted["findings"][0]["reason"]
    assert dp.check_bound_inputs(as_dir, {"cache": str(d)})["status"] == dp.SAME_SIZE


def test_a_listing_is_the_same_however_its_files_were_found(tmp_path):
    """One checksum over names and sizes: the order they were met in does not move it,
    a size or a name does."""
    a = listing_of([("b.bwt", 2), ("a.amb", 1)])
    assert a == listing_of(iter([("a.amb", 1), ("b.bwt", 2)]))
    assert (a.files, a.total_bytes) == (2, 3)
    assert a.sha256 == hashlib.sha256(b"a.amb\t1\nb.bwt\t2\n").hexdigest()
    assert listing_of([("a.amb", 2), ("b.bwt", 1)]).sha256 != a.sha256
    assert listing_of([]).files == 0


def test_a_listing_reads_through_links_and_stops_at_the_cap(tmp_path):
    """A link is what the tool that opens it reads: a link to a file is listed with
    that file's size, a link to a directory is entered, a link back to a directory it
    is inside is not followed round, and a link to nothing is listed as itself."""
    real = tmp_path / "elsewhere"
    (real / "dir").mkdir(parents=True)
    (real / "big.bin").write_bytes(b"x" * 5000)
    (real / "dir" / "one").write_bytes(b"1")
    d = tmp_path / "ref"
    (d / "sub").mkdir(parents=True)
    (d / "sub" / "f").write_bytes(b"ff")
    os.symlink(real / "big.bin", d / "linked.bin")
    os.symlink(real / "dir", d / "linked_dir")
    os.symlink(d, d / "sub" / "round")
    os.symlink("nowhere", d / "broken")
    assert listing_for_path(d) == listing_of([
        ("sub/f", 2), ("linked.bin", 5000), ("linked_dir/one", 1), ("broken", len("nowhere"))])

    # a family: the files named <prefix>*, never a directory that happens to match
    (d / "g.fa").write_bytes(b"ACGT")
    (d / "g.fa.bwt").write_bytes(b"i")
    os.symlink(real / "big.bin", d / "g.fa.sa")
    (d / "g.fa.d").mkdir()
    assert listing_for_path(d / "g.fa", family=True) == listing_of([("g.fa", 4), ("g.fa.bwt", 1), ("g.fa.sa", 5000)])
    assert listing_for_path(tmp_path / "nothing", family=True).files == 0
    assert listing_for_path(tmp_path / "nothing").files == 0

    many = tmp_path / "many"
    many.mkdir()
    for i in range(LISTING_MAX_FILES):
        (many / f"f{i}").write_bytes(b"")
    assert listing_for_path(many).files == LISTING_MAX_FILES
    (many / "one_more").write_bytes(b"")
    assert listing_for_path(many) is None


# ---------------------------------------------------------------------------
# One path, two parameters — a FASTA, and the index built beside it.
# ---------------------------------------------------------------------------

def _fasta_and_its_index(fa) -> tuple[list[dict], list[dict]]:
    as_file = _anchor(fa, sha256=hashlib.sha256(fa.read_bytes()).hexdigest(), size_bytes=fa.stat().st_size,
                      param="genome")
    return as_file, _anchor(fa, kind="prefix", param="index", listing=listing_for_path(fa, family=True))


def test_a_file_and_the_index_whose_prefix_it_is_are_each_compared_as_built(tmp_path):
    """bwa's index sits beside the FASTA under the FASTA's own path, so one parameter
    names that path as a file and another as a prefix. The file is compared by content
    and the index as a family (every file's name and size), whichever of the two the
    record lists first."""
    fa = tmp_path / "g.fa"
    fa.write_text(">1\nACGT\n")
    (tmp_path / "g.fa.bwt").write_text("i")
    as_file, as_family = _fasta_and_its_index(fa)
    bound = {"genome": str(fa), "index": str(fa)}
    for anchors in (as_file + as_family, as_family + as_file):
        r = dp.check_bound_inputs(anchors, bound)
        by_slot = {f["slot"]: f for f in r["findings"]}
        assert (by_slot["genome"]["verdict"], by_slot["genome"]["built_as"]) == (dp.MATCH, "genome"), by_slot
        assert (by_slot["index"]["verdict"], by_slot["index"]["built_as"]) == (dp.SAME_SIZE, "index"), by_slot
        assert by_slot["index"]["reason"].startswith("the same 2 file(s) by name and size as at the build")
        assert r["status"] == dp.SAME_SIZE, "one input compared by size is never a verified launch"

    fa.write_text(">1\nTTTT\n")                 # another genome under the same name, of the same size
    for anchors in (as_file + as_family, as_family + as_file):
        r = dp.check_bound_inputs(anchors, bound)
        assert r["status"] == dp.DIVERGED, r
        assert {f["slot"]: f["verdict"] for f in r["findings"]} == {"genome": dp.DIVERGED, "index": dp.SAME_SIZE}

    fa.write_text(">1\nACGT\n")
    (tmp_path / "g.fa.bwt").write_text("")       # the index cut short under the same genome
    r = dp.check_bound_inputs(as_file + as_family, bound)
    assert {f["slot"]: f["verdict"] for f in r["findings"]} == {"genome": dp.MATCH, "index": dp.DIVERGED}, r
    (tmp_path / "g.fa.bwt").unlink()
    (tmp_path / "g.fa").unlink()
    gone = dp.check_bound_inputs(as_family, {"index": str(fa)})["findings"][0]
    assert gone["verdict"] == dp.DIVERGED and "not on disk" in gone["reason"]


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
    family = listing_of([("g.fa", 10), ("g.fa.bwt", 4)])
    rec = record_of(probe_description(
        {"sim": {"run": "tool sim {genome} > {sample}.fq", "out": {"fq": "{sample}.fq"}},
         "map": {"run": "tool map {index} {sim.fq} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
        params={"genome": {"file": fa}, "index": {"prefix": fa}}),
        inputs=[BoundInput(param="index", path=fa, kind="prefix", sha256=None, size_bytes=None, listing=family),
                BoundInput(param="genome", path=fa, kind="file", sha256="a" * 64, size_bytes=10, listing=None)])
    asked = {"files": [], "families": [], "directories": []}

    def observe(env, paths, *, timeout):
        asked["files"] += paths
        return {p: {"exists": True, "sha256": "a" * 64, "is_dir": False, "size_bytes": 10} for p in paths}

    def listings(env, *, families, directories, timeout):
        asked["families"] += families
        asked["directories"] += directories
        return {"family": {p: family for p in families}, "directory": {}}

    monkeypatch.setattr(rp, "_observe_cluster", observe)
    monkeypatch.setattr(rp, "_remote_listings", listings)
    r = rp._reference_check(rec, {"genome": fa, "index": fa}, locus="cluster", env={}, timeout=5)
    assert asked == {"files": [fa], "families": [fa], "directories": []}, asked
    by_slot = {f["slot"]: f for f in r["findings"]}
    assert (by_slot["genome"]["verdict"], by_slot["genome"]["built_as"]) == (dp.MATCH, "genome"), by_slot
    assert (by_slot["index"]["verdict"], by_slot["index"]["built_as"]) == (dp.SAME_SIZE, "index"), by_slot
    assert r["counts"] == {dp.MATCH: 1, dp.SAME_SIZE: 1, dp.DIVERGED: 0, dp.UNANCHORED: 0, dp.UNVERIFIED: 0}
    assert (r["status"], r["summary"]) == (dp.SAME_SIZE, "1 matched, 1 unchanged by size (bytes not read)")

    monkeypatch.setattr(rp, "_observe_cluster", lambda env, paths, *, timeout: {
        p: {"exists": True, "sha256": "b" * 64, "is_dir": False, "size_bytes": 10} for p in paths})
    changed = rp._reference_check(rec, {"genome": fa, "index": fa}, locus="cluster", env={}, timeout=5)
    assert changed["status"] == dp.DIVERGED, changed


def test_on_the_cluster_an_index_named_only_by_its_prefix_is_looked_for_as_a_family(monkeypatch):
    from pipeline_fixtures import probe_description, record_of

    from agent.skills import run_production as rp
    from agent.skills.pipeline_record import BoundInput
    prefix = "/work/refs/idx/g"
    built = [("g.1.ht2", 100), ("g.2.ht2", 50)]
    rec = record_of(probe_description(
        {"map": {"run": "tool map {index} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
        params={"index": {"prefix": prefix}}),
        inputs=[BoundInput(param="index", path=prefix, kind="prefix", sha256=None, size_bytes=None,
                           listing=listing_of(built))])
    asked = {"files": [], "families": []}
    there = {"files": built}

    def observe(env, paths, *, timeout):
        asked["files"] += paths
        return {p: {"exists": False, "sha256": ""} for p in paths}

    def listings(env, *, families, directories, timeout):
        asked["families"] += families
        return {"family": {p: None if there["files"] is None else listing_of(there["files"]) for p in families},
                "directory": {}}

    def found():
        (row,) = rp._reference_check(rec, {"index": prefix}, locus="cluster", env={}, timeout=5)["findings"]
        return row

    monkeypatch.setattr(rp, "_observe_cluster", observe)
    monkeypatch.setattr(rp, "_remote_listings", listings)
    same = found()
    assert asked == {"files": [], "families": [prefix]}, asked
    assert (same["exists"], same["verdict"]) == (True, dp.SAME_SIZE), same
    there["files"] = [("g.1.ht2", 100), ("g.2.ht2", 49)]            # one file a byte short
    cut = found()
    assert cut["verdict"] == dp.DIVERGED and "2 file(s), 150 bytes then; 2 file(s), 149 bytes now" in cut["reason"]
    there["files"] = None                                           # more files than are listed
    assert found()["verdict"] == dp.DIVERGED
    there["files"] = []
    gone = found()
    assert gone["exists"] is False and gone["verdict"] == dp.UNVERIFIED, gone
    assert "nothing is at this path on the cluster" in gone["reason"], gone


# ---------------------------------------------------------------------------
# Locus — on the cluster, content compares only through the sidecar.
# ---------------------------------------------------------------------------

def test_the_cluster_sidecar_makes_the_remote_check_more_than_existence():
    """The `<path>.source.sha256` sidecar is a `head -n1`, so content IS comparable
    at the cluster locus without ever hashing a reference on a head node."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)

    def seen(**what):
        return dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, locus="cluster",
                                     observed={"r": {"exists": True, "is_dir": False, **what}})
    assert seen(sha256="a" * 64, size_bytes=10)["status"] == dp.VERIFIED
    assert seen(sha256="b" * 64, size_bytes=10)["status"] == dp.DIVERGED
    # no sidecar there: the sizes are what compares, and an agreeing size is not a match
    r = seen(sha256="", size_bytes=10)
    assert r["status"] == dp.SAME_SIZE and "sidecar" in r["findings"][0]["reason"]
    # a size that moved is a change whatever the sidecar, written at the download, still says
    cut = seen(sha256="a" * 64, size_bytes=9)
    assert cut["status"] == dp.DIVERGED and "recorded 10 bytes, on the cluster 9" in cut["findings"][0]["reason"]
    # neither a size nor a sidecar could be read: nothing compared, and said so
    blind = seen(sha256="", size_bytes=None)
    assert blind["status"] == dp.UNVERIFIED and "sidecar" in blind["findings"][0]["reason"]


def test_on_the_cluster_a_directory_is_compared_by_its_listing_and_a_swap_is_said():
    built = listing_of([("a.tbl", 4), ("sub/b.tbl", 2)])
    anchors = _anchor("/work/cache", kind="directory", listing=built)

    def seen(**what):
        return dp.check_bound_inputs(anchors, {"cache": "/work/cache"}, locus="cluster",
                                     observed={"cache": {"exists": True, "sha256": "", **what}})
    assert seen(is_dir=True, listing=built.model_dump())["status"] == dp.SAME_SIZE
    grown = seen(is_dir=True, listing=listing_of([("a.tbl", 4), ("sub/b.tbl", 2), ("c", 1)]).model_dump())
    assert grown["status"] == dp.DIVERGED and "3 file(s), 7 bytes now" in grown["findings"][0]["reason"]
    assert seen(is_dir=True, listing=None)["status"] == dp.DIVERGED       # more files than are listed
    swapped = seen(is_dir=False, size_bytes=6)
    assert swapped["status"] == dp.DIVERGED and "a file is at this path now" in swapped["findings"][0]["reason"]


def test_an_unreachable_cluster_is_not_a_missing_file():
    """`exists: None` means the cluster could not be asked; it is never turned into a
    finding about the file."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)
    r = dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, locus="cluster",
                              observed={"r": {"exists": None, "sha256": ""}})
    assert r["status"] == dp.UNVERIFIED
    assert r["counts"][dp.DIVERGED] == 0
    assert r["findings"][0]["exists"] is None
    assert r["findings"][0]["reason"] == "the cluster could not be asked about this path"


def test_a_built_with_path_with_nothing_at_it_on_the_cluster_is_unverified_and_says_so():
    """The anchor is a fact about the machine that built the pipeline. Nothing at that
    path on the cluster is not a changed artifact: the comparison says it could not
    compare and why, and the launch's own path check is what refuses a missing input."""
    anchors = _anchor("/work/g.fa", sha256="a" * 64, size_bytes=10)
    r = dp.check_bound_inputs(anchors, {"r": "/work/g.fa"}, locus="cluster",
                              observed={"r": {"exists": False, "sha256": ""}})
    assert r["status"] == dp.UNVERIFIED and r["counts"][dp.DIVERGED] == 0
    row = r["findings"][0]
    assert row["exists"] is False and "nothing is at this path on the cluster" in row["reason"]


# ---------------------------------------------------------------------------
# The listing the cluster is asked for — one ssh hop, parsed line by line.
# ---------------------------------------------------------------------------

def _listing_hop(monkeypatch, stdout="", returncode=0, stderr=""):
    from agent.skills import run_production as rp
    hops: list = []

    def fake_run(argv, **kw):
        hops.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)
    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    return rp, hops


def test_the_cluster_listing_is_one_hop_and_reads_only_its_own_lines(monkeypatch):
    """A family's and a directory's files come back from ONE ssh hop, each line tagged
    with the number of the path it belongs to (families first, then directories). A
    login banner, a line of another shape and a number nothing was asked under are no
    file. A name keeps its spaces."""
    said = ("Welcome to the cluster\nLISTED not a line of ours\n"
            "LISTED 0 10 g.fa\nLISTED 0 4 g.fa.bwt\nLISTED 2 3 a.txt\nLISTED 2 5 sub/with space.txt\n"
            "LISTED 7 1 asked_under_no_number\n")
    rp, hops = _listing_hop(monkeypatch, said)
    out = rp._remote_listings({"host": "h"}, families=["/work/refs/g.fa", "/work/refs/none"],
                              directories=["/work/cache"], timeout=5)
    assert len(hops) == 1
    assert out == {"family": {"/work/refs/g.fa": listing_of([("g.fa", 10), ("g.fa.bwt", 4)]),
                              "/work/refs/none": listing_of([])},
                   "directory": {"/work/cache": listing_of([("a.txt", 3), ("sub/with space.txt", 5)])}}


def test_the_cluster_listing_stops_at_the_cap_and_asks_nothing_for_nothing(monkeypatch):
    over = "".join(f"LISTED 0 1 f{i}\n" for i in range(LISTING_MAX_FILES + 1))
    rp, hops = _listing_hop(monkeypatch, over)
    assert rp._remote_listings({"host": "h"}, families=[], directories=["/work/big"], timeout=5) == {
        "family": {}, "directory": {"/work/big": None}}
    command = hops[0][-1]
    assert f"| head -n {LISTING_MAX_FILES + 1}" in command, "the walk on the login node ends at the cap"
    hops.clear()
    assert rp._remote_listings({"host": "h"}, families=[], directories=[], timeout=5) == {"family": {}, "directory": {}}
    assert hops == [], "no path, no ssh"


def test_a_cluster_that_cannot_be_listed_stops_the_check_and_an_unsafe_path_never_leaves(monkeypatch):
    rp, hops = _listing_hop(monkeypatch, returncode=255, stderr="ssh: connect to host h port 22: Connection refused")
    with pytest.raises(rp._Refusal) as stop:
        rp._remote_listings({"host": "h"}, families=["/work/refs/g"], directories=[], timeout=5)
    assert stop.value.result["code"] == "run_production.input_check_ssh_failed"
    hops.clear()
    with pytest.raises(rp._Refusal) as unsafe:
        rp._remote_listings({"host": "h"}, families=[], directories=["/work/refs; rm -rf x"], timeout=5)
    assert unsafe.value.result["code"] == "run_production.unsafe_input_path" and hops == []


@pytest.mark.integration_docker
def test_the_cluster_commands_list_what_this_machines_listing_lists(tmp_path, monkeypatch):
    """The literal remote commands (GNU `find -L … -printf`, `du -sbD`), run in a Linux
    shell over one tree of the awkward cases, against `listing_for_path` on the same
    tree: links to a file, to a directory, back to an ancestor and to nothing; a
    directory named like the family; names with a space and beyond ASCII; a directory
    at the cap and one file over it; nothing there at all."""
    from agent.skills import acquire_data, snapshot
    from agent.skills import run_production as rp
    from agent.skills.container_build import BASE_IMAGE
    root = tmp_path / "tree"
    (root / "elsewhere" / "dir").mkdir(parents=True)
    (root / "elsewhere" / "real.bin").write_bytes(b"r" * 5000)
    (root / "elsewhere" / "dir" / "one.txt").write_bytes(b"1" * 11)
    idx = root / "idx"
    idx.mkdir()
    for ext, n in (("", 1000), (".amb", 7), (".bwt", 700), (".pac", 0)):
        (idx / f"g.fa{ext}").write_bytes(b"x" * n)
    os.symlink("../elsewhere/real.bin", idx / "g.fa.sa")
    os.symlink("nowhere", idx / "g.fa.dangling")
    (idx / "g.fa.d").mkdir()
    (idx / "g.fa.d" / "inside").write_text("no file of the family")
    os.symlink("../elsewhere/dir", idx / "g.fa.linkdir")
    ref = root / "refdir"
    (ref / "sub" / "deeper").mkdir(parents=True)
    (ref / "a.txt").write_bytes(b"a" * 3)
    (ref / "sub" / "deeper" / "c.bin").write_bytes(b"c" * 300)
    (ref / "with space.txt").write_bytes(b"s" * 5)
    (ref / "ünïcode.txt").write_bytes(b"u" * 6)
    os.symlink("../elsewhere/real.bin", ref / "linkfile")
    os.symlink("../elsewhere/dir", ref / "linkdir")
    os.symlink(".", ref / "loop")
    os.symlink("../..", ref / "sub" / "deeper" / "up")
    os.symlink("missing", ref / "broken")
    for name, n in (("at_cap", LISTING_MAX_FILES), ("over_cap", LISTING_MAX_FILES + 1)):
        (root / name).mkdir()
        for i in range(n):
            (root / name / f"f{i:05d}").write_bytes(b"z" * (i % 7))
    (root / "empty").mkdir()
    os.symlink("elsewhere/real.bin", root / "single.link")

    def in_linux(env, remote_command, *a, **kw):        # the ssh hop, into a Linux shell instead
        return ["docker", "run", "--rm", "-v", f"{root}:{root}", BASE_IMAGE, "bash", "-c", remote_command]
    monkeypatch.setattr(rp, "_ssh_argv", in_linux)
    monkeypatch.setattr(snapshot, "_ssh_argv", in_linux)
    families = [str(idx / "g.fa"), str(idx / "nothing_here")]
    directories = [str(root / d) for d in ("refdir", "at_cap", "over_cap", "empty", "not_there")]
    there = rp._remote_listings({"host": "h"}, families=families, directories=directories, timeout=300)
    assert there["family"] == {p: listing_for_path(p, family=True) for p in families}
    assert there["directory"] == {p: listing_for_path(p) for p in directories}
    assert there["family"][families[0]].total_bytes == 1000 + 7 + 700 + 5000 + len("nowhere")
    assert there["directory"][str(root / "over_cap")] is None
    assert there["directory"][str(root / "at_cap")].files == LISTING_MAX_FILES
    # a file is sized through a link to it
    linked = acquire_data._probe_cluster_path({"host": "h"}, str(root / "single.link"), timeout=300)
    assert linked == {"exists": True, "is_dir": False, "size_bytes": 5000, "sha256": None}
