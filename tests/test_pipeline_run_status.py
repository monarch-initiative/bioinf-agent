"""cluster_job_status reads a rendered pipeline's run from its own records.

Under a manager model the SLURM row the caller holds is the manager's — Nextflow
submitting a job per stage and sample and doing none of the work. The verdict over the
run has to come from the tasks, which the run writes to `runs/<stamp>/trace.txt`. These
pin the trace parse, the task view, the verdict rule, and that the remote script is
built only from validated tokens.
"""
from __future__ import annotations

import pytest

from agent.skills import cluster_jobs as cj

TRACE = "\n".join([
    "task_id\tnative_id\tname\tstatus\texit\tsubmit\tstart\tcomplete\trealtime\t%cpu\tpeak_rss\tcontainer\tworkdir\tscript",
    "1\t62046819\tHISAT2 (SRR1039508)\tCOMPLETED\t0\t2026-10-09 10:00:00\t2026-10-09 10:00:05\t2026-10-09 10:01:05\t1m\t380.0%\t1.2 GB\t/work/c.sif\t/work/run1/work/ab/cd\thisat2 -p 4 …",
    "2\t62046820\tHISAT2 (SRR1039509)\tFAILED\t137\t2026-10-09 10:00:00\t2026-10-09 10:00:06\t2026-10-09 10:03:00\t3m\t100.0%\t4 GB\t/work/c.sif\t/work/run1/work/ef/01\thisat2 -p 4 …",
    "3\t62046821\tSAMTOOLS (SRR1039508)\tRUNNING\t-\t2026-10-09 10:01:10\t2026-10-09 10:01:12\t-\t-\t-\t-\t/work/c.sif\t/work/run1/work/22/33\tsamtools index …",
])


def test_the_trace_is_parsed_by_its_header():
    rows = cj._parse_trace(TRACE)
    assert [r["name"] for r in rows] == ["HISAT2 (SRR1039508)", "HISAT2 (SRR1039509)", "SAMTOOLS (SRR1039508)"]
    assert rows[1]["native_id"] == "62046820" and rows[1]["exit"] == "137"
    assert cj._parse_trace("") == [] and cj._parse_trace("header only\n") == []


MULTILINE_TRACE = "\n".join([
    "task_id\tnative_id\tname\tstatus\texit\tsubmit\tstart\tcomplete\trealtime\t%cpu\tpeak_rss\tcontainer\tworkdir\tscript",
    "3\t4430692\tHISAT2 (S12)\tCOMPLETED\t0\t2026-10-09 19:33:26\t2026-10-09 19:34:34\t2026-10-09 19:34:35\t821ms\t84.5%\t11.1 MB\t/w/c.sif\t/w/run1/work/d4/04\t",
    "    hisat2 -p 4 -x chr22 -U s12.fastq.gz | samtools sort -o aligned.bam",
    "    ",
    "4\t4430693\tHISAT2 (S13)\tCOMPLETED\t0\t2026-10-09 19:33:26\t2026-10-09 19:34:34\t2026-10-09 19:34:35\t835ms\t86.6%\t10.6 MB\t/w/c.sif\t/w/run1/work/55/ba\t",
    "    hisat2 -p 4 -x chr22 -U s13.fastq.gz | samtools sort -o aligned.bam",
    "    ",
])


def test_a_field_written_over_several_lines_continues_its_record():
    """Nextflow writes `script` over several lines: the command on its own indented line,
    then a blank one, the record line ending in the tab that opens the field. Read line by line, a finished 14-task run came back as 14 tasks and
    14 blank ones, with the verdict `running`. The record is the line that opens with a
    task_id; what follows belongs to it."""
    rows = cj._parse_trace(MULTILINE_TRACE)
    assert [r["name"] for r in rows] == ["HISAT2 (S12)", "HISAT2 (S13)"]
    assert all(r["status"] == "COMPLETED" for r in rows)
    assert rows[0]["script"].startswith("hisat2 -p 4 -x chr22 -U s12.fastq.gz")
    tasks = [cj._task_view(r, {}) for r in rows]
    assert cj._pipeline_verdict(tasks, [{"verdict": cj.SUCCEEDED}]) == "succeeded"


def test_a_task_view_carries_the_work_dir_only_when_it_did_not_complete():
    ends = {"/work/run1/work/ab/cd": "a finished task's log", "/work/run1/work/ef/01": "Killed"}
    done, failed, live = (cj._task_view(r, ends) for r in cj._parse_trace(TRACE))
    assert set(done) == {"name", "native_id", "status", "exit", "realtime", "peak_rss"}
    assert failed["workdir"] == "/work/run1/work/ef/01" and failed["log_end"] == "Killed"
    assert live["workdir"] == "/work/run1/work/22/33" and "log_end" not in live
    assert "script" not in failed and "container" not in failed


def test_the_verdict_is_over_the_tasks_never_the_manager():
    rows = cj._parse_trace(TRACE)
    manager_running = [{"verdict": cj.RUNNING}]
    manager_done = [{"verdict": cj.SUCCEEDED}]
    # a run goes on after a task fails: it is failed once it is over, running until then
    one_failed = [cj._task_view(r, {}) for r in rows]
    assert cj._pipeline_verdict(one_failed, manager_running) == "running"
    assert cj._pipeline_verdict(one_failed, manager_done) == "failed", \
        "a manager that ended clean over a failed task did not run the pipeline clean"
    assert cj._pipeline_verdict(one_failed, [{"verdict": cj.DIED}]) == "failed"
    ok = [cj._task_view(r, {}) for r in rows if r["status"] == "COMPLETED"]
    assert cj._pipeline_verdict(ok, manager_running) == "running"       # tasks done so far, manager still going
    assert cj._pipeline_verdict(ok, manager_done) == "succeeded"
    assert cj._pipeline_verdict([], manager_running) == "running"
    assert cj._pipeline_verdict([], [{"verdict": cj.DIED}]) == "failed"
    assert cj._pipeline_verdict([], [{"verdict": cj.RUNNING, "state": "PENDING"}]) == "not_started"
    # a manager that ended with no task on record did not "not start": nothing says what it did
    assert cj._pipeline_verdict([], manager_done) == "unobserved"
    # no scheduler row for the manager: in-flight tasks say running; otherwise nothing says it is over
    in_flight = ok + [{"status": "RUNNING"}]
    assert cj._pipeline_verdict(in_flight, []) == "running"
    assert cj._pipeline_verdict(ok, []) == "unobserved" and cj._pipeline_verdict([], []) == "unobserved"
    assert cj._pipeline_verdict(one_failed, []) == "running", "a task of it is still in flight"
    assert cj._pipeline_verdict([t for t in one_failed if t["status"] != "RUNNING"], []) == "failed"


def test_a_run_with_no_manager_log_reads_the_managers_own_row(monkeypatch):
    """No `<pipeline>-<id>.out` in run_dir is what a queued job looks like, and also
    what a job cancelled in the queue, a node that failed to boot, or a wrong run_dir
    look like. The manager's SLURM row tells them apart."""
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 0, stdout="NOOUT\n", stderr=""))
    env = {"type": "ssh", "host": "h", "user": "u"}
    queued = cj._read_pipeline_run(env, "/w/run1", "4242",
                                   [{"verdict": cj.RUNNING, "state": "PENDING"}], timeout=5)
    died = cj._read_pipeline_run(env, "/w/run1", "4242",
                                 [{"verdict": cj.DIED, "state": "CANCELLED by 1234"}], timeout=5)
    ended = cj._read_pipeline_run(env, "/w/run1", "4242", [{"verdict": cj.SUCCEEDED,
                                                            "state": "COMPLETED"}], timeout=5)
    assert queued["verdict"] == "not_started" and "has not started" in queued["note"]
    unknown = cj._read_pipeline_run(env, "/w/run1", "4242", [], timeout=5)
    assert died["verdict"] == "failed" and "run_dir is not the directory" in died["note"]
    assert ended["verdict"] == "unobserved" and "check that run_dir" in ended["note"]
    assert unknown["verdict"] == "unobserved" and "no record of the job" in unknown["note"]


