"""
Environment freezing — content-addressing + the solve-once cache.

Two notions of identity (this is the "scale" unlock):

  request_key    — what was ASKED for: (tools+versions, platform, accel). Used
                   for cache LOOKUP: "have we already solved samtools=1.21 on
                   linux-64?" Channels drift, so the same request can resolve
                   differently over time — hence it is only a lookup handle.
                   An image frozen as it is was asked for by its reference, and
                   that is its key (`image_request_key`).

  content_digest — what was actually GOT: a sha256 over the resolved lock +
                   source commit_shas + binary/artifact sha256s + platform +
                   accel. Identical bytes → identical digest. This is the proof
                   of identity; an adopted/built image digest is the shipping
                   handle on top of it.

The EnvCache maps request_key → {content_digest, image, image_digest, …} in a
JSON file so freeze() can hand back a proven artifact by hash instead of
re-solving — the wall between install-hell and the biology layer that consumes
the env. Everything here is pure / filesystem-only (no network), so it is fully
deterministic and unit-testable.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from agent.skills import store_lock as _store_lock


# Platform-spelling canonicalization. Without it 'linux-64' (conda form,
# freeze()'s public default) and 'linux/amd64' (docker form, EnvBuild's internal
# default) land as DISTINCT keys for the same logical artifact — two writers, two
# slots, no shared cache. Canonicalize to ONE form at request_key time so both
# writers land in the same slot.
_PLATFORM_CANON = {
    "linux-64":      "linux/amd64",
    "linux/amd64":   "linux/amd64",
    "linux-aarch64": "linux/arm64",
    "linux-arm64":   "linux/arm64",
    "linux/arm64":   "linux/arm64",
    "osx-64":        "darwin/amd64",
    "darwin/amd64":  "darwin/amd64",
    "osx-arm64":     "darwin/arm64",
    "darwin/arm64":  "darwin/arm64",
}


def canon_platform(platform: str) -> str:
    """Canonicalize a platform spelling. Conda form ('linux-64') and Docker form
    ('linux/amd64') resolve to the same canonical token (the Docker form, since
    that's what container_build actually receives). Pre-canonicalization the
    cache had both as distinct keys — visible in dorado-stress as a duplicate
    samtools=1.21|linux-64 / samtools=1.21|linux/amd64 entry. Unknown platforms
    pass through unchanged so we never silently rewrite a caller's literal."""
    p = (platform or "").strip()
    return _PLATFORM_CANON.get(p, p)


def request_key(tools: list[tuple[str, str]], platform: str, accel: str = "none",
                *, gated: bool = False, accel_policy: Optional[dict] = None,
                licenses: Optional[list[str]] = None) -> str:
    """Canonical lookup handle for 'what was asked for'. Order-independent in
    tools; canonical in platform; sensitive to every POLICY facet that produces
    a materially different artifact.

    The minimal 3-part form `{tools}|{platform}|{accel}` was POLICY-BLIND
    (D5 stress finding): two callers asking for the same tools+platform+accel
    but different gated/license/accelerator-toolkit policy collided on one
    key, so the SECOND caller got the FIRST's artifact back — across a policy
    boundary. Adding the policy facets to the key:

      gated=True              → adds 'gated' segment (license firewall side)
      accel_policy dict       → adds 'accel:<12-char-hash>' over
                                {toolkit_version, runtime, min_driver_version,
                                 compute_capability} — the metadata that
                                actually differentiates cuda 12.1 vs 12.8 or
                                runtime_verified vs build_only.
      licenses[]              → adds 'lic:<12-char-hash>' over sorted(licenses)

    Default (no policy supplied) keeps the bare 3-part form (back-compat with
    every existing caller that never used policy gates).
    """
    def _tok(n: str, v: str) -> str:
        if not v:
            return n
        # a constraint (`<7`, `>=1.2`, `!=3`) is a different ask from a pin and reads
        # as the spec it came from; a pin reads `name=version`
        return f"{n}{v}" if v[0] in "<>!~" else f"{n}={v}"
    spec = ",".join(_tok(n, v) for n, v in sorted(tools))
    canon_p = canon_platform(platform)
    parts = [spec, canon_p, accel or "none"]
    if gated:
        parts.append("gated")
    if accel_policy and isinstance(accel_policy, dict):
        meta = {k: accel_policy.get(k, "")
                for k in ("toolkit_version", "runtime", "min_driver_version",
                          "compute_capability")}
        if any(meta.values()):
            parts.append("accel:" + hashlib.sha256(
                json.dumps(meta, sort_keys=True).encode()).hexdigest()[:12])
    if licenses:
        canon_lic = "\n".join(sorted(s.strip() for s in licenses if (s or "").strip()))
        if canon_lic:
            parts.append("lic:" + hashlib.sha256(canon_lic.encode()).hexdigest()[:12])
    return "|".join(parts)


#: How the key of an image frozen as it is opens. A request for packages never has
#: such a key: its key opens with a package's name, and no package's name holds a colon.
IMAGE_KEY = "image:"


def image_request_key(image: str, platform: str) -> str:
    """The key of an image frozen AS IT IS (the authors' published image, or one built
    here from their Dockerfile): the image that was asked for, and the platform.

    Nothing the caller says ABOUT the image is in it: not a tool's name, not a version.
    A key made of those (`samtools=1.19|…` for an image typed as 1.19 that holds 1.21)
    is the key of an install that asks for that package at that version: that install
    would be answered with this image, and freezing the image would replace the record
    of an environment frozen from the package. Freezing the same image again replaces
    its own record and no other."""
    return f"{IMAGE_KEY}{image}|{canon_platform(platform)}|none"


def install_record_digest(draft: Optional[dict]) -> str:
    """sha256 over the draft's completed install commands, in order — what was done to
    the env beyond the request itself. THE one reading: `freeze` stamps it on the record
    it registers and hands it to `EnvCache.lookup_anchored`, so a dependency pinned on
    the host env after a build misses the cache and the next freeze builds again rather
    than serving the image built before the fix. `""` for no draft or no install step."""
    steps = draft.get("install_steps") if isinstance(draft, dict) else None
    cmds = [str(s.get("command")) for s in (steps or [])
            if isinstance(s, dict) and s.get("command") and s.get("returncode") in (0, None)]
    if not cmds:
        return ""
    return hashlib.sha256("\n".join(cmds).encode()).hexdigest()


def compute_content_digest(parts: dict) -> str:
    """sha256 over a canonicalized identity dict → 'sha256:…'. Stable across
    key order and process runs (json sort_keys)."""
    canon = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canon.encode()).hexdigest()


