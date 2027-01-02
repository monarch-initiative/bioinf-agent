"""freeze_tools — the Layer-1 deliverable surface.

Three tools:
  freeze              — build (or adopt) the content-addressed, HPC-shippable
                        env image; emit ENV.html + attestation.json + recipe.yaml.
  verify_env_recipe   — rebuild from a recipe alone, check the digest converges.

freeze() is the biggest single tool in the codebase (~420 LOC) — it coordinates
the adopt-or-build decision tree, honesty contract checks, Apptainer delivery,
registry push, and three deliverable renderers. All its helpers live in
mcp_server.py (read via `_ms.X`) so this submodule stays purely a tool surface.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Optional

import yaml

# IMPORT-BINDING: see workflow_tools.py — singletons go through `_ms.X`
# so test monkeypatching on mcp_server reaches us.
from agent import mcp_server as _ms
from agent.mcp_server import mcp, StrList, OptStrList  # never monkeypatched
from agent.models import core_data as _core_data
from agent.models.core_data import ShippedBinary as _ShippedBinary
from agent.skills.backgroundable import backgroundable
from agent.skills import env_names as _env_names
from agent.skills.env_recipe import AUTHORS_METHODS as _AUTHORS_METHODS
from agent.skills.outcomes import proven, refused, broke, degraded
from agent.skills import workspace as _workspace


def _image_build_preflight():
    """The machine-level checks every image-producing tool makes anyway, hoisted so
    they can also run BEFORE a detached spawn.

    Disk first, then docker — the disk failsafe names a specific cleanup command,
    and a full disk with a live daemon should say "full disk". Both are cheap
    reads, so running them here AND in the body costs nothing and buys an
    instant, correctly-named refusal instead of a job that dies minutes later
    inside a log somebody has to go find.
    """
    return _ms._check_disk_failsafe() or _ms._check_docker_available()


def _name_refusal(*names: str) -> Optional[dict]:
    """The refusal for an environment name that cannot be a folder name, or None. The name
    is the environment's directory and the stem of every file of its record. A name that
    was left out is not judged: the environment's name is then made from its tools
    (`env_names`)."""
    for name in names:
        if name == "":
            continue
        why = _workspace.not_a_file_name(name, "environment name")
        if why:
            return refused("freeze.name_not_a_file_name", success=False, stage="name", name=name, error=why)
    return None


def _named_build_preflight(args: dict):
    """`_image_build_preflight`, after the names this call gives its environment, so a
    name that cannot be used is refused before anything is detached."""
    names = [args[key] for key in ("env_name", "pipeline_name", "name") if args.get(key)]
    return _name_refusal(*names) or _image_build_preflight()


def _image_tools(tools: list, version: str) -> list[tuple[str, Optional[str]]]:
    """What an image door's `tools` say the environment is for, as the naming rule reads
    it: each tool's name beside the version asked for. The rule puts a version in a name
    only for an environment of one tool, the tool the image is for."""
    return [(str(tool.get("name") or ""), version or None) for tool in tools if isinstance(tool, dict)]


def _validate_tools_in_image(image: str, platform: str, tools: list,
                             evidence: Optional[dict] = None) -> list[dict]:
    """Run each tool's evidence INSIDE `image` and return the verification rows
    env_honesty.check_build consumes: [{label, tool, check, rc, passed, out}].

    Serves the ADOPT path with the SAME probe the build path uses
    (env_freeze._conda_presence_check), run in the SAME way — so "adopted" and "built"
    are held to one contract rather than two, and an adopted image proves it carries
    the tool instead of being taken on the registry's word.

    Extracted rather than routed through freeze_from_image on purpose: that function
    keys its record by the image (not by this request, with the policy facets its key
    folds in), writes no hpc_delivery, and records no validation_locus — reusing it would
    quietly regress the adopt record's shape to buy code-sharing.

    `evidence` — a caller-authored command per tool. The synthesized probe is a
    conda-metadata presence check: it proves the package is IN the image and says
    nothing about whether it runs; authored evidence is how a caller earns more than
    presence.

    Caller-authored evidence is held to BOTH guards the agent-authored path uses,
    because it is agent-authored text: the cheap shape rule, and — load-bearing — the
    control-image experiment. A string rule cannot police a string author; `true ||
    samtools` walks through the shape rule and is caught by neither reading the string
    nor trusting it, but by running it somewhere the tool does not exist.
    """
    from agent.skills.container_build import package_commands_sh, parse_command_names
    from agent.skills.env_honesty import evidence_shape_violation
    from agent.skills.freeze_from_image import _command_word, _evidence_discriminates

    ev_map = {str(k): str(v) for k, v in (evidence or {}).items() if v}
    rows: list[dict] = []
    for tool in tools:
        authored = ev_map.get(tool, "")
        check = authored or _ms._env_freeze._conda_presence_check(tool)
        try:
            r = _ms._docker.run_in_container(image, check, platform=platform, timeout=300)
            rc = r.get("returncode", 1)
            out = (r.get("stdout") or r.get("stderr") or "")[:400]
        except Exception as e:
            rc, out = 1, f"{type(e).__name__}: {e}"
        row = {"label": tool, "tool": tool, "check": check,
               "rc": rc, "passed": rc == 0, "out": out}
        if authored:
            # The synthesized probe needs neither guard — nothing authored it and its
            # shape is ours. This one was typed by the agent, so it earns its standing
            # the same way freeze_from_image's does.
            # An evidence that invokes a command other than the package's name (the
            # package google-cloud-sdk ships `gcloud`), or imports its module (biopython
            # installs `Bio`), is held to the token rule with the commands and modules
            # the package ships in the image.
            aliases: list[str] = []
            word = _command_word(authored)
            if word and tool.lower() not in word.lower():
                try:
                    probe = _ms._docker.run_in_container(image, package_commands_sh(tool),
                                                         platform=platform, timeout=120)
                    aliases = parse_command_names(probe.get("stdout") or "")
                except Exception:
                    aliases = []
            row["tool_aliases"] = aliases
            row["shape_violation"] = evidence_shape_violation(authored, tool, aliases) or ""
            row["control"], row["control_note"] = (
                _evidence_discriminates(platform, authored) if rc == 0
                else ("not_applicable", "evidence did not pass"))
        rows.append(row)
    return rows


def _compact_freeze_response(out: dict) -> dict:
    """What the caller reads inline. The record on disk (EnvCache, attestation, ENV
    report) is complete; the response keeps every field but cuts the two that carry
    the record's bulk and that the next call never reads: each verification's
    captured banner/output down to its first lines, and the coverage clauses down to
    the ones that are not plainly checked (the summary line counts the rest)."""
    if not isinstance(out, dict):
        return out
    vs = out.get("verifications")
    if isinstance(vs, list):
        out["verifications"] = [_compact_verification(v) for v in vs]
    cc = out.get("contract_coverage")
    if isinstance(cc, dict) and isinstance(cc.get("clauses"), list):
        out["contract_coverage"] = {**cc, "clauses": [c for c in cc["clauses"]
                                                      if not (isinstance(c, dict) and c.get("status") == "checked")]}
    return out


#: The build-result fields that carry the record's bulk — the lock file text, the
#: resolved closure and the apt layer — kept for the record a successful freeze writes
#: and useless in a refusal, where they buried the one violation under a hundred
#: kilobytes the client could not even display.
_BUILD_BULK = ("lock_files", "resolved_packages", "system_packages")


def _build_for_return(br: object) -> object:
    """A failed build's result as the caller reads it inline: every field but the bulk,
    and in their place what was omitted and how much of it."""
    if not isinstance(br, dict):
        return br
    out = {k: v for k, v in br.items() if k not in _BUILD_BULK}
    omitted = {}
    lf = br.get("lock_files")
    if isinstance(lf, dict) and lf:
        omitted["lock_files"] = {str(n): len(c or "") for n, c in lf.items()}
    for k in ("resolved_packages", "system_packages"):
        v = br.get(k)
        if isinstance(v, (list, dict)) and v:
            omitted[k] = len(v)
    if omitted:
        out["omitted_for_size"] = omitted
    return out


def _compact_verification(v: object) -> object:
    if not isinstance(v, dict):
        return v
    v = dict(v)
    for key in ("banner", "out"):
        text = v.get(key)
        if isinstance(text, str) and len(text) > 300:
            lines = [ln for ln in text.splitlines() if ln.strip()]
            v[key] = "\n".join(lines[:3])[:300] + f" … [{len(text)} chars in the record]"
    return v


_NOT_FOUND_RE = re.compile(r"(?:bash|sh): line \d+: (\S+): command not found")
#: The programs a synthesized command cannot call in the build image: conda is never there,
#: and pip only inside the engine environment, which is on PATH only for an engine-coupled command.
_PACKAGE_MANAGERS = frozenset({"conda", "mamba", "micromamba", "pip", "pip3", "pipx"})


def _recorded_check_source(draft: object, tool: str, check: str) -> tuple[int, str]:
    """Where a tool's in-image check came from: (install step number, the key that holds
    it) when an install step recorded it as its verify command or evidence, else (0, "")
    — the check then came with `evidence=` or is the synthesized probe."""
    steps = (draft or {}).get("install_steps") if isinstance(draft, dict) else None
    for i, st in enumerate(steps or [], 1):
        if not isinstance(st, dict):
            continue
        for pkg in st.get("installed_packages") or []:
            im = (pkg.get("install_method") or {}) if isinstance(pkg, dict) else {}
            for key in ("verify_command", "evidence", "functional_evidence"):
                if check and im.get(key) == check and (not tool or pkg.get("name") in (tool, None)):
                    return int(st.get("step") or i), key
    return 0, ""


def _build_failure(br: dict, draft: object, conda_deps: list, rkey: str, adopt: dict, extra: dict) -> dict:
    """A failed container-native build as the caller must read it. A check the shape rule
    refuses is a refusal that names where the check was recorded, and a requested tool that
    nothing installs is one that names the installs on record; an image
    that BUILT and failed only its in-image evidence is an evidence failure, named as one
    with every contract violation in `error`; a failure inside the build keeps its stage and
    carries, for the two failures an agent keeps walking into, the change that ends them."""
    if br.get("code") == "env_build.evidence_shape":
        tool, check = str(br.get("tool") or ""), str(br.get("evidence") or "")
        step_n, key = _recorded_check_source(draft, tool, check)
        if step_n:
            source = f"install step {step_n}'s {key}"
            remedy = (f"this is the check install step {step_n} recorded for {tool} ({key}); pass "
                      f"evidence={{{tool!r}: '<command>'}} to freeze — caller-authored evidence replaces the "
                      f"recorded check — or re-run that install call with step={step_n} and a {key} of an honest "
                      f"shape (two are given in `error`)")
        else:
            source = "evidence="
            remedy = f"change the evidence= command for {tool} to an honest shape (two are given in `error`)"
        return refused("freeze.evidence_shape", success=False, stage=br.get("stage") or "evidence_preflight",
                       request_key=rkey, tool=tool, check=check, recorded_by=source,
                       error=str(br.get("error") or ""), remedy=remedy,
                       adopt_attempt=adopt, build=_build_for_return(br), **extra)
    if br.get("code") == "build.tool_not_installed":
        return refused("freeze.tool_not_installed", success=False, stage="route", request_key=rkey,
                       tools=br.get("tools") or [], installed=br.get("installed") or [],
                       error=str(br.get("error") or ""), remedy=str(br.get("remedy") or ""),
                       adopt_attempt=adopt, **extra)
    violations = [v for v in (br.get("honesty_violations") or []) if isinstance(v, dict)]
    if br.get("image_digest") and violations:
        return broke("freeze.evidence_failed", success=False, stage="evidence", request_key=rkey,
                     error=" | ".join(str(v.get("message") or v.get("invariant") or "") for v in violations)[:1500],
                     violations=violations,
                     verifications=[_compact_verification(v) for v in (br.get("verifications") or [])],
                     adopt_attempt=adopt, build=_build_for_return(br), **extra)
    hint = _build_failure_hint(br, draft, conda_deps)
    return broke("freeze.container_build_failed", success=False, stage="container_build", request_key=rkey,
                 adopt_attempt=adopt, build=_build_for_return(br), **({"hint": hint} if hint else {}), **extra)


def _build_failure_hint(br: dict, draft: object, conda_deps: list) -> str:
    """What to change, for a build that failed in a way the record explains: a solve of the
    tool's own name because no draft records its install, or a program a synthesized
    command called that the build image does not have."""
    stage = br.get("stage")
    if stage in ("declare", "declare_locked") and not draft:
        return ("no draft records how these tools were installed, so each name was solved as a conda package: "
                "open a draft (start_pipeline) and record the install with its pipeline_id, or pass conda "
                "specs in `tools`")
    if stage != "install":
        return ""
    m = _NOT_FOUND_RE.search(" ".join(str(x) for x in (br.get("error"), br.get("stderr")) if x))
    if not m:
        return ""
    prog = m.group(1).rsplit("/", 1)[-1]
    if prog in _PACKAGE_MANAGERS:
        return (f"`{prog}` is not in the build image: packages are declared with install_conda_packages or "
                "install_pip_package and the build solves them; a synthesized command carries only the tool's "
                "own build steps")
    if conda_deps:
        return (f"`{prog}` is on PATH only inside the engine environment, which a synthesized command does not "
                "see unless it is marked engine_coupled: true (synth_build); the finished image has it on PATH")
    return (f"`{prog}` is not in the build image: declare the package that provides it "
            "(install_conda_packages) before the synthesized step that calls it")


def _shipped_binary_entry(step: dict) -> dict:
    """One `shipped_binaries[]` record from a baked long-tail step, as the declared
    `ShippedBinary` shape. The baked command IS this tier's provenance; the per-tool
    SHIP assurance (verified/assurance/tier) is surfaced whenever the tier disclosed
    one — so the ENV report states HOW each shipped tool is anchored across ALL tiers,
    not just binary.

    Fields state absence explicitly rather than defaulting it (see `ShippedBinary`):
    `version` carries what the artifact ITSELF answered when its tier's version probe
    was run in the SHIPPED image (`captured_version`), and stays None when no probe
    was declared or the probe came back empty. None means "we did not capture it" —
    a reader must render it as absence, never scrape a number out of a banner to fill
    the hole. The dedicated probe keeps the version un-entangled from the evidence
    command: a version scraped from whatever the evidence happens to print means a
    stronger `functional_check` silently costs the version.

    `tool` (the PATH command) and `install_command` (the literal baked shell line)
    are DISTINCT keys with distinct meanings — one shared key renders a shell line
    under the label "tool". `purpose` is the human label; `step["tool"]` is carried
    from the generator that computed it."""
    prov = step.get("provenance") or {}
    return _ShippedBinary(
        tool=step.get("tool") or "",
        version=(step.get("captured_version") or "").strip() or None,
        provenance=step.get("purpose") or None,
        install_command=step.get("command") or None,
        tier=prov.get("tier") if prov.get("assurance") else None,
        verified=bool(prov.get("verified")) if prov.get("assurance") else None,
        assurance=prov.get("assurance") or None,
    ).model_dump()


def _recorded_checks(record: dict) -> dict[str, dict]:
    """A frozen record's verification row for each tool it checked."""
    return {str(v.get("tool") or ""): v for v in (record.get("verifications") or []) if isinstance(v, dict)}


