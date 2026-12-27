"""
data_pins — is the data a production run binds the data the pipeline was built with?

`check_bound_inputs(anchors, inputs)` compares what a run BINDS ({param: path}) with
what the pipeline was BUILT with (`PipelineRecord.inputs`, keyed by path: {param,
kind, sha256, size_bytes}). Pinned here:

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
"""
from __future__ import annotations

import hashlib

from agent.skills import data_pins as dp


def _anchor(path, *, sha256=None, size_bytes=None, kind="file", param="ref") -> dict:
    return {str(path): {"param": param, "path": str(path), "kind": kind,
                        "sha256": sha256, "size_bytes": size_bytes}}


# ---------------------------------------------------------------------------
# The direction — bound input → anchor, never the reverse.
# ---------------------------------------------------------------------------

def test_a_built_with_file_this_run_does_not_bind_is_not_a_divergence(tmp_path):
    used = tmp_path / "used.gtf"
    used.write_text("x")
    anchors = {**_anchor(used, sha256=hashlib.sha256(b"x").hexdigest(), size_bytes=1, param="gtf"),
               **_anchor("/refs/never_bound.gtf", sha256="f" * 64, size_bytes=9, param="other")}
    r = dp.check_bound_inputs(anchors, {"gtf": str(used)})
    assert r["status"] == dp.VERIFIED, r
    assert r["counts"][dp.DIVERGED] == 0


def test_an_input_the_pipeline_was_not_built_with_is_unanchored_not_diverged(tmp_path):
    p = tmp_path / "mystery.bam"
    p.write_bytes(b"BAM")
    r = dp.check_bound_inputs({}, {"in": str(p)})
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
