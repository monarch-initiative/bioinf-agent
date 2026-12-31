"""pipeline_proof — a pipeline is proven by running it.

The directory the user plugs in is the artifact that has to work. So a build ends with
ONE run of it: the files as generated, written into a fresh directory under the scratch
zone and run over the description's rows (`samples.csv` and `params.yaml` as written),
in one of two places.

  on this machine   `run_proof`: the runtime env's Nextflow, `-profile local`, docker,
                    the stages' own images.
  on the cluster    `run_cluster_proof`: the same directory is copied into the project's
                    part of the agent's scratch on the compute env the pipeline was
                    built for and launched the way a production run is
                    (`run_production_pipeline`: the images and every path checked there
                    first, then `sbatch launcher.sh`, which is `-profile slurm`, each
                    stage in its staged .sif, one SLURM job per task). The build waits
                    for the manager job, cancels it at the proof's time limit, and pulls
                    the run's records back.

Either run leaves its records beside it (`runs/<stamp>/`: trace.txt, report.html,
timeline.html, nextflow.log); a build that keeps the pipeline moves them into the
pipeline directory (`keep_run_records`).

The verdict is read off three things: how Nextflow ended (its exit status here, the
manager job's state on the cluster); its trace — every expected task completed with
exit 0; and the published results — every output the description lists under `results`
is there for every row and holds something. Each result is recorded with its size and,
on this machine, its sha256 (`PipelineRecord.proof.results`); nothing is hashed on a
cluster's login node. A later run of the same rows can be compared with it.

What stops a proof before it starts is said as a refusal. Here: no local Nextflow
runtime, a stage image absent from the daemon, an input the description names missing
from this machine. On the cluster: whatever the launch refuses, in the launch's own
words (an image not staged, a path that is not there). Nothing is written under the
pipelines zone until a proof has passed; a failed run stays where it ran. A task that
fails stops only its own sample, so one run names every task that failed: what each
printed is in its own log (`failed_task_logs`), and `nextflow_error` is what Nextflow
said when the failure is the workflow's, or a task never started (a job the scheduler
refused), which ends the run.
"""
from __future__ import annotations

import csv
import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from agent.models.core_data import SLOT_RE, anchor_for_path
from agent.skills import compute_access, workspace
from agent.skills.outcomes import refused
from agent.skills.pipeline_record import PipelineProof, PipelineRecord, ProofResult, ProofTask
from agent.skills.pipeline_render_nextflow import OUTDIR_PARAM, RUN_HPC

#: How long a proof may run before it is killed and recorded as timed out.
PROOF_TIMEOUT_S_DEFAULT = 7200
#: The columns of `trace.txt` the proof reads (nextflow.config's TRACE_FIELDS writes them).
_TASK_FIELDS = ("name", "status", "exit", "realtime", "peak_rss", "container")
#: How many entries of a cluster proof's results directory one listing reads; a
#: directory holding more is not checked.
_RESULTS_LISTING_CAP = 20000
#: How many times a finished cluster proof's records are asked for, and the pause between.
_READ_TRIES, _READ_PAUSE_S = 3, 20
#: A pause between two looks at a manager job whose state did not have to be waited for.
_LOOK_PAUSE_S = 5
#: A run's record directory, as the manager's log names it.
_RUN_REL_RE = re.compile(r"^runs/[0-9_]{1,40}$")