def _answers_evidence(record: dict, evidence: Optional[dict]) -> bool:
    """Whether a frozen record answers a call that brings evidence. It does when, for every
    tool the caller wrote a check for, the record's own check was also run in an image
    without the tool and failed there. A record validated by the default probe, or by a
    check that was never put to that test, does not: its remedy is to freeze again with
    evidence, and this is that call."""
    rows = _recorded_checks(record)
    return all((rows.get(str(tool)) or {}).get("control") == _ms._env_honesty.CONTROL_DISCRIMINATING
               for tool, command in (evidence or {}).items() if command)


def _evidence_not_run(record: dict, evidence: Optional[dict]) -> dict:
    """The checks a call brought that a served record did not run: per tool, the command
    given and the one the record ran when it was frozen."""
    rows = _recorded_checks(record)
    return {str(tool): {"given": str(command), "record_ran": str((rows.get(str(tool)) or {}).get("check") or "")}
            for tool, command in (evidence or {}).items()
            if command and str(command) != str((rows.get(str(tool)) or {}).get("check") or "")}


@mcp.tool()
@backgroundable("pipeline_name", "env_name", "tools", preflight=_named_build_preflight)
def freeze(
    tools: StrList,
    env_name: str = "",
    pipeline_name: str = "",
    pipeline_description: str = "",
    version: str = "",
    platform: str = "linux-64",
    accel: str = "none",
    gated: bool = False,
    licenses: OptStrList = None,
    push_target: str = "",
    gpu_required: bool = False,
    cuda_version: str = "",
    pipeline_id: str = "",
    evidence: Optional[dict] = None,
) -> dict:
    """Freeze an env into a content-addressed, HPC-shippable artifact.

    The env-artifact primitive — adopt a pre-built BioContainer by
    digest when one exists, else build our own, and emit the Apptainer/HPC
    delivery contract. Steps:

      1. request_key (what was ASKED) → EnvCache lookup; a hit returns the
         record AS IT WAS FROZEN, with no re-solve: under the name it was frozen
         with (`other_name`, and `degraded`, when a name is passed and it is not
         that one), with the checks it ran then (`evidence_not_run` lists a check
         passed now that it did not run), and `degraded` when its own contract has
         an unobserved clause. A call that brings `evidence` for a tool the record
         validated only by the default probe is not a hit: the request is frozen
         again with that evidence under the record's own name, and the new record
         replaces the old one.
      2. content_digest (what was GOT): lock + source/binary/artifact hashes +
         platform + accel (from the draft when pipeline_id is given).
      3. ADOPT-or-BUILD:
         - pure conda + a published biocontainer → ADOPT it BY DIGEST (no build).
         - everything else → CONTAINER-NATIVE BUILD via env_freeze: install +
           validate IN the ship image (one generic bake, validated==shipped). Covers
           hand-installed tools (binary/jar/source/cargo/go/perl), pure conda, and
           pip/R — cross-arch too (built in-container; no host-arch conda-pack and no
           cross-arch refusal). A biocontainer is NOT adopted when the env has non-
           conda installs it can't represent (that would ship a different artifact).
           Gated builds must pass `licenses` (I13).
      4. HPC delivery is `stage_apptainer_image`: it builds the `.sif` on THIS
         machine (an adopted image pulled by digest; a built one from the
         `docker save` tarball) and ships the finished file; nothing is built
         or pulled on the head node. The returned `hpc_delivery` block carries
         the equivalent by-hand commands. A built image is also pushed when a
         default registry is configured or a push_target is passed; a push
         failure falls back to the tarball and is reported in push_status.
         Gated images are NEVER pushed (I13 — tarball-only).
      5. The record's files are written (ENV report, attestation, recipe), then
         EnvCache.register(request_key → record): the entry is what makes the
         request frozen.

    `tools` are the PRIMARY requested tools (e.g. ['samtools=1.21',
    'bwa=0.7.17']) — what biocontainer/mulled adoption matches on, NOT the full
    dependency closure. Returns {name, mode, image, image_digest, content_digest,
    request_key, hpc_delivery, cache_hit, …}.

    `env_name` is the environment's name: the folder its record is kept in, and
    what a pipeline stage writes as `env:`. Leave it out unless the user named the
    environment. It is then made from the tools, lower case and joined by `_`
    (`samtools`, `bwa_samtools`); when that name is another install's, one tool
    asked for at a version takes `samtools_1.21`, and anything else the next of
    `_v2`, `_v3`. The answer's `name` is the name to use. A name holds ONE install
    and nothing is written over it: a name you give that another install holds is
    refused (`freeze.name_taken`, with the name this install would be given), and
    so is a made name over 25 characters (`freeze.name_needed`: give a short one
    that says what the environment is for).

    `evidence` — OPTIONAL `{tool_name: command}`, honoured on BOTH the adopt and
    the build path. The default verification of a conda or pip tool is a
    conda-metadata presence probe: it proves the package is in the image, never
    that it RUNS, and the ENV report says so. Pass a command that exercises the
    tool on a real input and the record earns a functional claim instead —
    `{"samtools": "samtools sort /t.bam -o /o.bam && test -s /o.bam"}`.
    Authored evidence is held to the same two guards as `freeze_from_image`'s: the
    shape rule, and the control-image experiment (it must FAIL in a digest-pinned
    image that lacks the tool). A command that passes in both images is REFUSED —
    it would pass anywhere and proves nothing about what is being shipped.

    Reach for `background=True` on a large build (CUDA tools, ML/AI models, big
    release binaries) — the in-call time there routinely exceeds the watchdog
    window, and the deliverables (ENV.html / attestation / recipe) are written by
    the detached run exactly as they would be in-process.
    """
    _name_stop = _name_refusal(env_name, pipeline_name)
    if _name_stop:
        return _name_stop
    # The name the caller gave this environment, "" for none (`env_names`).
    given = pipeline_name or env_name
    # Disk-space failsafe: pre-check before building. Parallel freezes
    # piled buildkit intermediates to 80 GB / 92% capacity → infinite retry loop.
    # Refuse here with a diagnostic that names the cleanup command, BEFORE any
    # cache lookup or docker work. The threshold IS the concurrency safety:
    # parallel freezes that race for disk now refuse cleanly instead of wedging.
    _disk_refusal = _ms._check_disk_failsafe()
    if _disk_refusal:
        return _disk_refusal
    # Docker preflight: every path below (cache re-anchor's image-present probe,
    # adopt-by-digest, container-native build) needs a live daemon. Refuse ONCE
    # here with a correctly-named reason rather than let a missing daemon surface
    # as a raw FileNotFoundError (the cache re-anchor's docker inspect is an
    # unguarded subprocess) or a mislabeled 'container_build_failed'.
    _docker_refusal = _ms._check_docker_available()
    if _docker_refusal:
        return _docker_refusal
    parsed = _ms._freeze.parse_tools(tools)
    # The licenses surface has TWO entry points — the freeze()
    # `licenses=[...]` kwarg AND patch_pipeline({licenses, license_gated, …}) on
    # the draft. An agent that called patch_pipeline but did not
    # re-pass licenses on freeze() lands here with licenses=None, and without the
    # merge the I13 gate would refuse a build whose licenses ARE recorded.
    # Merge: caller's licenses wins if non-empty; else fall back to the
    # draft's. Same merge for `gated`: an explicit gated=True from the caller
    # wins; absent caller intent, the draft's license_gated promotes us into
    # gated mode (so I13 still fires, but with the licenses the agent recorded).
    _draft_for_merge = _ms._pipeline_state.get_draft(pipeline_id) if pipeline_id else None
    if isinstance(_draft_for_merge, dict):
        if not (licenses or []) and _draft_for_merge.get("licenses"):
            licenses = list(_draft_for_merge.get("licenses") or [])
        if not gated and bool(_draft_for_merge.get("license_gated")):
            gated = True
    # I13 EARLY GATE. The honesty contract already refuses a
    # gated build with empty licenses[] (`I13.gated_license_recorded` in
    # env_honesty), but only AFTER the docker build finishes — the user pays
    # 10-30 min of build time to learn the artifact will be refused. Refuse
    # here, before request_key/cache lookup/docker work, with the same shape
    # the contract uses so the error is structurally indistinguishable.
    if gated and not (licenses or []):
        return refused("freeze.gated_no_license", success=False, stage="i13_early_gate",
                honesty_violations=[{
                    "invariant": "I13.gated_license_recorded", "where": "licenses",
                    "message": "license_gated=true requires at least one entry in licenses[] "
                               "naming the license/terms the artifact is bound by. Pass "
                               "licenses=[…] on freeze() (or patch_pipeline before freeze)."}],
                violation_count=1)
    # Bind the MCP scalar accel/cuda_version to a proper Accelerator policy dict so
    # the honesty contract (I12) can actually check it. A draft-supplied accelerator
    # wins (richer record); when absent and the caller passed accel="cuda" but no
    # patch_pipeline(accelerator=…), we synthesize the minimum and let I12 catch any
    # missing required metadata (toolkit_version, runtime_probe, min_driver_version) —
    # the right failure mode is REFUSE-WITH-DIAGNOSTIC, not a vacuous pass. `accel`
    # must reach _check_accelerator, not only the cache key: otherwise `accel="cuda"`
    # on a draft with accelerator=None earns a "POLICY_CLEAN — I12 passed" badge
    # without I12 ever running.
    # Fetched BEFORE rkey so the cache key can include the policy facets
    # AND the install-record version fill (see parsed_filled).
    # Reuses _draft_for_merge (read above for the licenses merge) — same draft.
    draft = _draft_for_merge
    _draft_accel = draft.get("accelerator") if isinstance(draft, dict) else None
    effective_accel = _ms._synth_accelerator_from_request(accel, cuda_version, _draft_accel)
    # Fill version slots from the install record BEFORE computing the cache key,
    # so the key reflects what we'll actually adopt/build. An unfilled slot
    # (parsed=[(busco,None)] → `busco|linux/amd64|none`) lets two distinct envs
    # (busco==6.0.0 vs busco==5.8.3) collide on ONE cache key, and the second
    # freeze would return the FIRST's image — a wrong-version trust violation.
    parsed_filled = _ms._resolve_versions_from_install_record(parsed, draft)
    # request_key folds in gated, the accelerator-policy hash, and
    # the licenses set hash so policy-distinct artifacts don't collide on the cache
    # key. Platform is canonicalized inside request_key so conda-form ('linux-64')
    # and Docker-form ('linux/amd64') callers share ONE slot.
    rkey = _ms._freeze.request_key(
        [(n, v or "") for n, v in parsed_filled], platform, accel,
        gated=gated, accel_policy=effective_accel, licenses=list(licenses or []),
    )

    # Re-anchor the cache against reality: a hit is a CLAIM until we confirm the
    # image is still present in the docker daemon. An evicted image (or one a user
    # `docker rmi`'d) must not count as a hit — that hands back a stale record with
    # no rebuild and no report re-render. lookup_anchored turns it into a MISS so
    # the build path runs, materializes a fresh image, and re-renders every
    # deliverable. On hit we summarize the SBOM in the response only; the cached
    # record on disk keeps the full lists for env_report/attestation rendering.
    # AN UNPINNED TOOL MAKES THE KEY AMBIGUOUS, AND A HIT ON IT MUST SAY SO.
    #
    # The fill above resolves a version from the install record, which is what stopped
    # busco==6.0.0 and busco==5.8.3 colliding. It cannot resolve what was never
    # recorded: `run_install_command` derives no version, so its packages arrive here
    # as None, `request_key` renders the bare name, and TWO DIFFERENT VERSIONS PRODUCE
    # THE IDENTICAL KEY. Measured at HEAD — busco 6.0.0 and busco 3.0.2 both key to
    # `busco|linux/amd64|none`, so the second freeze is served the first's image.
    #
    # This is DISCLOSED rather than refused, because the artifact itself is honest: the
    # record carries the version freeze OBSERVED in the shipped image, and the ENV
    # report renders it as "requested (any) -> installed 0.7.19". Refusing would force
    # a rebuild to re-derive a fact the artifact already states correctly. The gap is
    # at the CALL: without this disclosure nothing tells the caller their request did
    # not pin, and an old artifact comes back looking like a fresh solve.
    unpinned = sorted(n for n, v in parsed_filled if not v)
    # The draft's install record is part of what the cached image must have been built
    # from: a fix installed on the host env after a build is a different env, under the
    # same request key.
    install_digest = _ms._freeze.install_record_digest(draft)
    cached = _ms._env_cache.lookup_anchored(rkey, _ms._container_build.image_present,
                                            install_record_digest=install_digest)
    if cached and unpinned:
        served = {}
        try:
            served = {b.tool: b.version for b in _core_data.shipped_binaries(cached)
                      if b.tool in unpinned and b.version}
        except Exception:
            served = {}          # an unreadable record is WELL_FORMED's business, not ours
        cached = {**cached, "unpinned_request": {
            "tools": unpinned,
            "served_versions": served,
            "note": (f"{', '.join(unpinned)} was requested without a version, so the cache "
                     f"key does not distinguish one version from another and this is a "
                     f"REUSE of a previously frozen artifact"
                     + (f" ({', '.join(f'{k} {v}' for k, v in sorted(served.items()))})"
                        if served else " (no observed version on the record)")
                     + ". Pin the version to guarantee which artifact you get; the ENV "
                       "report states the version actually shipped."),
        }}
    # A record keeps the name it was frozen under. A call that names the request
    # otherwise is answered with the record and that name; it is never frozen again
    # under the new one, which would leave the old name's files describing nothing.
    frozen_as = str((cached or {}).get("name") or "")
    other_name = bool(cached and given and frozen_as and frozen_as != given)
    if cached and not other_name and not _answers_evidence(cached, evidence):
        # The caller wrote a check for a tool this record validated only by the default
        # probe (or by a check never run against an image without the tool). Serving the
        # record would leave that check unrun under a green tag, so the request is frozen
        # again with it: the same path a first freeze takes, and the record's own key.
        cached = None
    if cached:
        # Orientation pointer on the REUSE-BY-HASH branch too —
        # a cache hit is still a freeze, so current_state must read ENV_FROZEN for
        # it. Best-effort; a pointer hiccup never fails a freeze.
        if pipeline_id:
            try:
                _ms._pipeline_state.set_frozen_pointer(pipeline_id, rkey)
            except Exception:
                pass
        # A hit hands back the record AS IT WAS FROZEN: its name, the checks it ran, and
        # the tag its own contract earns today. merge (not kwargs) so a business key
        # already in `cached` (e.g. request_key) can't collide with an explicit kwarg.
        contract = _ms._env_cache.contract_report(cached)
        fields = {**cached, **_ms._env_honesty.coverage_disclosure(contract),
                  "success": True, "cache_hit": True, "request_key": rkey}
        unrun = _evidence_not_run(cached, evidence)
        if unrun:
            fields["evidence_not_run"] = unrun
        if other_name:
            fields["other_name"] = {
                "asked": given, "frozen_as": frozen_as,
                "note": f"this request is already frozen under the name {frozen_as!r}, and that is the "
                        f"environment returned; nothing is named {given!r}. Name it {frozen_as!r} (or by "
                        f"its request_key) wherever a pipeline stage says `env:`."}
            return _ms._summarize_sbom_in_response(
                _compact_freeze_response(degraded("freeze.cache_hit_other_name", **fields)))
        if contract.unobserved:
            return _ms._summarize_sbom_in_response(
                _compact_freeze_response(degraded("freeze.cache_hit_unobserved", **fields)))
        return _ms._summarize_sbom_in_response(
            _compact_freeze_response(proven("freeze.cache_hit", **fields)))

    # A request-based FALLBACK anchor only. The authoritative content_digest is the
    # 'what was GOT' digest set per-branch below (the EnvBuild lock+longtail digest
    # for a build, the biocontainer manifest digest for an adopt) via
    # _ms._freeze.record_content_digest. A digest read from fields a live draft
    # lacks (packages[]/lock_sha256) collapses to one constant for every
    # container-native build — see record_content_digest's docstring.
    content_digest = _ms._freeze.compute_content_digest({
        "tools": sorted(f"{n}={v or ''}" for n, v in parsed),
        "platform": platform, "accel": accel,
    })

    name, _name_stop = _env_names.resolve(given, parsed_filled, rkey, _ms._env_cache,
                                          arg="pipeline_name" if pipeline_name else "env_name")
    if _name_stop:
        return _name_stop
    sif = f"{name}.sif"
    # The adopt lookup consumes `parsed_filled` (versions resolved from
    # install_steps[*].installed_packages above) — the same value that fed the
    # cache key, so the adopt-decision and the cache slot agree on what env
    # we're building. The install record is the trust anchor.
    adopt = _ms._biocontainers.resolve_biocontainer(parsed_filled)
    conda_lock_path = None
    shipped_binaries: list[dict] = []
    build_method = None
    validation_locus = "unknown"   # native | emulated | adopted — where we validated
    locus_advisory = ""
    env_recipe_dict = None         # the self-contained rebuild recipe (build path only)
    build_cd = ""                  # the EnvBuild content_digest (the authoritative build anchor)

    non_conda = _ms._freeze.non_conda_installs(draft) if draft else []
    # pipeline_steps that ran `pip install …` via run_in_env mutate the
    # env outside install_steps' structured surface — non_conda_installs misses
    # them, so the adopt gate would otherwise see "pure conda" and ship a
    # BioContainer that omits the pip install (e.g. a host-built pysam==0.24.0
    # replaced by a pysam==0.23.3 biocontainer).
    env_mutators = _ms._freeze.env_mutating_pipeline_steps(draft) if draft else []
    # BOTH doors. The line above closes run_in_env (-> pipeline_steps); this one
    # closes run_install_command (-> install_steps), which can land the same
    # adopt-a-container-that-lacks-the-tool violation. Keyed on whether the
    # mutation is ACCOUNTED FOR by
    # non_conda_installs or requested_conda_specs, not on the command alone — the
    # typed conda primitive also runs `conda install`, and firing on that would flip
    # every legitimate pure-conda adopt into a build.
    unaccounted = _ms._freeze.unaccounted_install_steps(draft) if draft else []
    has_env_mutations = bool(non_conda or env_mutators or unaccounted)
    can_adopt = bool(adopt.get("found") and adopt.get("image_by_digest") and not gated)

    # Registry push as a first-class delivery: an explicit push_target wins, else a
    # configured default registry (_ms.config docker.registry) auto-derives the ref so a
    # push happens with no per-call argument. Tarball→Apptainer stays the genuine
    # zero-_ms.config default (no registry configured → no push, no auth needed). Gated
    # artifacts are NEVER pushed (I13).
    default_registry = (_ms.config.get("docker", {}).get("registry") or "").strip()
    effective_push = _ms._effective_push_target(push_target, default_registry, name, version, gated)
    push_status = "not-configured"   # surfaced honestly: pushed / push-failed / skipped

    def _deliver_built(image):
        """docker-save tarball + registry push (when a target is configured) →
        Apptainer contract. Push failure falls back to the tarball but is reported,
        never silently swallowed."""
        nonlocal push_status
        idg = _ms._docker.image_digest(image)
        tar_path = _workspace.env_dir(name) / f"{name}.tar"
        save = _ms._docker.save_archive(image, tar_path)
        tball = save.get("tarball") if save.get("success") else None
        pushed = None
        if effective_push:
            tagged = _ms._docker._run(["docker", "tag", image, effective_push])["returncode"] == 0
            if tagged and _ms._docker._run(["docker", "push", effective_push], timeout=900)["returncode"] == 0:
                pushed, push_status = effective_push, f"pushed: {effective_push}"
            else:
                push_status = f"push-failed: {effective_push} (tarball fallback)"
        elif gated and (push_target or default_registry):
            push_status = "skipped: gated artifacts are never pushed (I13)"
        h = _ms._freeze.apptainer_delivery(mode="build", sif_name=sif, push_target=pushed,
                                       tarball=tball, gated=gated)
        return idg, tball, h

    if can_adopt and not has_env_mutations:
        # ADOPT — pure-conda env with a published biocontainer. The biocontainer
        # IS the artifact (provenance = its digest), so no conda-lock of our env.
        mode, image, image_digest, tarball = "adopt", adopt["image_by_digest"], adopt["digest"], None
        # ONE CONTRACT, not two. Adopt must NOT skip VALIDATED_IN_IMAGE on the theory
        # that the biocontainer's bytes are trusted by their published digest — that
        # answers the wrong question. The risk is never that bioconda lies about its
        # own bytes; it is that WE bound the wrong image, and only running the tool
        # catches that. Adopt is also the DEFAULT for pure-conda, i.e. the commonest
        # env this system produces, so it least of all can be the unvalidated path.
        #
        # Evidence is generated + run against the adopted image further down (where the
        # image has already been pulled for the SBOM), and check_build — the SAME contract
        # the build path answers to — is applied to the completed record.
        hpc = _ms._freeze.apptainer_delivery(mode="adopt", sif_name=sif,
                                         image_by_digest=adopt["image_by_digest"])
        # stays "unknown" until the in-image evidence has actually run (below), at which
        # point it takes the real native/emulated locus the build path records.

    else:
        # CONTAINER-NATIVE BUILD — the SINGLE build path (freeze does not
        # use conda-pack). env_freeze installs + validates IN the ship image
        # (one generic bake, validated==shipped), covering hand-installed tools
        # (binary/jar/source/cargo/go/perl), pure conda, and pip/R — cross-arch too
        # (build in-container, no host-arch conda-pack and no cross-arch refusal).
        # A biocontainer is not adopted when the env has non-conda installs it can't
        # represent (adopting would ship a different, unvalidated artifact).
        if can_adopt:
            if non_conda:
                _skipped = ("env has non-conda installs a biocontainer cannot represent "
                            f"({len(non_conda)} install_step(s))")
            else:
                _skipped = (f"env has {len(env_mutators)} pipeline_step(s) that mutated the env "
                            "(e.g. `pip install …` via run_in_env) — a biocontainer cannot "
                            "represent these")
            adopt = {**adopt, "skipped": _skipped}
        docker_platform = _ms.docker_platform(platform)
        conda_deps = _ms._freeze.requested_conda_specs(draft) if draft else []
        if not conda_deps and not non_conda:
            # no draft (or no recorded conda installs): treat the requested tools as
            # conda specs (the declarative pure-conda case).
            conda_deps = [f"{n}={v}" if v else n for n, v in parsed]
        br = _ms._env_freeze.build_env_image(
            draft or {}, name=name, version=version, conda_deps=conda_deps,
            primary_tools=[n for n, _ in parsed], platform=docker_platform,
            accelerator=effective_accel,
            license_gated=gated, licenses=licenses, redistributable=not gated,
            evidence=evidence)
        if not br.get("success"):
            # build_env_image refuses pip/r_install with no generator, a non-replayable
            # source, or any honesty-contract violation (incl. I13: a gated build needs
            # licenses[]). Surface it verbatim.
            #
            # Failure-path failsafe: when the failure happened INSIDE
            # docker (stages: start/declare/install/freeze — pre-docker refusals like
            # resolve/route/map_install leave no layers), it may have parked
            # intermediate buildkit layers that compound across freezes. Best-effort
            # prune ONLY when free disk is already approaching the failsafe threshold
            # (1.5x the hard floor) — on a healthy disk we keep buildkit cache for
            # fast iteration on the next retry. The prune outcome rides on the
            # response so the operator can see what was cleaned (or why nothing was).
            _DOCKER_STAGES = {"start", "declare", "declare_locked", "declare_pypi",
                              "install", "freeze"}
            extra = {}
            if br.get("stage") in _DOCKER_STAGES:
                try:
                    import shutil as _sh
                    free_gb = _sh.disk_usage(str(_workspace.workspace_root())).free / (1024 ** 3)
                except Exception:
                    free_gb = None
                soft_threshold = _ms._FREEZE_MIN_DISK_GB_DEFAULT * 1.5
                if free_gb is not None and free_gb < soft_threshold:
                    extra["buildkit_prune"] = _ms._prune_buildkit_after_failure()
                    extra["buildkit_prune"]["reason"] = (
                        f"free disk {free_gb:.1f} GB below soft threshold "
                        f"{soft_threshold:.0f} GB — pruning to avoid cascade")
            return _build_failure(br, draft, conda_deps, rkey, adopt, extra)
        mode, build_method, image = "build", "container-native", br["image"]
        image_digest = br["image_digest"]
        build_cd = br.get("content_digest", "")   # the real, unique, reproducible anchor
        validation_locus = br.get("validation_locus", "unknown")
        locus_advisory = br.get("locus_advisory", "")
        _, tarball, hpc = _deliver_built(image)   # docker-save tarball + Apptainer contract
        # record what shipped: each baked long-tail step (the command IS the provenance).
        # Each baked long-tail step (the command IS the provenance). A binary-tier
        # step also carries its install→ship assurance (verified/assurance) from
        # the integrity chain — surfaced so the artifact discloses whether each
        # shipped binary was checksum-verified (F1/F2), never conflating them.
        shipped_binaries = [_shipped_binary_entry(s) for s in br.get("longtail_steps", [])]
        # the SELF-CONTAINED rebuild recipe — everything build_env_image needs to
        # reproduce this env with no draft/agent (the verify-by-rebuild / CI artifact).
        # content_digest is the EnvBuild one (what a rebuild via build_env_image yields).
        env_recipe_dict = _ms._env_recipe.extract_recipe(
            draft, name=name, version=version, conda_deps=conda_deps,
            primary_tools=[n for n, _ in parsed], platform=docker_platform,
            accelerator=effective_accel,
            license_gated=gated, licenses=licenses, redistributable=not gated,
            content_digest=br.get("content_digest", ""),
            # ship the engine lock with the recipe — replay materializes the env
            # from these exact bytes, no solve. Eliminates the conda drift hole.
            conda_lock=br.get("lock_files") or None,
            # snapshot.debian.org timestamp the BUILDER + RUNTIME stages pinned
            # apt to — replay points at the same snapshot, same apt bytes.
            apt_snapshot=br.get("apt_snapshot") or "",
            # the SAME longtail_steps shipped_binaries is built from above, and the
            # same list emit_dockerfile bakes as `RUN <command>`: the transcript the
            # human recipe prints verbatim instead of re-authoring it per tier.
            built_commands=br.get("longtail_steps") or None)
        # A portable lock for the conda layer (the image digest is the real anchor), read
        # from the host environment the installs went into: the draft's own, else the one
        # `env_name` names. It is kept with the record, under the environment's name.
        host_env = str((draft or {}).get("conda_env") or "") or env_name
        if conda_deps and host_env:
            plats = [platform] if platform.startswith("linux") else ["linux-64", platform]
            cl = _ms._env_mgr.generate_lock(
                host_env, platforms=plats,
                out_path=str(_workspace.env_dir(name) / f"{name}.conda-lock.yml"))
            conda_lock_path = cl.get("lockfile") if cl.get("success") else None

    # Authoritative 'what was GOT' anchor: EnvBuild digest for a build, biocontainer
    # manifest digest for an adopt (request hash only as a last-resort fallback).
    content_digest = _ms._freeze.record_content_digest(
        mode, build_digest=build_cd, adopt_digest=adopt.get("digest", ""),
        fallback=content_digest)
    # Read the architecture OFF the shipped image, so `platform` (the request) has
    # something to be checked against — BUILT.platform. Both branches converge here,
    # which matters: the adopt path is the one that can bind an image of an
    # architecture nobody asked for, because resolve_biocontainer cannot express a
    # platform. `resolved: False` (image somehow not inspectable) records nothing
    # rather than guessing, and the clause reads that absence as UNOBSERVED.
    _arch = _ms._locus.image_arch(image)
    # And the same for the GPU claim — UNCONDITIONALLY, never only when a claim is
    # made. The comparison clause (POLICY_CLEAN.accelerator_observed reads a `none`
    # claim as NOT_APPLICABLE) is not the observation's only consumer: the ENV report
    # is, and a reader opens it to decide whether to request a GPU node. Skipping the
    # probe on a no-claim image lets the page say "the artifact claims no GPU
    # capability" over an image whose own package list carries a whole CUDA runtime.
    #
    # One `docker run` per freeze against a build that already takes minutes. Cheap
    # for a fact the artifact could not otherwise state at all.
    _accel = _ms._locus.image_accelerator(image)
    record = _ms._freeze.freeze_record(
        request_key=rkey, content_digest=content_digest, mode=mode,
        image=image, image_digest=image_digest, platform=platform, gated=gated,
        image_arch=_arch["arch"] if _arch["resolved"] else None,
        image_accelerator=_accel,
        conda_lock_path=conda_lock_path, tarball=tarball, hpc=hpc,
    )
    if build_method:
        record["build_method"] = build_method
    # A recipe ALWAYS exists, regardless of install path (an env is not a solved
    # component if no one can rebuild it). The BUILD path assembled env_recipe_dict
    # above; the ADOPT path's recipe is "pull this biocontainer by digest" — trivially
    # self-contained, so construct it here from the finalized content_digest.
    if env_recipe_dict is None and mode == "adopt":
        env_recipe_dict = _ms._env_recipe.extract_recipe(
            draft, name=name, version=version,
            conda_deps=[f"{n}={v}" if v else n for n, v in parsed],
            primary_tools=[n for n, _ in parsed], platform=platform,
            accelerator=effective_accel,
            license_gated=gated, licenses=licenses, redistributable=not gated,
            content_digest=content_digest,
            build_method="adopt", adopt_image=adopt.get("image_by_digest", image))
    # Always written: an empty list states that this image ships no agent-built
    # binary (an adopted biocontainer, or packages alone), which the contract reads
    # as NOT_APPLICABLE; an absent key is a record that predates the field, UNOBSERVED.
    record["shipped_binaries"] = shipped_binaries
    record["validation_locus"] = validation_locus
    # report inputs — all runtime-captured (from the BuildResult), so the env
    # report rendered from them can't be faked. Absent on the adopt path.
    record["name"] = name
    record["requested_tools"] = [n for n, _ in parsed]
    # DECLARED POLICY (submitter-asserted, NOT runtime-verified — the contract only
    # checks them for consistency, I12/I13). Recorded so the report can show them in
    # a clearly-separated, honestly-labelled section.
    record["licenses"] = list(licenses or [])
    # The accelerator policy on the record is the SAME object the honesty contract
    # was just evaluated against (effective_accel = draft.accelerator OR synthesized
    # from the MCP scalar args). The record's accelerator MUST agree with the policy
    # that gated the build/adopt, else the artifact and its claim diverge.
    record["accelerator"] = effective_accel
    if mode == "build":
        record["engine"] = br.get("engine", "none")
        record["conda_specs"] = br.get("conda_specs", [])
        record["verifications"] = br.get("verifications", [])
        record["resolved_packages"] = br.get("resolved_packages", [])
        record["system_packages"] = br.get("system_packages", [])
        record["push_status"] = push_status
    if mode == "adopt":
        # adopt_source — the biocontainer-resolver's output, preserved on the
        # record so the report can show the actual tag (human version, e.g.
        # samtools `1.21--h50ea8bc_0`) instead of just the manifest digest, and
        # so the install-commands section can render the `apptainer pull` that
        # produced this artifact. The digest in `image` is the only trust
        # anchor; the tag is provenance display.
        record["adopt_source"] = {
            "repo":            adopt.get("repo"),
            "tag":             adopt.get("tag"),
            "image_by_tag":    adopt.get("image"),
            "image_by_digest": adopt.get("image_by_digest"),
            "digest":          adopt.get("digest"),
        }
        # SBOM from the ADOPTED image (read via a throwaway container, same
        # 'read-from-the-image, can't-be-faked' ground truth the build path
        # captures from its build container). Without this, resolved_packages is
        # empty and the env report has nothing to show per tool but the shared
        # mulled image tag (`2d1a988…-0` on EVERY tool) — useless for citing a
        # version in a publication. With it, each requested tool resolves to its
        # HUMAN-READABLE conda version (samtools 1.21, bwa 0.7.17), consistent
        # across tools, plus the biocontainer's transitive + OS layers. Best-effort:
        # a docker/read failure leaves it empty and the report falls back to the tag.
        from agent.skills.container_build import ContainerBuild as _CB
        _adopt_platform = _ms.docker_platform(platform)
        try:
            record["resolved_packages"] = _CB.conda_sbom_from_image(image, _adopt_platform)
            record["system_packages"] = _CB.apt_sbom_from_image(image, _adopt_platform)
        except Exception:
            record["resolved_packages"] = record.get("resolved_packages", [])
            record["system_packages"] = record.get("system_packages", [])

        # VALIDATED_IN_IMAGE for the ADOPT path. An adopted env must not ship with
        # `verifications: []` — a tool nobody has ever run in it. "The biocontainer's
        # bytes are trusted by their published digest" answers the wrong question: the
        # risk is never that bioconda lies, it is that WE adopted the wrong image (a
        # mulled tag resolving to a package set that doesn't contain the tool). Running
        # the evidence is what catches that, and it is the same probe the build path
        # uses.
        #
        # Affordable: the pull is already paid for by the SBOM reads above, and the
        # marginal cost is ~0.25s per tool. The fast path stays fast.
        record["verifications"] = _validate_tools_in_image(
            image, _adopt_platform, [n for n, _ in parsed], evidence=evidence)
        # REFUSE, never degrade, on caller-authored evidence that proves nothing —
        # the same ruling `env_build` makes on the build path. We RAN the control
        # experiment and it came back negative; that is not missing information, it
        # is information. Only authored rows carry `control`, so a synthesized probe
        # can never trip this.
        _vacuous = [f"{v['tool']}: {v['check']!r} — {v.get('control_note','')}"
                    for v in record["verifications"] if v.get("control") == "vacuous"]
        _malformed = [f"{v['tool']}: {v['shape_violation']}"
                      for v in record["verifications"] if v.get("shape_violation")]
        if _vacuous or _malformed:
            return broke(
                "freeze.authored_evidence_rejected", success=False,
                verifications=record["verifications"],
                error="the evidence passed to `evidence=` cannot prove this image "
                      "carries the tool" + (
                          "; it passes in a control image WITHOUT the tool too: "
                          + "; ".join(_vacuous) if _vacuous else "")
                      + ("; malformed: " + "; ".join(_malformed) if _malformed else "")
                      + ". Give a command that RUNS the tool on an input and fails "
                        "when the tool is absent, or omit `evidence=` to fall back to "
                        "the synthesized presence probe (which is weaker, and the "
                        "record will say so).")
        # A real locus now — the evidence genuinely ran somewhere. `validation_locus:
        # "adopted"` was the honest name for "we validated nowhere"; with evidence it
        # would be a lie by omission (native vs emulated decides whether timings mean
        # anything), so it takes the same value the build path records.
        record["validation_locus"] = _ms._locus.detect_locus(_adopt_platform)["locus"]

    # IDENTITY DISCLOSURE: what each requested tool says it IS, read from the
    # registry the shipped package actually came from (matched via the in-image SBOM).
    # Agent-asserted, best-effort — a probe miss yields self_description=None and NEVER
    # fails a freeze; the record's ToolIdentity shape is enforced at register.
    from agent.skills import tool_identity as _ti
    try:
        # A tool installed from a non-registry tier (binary/source/jar/cargo/go/perl) is not
        # its own provider in the SBOM closure — pass those so capture() gives them honest
        # silence instead of a same-named transitive dep's identity.
        _nonreg = [p.get("name", "") for p in
                   (_ms._freeze.non_conda_installs(draft) if draft else [])]
        record["tool_identities"] = _ti.capture(
            record.get("requested_tools") or [], record.get("resolved_packages") or [],
            nonregistry_tools=_nonreg)
    except Exception:
        record["tool_identities"] = []
    # Carry the disclosure into the machine recipe too, so a rebuild's context ("what
    # this is") travels with the reproduction bytes. Extra key; ignored by rebuild.
    if isinstance(env_recipe_dict, dict):
        env_recipe_dict["tool_identities"] = record["tool_identities"]
        # Carry the OBSERVED SBOM (what actually shipped) beside conda_deps (the rebuild
        # INPUTS) so the machine recipe is self-describing about its installed contents,
        # not only how to reconstruct them. Named `resolved_packages` to match the
        # EnvCache record's OBSERVED-closure key — NOT `installed_packages`, which would
        # collide with `install_steps[].installed_packages` (the parsed REQUEST pin).
        # Descriptive; rebuild ignores.
        env_recipe_dict["resolved_packages"] = record.get("resolved_packages") or []
        env_recipe_dict["system_packages"] = record.get("system_packages") or []

    # ==== THE CONTRACT — on the COMPLETED record, for BOTH modes ====================
    # It runs HERE, not at the adopt/build decision, because BUILT / VALIDATED_IN_IMAGE /
    # POLICY_CLEAN / WELL_FORMED read image + verifications + accelerator + licenses +
    # tool_identities, and the last of those only land once the record is assembled —
    # gating earlier checks a record that does not exist yet.
    #
    # This holds for the BUILD path too, not only the adopt path: the contract check
    # inside `env_build.run()` evaluates the BUILD RESULT — a different dict, assembled
    # before this one — so every field added during record assembly (shipped_binaries,
    # tool_identities, the merged accelerator policy, the licenses) is checked only here.
    #
    # Checking the registered bytes is also what makes the check total: `register` asserts
    # SHAPE, `lookup_verified` asserts the CONTRACT at serve time, and the write path
    # asserts it too — so a record on disk is never one the serving path refuses.
    # The install record this image was built from, for the next lookup to compare.
    record["install_record_digest"] = install_digest
    contract = _ms._env_honesty.evaluate_build(record)
    if contract.violations:
        if mode == "adopt":
            return refused("freeze.adopt_honesty", success=False, stage="adopt_honesty",
                           request_key=rkey, adopt_attempt=adopt,
                           honesty_violations=contract.violations,
                           violation_count=len(contract.violations),
                           verifications=record.get("verifications"))
        return refused("freeze.build_honesty", success=False, stage="build_honesty",
                       request_key=rkey,
                       honesty_violations=contract.violations,
                       violation_count=len(contract.violations),
                       verifications=record.get("verifications"))
    # The record's files, rendered PURELY from the verified record (they cannot be faked),
    # then the registration: the ENV report, the in-toto/SLSA attestation and, for EVERY
    # install path (build / adopt), the build recipe in both forms:
    #   {name}.recipe.yaml  — machine-readable, self-contained; verify_env_recipe rebuilds it
    #   {name}.recipe.md    — human-readable, the runnable command sequence for a hand rebuild
    # A frozen env is only a "solved component" if anyone can reproduce it; the recipe is
    # that guarantee, so it is never optional.
    files = [
        ("env_report", f"{name}.ENV.html", lambda: _ms._env_report_html.render_env_report_html(record)),
        ("attestation", f"{name}.attestation.json",
         lambda: json.dumps(_ms._attestation.build_attestation(
             record, base_image=_ms._BASE_IMAGE if mode == "build" else ""), indent=2)),
    ]
    if env_recipe_dict:
        from agent.skills import env_recipe_render as _err
        files += [
            ("recipe", f"{name}.recipe.yaml", lambda: yaml.safe_dump(env_recipe_dict, sort_keys=False)),
            ("recipe_md", f"{name}.recipe.md", lambda: _err.render_recipe_markdown(env_recipe_dict, record)),
        ]
    try:
        written = _ms._freeze.commit(_ms._env_cache, rkey, record, _workspace.env_dir(name), files)
    except _ms._freeze.NameTaken as lost:
        # Another freeze took the name while this one ran. The archive and the lock this
        # one wrote under the name are not that install's, so they go: its record then
        # falls back to the image it pins.
        for written_here in (tarball, conda_lock_path):
            if written_here:
                Path(str(written_here)).unlink(missing_ok=True)
        return _env_names.taken(name, lost.held_by, arg="pipeline_name" if pipeline_name else "env_name")
    report_html_path, attestation_path = written["env_report"], written["attestation"]
    recipe_path, recipe_md_path = written.get("recipe"), written.get("recipe_md")
    # Orientation pointer: tie this frozen env back to its draft
    # so current_state re-earns ENV_FROZEN. Best-effort; never fails a freeze.
    if pipeline_id:
        try:
            _ms._pipeline_state.set_frozen_pointer(pipeline_id, rkey)
        except Exception:
            pass

    # THE OUTCOME IS EARNED FROM THE REGISTERED RECORD, NOT FROM "WE GOT THIS FAR".
    # The contract already passed (we would have refused above), so this asks the second
    # question a pass/fail gate cannot: how much did it actually LOOK at? A clean contract
    # with an UNOBSERVED clause is `degraded`, not `proven` — same artifact, same
    # registration, honest tag. See env_honesty.coverage_outcome for why the rule is
    # structural (unobserved clauses) and not what the evidence did (ran or found).
    # merge (not kwargs) — `record` is a build result that may already carry a
    # `success` key; a dict-literal merge makes the explicit values last-wins
    # instead of a kwarg collision. `contract` is the SAME evaluation that gated the
    # register above — the tag and the gate cannot disagree because there is one walk.
    _fields = {**record, **_ms._env_honesty.coverage_disclosure(contract),
               "success": True, "cache_hit": False, "adopt_attempt": adopt}
    if contract.unobserved:
        out = degraded("freeze.built_unobserved", **_fields)
    else:
        out = proven("freeze.built", **_fields)
    out["env_report_html"] = report_html_path
    out["attestation"] = attestation_path
    out["env_recipe"] = recipe_path
    out["env_recipe_md"] = recipe_md_path
    if locus_advisory:
        out["locus_advisory"] = locus_advisory   # actionable, e.g. "enable Rosetta…"
    # Summarize the bulky SBOM in the live response only. The full SBOM lives
    # in the EnvCache record (registered above) and in environments/{name}/{name}.ENV.html
    # / .attestation.json — both rendered from the full record before this
    # summarization fires. ~10-15k tokens of SBOM rows eliminated per response
    # with zero loss of accessible information (the agent Reads the HTML when
    # it wants the full SBOM).
    return _compact_freeze_response(_ms._summarize_sbom_in_response(out))


