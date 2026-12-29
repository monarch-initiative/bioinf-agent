"""pipeline_proof — a pipeline is proven by running it.

The directory the user plugs in is the artifact that has to work. So a build ends with
ONE run of it: the files as generated, written into a fresh directory under the scratch
zone and run there with the runtime env's Nextflow over the description's rows
(`samples.csv` and `params.yaml` as written, `-profile local`, docker, the stages' own
images). The run leaves its records beside it (`runs/<stamp>/`: trace.txt, report.html,
timeline.html, nextflow.log); a build that keeps the pipeline moves them into the
pipeline directory (`keep_run_records`).

The verdict is read off three things: Nextflow's exit status; its trace — every expected
task completed with exit 0; and the published results — every output the description
lists under `results` is there for every row and holds something. Each result is
recorded with its size and sha256 (`PipelineRecord.proof.results`), so the page shows
what the proof produced and a later run of the same rows can be compared with it.

What stops a proof before it starts is said as a refusal: no local Nextflow runtime, a
stage image absent from the daemon, an input the description names missing from this
machine. Nothing is written under the pipelines zone until a proof has passed; a failed
run stays where it ran, and `nextflow_error` is what Nextflow said about it.
"""
from __future__ import annotations

import csv
import os
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent.models.core_data import SLOT_RE, anchor_for_path
from agent.skills import workspace
from agent.skills.outcomes import refused
from agent.skills.pipeline_record import PipelineProof, PipelineRecord, ProofResult, ProofTask
from agent.skills.pipeline_render_nextflow import OUTDIR_PARAM

#: How long a proof may run before it is killed and recorded as timed out.
PROOF_TIMEOUT_S_DEFAULT = 7200
#: The columns of `trace.txt` the proof reads (nextflow.config's TRACE_FIELDS writes them).
_TASK_FIELDS = ("name", "status", "exit", "realtime", "peak_rss", "container")
#: How much of Nextflow's own error text a failed proof hands back.
_ERROR_TEXT_CAP = 4000


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def check_preconditions(record: PipelineRecord) -> Optional[dict]:
    """What would stop the proof, said before it starts: the runtime, every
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
                       remedy="`docker load -i <workspace>/environments/<env>/<env>.tar`, or freeze the env again, "
                              "then build again: the proof runs the stages in these images")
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


def _verdict(rc: Optional[int], tasks: list[ProofTask], expected: int, timed_out: bool) -> tuple[str, str]:
    if timed_out:
        return "timed_out", f"Nextflow was still running at the proof's time limit; {len(tasks)} of {expected} task(s) had a trace line"
    bad = [t for t in tasks if t.status != "COMPLETED" or t.exit != "0"]
    if rc != 0:
        names = ", ".join(f"{t.name} ({t.status}, exit {t.exit})" for t in bad[:5])
        return "failed", (f"Nextflow exited {rc}" + (f"; failed task(s): {names}" if names else
                          "; no task failed, so the failure is in the workflow itself (read nextflow.log)"))
    if bad:
        names = ", ".join(f"{t.name} ({t.status}, exit {t.exit})" for t in bad[:5])
        return "failed", f"Nextflow exited 0 but {len(bad)} task(s) did not complete cleanly: {names}"
    if len(tasks) != expected:
        return "failed", (f"the run finished with {len(tasks)} task(s); {expected} expected (one per per-sample "
                          f"stage and sample, one per cohort stage)")
    return "passed", f"every one of the {expected} task(s) completed with exit 0"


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


def published_results(record: PipelineRecord, results_dir: Path) -> tuple[list[ProofResult], list[str]]:
    """What a run left under `results_dir` for every output the description publishes:
    the files found, and a line for every one that is missing or holds nothing. A
    per-sample stage publishes under `<sample>/`, a cohort stage flat."""
    found: list[ProofResult] = []
    problems: list[str] = []
    for stage in record.stages:
        rows = record.samplesheet.rows if stage.scope == "per_sample" else [None]
        for o in (o for o in stage.outputs if o.published):
            for row in rows:
                base = results_dir / str(row["sample"]) if row is not None else results_dir
                name = _bound_name(record, o.artifact, row)
                where = f"{OUTDIR_PARAM[1]}/{(base / name).relative_to(results_dir)}"
                hits = sorted(base.glob(name)) if any(c in name for c in "*?") else \
                    [base / name] if (base / name).exists() else []
                if not hits:
                    problems.append(f"{stage.name}.{o.name}: nothing at {where}")
                for hit in hits:
                    if hit.is_dir():
                        size = sum(f.stat().st_size for f in hit.rglob("*") if f.is_file())
                        sha = None
                    else:
                        anchor = anchor_for_path(hit)
                        size, sha = hit.stat().st_size, (anchor.sha256 if anchor else None)
                    if size == 0:
                        problems.append(f"{stage.name}.{o.name}: {OUTDIR_PARAM[1]}/{hit.relative_to(results_dir)} is empty")
                    found.append(ProofResult(path=str(hit.relative_to(results_dir)), stage=stage.name,
                                             output=o.name, size_bytes=size, sha256=sha))
    return found, problems


def new_proof_dir(name: str) -> tuple[str, Path]:
    """A fresh directory under the scratch zone for one proof of the pipeline `name`, and
    the stamp that names it and the run in it."""
    stamp = _stamp()
    return stamp, workspace.scratch_dir("pipeline_proofs", name, stamp)


def run_proof(record: PipelineRecord, proof_dir: Path, stamp: str, *,
              timeout_s: int = PROOF_TIMEOUT_S_DEFAULT) -> PipelineProof:
    """Run the directory written at `proof_dir` once over the description's rows and say
    what happened. The run's records stay there, under `runs/<stamp>/` beside its work/
    and results/, whatever the verdict."""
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
        if problems:
            verdict = "failed"
            reason = (f"every task completed with exit 0, but {len(problems)} published result(s) are missing or "
                      f"empty: " + "; ".join(problems[:6]) + (f"; and {len(problems) - 6} more" if len(problems) > 6 else ""))
        else:
            reason += f", and each of the {len(results)} published result(s) is there and holds something"
    return PipelineProof(
        verdict=verdict, reason=reason, stamp=stamp, run_dir=str(proof_dir), run_record=run_rel,
        launch=launch, samples=[r.get("sample", "") for r in record.samplesheet.rows],
        tasks_expected=expected, tasks=tasks, results=results, nextflow_exit=rc, duration_s=round(duration, 1))


def keep_run_records(proof: PipelineProof, proof_dir: Path, pipeline_dir: Path) -> None:
    """Move the proof run's records (`runs/<stamp>/`) from where the proof ran into the
    pipeline directory: the template carries its own proof."""
    dst = Path(pipeline_dir) / proof.run_record
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(Path(proof_dir) / proof.run_record), str(dst))


def nextflow_error(records_dir: Path) -> str:
    """What Nextflow said about a proof that did not pass, from the run's records: its own
    error report (the failed process, the command, its exit status and its output), or
    the end of what the run printed when it reported none."""
    texts = []
    for name in ("proof.stdout", "proof.stderr"):
        try:
            texts.append((Path(records_dir) / name).read_text())
        except OSError:
            texts.append("")
    for text in texts:
        at = text.find("ERROR ~")
        if at >= 0:
            return text[at:at + _ERROR_TEXT_CAP].rstrip()
    tail = (texts[1].strip() or texts[0].strip())[-1500:]
    return tail


__all__ = ["PROOF_TIMEOUT_S_DEFAULT", "check_preconditions", "read_trace", "published_results", "new_proof_dir",
           "run_proof", "keep_run_records", "nextflow_error"]
