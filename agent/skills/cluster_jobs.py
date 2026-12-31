"""
cluster_job_status — query SLURM job state on a compute env so the
agent can poll a submitted job to completion.

Why this earns its place:
  - run_production_pipeline returns a SLURM job_id.
    Without a status primitive, the agent can't tell whether the job
    is pending, running, or done — it would have to ssh manually.
  - sacct is the canonical record: covers running AND completed jobs
    (slurmdbd-backed), and supports pipe-delimited machine output.
    squeue only sees the live queue — strictly less useful here.
  - cluster_job_status is read-only, ssh-only, doesn't submit or
    cancel anything. Same trust posture as cluster_module_avail.

The shell surface
-----------------
`sacct -j <job_id> -P --noheader -X -o <fields>` — one row per job
(or per array task with -X), pipe-delimited, no header. The field
list is FIXED so the parser doesn't drift if sacct's default columns
change between SLURM versions.

Authorization
-------------
project must have a `compute_env_access` entry for `compute_env_name`.
SLURM's own ACL limits visibility to the user's own jobs. A `run_dir`, whose
records are read, must be a path the project may `download`.

Job-id input
------------
A SLURM job_id is digits, optionally with `_<task>` for array jobs.
We validate against `^\\d{1,12}(_\\d{1,12})?$` BEFORE building the
remote command, so a smuggled `12345; rm -rf /` never reaches ssh.
"""
from __future__ import annotations

import re
import shlex
import subprocess
import time
from datetime import datetime, timezone
from collections import Counter
from pathlib import Path
from typing import Iterator, Mapping, Optional

from agent.skills import compute_access
from agent.skills.outcomes import refused, broke
from agent.skills.snapshot import _SEEN_FN, _login_shell, _ssh_argv, _ssh_failure_hint


# The fields we ask sacct for, in order, each with the key its row dict reads it
# under: the command and the parse both read this one map.
_SACCT_KEYS = {"JobID": "job_id", "State": "state", "Elapsed": "elapsed", "ExitCode": "exit_code",
               "NodeList": "nodelist", "Reason": "reason", "Start": "start", "End": "end"}
_SACCT_FIELDS = tuple(_SACCT_KEYS)

# A SLURM job_id token: digits, optionally `_<task>` for array tasks.
# Bounded at 12 digits each (longer than any cluster's actual ids).
_JOB_ID_RE = re.compile(r"^\d{1,12}(_\d{1,12})?$")


# ---------------------------------------------------------------------------
# Did the job succeed? — a STATE-first verdict.
# ---------------------------------------------------------------------------

#: sacct States that mean the job is over, one way or another. Anything not in
#: here means keep polling.
TERMINAL_STATES = frozenset({
    "COMPLETED", "FAILED", "CANCELLED", "TIMEOUT",
    "OUT_OF_MEMORY", "NODE_FAIL", "PREEMPTED", "BOOT_FAIL",
    "DEADLINE", "REVOKED",
})

RUNNING = "running"
SUCCEEDED = "succeeded"
DIED = "died"

#: Why each terminal non-COMPLETED state is a death, in words a caller can show
#: a user without consulting the SLURM manual.
_DEATH_REASON = {
    "FAILED":        "the job failed",
    "CANCELLED":     "the job was cancelled (scancel, or the scheduler revoked it)",
    "TIMEOUT":       "the job hit its wall-clock limit and was killed",
    "OUT_OF_MEMORY": "the job was killed for exceeding its memory allocation",
    "NODE_FAIL":     "the compute node failed under the job",
    "PREEMPTED":     "the job was preempted by a higher-priority job",
    "BOOT_FAIL":     "the compute node failed to boot for the job",
    "DEADLINE":      "the job hit its scheduling deadline",
    "REVOKED":       "the job allocation was revoked",
}


def normalize_state(state: str) -> str:
    """The bare State token. sacct decorates some states with a trailer —
    `CANCELLED by 123456` is the common one — so an equality test against the
    undecorated name silently fails to match and the job never reads terminal."""
    return (str(state or "").strip().split() or [""])[0].upper()


def classify_sacct_row(row: dict) -> tuple[str, str]:
    """(verdict, human reason) for one sacct row: RUNNING / SUCCEEDED / DIED.

    THE STATE DECIDES, NOT THE EXIT CODE. This is the whole point of the
    function, not a preference: SLURM reports a signal death as `0:<signal>`,
    so the rc is ZERO for every job the scheduler itself killed, and a verdict
    taken from `int(ExitCode.split(':')[0]) == 0` sends six of these eight
    death shapes down the success path:

        FAILED        0:9     SIGKILL (a cgroup OOM on a cluster that does not
                              account OUT_OF_MEMORY) — the sharpest case
        OUT_OF_MEMORY 0:125   the accounted OOM
        CANCELLED     0:15    scancel
        TIMEOUT       0:0     wall-clock kill
        NODE_FAIL     0:0     the node died under it
        PREEMPTED     0:0     preempted

    Only `FAILED 1:0` — a job whose TOOL exited non-zero — is the one death
    that happens to route through the rc.

    A killed job is not harmless just because nothing downstream noticed. It
    dies mid-write, so its outputs are TRUNCATED rather than absent: a TIMEOUT
    during a BAM write leaves a file that exists, is non-empty, and validates.
    That is the shape an existence-and-size check passes.

    SUCCEEDED therefore requires BOTH a COMPLETED state and a `0:0` exit code.
    A COMPLETED row carrying a non-zero rc is a contradiction, and the honest
    reading of a contradiction is not success."""
    state = normalize_state(row.get("state"))
    exit_code = str(row.get("exit_code") or "").strip()
    reason = str(row.get("reason") or "").strip()

    if state not in TERMINAL_STATES:
        return RUNNING, f"state={state or '?'}"

    if state == "COMPLETED":
        if exit_code in ("", "0:0"):
            return SUCCEEDED, "COMPLETED 0:0"
        # Contradiction: the scheduler says clean, the exit code says otherwise.
        return DIED, (f"sacct reports COMPLETED but the exit code is {exit_code} "
                      f"— a clean state with a non-zero exit is a contradiction, "
                      f"and success is not the safe reading of one")

    why = _DEATH_REASON.get(state, f"the job ended in state {state}")
    detail = f"{why} (state={state}, exit_code={exit_code or 'unrecorded'}"
    if reason and reason not in ("None", "none"):
        detail += f", sacct Reason={reason}"
    return DIED, detail + ")"