@mcp.tool()
def verify_env_recipe(recipe_path: str) -> dict:
    """Rebuild an env FROM ITS RECIPE ALONE (environments/{name}/{name}.recipe.yaml, written by
    freeze) and check it reproduces the recorded content_digest. The recipe is self-
    contained — it carries the conda specs + every non-conda install_method (synthesized
    commands + provenance + commit, jar/binary/source/...), so this rebuild uses NO
    draft / agent / pipeline-state.

    WHAT IT DOES DEPENDS ON HOW THE ENV WAS BUILT — three methods, three behaviours, and
    the tool SAYS which one it took rather than reporting them all the same way:
      • container-native-build — a real rebuild in a container + content_digest compare.
      • adopt — `docker pull` + registry-manifest-digest compare. Content-addressed
        identical bytes, NOT a from-source rebuild.
      • authors-dockerfile — REFUSED, and nothing runs. A Dockerfile build is not
        bit-reproducible (apt mirrors, timestamps, upstream tags all move), so digest
        convergence would fail for a CORRECT recipe. Declining is right; passing it off as
        a check is not, so this returns `refused` with success=False.

    WHAT A MATCH PROVES (precisely — no overclaiming):
      • COMPLETENESS — the recipe is self-contained (rebuild from it alone succeeds).
      • LOCAL DETERMINISM / CONVERGENCE — every layer that is actually re-executed yields
        the same content_digest.
    IT DOES NOT PROVE THE CONDA SOLVE CONVERGED. When the recipe carries a `conda_lock`
    the replay runs `pixi install --locked` — no solve, no channel consultation — so that
    layer is identical BY CONSTRUCTION. Replaying the lock is the right design — it is
    what makes the rebuild immune to bioconda drift — but it is not evidence that the
    solve converges.

    It also does NOT prove cross-machine reproducibility (different base cache / network /
    docker) or independent-party tamper-evidence — those are this SAME rebuild run
    ELSEWHERE (CI, a colleague) + signing. The recipe ENABLES them; this verifies the
    necessary local conditions. Requires Docker. Returns {success, content_digest_match,
    rebuilt/expected content_digest, proves, honesty_violations}."""
    import yaml as _yaml
    try:
        with open(recipe_path) as fh:
            recipe = _yaml.safe_load(fh)
    except Exception as e:
        return refused("freeze.recipe_load_failed", success=False,
                       error=f"could not load recipe {recipe_path!r}: {e}")
    if not isinstance(recipe, dict) or not recipe.get("name"):
        return refused("freeze.recipe_invalid", success=False,
                       error="not a valid env recipe (missing name)")

    # Verify the way the recipe was BUILT — a generic container-native rebuild only
    # reproduces a container-native env. For adopt / authors-dockerfile recipes it would
    # produce a DIFFERENT image and falsely report 'not reproduced'; branch instead.
    method = recipe.get("build_method") or "container-native-build"
    expected = recipe.get("content_digest") or ""
    if method == "adopt":
        # An adopt env's contract IS the published manifest digest — re-pull the image
        # by digest and confirm it still resolves to the recorded digest (no build).
        img = recipe.get("adopt_image") or ""
        if not img:
            # A LOCAL image is the usual reason: it was never pulled from a registry, so
            # there is no reference to re-pull and nothing this check could compare.
            local = recipe.get("image_origin") == "local"
            return refused("freeze.recipe_adopt_no_image", success=False,
                           image_origin=recipe.get("image_origin") or "",
                           error=("this env adopted a local image whose build the record did "
                                  "not observe: it has no registry digest to re-pull and no "
                                  "recorded build to re-run, so nothing can be verified here. "
                                  "To get a verifiable record, build it with "
                                  "build_env_from_authors_recipe (patches= for any fix the "
                                  "Dockerfile needs)" if local else
                                  "adopt recipe has no adopt_image to re-pull"))
        pull = subprocess.run(["docker", "pull", img], capture_output=True, text=True, timeout=1800)
        # The REGISTRY MANIFEST digest — the thing `expected` actually is (an adopt's
        # content_digest is the biocontainer's published manifest digest, visible right
        # there in `adopt_image: repo@sha256:…`). NEVER the daemon's LOCAL `{{.Id}}`:
        # under the containerd snapshotter the two coincide, but on a classic overlay2
        # daemon `.Id` is the config blob digest — a comparison against it passes or
        # fails by accident of one machine's docker config.
        got = _ms._container_build.registry_manifest_digest(img)
        match = bool(expected) and got == expected
        rf = dict(success=pull.returncode == 0, content_digest_match=match,
                  rebuilt_content_digest=got, expected_content_digest=expected,
                  proves="ADOPT: the biocontainer re-pulls to the recorded manifest digest "
                         "(content-addressed — identical bytes). Not a from-source rebuild.")
        return proven("freeze.recipe_verified", **rf) if match else broke("freeze.recipe_not_reproduced", **rf)
    if method in _AUTHORS_METHODS:
        # NOT VERIFIED — and it must not be tagged as though it were. This returned
        # `proven(success=True, content_digest_match=None)` for a check that runs NOTHING:
        # an agent branching on `success` concludes the recipe was verified, and the only
        # tell is a None buried in a sibling key. Declining to rebuild is right (a
        # Dockerfile build is not bit-reproducible — apt mirrors, timestamps and upstream
        # tags all move — so digest convergence would fail for a CORRECT recipe and emit a
        # false 'not reproduced'). Declining is not the same as passing, and `refused` is
        # the tag that exists for exactly this.
        ds = recipe.get("dockerfile_source") or {}
        pin = ds.get("commit") or ""
        missing = [n for n, v in (("repo", ds.get("repo")), ("commit", pin)) if not v]
        # The patches the build applied to the pinned source. A rebuild from the commit
        # alone builds a different Dockerfile; the explanation has to say so, with the count.
        patches = [p for p in (ds.get("patches") or []) if isinstance(p, dict)]
        n_patches = len(patches)
        return refused(
            "freeze.recipe_verify_unavailable", success=False, content_digest_match=None,
            expected_content_digest=expected,
            verifiable=not missing,
            patches_recorded=n_patches,
            error=(f"this recipe cannot be verified by rebuild: its source is unpinned "
                   f"(missing {', '.join(missing)}), so there is nothing to rebuild FROM"
                   if missing else
                   "an authors-Dockerfile build is not bit-reproducible, so digest "
                   "convergence cannot prove it — no check was run"),
            proves="NOTHING WAS VERIFIED HERE. To reproduce by hand: re-run "
                   f"build_env_from_authors_recipe(repo={ds.get('repo') or '?'!r}, "
                   f"ref={pin or '?'!r}"
                   + (f", recipe={ds['recipe_path']!r}" if ds.get("recipe_path") else "")
                   + (f", build_args={ds['build_args']!r}" if ds.get("build_args") else "")
                   + (f", patches=<the {n_patches} recorded patch"
                      f"{'es' if n_patches != 1 else ''}>" if n_patches else "")
                   + ") and compare the tools' evidence output."
                   + (f" The {n_patches} recorded patch{'es' if n_patches != 1 else ''} "
                      f"(dockerfile_source.patches: "
                      + ", ".join(str(p.get("file") or "?") for p in patches)
                      + ") would have to be re-applied to the pinned source first — the "
                        "Dockerfile that was built is the commit plus those edits."
                      if n_patches else "")
                   + " A generic conda rebuild does not apply to this env.")

    res = _ms._env_recipe.rebuild_from_recipe(recipe)
    # Outcome is runtime-conditional: only a rebuild that SUCCEEDED and converged
    # to the same content digest is `proven`. A failed build or a digest mismatch
    # (local drift — the recipe didn't reproduce) is `broke`, not a green tag.
    verified = bool(res.get("success") and res.get("content_digest_match"))
    _rf = dict(
        success=res["success"],
        content_digest_match=res["content_digest_match"],
        rebuilt_content_digest=res["rebuilt_content_digest"],
        expected_content_digest=res["expected_content_digest"],
        proves=res["proves"],
        build_stage=res["build"].get("stage"),
        honesty_violations=res["build"].get("honesty_violations"),
    )
    if verified:
        return proven("freeze.recipe_verified", **_rf)
    return broke("freeze.recipe_not_reproduced", **_rf)


