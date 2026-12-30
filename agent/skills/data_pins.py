"""
data_pins — is the data this PRODUCTION run binds the data the pipeline was built with?

A pipeline is proven on the shared files its description names, and the record keeps
what each of them was at that moment (`PipelineRecord.inputs`: one anchor per parameter,
by `core_data.anchor_for_path`). A production run binds shared files again, often the
same ones. This module compares the two and says, per bound parameter, one of five things:

    match       the path is one the pipeline was built with, and its content is the same
                (a sha256 compared)
    same_size   the path is one the pipeline was built with, its anchor holds no content
                hash (a file above the hash cap, a directory, a family of files, a
                cluster file with no hash beside it), and what the anchor does hold is
                unchanged: the file's size, or every file's name and size. No byte was
                read, and the verdict's name says so
    diverged    the path is one the pipeline was built with, and it changed (or it is
                gone): a different artifact under the same name
    unanchored  the path is not one the pipeline was built with — a new reference, which
                is what a production run is usually for; nothing to compare, and said so
    unverified  the path is one the pipeline was built with, but nothing could be
                compared here (a directory of more files than are listed, a cluster that
                could not be asked)

It is conservative on purpose: a divergence is reported ONLY when a recorded anchor and
a real observation both exist and differ. A report crying a false mismatch is itself a
lie; `same_size` is never called a match, and `unverified` is never a quiet pass.

LOCUS. An anchor is a fact about the machine the pipeline was built on. A cluster run
binds CLUSTER paths, which that machine cannot stat; observation is locus-aware, and on
the cluster it is deliberately cheap: a file's size and existence over ssh, a listing of
names and sizes (never more than `LISTING_MAX_FILES` files) for a directory or a family,
content only from a `<path>.source.sha256` sidecar when one exists. Nothing hashes a
multi-hundred-GB reference on a head node to satisfy a preflight. A built-with path that
nothing is at on the cluster is `unverified`: the anchor describes a file on another
machine, and a missing input is refused by the launch's own path check
(`run_production.inputs_missing`), which runs first.
"""
from __future__ import annotations

import glob
from pathlib import Path
from typing import Mapping, Optional, Sequence

from agent.models.core_data import ANCHOR_HASH_CAP_BYTES, LISTING_MAX_FILES, anchor_for_path, listing_for_path

#: Above this a file is anchored by its size alone — `core_data.ANCHOR_HASH_CAP_BYTES`,
#: under the name the tests pin as one number everywhere.
HASH_CAP_BYTES = ANCHOR_HASH_CAP_BYTES

MATCH = "match"
SAME_SIZE = "same_size"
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


def _compare_listing(row: dict, built: Optional[Mapping], now: Optional[Mapping]) -> dict:
    """`row`, for a directory or a family of files, by the listing the build kept (`built`)
    and the one taken now (`now`; None when there are more files than are listed)."""
    if not built:
        row["reason"] = (f"its files were not listed at the build (more than {LISTING_MAX_FILES}), "
                         f"so there is nothing to compare")
    elif now is None:
        row["verdict"] = DIVERGED
        row["reason"] = f"held {built['files']} file(s) at the build; holds more than {LISTING_MAX_FILES} now"
    elif now["sha256"] == built["sha256"]:
        row["verdict"] = SAME_SIZE
        row["reason"] = (f"the same {now['files']} file(s) by name and size as at the build "
                         f"({now['total_bytes']} bytes); their bytes were not read")
    else:
        row["verdict"] = DIVERGED
        same_totals = (now["files"], now["total_bytes"]) == (built["files"], built["total_bytes"])
        row["reason"] = (f"its files changed since the build: {built['files']} file(s), {built['total_bytes']} "
                         f"bytes then; {now['files']} file(s), {now['total_bytes']} bytes now"
                         + (" (a file was renamed, or sizes moved between files)" if same_totals else ""))
    return row


