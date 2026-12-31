"""
Shared helpers pinned by IDENTITY: one subprocess runner and one file hash.

Each family has one implementation; these tests assert the aliases ARE the shared
function, so a re-forked copy fails even if it starts out byte-identical (a copy
that cannot drift).

Deliberately NOT consolidated, and NOT asserted here: locus._sh (never-fatal
contract), output_validator._run_tool (tool_found honesty semantics),
env_manager._run_monitored (I7's sole resource_usage producer). See
_proc's module docstring.
"""
from __future__ import annotations

import sys

from agent.skills import _proc


# ───────────────────────── subprocess: one implementation ──────────────────

def test_the_byte_identical_pair_is_now_one_function():
    from agent.skills import local_sif, freeze_from_image
    assert local_sif._run is _proc.run_argv_rc
    assert freeze_from_image._sh is _proc.run_argv_rc


def test_run_argv_timeout_and_missing_binary_are_conventional_codes():
    r = _proc.run_argv([sys.executable, "-c", "import time; time.sleep(5)"], timeout=1)
    assert r["returncode"] == 124
    assert "timed out" in r["stderr"]
    r = _proc.run_argv(["definitely-not-a-binary-xyz"], timeout=5)
    assert r["returncode"] == 127


def test_run_argv_salvages_partial_output_on_timeout():
    r = _proc.run_argv(
        [sys.executable, "-u", "-c",
         "print('partial', flush=True); import time; time.sleep(5)"],
        timeout=2)
    assert r["returncode"] == 124
    assert "partial" in r["stdout"], (
        "the timeout branch must salvage what the process printed — this is "
        "the container_build semantics the consolidation promoted, not lost")


def test_rc_dialect_is_a_remap_of_the_canonical_not_a_second_runner():
    r = _proc.run_argv_rc([sys.executable, "-c", "print('x')"], timeout=30)
    assert set(r) == {"rc", "out", "err"}
    assert r["rc"] == 0 and r["out"].strip() == "x"


def test_no_module_greww_its_own_subprocess_runner_back():
    # The three delegating shells may still CALL subprocess for other jobs;
    # what must not return is a private capture_output runner in the two
    # modules that had the byte-identical copies.
    import inspect
    from agent.skills import local_sif, freeze_from_image
    for mod in (local_sif, freeze_from_image):
        src = inspect.getsource(mod)
        assert "subprocess.run(" not in src, (
            f"{mod.__name__} re-grew a private runner; use _proc")


# ───────────────────────── sha256: one implementation ──────────────────────

def test_every_delegate_hashes_identically(tmp_path):
    from agent.models.core_data import sha256_file
    from agent.skills.core_test_data import _sha256_file as ctd_hash
    from agent.skills.transfer import _compute_local_sha256
    from agent.skills.env_manager import EnvManager
    p = tmp_path / "x.bin"
    p.write_bytes(b"\x00\x01bioinf\xff" * 1000)
    expect = sha256_file(p)
    assert ctd_hash(p) == expect
    assert _compute_local_sha256(p) == expect
    assert EnvManager._sha256_file(p) == expect


def test_anchor_for_path_uses_the_shared_hash(tmp_path):
    # anchor_for_path's own docstring warns that two implementations of
    # "what are these bytes" end up comparing a capped observation with an
    # uncapped pin — it must ride the shared implementation.
    import inspect
    from agent.models import core_data
    src = inspect.getsource(core_data.anchor_for_path)
    assert "sha256_file(" in src and "hashlib" not in src