def _validate_job_id(job_id: str) -> str:
    """job_id is required, must be a safe token. Refuses everything that
    isn't digits + optional `_<task>` — so an attacker can't smuggle a
    shell metacharacter through `sacct -j <smuggled>`."""
    if not isinstance(job_id, str):
        raise ValueError(
            f"job_id must be a string, got {type(job_id).__name__}")
    if not job_id:
        raise ValueError("job_id is required (got empty string)")
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError(
            f"job_id {job_id!r} is malformed — expected digits with "
            f"an optional `_<task>` suffix (refused before any ssh)")
    return job_id


def _build_sacct_cmd(job_id: str) -> str:
    """The remote shell command for one validated job id, or several joined
    by commas. Login shell so sacct is on PATH on systems that add it via
    /etc/profile.d/slurm.sh. The field list is fixed; pinned by a test."""
    fields = ",".join(_SACCT_FIELDS)
    inner = f"sacct -j {shlex.quote(job_id)} -P --noheader -X -o {fields}"
    return _login_shell(inner)


def _sacct_rows(text: str, keys: tuple[str, ...]) -> list[dict]:
    """`sacct -P --noheader` output as row dicts, one per non-empty line, its `|`
    columns named by `keys`. A row whose column count differs (a truncated line) is
    dropped rather than misread. Empty output -> [] (job not in slurmdbd yet, or
    never existed)."""
    rows: list[dict] = []
    for line in text.splitlines():
        parts = line.strip().split("|")
        if line.strip() and len(parts) == len(keys):
            rows.append(dict(zip(keys, parts)))
    return rows


def _parse_sacct_output(text: str) -> list[dict]:
    """The status rows, keyed by `_SACCT_KEYS`; `exit_code` keeps sacct's
    `<rc>:<signal>` shape verbatim."""
    return _sacct_rows(text, tuple(_SACCT_KEYS.values()))


#: The longest one call waits (under the client's ~600 s stream watchdog), and how
#: often it looks again while it does.
_WAIT_CAP_S = 540
_POLL_S = 30


