"""
L14 cheat-guards — run_production_pipeline, the production verb for a RENDERED pipeline.

The verb copies a rendered pipeline directory into `run_dir` on the env named, makes the
caller's samplesheet its samples.csv, checks the images and every bound path AT THE
LOCUS and the references against the build, then launches the one way a rendered
pipeline runs (sbatch launcher.sh / nextflow run -profile local). Pure/surface tests —
no real docker, no ssh: every remote probe is a fake that records what it was asked.

They pin:
  - the gates before anything is copied: unknown pipeline, a directory whose proof did
    not pass (the one a failed proof run leaves in the scratch zone), unsafe run_dir, the
    authorization wall (upload AND exec; never common_data / container zones), a
    parent that does not exist, the samplesheet's columns and path cells, an unknown
    or unsafe params override, a missing image, a missing bound path
  - the run directory contract: first launch copies + requires a samplesheet; a
    directory that exists holding nothing the launch writes (the granted directory
    itself) is filled, its other files left alone; the same render again re-launches
    without copying and refuses a second samplesheet; an earlier render of the same
    pipeline is refreshed in place (the changed files rewritten, the run's own kept) and
    resumed, unless a hand-edited file would be written over; another pipeline in the
    directory, or a name the launch writes, is refused; the template itself is never run in
  - the launch: the exact nextflow line locally (overrides on the line), the sbatch
    tokens on the cluster, the manifest, the follow-up
  - the data pins: a rebound reference launches as `degraded`, a matching one proven
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
import yaml

from agent.skills import run_production, workspace
from agent.skills.pipeline_render import MANIFEST_PATH, RECORD_PATH, parse_manifest, render_pipeline_dir
from pipeline_fixtures import FakeCluster as _Remote
from pipeline_fixtures import proof_of, proven, rnaseq_record


@pytest.fixture(autouse=True)
def _proof_is_faked(monkeypatch):
    """The render ends with a proof run (docker + nextflow); these tests pin the render
    and the record, so the proof is stood in for."""
    from pipeline_fixtures import fake_proof
    fake_proof(monkeypatch)


# ===========================================================================
# Fixtures: a rendered pipeline in the pipelines zone, a samplesheet, access files
# ===========================================================================

def _render(tmp_path: Path, name: str = "rnaseq_counts", *, compute_env=None, sif_paths=None,
            samples=None, sized=None, inputs=None, overwrite=False) -> Path:
    """A built pipeline under the (sandboxed) pipelines zone, generated from the fixture
    description and carrying its passed proof; `inputs` are the shared files anchored
    when it was built."""
    record = proven(rnaseq_record(
        samples, name=name, sized=sized, inputs=inputs,
        sif_paths=sif_paths, compute_env=compute_env,
        modules=["apptainer/1.5.0", "nextflow/25.04.7"] if compute_env else None,
        local_runtime=_local_runtime(tmp_path)))
    out = workspace.pipelines_dir() / name
    render_pipeline_dir(record, out, overwrite=overwrite)
    return out


def _local_runtime(tmp_path: Path):
    from agent.skills.pipeline_record import LocalRuntime
    act = tmp_path / "activate.sh"
    act.write_text("export PATH=/nowhere:$PATH\n")
    return LocalRuntime(activate=str(act), nextflow="/nowhere/nextflow")


def _refs(tmp_path: Path) -> dict:
    """The fixture's shared references live under /data, which this machine must never
    grow: a local run binds these instead, through the params override. They sit in one
    folder, `refs/`, which `_local_access` grants the project for a job to read."""
    idx = tmp_path / "refs" / "idx"; idx.mkdir(parents=True, exist_ok=True)
    (idx / "chr22.1.ht2").write_text("ht2")
    gtf = tmp_path / "refs" / "chr22.gtf"
    if not gtf.exists():
        gtf.write_text("chr22\tgene\n")
    return {"hisat2_index": str(idx / "chr22"), "gtf": str(gtf)}


def _sheet(tmp_path: Path, reads: list[str], name="samples.csv") -> str:
    p = tmp_path / name
    rows = ["sample,reads"] + [f"s{i},{r}" for i, r in enumerate(reads)]
    p.write_text("\n".join(rows) + "\n")
    return str(p)


def _write(tmp_path: Path, data: dict) -> str:
    p = tmp_path / "projects_access.yaml"
    p.write_text(yaml.safe_dump(data))
    return str(p)


def _local_access(tmp_path: Path, granted_dir: str, perms=("file_name_only", "upload", "download", "exec"),
                  pipelines_zone: str | None = None) -> str:
    env = {"name": "laptop", "type": "local", "container_upload_target": None}
    if pipelines_zone:
        env["agent_pipelines_target"] = {"path": pipelines_zone,
                                         "permissions": ["file_name_only", "upload", "download", "exec"],
                                         "description": "runs"}
    return _write(tmp_path, {
        "compute_envs": [env],
        "projects": [{"name": "demo", "compute_envs": ["laptop"],
                      "directories": [{"env": "laptop", "path": granted_dir, "permissions": list(perms),
                                       "description": "x"},
                                      {"env": "laptop", "path": str(tmp_path / "refs"), "permissions": ["exec"],
                                       "description": "the references a run reads"}]}],
    })


def _ssh_access(tmp_path: Path) -> str:
    env = {"name": "hpc", "type": "ssh", "host": "h.example.edu", "user": "u",
           "apptainer_module": "apptainer/1.5.0", "nextflow_module": "nextflow/25.04.7",
           "container_upload_target": {"path": "/work/containers", "permissions": ["upload"]},
           "agent_pipelines_target": {"path": "/work/pipelines",
                                      "permissions": ["file_name_only", "upload", "download", "exec"]}}
    return _write(tmp_path, {
        "compute_envs": [env],
        "projects": [{"name": "demo", "compute_envs": ["hpc"],
                      "directories": [{"env": "hpc", "path": "/work/demo", "permissions": ["upload", "exec"],
                                       "description": "x"},
                                      {"env": "hpc", "path": "/data", "permissions": ["exec"],
                                       "description": "the data a run reads"}]}],
    })


class _FakeJobManager:
    def __init__(self):
        self.calls = []
        self.running_in = ""        # a run directory a job of ours is still running in

    def list_jobs(self, include_terminated=True):
        return ([{"job_id": "pipeline_x", "state": "running", "working_dir": self.running_in}]
                if self.running_in else [])

    def start(self, command, env_name="", job_id="", working_dir="", tool=""):
        self.calls.append({"command": command, "job_id": job_id, "working_dir": working_dir, "tool": tool})
        return {"job_id": job_id or "j1", "state": "running"}


@pytest.fixture
def local_ok(monkeypatch):
    """Docker present, every image present, every path present: the laptop happy path."""
    import agent.mcp_server as ms
    monkeypatch.setattr(ms, "_check_docker_available", lambda: None)
    monkeypatch.setattr(run_production, "_docker_image_present", lambda image: True)


def _run_local(tmp_path, pipeline, run_dir, *, samplesheet="", params=None, access=None, jm=None, refs=True):
    overrides = {**(_refs(tmp_path) if refs else {}), **(params or {})}
    return run_production.run_production_pipeline(
        project_name="demo", compute_env_name="laptop", pipeline=pipeline, run_dir=str(run_dir),
        samplesheet=samplesheet, params=overrides, access_path=access, _job_manager=jm or _FakeJobManager())


# ===========================================================================
# Gates before anything is copied
# ===========================================================================

class TestGates:
    @pytest.mark.integration
    def test_unknown_pipeline_refused_with_what_is_built(self, tmp_path, local_ok):
        _render(tmp_path, "have")
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "nope", d / "run1", access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "refused" and r["code"] == "run_production.no_built_pipeline"
        assert r["built_pipelines"] == ["have"]

    @pytest.mark.integration
    @pytest.mark.parametrize("verdict", [None, "failed", "timed_out"])
    def test_a_directory_whose_proof_did_not_pass_is_not_a_built_pipeline(self, tmp_path, local_ok, verdict):
        """CHEAT GUARD LEVEL: L5.g. A build writes its files into the scratch zone to prove
        them and keeps that directory when the proof fails: every generated file is in it,
        and naming its path must not launch it."""
        from agent.skills import pipeline_proof
        _render(tmp_path, "have")
        record = rnaseq_record(name="unproven", local_runtime=_local_runtime(tmp_path))
        if verdict:
            record.proof = proof_of(record, verdict)
        _, left = pipeline_proof.new_proof_dir("unproven")
        render_pipeline_dir(record, left)
        d = tmp_path / "proj"; d.mkdir()
        jm = _FakeJobManager()
        r = _run_local(tmp_path, str(left), d / "run1", access=_local_access(tmp_path, str(d)), jm=jm)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.pipeline_not_proven"), r
        assert r["built_pipelines"] == ["have"] and "build again" in r["remedy"]
        assert jm.calls == [] and not (d / "run1").exists()

    @pytest.mark.integration
    def test_no_tool_can_ask_for_the_launch_of_an_unproven_directory(self):
        """`proving` is the build's own proof run and nothing else: the tool does not take it."""
        import asyncio
        import inspect

        from agent.mcp_server import mcp
        tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "run_production_pipeline")
        assert "proving" not in ((getattr(tool, "parameters", None) or {}).get("properties") or {})
        assert inspect.signature(run_production.run_production_pipeline).parameters["proving"].default is False

    @pytest.mark.integration
    @pytest.mark.parametrize("bad", ["relative/run", "/run;rm -rf /", "/run dir"])
    def test_unsafe_run_dir_refused(self, tmp_path, local_ok, bad):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", bad, access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "refused" and r["code"] == "run_production.refused"

    @pytest.mark.integration
    def test_unauthorized_dir_refused_as_a_refusal(self, tmp_path, local_ok):
        _render(tmp_path)
        granted = tmp_path / "granted"; granted.mkdir()
        other = tmp_path / "other"; other.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", other / "run1", access=_local_access(tmp_path, str(granted)))
        assert r["outcome"] == "refused" and r["code"] == "run_production.refused"
        assert "not authorized" in r["error"]

    @pytest.mark.integration
    def test_upload_only_dir_refused_for_exec(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1",
                       access=_local_access(tmp_path, str(d), perms=("file_name_only", "upload")))
        assert r["outcome"] == "refused" and "exec" in r["error"]

    @pytest.mark.integration
    def test_a_reference_zone_is_not_a_run_directory(self, tmp_path, local_ok):
        _render(tmp_path)
        common = tmp_path / "common"; common.mkdir()
        ap = _write(tmp_path, {
            "compute_envs": [{"name": "laptop", "type": "local", "container_upload_target": None,
                              "agent_common_data_target": {"path": str(common),
                                                           "permissions": ["file_name_only", "upload", "download", "exec"]}}],
            "projects": [{"name": "demo", "compute_envs": ["laptop"], "directories": []}]})
        r = _run_local(tmp_path, "rnaseq_counts", common / "run1", access=ap)
        assert r["code"] == "run_production.run_dir_zone"

    @pytest.mark.integration
    def test_a_run_dir_whose_parent_is_missing_is_created_under_the_grant(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        run_dir = d / "not_yet" / "run1"
        r = _run_local(tmp_path, "rnaseq_counts", run_dir, samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "proven" and r["code"] == "run_production.local_launched", r
        assert (run_dir / "main.nf").is_file() and (run_dir / "samples.csv").is_file()

    @pytest.mark.integration
    def test_a_run_dir_outside_the_grant_is_never_created(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        run_dir = tmp_path / "elsewhere" / "run1"
        r = _run_local(tmp_path, "rnaseq_counts", run_dir, samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "refused" and r["code"] == "run_production.refused"
        assert not run_dir.parent.exists()

    @pytest.mark.integration
    def test_the_first_launch_needs_a_samplesheet(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=_local_access(tmp_path, str(d)))
        assert r["code"] == "run_production.samplesheet_required"
        assert not (d / "run1" / "main.nf").exists()

    @pytest.mark.integration
    def test_samplesheet_missing_a_column_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        bad = tmp_path / "bad.csv"; bad.write_text("sample,fastq\ns1,/x.fq\n")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(bad),
                       access=_local_access(tmp_path, str(d)))
        assert r["code"] == "run_production.samplesheet_columns" and r["required_columns"] == ["sample", "reads"]

    @pytest.mark.integration
    def test_samplesheet_relative_path_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, ["data/r1.fq"]),
                       access=_local_access(tmp_path, str(d)))
        assert r["code"] == "run_production.samplesheet_relative_path"

    @pytest.mark.integration
    @pytest.mark.parametrize("sample", ["WT rep1", "../escape", "s0;touch $HOME/x", ".hidden"])
    def test_a_sample_name_that_cannot_name_a_directory_is_refused(self, tmp_path, local_ok, sample):
        """`sample` names results/<sample>/ and is pasted into commands (`> ${meta.sample}.counts.tsv`):
        a space breaks the command, `..` writes outside results/, `;` runs a second command."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        sheet = tmp_path / "bad.csv"
        sheet.write_text(f'sample,reads\n{sample},{fq}\n')
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(sheet),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.samplesheet_unsafe_cell"), r
        assert "starting with a letter or digit" in r["error"], r
        assert not (d / "run1").exists(), "refused before anything was copied"

    @pytest.mark.integration
    @pytest.mark.parametrize("saved", [
        "\ufeffsample,reads\ns1,{fq}\n",
        "sample,reads\r\ns1,{fq}\r\n",
        "\ufeffsample,reads\r\ns1,{fq}\r\n",
        "sample,reads\rs1,{fq}\r",
        "sample,reads\ns1,{fq}",
        "sample,reads\n\ns1,{fq}\n\n\n",
    ], ids=["byte_order_mark", "windows_lines", "mark_and_windows_lines", "old_mac_lines", "no_last_newline",
            "blank_lines"])
    def test_a_sheet_as_a_spreadsheet_saves_it_runs_as_plain_lines(self, tmp_path, local_ok, saved):
        """A byte-order mark, Windows or old-Mac line endings, no newline after the last
        row: Nextflow's reader drops them, and a script that reads the run's samples.csv
        itself did not (a carriage return ended every row's last value, and a row with
        no newline after it was never read). The run's own samples.csv is the sheet as
        the launch read it, whatever the file given held around the values."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        sheet = tmp_path / "excel.csv"
        sheet.write_bytes(saved.format(fq=fq).encode("utf-8"))
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(sheet),
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "proven", r
        assert (d / "run1" / "samples.csv").read_bytes() == f"sample,reads\ns1,{fq}\n".encode()
        assert sheet.read_bytes() == saved.format(fq=fq).encode("utf-8"), "the file given is not touched"

    @pytest.mark.integration
    def test_a_sheet_that_is_not_utf8_text_is_refused_with_how_to_save_it(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        sheet = tmp_path / "unicode_text.csv"
        sheet.write_bytes(f"sample,reads\ns1,{fq}\n".encode("utf-16"))
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(sheet),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.samplesheet_not_utf8"), r
        assert "CSV UTF-8" in r["remedy"] and not (d / "run1").exists()

    @pytest.mark.integration
    def test_a_relaunch_rewrites_a_held_sheet_a_spreadsheet_saved_and_leaves_a_plain_one(self, tmp_path, local_ok):
        """The run's samples.csv was edited in place with a spreadsheet: the next launch
        writes it back as plain lines, once, and says so."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        (d / "run1" / "samples.csv").write_bytes(f"\ufeffsample,reads\r\nedited,{fq}\r\n".encode("utf-8"))
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert again["outcome"] == "proven" and again["files_rewritten"] == ["samples.csv"], again
        assert (d / "run1" / "samples.csv").read_bytes() == f"sample,reads\nedited,{fq}\n".encode()
        once = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert once["outcome"] == "proven" and once["files_rewritten"] == [], once

    @pytest.mark.integration
    @pytest.mark.parametrize("row,code", [
        ('"s1",{fq}', "samplesheet_unsafe_cell"),
        ("s1, {fq}", "samplesheet_unsafe_cell"),
        ("s1,{fq} ", "samplesheet_unsafe_cell"),
        ("s1,{fq},extra", "samplesheet_malformed"),
        ("s1", "samplesheet_malformed"),
        ("s1,{fq},", "samplesheet_malformed"),
    ], ids=["quoted", "padded", "trailing_space", "extra_field", "missing_field", "empty_column_name"])
    def test_a_sheet_nextflow_reads_differently_is_refused(self, tmp_path, local_ok, row, code):
        """Nextflow's splitCsv(header: true) keeps quotes and spaces in the value, drops
        a row's extra fields and reads a missing one as empty; Python's csv unquotes,
        and a gate that read the sheet that way would pass what the run then breaks on."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        sheet = tmp_path / "odd.csv"
        head = "sample,reads," if row.endswith(",") else "sample,reads"
        sheet.write_text(head + "\n" + row.format(fq=fq) + "\n")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(sheet),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("refused", f"run_production.{code}"), r
        assert not (d / "run1").exists()

    @pytest.mark.integration
    def test_a_relaunch_holds_its_own_samplesheet_to_the_same_rules(self, tmp_path, local_ok):
        """A re-launch runs the samples.csv already in the run directory; a path in it
        that is not there is refused as it would be on a first launch."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        (d / "run1" / "samples.csv").write_text(f"sample,reads\nS9,{d}/nowhere/r9.fq\n")
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert again["outcome"] == "refused" and "r9.fq" in again["error"], again

    @pytest.mark.integration
    @pytest.mark.parametrize("outdir", ["{elsewhere}", "../../elsewhere"])
    def test_results_published_outside_the_grant_are_refused(self, tmp_path, local_ok, outdir):
        """outdir is where the job writes; outside the run directory it needs the
        grant a run directory needs, whether named absolutely or with `..`."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"outdir": outdir.format(elsewhere=tmp_path / "elsewhere")},
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "refused" and "elsewhere" in r["error"], r
        assert not (d / "run1").exists()

    @pytest.mark.integration
    def test_results_outside_the_run_need_exec_only_and_name_the_outdir(self, tmp_path, local_ok):
        """The job writes the results; nothing is uploaded there. An exec-only grant is
        enough, and a grant without exec is refused naming the outdir."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        out = tmp_path / "out"; out.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        for perms, ok in ((["exec"], True), (["download"], False)):
            ap = _write(tmp_path, {
                "compute_envs": [{"name": "laptop", "type": "local", "container_upload_target": None}],
                "projects": [{"name": "demo", "compute_envs": ["laptop"], "directories": [
                    {"env": "laptop", "path": str(d), "permissions": ["upload", "exec"], "description": "x"},
                    {"env": "laptop", "path": str(tmp_path / "refs"), "permissions": ["exec"], "description": "x"},
                    {"env": "laptop", "path": str(out), "permissions": perms, "description": "x"}]}]})
            run = d / f"run_{perms[0]}"
            r = _run_local(tmp_path, "rnaseq_counts", run, samplesheet=_sheet(tmp_path, [str(fq)]),
                           params={"outdir": str(out / perms[0])}, access=ap)
            assert r.get("success", False) is ok, r
            if not ok:
                assert str(out / perms[0]) in r["error"] and "main.nf" not in r["error"], r

    @pytest.mark.integration
    def test_results_in_the_reference_data_zone_are_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        common = tmp_path / "common"; common.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _write(tmp_path, {
            "compute_envs": [{"name": "laptop", "type": "local", "container_upload_target": None,
                              "agent_common_data_target": {"path": str(common),
                                                           "permissions": ["upload", "download", "exec"]}}],
            "projects": [{"name": "demo", "compute_envs": ["laptop"], "directories": [
                {"env": "laptop", "path": str(d), "permissions": ["upload", "exec"], "description": "x"}]}]})
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"outdir": str(common / "results")}, access=ap)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.outdir_zone"), r

    @pytest.mark.integration
    def test_an_empty_outdir_is_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"outdir": ""}, access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.outdir_empty"), r
        assert not (d / "run1").exists()

    @pytest.mark.integration
    def test_the_results_path_reported_is_where_the_run_writes(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"outdir": str(d / "shared_results")}, access=_local_access(tmp_path, str(d)))
        assert r["success"] and r["follow_up"]["results"] == f"{d / 'shared_results'}/", r["follow_up"]

    @pytest.mark.integration
    def test_a_bound_path_that_is_not_there_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(d / "gone.fq")]),
                       access=_local_access(tmp_path, str(d)))
        assert r["code"] == "run_production.inputs_missing" and str(d / "gone.fq") in r["missing_inputs"]

    @pytest.mark.integration
    def test_unknown_and_unsafe_param_overrides_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("@r\nA\n+\nF\n")
        ap = _local_access(tmp_path, str(d))
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"not_a_param": 1}, access=ap)
        assert r["code"] == "run_production.unknown_param" and "stranded" in r["params"]
        assert "hisat2_index" in r["params"] and "samplesheet" not in r["params"]
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"stranded": "yes; rm -rf /"}, access=ap)
        assert r["code"] == "run_production.unsafe_param_value"
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"samplesheet": "/elsewhere.csv"}, access=ap)
        assert r["code"] == "run_production.unknown_param"

    @pytest.mark.integration
    def test_a_missing_docker_image_refused_before_any_copy(self, tmp_path, monkeypatch):
        import agent.mcp_server as ms
        monkeypatch.setattr(ms, "_check_docker_available", lambda: None)
        monkeypatch.setattr(run_production, "_docker_image_present", lambda image: False)
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["code"] == "run_production.image_missing"
        assert "docker load" in r["remedy"] and not (d / "run1").exists()


# ===========================================================================
# The laptop: copy, launch, manifest; re-launch in the same directory
# ===========================================================================

class TestLocalLaunch:
    @pytest.mark.integration
    def test_copies_the_render_and_launches_nextflow_with_the_override(self, tmp_path, local_ok):
        pdir = _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        jm = _FakeJobManager()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"stranded": "yes"}, access=_local_access(tmp_path, str(d)), jm=jm)
        # launched; and said so: the proof never ran stranded=yes
        assert (r["outcome"], r["code"]) == ("degraded", "run_production.values_unproven"), r
        run = d / "run1"
        for rel in ("main.nf", "nextflow.config", "params.yaml", "launcher.sh", "samples.csv", MANIFEST_PATH):
            assert (run / rel).is_file(), rel
        assert (run / "samples.csv").read_text().startswith("sample,reads\ns0,")
        assert (pdir / "samples.csv").read_text() != (run / "samples.csv").read_text()   # ours, not the example
        call = jm.calls[0]
        assert call["working_dir"] == str(run) and call["tool"] == "run_production_pipeline"
        assert call["command"].endswith("nextflow run main.nf -profile local -params-file params.yaml -resume")
        # YAML 1.1 (Nextflow's reader) takes a bare `yes` as a boolean: the word is quoted
        assert "\nstranded: 'yes'\n" in (run / "params.yaml").read_text()
        assert call["command"].startswith("source ")
        assert r["params"]["stranded"] == "yes" and r["reused_run_dir"] is False
        assert Path(r["manifest_path"]).is_file()
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["pipeline"] == "rnaseq_counts" and manifest["samplesheet"]["rows"] == 1
        assert manifest["params_overridden"]["stranded"] == "yes"
        assert "check_job" in r["follow_up"]["poll"]

    @pytest.mark.integration
    def test_launch_params_ride_the_command_line_and_leave_params_yaml_alone(self, tmp_path, local_ok):
        """A value for THIS launch only goes on the launcher's line (`--key value`), where
        Nextflow lets it win over params.yaml for that run; the run directory keeps its
        defaults, and the manifest says which values rode the line."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        jm = _FakeJobManager()
        r = run_production.run_production_pipeline(
            project_name="demo", compute_env_name="laptop", pipeline="rnaseq_counts", run_dir=str(d / "run1"),
            samplesheet=_sheet(tmp_path, [str(fq)]), params=_refs(tmp_path), launch_params={"stranded": "yes"},
            access_path=_local_access(tmp_path, str(d)), _job_manager=jm)
        assert r["code"] == "run_production.values_unproven", r       # the proof never ran stranded=yes
        assert jm.calls[0]["command"].endswith("-params-file params.yaml -resume --stranded yes")
        assert "\nstranded: reverse\n" in (d / "run1" / "params.yaml").read_text()   # the directory's own default
        assert r["params"]["stranded"] == "yes" and r["launch_params"] == {"stranded": "yes"}
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["launch_params"] == {"stranded": "yes"} and "stranded" not in manifest["params_overridden"]
        bad = run_production.run_production_pipeline(
            project_name="demo", compute_env_name="laptop", pipeline="rnaseq_counts", run_dir=str(d / "run2"),
            samplesheet=_sheet(tmp_path, [str(fq)]), params=_refs(tmp_path), launch_params={"not_a_param": 1},
            access_path=_local_access(tmp_path, str(d)), _job_manager=jm)
        assert bad["code"] == "run_production.unknown_param"

    @pytest.mark.integration
    def test_a_value_the_proof_never_ran_is_named_beside_the_launch(self, tmp_path, local_ok):
        """The build's proof ran stranded=reverse only: a launch in another mode is a
        legitimate run of a pipeline that was never proven in it, and the result says so
        (paths and sample names are not modes and are never named)."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       params={"stranded": "yes"}, access=ap)
        assert (r["outcome"], r["code"]) == ("degraded", "run_production.values_unproven"), r
        assert r["value_check"] == {"status": "checked", "new_samplesheet_values": [],
                                    "unproven": [{"param": "stranded", "values": ["yes"], "proven": ["reverse"]}]}
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["value_check"] == r["value_check"]
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)     # the run's own params.yaml
        assert again["code"] == "run_production.values_unproven"
        same = _run_local(tmp_path, "rnaseq_counts", d / "run2", samplesheet=_sheet(tmp_path, [str(fq)]), access=ap)
        assert same["outcome"] == "proven" and same["value_check"] == {
            "status": "checked", "unproven": [], "new_samplesheet_values": []}

    @pytest.mark.integration
    def test_a_samplesheet_value_the_builds_rows_did_not_hold_is_listed_and_marks_nothing(self):
        """A seed, an accession, a condition: a per-sample value is what a samplesheet is
        for. It is listed in the answer; only a SHARED value the proof never ran marks
        the launch."""
        launched = {"outcome": "proven", "code": "run_production.local_launched", "job_id": "j"}
        clean = {"status": "verified"}
        listed = run_production._disclose(launched, clean, {
            "status": "checked", "unproven": [],
            "new_samplesheet_values": [{"param": "seed", "values": ["7"], "proven": ["1"]}]})
        assert (listed["outcome"], listed["code"]) == ("proven", "run_production.local_launched")
        assert listed["value_check"]["new_samplesheet_values"][0]["param"] == "seed"
        shared = run_production._disclose(launched, clean, {
            "status": "checked", "new_samplesheet_values": [],
            "unproven": [{"param": "stranded", "values": ["yes"], "proven": ["reverse"]}]})
        assert (shared["outcome"], shared["code"]) == ("degraded", "run_production.values_unproven")

    @pytest.mark.integration
    def test_the_same_directory_again_relaunches_without_copying(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        sheet = _sheet(tmp_path, [str(fq)])
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=sheet, access=ap)["success"]
        (d / "run1" / "samples.csv").write_text("sample,reads\nedited," + str(fq) + "\n")
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert again["outcome"] == "proven" and again["reused_run_dir"] is True
        assert (d / "run1" / "samples.csv").read_text().startswith("sample,reads\nedited")   # untouched
        changed = _run_local(tmp_path, "rnaseq_counts", d / "run1", params={"stranded": "no"}, access=ap)
        assert changed["files_rewritten"] == ["params.yaml"]
        assert "\nstranded: 'no'\n" in (d / "run1" / "params.yaml").read_text()

    @pytest.mark.integration
    def test_a_relaunch_given_a_samplesheet_replaces_the_runs_own_and_says_what_changed(self, tmp_path, local_ok):
        """A sample failed, or a row was wrong: the corrected sheet goes to the SAME run
        directory, where -resume reuses every row that did not change. The launch writes
        it over the run's samples.csv and says, by sample, what it changed."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = [d / f"r{i}.fq" for i in range(4)]
        for f in fq:
            f.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq[0]), str(fq[1])]),
                          access=ap)["success"]
        fixed = tmp_path / "fixed.csv"
        fixed.write_text(f"sample,reads\ns0,{fq[0]}\ns1,{fq[2]}\ns2,{fq[3]}\n")      # s1 corrected, s2 new
        jm = _FakeJobManager()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(fixed), access=ap, jm=jm)
        assert r["outcome"] == "proven" and r["reused_run_dir"] is True, r
        assert (d / "run1" / "samples.csv").read_text() == fixed.read_text()
        assert r["files_rewritten"] == ["samples.csv"] and r["files_copied"] == []
        assert r["samplesheet"] == {"source": str(fixed), "rows": 3, "columns": ["sample", "reads"],
                                    "replaced": {"kept": 1, "changed": 1, "added": 1, "dropped": 0,
                                                 "samples_changed": ["s1"], "samples_added": ["s2"],
                                                 "samples_dropped": []}}
        assert json.loads(Path(r["manifest_path"]).read_text())["samplesheet"] == r["samplesheet"]
        assert jm.calls[0]["command"].endswith("-params-file params.yaml -resume")

        dropped = tmp_path / "dropped.csv"
        dropped.write_text(f"sample,reads\ns1,{fq[2]}\ns2,{fq[3]}\n")                # the failing sample left out
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(dropped), access=ap)
        assert r["samplesheet"]["replaced"] == {"kept": 2, "changed": 0, "added": 0, "dropped": 1,
                                                "samples_changed": [], "samples_added": [], "samples_dropped": ["s0"]}
        same = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(dropped), access=ap)
        assert same["files_rewritten"] == [] and same["samplesheet"]["replaced"]["kept"] == 2
        # no row left as it was, and still this run: one sample corrected, the other left out
        one = tmp_path / "one.csv"
        one.write_text(f"sample,reads\ns1,{fq[1]}\n")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(one), access=ap)
        assert r["outcome"] == "proven", r
        assert r["samplesheet"]["replaced"] == {"kept": 0, "changed": 1, "added": 0, "dropped": 1,
                                                "samples_changed": ["s1"], "samples_added": [], "samples_dropped": ["s2"]}

    @pytest.mark.integration
    def test_a_samplesheet_naming_none_of_the_runs_samples_is_another_run(self, tmp_path, local_ok):
        """Nothing of a run can be reused for samples it never held, and their results
        would land beside the first cohort's: that is a new run directory's job."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        held = (d / "run1" / "samples.csv").read_text()
        other = tmp_path / "other.csv"
        other.write_text(f"sample,reads\nX1,{fq}\nX2,{fq}\n")
        jm = _FakeJobManager()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(other), access=ap, jm=jm)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.samplesheet_of_another_run"), r
        assert "names none of its 1 sample(s)" in r["error"] and "new run directory" in r["remedy"]
        assert (d / "run1" / "samples.csv").read_text() == held and jm.calls == []

    @pytest.mark.integration
    def test_a_relaunchs_new_samplesheet_is_held_to_a_first_launchs_rules_before_it_is_written(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        held = (d / "run1" / "samples.csv").read_text()
        for text, code in ((f"sample,reads\ns0,{d}/nowhere/r9.fq\n", "run_production.inputs_missing"),
                           ("sample\ns0\n", "run_production.samplesheet_columns"),
                           (f"sample,reads\ns0,{fq}\ns0,{fq}\n", "run_production.samplesheet_sample_ids")):
            bad = tmp_path / "bad.csv"
            bad.write_text(text)
            jm = _FakeJobManager()
            r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=str(bad), access=ap, jm=jm)
            assert (r["outcome"], r["code"]) == ("refused", code), r
            assert (d / "run1" / "samples.csv").read_text() == held and jm.calls == []

    @pytest.mark.integration
    def test_a_run_directory_that_lost_its_samplesheet_takes_one_or_asks_for_it(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        sheet = _sheet(tmp_path, [str(fq)])
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=sheet, access=ap)["success"]
        (d / "run1" / "samples.csv").unlink()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert r["code"] == "run_production.samplesheet_required" and "samplesheet=<local CSV>" in r["remedy"]
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=sheet, access=ap)
        assert r["outcome"] == "proven" and (d / "run1" / "samples.csv").read_text() == Path(sheet).read_text()
        assert r["samplesheet"]["replaced"] == {"kept": 0, "changed": 0, "added": 1, "dropped": 0,
                                                "samples_changed": [], "samples_added": ["s0"], "samples_dropped": []}

    @pytest.mark.integration
    def test_an_existing_directory_holding_nothing_the_launch_writes_takes_the_first_launch(self, tmp_path, local_ok):
        """The granted directory itself, empty or holding its own files, is a run
        directory: the first launch fills it, leaves its other files alone, and says
        what it found there."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        (d / "README.txt").write_text("mine\n")
        (d / "data").mkdir()
        ap = _local_access(tmp_path, str(d))
        sheet = _sheet(tmp_path, [str(fq)])
        jm = _FakeJobManager()
        r = _run_local(tmp_path, "rnaseq_counts", d, samplesheet=sheet, access=ap, jm=jm)
        assert r["outcome"] == "proven" and r["reused_run_dir"] is False, r
        assert r["run_dir_held"] == ["README.txt", "data", "r1.fq"]
        assert (d / "main.nf").is_file() and (d / "samples.csv").is_file()
        assert (d / "README.txt").read_text() == "mine\n" and jm.calls[0]["working_dir"] == str(d)
        empty = d / "empty"; empty.mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", empty, samplesheet=sheet, access=ap)
        assert r["outcome"] == "proven" and r["run_dir_held"] == [] and (empty / "main.nf").is_file(), r
        again = _run_local(tmp_path, "rnaseq_counts", d, access=ap)      # and from then on, a re-launch
        assert again["reused_run_dir"] is True and "run_dir_held" not in again

    @pytest.mark.integration
    @pytest.mark.parametrize("name", ["params.yaml", "work", "results", ".incoming"])
    def test_a_directory_holding_a_name_the_launch_writes_is_refused(self, tmp_path, local_ok, name):
        """A launch never writes over files it did not put there: a directory with no run
        of this pipeline but a name the launch makes is refused before anything is copied."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        run = d / "run1"; run.mkdir()
        if name == "params.yaml":
            (run / name).write_text("mine: 1\n")
        else:
            (run / name).mkdir()
        r = _run_local(tmp_path, "rnaseq_counts", run, samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_dir_exists"), r
        assert name in r["error"] and not (run / "main.nf").exists()
        assert sorted(p.name for p in run.iterdir()) == [name]
        if name == "params.yaml":
            assert (run / name).read_text() == "mine: 1\n"
        if name == ".incoming":
            assert "did not finish" in r["error"] and f"{run}/.incoming" in r["remedy"]

    @pytest.mark.integration
    def test_a_directory_holding_part_of_this_render_is_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        (d / "run1" / "params.yaml").unlink()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_dir_incomplete"), r
        assert "params.yaml" in r["error"]

    @pytest.mark.integration
    def test_a_walltime_or_a_param_off_its_own_line_is_refused_not_ignored(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        sheet = _sheet(tmp_path, [str(fq)])
        r = run_production.run_production_pipeline(
            project_name="demo", compute_env_name="laptop", pipeline="rnaseq_counts", run_dir=str(d / "run1"),
            samplesheet=sheet, walltime="01:00:00", access_path=ap, _job_manager=_FakeJobManager())
        assert r["code"] == "run_production.walltime_on_local"
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=sheet, access=ap)["success"]
        params = d / "run1" / "params.yaml"
        params.write_text(params.read_text().replace("\nstranded: reverse\n", "\nstranded: >-\n  reverse\n"))
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", params={"stranded": "no"}, access=ap)
        assert r["code"] == "run_production.param_line_not_found", r
        assert "stranded: >-" in params.read_text(), "nothing written"

    @pytest.mark.integration
    def test_a_directory_holding_another_render_is_refused(self, tmp_path, local_ok):
        _render(tmp_path, "a")
        _render(tmp_path, "b", samples=["SRR1039508"])
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "a", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]), access=ap)["success"]
        r = _run_local(tmp_path, "b", d / "run1", access=ap)
        assert r["code"] == "run_production.run_dir_holds_another_pipeline"

    @pytest.mark.integration
    def test_a_re_render_of_the_same_pipeline_relaunches_in_place(self, tmp_path, local_ok):
        """A pipeline evolves — a script fixed, a stage re-sized — and its run directory
        takes the new render: the files the render changed are rewritten, the run's own
        params.yaml and samples.csv stay, and -resume does the rest."""
        pdir = _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap, params={"stranded": "yes"})["success"]
        params_before = (d / "run1" / "params.yaml").read_text()
        launcher = d / "run1" / "launcher.sh"
        launcher.write_text(launcher.read_text() + "# mine\n")       # the run's own file, kept
        # a key the run's params.yaml lacks (as when the new render added a parameter) is
        # appended as the render writes it, comment included; the run's values stay
        lacking = "".join(ln for ln in params_before.splitlines(keepends=True)
                          if not ln.startswith("gtf:") and not ln.startswith("# gtf "))
        assert "gtf:" not in lacking and lacking != params_before
        (d / "run1" / "params.yaml").write_text(lacking)
        _render(tmp_path, sized={"hisat2": {"cpus": 8, "mem": "16G", "time": "01:00:00"}}, overwrite=True)
        assert (pdir / "nextflow.config").read_text() != (d / "run1" / "nextflow.config").read_text()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert r["outcome"] in ("proven", "degraded") and r["reused_run_dir"] is True, r
        assert "nextflow.config" in r["render_refreshed"] and MANIFEST_PATH in r["render_refreshed"]
        assert (d / "run1" / "nextflow.config").read_text() == (pdir / "nextflow.config").read_text()
        assert (d / "run1" / MANIFEST_PATH).read_text() == (pdir / MANIFEST_PATH).read_text()
        assert r["params_added"] == ["gtf"] and r["files_rewritten"] == ["params.yaml"]
        after = (d / "run1" / "params.yaml").read_text()
        assert after.startswith(lacking) and after.endswith("gtf: " + r["params"]["gtf"] + "\n")
        assert "\n# gtf " in after and "\nstranded: 'yes'\n" in after
        assert launcher.read_text().endswith("# mine\n") and r["edited_since_render"] == ["launcher.sh"]
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert "render_refreshed" not in again and "params_added" not in again
        assert again["reused_run_dir"] is True and again["files_rewritten"] == []

    @pytest.mark.integration
    def test_a_hand_edited_file_the_re_render_would_write_over_is_refused(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        cfg = d / "run1" / "nextflow.config"
        cfg.write_text(cfg.read_text() + "// mine\n")
        _render(tmp_path, sized={"hisat2": {"cpus": 8, "mem": "16G", "time": "01:00:00"}}, overwrite=True)
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_dir_edited"), r
        assert "nextflow.config" in r["error"] and cfg.read_text().endswith("// mine\n")

    @pytest.mark.integration
    def test_the_template_itself_is_never_run_in(self, tmp_path, local_ok):
        pdir = _render(tmp_path)
        fq = tmp_path / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(tmp_path), pipelines_zone=str(workspace.pipelines_dir()))
        r = _run_local(tmp_path, "rnaseq_counts", pdir, samplesheet=_sheet(tmp_path, [str(fq)]), access=ap)
        assert r["code"] == "run_production.run_dir_is_the_template"

    @pytest.mark.integration
    def test_edits_to_the_template_are_disclosed_not_refused(self, tmp_path, local_ok):
        pdir = _render(tmp_path)
        (pdir / "params.yaml").write_text((pdir / "params.yaml").read_text() + "# edited\n")
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["success"] and r["edited_since_render"] == ["params.yaml"]

    @pytest.mark.integration
    def test_a_relaunch_discloses_edits_in_the_run_directory_not_the_template(self, tmp_path, local_ok):
        """What a re-launch runs is the run directory's copy; a hand edit there is
        what the record must name, whatever the template looks like."""
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        (d / "run1" / "main.nf").write_text((d / "run1" / "main.nf").read_text() + "// tuned by hand\n")
        again = _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)
        assert again["reused_run_dir"] is True and again["edited_since_render"] == ["main.nf"]
        # launcher.sh: the time line a launch's walltime= writes is not an edit; a hand edit is
        launcher = d / "run1" / "launcher.sh"
        launcher.write_text(re.sub(r"(?m)^#SBATCH --time=\S*", "#SBATCH --time=2:00:00", launcher.read_text()))
        assert "#SBATCH --time=2:00:00" in launcher.read_text()
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", access=ap)["edited_since_render"] == ["main.nf"]
        launcher.write_text(launcher.read_text().replace("#!/usr/bin/env bash\n", "#!/usr/bin/env bash\nulimit -n 4096\n", 1))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1",
                          access=ap)["edited_since_render"] == ["launcher.sh", "main.nf"]


# ===========================================================================
# The cluster: fakes for every remote probe; the sbatch tokens
# ===========================================================================

_SIF = {"fr_rnaseq_cli_0001": "/work/containers/rnaseq_counts_abc.sif"}     # the fixture's request key
_REFS = {"/data/annotation/chr22.gtf"}     # the rendered params.yaml's shared path on the cluster


def _run_ssh(tmp_path, pipeline, run_dir, *, samplesheet="", params=None, walltime="", access=None):
    return run_production.run_production_pipeline(
        project_name="demo", compute_env_name="hpc", pipeline=pipeline, run_dir=run_dir,
        samplesheet=samplesheet, params=params, walltime=walltime, access_path=access or _ssh_access(tmp_path))


class TestClusterLaunch:
    @pytest.mark.integration
    def test_built_for_another_env_refused(self, tmp_path, monkeypatch):
        _Remote().install(monkeypatch)
        _render(tmp_path, compute_env="other_cluster", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["code"] == "run_production.built_for_other_env"

    @pytest.mark.integration
    def test_built_without_a_cluster_refused(self, tmp_path, monkeypatch):
        _Remote().install(monkeypatch)
        _render(tmp_path)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["code"] == "run_production.built_without_cluster" and "env='hpc'" in r["remedy"]

    @pytest.mark.integration
    def test_sif_not_staged_refused_with_the_staging_call(self, tmp_path, monkeypatch):
        _Remote(existing={"/work/pipelines", "/data/r1.fq"}).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["code"] == "run_production.sif_not_staged"
        assert "stage_apptainer_image(project_name='demo', compute_env_name='hpc', freeze_request_key=" in r["remedy"]

    @pytest.mark.integration
    def test_a_cluster_that_gave_no_answer_is_not_called_unstaged(self, tmp_path, monkeypatch):
        """The image check's ssh hop gave no answer. "Not staged" would send the reader to
        build and send an image that may be there already."""
        from agent.skills import stage_apptainer
        remote = _Remote(existing={"/work/pipelines", "/data/r1.fq"} | _REFS,
                         sifs=set(_SIF.values())).install(monkeypatch)
        monkeypatch.setattr(stage_apptainer, "_remote_sif_exists", lambda env, sif, *, timeout=120: None)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert (r["outcome"], r["code"]) == ("broke", "run_production.input_check_ssh_failed"), r
        assert "/work/containers/rnaseq_counts_abc.sif" in r["error"] and "nothing was launched" in r["remedy"]
        assert "stage_apptainer_image" not in json.dumps(r)
        assert remote.uploads == [] and remote.sbatch is None

    @pytest.mark.integration
    def test_built_for_a_zone_the_env_does_not_use_says_build_again(self, tmp_path, monkeypatch):
        """The access file moved the env's container zone after the render. Staging writes
        into the NEW zone, so a "stage it" refusal would never be satisfied; the remedy is
        the re-render, named with the record's own arguments."""
        old = {"fr_rnaseq_cli_0001": "/old/containers/rnaseq_counts_abc.sif"}
        _Remote(existing={"/work/pipelines", "/data/r1.fq"} | _REFS, sifs=set(old.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=old)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["code"] == "run_production.built_for_other_zone" and r["container_zone"] == "/work/containers"
        assert r["sif_paths"] == ["/old/containers/rnaseq_counts_abc.sif"]
        assert r["remedy"].endswith(f"build_pipeline(description=<the `description` in {RECORD_PATH}>, compute_env='hpc', "
                                    f"overwrite=True)")

    @pytest.mark.integration
    def test_a_sheet_path_missing_on_the_cluster_refused(self, tmp_path, monkeypatch):
        _Remote(existing={"/work/pipelines"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["code"] == "run_production.inputs_missing" and r["locus"] == "cluster"
        assert "/data/r1.fq" in r["missing_inputs"]

    @pytest.mark.integration
    def test_the_run_dir_is_made_by_one_upload_of_the_whole_run(self, tmp_path, monkeypatch):
        # /work/pipelines/new is not on the cluster yet: the launch goes ahead, and ONE
        # transfer of the assembled run directory creates it (parents included).
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/new/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["outcome"] == "proven" and r["code"] == "run_production.submitted", r
        assert [dst for _, dst in remote.uploads] == ["/work/pipelines/new/run1"]
        assert "/work/pipelines/new/run1/main.nf" in remote.sent
        assert sorted(r["files_uploaded"]) == sorted(remote.sent)
        assert remote.sbatch["dir"] == "/work/pipelines/new/run1"

    @pytest.mark.integration
    def test_the_sheet_sent_to_the_cluster_is_plain_lines_and_a_held_one_is_rewritten_so(self, tmp_path, monkeypatch):
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        sheet = tmp_path / "excel.csv"
        sheet.write_bytes("\ufeffsample,reads\r\ns0,/data/r1.fq\r\n".encode("utf-8"))
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/new/run1", samplesheet=str(sheet))
        assert r["outcome"] == "proven", r
        assert remote.sent["/work/pipelines/new/run1/samples.csv"] == b"sample,reads\ns0,/data/r1.fq\n"

        texts = {rel: (pdir / rel).read_text() for rel in (MANIFEST_PATH, "launcher.sh", "params.yaml")}
        texts["samples.csv"] = "sample,reads\r\ns0,/data/r1.fq\r\n"          # edited there with a spreadsheet
        held = _Remote(existing={"/work/pipelines", "/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                       run_state={"exists": True, "missing": [], "samplesheet": True,
                                  "texts": texts}).install(monkeypatch)
        again = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1")
        assert again["outcome"] == "proven" and again["files_rewritten"] == ["samples.csv"], again
        assert held.writes == {"/work/pipelines/run1/samples.csv": "sample,reads\ns0,/data/r1.fq\n"}

    @pytest.mark.integration
    def test_an_existing_directory_is_filled_through_a_staging_name(self, tmp_path, monkeypatch):
        """The granted directory itself, holding nothing the launch writes, takes the
        first launch: the run arrives as ONE transfer under .incoming inside it and is
        moved into place by name; what the directory held is reported, and the launch
        runs in the directory, not the staging name."""
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": None, "samplesheet": False, "texts": {},
                                    "entries": ["notes.txt", "data"]}).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/demo", samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["outcome"] == "proven" and r["code"] == "run_production.submitted", r
        assert [dst for _, dst in remote.uploads] == ["/work/demo/.incoming"]
        assert "/work/demo/.incoming/main.nf" in remote.sent
        assert remote.moved[0] == "/work/demo"
        assert {"main.nf", "nextflow.config", "params.yaml", "launcher.sh", "samples.csv"} <= set(remote.moved[1])
        assert all(f.startswith("/work/demo/") and "/.incoming/" not in f for f in r["files_uploaded"])
        assert r["run_dir_held"] == ["data", "notes.txt"] and r["reused_run_dir"] is False
        assert remote.sbatch["dir"] == "/work/demo"
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["run_dir_held"] == ["data", "notes.txt"]

    @pytest.mark.integration
    def test_a_move_into_place_that_fails_launches_nothing(self, tmp_path, monkeypatch):
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": None, "samplesheet": False, "texts": {},
                                    "entries": ["notes.txt"]}).install(monkeypatch)
        remote.move_error = "rmdir: failed to remove '.incoming': Directory not empty"
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/demo", samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert (r["outcome"], r["code"]) == ("broke", "run_production.place_failed"), r
        assert remote.sbatch is None

    @pytest.mark.integration
    @pytest.mark.parametrize("entries", [["work", "notes.txt"], [".pipeline"], [".incoming"]])
    def test_a_directory_holding_a_name_the_launch_writes_is_refused_before_a_byte_moves(
            self, tmp_path, monkeypatch, entries):
        """A launch never writes over files it did not put there: an existing directory
        holding one of the names the launch makes is refused before any transfer."""
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": None, "samplesheet": False,
                                    "texts": {}, "entries": entries}).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_dir_exists"), r
        assert entries[0] in r["error"] and remote.uploads == [] and remote.sbatch is None
        if entries == [".incoming"]:
            assert "did not finish" in r["error"] and "/work/pipelines/run1/.incoming" in r["remedy"]

    @pytest.mark.integration
    def test_a_directory_its_first_copy_did_not_finish_is_never_launched(self, tmp_path, monkeypatch):
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        remote = _Remote(existing=_REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": ["nextflow.config"], "samplesheet": True,
                                    "texts": {MANIFEST_PATH: (pdir / MANIFEST_PATH).read_text()}}).install(monkeypatch)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1")
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_dir_incomplete"), r
        assert "nextflow.config" in r["error"] and remote.sbatch is None

    @pytest.mark.integration
    def test_an_upload_that_did_not_finish_keeps_its_staged_copy_and_says_what_to_do(self, tmp_path, monkeypatch):
        """A transfer whose end was not seen may still be reading the staged run
        directory, so it is never deleted under it; the result says the upload may
        still be running, names the copy, and the way on."""
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        remote.upload_error = "Globus task 3333 did not reach a terminal state within the 300s sync-wait cap"
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert (r["outcome"], r["code"]) == ("loop", "run_production.upload_still_running"), r
        assert (Path(r["staged"]) / "main.nf").is_file() and r["task_id"].startswith("3333")
        assert "same run_dir and no samplesheet" in r["remedy"] and remote.sbatch is None
        assert "or says why it cannot" in r["remedy"] and "not yet in place" in r["error"]

    @pytest.mark.integration
    def test_an_upload_that_failed_is_a_failure_and_leaves_nothing_staged(self, tmp_path, monkeypatch):
        remote = _Remote(existing={"/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        remote.upload_error, remote.upload_outcome = "Globus task 3333 FAILED: ENDPOINT_ERROR", "broke"
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert (r["outcome"], r["code"]) == ("broke", "run_production.upload_failed"), r
        assert "staged" not in r and remote.sbatch is None

    @pytest.mark.integration
    def test_uploads_the_run_directory_with_the_overrides_written_into_it(self, tmp_path, monkeypatch):
        remote = _Remote(existing={"/work/pipelines", "/data/r1.fq", "/data/r2.fq"} | _REFS,
                         sifs=set(_SIF.values())).install(monkeypatch)
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        sheet = _sheet(tmp_path, ["/data/r1.fq", "/data/r2.fq"])
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", samplesheet=sheet,
                     params={"stranded": "reverse", "outdir": "/work/pipelines/run1/out"}, walltime="1-00:00:00")
        assert r["outcome"] == "proven" and r["code"] == "run_production.submitted", r
        assert r["job_id"] == "4242" and r["locus"] == "cluster"
        assert len(remote.uploads) == 1, "the run directory goes up as one transfer"
        assert "/work/pipelines/run1/main.nf" in remote.sent and "/work/pipelines/run1/launcher.sh" in remote.sent
        assert f"/work/pipelines/run1/{MANIFEST_PATH}" in remote.sent
        # the run's samples.csv is the samplesheet given, never the template's example
        assert remote.sent["/work/pipelines/run1/samples.csv"] == Path(sheet).read_bytes()
        assert remote.sent["/work/pipelines/run1/samples.csv"] != (pdir / "samples.csv").read_bytes()
        # params= and walltime= are IN the run directory, so a launch by hand runs the same
        params_yaml = remote.sent["/work/pipelines/run1/params.yaml"].decode()
        assert "\nstranded: reverse\n" in params_yaml and "\noutdir: /work/pipelines/run1/out\n" in params_yaml
        assert params_yaml.startswith("# pipeline rnaseq_counts, generated from its description (.pipeline/pipeline.yaml)"), "comments are kept"
        launcher = remote.sent["/work/pipelines/run1/launcher.sh"].decode()
        assert "\n#SBATCH --time=1-00:00:00\n" in launcher
        assert remote.sbatch == {"dir": "/work/pipelines/run1", "sbatch_args": [], "launcher_args": []}
        assert r["params"]["stranded"] == "reverse"
        assert "run_dir='/work/pipelines/run1'" in r["follow_up"]["poll"]
        assert r["samplesheet"]["rows"] == 2
        assert Path(r["manifest_path"]).is_file()
        # The index prefix names a family of files: observed as such (compgen), never as a
        # file that is "not there"; a path the build did not anchor says so.
        by_slot = {f["slot"]: f for f in r["reference_check"]["findings"]}
        assert by_slot["hisat2_index"]["exists"] is True
        assert by_slot["hisat2_index"]["verdict"] == "unanchored"
        assert by_slot["hisat2_index"]["reason"] == ("this path is not one the pipeline was built with — the run "
                                                     "may be correct, but nothing pins it")

    @pytest.mark.integration
    def test_a_project_directory_needs_exec_too(self, tmp_path, monkeypatch):
        _Remote(existing={"/work", "/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        ap = _write(tmp_path, {
            "compute_envs": [{"name": "hpc", "type": "ssh", "host": "h", "user": "u",
                              "apptainer_module": "a/1", "nextflow_module": "n/1",
                              "container_upload_target": {"path": "/work/containers", "permissions": ["upload"]}}],
            "projects": [{"name": "demo", "compute_envs": ["hpc"],
                          "directories": [{"env": "hpc", "path": "/work/demo", "permissions": ["upload"],
                                           "description": "x"}]}]})
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/demo/run1", samplesheet=_sheet(tmp_path, ["/data/r1.fq"]),
                     access=ap)
        assert r["outcome"] == "refused" and "exec" in r["error"]

    @pytest.mark.integration
    def test_the_follow_up_names_only_a_status_call_the_grant_allows(self, tmp_path, monkeypatch):
        """cluster_job_status reads a run's tasks only where the project may download:
        under an upload+exec grant the poll names the job alone, and says why."""
        _Remote(existing={"/work/demo", "/data/r1.fq"} | _REFS, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/demo/run1", samplesheet=_sheet(tmp_path, ["/data/r1.fq"]))
        assert r["outcome"] == "proven", r
        assert "run_dir=" not in r["follow_up"]["poll"] and "download" in r["follow_up"]["tasks"], r["follow_up"]

    @pytest.mark.integration
    def test_relaunch_reuses_the_remote_directory(self, tmp_path, monkeypatch):
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        ours = (pdir / MANIFEST_PATH).read_text()
        texts = {MANIFEST_PATH: ours, "launcher.sh": (pdir / "launcher.sh").read_text(),
                 "params.yaml": (pdir / "params.yaml").read_text().replace("\nstranded: reverse\n", "\nstranded: 'yes'\n"),
                 "samples.csv": "sample,reads\nS1,/data/r1.fq\n"}
        assert texts["params.yaml"] != (pdir / "params.yaml").read_text(), "the hand edit took"
        remote = _Remote(existing={"/work/pipelines", "/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": [], "samplesheet": True,
                                    "texts": texts}).install(monkeypatch)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1")
        assert r["outcome"] == "degraded" and r["reused_run_dir"] is True and remote.uploads == []
        assert remote.writes == {} and remote.sbatch["sbatch_args"] == []
        assert r["params"]["stranded"] == "yes", "the run directory's own params.yaml, hand edit included"

        again = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                         params={"stranded": "reverse"}, walltime="12:00:00")
        assert again["outcome"] == "proven" and again["files_rewritten"] == ["launcher.sh", "params.yaml"]
        assert "\nstranded: reverse\n" in remote.writes["/work/pipelines/run1/params.yaml"]
        assert "\n#SBATCH --time=12:00:00\n" in remote.writes["/work/pipelines/run1/launcher.sh"]

    @pytest.mark.integration
    def test_a_relaunch_writes_a_new_samplesheet_into_the_remote_run_directory(self, tmp_path, monkeypatch):
        """On the cluster the corrected sheet is written over the run's samples.csv in
        place (no transfer), its paths looked for there first, and the run resumes."""
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        texts = {rel: (pdir / rel).read_text() for rel in (MANIFEST_PATH, "launcher.sh", "params.yaml")}
        texts["samples.csv"] = "sample,reads\nS1,/data/r1.fq\nS2,/data/r2.fq\n"
        remote = _Remote(existing={"/work/pipelines", "/data/r1.fq", "/data/r2b.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": [], "samplesheet": True,
                                    "texts": texts}).install(monkeypatch)
        fixed = tmp_path / "fixed.csv"
        fixed.write_text("sample,reads\nS1,/data/r1.fq\nS2,/data/r2b.fq\n")
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", samplesheet=str(fixed))
        assert r["outcome"] == "proven" and r["reused_run_dir"] is True, r
        assert remote.uploads == [] and remote.sbatch["dir"] == "/work/pipelines/run1"
        assert remote.writes == {"/work/pipelines/run1/samples.csv": fixed.read_text()}
        assert r["files_rewritten"] == ["samples.csv"]
        assert r["samplesheet"]["replaced"] == {"kept": 1, "changed": 1, "added": 0, "dropped": 0,
                                                "samples_changed": ["S2"], "samples_added": [], "samples_dropped": []}
        remote.writes.clear()
        remote.sbatch = None
        gone = tmp_path / "gone.csv"
        gone.write_text("sample,reads\nS1,/data/r1.fq\nS2,/data/not_there.fq\n")
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", samplesheet=str(gone))
        assert r["outcome"] == "refused" and remote.writes == {} and remote.sbatch is None, r

    @pytest.mark.integration
    def test_a_re_render_is_written_into_the_remote_run_directory(self, tmp_path, monkeypatch):
        """The run directory on the cluster holds an earlier render of this pipeline: the
        files the new render changed are rewritten there (the manifest among them), the
        run's own params.yaml is left alone, nothing is uploaded, and the run resumes."""
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        old = {rel: (pdir / rel).read_text() for rel in (MANIFEST_PATH, RECORD_PATH, "launcher.sh", "params.yaml")}
        old_sums = {rel: hashlib.sha256((pdir / rel).read_bytes()).hexdigest()
                    for rel in parse_manifest(old[MANIFEST_PATH]) if (pdir / rel).is_file()}
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF, overwrite=True,
                sized={"hisat2": {"cpus": 8, "mem": "16G", "time": "01:00:00"}})
        assert (pdir / MANIFEST_PATH).read_text() != old[MANIFEST_PATH], "the re-render changed the pipeline"
        texts = {**old, "samples.csv": "sample,reads\nS1,/data/r1.fq\n"}
        remote = _Remote(existing={"/work/pipelines", "/data/r1.fq"} | _REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": [], "samplesheet": True, "texts": texts,
                                    "sums": old_sums}).install(monkeypatch)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1")
        assert r["outcome"] in ("proven", "degraded") and r["reused_run_dir"] is True, r
        assert remote.uploads == [] and remote.sbatch["dir"] == "/work/pipelines/run1"
        assert "nextflow.config" in r["render_refreshed"] and MANIFEST_PATH in r["render_refreshed"]
        assert remote.writes["/work/pipelines/run1/nextflow.config"] == (pdir / "nextflow.config").read_text()
        assert remote.writes[f"/work/pipelines/run1/{MANIFEST_PATH}"] == (pdir / MANIFEST_PATH).read_text()
        assert "/work/pipelines/run1/params.yaml" not in remote.writes
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["render_refreshed"] == r["render_refreshed"]
        # another pipeline in the directory is still refused, before anything is written
        remote.writes.clear()
        _render(tmp_path, "other", compute_env="hpc", sif_paths=_SIF)
        o = _run_ssh(tmp_path, "other", "/work/pipelines/run1")
        assert o["code"] == "run_production.run_dir_holds_another_pipeline" and remote.writes == {}

    @pytest.mark.integration
    def test_a_run_the_scheduler_still_holds_is_never_launched_over(self, tmp_path, monkeypatch):
        """A queued manager reads params.yaml when it STARTS: rewriting it under that
        job would change what the job runs, and a second job would race it."""
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        remote = _Remote(existing=_REFS, sifs=set(_SIF.values()),
                         run_state={"exists": True, "missing": [], "samplesheet": True, "live": ["4241 PENDING"],
                                    "texts": {MANIFEST_PATH: (pdir / MANIFEST_PATH).read_text()}}).install(monkeypatch)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", params={"stranded": "no"})
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_in_progress"), r
        assert "4241 PENDING" in r["error"] and remote.writes == {} and remote.sbatch is None

    @pytest.mark.integration
    def test_a_bad_param_is_refused_before_anything_is_asked_of_the_cluster(self, tmp_path, monkeypatch):
        _Remote().install(monkeypatch)
        probed = []
        monkeypatch.setattr(run_production, "_remote_run_dir_state",
                            lambda *a, **kw: probed.append(1) or {})
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq"]), params={"no_such_param": "x"})
        assert r["code"] == "run_production.unknown_param" and probed == []

    @pytest.mark.integration
    def test_bad_walltime_refused(self, tmp_path, monkeypatch):
        _Remote().install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", walltime="tomorrow")
        assert r["code"] == "run_production.bad_walltime"