def test_the_remote_script_is_built_from_validated_tokens_only():
    cmd = cj._build_pipeline_run_cmd("/work/pipelines/run1", "4242")
    assert cmd.startswith("bash -lc ")
    assert "/work/pipelines/run1/runs/*/*-4242.out" in cmd and "/work/pipelines/run1/*-4242.out" in cmd
    assert cmd.index("/runs/*/*-4242.out") < cmd.index("/work/pipelines/run1/*-4242.out"), \
        "the manager's log is read from under runs/<stamp>/ first, beside launcher.sh only when it is not there yet"
    assert "trace.txt" in cmd
    assert "^run records: " in cmd, "the stamp is read off the line main.nf prints, nowhere else"


def test_status_refuses_an_unsafe_run_dir_before_ssh(tmp_path):
    import yaml
    ap = tmp_path / "a.yaml"
    ap.write_text(yaml.safe_dump({
        "compute_envs": [{"name": "hpc", "type": "ssh", "host": "h", "user": "u"}],
        "projects": [{"name": "demo", "compute_envs": ["hpc"], "directories": []}]}))
    called = []
    import subprocess
    orig = subprocess.run

    def run(argv, **kw):
        called.append(argv)
        class R: returncode = 0; stdout = ""; stderr = ""
        return R()
    subprocess.run = run
    try:
        r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/work/run1; rm -rf /", access_path=str(ap))
    finally:
        subprocess.run = orig
    assert r["code"] == "cluster.unsafe_run_dir"
    assert called == []                # refused before any ssh, the sacct query included


# ---------------------------------------------------------------------------
# Tasks in flight, and a wait that returns on a change
# ---------------------------------------------------------------------------

def _access(tmp_path):
    import yaml
    ap = tmp_path / "a.yaml"
    ap.write_text(yaml.safe_dump({
        "compute_envs": [{"name": "hpc", "type": "ssh", "host": "h", "user": "u"}],
        "projects": [{"name": "demo", "compute_envs": ["hpc"],
                      "directories": [{"env": "hpc", "path": "/w", "permissions": ["download"]}]}]}))
    return str(ap)


def test_a_run_dir_the_project_does_not_grant_is_never_read(tmp_path, monkeypatch):
    """The run's log and trace come back through this call: reading them is a download,
    from a directory the project grants, like any other."""
    import subprocess
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a) or None)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/home/someone_else/proj",
                              access_path=_access(tmp_path))
    assert r["outcome"] == "refused" and "PermissionDenied" in r["error"], r
    assert called == [], "refused before any ssh"


def _sacct(*rows):
    """sacct -P rows: JobID|State|Elapsed|ExitCode|NodeList|Reason|Start|End."""
    return "\n".join("|".join(r) for r in rows) + "\n"


_HEADER = "task_id\tnative_id\tname\tstatus\texit\tsubmit\tstart\tcomplete\trealtime\t%cpu\tpeak_rss\tcontainer\tworkdir"
_DONE = "1\t501\tBUILD (a)\tCOMPLETED\t0\t-\t-\t-\t1m\t100%\t1 GB\t/c.sif\t/w/run1/work/aa/01"
_LOG = ["Oct-15 03:05:41.953 [Task submitter] DEBUG nextflow.executor.GridTaskHandler - [SLURM] "
        f"submitted process {name} > jobId: {jid}; workDir: /w/run1/work/{wd}"
        for name, jid, wd in (("BUILD (a)", 501, "aa/01"), ("TRIALS (a)", 502, "bb/02"), ("TRIALS (b)", 503, "cc/03"))]


class _Cluster:
    """Answers the three remote commands: the manager's sacct row, the run records
    (manager log, trace, Nextflow's submitted lines) and the in-flight tasks' sacct rows."""
    def __init__(self, trace_rows, inflight_rows, *, inflight_rc=0, manager="RUNNING"):
        self.trace_rows, self.inflight_rows = list(trace_rows), inflight_rows
        self.inflight_rc, self.manager = inflight_rc, manager
        self.calls = []

    def __call__(self, argv, **kw):
        cmd = argv[-1]
        self.calls.append(cmd)
        class R: returncode = 0; stderr = ""
        if "TRACE_BEGIN" in cmd:
            submitted = [line.split("] ", 1)[1].split(" - [SLURM] ", 1)[-1] for line in _LOG]
            R.stdout = "\n".join(["OUT=/w/run1/phenologs-4242.out", "STAMP=runs/20261015_030500",
                                  "TRACE_BEGIN", _HEADER, *self.trace_rows, "TRACE_END",
                                  "SUBMITTED_BEGIN", *submitted, "SUBMITTED_END"]) + "\n"
        elif "sacct -j 4242 " in cmd:
            R.stdout = _sacct(("4242", self.manager, "01:00:00", "0:0", "c1", "None", "-", "-"))
        else:
            R.returncode = self.inflight_rc
            R.stdout = _sacct(*self.inflight_rows) if self.inflight_rc == 0 else ""
        return R()


def test_a_task_submitted_and_not_finished_is_reported_with_the_schedulers_state(tmp_path, monkeypatch):
    """trace.txt lists a task once it FINISHES: a run whose tasks compute for hours used
    to read `tasks: []` throughout. Nextflow's log names each task's SLURM job the
    moment it submits it, and sacct says what that job is doing."""
    import subprocess
    cluster = _Cluster([_DONE], [("502", "RUNNING", "02:10:00", "0:0", "c0412", "None", "-", "-"),
                                 ("503", "PENDING", "00:00:00", "0:0", "None assigned", "Resources", "-", "-")])
    monkeypatch.setattr(subprocess, "run", cluster)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    tasks = {t["native_id"]: t for t in r["pipeline"]["tasks"]}
    assert tasks["501"]["status"] == "COMPLETED"
    assert tasks["502"] == {"name": "TRIALS (a)", "native_id": "502", "status": "RUNNING",
                            "elapsed": "02:10:00", "node": "c0412", "workdir": "/w/run1/work/bb/02"}
    assert tasks["503"]["status"] == "PENDING" and tasks["503"]["reason"] == "Resources"
    assert r["pipeline"]["task_summary"] == {"COMPLETED": 1, "RUNNING": 1, "PENDING": 1}
    assert r["pipeline"]["verdict"] == "running"
    assert "sacct -j 502,503 " in cluster.calls[-1], "one sacct call for the tasks in flight only"


def test_a_task_the_scheduler_cannot_be_asked_about_says_submitted(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [], inflight_rc=1))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    assert [t["status"] for t in r["pipeline"]["tasks"]] == ["COMPLETED", "SUBMITTED", "SUBMITTED"]


# ---------------------------------------------------------------------------
# A long run: the counts carry the answer, the list holds the tasks to act on
# ---------------------------------------------------------------------------

def _row(n: int, name: str, status: str) -> str:
    return _DONE.replace("1\t501\tBUILD (a)\tCOMPLETED", f"{n}\t{1000 + n}\t{name}\t{status}")


def _long_trace(failed: tuple = (), aborted: tuple = ()) -> list[str]:
    """300 tasks, an ALIGN and a SORT for each of 150 samples, finished but for the ones
    `failed` names and the ones `aborted` names (in the trace, and not finished)."""
    names = [f"ALIGN (S{n})" for n in range(1, 151)] + [f"SORT (S{n})" for n in range(1, 151)]
    return [_row(n, name, "FAILED" if name in failed else "ABORTED" if name in aborted else "COMPLETED")
            for n, name in enumerate(names, 1)]


