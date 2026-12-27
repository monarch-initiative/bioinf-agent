"""run_tools — a command in a HOST conda env, before the freeze.

verify_installation captures a custom version/help command per package; run_in_env is
the raw shell-in-env escape hatch. A command in the frozen image is `run_command`
(pipeline_tools).
"""
from __future__ import annotations

# IMPORT-BINDING: see workflow_tools.py — singletons go through `_ms.X`
# so test monkeypatching on mcp_server reaches us.
from agent import mcp_server as _ms
from agent.mcp_server import mcp  # FastMCP app, never monkeypatched
from agent.models.core_data import PipelineStep, default_step_tool
from agent.skills.outcomes import refused
from agent.skills import workspace as _workspace


def _inputs_refusal(inputs: list, code: str):
    """Refuse caller-supplied inputs BEFORE the command executes.

    The step record is constructed through PipelineStep after the run; inputs
    are the one channel the CALLER controls, so a relative path or an
    undeclared key would otherwise execute the whole command and then crash
    record construction — the run's outputs and rc all discarded.
    Same rules as the model (StepInput + core_data.violates_absolute_rule),
    asked early. Returns a refusal dict, or None when the inputs are clean."""
    from pydantic import ValidationError
    from agent.models.core_data import StepInput, violates_absolute_rule
    problems = []
    for i, item in enumerate(inputs or []):
        entry = {"path": item, "references": []} if isinstance(item, str) else item
        try:
            si = StepInput.model_validate(entry)
        except ValidationError as e:
            first = e.errors()[0]
            problems.append(f"inputs[{i}] ({item!r}): {first.get('msg')} "
                            f"at {'.'.join(str(x) for x in first.get('loc', ()))}")
            continue
        if violates_absolute_rule(si.path):
            problems.append(f"inputs[{i}]: relative path {si.path!r} — recorded steps "
                            f"require absolute paths (they must reproduce from any CWD)")
    if problems:
        return refused(code, error="; ".join(problems[:5]),
                       fix="Pass inputs as absolute paths — plain strings or "
                           "{path, references} dicts (no other keys).")
    return None


def _fresh_step_dir() -> str:
    """A new directory for one step's outputs under the scratch zone: the default
    watch_dir, and the command's working directory, when the caller named neither."""
    from datetime import datetime, timezone
    import uuid
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:6]
    return str(_workspace.scratch_dir("step_outputs", stamp))


@mcp.tool()
def verify_installation(
    env_name: str,
    package_name: str,
    check_command: str,
    pipeline_id: str = "",
) -> dict:
    """Run a custom version/help command inside the env to confirm a package
    installed correctly.

    Advisory: env_status does not require every package to have a verify
    record — `conda list --json` plus successful install_steps are the
    structural truth. Use this when you want to capture a custom check
    (e.g. `samtools --version` for a CLI tool) so it appears in the report
    next to that package.

    If pipeline_id is supplied, the result is cached in
    draft.verifications[package_name], the draft's record of what was checked on
    the host. It does not become the frozen image's evidence: the command freeze
    re-runs inside the shipped image is the install record's own verify, or the
    `evidence=` you hand to freeze."""
    result = _ms._env_mgr.verify(env_name, package_name, check_command)
    if pipeline_id:
        ok = _ms._pipeline_state.cache_verification(pipeline_id, package_name, {
            "verify_command": check_command,
            "verify_output":  result.get("output", ""),
        })
        result["pipeline_merge"] = (
            {"status": "cached", "pipeline_id": pipeline_id, "name": package_name}
            if ok else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return result


@mcp.tool()
def run_in_env(
    env_name: str,
    command: str,
    working_dir: str = "",
    timeout_seconds: int = 1800,
    inputs: list = [],
    watch_dir: str = "",
    pipeline_id: str = "",
    step: int = 0,
    tool: str = "",
    subcommand: str = "",
    purpose: str = "",
) -> dict:
    """Run an arbitrary shell command inside a conda environment. Always use absolute paths.

    inputs: list of files this step consumes. Each entry is either:
            - a plain string path: "/abs/path/to/file"
            - a structured dict:   {path: "/abs/path/to/run.R",
                                    references: ["/abs/path/data1.tsv", ...]}
              Use the dict form when an input is a script / config / wrapper that
              opens other files at runtime — the references are recorded with
              that input in the step.
    watch_dir: directory to snapshot before/after execution. New and modified files
               are returned as detected_outputs. Defaults to working_dir, and a
               watch_dir named without a working_dir is the working directory too;
               when neither is given the command gets a fresh directory under the
               scratch zone as both, so nothing is written beside its inputs. The
               directory used is returned as `watch_dir`.

    If pipeline_id is supplied, the command is appended to the install draft's
    pipeline_steps (returncode, runtime, inputs, detected outputs), which is how
    freeze learns that a command run here changed the env. Pass `step=N` to
    replace step N (for retries); default is append.

    Return keys: returncode, stdout, stderr, success, command, runtime_seconds,
                 inputs, detected_outputs, [pipeline_merge]."""
    # Gate only what would be RECORDED: without a pipeline_id no step record is
    # built, and an ad-hoc shell run has no shape contract to satisfy.
    if pipeline_id and (_bad := _inputs_refusal(inputs, "run_in_env.invalid_inputs")):
        return _bad
    step_dir = "" if (watch_dir or working_dir) else _fresh_step_dir()
    result = _ms._env_mgr.run_in_env(
        env_name, command,
        working_dir=working_dir or watch_dir or step_dir,
        timeout=timeout_seconds,
        inputs=inputs,
        watch_dir=watch_dir or working_dir or step_dir,
    )
    if result.get("code") == "env_manager.run_env_missing":
        # Refused before anything is recorded: a command that never ran is not a step.
        # A name that is a frozen image and no host env is run_command's.
        frozen = [k for k, rec in _ms._env_cache.all().items()
                  if isinstance(rec, dict) and rec.get("name") == env_name]
        if frozen:
            result["frozen_as"] = frozen
            result["remedy"] = (f"{env_name!r} is a frozen image with no host env: run the command inside "
                                f"it with run_command(env={env_name!r}, command=…)")
        return result
    result["watch_dir"] = watch_dir or working_dir or step_dir
    if pipeline_id:
        step_data = PipelineStep.produce(
            tool=tool or default_step_tool(command),
            subcommand=subcommand or None,
            purpose=purpose or None,
            command=command,
            returncode=result.get("returncode"),
            runtime_seconds=result.get("runtime_seconds"),
            resource_usage=result.get("resource_usage"),
            inputs=result.get("inputs", []),
            outputs=result.get("detected_outputs", []),
        )
        idx = _ms._pipeline_state.add_step(pipeline_id, step_data, replace_step=step)
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return result