#: What a results directory holds, as a proof reads it: {path under it: (file | dir, bytes)}.
Listing = Mapping[str, tuple[str, int]]


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def check_preconditions(record: PipelineRecord) -> Optional[dict]:
    """What would stop a proof on this machine, said before it starts: the runtime, every
    stage's image in the local daemon, and every input the description names on this
    machine. Returns the refusal (an outcome payload with its code and remedy) or None."""
    from agent.skills import run_production as rp
    rt = record.local_runtime
    if rt is None or not Path(rt.activate).is_file():
        return refused("pipeline.proof_no_runtime", success=False,
                       error="this machine has no local Nextflow runtime to prove the pipeline with",
                       remedy="./scripts/setup.sh builds the runtime env (nextflow with its own Java); then build again")
    if rt.nextflow is None or not Path(rt.nextflow).is_file():
        return refused("pipeline.proof_no_runtime", success=False,
                       error=f"the runtime env carries no nextflow binary beside {rt.activate}",
                       remedy="./scripts/setup.sh installs it; then build again")
    missing = [im["image"] for im in rp._stage_images(record)
               if not im["image"] or not rp._docker_image_present(im["image"])]
    if missing:
        return refused("pipeline.proof_image_missing", success=False,
                       error=f"{len(missing)} image(s) the stages run in are not in the local Docker daemon: {missing}",
                       missing_images=missing,
                       remedy="`docker pull <image>` for one named by a registry digest, `docker load -i "
                              "<workspace>/environments/<env>/<env>.tar` for one built here, or freeze the env "
                              "again; then build again: the proof runs the stages in these images")
    effective = {p.name.lower(): str(p.default) for p in record.params if p.kind == "shared" and p.default}
    try:
        shared, prefixes, files = rp._bound_paths(record, effective, record.samplesheet.rows)
        rp._check_paths_local(sorted((set(shared.values()) - set(prefixes)) | set(files)), prefixes)
    except rp._Refusal as r:
        res = dict(r.result)
        return refused("pipeline.proof_inputs_missing", success=False,
                       error=res.get("error", "an input the description names is not on this machine"),
                       missing_inputs=res.get("missing_inputs", []),
                       remedy="the proof runs over the description's own rows and params: give paths that exist "
                              "here (a prefix names a family of files, <prefix>*; a `with` file sits beside its file)")
    return None


def _expected_tasks(record: PipelineRecord) -> int:
    rows = len(record.samplesheet.rows)
    return sum(rows if s.scope == "per_sample" else 1 for s in record.stages)


def read_trace(path: Path) -> list[ProofTask]:
    """The tasks of a run, from Nextflow's tab-separated trace."""
    if not path.is_file():
        return []
    out: list[ProofTask] = []
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            out.append(ProofTask(**{f: str(row.get(f) or "") for f in _TASK_FIELDS}))
    return out


def _unclean(tasks: list[ProofTask]) -> str:
    """The tasks that did not complete with exit 0, named (the first five)."""
    bad = [t for t in tasks if t.status != "COMPLETED" or t.exit != "0"]
    return ", ".join(f"{t.name} ({t.status}, exit {t.exit})" for t in bad[:5])


def _verdict(rc: Optional[int], tasks: list[ProofTask], expected: int, timed_out: bool) -> tuple[str, str]:
    if timed_out:
        return "timed_out", f"Nextflow was still running at the proof's time limit; {len(tasks)} of {expected} task(s) had a trace line"
    bad = [t for t in tasks if t.status != "COMPLETED" or t.exit != "0"]
    names = _unclean(tasks)
    if rc != 0:
        return "failed", (f"Nextflow exited {rc}" + (f"; failed task(s): {names}" if names else
                          "; no task failed, so the failure is in the workflow itself (read nextflow.log)"))
    if bad:
        return "failed", f"Nextflow exited 0 but {len(bad)} task(s) did not complete cleanly: {names}"
    if len(tasks) != expected:
        return "failed", (f"the run finished with {len(tasks)} task(s); {expected} expected (one per per-sample "
                          f"stage and sample, one per cohort stage)")
    return "passed", f"every one of the {expected} task(s) completed with exit 0"


def _with_results(reason: str, results: list[ProofResult], problems: list[str]) -> tuple[str, str]:
    """The verdict of a run whose every task completed, once its published results are read."""
    if problems:
        return "failed", (f"every task completed with exit 0, but {len(problems)} published result(s) are missing or "
                          f"empty: " + "; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" if len(problems) > 6 else ""))
    return "passed", reason + f", and each of the {len(results)} published result(s) is there and holds something"


def _bound_name(record: PipelineRecord, artifact: str, row: Optional[dict]) -> str:
    """An artifact's name for one row: the row's cells and the shared values put in."""
    columns = {c.placeholder: c.name for c in record.samplesheet.columns}

    def sub(m) -> str:
        ph = m.group(1)
        if row is not None and ph in columns:
            return str(row.get(columns[ph], ""))
        try:
            return str(record.param(ph).default or "")
        except KeyError:
            return m.group(0)
    return SLOT_RE.sub(sub, artifact)