_IN_FLIGHT = [("502", "RUNNING", "02:10:00", "0:0", "c0412", "None", "-", "-"),
              ("503", "PENDING", "00:00:00", "0:0", "None assigned", "Resources", "-", "-")]


def test_a_run_of_a_few_tasks_lists_every_one_and_counts_them_by_stage(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], _IN_FLIGHT))
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    assert [t["name"] for t in pipe["tasks"]] == ["BUILD (a)", "TRIALS (a)", "TRIALS (b)"] and "tasks_listed" not in pipe
    assert pipe["stage_summary"] == {"BUILD": {"COMPLETED": 1}, "TRIALS": {"RUNNING": 1, "PENDING": 1}}
    assert list(pipe)[-1] == "tasks", "the verdict and the counts lead; the list is last"


def test_a_long_run_lists_the_tasks_to_act_on_and_counts_every_one(tmp_path, monkeypatch):
    """A run has a task per stage and sample. Listed whole, a thousand samples made one
    answer of hundreds of kilobytes, the tasks that failed somewhere inside it."""
    import json
    import subprocess
    failed = ("ALIGN (S7)", "SORT (S10)", "SORT (S140)")
    monkeypatch.setattr(subprocess, "run", _Cluster(_long_trace(failed, aborted=("ALIGN (S2)",)), _IN_FLIGHT))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    pipe = r["pipeline"]
    assert pipe["task_summary"] == {"COMPLETED": 296, "ABORTED": 1, "FAILED": 3, "SUBMITTED": 1, "RUNNING": 1,
                                    "PENDING": 1}
    assert pipe["stage_summary"] == {"ALIGN": {"COMPLETED": 148, "ABORTED": 1, "FAILED": 1},
                                     "SORT": {"COMPLETED": 148, "FAILED": 2},
                                     "BUILD": {"SUBMITTED": 1}, "TRIALS": {"RUNNING": 1, "PENDING": 1}}
    names = [t["name"] for t in pipe["tasks"]]
    assert len(names) == cj.TASKS_LISTED
    assert names[:8] == [*failed, "ALIGN (S2)", "BUILD (a)", "TRIALS (a)", "TRIALS (b)", "ALIGN (S1)"], \
        "the failed first, then those not finished, then the finished, each in the run's own order"
    assert pipe["tasks_listed"] == (f"{cj.TASKS_LISTED} of 303 tasks: the failed first, then those not finished, "
                                    f"then those that ran, then those reused from an earlier launch; "
                                    f"every finished task is in /w/run1/runs/20261015_030500/trace.txt")
    assert pipe["verdict"] == "running" and list(pipe)[-1] == "tasks"
    assert len(json.dumps(r)) < 12_000


def test_a_long_relaunch_lists_what_it_ran_before_what_it_reused(tmp_path, monkeypatch):
    """A relaunch reuses nearly every task. Listed in the run's own order, the fifty an
    answer carried were all reused ones, and the sample that was put right was not there."""
    import subprocess
    ran = ("ALIGN (S140)", "SORT (S140)")
    trace = [row.replace("\tCOMPLETED\t", "\tCACHED\t") if not any(f"\t{name}\t" in row for name in ran) else row
             for row in _long_trace(failed=("SORT (S9)",))]
    monkeypatch.setattr(subprocess, "run", _Cluster(trace, _IN_FLIGHT))
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    assert pipe["task_summary"] == {"CACHED": 297, "COMPLETED": 2, "FAILED": 1, "SUBMITTED": 1, "RUNNING": 1,
                                    "PENDING": 1}
    names = [t["name"] for t in pipe["tasks"]]
    assert names[:7] == ["SORT (S9)", "BUILD (a)", "TRIALS (a)", "TRIALS (b)", *ran, "ALIGN (S1)"]
    assert [t["status"] for t in pipe["tasks"][4:7]] == ["COMPLETED", "COMPLETED", "CACHED"]


def test_a_run_of_exactly_as_many_tasks_as_an_answer_lists_is_listed_whole(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", _Cluster(_long_trace()[:cj.TASKS_LISTED - 3], _IN_FLIGHT))
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    assert len(pipe["tasks"]) == cj.TASKS_LISTED and "tasks_listed" not in pipe
    assert pipe["tasks"][0]["name"] == "ALIGN (S1)", "listed whole, a run keeps its own order"


class _Clock:
    def __init__(self):
        self.now = 1000.0
    def monotonic(self):
        return self.now
    def sleep(self, s):
        self.now += s


def test_a_wait_returns_when_a_task_changes(tmp_path, monkeypatch):
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-"),
                                 ("503", "PENDING", "0", "0:0", "", "Priority", "-", "-")])
    monkeypatch.setattr(subprocess, "run", cluster)
    looks = {"n": 0}
    orig_observe = cj._observe

    def observe(*a, **kw):
        looks["n"] += 1
        if looks["n"] == 3:             # the third look: task 502 has started
            cluster.inflight_rows[0] = ("502", "RUNNING", "00:00:05", "0:0", "c7", "None", "-", "-")
        return orig_observe(*a, **kw)
    monkeypatch.setattr(cj, "_observe", observe)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=300,
                              access_path=_access(tmp_path))
    assert looks["n"] == 3 and r["waited_s"] == 60
    assert {t["native_id"]: t["status"] for t in r["pipeline"]["tasks"]}["502"] == "RUNNING"


def test_a_wait_returns_when_a_task_the_answer_does_not_list_changes(tmp_path, monkeypatch):
    """The wait watches every task of the run, not the ones an answer has room for."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    every_align_failed = tuple(f"ALIGN (S{n})" for n in range(1, 151))
    cluster = _Cluster(_long_trace(every_align_failed), [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-"),
                                                         ("503", "PENDING", "0", "0:0", "", "Priority", "-", "-")])
    monkeypatch.setattr(subprocess, "run", cluster)
    looks = {"n": 0}
    orig_observe = cj._observe

    def observe(*a, **kw):
        looks["n"] += 1
        if looks["n"] == 3:             # the third look: task 502 has started
            cluster.inflight_rows[0] = ("502", "RUNNING", "00:00:05", "0:0", "c7", "None", "-", "-")
        return orig_observe(*a, **kw)
    monkeypatch.setattr(cj, "_observe", observe)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=300,
                              access_path=_access(tmp_path))
    assert looks["n"] == 3 and r["waited_s"] == 60
    assert r["pipeline"]["task_summary"]["RUNNING"] == 1
    assert {t["status"] for t in r["pipeline"]["tasks"]} == {"FAILED"}, "the failed fill the list; 502 is not in it"


def test_a_wait_never_runs_past_its_cap_and_a_settled_run_returns_at_once(tmp_path, monkeypatch):
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-"),
                                                              ("503", "PENDING", "0", "0:0", "", "Priority", "-", "-")]))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=10_000,
                              access_path=_access(tmp_path))
    assert r["waited_s"] == 540, "capped under the stream watchdog"

    done = [_DONE.replace("\t501\t", f"\t{j}\t").replace("BUILD (a)", n) for j, n in
            (("501", "BUILD (a)"), ("502", "TRIALS (a)"), ("503", "TRIALS (b)"))]
    monkeypatch.setattr(subprocess, "run", _Cluster(done, [], manager="COMPLETED"))
    start = clock.now
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=300,
                              access_path=_access(tmp_path))
    assert r["pipeline"]["verdict"] == "succeeded" and clock.now == start and r["waited_s"] == 0


def test_a_resumed_task_is_done_and_a_dead_manager_never_reads_as_success():
    cached = [{"status": "CACHED"}, {"status": "COMPLETED"}]
    assert cj._pipeline_verdict(cached, [{"verdict": cj.SUCCEEDED}]) == "succeeded"
    assert cj._pipeline_verdict(cached, [{"verdict": cj.DIED}]) == "failed", \
        "a manager killed mid-run cannot submit what is left"
    assert "workdir" not in cj._task_view({"status": "CACHED", "workdir": "/w/x"}, {"/w/x": "its log"})


def test_a_wait_returns_at_once_when_the_manager_is_over(tmp_path, monkeypatch):
    """A cancelled manager, or a resumed run whose tasks all came from the cache, has
    nothing left to change: the wait does not sit out its time on it."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [], manager="CANCELLED"))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=300,
                              access_path=_access(tmp_path))
    assert r["waited_s"] == 0 and r["pipeline"]["verdict"] == "failed"


