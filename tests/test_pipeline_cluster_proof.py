"""A build can prove its pipeline ON THE CLUSTER it was built for: the directory as
generated is launched there the way a production run is, the manager job is waited for,
the run's records are pulled back, and the published results are read from one listing.

No ssh and no scheduler here: the cluster is a fake that records what it was asked
(`FakeCluster` for what a launch asks, `_Proof` for what a proof asks after it). The
launch itself is the real `run_production_pipeline`.

Pinned:
  - the proof: it is launched from the directory the build wrote, into a fresh directory
    of the project's part of the agent's scratch, over the description's own rows; a
    launch that refuses is handed back and nothing waits; the verdict is read off the
    manager job's state, the trace that came back and the listing (sizes kept, nothing
    hashed); a manager that died, a failed task, a missing or empty result, records that
    do not come back and a listing that cannot be read each fail it with their reason;
    a job that is over is looked at again until its run's records are read, and a clean
    manager whose records are never found fails saying so;
    the time limit cancels the job it submitted, unless the project may no longer use
    the cluster; a status that cannot be read is said once and asked for again; a status or a
    download that is REFUSED is not asked for again, and the job is left, named; a
    manager that died before Nextflow started brings its own log back
  - the tool: the env and the project must be named and known, and the call detached;
    a detached call checks those before it spawns and never asks for Docker; the shared
    files are looked at on the cluster and anchored by what is there; an image that is
    not staged is the launch's own refusal and nothing is built; a pipeline proven there
    is written with its run records, and its record, page and inventory row say where
    it ran; the directory that ran on the cluster is given the same record and page, and
    a refresh that fails is said while the pipeline is still built
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pipeline_fixtures import CLUSTER as HPC
from pipeline_fixtures import (ENV_NAME, ENVS, GTF, INDEX, REQUEST_KEY, SAMPLES, FakeCluster, frozen_envs, reads,
                               rnaseq_description, rnaseq_record, write_cluster_access)

from agent.mcp_tools import pipeline_tools as PT
from agent.skills import cluster_jobs, stage_apptainer, submit_workflow, workspace
from agent.skills import pipeline_proof as PP
from agent.skills import pipeline_record as pr
from agent.skills.pipeline_render import render_pipeline_files, write_pipeline_dir

#: Where the fixture's environment is staged on that env, as the build writes it into nextflow.config.
SIF = stage_apptainer.sif_remote_path(HPC, ENVS[ENV_NAME], REQUEST_KEY)
#: What the description's rows and params name, on the cluster.
DATA = {GTF, *(reads(s) for s in SAMPLES)}
#: The stamp the launcher took on the cluster, as the manager's log names the run's records.
RUN = "runs/20261228_101500"
JOB = "4242"


@pytest.fixture(autouse=True)
def access():
    write_cluster_access()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(PP.time, "monotonic", c.monotonic)
    monkeypatch.setattr(PP.time, "sleep", c.sleep)
    return c


def _status(state="COMPLETED", exit_code="0:0", *, stamp=RUN, summary=None, manager_log="") -> dict:
    """One look at the manager job, its verdict the system's own reading of the row."""
    row = {"job_id": JOB, "state": state, "elapsed": "00:03:10", "exit_code": exit_code, "nodelist": "n1",
           "reason": "None", "start": "a", "end": "b"}
    row["verdict"], row["verdict_reason"] = cluster_jobs.classify_sacct_row(row)
    return {"compute_env": "hpc", "job_id": JOB, "jobs": [row],
            "pipeline": {"verdict": "succeeded", "task_summary": summary or {}, "stamp": stamp,
                         "manager_log": manager_log, "tasks": []}}


def _trace(record, *, failed=()) -> bytes:
    lines = ["task_id\tnative_id\tname\tstatus\texit\tsubmit\tstart\tcomplete\trealtime\t%cpu\tpeak_rss\tcontainer\tworkdir"]
    n = 0
    for s in record.stages:
        for r in (record.samplesheet.rows if s.scope == "per_sample" else [None]):
            n += 1
            name = f"{s.name} ({r['sample']})" if r else s.name
            bad = name in failed
            lines.append(f"{n}\t{500 + n}\t{name}\t{'FAILED' if bad else 'COMPLETED'}\t{'1' if bad else '0'}\ta\tb\tc\t"
                         f"12s\t95.0%\t210 MB\t{s.sif_path}\t/scratch/w/{n}")
    return ("\n".join(lines) + "\n").encode()


def _published(record) -> dict:
    """The run's results directory with every published file there, 10 bytes each."""
    out: dict = {}
    for row in record.samplesheet.rows:
        out[row["sample"]] = ("dir", 4096)
        out[f"{row['sample']}/aligned.bam"] = ("file", 10)
        out[f"{row['sample']}/{row['sample']}.counts.tsv"] = ("file", 10)
    return out