def cluster_job_status(project_name: str,
                       compute_env_name: str,
                       job_id: str,
                       *,
                       run_dir: str = "",
                       wait_s: int = 0,
                       access_path: Optional[str] = None,
                       timeout: int = 60) -> dict:
    """Look up SLURM state for `job_id` on `compute_env_name`.

    `run_dir` names a rendered pipeline's launch directory: the job is then the
    MANAGER (Nextflow submitting one SLURM job per stage and sample, doing none of
    the work), and the answer gains `pipeline` — every task from the run's own
    `runs/<stamp>/trace.txt` with its status, exit code, runtime, peak memory and
    SLURM job id, plus every task submitted and not finished yet with the
    scheduler's state for it (PENDING and why, RUNNING where and for how long),
    a count per status and per stage, and a verdict over the tasks. A run of more
    than TASKS_LISTED tasks lists that many (`_listed`); the counts and the verdict
    are over all of them. The manager's own row is
    never reported as the work. A task that failed carries `log_end`, the end of
    its own `.command.log` (the first few do): what it printed, and the scheduler's
    line when it killed the task for memory; `scheduler_state` when the scheduler's
    state for its job says more than the task could (OUT_OF_MEMORY, CANCELLED,
    NODE_FAIL); and `exit_means` when its exit status is the time limit's. The run
    goes on without it, so the verdict is `failed`
    once the run is over. When Nextflow reported an error that stopped the run,
    `nextflow_error` is its report, from the manager's log (`error_report`).

    `wait_s` blocks up to that many seconds (capped at 540, under the stream
    watchdog) until something changes: a job's state, or a task starting or
    finishing; it returns at once when the job is over. So one call replaces a
    poll loop; the answer then says `waited_s`.

    Pure-read: each look runs, in a login shell, `sacct -j <id> -P --noheader -X -o
    <fields>` over ssh, and for a pipeline one more hop for its records and
    one sacct call for its tasks in flight and those that failed; returns a list of row-dicts (one
    per job, plus one per array-task for array jobs).

    Authorization: project must have a `compute_env_access` entry for
    `compute_env_name`; SLURM's own ACL keeps visibility scoped to the
    user's own jobs. A `run_dir` must be a path the project may `download`.

    Returns:
      {
        "compute_env": "<env_name>",
        "job_id":      "<requested_id>",
        "jobs":        [{job_id, state, elapsed, exit_code, nodelist,
                          reason, start, end, verdict, verdict_reason}, ...],
        "captured_at": "<iso utc>",
        "pipeline":    {...},            # with run_dir
        "waited_s":    <int>,            # with wait_s
      }
    Returns {"error": "...", "hint": "..."} on any failure.
    Returns `jobs=[]` when sacct doesn't recognize the id — caller
    distinguishes "not yet in slurmdbd" from "never existed" with a
    short retry (sacct catches up within seconds of submission).
    """
    try:
        norm_id = _validate_job_id(job_id)

        access = compute_access.load_access(
            Path(access_path) if access_path else None)
        project = compute_access.get_project(project_name, access)
        env = compute_access.get_compute_env(compute_env_name, access)

        has_access = any(
            isinstance(b, dict) and b.get("compute_env") == compute_env_name
            for b in (project.get("compute_env_access") or []))
        if not has_access:
            return refused("cluster.no_env_access", error=
                f"PermissionDenied: project {project_name!r} has no "
                f"compute_env_access entry for compute_env "
                f"{compute_env_name!r}")

        env_type = env.get("type")
        if env_type != "ssh":
            return refused("cluster.not_ssh_env", error=
                f"cluster_job_status only supports ssh compute envs; "
                f"got type={env_type!r} on env {compute_env_name!r}")
        if run_dir and not _ABS_SAFE_PATH_RE.fullmatch(run_dir):
            return refused("cluster.unsafe_run_dir", error=
                f"run_dir {run_dir!r} is not an absolute safe path (refused before ssh)")
        if run_dir:
            # reading a run's log and trace back is a download from that directory
            from agent.skills import transfer
            transfer._validate_remote_abs_path(run_dir)
            transfer._classify_zone_and_authorize(project=project, env=env, remote_abs_path=run_dir,
                                                  primitive_name="download")

        started = time.monotonic()
        out = _observe(env, compute_env_name, norm_id, run_dir, timeout=timeout)
        look_s = time.monotonic() - started
        mark = _progress(out)
        deadline = started + min(max(int(wait_s or 0), 0), _WAIT_CAP_S)
        # The next look starts only if one as long as the last still ends by the deadline,
        # and each of its ssh hops is held to the time left, so a look that hangs ends by
        # the deadline too. A hop the deadline cuts short leaves the last answer standing,
        # as does a later look's own sacct row timing out; the run's records or its tasks
        # in flight running out their own timeout are reported in the answer.
        while ("error" not in out and not _settled(out) and _progress(out) == mark
               and time.monotonic() + _POLL_S + look_s <= deadline):
            time.sleep(_POLL_S)
            looked = time.monotonic()
            try:
                out = _observe(env, compute_env_name, norm_id, run_dir, timeout=timeout, deadline=deadline)
            except subprocess.TimeoutExpired:
                break
            look_s = time.monotonic() - looked
        if wait_s and "error" not in out:
            out["waited_s"] = round(time.monotonic() - started)
        if isinstance(out.get("pipeline"), dict):
            out["pipeline"] = _listed(out["pipeline"])      # the wait above watched every task
        return out

    except (ValueError, compute_access.PermissionDenied,
            compute_access.ConfigError, FileNotFoundError, KeyError) as e:
        return refused("cluster.status_bad_arg", error=f"{type(e).__name__}: {e}")
    except subprocess.TimeoutExpired:
        # only a first look's own sacct row reaches here, and it had its whole timeout
        return broke("cluster.status_timeout", error=f"sacct timed out after {timeout}s")


def _hop_s(timeout: int, deadline: Optional[float]) -> int:
    """One ssh hop's timeout: the call's own, held to the time left before a wait's
    deadline when there is one. A hop held to less than its own `timeout` that
    times out was cut short by the wait, not by the cluster: it raises, and the
    wait keeps its last answer, setting aside what this look had read so far."""
    if deadline is None:
        return timeout
    return max(1, min(timeout, int(deadline - time.monotonic())))


def _observe(env: dict, compute_env_name: str, job_id: str, run_dir: str, *,
             timeout: int, deadline: Optional[float] = None) -> dict:
    """One look: the job's sacct rows, each with its verdict, and the pipeline
    run when `run_dir` is given."""
    res = subprocess.run(_ssh_argv(env, _build_sacct_cmd(job_id)),
                         capture_output=True, text=True, timeout=_hop_s(timeout, deadline))
    if res.returncode != 0:
        hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
        return broke("cluster.status_ssh_failed", error=
            f"ssh invocation failed (rc={res.returncode}): "
            f"{(res.stderr or '').strip()[:500]}",
            **({"hint": hint} if hint else {}))

    jobs = _parse_sacct_output(res.stdout)
    # Each row STATES its verdict. This is the only window a PRODUCTION run
    # has — submission is submit-and-document, so nobody polls on the
    # caller's behalf and nobody classifies for them. Handing back a raw
    # `TIMEOUT | 0:0` row invites the wrong reading — rc is zero, so the job
    # must be fine. Additive (the raw columns are untouched), so consumers
    # of the raw shape are unaffected.
    for row in jobs:
        verdict, why = classify_sacct_row(row)
        row["verdict"] = verdict
        row["verdict_reason"] = why
    out = {
        "compute_env": compute_env_name,
        "job_id":      job_id,
        "jobs":        jobs,
        "captured_at": datetime.now(timezone.utc).isoformat(),
    }
    if run_dir:
        out["pipeline"] = _read_pipeline_run(env, run_dir, job_id, jobs, timeout=timeout, deadline=deadline)
    return out


