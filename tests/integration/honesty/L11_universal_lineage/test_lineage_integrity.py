"""`EnvManager.hash_outputs` — the runtime's capture of what a step's output files ARE:
the sha256 of each file on disk, and nothing for a path that is not a file there.
"""
from __future__ import annotations

import hashlib

import pytest


@pytest.mark.integration
def test_env_manager_hash_outputs_captures_real_bytes(tmp_path):
    """Returns the actual sha256 of each on-disk file; a path that is not there is
    skipped rather than given a hash."""
    from agent.skills.env_manager import EnvManager

    a = tmp_path / "a.txt"
    b = tmp_path / "b.bam"
    a.write_text("alpha")
    b.write_bytes(b"\x00\x01\x02")

    out = EnvManager.hash_outputs([str(a), str(b), str(tmp_path / "missing")])
    assert set(out.keys()) == {str(a), str(b)}, out
    assert out[str(a)] == hashlib.sha256(b"alpha").hexdigest()
    assert out[str(b)] == hashlib.sha256(b"\x00\x01\x02").hexdigest()
