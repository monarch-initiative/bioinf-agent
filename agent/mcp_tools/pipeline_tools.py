"""pipeline_tools — the PIPELINE layer's MCP surface.

Two tools. `run_command` tries ONE command line inside a frozen environment's image, on
real files, and says what happened: how a stage's command is worked out, and how a
reference a pipeline needs (an aligner index) is prepared. `build_pipeline` takes a
pipeline as its author WRITES it (`pipeline_description`: the samples' columns and the
rows to prove it on, the shared parameters, the stages in order with one command line
each, the outputs to publish), generates the Nextflow directory from it
(`pipeline_render`), and PROVES it: the directory as written is run once over the
description's rows (`pipeline_proof`) — on this machine, or on the cluster it was built
for — the run's records land under `runs/<stamp>/`, every published result is checked,
and a failed proof leaves no directory behind.

Nothing about a pipeline is inferred. The description states which inputs differ per
sample, which stage reads which file and what is a result; the generator binds its
placeholders and the directory writer refuses any generated command that is not the
written one with only its placeholders bound.

Singletons via `_ms.X` — the same binding convention as the other tool modules.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from agent import mcp_server as _ms
from agent.mcp_server import mcp
from agent.models.core_data import anchor_for_path, frozen_image_ref, listing_for_path
from agent.skills import compute_access
from agent.skills import pipeline_description as _desc
from agent.skills import pipeline_proof
from agent.skills import workspace as _workspace
from agent.skills.backgroundable import backgroundable, detached
from agent.skills.outcomes import broke, last_informative_line, proven, refused
from agent.skills.pipeline_record import BoundInput, LocalRuntime, PipelineProof, PipelineRefusal
from agent.skills.pipeline_render_nextflow import RUN_HPC, RUN_LOCAL, bound_commands

#: The record `run_command` leaves beside the files a command wrote: one JSON line per run.
COMMAND_LOG = ".run_command.jsonl"
#: How a command line is run: bash, stopping at the first failing command, at an unset
#: variable and at a failure on the left of a pipe — the way the generated config runs a
#: stage's script (`process.shell`), so a line that works here works as a stage.
STRICT_SHELL = "set -euo pipefail"
#: The exit status of a command stopped because what it wrote to was closed: under pipefail,
#: a writer whose reader ended early (`samtools view x.bam | head`).
_READER_ENDED_EARLY = 141
#: How many written files a `run_command` answer lists.
_FILES_LISTED = 200
#: How many links of a chain are followed when a path is made visible in an image: the
#: kernel's own limit.
_LINK_HOPS = 40
#: How long one look at a path on the cluster may take.
_CLUSTER_LOOK_S = 120


def _docker_preflight() -> Optional[dict]:
    """The machine-level check both tools make in their body, hoisted so it also runs
    BEFORE a detached spawn: a dead daemon is refused at once, not minutes later inside
    a job's log."""
    return _ms._check_docker_available()


def _cluster_proof_target(compute_env: Optional[str], project_name: str) -> Optional[dict]:
    """What a proof on the cluster needs the call to name, read from projects_access.yaml
    with no ssh: a compute env reached over ssh that declares the agent's scratch (where
    the proof runs) and a container zone (where each stage's .sif is staged), and a
    project that may use it. (A declared scratch zone grants upload, download and exec:
    the access file does not load otherwise.) The refusal, or None."""
    call = ("build_pipeline(description, compute_env=<a compute_envs[].name>, project_name=<a projects[].name>, "
            "prove_on_cluster=True, background=True)")
    if not compute_env or not project_name:
        return refused("pipeline.proof_cluster_args", success=False,
                       error="prove_on_cluster=True needs compute_env= (the cluster to prove the pipeline on) and "
                             "project_name= (the project whose part of the agent's scratch there the proof runs in)",
                       remedy=call)
    try:
        access = compute_access.load_access(None)
        env = compute_access.get_compute_env(compute_env, access)
        project = compute_access.get_project(project_name, access)
    except Exception as e:
        return refused("pipeline.proof_cluster_args", success=False,
                       error=f"compute env {compute_env!r} or project {project_name!r} could not be read from "
                             f"projects_access.yaml: {type(e).__name__}: {str(e)[:300]}",
                       remedy=call)
    lacks = [what for what, there in (
        ("type: ssh", env.get("type") == "ssh"),
        ("agent_scratch_target", bool((compute_access.get_agent_scratch_target(env) or {}).get("path"))),
        ("container_upload_target", bool((compute_access.get_container_upload_target(env) or {}).get("path"))),
    ) if not there]
    if lacks:
        return refused("pipeline.proof_cluster_args", success=False,
                       error=f"compute env {compute_env!r} lacks {lacks}: a proof on a cluster is submitted over ssh, "
                             f"runs in the agent's scratch there, each stage in a .sif staged in the container zone",
                       remedy="declare them on the compute env in projects_access.yaml, or prove the pipeline on "
                              "this machine (omit prove_on_cluster)")
    if not any(isinstance(b, dict) and b.get("compute_env") == compute_env
               for b in project.get("compute_env_access") or []):
        return refused("pipeline.proof_cluster_args", success=False,
                       error=f"project {project_name!r} does not list compute env {compute_env!r}",
                       remedy="name a project whose compute_envs include it, or add it in projects_access.yaml")
    return None


