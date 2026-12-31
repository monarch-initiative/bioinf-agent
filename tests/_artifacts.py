"""Reading this machine's REAL state from a test, safely.

A few checks are only meaningful against what this machine actually holds: the host
conda envs setup built, and the user's own `projects_access.yaml`. On a developer
machine they are there; on a fresh clone and in CI they are empty or absent. A test
that reads them directly errors in CI, and a test that parametrizes over an empty
listing passes having checked nothing.

So every such read goes through here, and "they are not here" is a VISIBLE SKIP rather
than an error or a silent pass. Anything that must hold on every machine belongs in a
committed fixture instead.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

#: The machine's real zones. `conftest` captures them before it redirects every zone at
#: a sandbox, and hands them over through the environment — asking the resolver at this
#: point would return the sandbox, and every check here would silently become a no-op
#: against an empty directory.
#:
#: This is the one place in the suite that deliberately reads outside the sandbox, and
#: it only ever READS: a test that writes into the real workspace is a test that
#: pollutes the user's audit trail.
CONDA_ENVS = Path(os.environ["BIOINF_REAL_ENVS"])
#: The config home is the fixed machine-level dotdir, not the workspace; following it
#: here is what keeps the access-file checks from skipping as "not configured" on a
#: fully configured machine.
PROJECTS_ACCESS = Path(os.environ["BIOINF_REAL_PROJECTS_ACCESS"])


def real_dir_or_skip(path: Path, what: str) -> Path:
    """`path` if it exists and is non-empty, else a skip that names what to run.

    The skip has to say WHICH machine state is missing and how to produce it, so a
    skip on a fully bootstrapped machine points at the path it looked in.
    """
    if not path.is_dir() or not any(path.iterdir()):
        pytest.skip(f"{path} is empty — {what}")
    return path