# ===========================================================================
# Where a run may read
# ===========================================================================

_FULL = ["file_name_only", "upload", "download", "exec"]
#: The fixture pipeline's shared files, placed in the common-data zone of `_zones_access`.
_IN_COMMON = {"gtf": "/work/common/genes.gtf", "hisat2_index": "/work/common/idx/chr22"}


def _zones_access(tmp_path: Path, directories: list[dict]) -> str:
    """A cluster that declares every zone, a project `demo` granted `directories` there,
    and a project `other` beside it."""
    env = {"name": "hpc", "type": "ssh", "host": "h.example.edu", "user": "u",
           "apptainer_module": "apptainer/1.5.0", "nextflow_module": "nextflow/25.04.7",
           "container_upload_target": {"path": "/work/containers", "permissions": ["upload"]},
           "agent_scratch_target": {"path": "/work/scratch", "permissions": _FULL},
           "agent_common_data_target": {"path": "/work/common/", "permissions": _FULL},     # as a person writes one
           "agent_pipelines_target": {"path": "/work/pipelines", "permissions": _FULL}}
    return _write(tmp_path, {
        "compute_envs": [env],
        "projects": [{"name": "demo", "compute_envs": ["hpc"],
                      "directories": [{"env": "hpc", "description": "x", **d} for d in directories]},
                     {"name": "other", "compute_envs": ["hpc"], "directories": []}]})