def _hits(listing: Listing, where: str) -> list[str]:
    """The listing's entries at `where`; `*` and `?` match within one name."""
    if not any(c in where for c in "*?"):
        return [where] if where in listing else []
    want = where.split("/")
    return sorted(rel for rel in listing
                  if len(rel.split("/")) == len(want)
                  and all(fnmatch.fnmatchcase(part, pat) for part, pat in zip(rel.split("/"), want)))


def results_in(record: PipelineRecord, listing: Listing,
               sha_of: Optional[Callable[[str], Optional[str]]] = None) -> tuple[list[ProofResult], list[str]]:
    """What a run published, read off a listing of its results directory: for every
    output the description publishes, the entries found, and a line for every one that
    is missing or holds nothing. A per-sample stage publishes under `<sample>/`, a
    cohort stage flat. A directory's size is that of the files under it; `sha_of(path)`
    gives a file's sha256 where one is taken."""
    found: list[ProofResult] = []
    problems: list[str] = []
    out_dir = OUTDIR_PARAM[1]
    for stage in record.stages:
        rows = record.samplesheet.rows if stage.scope == "per_sample" else [None]
        for o in (o for o in stage.outputs if o.published):
            for row in rows:
                name = _bound_name(record, o.artifact, row)
                where = f"{row['sample']}/{name}" if row is not None else name
                hits = _hits(listing, where)
                if not hits:
                    problems.append(f"{stage.name}.{o.name}: nothing at {out_dir}/{where}")
                for hit in hits:
                    kind, size = listing[hit]
                    sha = None
                    if kind == "dir":
                        size = sum(n for rel, (k, n) in listing.items() if k == "file" and rel.startswith(hit + "/"))
                    elif sha_of is not None:
                        sha = sha_of(hit)
                    if size == 0:
                        problems.append(f"{stage.name}.{o.name}: {out_dir}/{hit} is empty")
                    found.append(ProofResult(path=hit, stage=stage.name, output=o.name, size_bytes=size, sha256=sha))
    return found, problems


def published_results(record: PipelineRecord, results_dir: Path) -> tuple[list[ProofResult], list[str]]:
    """What a run on this machine left under `results_dir` (`results_in`), every file
    with its sha256 under the one anchor rule (None above the hash cap)."""
    results_dir = Path(results_dir)
    listing: dict[str, tuple[str, int]] = {}
    for p in (sorted(results_dir.rglob("*")) if results_dir.is_dir() else []):
        if p.is_dir():
            listing[p.relative_to(results_dir).as_posix()] = ("dir", 0)
        elif p.is_file():
            listing[p.relative_to(results_dir).as_posix()] = ("file", p.stat().st_size)

    def sha_of(rel: str) -> Optional[str]:
        anchor = anchor_for_path(results_dir / rel)
        return anchor.sha256 if anchor else None
    return results_in(record, listing, sha_of)


def new_proof_dir(name: str) -> tuple[str, Path]:
    """A fresh directory under the scratch zone for one proof of the pipeline `name`, and
    the stamp that names it and the run in it."""
    stamp = _stamp()
    return stamp, workspace.scratch_dir("pipeline_proofs", name, stamp)