def record_content_digest(mode: str, *, build_digest: str = "", adopt_digest: str = "",
                          fallback: str = "") -> str:
    """The AUTHORITATIVE 'what was GOT' content anchor for a frozen env, by mode:

      build → the EnvBuild lock+longtail+platform+engine digest (unique per env,
              reproducible by rebuild; the SAME digest recorded in the recipe and
              checked by verify-by-rebuild).
      adopt → the adopted biocontainer's manifest digest (content-addressed by the
              registry, reproducible by re-pull).

    `fallback` (a request-based hash) is used only if the mode-specific digest is
    missing.

    WHY THIS SHAPE: a digest read from packages[]/lock_sha256 — fields a live
    draft does not have — hashes the same empty view for every container-native
    build and returns ONE constant digest for distinct envs. A content anchor that
    collides is worse than none: it silently declares different envs identical.
    Anchor on what was actually GOT (the build/adopt digest), never on fields the
    caller may not have populated yet."""
    if mode == "build" and build_digest:
        return build_digest
    if mode == "adopt" and adopt_digest:
        return adopt_digest
    return fallback


def _packages(spec: dict) -> list[dict]:
    return [p for p in (spec.get("packages") or []) if isinstance(p, dict)]


def installed_packages(spec: dict, *, successful_only: bool = False) -> list[dict]:
    """Every package record in a draft OR finalized spec. A finalized spec carries
    a derived packages[]; a LIVE DRAFT does not (packages[] is derived only at
    finalize) — it only has install_steps[].installed_packages. Union both and
    dedup by name with MOVE-TO-END semantics: when a later install_step provides
    a package already seen, the prior entry is REMOVED and the new one inserted
    at the new position. This is what makes a smart-replaced retry land AFTER
    its newly-added dependency in the iteration order (the GAPIT/snpStats
    scenario: agent fails GAPIT, installs snpStats, retries GAPIT — the
    successful retry's entry takes a position AFTER snpStats, not before).

    `successful_only`: skip install_steps with returncode != 0. Used selectively
    — NOT by non_conda_installs (the adopt-vs-build decision needs to see ALL
    declared non-conda installs regardless of host-verify outcome; a wrong-arch
    linux binary on a Mac host fails host verify by design but IS still a
    non-conda install that forbids biocontainer adopt). Move-to-end dedup means
    a successful retry naturally supersedes the failed attempt for the same
    package, with no need to filter the failed entry out — that's the simpler
    invariant. Default False keeps the inventory view that includes failed
    attempts (useful for reporting + diagnostics)."""
    out: dict[str, dict] = {}
    for st in (spec.get("install_steps") or []):
        if not isinstance(st, dict):
            continue
        if successful_only and st.get("returncode") not in (0, None):
            # rc==0 is success; rc==None occurs for steps without a returncode
            # field (e.g. create_conda_env records no rc) — those are skipped
            # neither way: they don't carry installed_packages of interest to
            # the replay (conda env CREATE, not INSTALL).
            continue
        for ip in (st.get("installed_packages") or []):
            if isinstance(ip, dict) and ip.get("name"):
                # Move-to-end: if we've seen this name, remove it first so the
                # new entry lands at the END of the dict's iteration order.
                # Python dicts preserve insertion order; del+set effectively
                # repositions. This is what makes a successful retry sit AFTER
                # any intervening successful installs in the replay order.
                if ip["name"] in out:
                    del out[ip["name"]]
                out[ip["name"]] = ip
    for p in _packages(spec):
        if p.get("name"):
            if p["name"] in out:
                del out[p["name"]]
            out[p["name"]] = p
    return list(out.values())