def test_a_slow_look_never_carries_a_wait_past_its_cap(tmp_path, monkeypatch):
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-"),
                                                              ("503", "PENDING", "0", "0:0", "", "Priority", "-", "-")]))
    orig = cj._observe

    def slow(*a, **kw):
        clock.now += 55                 # every look takes 55 s of ssh
        return orig(*a, **kw)
    monkeypatch.setattr(cj, "_observe", slow)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=10_000,
                              access_path=_access(tmp_path))
    assert r["waited_s"] <= 540


def test_the_schedulers_word_is_kept_apart_from_nextflows(tmp_path, monkeypatch):
    """sacct can call a job over before Nextflow has checked the task's outputs; the
    task is still Nextflow's SUBMITTED, with the scheduler's state beside it."""
    import subprocess
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [("502", "COMPLETED", "01:00:00", "0:0", "c1", "None", "-", "-"),
                                                              ("503", "FAILED", "00:01:00", "1:0", "c2", "None", "-", "-")]))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    flight = {t["native_id"]: t for t in r["pipeline"]["tasks"] if t["native_id"] != "501"}
    assert {j: (t["status"], t["scheduler_state"]) for j, t in flight.items()} == {
        "502": ("SUBMITTED", "COMPLETED"), "503": ("SUBMITTED", "FAILED")}
    assert r["pipeline"]["verdict"] == "running", "Nextflow has not called these tasks yet"

    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE], [], inflight_rc=1))
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    assert "sacct for the run's tasks failed" in r["pipeline"]["scheduler_unread"]


def _failed(n: int, name: str, exit_status: str, native_id: str = "") -> str:
    """A trace row of a task that failed, its job id 1000 + n unless one is given."""
    row = _row(n, name, "FAILED").replace("\tFAILED\t0\t", f"\tFAILED\t{exit_status}\t")
    return row.replace(f"\t{1000 + n}\t", f"\t{native_id}\t") if native_id else row


def test_a_task_the_scheduler_killed_says_so_beside_what_nextflow_recorded(tmp_path, monkeypatch):
    """Killed for memory, a job is gone with its wrapper: Nextflow records a failed task
    with no exit status, minutes later. Seen on a cluster: `FAILED, exit -` was the whole
    answer. The scheduler knows what it did, and is asked about the tasks that failed."""
    import subprocess
    trace = [_DONE, _failed(2, "SORT (a)", "-"), _failed(3, "SORT (b)", "1"),
             _failed(4, "SORT (c)", "1"), _failed(5, "SORT (d)", "-", native_id="-")]
    cluster = _Cluster(trace, [("1002", "OUT_OF_MEMORY", "00:00:04", "0:125", "c1", "None", "-", "-"),
                               ("1003", "FAILED", "00:00:09", "1:0", "c1", "None", "-", "-"),
                               ("1004", "COMPLETED", "00:00:09", "0:0", "c1", "None", "-", "-"),
                               ("502", "RUNNING", "00:10:00", "0:0", "c2", "None", "-", "-"),
                               ("503", "CANCELLED by 1234", "00:00:00", "0:0", "None assigned", "None", "-", "-")],
                       manager="RUNNING")
    monkeypatch.setattr(subprocess, "run", cluster)
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    tasks = {t["name"]: t for t in pipe["tasks"]}
    assert tasks["SORT (a)"]["scheduler_state"] == "OUT_OF_MEMORY" and tasks["SORT (a)"]["exit"] == "-"
    assert "scheduler_state" not in tasks["SORT (b)"], "the scheduler's FAILED says nothing the task's own does not"
    assert tasks["SORT (c)"]["scheduler_state"] == "COMPLETED", "a job that ended clean under a task Nextflow failed"
    assert "scheduler_state" not in tasks["SORT (d)"] and "scheduler_state" not in tasks["BUILD (a)"]
    assert tasks["TRIALS (b)"]["scheduler_state"] == "CANCELLED", "a task in flight keeps the state it had before"
    asked = cluster.calls[-1].split("sacct -j ", 1)[1].split()[0].split(",")
    assert sorted(asked) == ["1002", "1003", "1004", "502", "503"], \
        "one sacct call: the tasks in flight and those that failed; a task that never had a job is not asked about"
    assert pipe["task_summary"] == {"COMPLETED": 1, "FAILED": 4, "RUNNING": 1, "SUBMITTED": 1}


def test_a_run_that_is_over_asks_the_scheduler_about_its_failed_tasks_only(tmp_path, monkeypatch):
    import subprocess
    submitted_and_done = [_DONE, _row(2, "TRIALS (a)", "COMPLETED").replace("\t1002\t", "\t502\t"),
                          _failed(3, "TRIALS (b)", "-", native_id="503")]
    cluster = _Cluster(submitted_and_done, [("503", "NODE_FAIL", "00:20:00", "0:0", "c9", "None", "-", "-")],
                       manager="FAILED")
    monkeypatch.setattr(subprocess, "run", cluster)
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    assert "sacct -j 503 " in cluster.calls[-1] and pipe["verdict"] == "failed"
    assert [t.get("scheduler_state") for t in pipe["tasks"]] == [None, None, "NODE_FAIL"]

    clean = _Cluster(submitted_and_done[:2] + [_row(3, "TRIALS (b)", "COMPLETED").replace("\t1003\t", "\t503\t")],
                     [], manager="COMPLETED")
    monkeypatch.setattr(subprocess, "run", clean)
    cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    assert not any("sacct -j" in c and "sacct -j 4242 " not in c for c in clean.calls), \
        "a run with nothing in flight and nothing failed costs no second sacct call"


def test_the_scheduler_is_asked_about_no_more_failed_tasks_than_an_answer_lists(tmp_path, monkeypatch):
    import subprocess
    names = tuple(f"ALIGN (S{n})" for n in range(1, 81))
    cluster = _Cluster(_long_trace(failed=names), [], manager="FAILED")
    monkeypatch.setattr(subprocess, "run", cluster)
    cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    asked = cluster.calls[-1].split("sacct -j ", 1)[1].split()[0].split(",")
    assert asked == ["501", "502", "503", *(str(1000 + n) for n in range(1, cj.TASKS_LISTED + 1))], \
        "the three in flight, then the first fifty that failed"


def test_a_failed_task_the_scheduler_could_not_be_asked_about_is_still_reported(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", _Cluster([_DONE, _failed(2, "SORT (a)", "-")], [], inflight_rc=1,
                                                     manager="FAILED"))
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    failed = next(t for t in pipe["tasks"] if t["name"] == "SORT (a)")
    assert failed["status"] == "FAILED" and "scheduler_state" not in failed
    assert "sacct for the run's tasks failed" in pipe["scheduler_unread"]