@mcp.tool()
@backgroundable("name", "image", preflight=_named_build_preflight)
def freeze_from_image(
    image: str,
    tools: list,
    name: str = "",
    version: str = "",
    platform: str = "linux/amd64",
    gated: bool = False,
    licenses: OptStrList = None,
    evidence_timeout_s: int = 300,
) -> dict:
    """Freeze an env from an EXISTING image — the authors' OWN published image — instead
    of reconstructing it from conda/pip. This is the executor for the authors-recipe-first
    path (route via resolve_tool's `author_image` tier): a human handed a tool that ships
    its own image would USE it, and so does the agent, as a first-class primitive.

    The honesty contract is UNCHANGED — the image earns its registration:
      BUILT (image+digest resolve) · VALIDATED_IN_IMAGE (each tool's evidence RUNS green
      in the image, no echo/print cheats) · POLICY_CLEAN (I12/I13). VALIDATED_IN_IMAGE is
      the guard the Talos reconstruction slipped past — so `tools[*].evidence` must RUN the
      tool (shell out on real inputs), not merely import it.

    THE IMAGE IS ADOPTED, ITS BUILD IS NOT CLAIMED. The record states where the image came
    from as the freeze observed it (`image_origin`): `registry` — pulled from a registry
    and pinned by its manifest digest, which anyone can re-pull; `local` — a tag that was
    already in the local daemon with no registry digest, so its build was not observed and
    the record says so. An image you built outside the record is adopted with its build
    unobserved; nothing here accepts a build method or a Dockerfile source from the
    caller, because those are observations only the build that made them can write. To
    build from the authors' Dockerfile — including a fix the Dockerfile needs — use
    build_env_from_authors_recipe(patches=…), which records the build and the fix together.

    `tools`: [{name, evidence}] — evidence is a command that exercises the tool in-image
    and exits 0, without modifying the image (a write into its system paths or a package
    install is a patch, not evidence); `evidence_timeout_s` (default 300, at most 1800) is how long it may take,
    for a tool that is slow to start, and is recorded with each verification. Evidence
    that fails because the command is not there comes back with `where`: the image's PATH
    and every executable or console script carrying the tool's name — name that command
    next (it counts as the tool's own command for the evidence, however it is spelled), or
    `inspect_image` to look further. Writes the four Layer-1 deliverables
    (ENV.html, attestation.json, recipe.yaml, recipe.md) rendered PURELY from the verified
    record. Docker required.

    `version` is the version you were ASKED for of the first tool in `tools` (the tool the
    image is for). The ENV report sets it beside the version that tool states itself and
    flags a difference. It is a label, never the record's identity: the record's
    `request_key` is the image as given (`image:<image>|<platform>|none`), so an install
    that asks for a package by version is never answered with this image, and freezing the
    same image again replaces this record and no other.

    `name` is the environment's name; leave it out unless the user named the environment.
    It is then made from the tools' names as `freeze` makes one (`exomiser`; `_<version>`
    or `_v2` when that name is another install's), and the answer's `name` is the name to
    use. A name holds ONE install: a name another install holds is refused
    (`freeze.name_taken`), and so is a second name for an image that is already frozen
    (`freeze.frozen_under_another_name`)."""
    _stop = _name_refusal(name) or _image_build_preflight()
    if _stop:
        return _stop
    from agent.skills import freeze_from_image as _ffi
    name, _stop = _env_names.resolve(name, _image_tools(tools, version),
                                     _ms._freeze.image_request_key(image, platform), _ms._env_cache)
    if _stop:
        return _stop
    return _compact_freeze_response(_ffi.freeze_from_image(
        image=image, tools=[dict(t) for t in tools], name=name, version=version,
        platform=platform,
        gated=gated, licenses=list(licenses or []),
        evidence_timeout_s=evidence_timeout_s,
        env_cache=_ms._env_cache,
        env_dir=_workspace.env_dir(name)))


