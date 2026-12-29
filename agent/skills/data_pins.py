"""
data_pins — is the data this PRODUCTION run binds the data the pipeline was built with?

A pipeline is proven on the shared files its description names, and the record keeps
what each of them was at that moment (`PipelineRecord.inputs`: one anchor per parameter,
by `core_data.anchor_for_path`). A production run binds shared files again, often the
same ones. This module compares the two and says, per bound parameter, one of four things:

    match       the path is one the pipeline was built with, and its content is the same
    diverged    the path is one the pipeline was built with, and its content changed
                (or it is gone): a different artifact under the same name
    unanchored  the path is not one the pipeline was built with — a new reference, which
                is what a production run is usually for; nothing to compare, and said so
    unverified  the path is one the pipeline was built with, but its content cannot be
                compared here (a directory, a family of files, a file above the hash cap
                whose size agrees, a cluster path with no hash beside it)

It is conservative on purpose: a divergence is reported ONLY when a recorded anchor and
a real observation both exist and differ. A report crying a false mismatch is itself a
lie, and `unverified` is a third state, never a quiet pass.

LOCUS. An anchor is a fact about the machine the pipeline was built on. A cluster run
binds CLUSTER paths, which that machine cannot stat; observation is locus-aware, and on
the cluster it is deliberately cheap: existence via one batched ssh probe, content only
from a `<path>.source.sha256` sidecar when one exists. Nothing hashes a multi-hundred-GB
reference on a head node to satisfy a preflight; the honest alternative is to say
`unverified` out loud. A built-with path that nothing is at on the cluster is `unverified`
too: the anchor describes a file on another machine, and a missing input is refused by
the launch's own path check (`run_production.inputs_missing`), which runs first.
"""
from __future__ import annotations

import glob
from pathlib import Path
from typing import Mapping, Optional, Sequence

from agent.models.core_data import ANCHOR_HASH_CAP_BYTES, anchor_for_path

#: Above this a file is anchored by its size alone — `core_data.ANCHOR_HASH_CAP_BYTES`,
#: under the name the tests pin as one number everywhere.
HASH_CAP_BYTES = ANCHOR_HASH_CAP_BYTES

MATCH = "match"
DIVERGED = "diverged"
UNANCHORED = "unanchored"
UNVERIFIED = "unverified"

VERIFIED = "verified"
NOT_ATTEMPTED = "not_attempted"

_NOT_BUILT_WITH = ("this path is not one the pipeline was built with — the run may be correct, "
                   "but nothing pins it")


def _row(bound_path: str, anchor: Optional[Mapping], exists: Optional[bool]) -> dict:
    return {"path": bound_path, "exists": exists,
            "built_as": (anchor or {}).get("param") or None,
            "built_sha256": (anchor or {}).get("sha256") or None,
            "observed_sha256": None, "verdict": UNVERIFIED, "reason": ""}


def _classify_local(bound_path: str, anchor: Optional[Mapping]) -> dict:
    p = Path(bound_path)
    family = (anchor or {}).get("kind") == "prefix"
    exists = bool(glob.glob(bound_path + "*")) if family else (p.is_file() or p.is_dir())
    row = _row(bound_path, anchor, exists)
    if anchor is None:
        row["verdict"], row["reason"] = UNANCHORED, _NOT_BUILT_WITH
        return row
    if not exists:
        row["verdict"] = DIVERGED
        row["reason"] = "the pipeline was built with this path, but it is not on disk"
        return row
    if family:
        row["reason"] = "a family of files has no single content hash to compare"
        return row
    if p.is_dir():
        row["reason"] = "a directory has no single content hash to compare"
        return row
    seen = anchor_for_path(p)
    if seen is None:
        row["reason"] = "the file could not be read to compare it"
        return row
    recorded = anchor.get("sha256") or ""
    if not recorded or not seen.sha256:
        # one side is above the hash cap: both anchor by size, so the size is what compares
        recorded_size = anchor.get("size_bytes")
        if isinstance(recorded_size, int) and seen.size_bytes is not None and seen.size_bytes != recorded_size:
            row["verdict"] = DIVERGED
            row["reason"] = f"size changed since the build: recorded {recorded_size} bytes, on disk {seen.size_bytes}"
        else:
            row["reason"] = (f"above the {HASH_CAP_BYTES}-byte hash cap, so anchored by size alone; "
                             f"the size agrees, the bytes were not compared")
        return row
    row["observed_sha256"] = seen.sha256
    if seen.sha256 == recorded:
        row["verdict"], row["reason"] = MATCH, "content matches what the pipeline was built with"
    else:
        row["verdict"] = DIVERGED
        row["reason"] = ("content differs from what the pipeline was built with — this is a "
                         "different artifact under the same path")
    return row