def test_a_task_stopped_at_its_time_limit_says_what_its_exit_status_means(tmp_path, monkeypatch):
    """Out of time, a task is ended by Nextflow's wrapper on the signal the scheduler
    sends 30 seconds before the limit: exit 140, an empty log, and a job the scheduler
    calls FAILED. Seen on a cluster: `FAILED, exit 140` was the whole answer."""
    import subprocess
    trace = [_failed(1, "SLOW (a)", "140"), _failed(2, "SLOW (b)", "1"),
             _row(3, "SLOW (c)", "ABORTED").replace("\tABORTED\t0\t", "\tABORTED\t140\t")]
    monkeypatch.setattr(subprocess, "run", _Cluster(trace, [("1001", "FAILED", "00:00:35", "140:0", "c1", "None", "-", "-"),
                                                            ("1002", "FAILED", "00:00:02", "1:0", "c1", "None", "-", "-")],
                                                     manager="FAILED"))
    pipe = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))["pipeline"]
    tasks = {t["name"]: t for t in pipe["tasks"]}
    assert tasks["SLOW (a)"]["exit_means"] == cj.TIME_LIMIT_MEANS and "time limit" in cj.TIME_LIMIT_MEANS
    assert "`time:`" in cj.TIME_LIMIT_MEANS, "it names what to change"
    assert "exit_means" not in tasks["SLOW (b)"] and "exit_means" not in tasks["SLOW (c)"]
    assert "scheduler_state" not in tasks["SLOW (a)"], "the scheduler calls it FAILED: only the exit status says why"
    done = cj._task_view({"name": "X", "status": "COMPLETED", "exit": "140"}, {})
    assert "exit_means" not in done


def test_a_trace_whose_first_column_is_not_task_id_still_reads_every_task():
    """A trace.fields edited by hand: no line opens with a task_id, and each is a task."""
    moved = "\n".join("\t".join([ln.split("\t")[2], *ln.split("\t")[:2], *ln.split("\t")[3:]])
                      for ln in TRACE.splitlines())
    rows = cj._parse_trace(moved)
    assert [r["status"] for r in rows] == ["COMPLETED", "FAILED", "RUNNING"]
    assert cj._pipeline_verdict([cj._task_view(r, {}) for r in rows], [{"verdict": cj.SUCCEEDED}]) == "failed"


def test_the_run_read_is_the_last_one_its_manager_logged_and_its_last_task_counts(tmp_path, monkeypatch):
    """A requeued manager appends its next run to the same log; a trace's last line may
    still lack its newline. Both through bash, as the login node runs them."""
    import shlex
    import subprocess
    run = tmp_path / "run1"
    for stamp, body in (("runs/20261009_100000", TRACE.splitlines()[0] + "\n" + TRACE.splitlines()[1] + "\n"),
                        ("runs/20261010_090000", TRACE.splitlines()[0] + "\n" + TRACE.splitlines()[2])):
        (run / stamp).mkdir(parents=True)
        (run / stamp / "trace.txt").write_text(body)              # the second has no last newline
    (run / "rnaseq-4242.out").write_text("run records: runs/20261009_100000\nrequeued\n"
                                         "run records: runs/20261010_090000\n")
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: real(
        ["bash", "-c", shlex.split(argv[-1])[-1]], capture_output=True, text=True))
    out = cj._read_pipeline_run({"host": "h", "user": "u"}, str(run), "4242", [{"verdict": cj.SUCCEEDED}],
                                timeout=30)
    assert out["stamp"] == "runs/20261010_090000"
    assert [t["status"] for t in out["tasks"]] == ["FAILED"] and out["verdict"] == "failed"
    assert list(out)[:2] == ["run_dir", "verdict"], "the verdict leads; the task list is as long as the run"


def test_a_failed_tasks_command_in_the_manager_log_never_moves_the_stamp(tmp_path, monkeypatch):
    """Nextflow echoes a failed task's command into the manager log after the run's own
    line; an input under a sequencer's runs/<date>_… directory is not the run's stamp."""
    import shlex
    import subprocess
    run = tmp_path / "run1"
    (run / "runs/20261016_120000").mkdir(parents=True)
    (run / "runs/20261016_120000/trace.txt").write_text(TRACE.splitlines()[0] + "\n" + TRACE.splitlines()[2] + "\n")
    (run / "rnaseq-4242.out").write_text(
        "run records: runs/20261016_120000/\n[PROCESS f8/47b90e] ALIGN (s1)\n"
        "ERROR ~ Error executing process > 'ALIGN (s1)'\n\nCommand executed:\n\n"
        "  echo reading /data/runs/240115_A01234_0123_BHXXXX/s1.fq\n  exit 3\n\n"
        "Command error:\n  reading /data/runs/240115_A01234_0123_BHXXXX/s1.fq\n")
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: real(
        ["bash", "-c", shlex.split(argv[-1])[-1]], capture_output=True, text=True))
    out = cj._read_pipeline_run({"host": "h", "user": "u"}, str(run), "4242", [{"verdict": cj.SUCCEEDED}],
                                timeout=30)
    assert out["stamp"] == "runs/20261016_120000" and out["verdict"] == "failed"


def test_a_slow_read_is_not_cut_short_while_the_wait_has_time_for_it(tmp_path, monkeypatch):
    """The run records are the slow hop. Each hop is held to the time left before the
    deadline, never to a share of it, so the slow read finishes and the last look is
    a whole one."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-")])

    def timed(argv, **kw):
        cost = 8 if "TRACE_BEGIN" in argv[-1] else 1
        if cost > kw["timeout"]:
            clock.now += kw["timeout"]
            raise subprocess.TimeoutExpired("ssh", kw["timeout"])
        clock.now += cost
        return cluster(argv, **kw)
    monkeypatch.setattr(subprocess, "run", timed)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=540,
                              access_path=_access(tmp_path))
    assert "error" not in r["pipeline"] and r["pipeline"]["verdict"] == "running"
    assert {t["native_id"] for t in r["pipeline"]["tasks"]} == {"501", "502", "503"}
    assert r["waited_s"] <= 540


def test_a_read_the_deadline_cuts_short_leaves_the_last_whole_answer(tmp_path, monkeypatch):
    """On the wait's last look the records read takes 25 s, far under its own 60 s, but
    more than the time left: it was the wait that ran out, not the cluster."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-")])

    cut = []

    def slower_at_the_end(argv, **kw):
        records = "TRACE_BEGIN" in argv[-1]
        cost = (25 if clock.now >= 1000 + 500 else 8) if records else 1
        if cost > kw["timeout"]:
            cut.append(kw["timeout"])
            clock.now += kw["timeout"]
            raise subprocess.TimeoutExpired("ssh", kw["timeout"])
        clock.now += cost
        return cluster(argv, **kw)
    monkeypatch.setattr(subprocess, "run", slower_at_the_end)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=540,
                              access_path=_access(tmp_path))
    assert cut and cut[-1] < 60, "the records read was cut short by the wait"
    assert "error" not in r["pipeline"] and r["pipeline"]["verdict"] == "running", r["pipeline"]
    assert r["waited_s"] <= 540