def _dump(listing) -> Optional[dict]:
    return listing.model_dump() if listing is not None else None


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
        return _compare_listing(row, anchor.get("listing"), _dump(listing_for_path(p, family=True)))
    if p.is_dir() != (anchor.get("kind") == "directory"):
        row["verdict"] = DIVERGED
        row["reason"] = (f"a {anchor.get('kind')} at the build; a "
                         f"{'directory' if p.is_dir() else 'file'} is at this path now")
        return row
    if p.is_dir():
        return _compare_listing(row, anchor.get("listing"), _dump(listing_for_path(p)))
    seen = anchor_for_path(p)
    if seen is None:
        row["reason"] = "the file could not be read to compare it"
        return row
    recorded = anchor.get("sha256") or ""
    if not recorded or not seen.sha256:
        # one side is above the hash cap: both anchor by size, so the size is what compares
        recorded_size = anchor.get("size_bytes")
        if not isinstance(recorded_size, int) or seen.size_bytes is None:
            row["reason"] = "the build recorded neither a content hash nor a size for this file"
        elif seen.size_bytes != recorded_size:
            row["verdict"] = DIVERGED
            row["reason"] = f"size changed since the build: recorded {recorded_size} bytes, on disk {seen.size_bytes}"
        else:
            row["verdict"] = SAME_SIZE
            row["reason"] = (f"above the {HASH_CAP_BYTES}-byte hash cap, so anchored by size alone; "
                             f"the size agrees ({recorded_size} bytes), the bytes were not read")
        return row
    row["observed_sha256"] = seen.sha256
    if seen.sha256 == recorded:
        row["verdict"], row["reason"] = MATCH, "content matches what the pipeline was built with"
    else:
        row["verdict"] = DIVERGED
        row["reason"] = ("content differs from what the pipeline was built with — this is a "
                         "different artifact under the same path")
    return row


def _classify_cluster(bound_path: str, anchor: Optional[Mapping], seen: Mapping) -> dict:
    """A cluster path, by what one look over ssh saw of it (`seen`: {exists, is_dir,
    size_bytes, sha256, listing}). Its content is never hashed by a preflight. What
    compares for free: a file's size; a directory's or a family's listing; and the
    `<path>.source.sha256` sidecar the cluster download writes, an assertion made when
    the artifact was fetched, not a hash of the bytes as they are now. The sidecar
    catches an artifact REPLACED by the process that maintains it, the size one cut
    short; neither catches bytes rotting in place."""
    present = seen.get("exists")
    row = _row(bound_path, anchor, present)
    if anchor is None:
        row["verdict"], row["reason"] = UNANCHORED, _NOT_BUILT_WITH
        return row
    recorded, observed_sha = anchor.get("sha256") or "", seen.get("sha256") or ""
    row["observed_sha256"] = observed_sha or None
    kind = anchor.get("kind")
    if present is None:
        row["reason"] = "the cluster could not be asked about this path"
    elif present is False:
        row["reason"] = ("the pipeline was built with a file of this path on the machine that built it; "
                         "nothing is at this path on the cluster")
    elif kind == "prefix" or (kind == "directory" and seen.get("is_dir")):
        _compare_listing(row, anchor.get("listing"), seen.get("listing"))
    elif (kind == "directory") != bool(seen.get("is_dir")):
        row["verdict"] = DIVERGED
        row["reason"] = f"a {kind} at the build; a {'directory' if seen.get('is_dir') else 'file'} is at this path now"
    else:
        built_size, size = anchor.get("size_bytes"), seen.get("size_bytes")
        sized = isinstance(built_size, int) and isinstance(size, int)
        if sized and size != built_size:
            row["verdict"] = DIVERGED
            row["reason"] = f"size changed since the build: recorded {built_size} bytes, on the cluster {size}"
        elif recorded and observed_sha:
            if observed_sha == recorded:
                row["verdict"], row["reason"] = MATCH, "the cluster sidecar hash matches what the pipeline was built with"
            else:
                row["verdict"] = DIVERGED
                row["reason"] = ("the cluster sidecar hash differs from what the pipeline was built with — "
                                 "another artifact is at this path")
        elif sized:
            row["verdict"] = SAME_SIZE
            row["reason"] = (f"the size agrees with the build ({size} bytes); there is no <path>.source.sha256 "
                             f"sidecar pair to compare, and nothing is hashed on a login node")
        elif not recorded:
            row["reason"] = "the build recorded neither a content hash nor a size for this path"
        else:
            row["reason"] = ("no <path>.source.sha256 sidecar on the cluster to compare against, and hashing the "
                             "artifact on the head node is not an acceptable preflight cost")
    return row