def run_proof(record: PipelineRecord, proof_dir: Path, stamp: str, *,
              timeout_s: int = PROOF_TIMEOUT_S_DEFAULT) -> PipelineProof:
    """Run the directory written at `proof_dir` once over the description's rows, on this
    machine, and say what happened. The run's records stay there, under `runs/<stamp>/`
    beside its work/ and results/, whatever the verdict."""
    proof_dir = Path(proof_dir)
    rt = record.local_runtime
    activate = rt.activate if rt else ""
    nf = (f'nextflow -log {shlex.quote(f"runs/{stamp}/nextflow.log")} run main.nf -profile local '
          f'-params-file params.yaml --run_stamp {shlex.quote(stamp)}')
    launch = f"source {shlex.quote(activate)} && {nf}"
    env = dict(os.environ, NXF_HOME=str(proof_dir / ".nextflow_home"), NXF_ANSI_LOG="false")
    started = time.monotonic()
    timed_out = False
    rc: Optional[int] = None
    out = err = ""
    try:
        p = subprocess.run(["bash", "-c", launch], cwd=proof_dir, env=env, capture_output=True, text=True,
                           timeout=timeout_s)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        timed_out = True
        out, err = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""), \
                   (e.stderr or b"").decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
    duration = time.monotonic() - started
    run_rel = f"runs/{stamp}"
    run_dir = proof_dir / run_rel
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "proof.stdout").write_text(out[-20000:])
    (run_dir / "proof.stderr").write_text(err[-20000:])
    tasks = read_trace(run_dir / "trace.txt")
    expected = _expected_tasks(record)
    verdict, reason = _verdict(rc, tasks, expected, timed_out)
    results: list[ProofResult] = []
    if verdict == "passed":
        results, problems = published_results(record, proof_dir / OUTDIR_PARAM[1])
        verdict, reason = _with_results(reason, results, problems)
    return PipelineProof(
        verdict=verdict, reason=reason, stamp=stamp, locus="local", job_id=None, run_dir=str(proof_dir),
        run_record=run_rel, launch=launch, samples=[r.get("sample", "") for r in record.samplesheet.rows],
        tasks_expected=expected, tasks=tasks, results=results, nextflow_exit=rc, duration_s=round(duration, 1))


# ── on the cluster ──────────────────────────────────────────────────────────


def cluster_proof_dir(env: Mapping, project_name: str, name: str, stamp: str) -> str:
    """Where a proof of the pipeline `name` runs on a compute env: a fresh directory in
    the project's own part of the agent's scratch there."""
    scratch = str((compute_access.get_agent_scratch_target(dict(env)) or {}).get("path") or "").rstrip("/")
    return f"{scratch}/{project_name}/pipeline_proofs/{name}/{stamp}"


def authorized(project_name: str, compute_env: str, path: str, operation: str) -> tuple[Optional[dict], str]:
    """(the compute env's block, "") when `project_name` may do `operation` at `path` on
    `compute_env` as projects_access.yaml stands NOW, else (None, the gate's refusal).
    No ssh. Asked before each hop this module makes itself (the results listing, the
    cancellation); the launch, the status and the transfers it calls ask their own."""
    from agent.skills import transfer
    try:
        access = compute_access.load_access(None)
        env = compute_access.get_compute_env(compute_env, access)
        transfer._classify_zone_and_authorize(
            project=compute_access.get_project(project_name, access), env=env,
            remote_abs_path=transfer._validate_remote_abs_path(path), primitive_name=operation)
    except (ValueError, KeyError, FileNotFoundError, compute_access.PermissionDenied,
            compute_access.ConfigError) as e:
        return None, f"{type(e).__name__}: {str(e)[:400]}"
    return env, ""


def _said(line: str) -> None:
    """A progress line of a cluster proof: stdout is a detached job's log, the one window
    onto a proof while it waits."""
    print(f"[cluster proof] {line}", flush=True)


def _progress_line(status: Mapping) -> str:
    jobs = status.get("jobs") or []
    state = jobs[0].get("state") or "?" if jobs else "not in the scheduler's records yet"
    summary = (status.get("pipeline") or {}).get("task_summary") or {}
    tasks = ", ".join(f"{n} {s}" for s, n in sorted(summary.items())) or "none on record yet"
    return f"manager job {state}; tasks: {tasks}"


def _run_records(status: Mapping) -> str:
    """The run's record directory as a status names it (`runs/<the launcher's stamp>`),
    or "" when that look found none."""
    rel = str((status.get("pipeline") or {}).get("stamp") or "")
    return rel if _RUN_REL_RE.fullmatch(rel) else ""


def _no_records(status: Mapping) -> str:
    """Why a look at a run found no records, in the status's own words."""
    pipe = status.get("pipeline") or {}
    return str(pipe.get("error") or pipe.get("note") or "the manager's log names no run directory")[:300]