class _Proof(FakeCluster):
    """The cluster of a proof: besides what a launch asks, what the scheduler says of the
    manager job at each look, what the run left there, and what was asked for back."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.looks: list = []           # the statuses, in order; the last one repeats
        self.asked: list = []           # (job id, run directory, wait_s) of every look
        self.files: dict = {}           # {remote path: bytes, or {relative path: bytes} for a directory}
        self.downloads: list = []       # (remote, local) of every download asked for
        self.download_error = ""
        self.download_outcome = "broke"
        self.cancelled: list = []
        self.listing: dict = {}         # the results directory: {relative path: (file | dir, bytes)}
        self.listing_error = ""
        self.listed: list = []

    def install(self, monkeypatch):
        super().install(monkeypatch)
        from agent.skills import transfer

        def status(project_name, compute_env_name, job_id, *, run_dir="", wait_s=0, access_path=None, timeout=60):
            self.asked.append((job_id, run_dir, wait_s))
            return self.looks.pop(0) if len(self.looks) > 1 else self.looks[0]
        monkeypatch.setattr(cluster_jobs, "cluster_job_status", status)

        def download(project_name, compute_env_name, remote_abs_path, local_path, access_path=None, timeout=600):
            self.downloads.append((remote_abs_path, local_path))
            held = self.files.get(remote_abs_path)
            if self.download_error or held is None:
                return {"outcome": self.download_outcome, "code": "transfer.failed",
                        "error": self.download_error or f"{remote_abs_path}: no such file"}
            local = Path(local_path)
            assert not local.exists() and local.parent.is_dir(), "a download lands where nothing is yet"
            for rel, data in (held.items() if isinstance(held, dict) else [("", held)]):
                dst = local / rel if rel else local
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
            return {"local_path": local_path}
        monkeypatch.setattr(transfer, "download", download)
        monkeypatch.setattr(submit_workflow, "scancel_via_ssh",
                            lambda env, job_id, *, timeout=60: self.cancelled.append(job_id) or {"cancelled": job_id})

        def listing(project_name, compute_env, results_dir, *, timeout=120):
            self.listed.append((project_name, compute_env, results_dir))
            return (None, self.listing_error) if self.listing_error else (dict(self.listing), "")
        monkeypatch.setattr(PP, "_cluster_listing", listing)
        return self


def _written(record) -> tuple[str, Path, str]:
    """The directory a build writes before a proof on the cluster, and where that proof runs."""
    stamp, proof_dir = PP.new_proof_dir(record.name)
    write_pipeline_dir(render_pipeline_files(record, env=HPC), proof_dir, {})
    return stamp, proof_dir, f"/scratch/agent/demo/pipeline_proofs/{record.name}/{stamp}"


def _record():
    return rnaseq_record(compute_env="hpc", sif_paths={REQUEST_KEY: SIF},
                         modules=["apptainer/1.5.0", "nextflow/25.04.7"])


def _ran_clean(monkeypatch, record, remote: str) -> _Proof:
    """A cluster where the proof of `record` runs clean in `remote`."""
    c = _Proof(existing=DATA, sifs={SIF}).install(monkeypatch)
    c.looks = [_status()]
    c.files[f"{remote}/{RUN}"] = {"trace.txt": _trace(record), "nextflow.log": b"log\n",
                                 f"{record.name}-{JOB}.out": b"run records: runs/20261228_101500/\n"}
    c.listing = _published(record)
    return c


def _prove(record, proof_dir, stamp, **kw):
    said: list = []
    proof, stop = PP.run_cluster_proof(record, proof_dir, stamp, project_name="demo", compute_env="hpc",
                                       say=said.append, **kw)
    return proof, stop, said


# ===========================================================================
# The proof
# ===========================================================================

class TestTheProofOnTheCluster:
    def test_it_is_launched_from_the_written_directory_into_the_projects_scratch_and_read_back(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        proof, stop, said = _prove(record, proof_dir, stamp)
        assert stop is None and proof.verdict == "passed", proof
        assert (proof.locus, proof.job_id, proof.run_dir, proof.run_record) == ("cluster", JOB, remote, RUN)
        assert proof.launch == f"cd {remote} && sbatch launcher.sh" and proof.nextflow_exit == 0
        assert proof.reason == ("every one of the 9 task(s) completed with exit 0, and each of the 6 published "
                                "result(s) is there and holds something")
        # the launch: the directory as written, with the description's own rows as its samplesheet
        assert c.sbatch["dir"] == remote
        assert c.sent[f"{remote}/main.nf"] == (proof_dir / "main.nf").read_bytes()
        assert c.sent[f"{remote}/samples.csv"] == (proof_dir / "samples.csv").read_bytes()
        assert c.sent[f"{remote}/launcher.sh"] == (proof_dir / "launcher.sh").read_bytes()
        # the wait watched that job in that directory, and the records came back beside the files
        assert c.asked[0][:2] == (JOB, remote)
        assert c.downloads == [(f"{remote}/{RUN}", str(proof_dir / RUN))]
        assert [t.name for t in proof.tasks][:2] == ["HISAT2 (SRR1039508)", "HISAT2 (SRR1039509)"]
        assert proof.tasks[0].peak_rss == "210 MB" and proof.tasks[0].container == SIF
        # the results: one listing of the run's results directory; sizes kept, nothing hashed
        assert c.listed == [("demo", "hpc", f"{remote}/results")]
        assert [(r.path, r.size_bytes, r.sha256) for r in proof.results][:2] == [
            ("SRR1039508/aligned.bam", 10, None), ("SRR1039509/aligned.bam", 10, None)]
        assert c.cancelled == []
        assert said[0] == f"submitted as job {JOB} on hpc; the run is in {remote}; to stop it by hand: scancel {JOB}"

    def test_a_launch_that_refuses_is_handed_back_and_nothing_waits(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.sifs.clear()
        proof, stop, said = _prove(record, proof_dir, stamp)
        assert proof is None and stop["code"] == "run_production.sif_not_staged", stop
        assert f"freeze_request_key={REQUEST_KEY!r}" in stop["remedy"]
        assert c.sbatch is None and c.asked == [] and c.downloads == [] and said == []

    def test_a_manager_that_died_fails_the_proof_with_the_schedulers_reason(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status("FAILED", "1:0")]
        c.files[f"{remote}/{RUN}"]["trace.txt"] = _trace(record, failed={"SAMTOOLS (SRR1039509)"})
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and proof.nextflow_exit == 1 and proof.results == []
        assert proof.reason == (f"the manager job {JOB} did not end clean: the job failed (state=FAILED, exit_code=1:0); "
                                f"failed task(s): SAMTOOLS (SRR1039509) (FAILED, exit 1)")
        assert c.listed == [], "the results of a run that failed are not read"

    def test_a_manager_killed_by_the_scheduler_is_not_a_pass_though_its_exit_code_is_zero(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status("TIMEOUT", "0:0")]
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and proof.nextflow_exit is None
        assert "hit its wall-clock limit" in proof.reason and "no task failed" in proof.reason

    def test_a_task_missing_from_the_trace_fails_a_run_whose_manager_ended_clean(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.files[f"{remote}/{RUN}"]["trace.txt"] = b"\n".join(_trace(record).splitlines()[:-1]) + b"\n"
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and proof.reason.startswith("the run finished with 8 task(s); 9 expected")

    def test_a_result_missing_or_empty_on_the_cluster_fails_the_proof(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        del c.listing["SRR1039509/aligned.bam"]
        c.listing["SRR1039512/SRR1039512.counts.tsv"] = ("file", 0)
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed"
        assert proof.reason == ("every task completed with exit 0, but 2 published result(s) are missing or empty: "
                                "HISAT2.bam: nothing at results/SRR1039509/aligned.bam; "
                                "HTSEQ_COUNT.counts: results/SRR1039512/SRR1039512.counts.tsv is empty")

    def test_results_that_cannot_be_listed_are_not_taken_as_there(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.listing_error = "listing /x failed (rc=255): Connection closed"
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and proof.results == []
        assert proof.reason == ("every task completed with exit 0, but the published results could not be checked: "
                                "listing /x failed (rc=255): Connection closed")

    def test_records_that_do_not_come_back_fail_the_proof_after_three_tries(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.download_error = "scp: Connection closed"
        proof, _, said = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and len(c.downloads) == 3
        assert proof.reason == (f"the manager job {JOB} ended (COMPLETED 0:0), but the run's records could not be "
                                f"brought back from {remote}/{RUN}: scp: Connection closed")
        assert said[-1] == f"{remote}/{RUN} did not arrive (attempt 3 of 3): scp: Connection closed"
        assert (proof_dir / RUN).is_dir(), "the record directory the answer names is there, empty"

    def test_the_time_limit_cancels_the_job_it_submitted(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status("RUNNING", "0:0", summary={"COMPLETED": 4, "RUNNING": 2})]
        c.files[f"{remote}/{RUN}"]["trace.txt"] = b"\n".join(_trace(record).splitlines()[:5]) + b"\n"
        proof, _, said = _prove(record, proof_dir, stamp, timeout_s=600)
        assert proof.verdict == "timed_out" and c.cancelled == [JOB] and proof.nextflow_exit is None
        assert proof.reason == (
            f"the manager job {JOB} had not ended at the proof's time limit, 600 s after it was submitted (the last "
            f"state read: RUNNING); 4 of 9 task(s) had a trace line; it was cancelled (scancel {JOB}); tasks it had "
            f"submitted may outlive it (`squeue -u $USER` lists them)")
        assert c.asked[0][2] == 540 and c.asked[-1][2] < 540, "each look waits no longer than the time that is left"
        assert said[1] == "manager job RUNNING; tasks: 4 COMPLETED, 2 RUNNING"
        assert said.count(said[1]) == 1, "a state is said once, not at every look"
        assert said[-1] == f"the proof's time limit (600 s) passed; it was cancelled (scancel {JOB})"
        assert (proof_dir / RUN / "trace.txt").is_file(), "what the run had recorded is brought back for the diagnosis"

    def test_a_cancel_that_fails_is_said_with_the_line_that_stops_the_job(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status("PENDING", "0:0", stamp="")]
        monkeypatch.setattr(submit_workflow, "scancel_via_ssh",
                            lambda env, job_id, *, timeout=60: {"outcome": "broke", "error": "ssh: no session"})
        proof, _, _ = _prove(record, proof_dir, stamp, timeout_s=60)
        assert proof.verdict == "timed_out"
        assert f"cancelling it failed (ssh: no session): `scancel {JOB}` on the cluster stops it" in proof.reason
        assert "the last state read: PENDING" in proof.reason and "0 of 9 task(s)" in proof.reason

    def test_a_status_that_cannot_be_read_is_asked_for_again(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        down = {"outcome": "broke", "code": "cluster.status_ssh_failed", "error": "ssh: Connection refused"}
        c.looks = [down, dict(down), _status("RUNNING", "0:0"), _status()]
        proof, _, said = _prove(record, proof_dir, stamp)
        assert proof.verdict == "passed" and len(c.asked) == 4
        assert said[1] == "the job's state could not be read (ssh: Connection refused); asking again every 30 s"
        assert said.count(said[1]) == 1, "the same unread state is said once, so the job's id stays in the log's tail"
        assert clock.now >= 1060, "an unread state is waited out before the next look, not asked for in a spin"

    def test_a_status_that_is_refused_ends_the_wait_and_leaves_the_job_named(self, monkeypatch, clock):
        """A refusal does not change by asking again: the wait must not run to the time
        limit repeating it, and nothing is cancelled on a cluster the project may no
        longer touch."""
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        gone = "PermissionDenied: project 'demo' has no compute_env_access entry for compute_env 'hpc'"
        c.looks = [_status("RUNNING", "0:0"), {"outcome": "refused", "code": "cluster.status_bad_arg", "error": gone},
                   _status()]
        proof, _, said = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and len(c.asked) == 2 and c.cancelled == [] and c.listed == []
        assert proof.reason == (f"the manager job {JOB} was submitted, but its state could not be asked for: {gone}; "
                                f"the job was left as it is: `scancel {JOB}` on the cluster stops it")
        assert said[-1] == (f"the job's state is refused ({gone}); job {JOB} is left as it is: "
                            f"`scancel {JOB}` on the cluster stops it")
        assert clock.now < 1100, "the wait ended at the refusal"

    def test_a_download_that_is_refused_is_asked_for_once(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.download_error, c.download_outcome = "PermissionDenied: no download there", "refused"
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and len(c.downloads) == 1
        assert proof.reason.endswith("could not be brought back from "
                                     f"{remote}/{RUN}: PermissionDenied: no download there")

    @pytest.mark.parametrize("ends, sends, asks, why", [
        (["proven"], 1, 1, ""),
        (["loop", "proven"], 1, 2, ""),
        (["loop", "loop"], 1, 2, "task t-1 is ACTIVE; poll again"),
        (["broke"], 2, 1, "x did not arrive"),
        (["refused"], 1, 1, "resolved on another env"),
    ], ids=["it had succeeded", "it succeeds a look later", "it is still running", "it failed: sent again",
            "it is not this env's"])
    def test_a_record_pull_still_the_wires_is_asked_about_not_sent_again(self, monkeypatch, clock,
                                                                         ends, sends, asks, why):
        """The wait on a transfer ended without its end being seen: the transfer is still
        Globus's, and a second copy would be refused as in flight. The next attempt asks
        how the task ended, which puts what arrived in place."""
        from agent.skills import transfer
        sent, asked, left = [], [], list(ends)

        def download(project_name, compute_env_name, remote_abs_path, local_path, access_path=None, timeout=600):
            sent.append(remote_abs_path)
            return ({"outcome": "loop", "code": "transfer.globus_task_unobserved", "task_id": "t-1",
                     "error": "its end was not observed"} if len(sent) == 1 else
                    {"outcome": "broke", "code": "transfer.failed", "error": "x did not arrive"})

        def resolve(env, task_id):
            asked.append((env["name"], task_id))
            end = left.pop(0)
            return {"proven": {"outcome": "proven", "code": "transfer.task_status_ok", "success": True},
                    "loop": {"outcome": "loop", "code": "transfer.task_still_running", "task_id": task_id,
                             "hint": f"task {task_id} is ACTIVE; poll again"},
                    "broke": {"outcome": "broke", "code": "transfer.task_failed", "error": "disk full"},
                    "refused": {"outcome": "refused", "code": "transfer.task_other_env",
                                "error": "resolved on another env"}}[end]
        monkeypatch.setattr(transfer, "download", download)
        monkeypatch.setattr(transfer, "resolve_globus_task", resolve)
        said: list = []
        out = PP._download("demo", "hpc", "/scratch/agent/demo/run/runs/s", Path("/nowhere/s"), tries=3,
                           say=said.append)
        assert out == why and len(sent) == sends and asked == [("hpc", "t-1")] * asks
        assert len(said) == (sends + asks if why else sends + asks - 1)

    def test_the_time_limit_cancels_nothing_once_the_project_may_not_use_the_cluster(self, monkeypatch, clock):
        """The cancellation is this module's own hop: it asks the access file as it
        stands at that moment, before any ssh."""
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status("RUNNING", "0:0")]
        still_running = cluster_jobs.cluster_job_status

        def status_while_the_grant_is_withdrawn(*a, **kw):
            write_cluster_access(demo_may_use=("laptop",))
            return still_running(*a, **kw)
        monkeypatch.setattr(cluster_jobs, "cluster_job_status", status_while_the_grant_is_withdrawn)
        proof, _, _ = _prove(record, proof_dir, stamp, timeout_s=60)
        assert proof.verdict == "timed_out" and c.cancelled == []
        assert ("cancelling it failed (PermissionDenied: project 'demo' has no compute_env_access entry for "
                "compute_env 'hpc'") in proof.reason
        assert f"`scancel {JOB}` on the cluster stops it" in proof.reason

    def test_a_job_that_is_over_is_looked_at_again_until_its_run_records_are_read(self, monkeypatch, clock):
        """One look at a finished job can miss its records (a hop that failed, a log the
        login node does not show yet); a run that passed must not fail on that."""
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        unread = _status()
        unread["pipeline"] = {"outcome": "broke", "code": "cluster.run_records_ssh_failed", "run_dir": remote,
                              "error": "could not read the run records (rc=255): Connection reset"}
        c.looks = [unread, _status()]
        proof, _, said = _prove(record, proof_dir, stamp)
        assert proof.verdict == "passed" and len(c.asked) == 2
        assert said[2] == ("the job is over, but its run's records could not be read (could not read the run records "
                           "(rc=255): Connection reset); looking again")
        assert clock.now >= 1020, "the next look waits"

    def test_a_clean_manager_whose_records_are_never_found_fails_the_proof_saying_so(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        nothing = _status(stamp="")
        nothing["pipeline"]["note"] = "no manager log (<pipeline>-4242.out) under the run directory"
        c.looks = [nothing]
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and len(c.asked) == 3 and c.listed == [] and c.downloads == []
        assert proof.reason == (f"the manager job {JOB} ended clean, but its run's records were not found under "
                                f"{remote}, so nothing says what ran: no manager log (<pipeline>-4242.out) under the "
                                f"run directory")

    @pytest.mark.parametrize("named", ["runs/../../elsewhere", "/somewhere/else", "runs/2026 1228", "results"])
    def test_only_a_runs_own_record_directory_is_asked_for_back(self, monkeypatch, clock, named):
        """The directory to pull is named by text read off the cluster; one that is not
        `runs/<a stamp>` is no run's records, and is neither fetched nor written here."""
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        c.looks = [_status(stamp=named)]
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and c.downloads == [] and proof.run_record == f"runs/{stamp}"
        assert proof.reason.endswith("so nothing says what ran: the manager's log names no run directory")

    def test_a_manager_that_died_before_nextflow_started_brings_its_own_log_back(self, monkeypatch, clock):
        record = _record()
        stamp, proof_dir, remote = _written(record)
        c = _ran_clean(monkeypatch, record, remote)
        log = f"{remote}/{record.name}-{JOB}.out"
        c.looks = [_status("FAILED", "1:0", stamp="", manager_log=log)]
        c.files = {log: b"", log[:-4] + ".err": b"Lmod has detected the following error: nextflow/25.04.7 is unknown\n"}
        proof, _, _ = _prove(record, proof_dir, stamp)
        assert proof.verdict == "failed" and proof.run_record == f"runs/{stamp}" and proof.tasks == []
        assert "no task failed, so the failure is in the workflow itself or in the manager job" in proof.reason
        assert PP.nextflow_error(proof_dir / proof.run_record) == \
            "Lmod has detected the following error: nextflow/25.04.7 is unknown"

    def test_nextflows_error_is_read_from_the_manager_jobs_own_log(self, tmp_path):
        (tmp_path / "p-4242.out").write_text("N E X T F L O W\nERROR ~ Error executing process > 'HISAT2 (s1)'\n\nexit 137\n")
        (tmp_path / "p-4242.err").write_text("slurmstepd: error: Detected 1 oom_kill event\n")
        assert PP.nextflow_error(tmp_path) == "ERROR ~ Error executing process > 'HISAT2 (s1)'\n\nexit 137"


