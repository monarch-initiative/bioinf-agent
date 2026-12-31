"""
L14 cheat-guards — the sbatch leg's parsing and validation surface (agent/skills/
submit_workflow.py), shared by run_production_pipeline and the reference-data
download job:

  - the remote run directory is validated (abs path, no `..`, no shell metachars)
    BEFORE any I/O
  - the `sbatch --parsable` parser extracts job_ids from clean and federated stdouts
    and refuses anything else with the raw stdout surfaced
  - the one cancellation (`scancel_via_ssh`, a proof on the cluster at its time limit):
    one hop of a literal shape naming one job, and an id that is not the digits sbatch
    returns is refused before any ssh
"""
from __future__ import annotations

import pytest

from agent.skills import submit_workflow


class TestWorkflowDirValidator:
    @pytest.mark.integration
    @pytest.mark.parametrize("good", [
        "/work/u/demo/run_001",
        "/work/u/demo/run_001/",
        "/x",
    ])
    def test_accepts_good_dirs(self, good):
        assert submit_workflow._validate_workflow_dir(good).startswith("/")

    @pytest.mark.integration
    @pytest.mark.parametrize("bad", [
        "relative/path",
        "/work/../etc/shadow",
        "/work/u/demo$(id)",
        "/work/u/demo;rm",
        "/work/u/demo & evil",
        "",
        "/work with spaces/x",
        "/path/with\nnewline",
        "/path|pipe",
    ])
    def test_refuses_bad_dirs(self, bad):
        with pytest.raises(ValueError):
            submit_workflow._validate_workflow_dir(bad)

class TestSbatchParsableParser:
    @pytest.mark.integration
    @pytest.mark.parametrize("stdout,want", [
        ("12345\n",          "12345"),
        ("12345;rc1",        "12345"),
        ("123456789012\n",   "123456789012"),
        ("  98765  \n",      "98765"),
        ("Welcome to the cluster\nmodule: loaded defaults\n4242;rc1\n", "4242"),   # a login banner first
    ])
    def test_extracts_job_id(self, stdout, want):
        assert submit_workflow._parse_sbatch_parsable(stdout) == want

    @pytest.mark.integration
    @pytest.mark.parametrize("bad", [
        "",
        "Submitted batch job 12345\n",
        "abc",
        "0".rjust(13, "9"),   # 13-digit (over the cap)
        "12345garbage",
    ])
    def test_refuses_unparseable(self, bad):
        assert submit_workflow._parse_sbatch_parsable(bad) is None


class TestScancel:
    ENV = {"name": "hpc", "type": "ssh", "host": "h.example.edu", "user": "u"}

    @pytest.fixture
    def ssh(self, monkeypatch):
        seen: list = []

        def fake_run(argv, **kw):
            seen.append(argv)

            class P:
                stdout, stderr, returncode = "", "", 0
            return P()
        monkeypatch.setattr(submit_workflow.subprocess, "run", fake_run)
        return seen

    @pytest.mark.integration
    def test_it_is_one_hop_naming_one_job(self, ssh):
        assert submit_workflow.scancel_via_ssh(self.ENV, "4242") == {"cancelled": "4242"}
        assert ssh == [["ssh", "-n", "-o", "BatchMode=yes", "u@h.example.edu", "bash -lc 'echo; scancel 4242'"]]

    @pytest.mark.integration
    @pytest.mark.parametrize("bad", ["4242; rm -rf /", "", "42_1", "4242 4243", "-u", "$(id)", None, 4242])
    def test_an_id_that_is_not_the_digits_sbatch_returns_never_reaches_ssh(self, ssh, bad):
        out = submit_workflow.scancel_via_ssh(self.ENV, bad)
        assert (out["outcome"], out["code"]) == ("refused", "submit.scancel_bad_job_id"), out
        assert ssh == []
