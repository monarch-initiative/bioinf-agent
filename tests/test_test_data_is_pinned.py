"""The one anchor rule: `core_data.anchor_for_path` and its `ContentAnchor`.

A pipeline's build anchors every shared file its description names through this one
function, and `data_pins` re-observes a production run's files through the same one,
so both sides see an artifact through the same eyes, hash cap included:

  * a file up to `ANCHOR_HASH_CAP_BYTES` is anchored by its sha256, a larger one by
    its size alone, a directory by existence with `sha256=None` STATED;
  * a missing path gets no anchor at all rather than a hollow one;
  * an anchor is a claim about what the bytes WERE, never refreshed from what they are;
  * the record forbids extras and defaults nothing.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agent.models import core_data as cd
from agent.skills import data_pins


def _reads(tmp_path: Path, content: str = "@r1\nACGT\n+\nIIII\n") -> str:
    p = tmp_path / "reads.fastq"
    p.write_text(content)
    return str(p)


def test_an_anchor_records_what_the_bytes_were_not_what_they_are(tmp_path):
    """The anchor must survive the file changing; if it tracked the file it would
    always agree with it."""
    reads = _reads(tmp_path)
    anchor = cd.anchor_for_path(reads)
    Path(reads).write_text("different\n")
    assert cd.anchor_for_path(reads).sha256 != anchor.sha256


def test_a_file_anchor_carries_the_real_digest(tmp_path):
    reads = _reads(tmp_path)
    a = cd.anchor_for_path(reads)
    assert a.kind == "file"
    assert a.sha256 == hashlib.sha256(Path(reads).read_bytes()).hexdigest()
    assert a.size_bytes == Path(reads).stat().st_size


def test_a_directory_states_that_it_has_no_hash(tmp_path):
    """`sha256=None` STATED, not an empty string a reader could take for "hashed, and
    it came out empty"."""
    a = cd.anchor_for_path(tmp_path)
    assert (a.kind, a.sha256, a.size_bytes) == ("directory", None, None)


def test_a_missing_path_gets_no_anchor_rather_than_a_hollow_one():
    """`{sha256: None}` for a file that was not there would be a pin asserting nothing."""
    assert cd.anchor_for_path("/nope/ghost.fastq.gz") is None


def test_the_anchor_model_forbids_extras_and_defaults_nothing():
    """A permissive model with defaults does not catch drift, it authors it. Every
    field required, `None` a value a producer must state."""
    from agent.models.core_data import ContentAnchor
    with pytest.raises(Exception):
        ContentAnchor(kind="file", sha256="ab", size_bytes=1, algorithm="sha256")
    with pytest.raises(Exception):
        ContentAnchor(kind="file", sha256="ab")           # size_bytes not defaulted
    assert not any(f.is_required() is False
                   for f in ContentAnchor.model_fields.values()), \
        "a defaulted field lets a producer stay silent and look complete"


def test_the_hash_cap_is_the_same_number_everywhere():
    """A file size-anchored by one check must be size-anchored by all of them, or two
    checks disagree merely because one gave up sooner. The cap is typed once, in
    core_data; data_pins imports it."""
    assert cd.ANCHOR_HASH_CAP_BYTES == data_pins.HASH_CAP_BYTES == 2 * 1024 ** 3
    agent = Path(cd.__file__).resolve().parent.parent
    retyped = [str(p.relative_to(agent)) for p in agent.rglob("*.py")
               if p.name != "core_data.py" and "= 2 * 1024 ** 3" in p.read_text()]
    assert retyped == [], f"the hash cap is re-typed in {retyped}; import ANCHOR_HASH_CAP_BYTES"


def test_an_oversized_file_is_size_anchored_rather_than_hashed(tmp_path, monkeypatch):
    monkeypatch.setattr(cd, "ANCHOR_HASH_CAP_BYTES", 4)
    reads = _reads(tmp_path)
    a = cd.anchor_for_path(reads)
    assert a.kind == "file" and a.sha256 is None and a.size_bytes > 4


def test_an_oversized_input_is_not_reported_as_mutated(tmp_path, monkeypatch):
    """A file anchored by its digest and observed above the cap (sha256=None) must not
    compare as a mismatch — a report crying a false mutation is itself a lie. The sizes
    are what both sides hold, and they agree: unchanged by size, never a match."""
    reads = _reads(tmp_path)
    built = cd.anchor_for_path(reads)
    anchors = [{"param": "r1", "path": reads, **built.model_dump()}]
    monkeypatch.setattr(cd, "ANCHOR_HASH_CAP_BYTES", 4)
    r = data_pins.check_bound_inputs(anchors, {"r1": reads})
    assert r["counts"][data_pins.DIVERGED] == 0
    assert r["findings"][0]["verdict"] == data_pins.SAME_SIZE
