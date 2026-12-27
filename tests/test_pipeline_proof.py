"""A build proves its own pipeline: the directory as written is run once over the
description's rows, the run's records land in the directory, the verdict in the record.

Pinned: the trace is read into tasks; the verdict is every expected task completed with
exit 0 (a non-zero Nextflow exit, a failed task, a missing task and a timeout each name
their reason) AND every published result there and non-empty, each kept with its size and
sha256; the preconditions refuse before a file is written (no runtime, no nextflow binary,
an image absent from the daemon, an input missing); the tool writes the proof into the
record and the page on a pass, and takes the directory back on a failure, keeping the run
for diagnosis and handing back what Nextflow said; the proof runs the files the build
wrote, in scratch, with the runtime env's activation and the launcher's own nextflow line.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from pipeline_fixtures import de_record, description_on_disk, fake_proof, frozen_envs, record_of, rnaseq_record

from agent.mcp_tools import pipeline_tools as PT
from agent.skills import pipeline_proof as PP
from agent.skills import pipeline_record as pr
from agent.skills import workspace
from agent.skills.pipeline_record import PipelineProof, ProofTask

TRACE = ("task_id\tnative_id\tname\tstatus\texit\tsubmit\tstart\tcomplete\trealtime\t%cpu\tpeak_rss\tcontainer\tworkdir\n"
         "1\t100\tHISAT2 (SRR1039508)\tCOMPLETED\t0\ta\tb\tc\t1m 2s\t180.0%\t1.2 GB\tsha256:aa\t/w/ab\n"
         "2\t101\tSAMTOOLS (SRR1039508)\tCOMPLETED\t0\ta\tb\tc\t2s\t50.0%\t40 MB\tsha256:aa\t/w/bc\n"
         "3\t102\tHTSEQ_COUNT (SRR1039508)\tCOMPLETED\t0\ta\tb\tc\t30s\t99.0%\t300 MB\tsha256:aa\t/w/cd\n")
#: What the one-row record publishes, under results/: the aligner's BAM and the counts table.
PUBLISHED = {"SRR1039508/aligned.bam": b"BAM\x01", "SRR1039508/SRR1039508.counts.tsv": b"g\t7\n"}


def _record():
    rt = pr.LocalRuntime(activate="/checkout/scripts/activate.sh", nextflow="/checkout/.conda_runtime/bin/nextflow")
    return rnaseq_record(["SRR1039508"], name="p", local_runtime=rt)


def _runtime(tmp_path) -> pr.LocalRuntime:
    """A runtime whose activation script and nextflow binary are files on this machine."""
    (tmp_path / "a.sh").write_text("")
    (tmp_path / "nf").write_text("")
    return pr.LocalRuntime(activate=str(tmp_path / "a.sh"), nextflow=str(tmp_path / "nf"))


def _task(name="X (s)", status="COMPLETED", exit="0"):
    return ProofTask(name=name, status=status, exit=exit, realtime="1s", peak_rss="1 MB", container="c")


def test_the_trace_is_read_into_tasks(tmp_path):
    p = tmp_path / "trace.txt"
    p.write_text(TRACE)
    tasks = PP.read_trace(p)
    assert [t.name for t in tasks] == ["HISAT2 (SRR1039508)", "SAMTOOLS (SRR1039508)", "HTSEQ_COUNT (SRR1039508)"]
    assert tasks[0].exit == "0" and tasks[0].peak_rss == "1.2 GB" and tasks[0].container == "sha256:aa"
    assert PP.read_trace(tmp_path / "absent.txt") == []


def test_the_verdict_is_every_expected_task_completed_with_exit_zero():
    ok = [_task(), _task("Y (s)")]
    assert PP._verdict(0, ok, 2, False)[0] == "passed"
    v, why = PP._verdict(1, ok, 2, False)
    assert v == "failed" and "Nextflow exited 1" in why and "workflow itself" in why
    v, why = PP._verdict(0, [_task(), _task("Y (s)", "FAILED", "137")], 2, False)
    assert v == "failed" and "Y (s) (FAILED, exit 137)" in why
    v, why = PP._verdict(0, ok, 3, False)
    assert v == "failed" and "finished with 2 task(s); 3 expected" in why
    v, why = PP._verdict(None, [_task()], 2, True)
    assert v == "timed_out" and "1 of 2 task(s)" in why


def test_expected_tasks_count_per_sample_stages_per_row_and_cohort_stages_once():
    assert PP._expected_tasks(rnaseq_record()) == 9        # 3 rows x 3 per-sample stages
    assert PP._expected_tasks(de_record()) == 4 * 3 + 2    # 4 rows x 3 per-sample stages, 2 cohort stages


class TestPublishedResults:
    def test_every_published_output_is_found_per_row_with_its_size_and_sha256(self, tmp_path):
        rec = _record()
        for rel, data in PUBLISHED.items():
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_bytes(data)
        found, problems = PP.published_results(rec, tmp_path)
        assert problems == []
        assert [(r.path, r.stage, r.output, r.size_bytes, r.sha256) for r in found] == [
            ("SRR1039508/aligned.bam", "HISAT2", "bam", 4, hashlib.sha256(b"BAM\x01").hexdigest()),
            ("SRR1039508/SRR1039508.counts.tsv", "HTSEQ_COUNT", "counts", 4, hashlib.sha256(b"g\t7\n").hexdigest())]

    def test_a_missing_and_an_empty_result_are_each_named(self, tmp_path):
        rec = _record()
        (tmp_path / "SRR1039508").mkdir()
        (tmp_path / "SRR1039508" / "aligned.bam").write_bytes(b"")
        found, problems = PP.published_results(rec, tmp_path)
        assert problems == ["HISAT2.bam: results/SRR1039508/aligned.bam is empty",
                            "HTSEQ_COUNT.counts: nothing at results/SRR1039508/SRR1039508.counts.tsv"]
        assert [r.path for r in found] == ["SRR1039508/aligned.bam"]


class TestPreconditions:
    def test_no_runtime_refuses(self):
        rec = _record()
        rec.local_runtime = None
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_no_runtime" and "./scripts/setup.sh" in r["remedy"]

    def test_a_runtime_without_its_nextflow_binary_refuses(self, tmp_path):
        rec = _record()
        rec.local_runtime = pr.LocalRuntime(activate=_runtime(tmp_path).activate, nextflow=None)
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_no_runtime" and "no nextflow binary" in r["error"], r

    def test_a_missing_image_refuses_naming_it_and_the_remedy(self, monkeypatch, tmp_path):
        from agent.skills import run_production as rp
        rec = _record()
        rec.local_runtime = _runtime(tmp_path)
        monkeypatch.setattr(rp, "_docker_image_present", lambda image: False)
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_image_missing" and r["missing_images"] and "docker load" in r["remedy"]

    def test_a_missing_input_refuses_naming_it(self, monkeypatch, tmp_path):
        from agent.skills import run_production as rp
        rec = _record()
        rec.local_runtime = _runtime(tmp_path)
        monkeypatch.setattr(rp, "_docker_image_present", lambda image: True)
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_inputs_missing"
        assert any(p.endswith("SRR1039508_10K_R1.fastq.gz") for p in r["missing_inputs"]), r

    def test_an_index_prefix_whose_family_is_here_is_a_present_input(self, monkeypatch, tmp_path):
        """`-x {hisat2_index}` names `…/chr22`, a prefix of `chr22.1.ht2` …; nothing exists at
        the value itself, and the family beside it is what makes it present."""
        from agent.skills import run_production as rp
        monkeypatch.setattr(rp, "_docker_image_present", lambda image: True)
        rec = record_of(description_on_disk(tmp_path, ["SRR1039508"]), local_runtime=_runtime(tmp_path))
        prefix = rec.param("HISAT2_INDEX").default
        assert rec.param("HISAT2_INDEX").value_kind == "prefix"
        assert PP.check_preconditions(rec) is None
        for f in Path(prefix).parent.iterdir():
            f.unlink()
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_inputs_missing" and r["missing_inputs"] == [prefix], r


class TestRunProof:
    def _fake_run(self, monkeypatch, *, rc=0, trace=TRACE, timeout=False, published=PUBLISHED, stdout="out",
                  stderr="err"):
        """Stand in for `bash -c <launch>`: write the run's records where Nextflow writes
        them (`runs/<stamp>/` under the proof directory) and the published files under results/."""
        seen = {}

        def run(cmd, cwd=None, env=None, capture_output=None, text=None, timeout=None):
            seen.update(cmd=cmd, cwd=Path(cwd), env=env)
            stamp = cmd[-1].rsplit(" ", 1)[-1].strip("'\"")
            if timeout_flag["hit"]:
                raise subprocess.TimeoutExpired(cmd, timeout)
            run_dir = Path(cwd) / "runs" / stamp
            run_dir.mkdir(parents=True)
            (run_dir / "trace.txt").write_text(trace)
            (run_dir / "nextflow.log").write_text("log")
            for rel, data in published.items():
                (Path(cwd) / "results" / rel).parent.mkdir(parents=True, exist_ok=True)
                (Path(cwd) / "results" / rel).write_bytes(data)
            return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)
        timeout_flag = {"hit": timeout}
        monkeypatch.setattr(PP.subprocess, "run", run)
        return seen

    def test_the_files_the_build_wrote_run_in_scratch_and_the_records_move_into_the_directory(self, monkeypatch, tmp_path):
        rec = _record()
        pdir = tmp_path / "pipe"
        pdir.mkdir()
        (pdir / "main.nf").write_text("x")
        (pdir / "params.yaml").write_text("y")
        seen = self._fake_run(monkeypatch)
        proof = PP.run_proof(rec, pdir, files=["main.nf", "params.yaml"], timeout_s=10)
        assert proof.verdict == "passed", proof.reason
        assert seen["cwd"].is_relative_to(workspace.scratch_dir("pipeline_proofs"))
        assert (seen["cwd"] / "main.nf").read_text() == "x" and (seen["cwd"] / "params.yaml").read_text() == "y"
        assert seen["env"]["NXF_HOME"] == str(seen["cwd"] / ".nextflow_home")
        launch = seen["cmd"][-1]
        assert launch.startswith(f"source {rec.local_runtime.activate}") and "-profile local -params-file params.yaml" in launch
        assert f"--run_stamp {proof.stamp}" in launch and f"-log runs/{proof.stamp}/nextflow.log" in launch
        assert proof.run_record == f"runs/{proof.stamp}" and proof.samples == ["SRR1039508"]
        assert (pdir / proof.run_record / "trace.txt").is_file() and (pdir / proof.run_record / "nextflow.log").is_file()
        assert (pdir / proof.run_record / "proof.stdout").read_text() == "out"
        assert not (seen["cwd"] / proof.run_record).exists(), "the run's records moved, they were not copied"
        assert [t.name for t in proof.tasks] == ["HISAT2 (SRR1039508)", "SAMTOOLS (SRR1039508)", "HTSEQ_COUNT (SRR1039508)"]
        assert proof.tasks_expected == 3
        assert [r.path for r in proof.results] == list(PUBLISHED)
        assert proof.reason.endswith("and each of the 2 published result(s) is there and holds something"), proof.reason
        assert not (pdir / "results").exists(), "what the proof published stays under scratch"

    def test_a_clean_run_whose_result_is_missing_fails(self, monkeypatch, tmp_path):
        rec = _record()
        pdir = tmp_path / "pipe"
        pdir.mkdir()
        self._fake_run(monkeypatch, published={"SRR1039508/aligned.bam": b"BAM"})
        proof = PP.run_proof(rec, pdir, files=[], timeout_s=10)
        assert proof.verdict == "failed", proof.reason
        assert proof.reason == ("every task completed with exit 0, but 1 published result(s) are missing or empty: "
                                "HTSEQ_COUNT.counts: nothing at results/SRR1039508/SRR1039508.counts.tsv")
        assert [r.path for r in proof.results] == ["SRR1039508/aligned.bam"] and not (pdir / "runs").exists()

    def test_a_failed_run_names_the_task_and_a_timeout_says_so(self, monkeypatch, tmp_path):
        rec = _record()
        pdir = tmp_path / "pipe"
        pdir.mkdir()
        bad = TRACE.replace("HTSEQ_COUNT (SRR1039508)\tCOMPLETED\t0", "HTSEQ_COUNT (SRR1039508)\tFAILED\t1")
        self._fake_run(monkeypatch, rc=1, trace=bad)
        proof = PP.run_proof(rec, pdir, files=[], timeout_s=10)
        assert proof.verdict == "failed" and "HTSEQ_COUNT (SRR1039508) (FAILED, exit 1)" in proof.reason
        assert proof.nextflow_exit == 1
        run = Path(proof.run_dir) / proof.run_record
        assert (run / "trace.txt").is_file() and (run / "proof.stderr").read_text() == "err", \
            "a failed run's records stay beside its work/, where the remedy points"
        assert not (pdir / "runs").exists(), "nothing of a failed proof lands in the pipeline directory"
        self._fake_run(monkeypatch, timeout=True)
        proof = PP.run_proof(rec, pdir, files=[], timeout_s=10)
        assert proof.verdict == "timed_out" and proof.nextflow_exit is None


class TestNextflowError:
    def _proof(self, tmp_path, stdout: str, stderr: str) -> PipelineProof:
        run = tmp_path / "runs" / "s"
        run.mkdir(parents=True)
        (run / "proof.stdout").write_text(stdout)
        (run / "proof.stderr").write_text(stderr)
        return PipelineProof(verdict="failed", reason="r", stamp="s", run_dir=str(tmp_path), run_record="runs/s",
                             launch="l", samples=[], tasks_expected=1, tasks=[], results=[], nextflow_exit=1,
                             duration_s=0.0)

    def test_nextflows_own_error_report_is_handed_back_from_where_it_starts(self, tmp_path):
        out = "N E X T F L O W\nexecutor > local\nERROR ~ Error executing process > 'HISAT2 (s1)'\n\nCommand exit status:\n  1\n"
        assert PP.nextflow_error(self._proof(tmp_path, out, "")) == (
            "ERROR ~ Error executing process > 'HISAT2 (s1)'\n\nCommand exit status:\n  1")

    def test_without_a_report_the_end_of_stderr_is_handed_back(self, tmp_path):
        assert PP.nextflow_error(self._proof(tmp_path, "printed\n", "line 1\nJava not found\n")) == "line 1\nJava not found"
        assert PP.nextflow_error(self._proof(tmp_path / "b", "printed\n", "")) == "printed"


class TestTheTool:
    @pytest.fixture
    def description(self, tmp_path, monkeypatch) -> dict:
        frozen_envs(monkeypatch)
        return description_on_disk(tmp_path)

    def test_a_passed_proof_is_written_into_the_record_and_the_page(self, description, monkeypatch):
        calls = fake_proof(monkeypatch)
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "proven", out
        assert out["proof"]["verdict"] == "passed" and out["proof"]["tasks"] == 9 and out["proof"]["samples"][0] == "SRR1039508"
        assert len(out["proof"]["results"]) == 6 and out["proof"]["results"][0]["path"] == "SRR1039508/aligned.bam"
        assert calls[0]["files"] == out["files"]
        d = Path(out["dir"])
        assert out["proof"]["run_record"] == f"{d}/runs/20261028_120000"
        rec = pr.load_pipeline_record(d / ".pipeline" / "pipeline.yaml")
        assert rec.proof is not None and rec.proof.verdict == "passed" and len(rec.proof.tasks) == 9
        assert len(rec.proof.results) == 6
        page = (d / "pipeline.html").read_text()
        assert "ran over the 3 example rows" in page and "HISAT2 (SRR1039508)" in page
        assert (d / rec.proof.run_record / "trace.txt").is_file()
        from agent.skills.pipeline_render import parse_manifest
        manifest = parse_manifest((d / ".pipeline" / "MANIFEST.sha256").read_text())
        from agent.models.core_data import sha256_text
        assert manifest[".pipeline/pipeline.yaml"] == sha256_text((d / ".pipeline" / "pipeline.yaml").read_text())

    def test_a_failed_proof_takes_the_directory_back_and_names_where_the_run_is(self, description, monkeypatch):
        fake_proof(monkeypatch, verdict="failed")
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "broke" and out["code"] == "pipeline.proof_failed", out
        assert out["error"] == "the pipeline did not run clean over the description's rows: faked"
        assert "fix the description and build again" in out["remedy"]
        assert not (workspace.pipelines_dir() / "rnaseq_counts").exists(), "a failed proof leaves no pipeline directory"
        run = Path(out["proof_run"])
        assert (run / "trace.txt").is_file()
        assert f"The run is kept at {run.parent.parent}: runs/20261028_120000/nextflow.log" in out["remedy"], out["remedy"]
        assert len(out["tasks"]) == 9 and {t["status"] for t in out["tasks"]} == {"FAILED"}
        assert "nextflow_error" in out

    def test_a_precondition_refuses_before_a_file_is_written(self, description, monkeypatch):
        from agent import mcp_server as _ms
        monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
        from agent.skills.outcomes import refused
        monkeypatch.setattr(PP, "check_preconditions",
                            lambda record: refused("pipeline.proof_image_missing", success=False, error="no image", remedy="load it"))
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.proof_image_missing"
        assert out["pipeline"] == "rnaseq_counts"
        assert not (workspace.pipelines_dir() / "rnaseq_counts").exists()

    def test_the_tool_takes_background(self):
        from agent.skills.backgroundable import BACKGROUNDABLE
        assert "build_pipeline" in BACKGROUNDABLE