_ENV_MUTATING_RE = __import__("re").compile(
    r"(?:^|[\s;&|`(])(?:python\s+-m\s+)?pip3?\s+install\b"
    r"|(?:^|[\s;&|`(])(?:mamba|micromamba|conda)\s+install\b"
    r"|(?:^|[\s;&|`(])(?:mamba|micromamba|conda)\s+env\s+update\b",
    __import__("re").IGNORECASE,
)


def env_mutating_pipeline_steps(spec: dict) -> list[dict]:
    """Pipeline_steps whose command MUTATED the env outside the structured
    install primitives — typically `pip install …` via run_in_env, which lands
    in `pipeline_steps` (not `install_steps`).

    The freeze adopt-vs-build decision queries this alongside non_conda_installs.
    Without it the decision goes blind on a class of env mutations: a pip-install
    via run_in_env doesn't surface as an install_step, so non_conda_installs
    returns empty, the gate fires "pure conda → adopt biocontainer", and freeze
    silently ships a BioContainer that omits whatever pip just installed.
    (pysam-stress demonstrated this end-to-end: a host-source-built pysam==0.24.0
    via run_in_env got freeze-adopted as a pre-built pysam==0.23.3 biocontainer.)

    Matches the common shapes: `pip install foo`, `python -m pip install foo`,
    `conda install …`, `mamba install …`, `micromamba install …`, conda env
    updates. NOT a deep parse — a substring match is enough for "this command
    mutated the env". A false-positive forces a container-native build instead
    of adopt, which is the SAFE direction (we never wrongly adopt; we may
    occasionally rebuild when adopt was actually fine).

    Pure / no network; the same module's adopt-vs-build inputs live here so
    the policy is one-stop."""
    out: list[dict] = []
    for st in (spec.get("pipeline_steps") or []):
        if not isinstance(st, dict):
            continue
        cmd = st.get("command", "") or ""
        if _ENV_MUTATING_RE.search(cmd):
            out.append(st)
    return out


def unaccounted_install_steps(spec: dict) -> list[dict]:
    """Install_steps that MUTATED the env but whose effect reaches neither of the
    two views the adopt-vs-build decision actually reads.

    THE OTHER DOOR. `env_mutating_pipeline_steps` above closed the `run_in_env`
    route into `pipeline_steps`; its own docstring says the mutation "lands in
    `pipeline_steps` (not `install_steps`)". `run_install_command` lands in
    `install_steps`, and that door stayed open. Measured, same env built twice:

        install_conda_packages + install_pip_package
            -> non_conda_installs = [('pysam','pip')]  -> BUILD
        run_install_command x2, identical commands
            -> non_conda_installs = []                 -> ADOPT

    i.e. freeze adopts a BioContainer that does not contain pysam — byte for byte
    the pysam-stress trust violation the sibling was written to end, through the
    door it did not check.

    WHY THE TEST IS "ACCOUNTED FOR" AND NOT "MUTATES THE ENV". A conda install_step
    written by the typed primitive ALSO matches `_ENV_MUTATING_RE` — it really does
    run `conda install`. Measured: 8 such steps across the drafts on hand, and
    firing on the command alone would flip `align_suite`, `bg_canary` and five other
    legitimate pure-conda adopts into container-native builds. So the question is
    not "did this mutate the env" but "does anything downstream SEE the mutation":

      * `non_conda_installs` sees a package only through `install_method.type`, and
        that is derived by the typed primitives. `run_install_command` derives none
        — so its packages default to "conda" (the `or "conda"` at the bottom of
        that function) and vanish from the non-conda view. This is why declaring
        `installed_packages=[{name: pysam, channel: pip}]` does NOT save you: the
        conscientious caller is bypassed exactly like the careless one. Measured.
      * `requested_conda_specs` sees a conda install only when the step carries
        BOTH `tool == "conda"` and `subcommand == "install"`, which is what routes
        its specs into the biocontainer request. `run_install_command` sets `tool`
        from the command's first word but leaves `subcommand` unset unless the
        caller passes it — so a `conda install` through this door reaches the
        biocontainer resolution no more than a `pip install` does.

    A step seen by neither is an env mutation nothing downstream can account for,
    and adopt is not safe over it. Measured against every draft on hand: 0 false
    positives (no legitimate adopt flips), and both bypass shapes are caught.

    Deliberately NOT filtered on returncode, matching `non_conda_installs`, whose
    docstring explains why a failed install must still block adopt. Measured to
    change no answer on the drafts on hand; the consistency is the point.

    Pure / no network."""
    out: list[dict] = []
    for st in (spec.get("install_steps") or []):
        if not isinstance(st, dict):
            continue
        if not _ENV_MUTATING_RE.search(st.get("command", "") or ""):
            continue
        pkgs = st.get("installed_packages") or []
        typed = bool(pkgs) and all(
            isinstance(p, dict)
            and isinstance(p.get("install_method"), dict)
            and p["install_method"].get("type")
            for p in pkgs
        )
        conda_routed = st.get("tool") == "conda" and st.get("subcommand") == "install"
        if not typed and not conda_routed:
            out.append(st)
    return out