def _wait_for_manager(project_name: str, compute_env: str, job_id: str, remote_dir: str, *, deadline: float,
                      say: Callable[[str], None]) -> tuple[dict, bool, str]:
    """Watch the manager job until the scheduler says it is over or `deadline` (a
    `time.monotonic()` value) passes: (the last status that could be read, whether the
    time ran out, "" or the refusal that ended the wait). A status that cannot be read
    (the ssh session down) is said once and asked for again until the deadline; one the
    status call REFUSES (the project no longer lists the compute env, the access file no
    longer loads) is not asked for again. A job that is over while its run's records
    could not be read in that look (a hop that failed, a log the login node does not
    show yet) is looked at again, `_READ_TRIES` times in all."""
    from agent.skills import cluster_jobs
    last: dict = {}
    told = ""
    looks_at_the_end = 0
    while True:
        left = deadline - time.monotonic()
        status = cluster_jobs.cluster_job_status(
            project_name, compute_env, job_id, run_dir=remote_dir,
            wait_s=int(max(0, min(cluster_jobs._WAIT_CAP_S, left))))
        unread = "error" in status
        if unread and status.get("outcome") == "refused":
            return last, False, str(status["error"])[:400]
        if unread:
            line = (f"the job's state could not be read ({str(status['error'])[:200]}); "
                    f"asking again every {cluster_jobs._POLL_S} s")
        else:
            last = status
            line = _progress_line(status)
        if line != told:
            say(line)
            told = line
        if not unread and cluster_jobs._settled(status):
            looks_at_the_end += 1
            if _run_records(status) or looks_at_the_end == _READ_TRIES:
                return status, False, ""
            say(f"the job is over, but its run's records could not be read ({_no_records(status)}); looking again")
            time.sleep(_READ_PAUSE_S)
            continue
        left = deadline - time.monotonic()
        if left <= 0:
            return last, True, ""
        time.sleep(min(cluster_jobs._POLL_S if unread else _LOOK_PAUSE_S, left))


def _download(project_name: str, compute_env: str, remote: str, local: Path, *, tries: int,
              say: Callable[[str], None]) -> str:
    """Bring `remote` to `local` through the transfer surface; "" when it arrived, else
    why it did not, after `tries` attempts. A download the transfer surface refuses is
    not asked for again, and one whose transfer is still the wire's (its end not seen)
    is not sent again: the next attempt asks how that transfer ended, which puts what
    arrived in place."""
    from agent.skills import transfer
    why, task = "", ""
    for attempt in range(tries):
        if attempt:
            time.sleep(_READ_PAUSE_S)
        if task:
            env, refusal = authorized(project_name, compute_env, remote, "download")
            out = transfer.resolve_globus_task(env, task) if env else {"outcome": "refused", "error": refusal}
            arrived = out.get("outcome") == "proven"
        else:
            out = transfer.download(project_name, compute_env, remote, str(local))
            arrived = "error" not in out
        if arrived:
            return ""
        why = str(out.get("error") or out.get("hint") or out.get("code"))[:400]
        say(f"{remote} did not arrive (attempt {attempt + 1} of {tries}): {why}")
        if out.get("outcome") == "refused":
            break
        # still the wire's: ask about it next; ended without the bytes: send again
        task = str(out.get("task_id") or task) if out.get("outcome") == "loop" else ""
    return why


def _pull_records(project_name: str, compute_env: str, remote_dir: str, status: Mapping, proof_dir: Path,
                  stamp: str, *, say: Callable[[str], None]) -> tuple[str, str]:
    """Bring a cluster run's records to `proof_dir`: (their directory relative to it, ""
    or why they are not there). The run's own `runs/<its stamp>/` when the manager got as
    far as starting Nextflow; otherwise the manager job's own .out and .err, from beside
    the launcher, under `runs/<stamp>/`."""
    pipe = status.get("pipeline") or {}
    rel = _run_records(status)
    (proof_dir / "runs").mkdir(parents=True, exist_ok=True)
    if rel:
        why = _download(project_name, compute_env, f"{remote_dir}/{rel}", proof_dir / rel,
                        tries=_READ_TRIES, say=say)
        if not why:
            return rel, ""
        (proof_dir / rel).mkdir(parents=True, exist_ok=True)
        return rel, why
    rel = f"runs/{stamp}"
    (proof_dir / rel).mkdir(parents=True, exist_ok=True)
    out_log = str(pipe.get("manager_log") or "")
    if out_log.startswith(remote_dir + "/") and out_log.endswith(".out"):
        for remote in (out_log, out_log[:-len(".out")] + ".err"):
            _download(project_name, compute_env, remote, proof_dir / rel / remote.rsplit("/", 1)[1],
                      tries=1, say=say)
    return rel, ""