def _build_preflight(args: Mapping[str, Any]) -> Optional[dict]:
    """`build_pipeline`'s checks hoisted before a detached spawn: Docker for a proof on
    this machine; for a proof on the cluster, what the call must name."""
    if args.get("prove_on_cluster"):
        return _cluster_proof_target(args.get("compute_env"), str(args.get("project_name") or ""))
    return _ms._check_docker_available()


def _see_in_image(path: Path, mounts: list[tuple[str, str]]) -> None:
    """Add to `mounts` (host directory, path in the image) what `path` needs to be read
    inside an image at the path the command names. A directory is mounted under the path
    as written, wherever a symlink on the way really leads. A file that is itself a link
    is followed inside the image by the link's own text, so the directory that text names
    is mounted too, at that path, for every link of a chain."""
    for _ in range(_LINK_HOPS):
        d = path if path.is_dir() else path.parent
        if not d.is_dir():
            return
        real = d.resolve()
        if not any((d == Path(c) or Path(c) in d.parents) and Path(h) / d.relative_to(c) == real
                   for h, c in mounts):
            mounts.append((str(real), str(d)))
        if path.is_dir() or not path.is_symlink():
            return
        path = Path(os.path.normpath(path.parent / os.readlink(path)))


def _local_runtime() -> Optional[dict]:
    """How THIS machine provides nextflow, as the page tells the user: the checkout's
    activation script and the runtime env's nextflow binary. Recorded only when the
    script exists; the binary's absence is stated, never assumed."""
    activate = _workspace.code_root() / "scripts" / "activate.sh"
    if not activate.is_file():
        return None
    nf = _workspace.runtime_env_dir() / "bin" / "nextflow"
    return {"activate": str(activate), "nextflow": str(nf) if nf.is_file() else None}


def _frozen_env(env: str) -> tuple[Optional[dict], Optional[dict]]:
    """(record, refusal) for the frozen environment `env` names — by its name, or by its
    request key. A record that no longer meets the environment's own contract is a
    refusal that says so, never a missing environment."""
    hits = _ms._env_cache.named(str(env or ""))
    if not hits:
        frozen = sorted({str(r.get("name") or k) for k, r in _ms._env_cache.all().items()})
        where = f"frozen environments: {frozen}" if frozen else "nothing is frozen yet"
        return None, refused("pipeline.env_not_frozen", success=False,
                             error=f"no frozen environment is named {env!r}; {where}", frozen_envs=frozen,
                             remedy="freeze the environment first, or name one of frozen_envs")
    if len(hits) > 1:
        return None, refused("pipeline.env_ambiguous", success=False,
                             error=f"{len(hits)} frozen environments are named {env!r}",
                             request_keys=[k for k, _ in hits],
                             remedy="name the one you mean by its request key (one of request_keys)")
    key = hits[0][0]
    rec, violations = _ms._env_cache.lookup_verified(key)
    if rec is None:
        return None, refused("pipeline.env_contract_violated", success=False,
                             error=f"the frozen environment {env!r} no longer satisfies its own contract",
                             honesty_violations=violations, remedy="freeze it again")
    if not rec.get("image"):
        return None, refused("pipeline.env_without_image", success=False,
                             error=f"the frozen environment {env!r} records no image",
                             remedy="freeze it again")
    return {**rec, "request_key": rec.get("request_key") or key}, None


def _cluster_hints(env_block: dict, envs: dict[str, dict]) -> dict:
    """What the cluster files need from the env block: the module names, and — for every
    environment the stages name, when the cluster has a container zone — the .sif path
    `stage_apptainer_image` writes there. Absent pieces stay absent; nothing is guessed."""
    from agent.skills.stage_apptainer import sif_remote_path
    mods = compute_access.get_container_modules(env_block)
    modules = [v for k in ("apptainer_module", "nextflow_module") for v in [mods.get(k)] if v]
    sif_paths: dict[str, str] = {}
    target = compute_access.get_container_upload_target(env_block)
    for rec in envs.values():
        key = str(rec["request_key"])
        if target and target.get("path") and (rec.get("image_digest") or rec.get("content_digest")):
            sif_paths[key] = sif_remote_path(env_block, rec, key)
    return {"modules": modules, "sif_paths": sif_paths}


def _env_unknown(compute_env: str, e: Exception) -> dict:
    """The refusal of a `compute_env` whose block, modules or container zone cannot be read."""
    return refused("pipeline.env_unknown", success=False,
                   error=f"compute env '{compute_env}' could not be loaded from projects_access.yaml: "
                         f"{type(e).__name__}: {str(e)[:300]}",
                   remedy="pass compute_env= a compute_envs[].name from projects_access.yaml, or omit it")


def _image_ready(rec: dict, code: str) -> tuple[str, Optional[dict]]:
    """(image handle, refusal): the frozen image in the local daemon, pulled by its
    pinned registry ref when it is not there and the record has one."""
    ref = frozen_image_ref(str(rec.get("image") or ""), str(rec.get("image_digest") or ""))
    inspect = _ms._docker._run(["docker", "image", "inspect", ref])
    if inspect["returncode"] == 0:
        return ref, None
    if "@sha256:" not in ref:
        if not rec.get("image_by_digest"):
            from agent.skills.freeze import tarball_path
            tarball = tarball_path(rec)
            return ref, broke(code, success=False,
                              error=f"the frozen image {rec.get('image')} ({ref}) is not in the local Docker daemon",
                              remedy=(f"docker load -i {tarball} (the image as it was frozen)"
                                      if tarball and Path(tarball).is_file() else
                                      "freeze the environment again: nothing here or in a registry holds this image"))
        ref = rec["image_by_digest"]
    platform = _ms.docker_platform(rec.get("platform") or "")
    pull = _ms._docker._run(["docker", "pull", "--platform", platform, ref], timeout=900)
    if pull["returncode"] != 0:
        return ref, broke(code, success=False, error=f"could not pull image {ref}: {(pull['stderr'] or '')[-300:]}",
                          remedy="check the network, or freeze the environment again")
    return ref, None