def test_a_scheduler_read_the_deadline_cuts_short_leaves_the_last_whole_answer(tmp_path, monkeypatch):
    """The same for the last hop of a look, the sacct for the tasks in flight: cut short
    by the wait, it is not reported as a scheduler that could not be read."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-")])

    cut = []

    def slower_at_the_end(argv, **kw):
        cmd = argv[-1]
        in_flight = "TRACE_BEGIN" not in cmd and "sacct -j 4242 " not in cmd
        cost = (25 if clock.now >= 1000 + 500 else 1) if in_flight else 1
        if cost > kw["timeout"]:
            cut.append(kw["timeout"])
            clock.now += kw["timeout"]
            raise subprocess.TimeoutExpired("ssh", kw["timeout"])
        clock.now += cost
        return cluster(argv, **kw)
    monkeypatch.setattr(subprocess, "run", slower_at_the_end)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=540,
                              access_path=_access(tmp_path))
    assert cut and cut[-1] < 60, "the in-flight sacct was cut short by the wait"
    assert "scheduler_unread" not in r["pipeline"], r["pipeline"]
    assert {t["native_id"]: t["status"] for t in r["pipeline"]["tasks"]}["502"] == "PENDING"


@pytest.mark.parametrize("slow", ["records", "in_flight"])
def test_a_first_looks_timed_out_read_is_in_its_answer_however_the_timeout_says_it(
        tmp_path, monkeypatch, slow):
    """A first look has no deadline: every hop has its whole timeout, so a read that runs
    out is the cluster's, reported in the answer. `communicate()` may raise with the time
    remaining rather than the timeout passed (a child whose pipes closed first)."""
    import subprocess
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-")])

    def times_out(argv, **kw):
        cmd = argv[-1]
        kind = "records" if "TRACE_BEGIN" in cmd else "manager" if "sacct -j 4242 " in cmd else "in_flight"
        if kind == slow:
            raise subprocess.TimeoutExpired("ssh", kw["timeout"] - 0.01)
        return cluster(argv, **kw)
    monkeypatch.setattr(subprocess, "run", times_out)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", access_path=_access(tmp_path))
    assert r.get("code") != "cluster.status_timeout" and r["jobs"], r
    if slow == "records":
        assert r["pipeline"]["code"] == "cluster.run_records_timeout"
        assert "timed out after 60s" in r["pipeline"]["error"]
    else:
        assert "timed out after 60s" in r["pipeline"]["scheduler_unread"]


class _Phased(_Cluster):
    """The first look: task 501 done. Every later look: 502 failed too, and the sacct
    for the tasks still in flight fails, or with `ssh_dies` the manager's row cannot
    be read at all."""
    def __init__(self, *, ssh_dies=False):
        super().__init__([_DONE], [])
        self.looks, self.ssh_dies = 0, ssh_dies

    def __call__(self, argv, **kw):
        cmd = argv[-1]
        if "sacct -j 4242 " in cmd:
            self.looks += 1
            if self.ssh_dies and self.looks > 1:
                class R: returncode = 255; stdout = ""; stderr = "ssh: connect to host h port 22: Connection refused"
                return R()
        if self.looks > 1:
            self.trace_rows = [_DONE, _DONE.replace("\t501\tBUILD (a)\tCOMPLETED\t0", "\t502\tTRIALS (a)\tFAILED\t137")]
            self.inflight_rc = 1
        return super().__call__(argv, **kw)


def _wait(tmp_path, monkeypatch, cluster):
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    monkeypatch.setattr(subprocess, "run", cluster)
    return cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=540,
                                 access_path=_access(tmp_path))


def test_a_later_look_that_sees_a_task_fail_is_the_answer_though_one_of_its_reads_failed(tmp_path, monkeypatch):
    r = _wait(tmp_path, monkeypatch, _Phased())
    assert r["pipeline"]["verdict"] == "running" and r["pipeline"]["task_summary"]["FAILED"] == 1
    assert "sacct for the run's tasks failed" in r["pipeline"]["scheduler_unread"]


def test_ssh_that_dies_mid_wait_is_the_answer_not_the_look_before_it(tmp_path, monkeypatch):
    r = _wait(tmp_path, monkeypatch, _Phased(ssh_dies=True))
    assert r["code"] == "cluster.status_ssh_failed" and "Connection refused" in r["error"]


def test_a_look_that_hangs_still_ends_the_wait_by_its_cap(tmp_path, monkeypatch):
    """Late in the wait the cluster stops answering: every hop runs out its time. Each
    hop's time is what is left before the deadline, so the wait ends by it, and the
    hop that runs out is the job's own row, so the last answer stands."""
    import subprocess
    clock = _Clock()
    monkeypatch.setattr(cj.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cj.time, "sleep", clock.sleep)
    cluster = _Cluster([_DONE], [("502", "PENDING", "0", "0:0", "", "Priority", "-", "-")])
    hops = []

    def hangs_near_the_deadline(argv, **kw):
        hops.append((clock.now, kw["timeout"]))
        if clock.now >= 1000 + 500:
            clock.now += kw["timeout"]
            raise subprocess.TimeoutExpired("ssh", kw["timeout"])
        return cluster(argv, **kw)
    monkeypatch.setattr(subprocess, "run", hangs_near_the_deadline)
    r = cj.cluster_job_status("demo", "hpc", "4242", run_dir="/w/run1", wait_s=540,
                              access_path=_access(tmp_path))
    assert r["waited_s"] <= 540 and r["pipeline"]["tasks"], "the last answer stands"
    assert hops[-1][1] < 60, "the hanging hop was held to the time left, not its own 60 s"


# ---------------------------------------------------------------------------
# What Nextflow said about a failure
# ---------------------------------------------------------------------------

#: A failed task as Nextflow reports it in a manager's log: a real run's text, its
#: paths shortened.
_REPORT = """\
ERROR ~ Error executing process > 'ALIGN (MIXED01)'

Caused by:
  Process `ALIGN (MIXED01)` terminated with an error exit status (1)


Command executed:

  bwa mem -t 2 chr22.fa HG00096_R1.fastq.gz NA12878_R2.fastq.gz > MIXED01.sam

Command exit status:
  1

Command output:
  (empty)

Command error:
  [M::bwa_idx_load_from_disk] read 0 ALT contigs
  [M::process] read 20000 sequences (1120000 bp)...
  [mem_sam_pe] paired reads have different names: "SRR1517830.1", "ERR001268.1"

Work dir:
  /w/run1/work/40/c60c6654fa3b3375ec91f69cbf0253

Container:
  /w/containers/bwa.sif

Tip: when you have fixed the problem you can continue the execution adding the option `-resume` to the run command line

 -- Check '.nextflow.log' file for details
"""
#: What Nextflow prints after its report while the tasks that are running finish: its
#: progress, and with every update of it the report again.
_FINISHING = ("\nexecutor >  slurm (2)\n[b2/8761f2] ALIGN (HG00096) | 2 of 2 \u2714\n[42/db6c71] ALIGN (MIXED01) | 0 of 2\n"
              "Execution cancelled -- Finishing pending tasks before exit\n")
_BANNER = "N E X T F L O W  ~  version 26.04.6\nLaunching `main.nf` [tiny_murdock] - revision: 1676ca54b3\n"
_OPENED = "run records: runs/20261228_120000/\n"
_SUBMITTED = "[40/c60c66] Submitted process > HISAT2 (SRR1039508)\n[69/3b89b6] Submitted process > HISAT2 (SRR1039509)\n"


def _run_with_log(root, log, *, trace_lines=3):
    """A run directory holding the trace of the run its manager's log opens last (its
    second task failed) and that log, read back through this machine's bash as the
    login node runs the script."""
    run = root / "run1"
    (run / "runs/20261228_120000").mkdir(parents=True)
    (run / "runs/20261228_120000/trace.txt").write_text("\n".join(TRACE.splitlines()[:trace_lines]) + "\n")
    (run / "mapped_reads-4242.out").write_bytes(log if isinstance(log, bytes) else log.encode())
    return cj._read_pipeline_run({"host": "h", "user": "u"}, str(run), "4242", [{"verdict": cj.DIED}], timeout=30)


@pytest.fixture
def through_bash(monkeypatch):
    import shlex
    import subprocess
    real = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: real(
        ["bash", "-c", shlex.split(argv[-1])[-1]], capture_output=True, text=True, errors=kw.get("errors"),
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "en_US.UTF-8"}))


def test_a_failed_run_carries_nextflows_own_report_of_it(tmp_path, through_bash):
    """The trace names the task that failed; why it failed is in the manager's log. One
    look brings both: the report whole, from the line that opens it, ahead of the tasks."""
    out = _run_with_log(tmp_path, _BANNER + _OPENED + "\n" + _SUBMITTED + _REPORT)
    assert out["verdict"] == "failed" and out["task_summary"] == {"COMPLETED": 1, "FAILED": 1}
    assert out["nextflow_error"] == _REPORT.strip()
    assert list(out).index("nextflow_error") < list(out).index("tasks")