def _cluster_listing(project_name: str, compute_env: str, results_dir: str, *,
                     timeout: int = 120) -> tuple[Optional[dict], str]:
    """(what `results_dir` holds on the cluster, "") from ONE ssh hop, or (None, why)
    when it could not be read whole: the project may not read there, the hop failed, or
    the directory holds more than `_RESULTS_LISTING_CAP` entries. A directory that is
    not there reads as holding nothing.

    Reading what a run published is a download from its directory: the path is
    authorized as one before any ssh."""
    from agent.skills.snapshot import _SEEN_FN, _login_shell, _parse_find_output, _ssh_argv, _ssh_remote_cmd_deep
    env, why = authorized(project_name, compute_env, results_dir, "download")
    if env is None:
        return None, why
    there = shlex.quote(results_dir)
    script = (_SEEN_FN + f"fresh {there}; [ -e {there} ] || exit 0; "
              + _ssh_remote_cmd_deep(results_dir, None, _RESULTS_LISTING_CAP))
    for attempt in range(_READ_TRIES):
        if attempt:
            time.sleep(_READ_PAUSE_S)
        try:
            res = subprocess.run(_ssh_argv(env, _login_shell(script)), capture_output=True, text=True,
                                 timeout=timeout)
        except subprocess.TimeoutExpired:
            why = f"listing {results_dir} timed out after {timeout}s"
            continue
        if res.returncode != 0:
            why = f"listing {results_dir} failed (rc={res.returncode}): {(res.stderr or '').strip()[:300]}"
            continue
        entries = _parse_find_output(res.stdout or "")
        if len(entries) > _RESULTS_LISTING_CAP:
            return None, f"{results_dir} holds more than {_RESULTS_LISTING_CAP} entries"
        return {e["path"][len(results_dir) + 1:]: ("dir" if e["type"] == "dir" else "file", e["size"])
                for e in entries if e["path"].startswith(results_dir + "/")}, ""
    return None, why