def _never_asked(monkeypatch, **kw) -> _Remote:
    """A cluster that fails the test when a launch asks it about an image or an input."""
    from agent.skills import cluster_jobs, stage_apptainer
    remote = _Remote(**kw).install(monkeypatch)

    def asked(*a, **k):
        raise AssertionError("the cluster was asked before the access file said the project may read there")
    monkeypatch.setattr(cluster_jobs, "remote_paths_exist", asked)
    monkeypatch.setattr(stage_apptainer, "_remote_sif_exists", asked)
    for probe in ("_remote_prefixes_exist", "_observe_cluster", "_remote_listings"):
        monkeypatch.setattr(run_production, probe, asked)
    return remote


class TestWhereARunMayRead:
    """CHEAT GUARD LEVEL: L14. projects_access.yaml says where a project's work may look.
    A run reads the paths its samplesheet and its shared parameters name, so each must lie
    where the project lets a job work: its own part of the agent's scratch, the env's
    common-data and pipelines zones, or a directory it grants with `exec`. That is asked
    of the access file alone, before the cluster is asked whether a path is there."""

    @pytest.mark.integration
    @pytest.mark.parametrize("path, ok", [
        ("/work/scratch/demo/in/r1.fq", True),
        ("/work/scratch/demo", True),
        ("/work/scratch/other/in/r1.fq", False),        # another project's part of the scratch
        ("/work/scratch/r1.fq", False),
        ("/work/common/genome.fa", True),
        ("/work/pipelines/run1/results/x.bam", True),
        ("/work/containers/tool.sif", False),           # the container zone lets no job work in it
        ("/proj/data/r1.fq", True),
        ("/proj/data", True),
        ("/proj/data/names_only/r1.fq", False),         # the nearest grant decides
        ("/proj/datasets/r1.fq", False),                # a folder that only starts like a granted one
        ("/proj/listed/r1.fq", False),                  # listed, sent to and fetched from: not read by a job
        ("/proj/data/../listed/r1.fq", False),
        ("/proj/data/sub/../r1.fq", False),             # refused as written, wherever it leads
        ("/work/common/idx/../genome.fa", False),       # in a zone too
        ("/elsewhere/r1.fq", False),
        ("relative/r1.fq", False),
    ])
    def test_where_a_job_may_read(self, tmp_path, path, ok):
        from agent.skills import compute_access
        access = compute_access.load_access(Path(_zones_access(tmp_path, [
            {"path": "/proj/data", "permissions": ["exec"]},
            {"path": "/proj/data/names_only", "permissions": ["file_name_only"]},
            {"path": "/proj/listed", "permissions": ["file_name_only", "upload", "download"]}])))
        why = run_production.may_read(compute_access.get_project("demo", access),
                                      compute_access.get_compute_env("hpc", access), path)
        assert (why is None) is ok, why

    @pytest.mark.integration
    def test_a_sheet_path_outside_is_refused_before_the_cluster_is_asked(self, tmp_path, monkeypatch):
        remote = _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/r1.fq", "/home/someone/r2.fq"]))
        assert (r["outcome"], r["code"]) == ("refused", "run_production.inputs_not_granted"), r
        assert r["inputs_not_granted"] == ["/home/someone/r2.fq"] and r["folders"] == ["/home/someone"]
        assert r["may_read"] == ["/work/pipelines", "/work/demo", "/data"]
        assert "1 path(s)" in r["error"] and "no matching directory entry" in r["error"]
        assert all(word in r["remedy"] for word in ("'demo'", "'hpc'", "`exec`", "nothing was launched"))
        assert remote.uploads == [] and remote.sbatch is None

    @pytest.mark.integration
    def test_a_shared_file_outside_is_refused_the_same_way(self, tmp_path, monkeypatch):
        remote = _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", samplesheet=_sheet(tmp_path, ["/data/r1.fq"]),
                     params={"gtf": "/home/someone/genes.gtf"})
        assert r["code"] == "run_production.inputs_not_granted", r
        assert r["inputs_not_granted"] == ["/home/someone/genes.gtf"] and remote.sbatch is None

    @pytest.mark.integration
    @pytest.mark.parametrize("perms", [["file_name_only"], ["file_name_only", "upload", "download"]])
    def test_a_folder_granted_without_exec_is_not_one_a_job_reads(self, tmp_path, monkeypatch, perms):
        """A folder granted to be listed (an inventory), sent to or fetched from is not
        thereby one a job may read: the grant says so with `exec`."""
        _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", params=_IN_COMMON,
                     samplesheet=_sheet(tmp_path, ["/inventory/r1.fq"]),
                     access=_zones_access(tmp_path, [{"path": "/inventory", "permissions": perms}]))
        assert r["code"] == "run_production.inputs_not_granted" and r["inputs_not_granted"] == ["/inventory/r1.fq"], r
        assert "requires 'exec'" in r["error"] and "/inventory" not in r["may_read"]

    @pytest.mark.integration
    def test_the_zones_and_the_projects_own_scratch_are_read_without_a_grant(self, tmp_path, monkeypatch):
        reads = ["/work/scratch/demo/in/r1.fq", "/work/common/reads/r2.fq", "/work/pipelines/earlier/results/r3.fq"]
        remote = _Remote(existing={*reads, _IN_COMMON["gtf"]}, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/new/run1", samplesheet=_sheet(tmp_path, reads),
                     params=_IN_COMMON, access=_zones_access(tmp_path, []))
        assert (r["outcome"], r["code"]) == ("proven", "run_production.submitted"), r
        assert remote.sbatch["dir"] == "/work/pipelines/new/run1"

    @pytest.mark.integration
    def test_another_projects_scratch_is_not_read(self, tmp_path, monkeypatch):
        _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", params=_IN_COMMON,
                     samplesheet=_sheet(tmp_path, ["/work/scratch/other/in/r1.fq"]),
                     access=_zones_access(tmp_path, []))
        assert r["code"] == "run_production.inputs_not_granted" and "the project's prefix" in r["error"], r
        assert r["may_read"] == ["/work/scratch/demo", "/work/common", "/work/pipelines"]

    @pytest.mark.integration
    def test_a_prefix_is_read_through_the_folder_that_holds_its_family(self, tmp_path, monkeypatch):
        """A prefix names every file that starts with it. One that is a granted folder's own
        path would take in the folder's neighbours (`/proj/idx*` is also `/proj/idx_old`)."""
        ap = _zones_access(tmp_path, [{"path": "/proj/idx", "permissions": ["exec"]}])
        _Remote(existing={"/data/r1.fq", _IN_COMMON["gtf"]}, sifs=set(_SIF.values())).install(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        sheet = _sheet(tmp_path, ["/work/common/r1.fq"])
        inside = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/new/run1", samplesheet=sheet, access=ap,
                          params={**_IN_COMMON, "hisat2_index": "/proj/idx/chr22"})
        assert inside["code"] != "run_production.inputs_not_granted", inside
        _never_asked(monkeypatch)
        whole = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run2", samplesheet=sheet, access=ap,
                         params={**_IN_COMMON, "hisat2_index": "/proj/idx"})
        assert whole["code"] == "run_production.inputs_not_granted" and whole["inputs_not_granted"] == ["/proj/idx"], whole

    @pytest.mark.integration
    def test_a_path_with_a_parent_segment_is_refused_as_written(self, tmp_path, monkeypatch):
        _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1",
                     samplesheet=_sheet(tmp_path, ["/data/../home/someone/r1.fq", "/data/a/../r2.fq"]),
                     params={"hisat2_index": "/data/idx/.."})
        assert r["code"] == "run_production.inputs_not_granted", r
        assert r["inputs_not_granted"] == ["/data/../home/someone/r1.fq", "/data/a/../r2.fq", "/data/idx/.."]
        assert "'..'" in r["error"]

    @pytest.mark.integration
    def test_a_long_sheet_outside_is_one_short_refusal(self, tmp_path, monkeypatch):
        _never_asked(monkeypatch)
        _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        reads = [f"/home/lab{i % 3}/r{i:02d}.fq" for i in range(60)]
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1", samplesheet=_sheet(tmp_path, reads))
        assert r["code"] == "run_production.inputs_not_granted", r
        assert len(r["inputs_not_granted"]) == 50 and r["inputs_not_granted_count"] == 60
        assert r["folders"] == ["/home/lab0", "/home/lab1", "/home/lab2"] and "folders_count" not in r
        assert "60 path(s)" in r["error"] and "(+55 more)" in r["error"]

    @pytest.mark.integration
    def test_a_relaunch_asks_it_of_the_sheet_the_run_directory_holds(self, tmp_path, monkeypatch):
        pdir = _render(tmp_path, compute_env="hpc", sif_paths=_SIF)
        texts = {MANIFEST_PATH: (pdir / MANIFEST_PATH).read_text(), "launcher.sh": (pdir / "launcher.sh").read_text(),
                 "params.yaml": (pdir / "params.yaml").read_text(),
                 "samples.csv": "sample,reads\nS1,/home/someone/r1.fq\n"}       # written there by hand
        remote = _never_asked(monkeypatch, run_state={"exists": True, "missing": [], "samplesheet": True,
                                                      "texts": texts})
        r = _run_ssh(tmp_path, "rnaseq_counts", "/work/pipelines/run1")
        assert r["code"] == "run_production.inputs_not_granted" and r["inputs_not_granted"] == ["/home/someone/r1.fq"], r
        assert remote.writes == {} and remote.sbatch is None

    @pytest.mark.integration
    def test_on_this_machine_it_is_the_same_rule(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        outside = tmp_path / "downloads"; outside.mkdir()
        fq = outside / "r1.fq"; fq.write_text("x")
        jm = _FakeJobManager()
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)), jm=jm)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.inputs_not_granted"), r
        assert r["inputs_not_granted"] == [str(fq)] and r["may_read"] == [str(d), str(tmp_path / "refs")]
        assert jm.calls == [] and not (d / "run1").exists()
        # asked before the path is looked for: one that is not there is refused for where it is
        gone = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(outside / "gone.fq")]),
                          access=_local_access(tmp_path, str(d)), jm=jm)
        assert gone["code"] == "run_production.inputs_not_granted", gone