def non_conda_installs(spec: dict) -> list[dict]:
    """Packages installed by anything OTHER than conda (binary/source/jar/perl/
    cargo/go). These cannot be represented by adopting a bioconda biocontainer
    (it only knows conda packages), and cannot be conda-packed cross-arch — so
    their presence forces a recipe build that replays them on the ship platform.
    Returns [{name, type, install_method}].

    Does NOT filter by returncode — and this matters: the freeze adopt-or-build
    decision queries this function. A linux binary installed on a Mac host
    fails the post-install host verify (wrong-arch "cannot execute binary
    file"), and the install_step records rc=1 — but the install_method itself
    is valid (sha256-anchored URL) and the container-native build will execute
    it correctly. If we filtered failed steps out here, the adopt decision
    would see an empty non_conda list and silently adopt a biocontainer (which
    may have a DIFFERENT version of the tool than what the user pinned). That
    is a trust violation: shipping a different artifact than what was requested.

    Move-to-end dedup in installed_packages handles the retry-after-dep-fix
    scenario without needing a filter: a successful retry takes the LAST
    position and is the entry seen here, with the failed earlier entry
    superseded."""
    out = []
    for p in installed_packages(spec):
        im = p.get("install_method") if isinstance(p.get("install_method"), dict) else {}
        t = im.get("type") or "conda"
        if t != "conda":
            out.append({"name": p.get("name", ""), "type": t, "install_method": im})
    return out


def requested_conda_specs(spec: dict) -> list[str]:
    """The conda specs the agent EXPLICITLY asked for — install_conda_packages
    steps (tool==conda, subcommand==install) as the spec that was asked:
    `name=version`, `name<version` (a recorded `version_constraint` operator is kept,
    never rewritten to a pin — `notebook<7` must not become `notebook=7`), or a bare
    `name`. EXCLUDES
    the bootstrap python from create_conda_env (a 'create' step: scaffolding, not a
    requested tool). This is the TOP-LEVEL
    request the container-native build re-solves from via the engine — not the full
    dependency closure (the engine resolves that; the in-image lock content-addresses
    what was actually got).

    Filters rc!=0 install_steps AND applies move-to-end dedup by package name —
    mirroring installed_packages's semantics (the canonical inventory view used
    everywhere else). Without both, a failed-then-retried conda install surfaces
    both entries (potentially with different versions), so the engine gets asked
    to install both — at best a name conflict, at worst the engine picking the
    failed version. The retry pattern (smart-replace step after a missing-dep
    fix) is the load-bearing case. install_steps with rc=None pass through (a
    'create' step has no
    rc field but also no installed_packages of interest, so this is a no-op for
    them; the conditional explicitly only iterates `tool==conda subcommand==install`)."""
    out: dict[str, str] = {}   # name → 'name=version' / 'name' (move-to-end by name)
    for st in (spec.get("install_steps") or []):
        if not isinstance(st, dict):
            continue
        if st.get("tool") != "conda" or st.get("subcommand") != "install":
            continue
        # rc==0 success; rc==None (none recorded) passes through; rc != 0 means the
        # install failed — its installed_packages claim is unsafe to feed back to the
        # engine as a request. The retry's rc==0 entry will supersede via move-to-end.
        rc = st.get("returncode")
        if rc is not None and rc != 0:
            continue
        for ip in (st.get("installed_packages") or []):
            if isinstance(ip, dict) and ip.get("name"):
                v = ip.get("version")
                # Move-to-end: del the prior entry so the new one lands at the
                # END of the dict's iteration order (Python dicts preserve
                # insertion order). A successful retry sits AFTER any newly-
                # added deps in the replay order — same invariant as
                # installed_packages.
                if ip["name"] in out:
                    del out[ip["name"]]
                op = ip.get("version_constraint") or "="
                out[ip["name"]] = f"{ip['name']}{op}{v}" if v else ip["name"]
    return list(out.values())