@mcp.tool()
@backgroundable("env", preflight=_docker_preflight)
def run_command(env: str,
                command: str,
                values: Optional[dict[str, Any]] = None,
                out_dir: str = "",
                timeout_s: int = 1800) -> dict:
    """**Try ONE command line inside a frozen environment's image**, on real files, and
    see what it does. Use it to work out a stage's command before writing it into a
    pipeline description, and to prepare a reference a pipeline needs (an aligner index,
    a sliced annotation): what it writes is then passed to the pipeline as a param.

    ``command`` is written exactly as a stage's ``run:`` line: one line, placeholders in
    ``{lower_case}``, filled from ``values`` — ``run_command("bwa", "bwa mem -t {cpus}
    {index} {r1} {r2} > {sample}.sam", values={"cpus": 2, "index": "/refs/chr22.fa", "r1":
    "/data/a_R1.fastq.gz", "r2": "/data/a_R2.fastq.gz", "sample": "a"})``. An earlier
    stage's output is bound the same way, under the name the description will use for it
    (``values={"align.sam": "/…/a.sam"}`` for ``{align.sam}``). Every placeholder needs a
    value. A value that is an absolute path is made visible inside the image at that same
    path (a file by its directory, a prefix by the directory its family sits in).

    The command runs the way a stage runs: under ``bash -euo pipefail`` (a failing command
    stops it, on either side of a pipe; a writer whose reader ends early, ``| head``, exits
    141 and fails the line too), with ``out_dir`` as its working directory, so
    outputs written by bare name (``-o {sample}.bam``, ``> stats.tsv``) land there. ``out_dir`` defaults to a fresh directory under
    the workspace's scratch; name one (under ``<workspace>/common_data``, say) to keep
    what the command builds. It is never the shared test data: that tree is read-only.

    Returns ``proven("command.ran")`` on exit 0 and ``broke("command.failed")`` otherwise,
    both with ``returncode``, the output's tails, ``out_dir``, the ``files`` written there
    (name and size), the literal ``command`` that ran and the ``image``. Each run appends
    one line to ``.run_command.jsonl`` in ``out_dir``: what built the files beside it.
    Refuses before anything runs: ``command.not_one_line``, ``command.unbound`` (a
    placeholder with no value, or one not in lower case), ``command.path_missing``,
    ``command.out_dir_relative``, ``command.out_dir_read_only``, and an environment that
    cannot be used (``pipeline.env_not_frozen``, which lists the frozen ones ·
    ``pipeline.env_ambiguous`` · ``pipeline.env_contract_violated`` ·
    ``pipeline.env_without_image``). ``command.image_missing`` is a frozen image that is
    neither in the local daemon nor in a registry. Records nothing else: a pipeline is
    proven by ``build_pipeline``.
    """
    rec, stop = _frozen_env(env)
    if stop:
        return stop
    line = str(command or "").strip()
    if not line or "\n" in line:
        return refused("command.not_one_line", success=False,
                       error="command must be ONE non-empty line",
                       remedy="join commands with `&&` or a pipe; longer logic belongs in a script the command calls")
    given = {str(k): v for k, v in (values or {}).items()}
    wanted = list(dict.fromkeys(m.group(0)[1:-1] for m in _desc.REF_RE.finditer(line)))
    missing = [n for n in wanted if n not in given]
    odd = [m.group(0) for m in _desc.BRACED_RE.finditer(line) if not _desc.REF_RE.fullmatch(m.group(0))]
    if missing or odd:
        return refused("command.unbound", success=False,
                       error="; ".join(([f"no value for {['{' + n + '}' for n in missing]}"] if missing else [])
                                       + ([f"{odd} are not placeholders (write `{{name}}` in lower case)"] if odd else [])),
                       placeholders=wanted, values_given=sorted(given),
                       remedy="pass values={name: value} for every placeholder in the command")
    literal = _desc.REF_RE.sub(lambda m: str(given[m.group(0)[1:-1]]), line)

    resources = _workspace.resources_root().resolve()
    if out_dir:
        work = Path(out_dir).expanduser()
        if not work.is_absolute():
            return refused("command.out_dir_relative", success=False, error=f"out_dir {out_dir!r} is not an absolute path",
                           remedy="give an absolute path, or leave it out for a fresh directory under scratch")
        work = work.resolve()
        if work == resources or resources in work.parents:
            return refused("command.out_dir_read_only", success=False,
                           error=f"{work} is inside the shared test data ({resources}), which is read-only",
                           remedy=f"leave out_dir out, or name a directory under {_workspace.common_data_dir()}")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        work = _workspace.scratch_dir("commands", f"{stamp}_{uuid.uuid4().hex[:6]}").resolve()
    mounts: list[tuple[str, str]] = []
    absent: list[str] = []
    for name in wanted:
        v = str(given[name])
        if not v.startswith("/"):
            continue
        p = Path(v)
        d = p if p.is_dir() else p.parent
        if not d.is_dir() or not (p.exists() or glob.glob(v + "*")):
            absent.append(f"{name}={v}")
            continue
        for seen in ([p] if p.exists() else [Path(f) for f in sorted(glob.glob(v + "*"))]):
            _see_in_image(seen, mounts)
    if absent:
        return refused("command.path_missing", success=False,
                       error=f"value(s) name a path that is not on this machine: {absent}",
                       remedy="give a path that exists (a prefix names a family of files, <prefix>*); a value that "
                              "is not a file must not start with `/`")

    docker_refusal = _ms._check_docker_available()
    if docker_refusal:
        return docker_refusal
    ref, stop = _image_ready(rec, "command.image_missing")
    if stop:
        return stop
    work.mkdir(parents=True, exist_ok=True)
    mounts.append((str(work), str(work)))

    def snapshot() -> dict:
        out = {}
        for p in work.rglob("*"):
            if p.is_file() and p.name != COMMAND_LOG:
                st = p.stat()
                out[str(p.relative_to(work))] = (st.st_mtime_ns, st.st_size)
        return out

    before = snapshot()
    started = datetime.now(timezone.utc)
    res = _ms._docker.run_in_container(ref, f"{STRICT_SHELL}\n{literal}", mounts=mounts, workdir=str(work),
                                       platform=_ms.docker_platform(rec.get("platform") or ""), timeout=timeout_s)
    after = snapshot()
    written = sorted(p for p, sig in after.items() if before.get(p) != sig)
    rc = res.get("returncode")
    with (work / COMMAND_LOG).open("a") as fh:
        fh.write(json.dumps({"at": started.isoformat(timespec="seconds"), "env": rec.get("name"),
                             "image": rec.get("image"), "image_digest": rec.get("image_digest"),
                             "command": literal, "returncode": rc, "files": written}) + "\n")
    payload = {
        "success": rc == 0, "returncode": rc, "stdout": res.get("stdout", ""), "stderr": res.get("stderr", ""),
        "command": literal, "env": rec.get("name"), "image": rec.get("image"), "out_dir": str(work),
        "files": [{"name": p, "size_bytes": after[p][1]} for p in written[:_FILES_LISTED]],
        "files_written": len(written), "record": str(work / COMMAND_LOG),
        "resource_usage": res.get("resource_usage"),
    }
    if rc == 0 and not written:
        payload["note"] = (f"the command exited 0 and wrote no file under {work}: a result printed to the screen is "
                           f"not a file (`> name`), and a path outside the working directory is not seen here")
    if rc != 0:
        payload["error"] = (last_informative_line(res.get("stderr")) or last_informative_line(res.get("stdout"))
                            or f"exit {rc} with nothing on stderr")
    if rc == _READER_ENDED_EARLY:
        payload["note"] = ("exit 141 is a command on the left of a pipe stopped because its reader ended early "
                           "(`| head`). The line runs under pipefail, as a stage does, so that is a failure: let "
                           "the reader take the whole stream, or put the logic in a script the command calls")
    payload = _ms._shrink_stdio_for_response(payload, label=f"command.{rec.get('name')}", log_subdir="command_logs")
    return proven("command.ran", **payload) if rc == 0 else broke("command.failed", **payload)