def _over(rows: list[dict]) -> bool:
    """There are rows, and none is still running."""
    return bool(rows) and all(r.get("verdict") != RUNNING for r in rows)


def _settled(status: dict) -> bool:
    """Nothing more will change: every job row is over (a pipeline's manager has
    written its records by the time its job ends)."""
    return _over(status.get("jobs") or [])


def _progress(status: dict) -> tuple:
    """What a wait watches for a change in: each job's state and each task's."""
    tasks = (status.get("pipeline") or {}).get("tasks") or []
    return (tuple((r.get("job_id"), r.get("state")) for r in status.get("jobs") or []),
            tuple((t.get("native_id"), t.get("status")) for t in tasks))


# ---------------------------------------------------------------------------
# A rendered pipeline's run, read from its own records
# ---------------------------------------------------------------------------
#
# The manager job prints `run records: runs/<stamp>/` to its SLURM log
# (`<pipeline>-<jobid>.out`: the launcher moves it under runs/<stamp>/ once the stamp
# exists; it is beside launcher.sh until then, and in a run of an older render) before any task starts,
# nextflow.config writes `runs/<stamp>/trace.txt` as tasks finish, and Nextflow's
# own log (`runs/<stamp>/nextflow.log`) names each task's SLURM job id the moment
# it submits it. One ssh hop reads all three; one sacct call then asks after the
# tasks submitted and not finished. Columns are the renderer's TRACE_FIELDS; the
# parse goes by the header so a reordered trace cannot mislabel a field, and by the
# task_id that opens every record, so a field Nextflow writes over several lines
# (`script`, in a trace from an older render) continues its record instead of
# becoming a blank task.

#: Trace statuses a run can leave a task in, in Nextflow's own vocabulary. A task a
#: resumed run reused is CACHED: done, as much as one it ran.
TASK_DONE, TASK_FAILED = frozenset({"COMPLETED", "CACHED"}), "FAILED"
#: Where Nextflow's report of an error starts in what a run printed, how much of the
#: report an answer carries, and how many bytes of a manager's log are read for it.
ERROR_MARK, ERROR_TEXT_CAP, _ERROR_BYTES = "ERROR ~", 4000, 65536
#: How many failed tasks' own logs one look reads, and how much of the end of each.
FAILED_LOGS, LOG_END_BYTES = 5, 2000
#: How many tasks one answer lists. A run has a task per stage and sample, so past
#: this the counts carry the answer and the list holds the tasks someone acts on.
TASKS_LISTED = 50
#: The exit status of a task stopped at its time limit, and what an answer says of it.
#: Nextflow's SLURM job header has the scheduler signal the job 30 seconds before the
#: limit (`--signal B:USR2@30`) and its wrapper ends the task on that signal (128 + 12),
#: so the job is over before the scheduler would kill it: the scheduler calls it FAILED,
#: never TIMEOUT, and the task's own log holds no word of it.
TIME_LIMIT_EXIT = "140"
TIME_LIMIT_MEANS = ("the task reached its time limit: exit 140 is how Nextflow ends a task the scheduler "
                    "signals 30 seconds before the limit, so the stage's `time:` was too short for it")


def _by_stage(tasks: list[dict]) -> dict[str, dict[str, int]]:
    """{stage: {status: how many of its tasks}}, the stages in the order their first
    task appears. Nextflow names a task `<PROCESS> (<tag>)`."""
    stages: dict[str, Counter] = {}
    for t in tasks:
        stages.setdefault(str(t.get("name", "")).split(" (", 1)[0], Counter())[t.get("status", "")] += 1
    return {name: dict(counts) for name, counts in stages.items()}


def _listed(pipeline: dict) -> dict:
    """A run's `pipeline` block as an answer carries it: every task of a run of up to
    TASKS_LISTED, else that many (the failed first, then those not finished, then the
    finished, those this launch ran before those it reused, each kept in the run's own
    order) and `tasks_listed` saying so. A relaunch reuses nearly every task: the few it
    ran are the sample that was put right.
    `task_summary` and `stage_summary` count every task either way."""
    tasks = pipeline.get("tasks")
    if not isinstance(tasks, list) or len(tasks) <= TASKS_LISTED:
        return pipeline

    def rank(task: dict) -> int:
        status = task.get("status")
        return 0 if status == TASK_FAILED else 1 if status not in TASK_DONE else 3 if status == "CACHED" else 2
    trace = f"{pipeline['run_records']}/trace.txt" if pipeline.get("run_records") else "the run's trace.txt"
    return {**{k: v for k, v in pipeline.items() if k != "tasks"},
            "tasks_listed": (f"{TASKS_LISTED} of {len(tasks)} tasks: the failed first, then those not "
                             f"finished, then those that ran, then those reused from an earlier launch; "
                             f"every finished task is in {trace}"),
            "tasks": sorted(tasks, key=rank)[:TASKS_LISTED]}