class TestTheListing:
    """What a results directory holds is read off one listing of it (the hop itself and
    its gate: L14, `test_cluster_proof_surface.py`)."""
    def test_a_pattern_and_a_directory_are_read_off_a_listing(self):
        record = _record()
        listing = _published(record)
        listing.update({"SRR1039508/aligned.bam": ("dir", 4096), "SRR1039508/aligned.bam/part1": ("file", 7),
                        "SRR1039508/aligned.bam/deeper": ("dir", 4096), "SRR1039508/aligned.bam/deeper/part2": ("file", 5)})
        results, problems = PP.results_in(record, listing)
        assert problems == [] and (results[0].path, results[0].size_bytes) == ("SRR1039508/aligned.bam", 12)
        assert PP._hits(listing, "SRR10395*/*.counts.tsv") == [f"{s}/{s}.counts.tsv" for s in SAMPLES]
        assert PP._hits(listing, "*.counts.tsv") == [], "a pattern matches within one name, never across a directory"


# ===========================================================================
# The tool
# ===========================================================================

def _edited(d: Path) -> list[str]:
    from agent.skills.pipeline_render import MANIFEST_PATH, _edited_since_render, parse_manifest
    return _edited_since_render(d, parse_manifest((d / MANIFEST_PATH).read_text()))