def _read_scripts(desc: "_desc.PipelineDescription") -> tuple[dict[str, str], list[str]]:
    """The text of every script a description gives by path, read from this machine, and
    a line for each that cannot be read."""
    scripts: dict[str, str] = {}
    problems: list[str] = []
    for name, path in _desc.script_files(desc).items():
        p = Path(path)
        try:
            if p.stat().st_size > _desc.SCRIPT_CAP_BYTES:
                problems.append(f"param {name}: script {path} is over {_desc.SCRIPT_CAP_BYTES // 1024} KiB; a file "
                                f"that large is data, pass it as {{file: <path>}}")
                continue
            scripts[name] = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            problems.append(f"param {name}: script {path} cannot be read as text ({type(e).__name__})")
    return scripts, problems


def _local_inputs(desc: "_desc.PipelineDescription") -> tuple[list[BoundInput], list[str]]:
    """The anchor of every shared file a description names, as it is on this machine, and
    a line for each that is not there. A prefix names a family of files, and it and a
    directory are anchored by their files' names and sizes."""
    inputs: list[BoundInput] = []
    problems: list[str] = []
    for name, (kind, path) in _desc.shared_files(desc).items():
        if kind == "prefix":
            if not glob.glob(path + "*"):
                problems.append(f"param {name}: no file starts with the prefix {path}")
                continue
            inputs.append(BoundInput(param=name, path=path, kind="prefix", sha256=None, size_bytes=None,
                                     listing=listing_for_path(path, family=True)))
            continue
        anchor = anchor_for_path(path)
        if anchor is None:
            problems.append(f"param {name}: {path} is not a file or a directory on this machine")
            continue
        inputs.append(BoundInput(param=name, path=path, kind=anchor.kind, sha256=anchor.sha256,
                                 size_bytes=anchor.size_bytes,
                                 listing=listing_for_path(path) if anchor.kind == "directory" else None))
    return inputs, problems