def run_cluster_proof(record: PipelineRecord, proof_dir: Path, stamp: str, *, project_name: str,
                      compute_env: str, timeout_s: int = PROOF_TIMEOUT_S_DEFAULT,
                      say: Callable[[str], None] = _said) -> tuple[Optional[PipelineProof], Optional[dict]]:
    """Run the directory written at `proof_dir` once over the description's rows ON
    `compute_env`, and say what happened: (the proof, None), or (None, the launch's own
    outcome) when the launch refused or broke before a job was submitted.

    The directory is launched as a production run is, into a fresh directory of the
    project's part of the agent's scratch (`cluster_proof_dir`), so everything a launch
    checks is checked: each stage's .sif staged, every path of the rows and params there.
    The manager job is then waited for, up to `timeout_s` from its submission; at the
    limit it is cancelled. The run's records are pulled back under `proof_dir` (a
    verdict is read off the trace that arrived, never off a status line), and the
    published results are read from one listing of the run's results directory: present
    and non-empty, sizes recorded, nothing hashed. The run's directory stays on the
    cluster, whatever the verdict (`refresh_cluster_copy` gives it the record and page
    of a pipeline that was kept)."""
    from agent.skills import cluster_jobs, submit_workflow
    from agent.skills import run_production as rp
    from agent.skills.pipeline_render import SAMPLESHEET_FILENAME
    proof_dir = Path(proof_dir)
    env = compute_access.get_compute_env(compute_env, compute_access.load_access(None))
    remote_dir = cluster_proof_dir(env, project_name, record.name, stamp)

    launch = rp.run_production_pipeline(project_name, compute_env, str(proof_dir), remote_dir,
                                        samplesheet=str(proof_dir / SAMPLESHEET_FILENAME), proving=True)
    job_id = str(launch.get("job_id") or "")
    if launch.get("outcome") not in ("proven", "degraded") or not job_id:
        return None, launch
    started = time.monotonic()
    say(f"submitted as job {job_id} on {compute_env}; the run is in {remote_dir}; "
        f"to stop it by hand: scancel {job_id}")

    status, timed_out, refusal = _wait_for_manager(project_name, compute_env, job_id, remote_dir,
                                                   deadline=started + timeout_s, say=say)
    duration = time.monotonic() - started
    manager = next(iter(status.get("jobs") or []), {})
    cancel = ""
    if timed_out:
        may_stop, why = authorized(project_name, compute_env, remote_dir, "run_production_pipeline")
        stop = submit_workflow.scancel_via_ssh(may_stop, job_id) if may_stop else {"error": why}
        cancel = (f"it was cancelled (scancel {job_id})" if "error" not in stop else
                  f"cancelling it failed ({str(stop['error'])[:200]}): `scancel {job_id}` on the cluster stops it")
        say(f"the proof's time limit ({timeout_s} s) passed; {cancel}")
    if refusal:
        say(f"the job's state is refused ({refusal}); job {job_id} is left as it is: "
            f"`scancel {job_id}` on the cluster stops it")

    run_rel, unread = _pull_records(project_name, compute_env, remote_dir, status, proof_dir, stamp, say=say)
    tasks = read_trace(proof_dir / run_rel / "trace.txt")
    expected = _expected_tasks(record)
    results: list[ProofResult] = []
    names = _unclean(tasks)
    if timed_out:
        verdict = "timed_out"
        reason = (f"the manager job {job_id} had not ended at the proof's time limit, {timeout_s} s after it was "
                  f"submitted (the last state read: {manager.get('state') or 'none'}); {len(tasks)} of {expected} "
                  f"task(s) had a trace line; {cancel}; tasks it had submitted may outlive it "
                  f"(`squeue -u $USER` lists them)")
    elif refusal:
        verdict = "failed"
        reason = (f"the manager job {job_id} was submitted, but its state could not be asked for: {refusal}; "
                  f"the job was left as it is: `scancel {job_id}` on the cluster stops it")
    elif unread:
        verdict = "failed"
        reason = (f"the manager job {job_id} ended ({manager.get('verdict_reason') or 'state unread'}), but the "
                  f"run's records could not be brought back from {remote_dir}/{run_rel}: {unread}")
    elif manager.get("verdict") != cluster_jobs.SUCCEEDED:
        verdict = "failed"
        reason = (f"the manager job {job_id} did not end clean: {manager.get('verdict_reason') or 'state unread'}"
                  + (f"; failed task(s): {names}" if names else
                     "; no task failed, so the failure is in the workflow itself or in the manager job "
                     "(read nextflow.log and the job's .out)"))
    elif not _run_records(status):
        verdict = "failed"
        reason = (f"the manager job {job_id} ended clean, but its run's records were not found under {remote_dir}, "
                  f"so nothing says what ran: {_no_records(status)}")
    else:
        verdict, reason = _verdict(0, tasks, expected, False)
    if verdict == "passed":
        listing, why = _cluster_listing(project_name, compute_env, f"{remote_dir}/{OUTDIR_PARAM[1]}")
        if listing is None:
            verdict = "failed"
            reason = f"every task completed with exit 0, but the published results could not be checked: {why}"
        else:
            results, problems = results_in(record, listing)
            verdict, reason = _with_results(reason, results, problems)

    exit_code = str(manager.get("exit_code") or "").split(":")[0]
    return PipelineProof(
        verdict=verdict, reason=reason, stamp=stamp, locus="cluster", job_id=job_id, run_dir=remote_dir,
        run_record=run_rel, launch=f"cd {remote_dir} && {RUN_HPC}",
        samples=[r.get("sample", "") for r in record.samplesheet.rows], tasks_expected=expected, tasks=tasks,
        results=results,
        nextflow_exit=(0 if manager.get("verdict") == cluster_jobs.SUCCEEDED
                       else int(exit_code) if exit_code.isdigit() and int(exit_code) else None),
        duration_s=round(duration, 1)), None


def refresh_cluster_copy(project_name: str, compute_env: str, run_dir: str, texts: Mapping[str, str], *,
                         timeout: int = 120) -> str:
    """Write `texts` over the files of those names in the directory a proof ran in on
    the cluster. It was launched with a record, a page and a manifest that could say
    nothing of a proof; a build that keeps the pipeline hands over the ones that carry
    it, so a copy taken on the cluster is the kept pipeline. "" when written; else why
    not, and the directory still holds the ones written before the run.

    Rewriting a run's own files is what a launch into its directory does: the path is
    authorized for that (an upload, and a run) before any ssh."""
    from agent.skills import run_production as rp
    env = None
    for operation in ("upload", "run_production_pipeline"):
        env, why = authorized(project_name, compute_env, run_dir, operation)
        if env is None:
            return why
    try:
        rp._write_remote(env, run_dir, texts, timeout=timeout)
    except rp._Refusal as e:
        return str(e.result.get("error") or e)[:400]
    except subprocess.TimeoutExpired:
        return f"writing into {run_dir} timed out after {timeout}s"
    return ""