class TestTheTool:
    @pytest.fixture
    def description(self, monkeypatch) -> dict:
        """The fixture's pipeline, its rows and params naming paths that are on the cluster
        and not on this machine."""
        frozen_envs(monkeypatch)
        return rnaseq_description()

    @pytest.fixture
    def detached(self, monkeypatch):
        from agent.skills.backgroundable import DETACHED_ENV
        monkeypatch.setenv(DETACHED_ENV, "build_pipeline")

    @pytest.fixture
    def no_docker(self, monkeypatch):
        from agent import mcp_server as ms
        monkeypatch.setattr(ms, "_check_docker_available",
                            lambda: {"outcome": "refused", "code": "docker.daemon_unavailable", "success": False})

    def _cluster(self, monkeypatch, name="rnaseq_counts") -> _Proof:
        """A cluster where the proof of the fixture's pipeline runs clean, wherever it is launched."""
        c = _Proof(existing=DATA, sifs={SIF}).install(monkeypatch)
        c.looks = [_status()]
        record = _record()

        class _Anywhere(dict):      # the run's records, in whichever fresh directory the build chose
            def get(self, remote, default=None):
                return ({"trace.txt": _trace(record), f"{name}-{JOB}.out": b"run records: runs/20261228_101500/\n"}
                        if remote.endswith("/" + RUN) else default)
        c.files = _Anywhere()
        c.listing = _published(record)
        c.observed = {GTF: {"exists": True, "sha256": "ab" * 32, "is_dir": False, "size_bytes": 1234}}
        c.listings = {INDEX: [("chr22.1.ht2", 100), ("chr22.2.ht2", 50)]}
        return c

    def _never_looked_at(self, monkeypatch) -> _Proof:
        """That cluster, failing the test when a build asks it about an image or a file."""
        from agent.skills import run_production as rp
        c = self._cluster(monkeypatch)

        def looked(*a, **k):
            raise AssertionError("the cluster was looked at before the access file said the project may read there")
        monkeypatch.setattr(cluster_jobs, "remote_paths_exist", looked)
        monkeypatch.setattr(stage_apptainer, "_remote_sif_exists", looked)
        for probe in ("_remote_prefixes_exist", "_observe_cluster", "_remote_listings"):
            monkeypatch.setattr(rp, probe, looked)
        return c

    def _build(self, description, **kw):
        return PT.build_pipeline(description=description, compute_env="hpc", project_name="demo",
                                 prove_on_cluster=True, **kw)

    def test_a_pipeline_proven_on_the_cluster_is_built_with_its_run_records(self, description, detached, no_docker,
                                                                            monkeypatch, clock):
        c = self._cluster(monkeypatch)
        out = self._build(description)
        assert out["outcome"] == "proven", out
        d = Path(out["dir"])
        remote = c.sbatch["dir"]
        assert remote.startswith("/scratch/agent/demo/pipeline_proofs/rnaseq_counts/")
        assert out["proof"]["on"] == "hpc" and out["proof"]["job_id"] == JOB and out["proof"]["tasks"] == 9
        assert out["proof"]["results_dir"] == f"{remote}/results"
        assert out["proof"]["results"][0] == {"path": "SRR1039508/aligned.bam", "stage": "HISAT2", "output": "bam",
                                              "size_bytes": 10, "sha256": None}
        assert out["stages"][0]["measured"][0] == {"task": "HISAT2 (SRR1039508)", "time": "12s", "peak_rss": "210 MB"}
        assert len(out["stages"][0]["measured"]) == 3
        # the record, the run's records, the manifest
        rec = pr.load_pipeline_record(d / ".pipeline" / "pipeline.yaml")
        assert (rec.proof.verdict, rec.proof.locus, rec.proof.job_id, rec.proof.run_dir) == ("passed", "cluster", JOB, remote)
        assert rec.proof.run_record == RUN and (d / RUN / "trace.txt").is_file()
        assert (d / RUN / f"rnaseq_counts-{JOB}.out").is_file()
        assert _edited(d) == []
        # the shared files, as they were on the cluster: the sidecar's hash and the size; a prefix's
        # family by its files' names and sizes
        from agent.models.core_data import listing_of
        anchors = {i.param: i for i in rec.inputs}
        assert (anchors["gtf"].path, anchors["gtf"].kind, anchors["gtf"].sha256, anchors["gtf"].size_bytes) == \
            (GTF, "file", "ab" * 32, 1234)
        assert anchors["gtf"].listing is None
        assert (anchors["hisat2_index"].path, anchors["hisat2_index"].kind, anchors["hisat2_index"].sha256) == \
            (INDEX, "prefix", None)
        assert anchors["hisat2_index"].listing == listing_of([("chr22.1.ht2", 100), ("chr22.2.ht2", 50)])
        # the page and the inventory say where it ran
        page = (d / "pipeline.html").read_text()
        assert f"on <b>hpc</b> as SLURM job <code>{JOB}</code>" in page and "queue time included" in page
        assert "not hashed on the cluster" in page and "pulled back from the cluster" in page
        assert "the proof ran its stages in it" in page and "Whether it is staged there is not recorded here" not in page
        assert "in the staged <code>.sif</code>, over the example rows" in page
        from agent.skills import resources
        row = [r for r in resources.built_pipelines() if r["name"] == "rnaseq_counts"][0]
        assert (row["proof"], row["proof_on"]) == ("passed", "hpc")
        # what ran there is what is kept here, and the directory it ran in now says what it proved
        for rel in ("main.nf", "nextflow.config", "launcher.sh", "params.yaml", "samples.csv"):
            assert c.sent[f"{remote}/{rel}"] == (d / rel).read_bytes(), rel
        assert c.writes == {f"{remote}/{rel}": (d / rel).read_text()
                            for rel in ("pipeline.html", ".pipeline/pipeline.yaml", ".pipeline/MANIFEST.sha256")}
        assert "no proof on this page" in c.sent[f"{remote}/pipeline.html"].decode()
        assert out["proof"]["cluster_copy"] == (f"{remote} holds the same files, its record and page now carrying "
                                                f"the proof")

    def test_a_cluster_copy_that_cannot_be_refreshed_is_said_and_the_pipeline_is_still_built(self, description, detached,
                                                                                             no_docker, monkeypatch,
                                                                                             clock):
        from agent.skills import run_production
        c = self._cluster(monkeypatch)

        def no_session(env, run_dir, texts, *, timeout, modes=None):
            raise run_production._Refusal(run_production.broke(
                "run_production.config_write_failed", error="could not rewrite ['pipeline.html'] (rc=255): ssh: closed"))
        monkeypatch.setattr(run_production, "_write_remote", no_session)
        out = self._build(description)
        assert (out["outcome"], out["code"]) == ("proven", "pipeline.built"), out
        remote, d = c.sbatch["dir"], out["dir"]
        assert out["proof"]["cluster_copy"] == (
            f"{remote} holds the same files, but its record and page are the ones written before the proof ran "
            f"(could not rewrite ['pipeline.html'] (rc=255): ssh: closed); the proven directory is {d}")
        assert pr.load_pipeline_record(Path(d) / ".pipeline" / "pipeline.yaml").proof.verdict == "passed"

    def test_a_pipeline_proven_here_says_this_machine(self, tmp_path, monkeypatch):
        from pipeline_fixtures import description_on_disk, fake_proof
        frozen_envs(monkeypatch)
        fake_proof(monkeypatch)
        out = PT.build_pipeline(description=description_on_disk(tmp_path))
        assert out["outcome"] == "proven" and out["proof"]["on"] == "this machine" and "job_id" not in out["proof"]
        assert out["stages"][0]["measured"][0] == {"task": "HISAT2 (SRR1039508)", "time": "1s", "peak_rss": "10 MB"}
        from agent.skills import resources
        assert resources.built_pipelines()[0]["proof_on"] == "this machine"
        page = (Path(out["dir"]) / "pipeline.html").read_text()
        assert "(Nextflow, <code>-profile local</code>, docker)" in page and "as SLURM job" not in page
        assert "Whether it is staged there is not recorded here" not in page, "built without a cluster named"

    def test_a_call_in_the_foreground_is_refused(self, description, monkeypatch):
        c = self._cluster(monkeypatch)
        out = self._build(description)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.proof_needs_background", out
        assert "background=True" in out["remedy"] and c.sbatch is None and c.uploads == []

    @pytest.mark.parametrize("kw, says", [
        ({"compute_env": None}, "needs compute_env="),
        ({"project_name": ""}, "needs compute_env="),
        ({"compute_env": "nowhere"}, "could not be read from projects_access.yaml"),
        ({"project_name": "nobody"}, "could not be read from projects_access.yaml"),
        ({"compute_env": "laptop"}, "lacks ['type: ssh', 'agent_scratch_target', 'container_upload_target']"),
        ({"project_name": "elsewhere"}, "project 'elsewhere' does not list compute env 'hpc'"),
    ])
    def test_the_env_and_the_project_must_be_named_and_known(self, description, detached, monkeypatch, kw, says):
        c = self._cluster(monkeypatch)
        out = PT.build_pipeline(description=description, prove_on_cluster=True,
                                **{"compute_env": "hpc", "project_name": "demo", **kw})
        assert out["outcome"] == "refused" and out["code"] == "pipeline.proof_cluster_args", out
        assert says in out["error"] and c.sbatch is None

    def test_a_detached_call_checks_what_it_names_before_it_spawns_and_never_asks_for_docker(self, description,
                                                                                            no_docker, monkeypatch):
        from agent.skills import backgroundable as bg
        spawned: list = []
        monkeypatch.setattr(bg, "spawn_detached",
                            lambda tool, kwargs, name_from=(): spawned.append((tool, kwargs)) or {"job_id": "j1"})
        out = PT.build_pipeline(description=description, compute_env="hpc", prove_on_cluster=True, background=True)
        assert out["code"] == "pipeline.proof_cluster_args" and spawned == [], "refused in the call, nothing detached"
        out = self._build(description, background=True)
        assert out == {"job_id": "j1"} and spawned[0][0] == "build_pipeline"
        assert spawned[0][1]["prove_on_cluster"] is True and spawned[0][1]["project_name"] == "demo"
        # a proof on this machine still refuses a dead daemon before it spawns
        out = PT.build_pipeline(description=description, background=True)
        assert out["code"] == "docker.daemon_unavailable" and len(spawned) == 1

    def test_an_image_that_is_not_staged_is_the_launchs_own_refusal_and_nothing_is_built(self, description, detached,
                                                                                         monkeypatch, clock):
        c = self._cluster(monkeypatch)
        c.sifs.clear()
        out = self._build(description)
        assert out["outcome"] == "refused" and out["code"] == "run_production.sif_not_staged", out
        assert "stage_apptainer_image(project_name='demo', compute_env_name='hpc'" in out["remedy"]
        assert out["pipeline"] == "rnaseq_counts" and "nothing was built" in out["not_built"]
        assert c.sbatch is None and not (workspace.pipelines_dir() / "rnaseq_counts").exists()

    def test_a_path_the_project_may_not_read_there_stops_the_build_before_the_cluster_is_looked_at(
            self, description, detached, monkeypatch):
        """The description's shared files are looked at on the cluster to anchor them, and
        its rows' files by the proof's launch. Where the project may read is asked of the
        access file first, for both, and the answer is the launch's own refusal."""
        c = self._never_looked_at(monkeypatch)
        description["params"]["gtf"]["file"] = "/home/someone/genes.gtf"
        description["samples"]["rows"][0]["reads"] = "/home/someone/r1.fastq.gz"
        out = self._build(description)
        assert (out["outcome"], out["code"]) == ("refused", "run_production.inputs_not_granted"), out
        assert out["inputs_not_granted"] == ["/home/someone/genes.gtf", "/home/someone/r1.fastq.gz"]
        assert out["may_read"] == ["/scratch/agent/demo", "/data"] and out["pipeline"] == "rnaseq_counts"
        assert c.uploads == [] and c.sbatch is None and not (workspace.pipelines_dir() / "rnaseq_counts").exists()

    def test_a_prefix_the_project_may_not_read_there_stops_the_build_too(self, description, detached, monkeypatch):
        c = self._never_looked_at(monkeypatch)
        description["params"]["hisat2_index"]["prefix"] = "/home/someone/idx/chr22"
        out = self._build(description)
        assert out["code"] == "run_production.inputs_not_granted" and out["inputs_not_granted"] == [
            "/home/someone/idx/chr22"], out
        assert c.sbatch is None

    def test_a_shared_file_that_is_not_on_the_cluster_is_a_problem_of_the_description(self, description, detached,
                                                                                      monkeypatch):
        c = self._cluster(monkeypatch)
        c.observed[GTF] = {"exists": False, "sha256": ""}
        out = self._build(description)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.description_invalid", out
        assert out["problems"] == [f"param gtf: {GTF} is not a file or a directory on hpc"]
        assert c.uploads == [] and c.sbatch is None

    def test_a_cluster_that_cannot_be_asked_stops_the_build_as_unread_not_as_a_bad_description(self, description,
                                                                                              detached, monkeypatch):
        c = self._cluster(monkeypatch)
        c.observed[GTF] = {"exists": None, "sha256": "", "probe_error": "cluster probe ssh failed (rc=255)"}
        out = self._build(description)
        assert out["outcome"] == "broke" and out["code"] == "pipeline.cluster_unread", out
        assert f"{GTF}: cluster probe ssh failed (rc=255)" in out["error"] and c.sbatch is None

    def test_a_proof_that_fails_there_builds_nothing_and_says_where_the_run_is(self, description, detached,
                                                                               monkeypatch, clock):
        c = self._cluster(monkeypatch)
        c.looks = [_status("FAILED", "1:0")]
        out = self._build(description)
        assert out["outcome"] == "broke" and out["code"] == "pipeline.proof_failed", out
        remote = c.sbatch["dir"]
        assert out["proof_on"] == "hpc" and out["job_id"] == JOB and out["run_dir"] == remote
        assert f"The run is kept on hpc at {remote}" in out["remedy"] and Path(out["proof_run"]).is_dir()
        assert out["nextflow_error"] == "run records: runs/20261228_101500/"
        assert not (workspace.pipelines_dir() / "rnaseq_counts").exists()
        assert c.writes == {}, "a directory whose proof failed keeps the page it was launched with"

    def _failing(self, monkeypatch, failed: tuple) -> _Proof:
        """A cluster where the proof runs and the tasks named fail."""
        c = self._cluster(monkeypatch)
        record = _record()

        class _Anywhere(dict):
            def get(self, remote, default=None):
                return ({"trace.txt": _trace(record, failed=failed),
                         f"rnaseq_counts-{JOB}.out": b"run records: runs/20261228_101500/\n"}
                        if remote.endswith("/" + RUN) else default)
        c.files = _Anywhere()
        return c

    def test_a_task_that_failed_there_carries_what_a_look_at_the_run_says_of_it(self, description, detached,
                                                                               monkeypatch, clock):
        """The run's work directories and the scheduler are on the cluster. Seen there: a
        task killed for memory and one stopped at its time limit came back from a failed
        proof as `FAILED, exit -` and `FAILED, exit 140`, and nothing said why."""
        killed, slow, plain = "HISAT2 (SRR1039508)", "HISAT2 (SRR1039509)", "HISAT2 (SRR1039512)"
        c = self._failing(monkeypatch, (killed, slow, plain))
        look = _status("FAILED", "1:0")
        look["pipeline"]["tasks"] = [
            {"name": killed, "status": "FAILED", "exit": "-", "scheduler_state": "OUT_OF_MEMORY",
             "log_end": "error: Detected 1 oom_kill event", "workdir": "/scratch/w/1"},
            {"name": slow, "status": "FAILED", "exit": "140", "exit_means": cluster_jobs.TIME_LIMIT_MEANS,
             "workdir": "/scratch/w/2"},
            {"name": plain, "status": "FAILED", "exit": "1", "workdir": "/scratch/w/3"}]
        c.looks = [look]
        out = self._build(description)
        assert out["code"] == "pipeline.proof_failed", out
        tasks = {t["name"]: t for t in out["tasks"]}
        assert tasks[killed]["scheduler_state"] == "OUT_OF_MEMORY" and "oom_kill" in tasks[killed]["log_end"]
        assert tasks[slow]["exit_means"] == cluster_jobs.TIME_LIMIT_MEANS and "log_end" not in tasks[slow]
        assert not {"scheduler_state", "exit_means", "log_end", "workdir"} & set(tasks[plain])
        assert c.asked[-1][:2] == (JOB, c.sbatch["dir"]) and c.asked[-1][2] == 0, "one more look, with no wait"
        assert "`scheduler_state`" in out["remedy"] and "`exit_means`" in out["remedy"]

    def test_a_failed_proofs_answer_does_not_depend_on_that_look(self, description, detached, monkeypatch, clock):
        c = self._failing(monkeypatch, ("HISAT2 (SRR1039508)",))
        c.looks = [_status("FAILED", "1:0"), {"outcome": "broke", "code": "cluster.status_timeout",
                                              "error": "sacct timed out after 60s"}]
        out = self._build(description)
        assert out["code"] == "pipeline.proof_failed" and [t["name"] for t in out["tasks"]] == ["HISAT2 (SRR1039508)"]
        assert set(out["tasks"][0]) == {"name", "status", "exit", "realtime", "peak_rss", "container"}