#: The line Nextflow ends its report of an error with.
_REPORT_END_RE = re.compile(r"(?m)^[ \t]*-- Check '[^'\n]*' file for details[ \t]*$")


def error_report(text: str) -> str:
    """Nextflow's own report of an error, out of what a run printed: from the line that
    marks it to the line that ends it (to the end of the text when that line is not
    there), "" when the run reported none. It reports what stops a run: a file the
    samplesheet names that is not there, a param with no value, a job the scheduler
    refused. A task that fails stops no run of a rendered pipeline, and Nextflow gives
    it one line; what it printed is in its own log (`log_end`). While what is running
    finishes, Nextflow prints the report again with every update of its progress: a
    report is carried once, and the progress between two of them not at all.
    A report longer than ERROR_TEXT_CAP is cut in the middle, and says so: its start
    names what failed, and the reason is at the end."""
    at = text.find(ERROR_MARK)
    if at < 0:
        return ""
    reports: list[str] = []
    for block in text[at:].split(ERROR_MARK)[1:]:
        end = _REPORT_END_RE.search(block)
        report = (ERROR_MARK + (block[:end.end()] if end else block)).strip()
        if report not in reports:
            reports.append(report)
    said = "\n\n".join(reports)
    if len(said) <= ERROR_TEXT_CAP:
        return said
    head = ERROR_TEXT_CAP * 3 // 8
    return (f"{said[:head]}\n[... {len(said) - ERROR_TEXT_CAP} characters left out ...]\n"
            f"{said[head - ERROR_TEXT_CAP:]}")


def _build_pipeline_run_cmd(run_dir: str, job_id: str) -> str:
    q = shlex.quote
    script = (_SEEN_FN + f'out=$(ls -1 {q(run_dir)}/runs/*/*-{job_id}.out 2>/dev/null | head -n 1); '
              f'if [ -z "$out" ]; then out=$(ls -1 {q(run_dir)}/*-{job_id}.out 2>/dev/null | head -n 1); fi; '
              f'if [ -z "$out" ]; then echo NOOUT; exit 0; fi; '
              f'echo "OUT=$out"; '
              # the stamp from the last line main.nf opens with `run records:` (a requeued
              # manager appends its next run to the same log); a task's command echoed
              # into the log may name other runs/ paths, never at the start of that line
              f"stamp=$(sed -n 's|^run records: \\(runs/[0-9_][0-9_]*\\).*|\\1|p' \"$out\" | tail -n 1); "
              f'echo "STAMP=$stamp"; '
              # `echo` ends a trace whose last line is still being written
              f'if [ -n "$stamp" ] && seen {q(run_dir)}/"$stamp"/trace.txt; then '
              f'echo TRACE_BEGIN; cat {q(run_dir)}/"$stamp"/trace.txt; echo; echo TRACE_END; fi; '
              f'if [ -n "$stamp" ] && seen {q(run_dir)}/"$stamp"/nextflow.log; then '
              f'echo SUBMITTED_BEGIN; grep -o "submitted process .* > jobId: [0-9]*; workDir: [^ ]*" '
              f'{q(run_dir)}/"$stamp"/nextflow.log; echo SUBMITTED_END; fi; '
              # the manager's log from the line Nextflow marks an error on, for the run read
              # above: the last one the log opens. LC_ALL=C: what follows quotes a task's
              # own output, not always text, and awk stops at such a byte under some locales
              f"echo ERROR_BEGIN; LC_ALL=C awk '/^run records: /{{e=\"\"; p=0}} /{ERROR_MARK}/{{p=1}} "
              f"p{{e = e $0 \"\\n\"}} END{{printf \"%s\", e}}' \"$out\" "
              f"| head -c {_ERROR_BYTES}; echo; echo ERROR_END; "
              # the end of each failed task's own log, for the first few: what the task printed
              # and the scheduler's line when it killed the task for memory are there, and
              # Nextflow's log gives a task it set aside one line. The trace's header names the
              # two columns, and a log is put on a task only by the work directory it names
              f"if [ -n \"$stamp\" ]; then awk -F '\\t' 'NR==1{{for(i=1;i<=NF;i++){{if($i==\"status\")s=i; "
              f"if($i==\"workdir\")w=i}}; next}} s && w && $s==\"{TASK_FAILED}\""
              f"{{print $w}}' {q(run_dir)}/\"$stamp\"/trace.txt 2>/dev/null | head -n {FAILED_LOGS} "
              f"| while IFS= read -r wd; do echo \"LOG_BEGIN $wd\"; "
              f"tail -c {LOG_END_BYTES} \"$wd/.command.log\" 2>/dev/null; echo; echo LOG_END; done; fi; "
              # the end of the manager job's own .err, which SLURM writes beside its .out: what a
              # manager that never reached Nextflow said (a module that is not there) is only there
              f"echo MANAGER_ERR_BEGIN; tail -c {LOG_END_BYTES} \"${{out%.out}}.err\" 2>/dev/null; echo; "
              f"echo MANAGER_ERR_END; "
              f"exit 0")
    return _login_shell(script)


#: A task Nextflow handed to SLURM, as its log says so.
_SUBMITTED_RE = re.compile(
    r"submitted process (?P<name>.+) > jobId: (?P<native_id>\d+); workDir: (?P<workdir>\S+)")