def keep_run_records(proof: PipelineProof, proof_dir: Path, pipeline_dir: Path) -> None:
    """Move the proof run's records (`runs/<stamp>/`) from where the build has them into
    the pipeline directory: the template carries its own proof."""
    dst = Path(pipeline_dir) / proof.run_record
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(Path(proof_dir) / proof.run_record), str(dst))


def cluster_task_notes(project_name: str, compute_env: str, proof: PipelineProof) -> dict[str, dict]:
    """{task name: what a look at the run says of a task that failed, beyond its trace
    line} for a proof that ran on the cluster: the end of its own log, the scheduler's
    state for its job, what its exit status means (`cluster_jobs._task_view`). The run's
    work directories and the scheduler are there, so this is one more look at a run
    that is over; {} when the look could not be had."""
    from agent.skills import cluster_jobs
    status = cluster_jobs.cluster_job_status(project_name, compute_env, proof.job_id or "",
                                             run_dir=proof.run_dir or "")
    said = ("scheduler_state", "exit_means", "log_end")
    return {str(t.get("name") or ""): {k: t[k] for k in said if k in t}
            for t in (status.get("pipeline") or {}).get("tasks") or []}


def failed_task_logs(records_dir: Path) -> dict[str, str]:
    """{task name: the end of its own log} for the tasks of a run that failed, the first
    few: `.command.log` in the work directory the trace names, which holds what the task
    printed. Read where this machine can read it: a run on the cluster has its work
    directories there, and `cluster_task_notes` reads the same thing there."""
    from agent.skills.cluster_jobs import FAILED_LOGS, LOG_END_BYTES, TASK_FAILED
    ends: dict[str, str] = {}
    trace = Path(records_dir) / "trace.txt"
    if not trace.is_file():
        return ends
    with trace.open(newline="") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            workdir = str(row.get("workdir") or "")
            if row.get("status") != TASK_FAILED or not workdir.startswith("/") or len(ends) == FAILED_LOGS:
                continue
            try:
                said = (Path(workdir) / ".command.log").read_bytes()[-LOG_END_BYTES:]
            except OSError:
                continue
            if said.strip():
                ends[str(row.get("name") or "")] = said.decode(errors="replace").strip()
    return ends


def nextflow_error(records_dir: Path, *, report_only: bool = False) -> str:
    """What Nextflow said about a proof that did not pass, from the run's records: its own
    report of an error that stopped the run (a file that is not there, a param with no
    value), or the end of what the run printed when it reported none. `report_only` is
    for a run whose tasks failed: Nextflow gives each of those one line, what they
    printed is `failed_task_logs`, and the end of what the run printed says nothing
    more, so the answer is "" when there is no report. What the run printed is
    `proof.stdout` and `proof.stderr` of a run on this machine, and the manager job's
    `.out` and `.err` of one on the cluster."""
    from agent.skills.cluster_jobs import error_report
    records_dir = Path(records_dir)
    files = [records_dir / "proof.stdout", records_dir / "proof.stderr",
             *sorted(records_dir.glob("*.out")), *sorted(records_dir.glob("*.err"))]
    texts = []
    for f in files:
        try:
            texts.append(f.read_text(errors="replace"))
        except OSError:
            texts.append("")
    for text in texts:
        said = error_report(text)
        if said:
            return said
    said = [t.strip() for t in reversed(texts) if t.strip()]
    return said[0][-1500:] if said and not report_only else ""


__all__ = ["PROOF_TIMEOUT_S_DEFAULT", "check_preconditions", "read_trace", "results_in", "published_results",
           "new_proof_dir", "run_proof", "cluster_proof_dir", "authorized", "run_cluster_proof",
           "refresh_cluster_copy", "keep_run_records", "failed_task_logs", "nextflow_error"]
