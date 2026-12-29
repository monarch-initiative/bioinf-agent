"""The suite runs on a machine whose PATH carries no conda.

Importing the server looks conda up on PATH once and raises when it is absent. The
launcher puts the checkout's own conda there for the server; the suite's conftest does
the same for a bare `pytest`, and falls back to a stand-in that runs nothing where setup
has built none (the CI runner). Pinned here: with a bare PATH the conftest leaves a
conda on it and the server imports, and the stand-in fails loudly if anything runs it.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAND_IN = ROOT / "tests" / "stand_in_bin" / "conda"

_IMPORT_UNDER_THE_CONFTEST = """
import runpy, shutil
runpy.run_path("tests/conftest.py")
found = shutil.which("conda") or shutil.which("mamba")
assert found, "the conftest left no conda on PATH"
import agent.mcp_server
print(found)
"""


def test_the_server_imports_under_the_suite_with_no_conda_on_path(tmp_path):
    env = {**os.environ, "PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)}
    r = subprocess.run([sys.executable, "-c", _IMPORT_UNDER_THE_CONFTEST], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    found = Path(r.stdout.strip().splitlines()[-1])
    assert found in (STAND_IN, ROOT / ".miniforge" / "condabin" / "conda"), found


def test_the_stand_in_runs_nothing_and_says_so():
    assert os.access(STAND_IN, os.X_OK), "the stand-in must be executable to be found on PATH"
    r = subprocess.run([str(STAND_IN), "create", "-n", "x"], capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and not r.stdout
    assert "stand-in" in r.stderr and "nothing was run" in r.stderr