def _in_flight(env: dict, submitted: list[str], finished: set, failed: list[str], *,
               timeout: int, deadline: Optional[float] = None) -> tuple[list[dict], dict[str, str], str]:
    """The tasks submitted and not in the trace yet (it lists a task once it
    finishes), the scheduler's state for each job in `failed` (the job ids of tasks
    the trace calls failed: the scheduler names a death the task could not report),
    and why the scheduler could not be asked, if it could not: one sacct call for
    both. A task in flight is PENDING (with why) or RUNNING (where, how long) as the
    scheduler says; otherwise SUBMITTED, Nextflow's word for a task it has handed
    over and not yet collected, with the scheduler's own state beside it when it has
    one (a job it reports over, before Nextflow has checked the task's outputs, or
    one it killed outright: Nextflow waits some minutes for an exit status first)."""
    live = {m["native_id"]: m.groupdict() for m in map(_SUBMITTED_RE.search, submitted)
            if m and m["native_id"] not in finished}
    asked = [*live, *(jid for jid in failed if jid not in live)]
    if not asked:
        return [], {}, ""
    rows: dict = {}
    unread = ""
    hop = _hop_s(timeout, deadline)
    try:
        res = subprocess.run(_ssh_argv(env, _build_sacct_cmd(",".join(asked))),
                             capture_output=True, text=True, timeout=hop)
        if res.returncode == 0:
            rows = {r["job_id"]: r for r in _parse_sacct_output(res.stdout)}
        else:
            unread = f"sacct for the run's tasks failed (rc={res.returncode}): {(res.stderr or '').strip()[:200]}"
    except subprocess.TimeoutExpired:
        if hop < timeout:
            raise
        unread = f"sacct for the run's tasks timed out after {timeout}s"
    states = {jid: normalize_state(rows[jid].get("state")) for jid in failed if jid in rows}
    tasks = []
    for jid, task in live.items():
        row = rows.get(jid, {})
        state = normalize_state(row.get("state"))
        view = {"name": task["name"], "native_id": jid,
                "status": state if state in ("PENDING", "RUNNING") else "SUBMITTED",
                "workdir": task["workdir"]}
        if state and state != view["status"]:
            view["scheduler_state"] = state
        if row.get("elapsed"):
            view["elapsed"] = row["elapsed"]
        if state == "RUNNING" and row.get("nodelist"):
            view["node"] = row["nodelist"]
        if state == "PENDING" and row.get("reason"):
            view["reason"] = row["reason"]
        tasks.append(view)
    return tasks, states, unread


_TRACE_RECORD_RE = re.compile(r"^\d+\t")      # a record opens with its task_id