def _anchor_of(anchors: Sequence[Mapping], slot: str, path: str) -> Optional[Mapping]:
    """The anchor the build left for `path` under this parameter; failing that, one it
    left for the path under another. Two parameters may name one path (a FASTA, and the
    index whose prefix it is), and each is compared as what it was built as."""
    on_path = [a for a in anchors if a.get("path") == path]
    return next((a for a in on_path if a.get("param") == slot), on_path[0] if on_path else None)


VERDICTS = (MATCH, SAME_SIZE, DIVERGED, UNANCHORED, UNVERIFIED)


def status_of(findings: Sequence[Mapping]) -> tuple[str, dict]:
    """(status, counts) over a launch's findings; one verdict, never rounded up.
    `diverged` when a built-with file changed; `unverified` when one could not be
    compared; `verified` only when every bound input matched by content; `same_size`
    when every one matched or, hashless, agreed by size; otherwise `unanchored` (a
    reference the pipeline was not built with: nothing to compare, said so)."""
    counts = {v: sum(1 for f in findings if f["verdict"] == v) for v in VERDICTS}
    if not findings:
        return NOT_ATTEMPTED, counts
    if counts[DIVERGED]:
        return DIVERGED, counts
    if counts[UNVERIFIED]:
        return UNVERIFIED, counts
    if counts[MATCH] == len(findings):
        return VERIFIED, counts
    if counts[MATCH] + counts[SAME_SIZE] == len(findings):
        return SAME_SIZE, counts
    return UNANCHORED, counts


def check_bound_inputs(anchors: Sequence[Mapping], inputs: Mapping[str, str], *,
                       locus: str = "local",
                       observed: Optional[Mapping[str, Mapping]] = None) -> dict:
    """Compare what this run BINDS (`inputs`: {param key: path}) with what the pipeline
    was BUILT with (`anchors`: the record's own list, one {param, path, kind, sha256,
    size_bytes, listing} per parameter). On a cluster `observed` is what one look over
    ssh saw of each bound parameter: {param key: {exists, is_dir, size_bytes, sha256,
    listing}}; on this machine the paths are read here.

    Returns {status, findings[], counts} (`status_of`). The direction is bound input →
    anchor, never the reverse: an anchored file this run does not bind is not a
    divergence."""
    findings = []
    for slot, path in (inputs or {}).items():
        anchor = _anchor_of(anchors, slot, path)
        if locus == "cluster":
            row = _classify_cluster(path, anchor, (observed or {}).get(slot) or {})
        else:
            row = _classify_local(path, anchor)
        row["slot"] = slot
        findings.append(row)
    status, counts = status_of(findings)
    return {"status": status, "findings": findings, "counts": counts,
            "anchor_count": len(anchors), "locus": locus}


def summarize(check: Mapping) -> str:
    """One line a human can act on."""
    c = check.get("counts") or {}
    if check.get("status") == NOT_ATTEMPTED:
        return "the run binds no shared file, so there was nothing to compare"
    parts = [f"{c.get(MATCH, 0)} matched"]
    if c.get(SAME_SIZE):
        parts.append(f"{c[SAME_SIZE]} unchanged by size (bytes not read)")
    if c.get(DIVERGED):
        parts.append(f"{c[DIVERGED]} DIVERGED")
    if c.get(UNANCHORED):
        parts.append(f"{c[UNANCHORED]} not among the files the pipeline was built with")
    if c.get(UNVERIFIED):
        parts.append(f"{c[UNVERIFIED]} could not be compared")
    return ", ".join(parts)
