"""
L14 cheat-guards — where a cluster launch stages the run directory it uploads.

`run_production_pipeline` writes the run directory it sends to the cluster under
`transfer.staging_dir("cluster_render_staging")` first. Globus Connect Personal only
scans its Accessible Folders (default $HOME) and refuses a system temp dir, so that
staging lives in the workspace scratch zone, never in tempfile.gettempdir().
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from agent.skills import transfer, workspace


@pytest.mark.integration
def test_the_cluster_staging_dir_is_under_the_scratch_zone_not_system_temp():
    """The zone is checked, not the absolute prefix: under test the workspace IS
    redirected into pytest's tmp_path, which lives under the system temp dir. What keeps
    the REAL workspace Globus-readable is the $HOME guard that setup and the doctor
    share — tests/test_workspace_resolution.py::test_home_containment_is_one_implementation."""
    stage = transfer.staging_dir("cluster_render_staging").resolve()
    sys_tmp = Path(tempfile.gettempdir()).resolve()
    assert stage != sys_tmp and stage.parent != sys_tmp, \
        f"staging {stage} is a bare system temp dir — Globus refuses to scan it"
    assert stage.is_relative_to(workspace.scratch_dir()), \
        f"staging {stage} is outside the workspace scratch zone"