def _cluster_inputs(desc: "_desc.PipelineDescription", env: dict, env_name: str,
                    project_name: str) -> tuple[list[BoundInput], list[str], Optional[dict]]:
    """The anchor of every shared file a description names, as it is ON THE CLUSTER, for a
    pipeline proven there: (the anchors, a line for each path that is not there, a stop
    when the project may not read a path the description names or the cluster could not
    be asked). Where the project may read is asked first, of the access file alone and
    for the rows' files too (`run_production.authorize_inputs`, the proof launch's own
    gate): nothing on the cluster is looked at before it. A file is anchored by its size
    and by the sha256 its download left beside it (`<path>.source.sha256`) when there is
    one, a directory and a prefix's family by their files' names and sizes: nothing is
    hashed on the login node."""
    from agent.skills import run_production as rp
    shared = _desc.shared_files(desc)
    families = sorted(path for kind, path in shared.values() if kind == "prefix")
    plain = sorted(path for kind, path in shared.values() if kind != "prefix")
    try:
        rp.authorize_inputs(compute_access.get_project(project_name, compute_access.load_access(None)), env,
                            [*plain, *_desc.sample_files(desc)], families)
        absent = set(rp._remote_prefixes_exist(env, families, timeout=_CLUSTER_LOOK_S)["missing"])
        seen = rp._observe_cluster(env, plain, timeout=_CLUSTER_LOOK_S) if plain else {}
        listed = rp._remote_listings(env, families=[f for f in families if f not in absent],
                                     directories=[p for p in plain if seen[p].get("is_dir")],
                                     timeout=_CLUSTER_LOOK_S)
    except rp._Refusal as r:
        return [], [], dict(r.result)
    except subprocess.TimeoutExpired as e:
        return [], [], broke("pipeline.cluster_unread", success=False,
                             error=f"looking at the description's shared files on {env_name!r} timed out after {e.timeout}s",
                             remedy="check the ssh session to the cluster, then build again")
    unread = {path: o["probe_error"] for path, o in seen.items() if o.get("probe_error")}
    if unread:
        path, why = sorted(unread.items())[0]
        return [], [], broke("pipeline.cluster_unread", success=False,
                             error=f"{len(unread)} shared file(s) of the description could not be looked at on "
                                   f"{env_name!r}; {path}: {why}",
                             remedy="check the ssh session to the cluster (`ssh <host>` in a terminal, left open), "
                                    "then build again")
    inputs: list[BoundInput] = []
    problems: list[str] = []
    for name, (kind, path) in shared.items():
        if kind == "prefix":
            if path in absent:
                problems.append(f"param {name}: no file starts with the prefix {path} on {env_name}")
            else:
                inputs.append(BoundInput(param=name, path=path, kind="prefix", sha256=None, size_bytes=None,
                                         listing=listed["family"].get(path)))
            continue
        o = seen[path]
        if not o.get("exists"):
            problems.append(f"param {name}: {path} is not a file or a directory on {env_name}")
            continue
        is_dir = bool(o.get("is_dir"))
        inputs.append(BoundInput(param=name, path=path, kind="directory" if is_dir else "file",
                                 sha256=o.get("sha256") or None, size_bytes=None if is_dir else o.get("size_bytes"),
                                 listing=listed["directory"].get(path) if is_dir else None))
    return inputs, problems, None


def _proof_failure(proof: PipelineProof, records: Path, out_dir: Path, compute_env: Optional[str],
                   project_name: Optional[str]) -> str:
    """What to do about a proof that did not pass, naming where its run and its records are."""
    start = f"fix the description and build again (nothing was written under {out_dir}); run_command tries one stage's command on its own. "
    if proof.locus == "cluster":
        return (start + f"A task that failed carries above what a look at the run says of it: the end of its own "
                        f"log (`log_end`), the scheduler's state for its job when that says more "
                        f"(`scheduler_state`), and what its exit status means when it is the time limit's "
                        f"(`exit_means`). The run is kept on {compute_env} at {proof.run_dir}: "
                        f"cluster_job_status({project_name!r}, {compute_env!r}, {proof.job_id!r}, "
                        f"run_dir={proof.run_dir!r}) looks at it again; each task's own directory is under work/ "
                        f"there (.command.log, .command.err), and snapshot_project(path=…) lists it. Its records, "
                        f"as far as they could be pulled back, are at {records}")
    return (start + f"A task that failed carries the end of its own log above (`log_end`). The run is kept at "
                    f"{proof.run_dir}: {proof.run_record}/nextflow.log, and each task's own directory under work/")