def tarball_path(record: dict) -> Optional[Path]:
    """Where a record's docker-save archive lives NOW: the env's directory in the
    environments zone, under the archive's recorded file name. The record keeps the
    NAME of the archive it produced and the zone supplies the directory at read time,
    so a record outlives a move of the workspace. None when the record names no
    archive (an adopted image)."""
    tb = (record or {}).get("tarball")
    if not tb:
        return None
    from agent.skills import workspace
    name = (record or {}).get("name") or Path(str(tb)).stem
    return workspace.environments_dir() / str(name) / Path(str(tb)).name


def parse_tools(specs: list[str]) -> list[tuple[str, Optional[str]]]:
    """['samtools=1.21', 'bwa==0.7.17', 'fastqc'] → [('samtools','1.21'), …].
    Accepts '=' or '==' (conda/pip), and a bare name (no version)."""
    out: list[tuple[str, Optional[str]]] = []
    for s in specs:
        s = (s or "").strip()
        if not s:
            continue
        if "==" in s:
            n, v = s.split("==", 1)
        elif "=" in s:
            n, v = s.split("=", 1)
        else:
            n, v = s, None
        out.append((n.strip(), (v.strip() or None) if v else None))
    return out


def apptainer_delivery(
    *,
    mode: str,
    sif_name: str,
    image_by_digest: Optional[str] = None,
    push_target: Optional[str] = None,
    tarball: Optional[str] = None,
    gated: bool = False,
) -> dict[str, Any]:
    """The HPC delivery + run contract, matching the validated monarch-phenologs
    Apptainer pattern. Picks the get-it-onto-the-cluster command by case:

      adopt (public biocontainer)  → `apptainer pull` the immutable digest (no
                                     push, no transfer — it's already public)
      build + push_target (and not gated) → `apptainer pull` the pushed ref
      build (default / gated)      → registry-free: scp the docker-save tarball,
                                     `apptainer build … docker-archive://…`

    Returns the pull/build command, a run example, and a SLURM sbatch template
    (module load apptainer, APPTAINER_TMPDIR→scratch, --bind /scratch:/data).
    This block is recorded on the artifact and doubles as Layer-2 user-guide
    content (every command here is the real, runnable delivery path).
    """
    # Every command below runs LOCALLY or on a COMPUTE node — never the head
    # node. "transfer the .tar, then on the HPC: apptainer build …" is verbatim
    # the head-node unpack+mksquashfs the no-head-node-builds rule exists to
    # prevent, and it is not what the system does (stage_apptainer_image builds
    # the .sif locally and ships the finished file).
    if mode == "adopt" and image_by_digest:
        get_cmd = (f"# pull on a compute node or locally, then transfer — never on the head node:\n"
                   f"apptainer pull {sif_name} docker://{image_by_digest}")
        source_note = "adopted public BioContainer — pulled by immutable digest, no push/transfer"
    elif mode == "build" and push_target and not gated:
        get_cmd = (f"# pull on a compute node or locally, then transfer — never on the head node:\n"
                   f"apptainer pull {sif_name} docker://{push_target}")
        source_note = f"built image pushed to {push_target}"
    else:
        tar = Path(tarball).name if tarball else f"{sif_name.removesuffix('.sif')}.tar"
        get_cmd = (
            f"# build the .sif LOCALLY, then transfer the FINISHED .sif to the cluster\n"
            f"# (stage_apptainer_image does both; never build/unpack on the head node):\n"
            f"apptainer build {sif_name} docker-archive://{tar}"
        )
        source_note = ("registry-free transfer (docker save → docker-archive)"
                       + (" — required: image is license-gated" if gated else ""))

    run_example = f"apptainer exec --bind /scratch/$USER/data:/data {sif_name} <command>"
    sbatch = (
        "#!/bin/bash\n"
        "#SBATCH --job-name=bioinf\n"
        "#SBATCH --time=24:00:00\n"
        "#SBATCH --mem=32G\n"
        "#SBATCH --cpus-per-task=4\n\n"
        "module load apptainer\n"
        "export APPTAINER_TMPDIR=/scratch/$USER/tmp && mkdir -p \"$APPTAINER_TMPDIR\"\n\n"
        f"apptainer exec --bind /scratch/$USER/data:/data {sif_name} <command>\n"
    )
    return {
        "mode": mode,
        "source_note": source_note,
        "get_image": get_cmd,
        "run_example": run_example,
        "sbatch_template": sbatch,
    }