def _classify_cluster(bound_path: str, anchor: Optional[Mapping], present: Optional[bool],
                      observed_sha: str = "") -> dict:
    """A cluster path cannot be stat-ed from here, and its content is never hashed by a
    preflight. What compares for free is the `<path>.source.sha256` sidecar the cluster
    download writes: an assertion made when the artifact was fetched, not a hash of the
    bytes as they are now. It catches an artifact REPLACED by the process that maintains
    it; it cannot catch bytes rotting under a stale sidecar. No sidecar, `unverified`."""
    row = _row(bound_path, anchor, present)
    if anchor is None:
        row["verdict"], row["reason"] = UNANCHORED, _NOT_BUILT_WITH
        return row
    recorded = anchor.get("sha256") or ""
    row["observed_sha256"] = observed_sha or None
    if present is False:
        row["reason"] = ("the pipeline was built with a file of this path on the machine that built it; "
                         "nothing is at this path on the cluster")
    elif not recorded:
        row["reason"] = "the build recorded no content hash for this path, so its bytes cannot be compared"
    elif not observed_sha:
        row["reason"] = ("no <path>.source.sha256 sidecar on the cluster to compare against, and hashing the "
                         "artifact on the head node is not an acceptable preflight cost")
    elif observed_sha == recorded:
        row["verdict"], row["reason"] = MATCH, "the cluster sidecar hash matches what the pipeline was built with"
    else:
        row["verdict"] = DIVERGED
        row["reason"] = ("the cluster sidecar hash differs from what the pipeline was built with — "
                         "another artifact is at this path")
    return row


def _anchor_of(anchors: Sequence[Mapping], slot: str, path: str) -> Optional[Mapping]:
    """The anchor the build left for `path` under this parameter; failing that, one it
    left for the path under another. Two parameters may name one path (a FASTA, and the
    index whose prefix it is), and each is compared as what it was built as."""
    on_path = [a for a in anchors if a.get("path") == path]
    return next((a for a in on_path if a.get("param") == slot), on_path[0] if on_path else None)


def check_bound_inputs(anchors: Sequence[Mapping], inputs: Mapping[str, str], *,
                       locus: str = "local",
                       remote_presence: Optional[Mapping[str, bool]] = None,
                       remote_sha256: Optional[Mapping[str, str]] = None) -> dict:
    """Compare what this run BINDS (`inputs`: {param key: path}) with what the pipeline
    was BUILT with (`anchors`: the record's own list, one {param, path, kind, sha256,
    size_bytes} per parameter).

    Returns {status, findings[], counts}. The direction is bound input → anchor, never
    the reverse: an anchored file this run does not bind is not a divergence. `status`
    is `verified` only when every bound input matched an anchor by content — anything
    else is reported for what it is, never rounded up."""
    findings = []
    for slot, path in (inputs or {}).items():
        anchor = _anchor_of(anchors, slot, path)
        if locus == "cluster":
            row = _classify_cluster(path, anchor, (remote_presence or {}).get(path),
                                    (remote_sha256 or {}).get(path, ""))
        else:
            row = _classify_local(path, anchor)
        row["slot"] = slot
        findings.append(row)

    counts = {v: sum(1 for f in findings if f["verdict"] == v)
              for v in (MATCH, DIVERGED, UNANCHORED, UNVERIFIED)}
    if counts[DIVERGED]:
        status = DIVERGED
    elif not findings:
        status = NOT_ATTEMPTED
    elif counts[MATCH] == len(findings):
        status = VERIFIED
    else:
        status = UNVERIFIED
    return {"status": status, "findings": findings, "counts": counts,
            "anchor_count": len(anchors), "locus": locus}


def summarize(check: Mapping) -> str:
    """One line a human can act on."""
    c = check.get("counts") or {}
    if check.get("status") == NOT_ATTEMPTED:
        return "the run binds no shared file, so there was nothing to compare"
    parts = [f"{c.get(MATCH, 0)} matched"]
    if c.get(DIVERGED):
        parts.append(f"{c[DIVERGED]} DIVERGED")
    if c.get(UNANCHORED):
        parts.append(f"{c[UNANCHORED]} not among the files the pipeline was built with")
    if c.get(UNVERIFIED):
        parts.append(f"{c[UNVERIFIED]} could not be compared")
    return ", ".join(parts)