@mcp.tool()
def inspect_image(
    image: str,
    command: str,
    platform: str = "linux/amd64",
    timeout_s: int = 120,
) -> dict:
    """Look inside a container image before writing evidence for it: run ONE read-only
    command in `image` (the authors' published image, or one a build here produced) and
    return what it printed. Where the binary lives, which console scripts the package
    installed, what `--help` prints and how long it takes — read off the image rather than
    guessed. Query-only: registers nothing, records nothing, and is not a step of any
    workflow; the image is pulled if it is not local (the pull freeze_from_image would
    make anyway). `timeout_s` at most 600.

    Returns proven `inspect_image.ran` with `rc` (the command's own exit code; non-zero is
    an answer, not a failure) and `out`; broke `inspect_image.image_unavailable` when the
    image cannot be pulled. Docker required."""
    _stop = _image_build_preflight()
    if _stop:
        return _stop
    from agent.skills import freeze_from_image as _ffi
    return _ffi.inspect_image(image=image, command=command, platform=platform, timeout_s=timeout_s)


@mcp.tool()
@backgroundable("name", "repo", preflight=_named_build_preflight)
def build_env_from_authors_recipe(
    repo: str,
    tools: list,
    name: str = "",
    recipe: str = "",
    ref: str = "",
    version: str = "",
    platform: str = "linux/amd64",
    build_args: dict = {},
    patches: list = [],
    gated: bool = False,
    licenses: OptStrList = None,
    evidence_timeout_s: int = 300,
) -> dict:
    """Build an env image from the tool's OWN container recipe (their Dockerfile), then
    freeze it. The declarative executor for resolve_tool's `authors_recipe` tier — the
    path taken when the authors' recipe installs pieces a conda/pip reconstruction would
    silently DROP (compiled/vendored/system/binary deps; the completeness gate in
    authors_sources). A human would follow the authors' guide rather than reconstruct;
    this does the same.

    Clones `repo` (a GitHub 'owner/repo', a full git URL, or a `file://` local mirror) at
    `ref` (PIN a tag/commit — a bare default branch drifts), `docker build`s its `recipe`
    for `platform`, then hands the built image to freeze_from_image (honesty contract +
    deliverables). `recipe` is repo-relative (`docker/Dockerfile`); left empty it is the
    checkout's one recipe — a root Dockerfile/Containerfile, else the single one below the
    root — and a checkout with several refuses (`authors_recipe.recipe_ambiguous`) listing
    them, as does a `recipe` that is not there (`authors_recipe.recipe_not_found`), so no
    build runs against a file the repository lacks. resolve_tool's `authors_recipe`
    assessment names the path it found. A build that dies of memory comes back with
    `cause: out_of_memory` and the Docker VM's size. `tools`: [{name, evidence}] — evidence must RUN each
    tool in-image. The recipe records the pinned source — repo, resolved commit, Dockerfile
    path, build args, and every patch — so the build is reproducible.

    `patches`: [{file, find, replace, reason}] — the honest way to fix an authors' recipe
    that does not build as published (a Dockerfile missing `git`, a moved download URL).
    Each patch is one exact substitution applied to the checkout after the pinned ref is
    checked out and before `docker build`: `find` must occur EXACTLY once in `file`
    (zero → refused `authors_recipe.patch_no_match`; several → `authors_recipe.patch_ambiguous`,
    widen `find` until it names one place). The fix is recorded WITH the build — file,
    find, replace, reason, the file's sha256 before and after — in the recipe, the
    attestation and the ENV report, so the record never claims an unmodified Dockerfile
    and a rebuild knows what to re-apply. Patch only what the build needs and say why in
    `reason`; building a patched copy by hand and freezing the result would instead adopt
    an image whose build nothing observed. `evidence_timeout_s` (default 300, at most 1800)
    is how long each evidence command may take; evidence that finds no such command comes
    back with `where` the tool's name occurs in the built image. Docker + git (+ network
    for a remote repo) required.

    `name` is the environment's name; leave it out unless the user named the environment.
    It is then made from the tools' names as `freeze` makes one, and the answer's `name`
    is the name to use. A name holds ONE install: building the same `repo` at the same
    `ref` again replaces its own record, and a name that another install holds (another
    repository, or this one at another `ref`) is refused (`freeze.name_taken`)."""
    # Guard BEFORE the git clone (which happens inside build_from_authors_recipe),
    # so a docker-down machine is told "docker unavailable", never "clone failed".
    _stop = _name_refusal(name) or _image_build_preflight()
    if _stop:
        return _stop
    from agent.skills import freeze_from_image as _ffi
    name, _stop = _env_names.resolve(
        name, _image_tools(tools, version),
        lambda made: _ms._freeze.image_request_key(_ffi.built_image_tag(made, version), platform),
        _ms._env_cache, same=lambda record: _ffi.is_build_of(record, repo, ref))
    if _stop:
        return _stop
    return _compact_freeze_response(_ffi.build_from_authors_recipe(
        repo=repo, tools=[dict(t) for t in tools], name=name, recipe=recipe, ref=ref,
        version=version, platform=platform, build_args=dict(build_args or {}),
        patches=list(patches or []),
        gated=gated, licenses=list(licenses or []),
        evidence_timeout_s=evidence_timeout_s,
        env_cache=_ms._env_cache,
        env_dir=_workspace.env_dir(name)))