def freeze_record(
    *,
    request_key: str,
    content_digest: str,
    mode: str,
    image: str,
    image_digest: str,
    platform: str,
    gated: bool,
    image_arch: Optional[str] = None,
    image_accelerator: Optional[dict] = None,
    lock_path: Optional[str] = None,
    conda_lock_path: Optional[str] = None,
    tarball: Optional[str] = None,
    hpc: Optional[dict] = None,
    created_at: Optional[str] = None,
) -> dict[str, Any]:
    """Assemble the artifact record stored in the EnvCache and returned by
    freeze(). `image` is the shipping handle (adopted digest ref or built tag);
    `image_digest` its immutable content id; redistributable is derived from
    `gated` (the I13 firewall).

    `image_arch` is the architecture READ OFF the shipped image (locus.image_arch),
    as distinct from `platform`, which is what the caller ASKED FOR. Keeping both is
    the whole point: BUILT.platform compares them, and it can only do that because
    they have separate provenance. Pass None when nothing looked — the contract reads
    an absent key as UNOBSERVED and refuses to treat it as agreement. An empty STRING
    is a real observation with its own meaning (the digest is a manifest index and
    names no architecture), so the two are not interchangeable.

    `image_accelerator` is the same arrangement for the GPU claim: what toolkit the
    shipped image ACTUALLY carries (locus.image_accelerator), as distinct from the
    `accelerator` block, which is what the caller DECLARED. Before it, every field in
    that block — including `runtime_probe`, which the model documents as "the proof" —
    was written by the agent, so I12 compared a claim against itself and a cuda claim
    over a CPU-only image cleared the contract. None means nothing looked."""
    from datetime import datetime, timezone
    rec = {
        "request_key":     request_key,
        "content_digest":  content_digest,
        "mode":            mode,                 # "adopt" | "build"
        "image":           image,
        "image_digest":    image_digest,
        "platform":        platform,
        # CANONICAL NAME: `license_gated` — the same key env_honesty._check_license reads
        # and the same field name on the pydantic model (core_data.PipelineSpec). Emitting
        # it under another spelling (`gated`) silently disables I13 on the ONE path that
        # hands the cache record straight to check_build (freeze_from_image / the authors'
        # path): the contract reads `license_gated`, so a gated artifact with no
        # licenses[] registers clean. One concept, one name. Legacy records carry
        # `gated` — read via record_is_gated().
        "license_gated":   gated,
        "redistributable": not gated,
        "lock":            lock_path,
        "conda_lock":      conda_lock_path,
        "tarball":         tarball,
        "hpc_delivery":    hpc or {},
        "created_at":      created_at or datetime.now(timezone.utc).isoformat(),
    }
    if image_arch is not None:
        rec["image_arch"] = image_arch
    if image_accelerator is not None:
        rec["image_accelerator"] = image_accelerator
    return rec


def write_whole(path: Path, text: str) -> None:
    """Put `text` at `path` whole or not at all. It is written to a hidden file beside
    `path`, flushed to disk, and renamed into place (atomic on POSIX), so a reader, or
    the next run after a process that died part-way, finds the earlier file or the new
    one and never a cut-short one."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    # opened as any new file is, so it gets the permissions the user's umask gives one
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def name_holders(records: dict, name: str, key: str) -> list[str]:
    """The request keys of the OTHER installs frozen under `name`: every record of that
    name but the one under `key`. Case is not told apart, because a folder on a laptop
    cannot tell `Samtools` from `samtools`."""
    want = str(name or "").lower()
    return sorted(k for k, r in records.items()
                  if want and k != key and isinstance(r, dict) and str(r.get("name") or "").lower() == want)


class NameTaken(Exception):
    """A record was about to be written under a name that another install holds."""

    def __init__(self, name: str, held_by: list[str]):
        super().__init__(f"the name {name!r} is the environment of another install: {', '.join(held_by)}")
        self.name, self.held_by = name, list(held_by)


def commit(cache: "EnvCache", key: str, record: dict, env_dir: Path,
           files: Iterable[tuple[str, str, Callable[[], str]]]) -> dict[str, str]:
    """Write a frozen env's files, then register its record: how every freeze ends.

    `files` is (label, file name, render) for each file beside the record. The answer is
    `{label: its path}`, with `(<label> render failed: …)` in place of a path that could
    not be rendered or written: a page never blocks a freeze.

    The cache entry is the commit, so it is written LAST. A process that dies part-way
    (the server exits on a code change while auto-reload is on) leaves a request that is
    not frozen yet, each file whole or absent, and the next freeze of it writes them all
    again. An entry in the cache therefore has every file its freeze could render.

    The files are named after the environment, so they are written where the cache takes
    the name (`EnvCache.register`, `write=`): a name another install holds raises
    `NameTaken` there with that install's files untouched."""
    rendered: list[tuple[str, str, Optional[str], str]] = []
    for label, file_name, render in files:
        try:
            rendered.append((label, file_name, render(), ""))
        except Exception as e:
            rendered.append((label, file_name, None, f"({label} render failed: {e!r})"))

    paths: dict[str, str] = {}

    def write() -> None:
        for label, file_name, text, failed in rendered:
            if text is None:
                paths[label] = failed
                continue
            try:
                write_whole(env_dir / file_name, text)
                paths[label] = str(env_dir / file_name)
            except Exception as e:
                paths[label] = f"({label} render failed: {e!r})"

    cache.register(key, record, write=write)
    return paths