# ===========================================================================
# The data pins
# ===========================================================================

class TestReferencePins:
    """The shared reference a run binds against what the pipeline was built with. The
    fixture's GTF is a shared path parameter; when the run binds the SAME path as the
    build anchored, the bytes decide: same → proven, changed → degraded, never a refusal."""

    def _setup(self, tmp_path, *, gtf_text: str, rebind_text: str | None, index: bool = False):
        from agent.models.core_data import listing_for_path
        gpath = tmp_path / "refs" / "chr22.gtf"
        gpath.parent.mkdir(exist_ok=True)
        gpath.write_text(gtf_text)
        anchored = [{"param": "gtf", "path": str(gpath), "kind": "file", "listing": None,
                     "sha256": hashlib.sha256(gtf_text.encode()).hexdigest(), "size_bytes": len(gtf_text)}]
        if index:           # the index too, as a build anchors one: its files' names and sizes
            prefix = _refs(tmp_path)["hisat2_index"]
            anchored.append({"param": "hisat2_index", "path": prefix, "kind": "prefix", "sha256": None,
                             "size_bytes": None, "listing": listing_for_path(prefix, family=True).model_dump()})
        if rebind_text is not None:
            gpath.write_text(rebind_text)
        _render(tmp_path, inputs=anchored)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        return d, fq

    @pytest.mark.integration
    def test_a_rebound_reference_launches_degraded(self, tmp_path, local_ok):
        d, fq = self._setup(tmp_path, gtf_text="chr22\tv47\n", rebind_text="chr22\tv39\n")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "degraded" and r["code"] == "run_production.reference_diverged", r
        assert r["reference_check"]["status"] == "diverged" and r.get("job_id")

    @pytest.mark.integration
    def test_the_matching_reference_is_a_clean_proven_run(self, tmp_path, local_ok):
        """The anchored GTF matches by content; the index is a path the build did not
        anchor, which is STATED as unanchored and is no downgrade — the run is proven, and the manifest says exactly which is which."""
        d, fq = self._setup(tmp_path, gtf_text="chr22\tv47\n", rebind_text=None)
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert r["outcome"] == "proven", r
        check = r["reference_check"]
        assert check["status"] == "unanchored" and check["counts"] == {"match": 1, "same_size": 0, "diverged": 0,
                                                                        "unanchored": 1, "unverified": 0}
        by_slot = {f["slot"]: f["verdict"] for f in check["findings"]}
        assert by_slot == {"gtf": "match", "hisat2_index": "unanchored"}
        assert check["summary"] == "1 matched, 1 not among the files the pipeline was built with"
        manifest = __import__("json").loads(Path(r["manifest_path"]).read_text())
        assert manifest["reference_check"]["status"] == "unanchored"

    @pytest.mark.integration
    def test_an_index_unchanged_since_the_build_is_a_proven_run_that_says_how_it_was_compared(self, tmp_path, local_ok):
        """An index is a family of files with no content hash: every file's name and size
        is what the build kept. Unchanged, the launch is proven and says the bytes were
        not read; it is never counted among the matched."""
        d, fq = self._setup(tmp_path, gtf_text="chr22\tv47\n", rebind_text=None, index=True)
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("proven", "run_production.local_launched"), r
        check = r["reference_check"]
        assert check["status"] == "same_size" and check["counts"] == {"match": 1, "same_size": 1, "diverged": 0,
                                                                       "unanchored": 0, "unverified": 0}
        assert check["summary"] == "1 matched, 1 unchanged by size (bytes not read)"
        index = next(f for f in check["findings"] if f["slot"] == "hisat2_index")
        assert index["reason"] == ("the same 1 file(s) by name and size as at the build (3 bytes); "
                                   "their bytes were not read")

    @pytest.mark.integration
    def test_an_index_whose_files_changed_launches_degraded(self, tmp_path, local_ok):
        d, fq = self._setup(tmp_path, gtf_text="chr22\tv47\n", rebind_text=None, index=True)
        (tmp_path / "refs" / "idx" / "chr22.2.ht2").write_text("another build's file")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                       access=_local_access(tmp_path, str(d)))
        assert (r["outcome"], r["code"]) == ("degraded", "run_production.reference_diverged"), r
        index = next(f for f in r["reference_check"]["findings"] if f["slot"] == "hisat2_index")
        assert index["verdict"] == "diverged" and index["reason"] == (
            "its files changed since the build: 1 file(s), 3 bytes then; 2 file(s), 23 bytes now"), index
        assert r.get("job_id"), "it launches all the same: another reference is a legitimate run"