def _parse_trace(text: str) -> list[dict]:
    """Nextflow's tab-separated trace, by its header line. When task_id is the first
    column (the rendered config's), a record is the line that opens with a task_id and
    a line that does not continues the record before it (a field written over several
    lines), in its last column; under any other first column each line is a record."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return []
    header = lines[0].split("\t")
    by_task_id = header[0] == "task_id"           # else every line is a record of its own
    records: list[str] = []
    for ln in lines[1:]:
        if not by_task_id or _TRACE_RECORD_RE.match(ln):
            records.append(ln)
        elif records:
            records[-1] += "\n" + ln.strip()
    rows = []
    for ln in records:
        cells = [c.strip() for c in ln.split("\t")]
        rows.append({header[i]: (cells[i] if i < len(cells) else "") for i in range(len(header))})
    return rows


def _task_view(row: dict, log_ends: Mapping[str, str], states: Optional[Mapping[str, str]] = None) -> dict:
    """One task as the caller reads it: the work, never the manager. The work
    directory rides along only for a task that did not complete — that is where
    `.command.log` and `.command.err` are — and, for a failed task, what says why
    beyond its exit status: `scheduler_state`, the scheduler's state for its job
    (`states`, by job id) when that is not the task's own status (a death the task
    could not report: OUT_OF_MEMORY, CANCELLED, NODE_FAIL); `exit_means` for the
    exit status that is the time limit's; and `log_end`, the end of that
    `.command.log`, when it was read."""
    view = {k: row.get(k, "") for k in ("name", "native_id", "status", "exit", "realtime", "peak_rss")}
    if row.get("status") not in TASK_DONE:
        view["workdir"] = row.get("workdir", "")
        state = (states or {}).get(view["native_id"], "")
        if state and state != view["status"]:
            view["scheduler_state"] = state
        if view["status"] == TASK_FAILED and view["exit"] == TIME_LIMIT_EXIT:
            view["exit_means"] = TIME_LIMIT_MEANS
        if view["workdir"] in log_ends:
            view["log_end"] = log_ends[view["workdir"]]
    return view


def _log_ends(lines: list[str]) -> dict[str, str]:
    """{work directory: the end of that task's own log}, from the remote script's
    `LOG_BEGIN <work directory>` … `LOG_END` blocks; a log that holds nothing is left out."""
    ends: dict[str, str] = {}
    wd: Optional[str] = None
    held: list[str] = []
    for ln in lines:
        if ln.startswith("LOG_BEGIN "):
            wd, held = ln[len("LOG_BEGIN "):], []
        elif ln == "LOG_END" and wd is not None:
            if "\n".join(held).strip():
                ends[wd] = "\n".join(held).strip()
            wd = None
        elif wd is not None:
            held.append(ln)
    return ends


def _pipeline_verdict(tasks: list[dict], manager_rows: list[dict]) -> str:
    """succeeded | failed | running | not_started | unobserved — over the TASKS, with
    the manager consulted to tell a finished run from one still submitting, a manager
    that died (it can no longer submit what is left) from one that finished, and a
    queued manager from one at work. `unobserved`: the manager ended and no task of
    it is on record in the run directory, so nothing says what the run did; or the
    scheduler holds no row for the manager and no task is in flight, so nothing says
    whether the run is over. A run goes on after a task fails (the rendered config sets
    the task aside and runs every other sample to the end), so a failed task makes the
    run `failed` once the run is over and `running` until then: `task_summary` counts
    the failed ones meanwhile."""
    statuses = [t.get("status") for t in tasks]
    failed = any(s == TASK_FAILED for s in statuses)
    if not manager_rows:
        if any(s not in TASK_DONE and s != TASK_FAILED for s in statuses):
            return "running"
        return "failed" if failed else "unobserved"
    manager_over = _over(manager_rows)
    if manager_over and (failed or any(r.get("verdict") == DIED for r in manager_rows)):
        return "failed"
    if tasks and all(s in TASK_DONE for s in statuses) and manager_over:
        return "succeeded"
    if manager_over:
        return "running" if tasks else "unobserved"
    queued = all(str(r.get("state", "")).startswith("PENDING") for r in manager_rows)
    return "not_started" if queued and not tasks else "running"


def _block(lines: list[str], tag: str) -> list[str]:
    """The lines the remote script printed between `<tag>_BEGIN` and `<tag>_END`."""
    if f"{tag}_BEGIN" in lines and f"{tag}_END" in lines:
        return lines[lines.index(f"{tag}_BEGIN") + 1:lines.index(f"{tag}_END")]
    return []


def _read_pipeline_run(env: dict, run_dir: str, job_id: str, manager_rows: list[dict], *,
                       timeout: int, deadline: Optional[float] = None) -> dict:
    """What the run's own records say. An unreadable run directory is reported as
    such beside the manager's SLURM row; only a hop a wait's deadline cut short
    raises (`_hop_s`)."""
    argv = _ssh_argv(env, _build_pipeline_run_cmd(run_dir, job_id))
    hop = _hop_s(timeout, deadline)
    try:
        # a task's own output is in what this hop reads, and is not always text
        res = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=hop)
    except subprocess.TimeoutExpired:
        if hop < timeout:
            raise
        return broke("cluster.run_records_timeout", run_dir=run_dir,
                     error=f"reading the run records timed out after {timeout}s")
    if res.returncode != 0:
        hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
        return broke("cluster.run_records_ssh_failed", run_dir=run_dir,
                     error=f"could not read the run records (rc={res.returncode}): "
                           f"{(res.stderr or '').strip()[:300]}",
                     **({"hint": hint} if hint else {}))
    lines = (res.stdout or "").splitlines()
    if "NOOUT" in lines:
        verdict = _pipeline_verdict([], manager_rows)
        note = {
            "not_started": "the job has not started",
            "running": "the manager job is running; its log is not visible here yet",
            "failed": "the manager job ended without writing it: it died before Nextflow started, "
                      "or run_dir is not the directory it was launched in",
        }.get(verdict, "the manager job ended and left no log here: check that run_dir is "
                       "the directory it was launched in" if manager_rows else
                       "the scheduler holds no record of the job either: check the job id and run_dir")
        return {"run_dir": run_dir, "verdict": verdict, "tasks": [], "task_summary": {}, "stage_summary": {},
                "note": f"no manager log (<pipeline>-{job_id}.out) under {run_dir}/runs/ or beside its "
                        f"launcher.sh: {note}"}
    stamp = next((ln.split("=", 1)[1] for ln in lines if ln.startswith("STAMP=")), "")
    out_log = next((ln.split("=", 1)[1] for ln in lines if ln.startswith("OUT=")), "")
    trace_rows = _parse_trace("\n".join(_block(lines, "TRACE")))
    # the failed tasks an answer can list; a task that was never submitted has no job id
    failed = [r["native_id"] for r in trace_rows if r.get("status") == TASK_FAILED
              and _JOB_ID_RE.fullmatch(r.get("native_id") or "")][:TASKS_LISTED]
    in_flight, states, unread = _in_flight(env, _block(lines, "SUBMITTED"),
                                           {r.get("native_id") for r in trace_rows}, failed,
                                           timeout=timeout, deadline=deadline)
    ends = _log_ends(lines)
    tasks = [_task_view(r, ends, states) for r in trace_rows] + in_flight
    summary = dict(Counter(t.get("status", "") for t in tasks))
    said = error_report("\n".join(_block(lines, "ERROR")))
    # A manager that died with no failed task and no report from Nextflow has said why
    # nowhere but in its own .err (it never reached Nextflow, or Nextflow itself was
    # killed). Any other run's .err holds only notices, and is left out.
    manager_err = "\n".join(_block(lines, "MANAGER_ERR")).strip()
    unexplained = (any(r.get("verdict") == DIED for r in manager_rows) and not said
                   and TASK_FAILED not in summary)
    # the verdict and the summary lead: the task list is as long as the run
    return {"run_dir": run_dir, "verdict": _pipeline_verdict(tasks, manager_rows),
            "task_summary": summary, "stage_summary": _by_stage(tasks), "manager_log": out_log, "stamp": stamp,
            "run_records": f"{run_dir}/{stamp}" if stamp else None,
            **({"scheduler_unread": unread} if unread else {}),
            **({"nextflow_error": said} if said else {}),
            **({"manager_err_end": manager_err} if unexplained and manager_err else {}), "tasks": tasks}


# ---------------------------------------------------------------------------
# jobs_in_dir — which of the user's jobs the scheduler still holds in a directory
# ---------------------------------------------------------------------------

def jobs_in_dir_sh(d: str) -> str:
    """Shell that prints `LIVE=<job id> <state>` for each job of this user the
    scheduler still holds that runs in `d` or under it, by the path as given or as
    resolved (a link); a scheduler that cannot answer prints SQUEUE_FAILED and up to
    three SQUEUE_ERR lines, never nothing."""
    q = shlex.quote
    return (f"p=$(cd {q(d)} 2>/dev/null && pwd -P); "
            f"held=$(squeue -h -u \"$USER\" -o '%i %T %Z' 2>&1) || {{ echo SQUEUE_FAILED; "
            f"printf '%s\\n' \"$held\" | tail -n 3 | sed 's/^/SQUEUE_ERR /'; held=; }}; "
            f"printf '%s\\n' \"$held\" | awk -v d={q(d)} -v p=\"$p\" "
            f"'$3 == d || index($3, d \"/\") == 1 || (p != \"\" && ($3 == p || index($3, p \"/\") == 1)) "
            f"{{print \"LIVE=\" $1 \" \" $2}}'")


def jobs_in_dir(lines: list[str]) -> tuple[list[str], Optional[str]]:
    """What `jobs_in_dir_sh` printed: (the live jobs as `<id> <state>`, None), or
    ([], what squeue said) when the scheduler could not answer."""
    if "SQUEUE_FAILED" in lines:
        said = " | ".join(ln[len("SQUEUE_ERR "):] for ln in lines if ln.startswith("SQUEUE_ERR "))
        return [], said or "no message"
    return [ln[len("LIVE="):] for ln in lines if ln.startswith("LIVE=")], None


# ---------------------------------------------------------------------------
# remote_paths_exist — the paths a launch names, checked at the cluster
# ---------------------------------------------------------------------------
#
# A path that is not on the cluster fails deep inside the Nextflow run, an opaque
# and wasted SLURM submission. One ssh batch before sbatch names the missing
# path instead. Nothing is staged here: where data may go is the user's to say.

# An absolute path made only of filesystem-safe chars. Anything else is
# refused BEFORE it reaches the shell — no metacharacter can ride in.
_ABS_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9_./+\-]{1,4096}$")


#: The bytes of checks one ssh hop carries. The whole remote script is ONE argument of
#: a Linux command line, which holds 128 KiB: a samplesheet of a few hundred long
#: paths does not fit one hop, and a count of paths says nothing of their length.
_CHECK_HOP_BYTES = 96_000


def _check_hops(checks: list[str]) -> Iterator[list[str]]:
    """`checks`, in order, in runs that each fit one hop joined by `; `."""
    hop: list[str] = []
    size = 0
    for check in checks:
        if hop and size + len(check) + 2 > _CHECK_HOP_BYTES:
            yield hop
            hop, size = [], 0
        hop.append(check)
        size += len(check) + 2
    if hop:
        yield hop


def remote_paths_exist(env: dict, paths: list[str], *,
                       timeout: int = 120) -> dict:
    """Check that every path in `paths` EXISTS on `env`, in as few ssh hops as the
    checks fit (`_CHECK_HOP_BYTES` each); `timeout` is one hop's.

    Returns {ok: True, checked: [...]} when all present; {error, missing_paths?}
    otherwise. Paths must be absolute + safe-token (validated before any ssh).
    Empty list ⇒ {ok: True} (nothing to check)."""
    clean = [str(p) for p in (paths or []) if p]
    if not clean:
        return {"ok": True, "checked": []}
    bad = [p for p in clean if not _ABS_SAFE_PATH_RE.fullmatch(p)]
    if bad:
        return refused("cluster.unsafe_input_path", error=
            f"input path(s) are not absolute safe paths (refused before ssh): "
            f"{bad[:5]}")
    missing: list[str] = []
    for hop in _check_hops([f'seen {shlex.quote(p)} || echo MISSING:{shlex.quote(p)}' for p in clean]):
        argv = _ssh_argv(env, _login_shell(_SEEN_FN + "; ".join(hop)))
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return broke("cluster.input_check_timeout", error=
                f"remote input existence check timed out after {e.timeout}s")
        if res.returncode != 0:
            hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
            return broke("cluster.input_check_ssh_failed", error=
                f"remote input check ssh failed (rc={res.returncode}): "
                f"{(res.stderr or '').strip()[:300]}",
                **({"hint": hint} if hint else {}))
        missing += [ln.split("MISSING:", 1)[1]
                    for ln in (res.stdout or "").splitlines()
                    if ln.startswith("MISSING:")]
    if missing:
        return refused("cluster.inputs_missing", error=
            f"{len(missing)} declared input(s) do not exist on the cluster: "
            f"{missing[:5]}. A launch stages no input data: upload them (or "
            f"point at data already on the cluster) before calling.",
            missing_paths=missing)
    return {"ok": True, "checked": clean}