def test_the_report_is_the_last_runs_own_and_a_run_that_reported_none_carries_none(tmp_path, through_bash):
    """A requeued manager appends its next run to the same log: an earlier run's failure
    is not this run's, and this run's is, alone."""
    earlier = "run records: runs/20261227_090000/\n"
    passed = _run_with_log(tmp_path / "a", earlier + _REPORT + _OPENED + _SUBMITTED, trace_lines=2)
    failed = _run_with_log(tmp_path / "b", earlier + _SUBMITTED + _OPENED + _REPORT)
    assert "nextflow_error" not in passed and passed["stamp"] == "runs/20261228_120000"
    assert failed["nextflow_error"] == _REPORT.strip()


def test_an_error_before_the_run_opened_is_all_the_answer_has(tmp_path, through_bash):
    """Nextflow stops on a file it cannot read before main.nf prints the run's line:
    no stamp, no trace, and the report says why."""
    import shlex
    run = tmp_path / "run1"
    run.mkdir()
    (run / "mapped_reads-4242.out").write_text(
        _BANNER + "ERROR ~ No such file or directory: /w/run1/samples.csv\n\n -- Check '.nextflow.log' file for details\n")
    out = cj._read_pipeline_run({"host": "h", "user": "u"}, shlex.quote(str(run)), "4242",
                                [{"verdict": cj.DIED}], timeout=30)
    assert out["stamp"] == "" and out["tasks"] == [] and out["verdict"] == "failed"
    assert out["nextflow_error"] == ("ERROR ~ No such file or directory: /w/run1/samples.csv\n\n"
                                     " -- Check '.nextflow.log' file for details")


def test_a_long_report_is_cut_in_the_middle_and_says_so(tmp_path, through_bash):
    """A tool that prints its progress fills the report. Why it stopped is the last thing
    it printed, and the work directory follows that: the end is never what is cut."""
    progress = "".join(f"  [M::process] read {n}0000 sequences ({n}120000 bp), and more on the line besides\n"
                       for n in range(100))
    long = _REPORT.replace("  [M::process] read 20000 sequences (1120000 bp)...\n", progress).strip()
    said = _run_with_log(tmp_path, _OPENED + long + "\n")["nextflow_error"]
    note = f"\n[... {len(long) - cj.ERROR_TEXT_CAP} characters left out ...]\n"
    assert len(long) > 2 * cj.ERROR_TEXT_CAP and said.count(note) == 1
    head, tail = said.split(note)
    assert len(head) + len(tail) == cj.ERROR_TEXT_CAP
    assert long.startswith(head) and "bwa mem -t 2 chr22.fa HG00096_R1.fastq.gz" in head
    assert long.endswith(tail) and "Work dir:\n  /w/run1/work/40/c60c6654fa3b3375ec91f69cbf0253" in tail
    assert '[mem_sam_pe] paired reads have different names: "SRR1517830.1", "ERR001268.1"' in tail


def test_no_more_of_a_log_than_so_many_bytes_is_read_for_the_report(tmp_path, through_bash):
    wide = _run_with_log(tmp_path, _OPENED + _REPORT.replace("(empty)", "x" * 300_000))["nextflow_error"]
    assert f"[... {cj._ERROR_BYTES - cj.ERROR_TEXT_CAP} characters left out ...]" in wide


def test_output_that_is_not_text_does_not_stop_the_read(tmp_path, through_bash):
    """A report quotes the end of the task's own output, and a tool can print bytes that
    are no text (an alignment written to the screen). The stamp, the trace and the
    report are still read, under a login shell whose locale is UTF-8."""
    log = (_OPENED + _REPORT).encode().replace(b"(empty)", b"BAM\x01\xff\xfe\x9d")
    out = _run_with_log(tmp_path, log)
    assert out["stamp"] == "runs/20261228_120000" and out["verdict"] == "failed" and len(out["tasks"]) == 2
    assert "Command output:\n  BAM\x01\ufffd\ufffd\ufffd\n" in out["nextflow_error"]
    assert out["nextflow_error"].endswith(" -- Check '.nextflow.log' file for details"), "read to its last line"


def test_a_failed_proofs_error_is_read_the_same_way(tmp_path):
    """One reading of what Nextflow reports: a failed proof's answer and a run's status
    cut the same report the same way."""
    from agent.skills import pipeline_proof
    progress = "".join(f"  [M::process] read {n}0000 sequences\n" for n in range(300))
    long = _REPORT.replace("  [M::process] read 20000 sequences (1120000 bp)...\n", progress)
    (tmp_path / "proof.stdout").write_text(_BANNER + _OPENED + long)
    assert pipeline_proof.nextflow_error(tmp_path) == cj.error_report(long)
    assert "Work dir:\n  /w/run1/work/40/c60c6654fa3b3375ec91f69cbf0253" in pipeline_proof.nextflow_error(tmp_path)
    assert cj.error_report(_BANNER + _OPENED + _SUBMITTED) == ""
    assert cj.error_report("[ERROR] " + _REPORT) == _REPORT.strip(), "the compact log format marks the same line"


def test_a_report_nextflow_printed_again_and_again_is_carried_once(tmp_path, through_bash):
    """A run that stops in order lets what is running finish, and Nextflow prints its
    report again with every update of its progress meanwhile (a real run's log held it
    three times in forty seconds). The answer carries the report once, without the
    progress between; another error's report is carried too."""
    again = _REPORT + _FINISHING + _REPORT + _FINISHING + _REPORT
    out = _run_with_log(tmp_path, _BANNER + _OPENED + _SUBMITTED + again)
    assert out["nextflow_error"] == _REPORT.strip()
    other = "ERROR ~ No such file or directory: /w/run1/samples.csv\n\n -- Check '.nextflow.log' file for details\n"
    assert cj.error_report(_REPORT + _FINISHING + other + _FINISHING + _REPORT) == _REPORT.strip() + "\n\n" + other.strip()
    assert cj.error_report(_REPORT + _FINISHING) == _REPORT.strip(), "what follows a report's last line is progress"
    unended = "ERROR ~ Unknown config attribute `params.x`\n\nexecutor >  slurm (2)\n"
    assert cj.error_report(unended) == unended.strip(), "a report with no last line of its own runs to the end"


# ---------------------------------------------------------------------------
# What a manager that died said for itself
# ---------------------------------------------------------------------------
#
# SLURM writes the manager job's stderr to `<pipeline>-<job id>.err`, beside its `.out`.
# A manager that dies before Nextflow starts (the module its launcher loads is not on
# the cluster) leaves an empty `.out` and its reason there.

_LMOD = ('Lmod has detected the following error: The following module(s) are unknown:\n"nextflow/25.04.7"\n\n'
         "Please check the spelling or version number.")


def _dead_manager(root, *, out="", err=_LMOD, manager=cj.DIED, moved=False, trace=None):
    """A run directory as a manager job left it: its `.out` and `.err` beside the
    launcher, or (`moved`) under the run's records with a trace, read through bash."""
    run = root / "run1"
    logs = run / "runs/20261228_120000" if moved else run
    logs.mkdir(parents=True)
    if moved:
        (logs / "trace.txt").write_text((trace or "\n".join(TRACE.splitlines()[:2])) + "\n")
    (logs / "mapped_reads-4242.out").write_text(out)
    if err is not None:
        (logs / "mapped_reads-4242.err").write_text(err)
    return cj._read_pipeline_run({"host": "h", "user": "u"}, str(run), "4242", [{"verdict": manager}], timeout=30)