# ===========================================================================
# A run in progress is never launched over: the guard fails closed when the
# scheduler cannot answer, sees a run directory reached through a link, sees
# the tasks under work/, and on a laptop asks the job manager.
# ===========================================================================

def _probe_with_squeue(tmp_path, monkeypatch, run_dir: Path, squeue_body: str) -> dict:
    """Run the real probe through bash here, with `squeue` a script printing what a
    scheduler would."""
    import subprocess
    bin_dir = tmp_path / "fakebin"; bin_dir.mkdir(exist_ok=True)
    (bin_dir / "squeue").write_text("#!/bin/sh\n" + squeue_body)
    (bin_dir / "squeue").chmod(0o755)
    real = subprocess.run

    def via_bash(argv, *a, **kw):
        import os, shlex
        script = shlex.split(argv[-1])[-1]         # ssh's `bash -lc '<script>'`, minus the login shell
        return real(["bash", "-c", script], capture_output=True, text=True,
                    env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "USER": "u"})
    monkeypatch.setattr(subprocess, "run", via_bash)
    return run_production._remote_run_dir_state({"host": "h", "user": "u"}, str(run_dir), ["main.nf"],
                                                timeout=30)


class TestARunInProgress:
    @pytest.mark.integration
    def test_a_scheduler_that_cannot_answer_is_never_read_as_nothing_running(self, tmp_path, monkeypatch):
        run = tmp_path / "run1"; run.mkdir()
        with pytest.raises(run_production._Refusal) as e:
            _probe_with_squeue(tmp_path, monkeypatch, run,
                               "echo 'slurm_load_jobs error: Socket timed out' >&2; exit 1\n")
        assert e.value.result["code"] == "run_production.run_dir_probe_failed"
        assert "Socket timed out" in e.value.result["error"], "the scheduler's own words say why"

    @pytest.mark.integration
    def test_the_manager_and_its_tasks_are_seen_through_a_link(self, tmp_path, monkeypatch):
        real = tmp_path / "gpfs" / "run1"; (real / "work" / "ab").mkdir(parents=True)
        link = tmp_path / "project"; link.symlink_to(tmp_path / "gpfs")
        st = _probe_with_squeue(tmp_path, monkeypatch, link / "run1",
                                f"echo '4242 RUNNING {real.resolve()}'\n"
                                f"echo '4243 PENDING {real.resolve()}/work/ab/cd'\n"
                                f"echo '9999 RUNNING /elsewhere'\n")
        assert st["live"] == ["4242 RUNNING", "4243 PENDING"]

    @pytest.mark.integration
    def test_a_laptop_run_still_going_is_never_launched_over(self, tmp_path, local_ok):
        _render(tmp_path)
        d = tmp_path / "proj"; d.mkdir()
        fq = d / "r1.fq"; fq.write_text("x")
        ap = _local_access(tmp_path, str(d))
        assert _run_local(tmp_path, "rnaseq_counts", d / "run1", samplesheet=_sheet(tmp_path, [str(fq)]),
                          access=ap)["success"]
        busy = _FakeJobManager()
        busy.running_in = str(d / "run1")
        r = _run_local(tmp_path, "rnaseq_counts", d / "run1", params={"stranded": "no"}, access=ap, jm=busy)
        assert (r["outcome"], r["code"]) == ("refused", "run_production.run_in_progress"), r
        assert "check_job(" in r["remedy"] and "cancel_job(" in r["remedy"], "a laptop run has no scheduler"
