"""A build proves its own pipeline: the directory as generated is written where it runs
and run once over the description's rows; the pipeline directory is written only after
that run passed, with the run's records in it and the verdict in the record.

Pinned: the trace is read into tasks; the verdict is every expected task completed with
exit 0 (a non-zero Nextflow exit, a failed task, a missing task and a timeout each name
their reason) AND every published result there and non-empty, each kept with its size and
sha256; the preconditions refuse before the proof starts (no runtime, no nextflow binary,
an image absent from the daemon, an input missing); the proof runs the directory it is
handed, with the runtime env's activation and the launcher's own nextflow line, and leaves
its records there; the tool writes nothing under the pipelines zone until the proof has
passed, then writes the files that ran with the proof in the record and the page, and a
manifest every written file agrees with; a failed proof leaves an earlier build of the
same name as it was, keeps its run for diagnosis and hands back what Nextflow said.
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
from agent.skills.pipeline_record import ProofTask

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

    def test_a_file_that_is_also_an_indexs_prefix_must_itself_be_there(self, monkeypatch, tmp_path):
        """A FASTA and the index beside it share one path. The index's files being there
        does not make the FASTA present."""
        from pipeline_fixtures import probe_description

        from agent.skills import run_production as rp
        monkeypatch.setattr(rp, "_docker_image_present", lambda image: True)
        fa = tmp_path / "g.fa"
        (tmp_path / "g.fa.bwt").write_text("i")
        rec = record_of(probe_description(
            {"sim": {"run": "tool sim {genome} > {sample}.fq", "out": {"fq": "{sample}.fq"}},
             "map": {"run": "tool map {index} {sim.fq} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
            params={"genome": {"file": str(fa)}, "index": {"prefix": str(fa)}}), local_runtime=_runtime(tmp_path))
        r = PP.check_preconditions(rec)
        assert r["code"] == "pipeline.proof_inputs_missing" and r["missing_inputs"] == [str(fa)], r
        fa.write_text(">1\nACGT\n")
        assert PP.check_preconditions(rec) is None
        (tmp_path / "g.fa.bwt").unlink()
        fa.unlink()
        (tmp_path / "g.fa.fai").write_text("i")   # the family alone
        assert PP.check_preconditions(rec)["missing_inputs"] == [str(fa)]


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

    def test_a_proof_directory_is_fresh_and_under_scratch(self):
        stamp, d = PP.new_proof_dir("p")
        assert d == workspace.scratch_dir("pipeline_proofs", "p", stamp) and d.is_dir() and not any(d.iterdir())

    def test_the_directory_it_is_handed_runs_where_it_is_and_the_records_stay_there(self, monkeypatch, tmp_path):
        rec = _record()
        seen = self._fake_run(monkeypatch)
        proof = PP.run_proof(rec, tmp_path, "20261028_120000", timeout_s=10)
        assert proof.verdict == "passed", proof.reason
        assert seen["cwd"] == tmp_path and proof.run_dir == str(tmp_path)
        assert seen["env"]["NXF_HOME"] == str(tmp_path / ".nextflow_home")
        launch = seen["cmd"][-1]
        assert launch.startswith(f"source {rec.local_runtime.activate}") and "-profile local -params-file params.yaml" in launch
        assert "--run_stamp 20261028_120000" in launch and "-log runs/20261028_120000/nextflow.log" in launch
        assert proof.stamp == "20261028_120000" and proof.run_record == "runs/20261028_120000"
        assert proof.samples == ["SRR1039508"]
        records = tmp_path / proof.run_record
        assert (records / "trace.txt").is_file() and (records / "nextflow.log").is_file()
        assert (records / "proof.stdout").read_text() == "out"
        assert [t.name for t in proof.tasks] == ["HISAT2 (SRR1039508)", "SAMTOOLS (SRR1039508)", "HTSEQ_COUNT (SRR1039508)"]
        assert proof.tasks_expected == 3
        assert [r.path for r in proof.results] == list(PUBLISHED)
        assert proof.reason.endswith("and each of the 2 published result(s) is there and holds something"), proof.reason

    def test_a_kept_proofs_records_move_into_the_pipeline_directory(self, monkeypatch, tmp_path):
        self._fake_run(monkeypatch)
        ran, pdir = tmp_path / "ran", tmp_path / "pipe"
        ran.mkdir()
        proof = PP.run_proof(_record(), ran, "20261028_120000", timeout_s=10)
        PP.keep_run_records(proof, ran, pdir)
        assert (pdir / proof.run_record / "trace.txt").is_file() and (pdir / proof.run_record / "proof.stdout").is_file()
        assert not (ran / proof.run_record).exists(), "the run's records moved, they were not copied"
        assert (ran / "results").is_dir() and not (pdir / "results").exists(), "what the proof published stays where it ran"

    def test_a_clean_run_whose_result_is_missing_fails(self, monkeypatch, tmp_path):
        self._fake_run(monkeypatch, published={"SRR1039508/aligned.bam": b"BAM"})
        proof = PP.run_proof(_record(), tmp_path, "s", timeout_s=10)
        assert proof.verdict == "failed", proof.reason
        assert proof.reason == ("every task completed with exit 0, but 1 published result(s) are missing or empty: "
                                "HTSEQ_COUNT.counts: nothing at results/SRR1039508/SRR1039508.counts.tsv")
        assert [r.path for r in proof.results] == ["SRR1039508/aligned.bam"]

    def test_a_failed_run_names_the_task_and_a_timeout_says_so(self, monkeypatch, tmp_path):
        rec = _record()
        bad = TRACE.replace("HTSEQ_COUNT (SRR1039508)\tCOMPLETED\t0", "HTSEQ_COUNT (SRR1039508)\tFAILED\t1")
        self._fake_run(monkeypatch, rc=1, trace=bad)
        (tmp_path / "a").mkdir()
        proof = PP.run_proof(rec, tmp_path / "a", "s", timeout_s=10)
        assert proof.verdict == "failed" and "HTSEQ_COUNT (SRR1039508) (FAILED, exit 1)" in proof.reason
        assert proof.nextflow_exit == 1
        run = Path(proof.run_dir) / proof.run_record
        assert (run / "trace.txt").is_file() and (run / "proof.stderr").read_text() == "err", \
            "a failed run's records stay beside its work/, where the remedy points"
        self._fake_run(monkeypatch, timeout=True)
        (tmp_path / "b").mkdir()
        proof = PP.run_proof(rec, tmp_path / "b", "s", timeout_s=10)
        assert proof.verdict == "timed_out" and proof.nextflow_exit is None


class TestNextflowError:
    def _records(self, tmp_path, stdout: str, stderr: str) -> Path:
        run = tmp_path / "runs" / "s"
        run.mkdir(parents=True)
        (run / "proof.stdout").write_text(stdout)
        (run / "proof.stderr").write_text(stderr)
        return run

    def test_nextflows_own_error_report_is_handed_back_from_where_it_starts(self, tmp_path):
        out = "N E X T F L O W\nexecutor > local\nERROR ~ Error executing process > 'HISAT2 (s1)'\n\nCommand exit status:\n  1\n"
        assert PP.nextflow_error(self._records(tmp_path, out, "")) == (
            "ERROR ~ Error executing process > 'HISAT2 (s1)'\n\nCommand exit status:\n  1")

    def test_without_a_report_the_end_of_stderr_is_handed_back(self, tmp_path):
        assert PP.nextflow_error(self._records(tmp_path, "printed\n", "line 1\nJava not found\n")) == "line 1\nJava not found"
        assert PP.nextflow_error(self._records(tmp_path / "b", "printed\n", "")) == "printed"

    def test_where_tasks_failed_only_a_report_is_nextflows_error(self, tmp_path):
        """Nextflow gives a task it set aside one line; the end of what the run printed is
        then a banner or an update notice, and is not handed back as an error."""
        notice = "Nextflow 26.10.9 is available - Please consider updating your version to it\n"
        aside = "[42/3648ed] NOTE: Process `ALIGN (MIXED01)` terminated with an error exit status (1) -- Error is ignored\n"
        assert PP.nextflow_error(self._records(tmp_path, aside, notice), report_only=True) == ""
        report = "ERROR ~ No such file or directory: /data/s3_R1.fastq.gz\n"
        assert PP.nextflow_error(self._records(tmp_path / "b", aside + report, notice), report_only=True) == report.strip()


class TestFailedTaskLogs:
    """Why a task failed is what it printed, in `.command.log` in its own work directory."""

    def _run(self, tmp_path, tasks) -> Path:
        records = tmp_path / "runs" / "s"
        records.mkdir(parents=True)
        lines = ["task_id\tname\tstatus\texit\tworkdir"]
        for n, (name, status, log) in enumerate(tasks, 1):
            wd = tmp_path / "work" / f"{n:02d}"
            wd.mkdir(parents=True)
            if log is not None:
                (wd / ".command.log").write_bytes(log)
            lines.append(f"{n}\t{name}\t{status}\t{'0' if status == 'COMPLETED' else '1'}\t{wd}")
        (records / "trace.txt").write_text("\n".join(lines) + "\n")
        return records

    def test_each_failed_task_has_the_end_of_its_own_log_and_no_other_task_does(self, tmp_path):
        from agent.skills.cluster_jobs import LOG_END_BYTES
        long = b"".join(b"[M::process] read %d0000 sequences\n" % n for n in range(400)) + b"Killed\n"
        records = self._run(tmp_path, [("ALIGN (a)", "COMPLETED", b"aligned\n"), ("ALIGN (b)", "FAILED", long),
                                       ("ALIGN (c)", "FAILED", None), ("ALIGN (d)", "FAILED", b" \n"),
                                       ("ALIGN (e)", "FAILED", b"BAM\x01\xff\nno space left on device\n")])
        ends = PP.failed_task_logs(records)
        assert set(ends) == {"ALIGN (b)", "ALIGN (e)"}
        assert ends["ALIGN (b)"].endswith("Killed") and len(ends["ALIGN (b)"]) <= LOG_END_BYTES < len(long)
        assert long.decode().strip().endswith(ends["ALIGN (b)"])
        assert ends["ALIGN (e)"] == "BAM\x01\ufffd\nno space left on device"

    def test_the_first_few_failed_tasks_are_read_and_a_run_elsewhere_has_none(self, tmp_path, monkeypatch):
        from agent.skills.cluster_jobs import FAILED_LOGS
        many = self._run(tmp_path, [(f"ALIGN (s{n})", "FAILED", b"stopped\n") for n in range(FAILED_LOGS + 2)])
        assert list(PP.failed_task_logs(many)) == [f"ALIGN (s{n})" for n in range(FAILED_LOGS)]
        # a trace pulled back from a cluster names work directories that are not on this machine
        (many / "trace.txt").write_text("task_id\tname\tstatus\texit\tworkdir\n"
                                        "1\tALIGN (a)\tFAILED\t1\t/scratch/not/here/ab/cdef\n"
                                        "2\tALIGN (b)\tFAILED\t1\t\n")
        monkeypatch.chdir(tmp_path)
        (tmp_path / ".command.log").write_text("a log in the directory this process runs in\n")
        assert PP.failed_task_logs(many) == {}, "a row that names no work directory reads no file"
        assert PP.failed_task_logs(tmp_path / "no_such_run") == {}


#: What the proof ran and the build keeps byte for byte; the other three files gain the proof.
_RECORD_FILES = {".pipeline/MANIFEST.sha256", ".pipeline/pipeline.yaml", "pipeline.html"}
CLUSTER = {"name": "cluster", "type": "ssh", "host": "h", "user": "u", "email": "someone@example.org",
           "apptainer_module": "apptainer/1.4.1", "nextflow_module": "nextflow/25.04.7",
           "slurm": {"account": "acct_demo", "partition": "cpu_part"},
           "container_upload_target": {"path": "/cluster/containers", "permissions": ["upload"]}}


def _edited(d: Path) -> list[str]:
    from agent.skills.pipeline_render import MANIFEST_PATH, _edited_since_render, parse_manifest
    return _edited_since_render(d, parse_manifest((d / MANIFEST_PATH).read_text()))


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
        stamp = calls[0]["stamp"]
        assert out["proof"]["run_record"] == f"{d}/runs/{stamp}"
        assert out["proof"]["results_dir"] == f"{calls[0]['proof_dir']}/results"
        rec = pr.load_pipeline_record(d / ".pipeline" / "pipeline.yaml")
        assert rec.proof is not None and rec.proof.verdict == "passed" and len(rec.proof.tasks) == 9
        assert len(rec.proof.results) == 6
        page = (d / "pipeline.html").read_text()
        assert "ran over the 3 example rows" in page and "HISAT2 (SRR1039508)" in page
        assert (d / rec.proof.run_record / "trace.txt").is_file()
        assert not (calls[0]["proof_dir"] / rec.proof.run_record).exists(), "the run's records moved into the pipeline"
        assert _edited(d) == []

    def test_nothing_is_under_the_pipelines_zone_until_the_proof_has_passed(self, description, monkeypatch):
        calls = fake_proof(monkeypatch)
        real = PP.run_proof
        seen = {}

        def run(record, proof_dir, stamp, **kw):
            seen["there"] = (workspace.pipelines_dir() / "rnaseq_counts").exists()
            seen["ran_in"] = Path(proof_dir)
            return real(record, proof_dir, stamp, **kw)
        monkeypatch.setattr(PP, "run_proof", run)
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "proven" and seen["there"] is False
        assert seen["ran_in"].is_relative_to(workspace.scratch_dir("pipeline_proofs", "rnaseq_counts"))
        assert calls[0]["files"] == out["files"], "the proof directory holds the whole directory, record and page included"

    def test_the_files_kept_are_the_files_the_proof_ran(self, description, monkeypatch):
        """Byte for byte, for every file but the three that are written again from the record
        once it carries the proof."""
        calls = fake_proof(monkeypatch)
        out = PT.build_pipeline(description=description)
        ran, kept = calls[0]["proof_dir"], Path(out["dir"])
        same = [rel for rel in out["files"] if rel not in _RECORD_FILES]
        assert same == ["launcher.sh", "main.nf", "nextflow.config", "params.yaml", "samples.csv"]
        for rel in same:
            assert (kept / rel).read_bytes() == (ran / rel).read_bytes(), rel
        before = "no proof on this page"
        assert before in (ran / "pipeline.html").read_text() and before not in (kept / "pipeline.html").read_text()

    def test_a_pipeline_built_for_a_compute_env_is_not_reported_as_edited(self, description, monkeypatch):
        """The launcher and the config carry the env's policy and modules; the manifest
        written with the proof must describe those files, not ones generated without the env."""
        from agent.skills import compute_access
        fake_proof(monkeypatch)
        monkeypatch.setattr(compute_access, "load_access", lambda path=None: {"compute_envs": [CLUSTER]})
        monkeypatch.setattr(compute_access, "get_compute_env", lambda name, access: CLUSTER)
        out = PT.build_pipeline(description=description, compute_env="cluster")
        assert out["outcome"] == "proven", out
        d = Path(out["dir"])
        assert "#SBATCH --account=acct_demo" in (d / "launcher.sh").read_text()
        assert _edited(d) == []
        again = PT.build_pipeline(description=description, compute_env="cluster")
        assert again["outcome"] == "proven" and again["replaced_previous_build"] is True, again

    def test_a_failed_proof_writes_nothing_and_names_where_the_run_is(self, description, monkeypatch):
        calls = fake_proof(monkeypatch, verdict="failed")
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "broke" and out["code"] == "pipeline.proof_failed", out
        assert out["error"] == "the pipeline did not run clean over the description's rows: faked"
        assert "fix the description and build again" in out["remedy"]
        assert not (workspace.pipelines_dir() / "rnaseq_counts").exists(), "a failed proof leaves no pipeline directory"
        run = Path(out["proof_run"])
        assert run == calls[0]["proof_dir"] / "runs" / calls[0]["stamp"] and (run / "trace.txt").is_file()
        assert f"The run is kept at {calls[0]['proof_dir']}: runs/{calls[0]['stamp']}/nextflow.log" in out["remedy"], out["remedy"]
        assert len(out["tasks"]) == 9 and {t["status"] for t in out["tasks"]} == {"FAILED"}
        assert "nextflow_error" not in out, "the tasks failed and Nextflow reported no error of its own"

    def test_a_failed_proofs_answer_says_what_each_failed_task_printed(self, description, monkeypatch):
        """A task that fails stops only its own sample, so the answer names every task that
        failed, each with the end of its own log, and Nextflow's error only when it reported one."""
        calls = fake_proof(monkeypatch, verdict="failed")
        faked = PP.run_proof

        def run(record, proof_dir, stamp, **kw):
            proof = faked(record, proof_dir, stamp, **kw)
            records, lines = Path(proof_dir) / "runs" / stamp, ["task_id\tname\tstatus\texit\tworkdir"]
            for n, t in enumerate(proof.tasks[:2], 1):
                wd = Path(proof_dir) / "work" / f"{n:02d}"
                wd.mkdir(parents=True, exist_ok=True)      # two builds in one second share a stamp
                (wd / ".command.log").write_text(f"{t.name}: paired reads have different names\n")
                lines.append(f"{n}\t{t.name}\tFAILED\t1\t{wd}")
            (records / "trace.txt").write_text("\n".join(lines) + "\n")
            (records / "proof.stdout").write_text(self.printed)
            return proof
        monkeypatch.setattr(PP, "run_proof", run)

        self.printed = "N E X T F L O W\n[ab/cdef01] NOTE: Process `X (s1)` terminated with an error exit status (1) -- Error is ignored\n"
        out = PT.build_pipeline(description=description)
        first, second, third = out["tasks"][:3]
        assert first["log_end"] == f"{first['name']}: paired reads have different names"
        assert second["log_end"] == f"{second['name']}: paired reads have different names" and "log_end" not in third
        assert "nextflow_error" not in out and "carries the end of its own log above (`log_end`)" in out["remedy"]

        self.printed += "ERROR ~ No such file or directory: /data/s3_R1.fastq.gz\n"
        out = PT.build_pipeline(description=description)
        assert out["nextflow_error"] == "ERROR ~ No such file or directory: /data/s3_R1.fastq.gz"
        assert len(calls) == 2

    def test_the_directory_a_failed_proof_leaves_cannot_be_launched(self, description, tmp_path, monkeypatch):
        """The answer of a failed build names the directory its proof ran in, and every
        generated file is in it: a launch pointed at it is refused."""
        import yaml

        from agent.skills import run_production
        calls = fake_proof(monkeypatch, verdict="failed")
        assert PT.build_pipeline(description=description)["code"] == "pipeline.proof_failed"
        left = calls[0]["proof_dir"]
        assert (left / "main.nf").is_file() and (left / ".pipeline" / "pipeline.yaml").is_file()
        runs = tmp_path / "runs"; runs.mkdir()
        workspace.projects_access_path().write_text(yaml.safe_dump({
            "compute_envs": [{"name": "laptop", "type": "local", "container_upload_target": None}],
            "projects": [{"name": "demo", "compute_envs": ["laptop"], "directories": [
                {"env": "laptop", "path": str(runs), "permissions": ["upload", "exec"], "description": "x"}]}]}))
        out = run_production.run_production_pipeline("demo", "laptop", str(left), str(runs / "run1"))
        assert (out["outcome"], out["code"]) == ("refused", "run_production.pipeline_not_proven"), out
        assert not (runs / "run1").exists()

    def test_a_failed_proof_leaves_an_earlier_build_of_the_name_as_it_was(self, description, monkeypatch):
        fake_proof(monkeypatch)
        first = PT.build_pipeline(description=description)
        d = Path(first["dir"])
        before = {f.relative_to(d).as_posix(): f.read_bytes() for f in sorted(d.rglob("*")) if f.is_file()}
        fake_proof(monkeypatch, verdict="failed")
        description["params"]["stranded"]["value"] = "no"
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.proof_failed", out
        assert {f.relative_to(d).as_posix(): f.read_bytes() for f in sorted(d.rglob("*")) if f.is_file()} == before
        assert pr.load_pipeline_record(d / ".pipeline" / "pipeline.yaml").proof.verdict == "passed"

    def test_a_precondition_refuses_before_the_proof_starts(self, description, monkeypatch):
        from agent import mcp_server as _ms
        monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
        from agent.skills.outcomes import refused
        monkeypatch.setattr(PP, "check_preconditions",
                            lambda record: refused("pipeline.proof_image_missing", success=False, error="no image", remedy="load it"))
        monkeypatch.setattr(PP, "run_proof", lambda *a, **kw: pytest.fail("the proof must not start"))
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.proof_image_missing"
        assert out["pipeline"] == "rnaseq_counts"
        assert not (workspace.pipelines_dir() / "rnaseq_counts").exists()

    def test_the_tool_takes_background(self):
        from agent.skills.backgroundable import BACKGROUNDABLE
        assert "build_pipeline" in BACKGROUNDABLE