def test_a_manager_that_died_before_nextflow_started_says_why_in_its_own_err(tmp_path, through_bash):
    out = _dead_manager(tmp_path)
    assert out["verdict"] == "failed" and out["tasks"] == [] and out["stamp"] == ""
    assert out["manager_err_end"] == _LMOD
    assert list(out).index("manager_err_end") < list(out).index("tasks")


def test_the_end_of_a_long_err_is_what_is_carried(tmp_path, through_bash):
    long = "".join(f"WARNING: line {n} of a noisy start\n" for n in range(400)) + _LMOD + "\n"
    said = _dead_manager(tmp_path, err=long)["manager_err_end"]
    assert len(long) > 4 * cj.LOG_END_BYTES and len(said) <= cj.LOG_END_BYTES
    assert said.endswith("Please check the spelling or version number.") and long.strip().endswith(said)


def test_the_managers_err_is_carried_only_when_nothing_else_says_why(tmp_path, through_bash):
    """Every run's `.err` holds something (Nextflow's notice of a newer version): beside a
    failed task's own log or Nextflow's report it would read as the reason, and is not it."""
    notice = "Nextflow 26.10.9 is available - Please consider updating your version to it\n"
    with_failed_task = _dead_manager(tmp_path / "a", out=_BANNER + _OPENED, err=notice, moved=True,
                                     trace="\n".join(TRACE.splitlines()[:3]))
    assert with_failed_task["task_summary"] == {"COMPLETED": 1, "FAILED": 1}
    assert "manager_err_end" not in with_failed_task
    with_report = _dead_manager(tmp_path / "b", out=_BANNER + _OPENED + _REPORT, err=notice, moved=True)
    assert with_report["nextflow_error"] and "manager_err_end" not in with_report
    clean = _dead_manager(tmp_path / "c", out=_BANNER + _OPENED, err=notice, moved=True, manager=cj.SUCCEEDED)
    assert clean["verdict"] == "succeeded" and "manager_err_end" not in clean
    going = _dead_manager(tmp_path / "d", out=_BANNER + _OPENED, err=notice, moved=True, manager=cj.RUNNING)
    assert "manager_err_end" not in going
    for name, err in (("e", ""), ("f", "\n\n"), ("g", None)):
        assert "manager_err_end" not in _dead_manager(tmp_path / name, err=err), "an .err that says nothing"


def test_a_manager_killed_mid_run_with_no_failed_task_carries_its_err_from_the_run_records(tmp_path, through_bash):
    """The launcher moves the manager's two logs under runs/<stamp>/ once the stamp
    exists: the `.err` is read from beside the `.out`, wherever that is."""
    killed = "slurmstepd: error: Detected 1 oom_kill event in StepId=4242.batch. Some of the step tasks have been OOM Killed.\n"
    out = _dead_manager(tmp_path, out=_BANNER + _OPENED, err=killed, moved=True)
    assert out["stamp"] == "runs/20261228_120000" and out["task_summary"] == {"COMPLETED": 1}
    assert out["manager_err_end"] == killed.strip()


# ---------------------------------------------------------------------------
# What a failed task itself printed
# ---------------------------------------------------------------------------
#
# A rendered pipeline sets a failed task aside and runs every other sample on, and
# Nextflow gives such a task one line in its log. Why it failed is in the task's own
# `.command.log`, in its work directory, which the trace names.


def _run_with_tasks(root, tasks, *, manager=cj.DIED):
    """A run directory whose trace holds `tasks`, each (name, status, what its
    `.command.log` holds or None for no log), read back through this machine's bash."""
    run = root / "run1"
    (run / "runs/20261228_120000").mkdir(parents=True)
    lines = [_HEADER]
    for n, (name, status, log) in enumerate(tasks, 1):
        wd = run / "work" / f"{n:02d}" / "abcdef"
        wd.mkdir(parents=True)
        if log is not None:
            (wd / ".command.log").write_bytes(log if isinstance(log, bytes) else log.encode())
        lines.append(f"{n}\t{500 + n}\t{name}\t{status}\t{'0' if status == 'COMPLETED' else '1'}"
                     f"\t-\t-\t-\t1m\t100%\t1 GB\t/c.sif\t{wd}")
    (run / "runs/20261228_120000/trace.txt").write_text("\n".join(lines) + "\n")
    (run / "mapped_reads-4242.out").write_text(_BANNER + _OPENED)
    return cj._read_pipeline_run({"host": "h", "user": "u"}, str(run), "4242", [{"verdict": manager}], timeout=30)


def test_a_failed_task_carries_the_end_of_its_own_log_and_no_other_task_does(tmp_path, through_bash):
    said = '[mem_sam_pe] paired reads have different names: "SRR1517830.1", "ERR001268.1"'
    out = _run_with_tasks(tmp_path, [("ALIGN (HG00096)", "COMPLETED", "aligned\n"),
                                     ("ALIGN (MIXED01)", "FAILED", f"[M::process] read 20000 sequences\n{said}\n"),
                                     ("ALIGN (NA12878)", "RUNNING", "[M::process] read 20000 sequences\n")])
    done, failed, live = out["tasks"]
    assert failed["name"] == "ALIGN (MIXED01)" and failed["log_end"] == f"[M::process] read 20000 sequences\n{said}"
    assert "log_end" not in done and "log_end" not in live
    assert "nextflow_error" not in out, "Nextflow reported nothing that stopped the run"


def test_the_end_of_a_long_log_is_what_is_read_and_the_first_few_failed_tasks_have_theirs(tmp_path, through_bash):
    long = "".join(f"[M::process] read {n}0000 sequences\n" for n in range(400)) + "slurmstepd: error: Detected 1 oom_kill event\n"
    tasks = [(f"ALIGN (S{n})", "FAILED", long if n == 1 else f"sample {n} stopped\n") for n in range(1, cj.FAILED_LOGS + 3)]
    out = _run_with_tasks(tmp_path, tasks)
    with_log = [t for t in out["tasks"] if "log_end" in t]
    assert [t["name"] for t in with_log] == [f"ALIGN (S{n})" for n in range(1, cj.FAILED_LOGS + 1)]
    assert out["task_summary"] == {"FAILED": cj.FAILED_LOGS + 2}, "every failed task is counted, logged or not"
    first = with_log[0]["log_end"]
    assert len(long) > 4 * cj.LOG_END_BYTES and len(first) <= cj.LOG_END_BYTES
    assert first.endswith("slurmstepd: error: Detected 1 oom_kill event") and long.strip().endswith(first)


def test_a_log_that_is_not_text_empty_or_not_there_stops_nothing(tmp_path, through_bash):
    out = _run_with_tasks(tmp_path, [("ALIGN (A)", "FAILED", b"BAM\x01\xff\xfe\x9d\nKilled\n"),
                                     ("ALIGN (B)", "FAILED", None),
                                     ("ALIGN (C)", "FAILED", "\n\n"),
                                     ("ALIGN (D)", "FAILED", "no space left on device\n")])
    a, b, c, d = out["tasks"]
    assert a["log_end"] == "BAM\x01\ufffd\ufffd\ufffd\nKilled" and d["log_end"] == "no space left on device"
    assert "log_end" not in b and "log_end" not in c
    assert out["verdict"] == "failed" and out["stamp"] == "runs/20261228_120000"


def test_a_run_with_a_failed_task_is_running_until_its_manager_is_over(tmp_path, through_bash):
    tasks = [("ALIGN (MIXED01)", "FAILED", "stopped\n"), ("ALIGN (HG00096)", "COMPLETED", "")]
    assert _run_with_tasks(tmp_path / "a", tasks, manager=cj.RUNNING)["verdict"] == "running"
    assert _run_with_tasks(tmp_path / "b", tasks, manager=cj.SUCCEEDED)["verdict"] == "failed"