@mcp.tool()
@backgroundable("description.name", preflight=_build_preflight)
def build_pipeline(description: dict[str, Any],
                   compute_env: Optional[str] = None,
                   overwrite: bool = False,
                   proof_timeout_s: int = pipeline_proof.PROOF_TIMEOUT_S_DEFAULT,
                   prove_on_cluster: bool = False,
                   project_name: str = "") -> dict:
    """**The PIPELINE layer.** Build a pipeline from its written ``description`` as a
    directory under ``<workspace>/pipelines/<name>/`` and PROVE it by running it. The
    directory is then a template a person runs without the agent: copy it next to the
    data, fill ``samples.csv`` and ``params.yaml``, launch.

    **The description** says everything; nothing is inferred from a run::

        name: mapped_reads
        samples:
          columns: {r1: file, r2: file, assay: value}   # besides `sample`, the row's name
          rows:                                         # the rows the pipeline is proven on
            - {sample: HG00096, r1: /data/HG00096_R1.fastq.gz, r2: /data/HG00096_R2.fastq.gz, assay: exome}
            - {sample: NA12878, r1: /data/NA12878_R1.fastq.gz, r2: /data/NA12878_R2.fastq.gz, assay: wgs}
        params:                                         # one value for every sample; each is ONE of:
          index:    {prefix: /refs/chr22.fa}            #   prefix: a family of files, /refs/chr22.fa*
          min_mapq: {value: "10"}                       #   value: text pasted into the command
          combine_script: {script: {name: combine.sh, text: "…"}}   #   script: carried into bin/ (or {script: /abs/combine.sh})
                                                        #   file: /abs/path, a file or a directory; `with: [".fai"]` adds files beside it
        stages:                                         # in order
          align:
            env: bwa                                    # a frozen environment's name
            cpus: 2                                     # optional sizing: cpus, mem (8G), time (HH:MM:SS), gpus
            run: bwa mem -t {cpus} {index} {r1} {r2} > {sample}.sam
            out: {sam: "{sample}.sam"}
          sort:
            env: samtools
            run: samtools sort -o {sample}.bam {align.sam} && samtools index {sample}.bam
            out: {bam: ["{sample}.bam", "{sample}.bam.bai"]}    # files that travel together
          count:
            env: samtools
            run: samtools view -c -q {min_mapq} {sort.bam} > {sample}.mapped.txt
            out: {mapped: "{sample}.mapped.txt"}
          table:
            per: cohort                                 # runs once, over every sample
            env: samtools
            run: bash {combine_script} {count.mapped} {samplesheet} > mapped_reads.tsv
            out: {table: mapped_reads.tsv}
        results: [sort.bam, count.mapped, table.table]  # what is published under results/

    A stage is ONE command line run in its own working directory; it writes its files
    there under the names ``out`` gives (a file, a directory, a ``*`` pattern, or a list of
    files that travel together). ``{placeholders}`` are a column, a param, an earlier
    stage's output (``{align.sam}``, staged beside the command under its own name) or a
    built-in: ``{sample}``, ``{cpus}`` (the stage's CPU request), ``{samplesheet}`` (the
    pipeline's samples.csv, for a script that reads more columns). A cohort stage that
    names a per-sample output gets a directory holding every sample's file, so name
    per-sample files after ``{sample}``. A command holds no ``$``, backslash or ``\"\"\"``:
    logic that needs one goes in a script. Values are text: quote ``"no"`` and ``"1e-5"``.
    A reference that must be built first (an index) is built with ``run_command`` and
    passed as a param. A stage ``align`` runs as the Nextflow process ``ALIGN``.

    **The proof.** The generated files are written into a fresh directory under the
    scratch zone and run there — ``nextflow run main.nf -profile local -params-file
    params.yaml`` with docker and the stages' own images, over the description's rows. It
    passes when every task exits 0 AND every output listed under ``results`` is there for
    every row and non-empty; each result's size and sha256 are kept in the record. Only
    then is the pipeline directory written: the files that ran, and the run's records as
    ``runs/<stamp>/``. What the run published stays where it ran
    (``proof.results_dir``): read it, and report what the numbers are. A proof that fails
    returns ``broke`` with ``tasks``, every task that failed with its exit status and the
    end of its own log (``log_end``: a failed task stops only its own sample, so one run
    shows them all), and ``nextflow_error``, what Nextflow said when the failure is the
    workflow's or a task never started (on a cluster, a request the scheduler refused: its
    own words are there, and the stage's ``mem``, ``cpus`` or ``time`` is what to change).
    It writes nothing under the pipelines zone, so an earlier build of the same name stays
    as it was: fix the description and build again. A long proof is one to start with
    ``background=True``.

    **The proof on the cluster.** ``prove_on_cluster=True`` with ``compute_env=`` and
    ``project_name=`` runs that one proof THERE instead: for a pipeline that cannot run on
    this machine (a GPU stage, data that lives on the cluster, more memory than a laptop
    has), or to test it where it will run. The rows and params of the description then
    name paths ON THE CLUSTER (scripts are still read here), each where the project may
    read there: its part of the agent's scratch, the common-data or pipelines zone, a
    directory it grants with ``exec`` (``run_production.inputs_not_granted`` otherwise,
    before anything there is looked at). Before it: every stage's
    environment staged (``stage_apptainer_image``) and the data there (``upload``,
    ``download_reference_database(compute_env=…)``). The directory is copied into the
    project's part of the agent's scratch on the cluster and launched as a production run
    is (``sbatch launcher.sh``: ``-profile slurm``, each stage in its ``.sif``, one SLURM job
    per task); what that launch refuses — an image not staged
    (``run_production.sif_not_staged``, with the calls to make), a path not there
    (``run_production.inputs_missing``) — is this tool's answer, and nothing is built. The
    call then waits for the manager job (``proof_timeout_s`` from submission, queue time
    included; the job is cancelled at the limit), pulls the run's records back and checks
    the published results by one listing: present and non-empty, sizes kept, nothing
    hashed on the login node. A task that failed there also carries ``scheduler_state``
    when the scheduler killed it (``OUT_OF_MEMORY``: the stage's ``mem`` is what to
    change) and ``exit_means`` when it was stopped at its time limit (exit 140: the
    stage's ``time``). It needs ``background=True``; while it waits,
    ``check_job``'s log tail shows the job id and each change of state.
    ``proof.results_dir`` is then a cluster path: ``snapshot_project(path=…)`` lists it,
    ``download`` fetches it. The directory that ran there is given the kept pipeline's
    record and page, so a copy taken on the cluster is the proven pipeline too
    (``proof.cluster_copy`` says so, or why not). The task table of either proof (``stages[].measured``, and
    the page) gives each task's time and peak memory as Nextflow's trace recorded them.

    **Running it.** ``nextflow run main.nf -profile local -params-file params.yaml
    -resume`` on a laptop (docker); ``sbatch launcher.sh`` on a cluster (apptainer and
    SLURM). ``compute_env=`` names a compute env in projects_access.yaml: the launcher
    carries its SLURM policy and modules and ``nextflow.config`` the ``.sif`` paths
    ``stage_apptainer_image`` writes there. ``pipeline.html`` explains all of it.

    **Refuses** before a file is written, in ONE answer listing every problem
    (``pipeline.description_invalid``): an unknown key, a placeholder nothing declares, a
    stage reading a later stage, an output two stages write, a column or param nothing
    uses, a path that is not there. Also an environment that cannot be used
    (``pipeline.env_not_frozen``, which lists the frozen ones · ``pipeline.env_ambiguous`` ·
    ``pipeline.env_contract_violated`` · ``pipeline.env_without_image``),
    ``pipeline.env_unknown`` (``compute_env`` names no compute env), a script that cannot
    be carried (``pipeline.script_unread`` · ``pipeline.script_too_large``), a directory
    that is not this tool's to replace (``pipeline.dir_edited``: it holds hand edits;
    ``pipeline.dir_not_a_render``: something else wrote it; ``overwrite=True`` replaces
    either), ``pipeline.form_refused`` (the description cannot be written as Nextflow; the
    message says what to change), ``pipeline.render_drift`` (a generator defect to report)
    and what the proof needs: ``pipeline.proof_no_runtime`` ·
    ``pipeline.proof_image_missing`` · ``pipeline.proof_inputs_missing`` on this machine;
    ``pipeline.proof_cluster_args`` (the env or the project is not named, not known, or
    the env declares no scratch or container zone) · ``pipeline.proof_needs_background`` ·
    ``pipeline.cluster_unread`` (the ssh session is down) on the cluster.

    Returns ``proven("pipeline.built")`` with ``dir``, ``page``, ``files``, how to ``run``
    it, the ``proof`` (verdict, where it ran, tasks, every result with its size and — for
    a proof on this machine — sha256), the ``stages`` (each with the time and peak memory
    its tasks ``measured``), ``params``, ``samplesheet_columns`` and ``notes``. Open
    ``page`` first.
    """
    from agent.skills.pipeline_render import (MANIFEST_PATH, PAGE_FILENAME, RECORD_PATH, render_pipeline_files,
                                              replaceable, with_proof, write_pipeline_dir)

    if prove_on_cluster:
        stop = _cluster_proof_target(compute_env, project_name)
        if stop:
            return stop
        if not detached():
            # The wait for a cluster job outlasts any one call: a call made in the foreground
            # would be cut off with the job still running and nothing recorded of it.
            return refused("pipeline.proof_needs_background", success=False,
                           error="a proof on the cluster waits for a SLURM job, which outlasts a call made in "
                                 "the foreground",
                           remedy="call it again with background=True, then check_job(job_id, wait_s=300) "
                                  "until it has exited")
    try:
        desc = _desc.parse(description)
        problems = _desc.check(desc)
        if problems:
            raise _desc.invalid(problems)

        env_block: Optional[dict] = None
        if compute_env:
            try:
                env_block = compute_access.get_compute_env(compute_env, compute_access.load_access(None))
            except Exception as e:
                return _env_unknown(compute_env, e)

        # What the description names is read where the proof runs: scripts always here (they
        # are carried into bin/), the shared files here or on the cluster.
        scripts, unread = _read_scripts(desc)
        if prove_on_cluster:
            inputs, missing, stop = _cluster_inputs(desc, env_block, compute_env, project_name)
            if stop:
                return {**stop, "pipeline": desc.name}
        else:
            inputs, missing = _local_inputs(desc)
        if unread or missing:
            raise _desc.invalid(unread + missing)

        envs: dict[str, dict] = {}
        for env_name in _desc.env_names(desc):
            rec, stop = _frozen_env(env_name)
            if stop:
                return {**stop, "pipeline": desc.name}
            envs[env_name] = rec
        hints: dict = {"modules": [], "sif_paths": {}}
        if env_block is not None:
            try:
                hints = _cluster_hints(env_block, envs)
            except Exception as e:
                return _env_unknown(compute_env, e)

        out_dir = _workspace.pipelines_dir() / desc.name
        runtime = _local_runtime()
        record = _desc.build_record(
            desc, written=description, envs=envs, scripts=scripts, inputs=inputs,
            sif_paths=hints["sif_paths"], compute_env=compute_env or None, modules=hints["modules"],
            local_runtime=LocalRuntime(**runtime) if runtime else None)
        files = render_pipeline_files(record, env=env_block)
        replaceable(out_dir, overwrite=overwrite)
    except PipelineRefusal as e:
        return refused(e.code, success=False, error=e.error, remedy=e.remedy,
                       **({"problems": e.problems} if getattr(e, "problems", None) else {}))

    # THE PROOF: the directory as generated, written where the build has it and run once
    # over the description's rows. Nothing is under the pipelines zone yet. A pipeline
    # that cannot be proven is not built, so what the proof needs is checked first: on
    # this machine here, on the cluster by the launch itself.
    if prove_on_cluster:
        stamp, proof_dir = pipeline_proof.new_proof_dir(desc.name)
        write_pipeline_dir(files, proof_dir, {})
        proof, stop = pipeline_proof.run_cluster_proof(record, proof_dir, stamp, project_name=project_name,
                                                       compute_env=compute_env, timeout_s=proof_timeout_s)
        if stop:
            return {**stop, "pipeline": desc.name,
                    "not_built": f"the proof could not be started on {compute_env}, so nothing was built: this is "
                                 f"its launch's own answer. Do what it says, then call build_pipeline again"}
    else:
        docker_refusal = _ms._check_docker_available()
        if docker_refusal:
            return docker_refusal
        for rec in envs.values():
            _, stop = _image_ready(rec, "pipeline.proof_image_missing")
            if stop:
                return {**stop, "pipeline": desc.name}
        stop = pipeline_proof.check_preconditions(record)
        if stop:
            return {**stop, "pipeline": desc.name}
        stamp, proof_dir = pipeline_proof.new_proof_dir(desc.name)
        write_pipeline_dir(files, proof_dir, {})
        proof = pipeline_proof.run_proof(record, proof_dir, stamp, timeout_s=proof_timeout_s)
    records = Path(proof_dir) / proof.run_record
    if proof.verdict != "passed":
        # what says why a task failed is where the run was: its log, and on a cluster the scheduler
        notes = (pipeline_proof.cluster_task_notes(project_name, compute_env, proof) if proof.locus == "cluster"
                 else {name: {"log_end": end} for name, end in pipeline_proof.failed_task_logs(records).items()})
        unclean = [{**t.model_dump(), **notes.get(t.name, {})}
                   for t in proof.tasks if t.status != "COMPLETED" or t.exit != "0"]
        said = pipeline_proof.nextflow_error(records, report_only=bool(unclean))
        return broke(
            "pipeline.proof_failed", success=False, pipeline=desc.name,
            error=f"the pipeline did not run clean over the description's rows: {proof.reason}",
            tasks=unclean, **({"nextflow_error": said} if said else {}),
            proof_run=str(records), proof_on=compute_env if proof.locus == "cluster" else "this machine",
            **({"job_id": proof.job_id, "run_dir": proof.run_dir} if proof.locus == "cluster" else {}),
            remedy=_proof_failure(proof, records, out_dir, compute_env, project_name))

    # THE DIRECTORY, written once: the files the proof ran, with the record, the page and
    # the manifest now carrying the proof, and the run's records beside them.
    record.proof = proof
    kept = with_proof(files, record)
    try:
        written = write_pipeline_dir(kept, out_dir, replaceable(out_dir, overwrite=overwrite))
    except PipelineRefusal as e:
        return refused(e.code, success=False, error=e.error, remedy=e.remedy, pipeline=desc.name)
    pipeline_proof.keep_run_records(proof, proof_dir, out_dir)
    there = {}
    if proof.locus == "cluster":
        # the directory that ran on the cluster says what it proved, like the one kept here
        stale = pipeline_proof.refresh_cluster_copy(
            project_name, compute_env, proof.run_dir,
            {rel: kept[rel] for rel in (RECORD_PATH, PAGE_FILENAME, MANIFEST_PATH)})
        there = {"job_id": proof.job_id,
                 "cluster_copy": (f"{proof.run_dir} holds the same files, its record and page now carrying the proof"
                                  if not stale else
                                  f"{proof.run_dir} holds the same files, but its record and page are the ones "
                                  f"written before the proof ran ({stale}); the proven directory is {written['dir']}")}

    return proven(
        "pipeline.built", success=True, pipeline=desc.name,
        dir=written["dir"], page=written["page"], record=written["record"], files=written["files"],
        run={"laptop": f"cd <a copy of {written['dir']}> && source {runtime['activate'] if runtime else '<nextflow>'} "
                       f"&& {RUN_LOCAL}",
             "cluster": f"cd <a copy of it on the cluster> && {RUN_HPC}",
             "with_the_agent": "run_production_pipeline(project_name, compute_env_name, pipeline, run_dir, "
                               "samplesheet=<your csv>)"},
        proof={"verdict": proof.verdict, "reason": proof.reason,
               "on": compute_env if proof.locus == "cluster" else "this machine", **there,
               "run_record": f"{written['dir']}/{proof.run_record}", "samples": proof.samples,
               "tasks": len(proof.tasks), "duration_s": proof.duration_s,
               "results_dir": f"{proof.run_dir}/results",
               "results": [r.model_dump() for r in proof.results]},
        stages=[{"name": s.name, "scope": s.scope, "command": bound_commands(record, s)[0], "env": s.env_name,
                 "image_digest": s.image_digest, "sized": s.resources.requested_by == "caller",
                 "measured": [{"task": t.name, "time": t.realtime, "peak_rss": t.peak_rss}
                              for t in proof.tasks_of(s.name)]}
                for s in record.stages],
        params=[{"name": p.name.lower(), "kind": p.value_kind, "default": p.default}
                for p in record.params if p.kind == "shared"],
        samplesheet_columns=[c.name for c in record.samplesheet.columns],
        example_rows=len(record.samplesheet.rows),
        scripts=[f"bin/{sc.name}" for sc in record.scripts],
        compute_env=compute_env or None, sif=sorted({s.sif_path for s in record.stages if s.sif_path}),
        notes=record.notes,
        replaced_previous_build=written["replaced_previous_render"], removed=written["removed"],
    )