class EnvCache:
    """Persisted request_key → artifact-record map. The store that makes
    'solve once, pull by digest' real: a cache hit returns the content_digest +
    image without re-solving the env."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _load(self) -> dict:
        """Read the cache, FAILING LOUD on a corrupt file rather than swallowing it
        to {}. A missing file is a legitimate empty cache and returns {}; a file that
        EXISTS but doesn't parse is corruption, and must stop the world.

        Silently returning {} here would be silent data loss: a
        corrupt read → {} → the next register() writes {only_the_new_key} over the
        (now-empty) in-memory dict and every frozen env record is gone,
        with no exception ever raised. `solve once, pull by digest` cannot rest on a
        store that erases itself on the first bad byte. Refusing here (paired with the
        atomic _save below, which prevents our own writes from ever producing the bad
        byte) means a corrupt cache is surfaced for a human to inspect — never
        rewritten out from under the records it still holds."""
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text()
        except OSError as e:
            raise RuntimeError(
                f"EnvCache: cannot read the frozen-env cache at {self.path}: {e}. "
                f"Refusing to proceed rather than treat it as empty (which would "
                f"overwrite it on the next freeze and lose every recorded env)."
            ) from e
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"EnvCache: the frozen-env cache at {self.path} is corrupt / not "
                f"valid JSON ({e}). Inspect or remove it before continuing — "
                f"proceeding would rewrite it with only the next env and silently "
                f"lose the rest of the recorded envs."
            ) from e
        if not isinstance(data, dict):
            raise RuntimeError(
                f"EnvCache: the frozen-env cache at {self.path} parsed to a "
                f"{type(data).__name__}, not a JSON object. Inspect or remove it "
                f"before continuing."
            )
        return data

    def _save(self, data: dict) -> None:
        """Write the cache whole (`write_whole`): any reader, a concurrent freeze
        included, sees the whole old file or the whole new one."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_whole(self.path, json.dumps(data, indent=2, sort_keys=True))

    def lookup(self, key: str) -> Optional[dict]:
        return self._load().get(key)

    def named(self, env: str) -> list[tuple[str, dict]]:
        """Every `(request key, record)` a caller can mean by `env`: the record under that
        request key, else every record frozen under that name."""
        data = self._load()
        if env in data:
            return [(env, data[env])]
        return [(k, r) for k, r in data.items() if isinstance(r, dict) and r.get("name") == env]

    def contract_report(self, record: dict):
        """The Layer-1 honesty contract, re-run against a STORED record — in FULL
        (violations + per-clause coverage). Returns an `env_honesty.BuildContract`.

        The contract is a pure function of the record, so the question "would this
        artifact be accepted if we froze it today?" is answerable at any time — and
        must be, because a cache record is a claim that outlives the event that
        made it. Kept here (not inlined at each call site) so there is exactly ONE
        answer to "is this cached artifact trustworthy?"; the audit's whole finding
        was one concept re-derived in N places and drifting in N-1 of them."""
        from agent.skills import env_honesty   # re + typing + models (leaf); no import cycle
        return env_honesty.evaluate_build(record)

    def contract_violations(self, record: dict) -> list[dict]:
        """Just the objections — the GATE half of `contract_report`. Serving paths that
        decide pass/fail use this; anything that REPORTS the contract to a human should
        take `contract_report` instead, so it can distinguish a clause that checked three
        things from a clause that had nothing to check."""
        return self.contract_report(record).violations

    def lookup_anchored(self, key: str, image_present,
                        install_record_digest: Optional[str] = None) -> Optional[dict]:
        """A cache hit RE-ANCHORED against reality: the record is returned only if
        it still satisfies the SAME contract a fresh freeze must satisfy — BUILT
        (its image is still present per `image_present(ref) -> bool`) AND
        VALIDATED_IN_IMAGE AND POLICY_CLEAN. Anything else is a MISS (None), so the
        caller rebuilds rather than serving a claim it can no longer support.

        `install_record_digest` (see `install_record_digest()`) is the draft's install
        record as it stands now; a record built from a different one is a MISS too. The
        request key names only the tools asked for, so without this a dependency pinned
        on the host env after a build was answered with the image built before it.

        The cache spans events (unlike EnvBuild.run(), which verifies on live calls
        in one pass), so a hit is a claim until re-checked. Re-checking only image
        PRESENCE would make the contract retroactively unenforceable: a record
        registered before a gate existed fails `check_build` today yet would be
        served as `proven` on every hit — a gate live in the code and absent in
        effect for every env that already exists.

        Re-anchoring the FULL contract is what makes a strengthened gate apply to
        artifacts frozen before it existed: a record that can no longer earn its
        green is simply re-earned by a rebuild. `image_present` is injected to keep
        this module network-free (a face supplies the docker-backed check)."""
        rec = self.lookup(key)
        if not rec:
            return None
        # by the pinned id, never a tag a later build or `docker tag` can move
        from agent.models.core_data import frozen_image_ref
        ref = frozen_image_ref(rec.get("image") or "", rec.get("image_digest") or "")
        if not (ref and image_present(ref)):
            return None
        if install_record_digest is not None and \
                (rec.get("install_record_digest") or "") != install_record_digest:
            return None
        return None if self.contract_violations(rec) else rec

    def lookup_verified(self, key: str) -> tuple[Optional[dict], list[dict]]:
        """The SERVING question — "is there a record here I can honestly hand out?"

        Returns (record, violations). `lookup()` answers a different question ("is
        there a record?") and stays raw for diagnostics/listing, which must show
        what is really on disk. Consumers that RUN, SHIP, or PIN an env ask this
        one instead, and report `violations` rather than pretending the record was
        missing — a refusal that misnames its own reason is the same disease.
        Presence of the image is not re-checked here: these callers touch the image
        directly and fail loudly on their own when it is gone."""
        rec = self.lookup(key)
        if not rec:
            return None, []
        violations = self.contract_violations(rec)
        return (None, violations) if violations else (rec, [])

    def register(self, key: str, record: dict, write: Optional[Callable[[], None]] = None) -> dict:
        """Write a freeze record to the cache — and the ONE place Layer 1 asserts the
        record's SHAPE, and that its NAME is its own.

        A name holds one install. A record whose name another request key holds raises
        `NameTaken` and nothing is written: two installs under one name would share one
        folder and one set of files, the later over the earlier. `write`, when given, is
        called under the lock once the name is known to be free and before the entry is
        written: a freeze's files (`commit`), so two freezes that chose one name at the
        same moment cannot write over each other either.

        Never a pure passthrough (`data[key] = record; self._save(data)`): an
        unasserted seam is how N producers come to write N key-dialects of
        `shipped_binaries` that M readers each mis-read differently. Every write
        path — `freeze`, `freeze_from_image`, `build_env_from_authors_recipe` —
        converges here, so a declaration here binds all of them at once.

        RAISES on a malformed record rather than returning a violation: a producer
        emitting a shape it never declared is OUR bug, not a user's env failing a
        policy gate. It must be loud at the seam and impossible to serve. Records that
        FAIL policy still register (that is what `contract_violations` is for) — this
        gate is strictly about "can this record be read at all".

        LOCKED read-modify-write. `_save` being atomic prevents a TORN file; it does
        nothing about a LOST UPDATE, where two writers read the same snapshot and the
        second `os.replace` discards the first's record. Having atomicity is what made
        the absence of exclusion hard to see: the file always parses. Measured — 3
        processes x 60 registers left 84 of 180 records, so 96 frozen envs (each a real
        image built at real cost) vanished with no error anywhere.

        The window is open in ordinary single-agent use: `freeze(background=True)`
        spawns a detached subprocess that registers into this same file while its parent
        keeps working. Two background freezes is a documented way to drive this system.

        The shape check stays OUTSIDE the lock — it touches only the argument, and a
        malformed record must raise without ever contending for the file.
        """
        self._validate_shape(record)
        with _store_lock.locked(self.path):
            name = str(record.get("name") or "")
            held_by = name_holders(self._load(), name, key)
            if held_by:
                raise NameTaken(name, held_by)
            if write is not None:
                write()
            return self._register_locked(key, record)

    def _register_locked(self, key: str, record: dict) -> dict:
        data = self._load()
        # Keyed by request_key (the REQUEST's content address): re-freezing an
        # identical request refreshes its own cache entry with an equivalent record
        # — a solve-once refresh, not provenance loss. What a pipeline record
        # depends on is the env IMAGE, pinned BY DIGEST (immutable in the Docker
        # daemon), independent of this cache, so no write-guard is needed here.
        data[key] = record
        self._save(data)
        return record

    @staticmethod
    def _validate_shape(record: dict) -> None:
        """Sub-records with a declared model must conform BEFORE they reach disk.
        Kept separate from `contract_violations` (policy, returns violations) because
        this is a producer bug and must raise. Patch `_save` — the I/O — in tests, not
        `register`; patching `register` patches out the contract itself."""
        from agent.models.core_data import shipped_binaries, tool_identities
        shipped_binaries(record)   # raises ValidationError on an undeclared dialect
        tool_identities(record)    # identity disclosure — same forbid-extras seam

    def all(self) -> dict:
        return self._load()
