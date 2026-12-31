"""env_tools — research + install primitives + verify + raw install runner.

This is the install-side surface of the agent: one tool per *ecosystem*
(conda / git-source / release-binary / perl / cargo / go / jar /
R / pip / pre-built BioContainer via synth) plus `search_package` and
`resolve_tool` for pre-install research, plus `run_install_command` for the
arbitrary-shell escape hatch when no primitive fits.

Each primitive auto-merges its install_step into the draft when
`pipeline_id` is supplied, so the install journey is captured
chronologically in `draft.install_steps[]`. See CLAUDE.md for the order +
when to reach for which primitive.

`_merge_simple_install` is shared across the single-package install tiers
(perl / cargo / go) — it records the install_step and caches the host verify
on the draft. Helpers that live in mcp_server.py
(_shrink_stdio_for_response / _merge_simple_install / config) are reached
through `_ms.X` so test monkeypatches survive — same convention as
workflow_tools.py.
"""
from __future__ import annotations

import platform
import re
import shlex
from pathlib import PurePath as _PurePath
from typing import Optional

# IMPORT-BINDING: see workflow_tools.py — singletons go through `_ms.X`
# so test monkeypatching on mcp_server reaches us.
from agent.models.core_data import default_step_tool
from agent import mcp_server as _ms
from agent.mcp_server import mcp, OptStrList  # never monkeypatched
from agent.skills.backgroundable import backgroundable
from agent.skills.outcomes import proven, refused, broke, degraded, last_informative_line
from agent.skills import env_manager as _env_manager


def _record_engine_smoke(result: dict, env_name: str, verify_command: str) -> None:
    """Best-effort record a functional smoke for the ENGINE-COUPLED build tiers
    (cargo / go / perl). The smoke is stashed into `install_method["evidence"]` so freeze's
    `_map_install` threads it as the in-image VALIDATED_IN_IMAGE evidence (validated==ran,
    not the `{bin} --version` generator default). It is run in-env now purely for early
    operator feedback and DISCLOSED under `smoke_*` — NON-GATING, because freeze is the
    authoritative locus (it refuses if the evidence fails in the shipped image). We do NOT
    touch the top-level `verify_command`/`verify_output` (env_manager set those to the
    `which {bin}` presence anchor that `_merge_simple_install` caches)."""
    if not verify_command or not result.get("success"):
        return
    vr = _ms._env_mgr.run_in_env(env_name, verify_command, timeout=300)
    result["smoke_command"]    = verify_command
    result["smoke_output"]     = (vr.get("stdout") or "")[-2000:]
    result["smoke_returncode"] = vr.get("returncode")
    im = result.get("install_method")
    if isinstance(im, dict):
        im["evidence"] = verify_command


@mcp.tool()
def search_package(
    package_name: str,
    requested_version: str = "latest",
    pipeline_id: str = "",
) -> dict:
    """Search anaconda.org / bioconda / conda-forge / PyPI for a bioinformatics package.
    Returns channel, exact version, conda spec, install command, and brief description.
    A version that was never released is refused with the versions each registry has
    (`package_search.version_not_found`), never answered with the latest; a registry that
    did not answer is `package_search.registry_unreachable`, which says nothing about the
    package: ask again.

    `packages` in the final spec is rebuilt at finalize-time from the live
    conda env + install_steps' installed_packages (the source of truth),
    NOT from search_package. So this tool is query-only: use the returned
    versions/channels to choose what to actually install via
    `install_conda_packages` / `run_install_command`.

    If pipeline_id is supplied, description/homepage/input_types/output_types
    are cached on `draft.search_cache[package_name]` so the finalize pass can
    annotate the derived package record without re-querying."""
    result = _ms._pkg_search.search(package_name, requested_version)
    if pipeline_id and result.get("found"):
        name = result.get("package_name", package_name)
        cache_entry = {
            "description":   result.get("description"),
            "homepage":      result.get("home"),
            "input_types":   result.get("input_types", []),
            "output_types":  result.get("output_types", []),
            "check_command": result.get("check_command"),
        }
        cache_entry = {k: v for k, v in cache_entry.items() if v}
        ok = _ms._pipeline_state.cache_search_result(pipeline_id, name, cache_entry)
        result["pipeline_merge"] = (
            {"status": "cached", "pipeline_id": pipeline_id, "name": name}
            if ok else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return result

# ---------------------------------------------------------------------------
# Environment management
# ---------------------------------------------------------------------------

@mcp.tool()
def resolve_tool(
    tool: str,
    version: str = "",
    github_repo: str = "",
    prefer: str = "",
    language: str = "",
    user_said: str = "",
) -> dict:
    """Decide WHICH install tier to use for `tool` and record WHY (the
    ResolutionDecision). Query-only: it does not install. Use the returned
    `install_call` with the matching primitive, then freeze() — except the author
    tiers, which freeze themselves.

    Ranking: pull an existing image > clean registry package > build from source:

        author_image > conda > authors_recipe > pip/cran/bioconductor
                     > binary > synthesis > source > manual

    `pullable_image` unifies "is there an image to pull?" across the authors' own
    published image and the BioContainer a conda package ships as:
    {found, source: author_image|biocontainer, image_by_digest, adopt_call, provenance}.
    When found, `adopt_call` is the freeze_from_image shortcut that skips building a
    host env. A pulled image is still VALIDATED_IN_IMAGE at freeze.

    `authors_recipe` (building the authors' Dockerfile) ranks BELOW conda and fires only
    when there is no pullable image, no clean conda package, and the registry route would
    silently drop compiled/vendored/system deps. For a cleanly bioconda-packaged tool,
    conda wins. If `probed.authors_gate_error` is set the gate failed to run
    (network/API) and the ranking is registry-only — not evidence the authors ship
    nothing.

    Returns {chosen, install_call, rationale, identity, pullable_image, alternatives,
    ambiguous, probed, package_family, version_lineage, identity_corroboration,
    license_evidence, …}.

    NORMALIZE BEFORE YOU CALL. Pass the package name you believe the request means and
    the user's own word in `user_said`: bioconda's `gatk` is GATK 3.8, `gatk4` is the
    current line; CRAN's `Seurat` is case-sensitive. The two names must belong to one
    package family (a rename across a major version is fine; a different tool is refused
    as `normalization_rejected`), and the pair is recorded so the ENV report shows
    "you asked for X, we installed Y". If you do not know the tool, call with the raw
    name, read `package_family` and `identity.self_description`, then decide.

    `package_family` lists every package in the name's family (with versions and their
    own descriptions) when the channels carry more than one and you did not name the
    newest; the install_call is then comment-prefixed. It does not rank them:
    `bowtie`→`bowtie2` is a live sibling, `gatk`→`gatk4` is a stale lineage, and only
    you can tell which.

    IDENTITY — you are the judge; `identity` hands you the facts: `self_description`
    (the entry's own words — CRAN's `cellranger` is a spreadsheet-range parser, PyPI's
    `talos` is Keras tuning), `has_description` (false = nothing published, which is
    missing evidence, not contrary evidence), `channel` (bioconda/bioconductor is
    bio-only), `repo` + `repo_source` + `repo_anchored` (an anchored repo — a curated
    conda dev_url or your `github_repo` — is adopted; a scraped pip/cran repo is a
    candidate to confirm with `github_repo='owner/repo'`). If the facts point at the
    tool, proceed; if you cannot tell after investigating, ask.

    `identity_corroboration` asks github who else owns this exact name, on a hit as
    well as a miss, because a squatted name resolves cleanly to the wrong software.
    `diverges` names each competing repo with its own description; `unobserved` means
    the search did not answer (10 req/min) and says nothing about contest.

    `license_evidence` distinguishes five silences; only `published` yields a
    `license_disposition`. `no_channel` means the pick is a repo or release asset:
    nothing published a licence for these bytes and nothing downstream will ask again.
    That silence is also the shape of a vendor-gated tool.

    DISAMBIGUATION: pass `language` ('python'|'r') to restrict to one ecosystem (PyPI
    `ape` ≠ CRAN `ape`); without it a name found in both comes back `ambiguous: true`.
    `ambiguous` fires only on a real fork: a conda pick resolves the collision, and a
    `degenerate_stub` (a registry hit with no summary, homepage or repo) is named in
    `degenerate_stubs` and neither makes a name ambiguous nor wins. `prefer` forces a
    tier when available. `github_repo` unlocks the binary/source tiers and is the
    strongest signal for the reliability gate — pass it whenever you know it.

    `version_lineage` reports a successor package under a different name
    ({successor, successor_latest, …}) and comment-prefixes the install_call; the
    runnable line survives underneath. It also fires on `bowtie`→`bowtie2` and
    `macs2`→`macs3`, where the older tool is legitimate — you decide.

    VENDOR-GATED TOOLS are yours to recognise; no list is kept. Some tools' bytes sit
    behind a EULA or a customer account (Cell Ranger, DRAGEN, Guppy are the shape), so a
    public-registry hit under that name is a different project. Do not pass the
    install_call along: tell the user where to get the bytes, then use
    `install_release_binary(url=…, sha256=…)` on what they give you.
    """
    return _ms._resolver.resolve(tool, version=version, github_repo=github_repo,
                             prefer=(prefer or None), language=language,
                             user_said=user_said)


@mcp.tool()
def create_conda_env(
    env_name: str,
    python_version: str = "",
    pipeline_id: str = "",
    subdir: str = "",
) -> dict:
    """Create a new isolated conda environment.

    `subdir` pins the env's platform when a tool has no native build on the
    host arch — most commonly `subdir="osx-64"` on Apple Silicon for
    osx-64-only bioconda packages (plink, plink2, older C/C++ tools), which
    then run under Rosetta 2. The subdir is persisted to the env's .condarc so
    every subsequent install_conda_packages into this env honors it. Check
    search_package's `installable_on_current_platform` / `available_subdirs`
    first; if the host arch is missing but osx-64/linux-64 exists, create with
    that subdir.

    If pipeline_id is supplied, draft.conda_env and draft.python_version are
    set, and an entry is appended to draft.install_steps recording the env
    creation so the install journey is captured chronologically."""
    pv = python_version or _ms.config["conda"]["python_version"]
    result = _ms._env_mgr.create(env_name, python_version=pv, subdir=subdir or None)
    if pipeline_id:
        _ms._pipeline_state.set_conda_env(pipeline_id, env_name, python_version=pv)
        cmd = f"conda create --prefix envs/{env_name} python={pv}"
        if subdir:
            cmd = f"CONDA_SUBDIR={subdir} {cmd}  # + conda _ms.config --env --set subdir {subdir}"
        idx = _ms._pipeline_state.add_install_step(pipeline_id, {
            "tool":               "conda",
            "subcommand":         "create",
            "purpose":            f"Create the {env_name} conda environment" + (f" (subdir={subdir})" if subdir else ""),
            "command":            cmd,
            "returncode":         0 if result.get("success") else 1,
            "installed_packages": [{"name": "python", "version": pv, "channel": "conda-forge"}],
        })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return _ms._shrink_stdio_for_response(result, label=f"conda.create.{env_name}")




@mcp.tool()
@backgroundable("env_name")
def install_conda_packages(
    env_name: str,
    packages: list[dict],
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Install conda packages (bioconda / conda-forge) into a conda env.
    packages: list of {spec: str, channel: str}, e.g. [{spec: 'samtools=1.21', channel: 'bioconda'}]
    Creates the env when it does not exist yet — the one install route that does, because
    conda IS the runtime being chosen here; every other install route requires an existing env.

    If pipeline_id is supplied, an entry is appended to draft.install_steps with
    installed_packages parsed from each spec (spec='samtools=1.21' → name=samtools
    version=1.21). conda-pack is filtered out of installed_packages since it is
    infrastructure, not a user-facing package.

    Pass `step=N` to replace install_step N (for retries after a solver
    conflict, etc). Default is append — same semantics as run_install_command."""
    result = _ms._env_mgr.install(env_name, packages)
    if pipeline_id:
        # Record the env this installed into. install() auto-creates the env when
        # absent (a supported path), so an agent that skips create_conda_env would
        # otherwise leave draft.conda_env unset — breaking finalize + the guide.
        _ms._pipeline_state.set_conda_env(pipeline_id, env_name)
        from agent.skills.env_manager import parse_conda_spec
        installed: list[dict] = []
        for pkg in packages:
            parsed = parse_conda_spec(pkg.get("spec", ""))
            name = parsed["name"]
            if not name or name == "conda-pack":
                continue
            entry = {"name": name, "channel": pkg.get("channel", "")}
            if parsed["version"]:
                entry["version"] = parsed["version"]
            if parsed["constraint"] and parsed["constraint"] not in ("=", "=="):
                entry["version_constraint"] = parsed["constraint"]
            installed.append(entry)
        idx = _ms._pipeline_state.add_install_step(pipeline_id, {
            "tool":               "conda",
            "subcommand":         "install",
            "purpose":            f"Install {len(installed)} package(s) into {env_name}",
            "command":            "conda install " + " ".join(p.get("spec", "") for p in packages),
            "returncode":         result.get("returncode"),
            "installed_packages": installed,
        }, replace_step=step)
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return _ms._shrink_stdio_for_response(result, label=f"conda.install.{env_name}")


@mcp.tool()
def install_git_repo(
    env_name: str,
    repo_url: str,
    tool_name: str,
    ref: str = "",
    build_command: str = "",
    verify_command: str = "",
    bin_path: str = "",
    entrypoint: str = "",
    interpreter: str = "",
    host_build: bool = True,
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Vendor a git repository as a source-installed tool (the clone-and-run
    pattern that conda/pip/jar primitives don't cover — e.g. an academic repo
    you run as `python run_thing.py …`).

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    Two shapes: a COMPILED tool (pass `build_command` + `bin_path`, the relative
    path to the built executable) or a RUN-BY-PATH script collection (pass
    `entrypoint`, the repo-relative entry script, and `interpreter` e.g. `python`
    — the half-baked academic norm: no compiled binary). Either writes a PATH
    wrapper at {env}/bin/{tool_name}; freeze REPLAYS a compiled tool via the
    source generator and a run-by-path repo via the script_repo generator.

    Clones repo_url into {env}/share/{tool_name}, checks out `ref` (branch /
    tag / commit; default HEAD), resolves the commit SHA (the immutable content
    anchor), optionally runs `build_command` (e.g. `pip install -e .`, `make`)
    and a `verify_command` smoke test inside the env at the clone dir. The verify runs
    under `set -o pipefail`, and many tools exit 1 on a bare usage or --version call, so
    test the OUTPUT: `test -n "$(TOOL 2>&1 | grep -w Version)"`.

    If pipeline_id is supplied, records an install_step (tool=git,
    subcommand=clone) whose installed_packages entry carries
    install_method.type="source" with repo_url + commit_sha + local_path, and
    caches a verification (verify_command/verify_output). freeze re-runs the
    verify inside the shipped image as the tool's evidence, and the
    `git checkout <commit_sha>` runs inside the build that becomes the image,
    so a bad ref fails the build.

    `bin_path` (relative path to the built executable in the clone, e.g.
    "seqtk") makes a PATH wrapper at {env}/bin/{tool_name} and is recorded with
    build_command so freeze can REPLAY the build in the ship image. Omit for
    run-by-path script repos.

    `entrypoint` + `interpreter` is the SIBLING shape for run-by-path academic
    repos with no compiled binary (e.g. `HIC_ASSEMBLER/run_hicAssembler.py` run
    as `python …`). The wrapper at {env}/bin/{tool_name} execs the entry script
    via the named interpreter (`python`, `bash`, …); freeze's script_repo
    generator clones the same SHA in the ship image and writes the identical
    wrapper. Pass entrypoint AND interpreter together — omit both for compiled
    tools that use bin_path + build_command instead. The two shapes are
    mutually exclusive; install fails if both or neither are supplied.

    Pin `ref` to a tag or commit for reproducibility — a bare default branch
    drifts.

    `host_build=False` is the CROSS-ARCH escape: still clone + checkout +
    rev-parse on the host (cheap, the commit_sha anchor), but DEFER the build,
    bin_path existence check, wrapper write, and verify_command to freeze's
    in-container source-replay. Use when the host arch ≠ the freeze platform
    (e.g. x86 SIMD intrinsics under Apple Silicon clang on macOS). The shipped
    image is then the only place this tool runs — pair with
    `run_command` once frozen. The install_step still records
    build_command + bin_path + commit_sha so freeze's `_map_install` routes to
    the source generator.

    Returns: {success, clone_path, commit_sha, repo_url, ref, build_command,
    bin_path, entrypoint, interpreter, wrapper_path, verify_command,
    verify_output, host_build, log}.
    """
    result = _ms._env_mgr.install_git_repo(
        env_name       = env_name,
        repo_url       = repo_url,
        tool_name      = tool_name,
        ref            = ref,
        build_command  = build_command,
        verify_command = verify_command,
        bin_path       = bin_path,
        entrypoint     = entrypoint,
        interpreter    = interpreter,
        host_build     = host_build,
    )
    if pipeline_id:
        from urllib.parse import urlparse
        host = urlparse(repo_url).netloc or ""
        channel = "github" if "github.com" in host else "git"
        install_method = {
            "type":       "source",
            "source":     repo_url,
            "commit_sha": result.get("commit_sha"),
            "ref":        result.get("ref") or (ref or "HEAD"),
            "local_path": result.get("clone_path"),
            # Recorded so freeze can REPLAY the build on the ship platform.
            "build_command": build_command,
            "bin_path":      bin_path,
            # Run-by-path (script collection) replay fields — freeze routes these
            # to the script_repo generator instead of a compiled-source build.
            "entrypoint":    entrypoint,
            "interpreter":   interpreter,
            # The caller's smoke test (empty ⇒ freeze uses the wrapper-smoke default).
            # freeze re-runs THIS as its in-image VALIDATED_IN_IMAGE evidence — the
            # agent's chosen check is both more meaningful than a generic `--help`
            # AND lighter for import-heavy tools whose `--help` pulls a giant import
            # chain (Talos: `import talos` ~0.3s vs `talos --help` imports hail).
            "verify_command": verify_command,
        }
        ip_record = {
            "name":           tool_name,
            "channel":        channel,
            "source":         repo_url,
            "install_method": install_method,
        }
        if result.get("commit_sha"):
            ip_record["version"] = result["commit_sha"][:12]
        purpose = (
            f"Vendor {tool_name} from {host or repo_url} "
            + ("(source install, build deferred to freeze image — host_build=False)"
               if not host_build else "(source install)")
        )
        step_data = {
            "tool":        "git",
            "subcommand":  "clone",
            "purpose":     purpose,
            "command":     f"git clone {repo_url}" + (f" @ {ref}" if ref else ""),
            "returncode":  0 if result.get("success") else 1,
            "installed_packages": [ip_record],
        }
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        # Cache the verify so the finalize-time package derivation attaches it
        # (mirrors verify_installation). Source tools don't go through the
        # registry-anchored verify() — their anchor is commit_sha + on-disk path.
        if result.get("success") and result.get("verify_output"):
            _ms._pipeline_state.cache_verification(pipeline_id, tool_name, {
                "verify_command": result.get("verify_command"),
                "verify_output":  result.get("verify_output"),
            })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return _ms._shrink_stdio_for_response(result, label=f"git.{env_name}.{tool_name}")


def _workflow_gate_or_none(repo_url: str, ref: str, tool: str = "") -> Optional[dict]:
    """`authors_sources.workflow_gate`, made safe to call on the synthesis hot path.

    The gate is ONE extra HTTP walk on a call that is already cloning a repository, so the
    cost is not the concern — an import-time or network-level explosion is. A synthesis
    install must not start failing because a manifest probe hiccuped, so anything
    unexpected degrades to None and the caller proceeds WITHOUT claiming the check ran.
    """
    try:
        from agent.skills.authors_sources import workflow_gate
        return workflow_gate(repo_url, ref=ref, tool=tool)
    except Exception:
        return None


def _refuse_workflow_repo(gate: dict, *, stage: str) -> dict:
    """The refusal both synth tools return for a pipeline repo.

    ONE wording, shared, because the router already refuses this case with its own
    sentence (`resolver._classify_refusal` → `artifact_is_a_workflow`) and two surfaces
    describing the same finding in two voices is how the roster drift in
    `agent/skills/invariants.py` started.
    """
    manifest = gate.get("manifest") or {}
    engine = manifest.get("engine") or "workflow"
    declares = manifest.get("declares") or {}
    named = " ".join(x for x in (declares.get("name"), declares.get("version")) if x)
    return refused(
        "install.synth_artifact_is_a_workflow",
        success=False,
        stage=stage,
        workflow_repo=manifest,
        error=(f"THIS REPO IS A {engine.upper()} WORKFLOW, NOT AN INSTALLABLE TOOL"
               + (f" — it declares itself {named}" if named else "")
               + f" ({', '.join(manifest.get('paths') or [])}, and no Dockerfile, env-spec "
                 "or build script). A pipeline is RUN by an engine against a pinned "
                 "revision; there is nothing here for the synthesis tier to build. "
                 "Synthesizing from it would ground an install recipe in whatever "
                 "incidental shell the repo happens to contain — a CI lint job, a "
                 "dev-container setup script — and the provenance contract would sign it, "
                 "because that command really is in that file."),
    )


@mcp.tool()
@_ms._synth.describes_build_sources     # fills {BUILD_SOURCES} before FastMCP reads the
                                        # docstring — decorators apply bottom-up
def synth_fetch(repo_url: str, ref: str = "", mode: str = "auto") -> dict:
    """Synthesis tier, call 1 of 2 — PROGRAMMATIC ground-truth fetch for a long-tail
    tool that has no conda/pip/cran/cargo/go/perl/binary/jar home. Acquires the
    source two ways (auto-detected, or force via `mode`='git'|'archive'):
      - GIT repo (any host — GitHub/GitLab/Bitbucket/self-hosted): clone, check out
        `ref` (tag/branch/commit; default HEAD), resolve the CONCRETE commit
        (`git rev-parse` — you never supply it).
      - non-git ARCHIVE (a raw release/vendor tarball or zip over http/ftp — the 'no
        GitHub' case): download, sha256-anchor, extract path-traversal-safely.
    Either way it returns the tool's OWN build files so you read them and decide how
    it installs — the universal residual path: no per-tool generator, you read the
    repo's real build instructions; provenance + the honesty contract make it safe.

    Returns {success, source_kind, files:[{path,sha256,text}], ranked_sources,
    corpus_categories, ...} where the immutable anchor is `commit` (git) or
    `archive_sha256` (archive). `ranked_sources` orders the build files by how
    authoritative a recipe each is, best first:
    {BUILD_SOURCES}.
    That list is GENERATED from the same table the fetch filters on, and comes back on
    every call as `corpus_categories` — so what this description promises and what the
    corpus actually contains cannot drift apart (they did: it advertised the files where
    install instructions live, and had no pattern that matched one). Anything outside
    those categories is NOT in the corpus, so if the repo keeps its instructions
    somewhere unusual, read `files[]` and say so rather than assuming completeness.
    READ them, then call synth_build with:
      - commands tagged source='extracted' (lifted VERBATIM from a file — pass its
        path as origin_file; PREFER this), or source='agent_authored' (composed
        from the repo's prose — every URL/remote you use MUST appear in the repo).
    synth_build re-fetches at the SAME anchor and re-verifies every command against
    these exact bytes, so an extraction you claim must really be in the file and an
    authored command must be grounded. Nothing you state from memory can ship."""
    gate = _workflow_gate_or_none(repo_url, ref)
    if gate and gate["state"] == "workflow_only":
        return _refuse_workflow_repo(gate, stage="fetch")
    fetch = _ms._env_mgr.fetch_build_source(
        repo_url, ref, mode=mode, is_relevant=_ms._synth.is_build_relevant)
    if not fetch.get("success"):
        return fetch
    paths = [f["path"] for f in fetch["files"]]
    fetch["ranked_sources"] = _ms._synth.rank_build_sources(paths)
    fetch["corpus_chars"] = sum(len(f.get("text", "")) for f in fetch["files"])
    # WHAT WAS LOOKED FOR, shipped beside what was found. A corpus of one README is
    # ambiguous on its own — it could mean the repo has only a README, or that the file
    # holding the install commands matched no pattern (which is what happened, for the
    # whole class of repos that keep them in a plain .txt).
    fetch["corpus_categories"] = _ms._synth.catalog()
    # STATED, not implied. `installable` means we walked the manifests and found none;
    # `unchecked` means the walk does not reach this host. A corpus that arrives with no
    # word either way reads as "we checked and it's fine", which for a GitLab URL is a
    # claim nobody made.
    if gate:
        fetch["workflow_gate"] = gate
    return fetch


@mcp.tool()
def synth_build(
    env_name: str,
    repo_url: str,
    tool_name: str,
    commit: str = "",
    commands: list = [],
    evidence: str = "",
    ref: str = "",
    mode: str = "auto",
    archive_sha256: str = "",
    engine_coupled: bool = False,
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Synthesis tier, call 2 of 2 — record a VALIDATED, provenance-tagged install
    recipe for a long-tail tool. The UNIVERSAL residual installer: it replaces a
    per-tool generator with the agent reading the tool's own build files, gated so
    nothing is taken on faith. Works for a git repo OR a non-git archive (the anchor
    is `commit` for git, `archive_sha256` for an archive — pass whichever synth_fetch
    returned; `mode` mirrors synth_fetch).

    `commands` = the ordered install sequence, each:
      {command, source, origin_file?, engine_coupled?}
    where source is 'extracted' (the command occurs VERBATIM in origin_file — the
    file you name from synth_fetch; preferred) or 'agent_authored' (you composed it
    from the repo's prose — its URLs/remotes must appear in the repo).

    This RE-FETCHES at the SAME anchor (deterministic ground truth) and refuses if
    the anchor no longer matches (the source moved/changed), then validate_submission
    re-verifies EVERY command against the runtime's own bytes: an 'extracted' command
    must really occur in origin_file (sha256 stamped by the runtime, not you); an
    'agent_authored' command must be grounded. The source URL — and for an archive
    its sha256 — are ground truth by construction (we fetched exactly them), so a
    `git clone {url}` / `curl {url}` + `sha256sum -c` ground; every OTHER external
    reference must trace to the repo's files. Any violation → refused, no record. On
    success it records ONE install_method (type='synthesized') into the draft named by
    `pipeline_id` (required: without a draft nothing is recorded and the call is
    refused); freeze() replays it verbatim and the honesty contract proves the tool RUNS
    (`evidence`).

    HOW THE COMMANDS RUN. freeze replays them verbatim in the build container as ONE
    `set -eux` shell (a `cd` persists into the next command), on the pinned base image:
    no conda, pip or python is there unless the draft declares the package. Packages the
    authors install with conda or pip are declared through install_conda_packages /
    install_pip_package (the build solves them; a `conda install` or `pip install` line
    here is refused). A command that needs one of those packages' programs (`python
    setup.py build`, a `make` against the environment's libraries) is marked
    `engine_coupled: true`, which runs the whole sequence with the engine environment on
    PATH. The evidence runs in the finished image, where the environment is on PATH.

    NOTE — runtime SERVICES (MongoDB/Postgres/Redis/Spark) are NOT installed here:
    synthesis bakes the TOOL only (install-time); a service is started by the command
    that needs it. Keep synthesized commands install-time, not a long-running daemon.

    `evidence`: the in-image check that proves the tool works (must reference the
    tool as a real token — echo/true cheats are rejected by the contract). Default
    `command -v {tool_name}`. Returns {success, anchor, records, install_method,
    violations?, pipeline_merge?}."""
    # THE SAME GATE, AGAIN, AT THE RECORDING END. Not redundant: an agent can call
    # synth_build without ever calling synth_fetch, or with a corpus fetched before the
    # gate existed. This is the call that WRITES an install_method into the draft, which
    # freeze then replays into the shipped image — so it is the one that must not be
    # skippable.
    gate = _workflow_gate_or_none(repo_url, commit or ref, tool=tool_name)
    if gate and gate["state"] == "workflow_only":
        return _refuse_workflow_repo(gate, stage="build")
    if not pipeline_id:
        return refused("install.synth_no_draft", success=False, stage="draft",
                       error="synth_build records the install into a draft and no pipeline_id was given: "
                             "nothing would be recorded, and the next freeze would solve the tool's name as "
                             "a conda package. Open the draft with start_pipeline(pipeline_name, description) and pass its pipeline_id.")
    offending = _ms._synth.package_manager_lines(list(commands))
    if offending:
        managers = ", ".join(sorted({o["manager"] for o in offending}))
        return refused("install.synth_package_manager_line", success=False, stage="validate_submission",
                       commands=offending,
                       error=f"{len(offending)} command(s) call a package manager ({managers}), which the build "
                             "image does not have: conda is never in it, and pip only inside the engine "
                             "environment. Declare the packages instead (install_conda_packages for the conda "
                             "lines, install_pip_package for the pip lines, install_git_repo(build_command=…) "
                             "for a `pip install -e .` of the repository itself; the build solves them) and "
                             "keep only the tool's own build steps here.")
    fetch = _ms._env_mgr.fetch_build_source(
        repo_url, commit or ref, mode=mode, is_relevant=_ms._synth.is_build_relevant)
    if not fetch.get("success"):
        # merge (not kwargs) — `fetch` carries a `success` key (checked above) and
        # may carry `stage`; a dict-literal merge avoids a kwarg collision.
        return broke("install.synth_refetch_failed", **{**fetch, "stage": "refetch"})
    kind = fetch.get("source_kind", "git")
    # Anchor verification — the re-fetch must resolve the SAME immutable bytes.
    if kind == "git":
        if commit and fetch.get("commit") != commit:
            return refused("install.synth_commit_mismatch", success=False, stage="refetch",
                    error=f"re-fetch resolved {fetch.get('commit')!r}, expected {commit!r} "
                             f"— ref is not pinned to an immutable commit")
        anchor = {"commit_sha": fetch.get("commit"), "ref": ref or commit or "HEAD"}
        ground_extra = repo_url
        anchor_val = fetch.get("commit")
    else:  # archive
        if archive_sha256 and fetch.get("archive_sha256") != archive_sha256:
            return refused("install.synth_archive_sha_mismatch", success=False, stage="refetch",
                    error=f"re-download sha256 {fetch.get('archive_sha256')!r} != expected "
                             f"{archive_sha256!r} — the archive at that URL changed; re-run synth_fetch")
        anchor = {"archive_sha256": fetch.get("archive_sha256")}
        # the archive URL AND its sha256 are ground truth (we downloaded exactly it),
        # so a `curl {url}` + `sha256sum -c {sha}` grounds.
        ground_extra = repo_url + "\n" + (fetch.get("archive_sha256") or "")
        anchor_val = fetch.get("archive_sha256")
    fetch["corpus"] = _ms._synth.build_corpus(fetch["files"]) + "\n" + ground_extra
    val = _ms._synth.validate_submission(fetch, list(commands))
    if not val["ok"]:
        return refused("install.synth_provenance_violation", success=False,
                stage="validate_submission",
                violations=val["violations"],
                hint="an 'extracted' command must occur verbatim in its origin_file; "
                        "an 'agent_authored' command's URLs/remotes must appear in the repo "
                        "(the source URL and an archive's sha256 are auto-grounded)")
    records = val["records"]
    install_method = {
        "type":         "synthesized",
        "source":       repo_url,
        "tool":         tool_name,
        "evidence":     evidence or f"command -v {tool_name}",
        "engine_coupled": engine_coupled,
        "commands":     records,                       # validated, provenance-tagged
        "file_hashes":  {f["path"]: f["sha256"] for f in fetch["files"]},
        **anchor,
    }
    result: dict = proven("install.synth_recorded", success=True, source_kind=kind,
                          anchor=anchor_val, records=records, install_method=install_method)
    if pipeline_id:
        ip_record = {"name": tool_name, "channel": kind, "source": repo_url,
                     "install_method": install_method,
                     "version": (anchor_val or "")[:12]}
        step_data = {
            "tool": "git", "subcommand": "synthesize",
            "purpose": f"Synthesize {tool_name} from {repo_url} (agent-authored, gated)",
            "command": f"synth_build {tool_name} @ {(anchor_val or '')[:12]}",
            "returncode": 0, "installed_packages": [ip_record],
        }
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id})
    return _ms._shrink_stdio_for_response(result, label=f"synth.{env_name}.{tool_name}")


@mcp.tool()
@backgroundable("tool_name", "env_name")
def install_release_binary(
    env_name: str,
    tool_name: str,
    url: str = "",
    sha256: str = "",
    binary_in_archive: str = "",
    wrapper_name: str = "",
    verify_command: str = "",
    pipeline_id: str = "",
    step: int = 0,
    local_path: str = "",
) -> dict:
    """Install a precompiled release binary (Tier-3): the static-binary pattern
    conda/pip/jar/source don't cover — mosdepth, somalier, slivar, sylph,
    dorado. Downloads the asset, anchors it by sha256 (a mismatch is
    a HARD FAIL), extracts if it's a tar/zip, chmods the executable, and writes a
    PATH launcher at {env}/bin/{wrapper_name or tool_name}.

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    local_path: THE LICENCE-GATED ROUTE — an artifact the USER already downloaded,
    instead of `url`. Cell Ranger, ANNOVAR, GeneMark, bcl-convert, SignalP and
    friends hand their bytes to a human who accepted a licence and to nobody else,
    so there is no URL for us to fetch. Pass exactly one of `url` / `local_path`.
    A `file://` URL is REFUSED, not silently accepted as the same thing: a URL
    install ships by replaying its download inside the container build, which
    cannot reach your disk. An operator artifact is instead CARRIED into the build,
    and is recorded as `artifact_source: operator_supplied` — which keeps it out of
    the `authenticated` assurance tier (nothing independent vouches for bytes you
    hashed yourself) and out of the rebuild recipe as a paste-able `curl` that would
    fail for every other reader. Gated tools additionally need
    freeze(gated=True, licenses=[...]) — I13 then forbids redistribution.

    sha256: pass the published checksum of the ASSET (the .tar.gz/.zip the
    publisher ships) to guarantee you got the exact download — verified before
    extraction and recorded as install_method.asset_sha256. The EXTRACTED binary
    is separately hashed into install_method.sha256, the anchor of the runnable
    file (for an archive, the runnable binary differs from the tarball; for a
    single-binary download they coincide). Inside the build that becomes the
    image the download is checked with `sha256sum -c`, so a mismatch fails the
    build.

    binary_in_archive: for archive assets, the executable's path inside it
    (basename accepted); omit for single-binary downloads.

    A smoke verify runs after install ({tool} --version/--help by default, or
    your verify_command) — this is what catches a wrong-ARCHITECTURE binary that
    is present on disk with the right hash but cannot execute. A binary this host
    cannot run AT ALL (a Linux ELF on a macOS host, read off its header) is not a
    failure: the install is `degraded env_manager.binary_host_unverifiable`, the
    sha256 pins the bytes, and freeze proves it inside the shipped image. With pipeline_id,
    records an install_step (install_method.type="binary" + binary_url + sha256 +
    local_path) and caches the verify; freeze re-runs it inside the shipped image.

    Returns: {success, binary_path, wrapper_path, url, sha256, verify_command,
    verify_output, install_method, log}.
    """
    result = _ms._env_mgr.install_release_binary(
        env_name          = env_name,
        tool_name         = tool_name,
        url               = url,
        sha256            = sha256,
        binary_in_archive = binary_in_archive,
        wrapper_name      = wrapper_name,
        local_path        = local_path,
    )
    if not result.get("success"):
        return result

    launcher = wrapper_name or tool_name
    vcmd = verify_command or (
        f"{launcher} --version 2>&1 || {launcher} --help 2>&1 || {launcher} -h 2>&1"
    )
    vres = _ms._env_mgr.run_in_env(env_name, vcmd, timeout=120)
    verify_ok = vres.get("returncode") == 0
    verify_output = ((vres.get("stdout") or "") + (vres.get("stderr") or "")).strip()[:200]
    result["verify_command"] = vcmd
    result["verify_output"]  = verify_output
    if not verify_ok:
        fmt = _env_manager.executable_format(result.get("binary_path"))
        if _env_manager.host_can_execute(fmt) is False:
            # Not a failed install: the binary is an executable this host cannot run at all
            # (a Linux ELF on macOS, an ELF for another CPU). The sha256 pins the bytes; the
            # proof that it RUNS is freeze's in-image validation, which this record states.
            result["host_verify"] = "not_applicable"
            result["binary_format"] = fmt
            result["stderr"] = (result.get("stderr") or "") + (
                f"\n[host verify not applicable: the binary is {fmt['format']}/{fmt['arch'] or '?'} and "
                f"this host is {platform.system()}/{platform.machine()}; `{vcmd}` cannot run here. "
                f"freeze proves it inside the shipped image]"
            )
        else:
            result["success"] = False
            result["verify_failed"] = True
            result["stderr"] = (result.get("stderr") or "") + (
                f"\n[verify failed: `{vcmd}` rc={vres.get('returncode')} — the binary is on disk "
                f"but did not execute; likely the wrong architecture/libc for this platform]"
            )

    if pipeline_id:
        install_method = result.get("install_method") or {
            "type": "binary", "binary_url": url,
            "sha256": result.get("sha256"), "local_path": result.get("binary_path"),
        }
        ip_record = {
            "name":           tool_name,
            "channel":        "binary",
            "source":         url,
            "install_method": install_method,
        }
        # The step's `command`/`tool` describe HOW the artifact was obtained, and the
        # two routes obtained it differently — so they must not share one string. The
        # operator route runs no curl at all; saying it did would put a download in the
        # record for bytes nobody can download, which is the whole failure this route
        # exists to avoid. (The URL branch keeps the line it always had; note it is a
        # SUMMARY of the fetch, not the verbatim command — the real one carries --fail
        # and an absolute path.)
        if local_path:
            step_data = {
                "tool":        "operator",
                "subcommand":  "supply",
                "purpose":     f"Install {tool_name} from an operator-supplied artifact",
                "command":     f"# operator supplied {_PurePath(local_path).name} — no download",
                "returncode":  0 if result.get("success") else 1,
                "installed_packages": [ip_record],
            }
        else:
            step_data = {
                "tool":        "curl",
                "subcommand":  "download",
                "purpose":     f"Install release binary {tool_name} from {url}",
                "command":     f"curl -L -o {tool_name} {url}",
                "returncode":  0 if result.get("success") else 1,
                "installed_packages": [ip_record],
            }
        if verify_ok:
            step_data["verify_command"] = vcmd
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        if verify_ok and verify_output:
            _ms._pipeline_state.cache_verification(pipeline_id, tool_name, {
                "verify_command": vcmd,
                "verify_output":  verify_output,
            })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    tagged = _install_outcome(result, "env_manager.binary_installed", "env_manager.binary_verify_failed")
    if result.get("host_verify") == "not_applicable":
        tagged = degraded("env_manager.binary_host_unverifiable",
                          **{k: v for k, v in tagged.items() if k not in ("outcome", "code")})
    return _ms._shrink_stdio_for_response(tagged, label=f"binary.{env_name}.{tool_name}")




@mcp.tool()
def install_perl_package(
    env_name: str,
    module: str,
    distribution: str = "",
    cpanm_flags: str = "",
    build_env: str = "",
    verify_command: str = "",
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Install a Perl/CPAN module via cpanm (Tier: perl) — Ensembl VEP, BioPerl,
    and other Perl tools conda/pip don't cover. Requires perl + cpanm in the env
    (install conda packages `perl` and `perl-app-cpanminus` first).

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    `module` is the Perl package name (e.g. Bio::DB::HTS) used for the
    `perl -M{module} -e1` load-or-die verify — the registry anchor for cpanm
    modules (tracked by neither conda nor pip). Set `distribution` when the CPAN
    distribution name differs from the module name (pin a version with cpanm's
    `Module@version` syntax for a reproducible rebuild). `build_env` = space-
    separated KEY=VAL exports for XS builds that link a conda C lib (e.g.
    "HTSLIB_DIR=$CONDA_PREFIX" for Bio::DB::HTS) — use $CONDA_PREFIX so freeze's
    recipe replay resolves it inside the SHIP image.

    `verify_command` = a SELF-CONTAINED functional smoke that RUNS the module on
    inline data and exits 0 (e.g. `cd /tmp && perl -MSet::IntervalTree -e '...build
    a tree, fetch an overlap, die unless correct...' > /tmp/o.txt && test -s
    /tmp/o.txt`). It is run best-effort in the env now AND recorded into
    install_method["evidence"] so freeze re-runs it as the in-image
    VALIDATED_IN_IMAGE evidence — letting an XS module prove validated==RAN (its
    compiled C methods actually work), not merely that `perl -M{module} -e1` loads
    the .so. Freeze is AUTHORITATIVE (it refuses if the evidence fails in the
    shipped image), so a non-zero host rc here is DISCLOSED, never fatal. Empty ⇒
    the `perl -M{module} -e1` import-only default.

    PREFER conda when the module is packaged on bioconda (perl-* installs far more
    reliably) — this tier is for the cpanm-only residue. With pipeline_id, records
    the install_step (install_method.type="perl", recorded for replay) + caches the
    verify. freeze rebuilds the module from CPAN on the ship platform with a C
    toolchain + the conda layer's libs.

    Returns: {success, module, verify_command, verify_output, install_method, log}.
    """
    result = _ms._env_mgr.install_perl_package(env_name, module, distribution, cpanm_flags, build_env)
    # Best-effort in-env functional smoke (non-gating: freeze is authoritative). Recorded
    # into install_method["evidence"] (NOT the top-level verify, which env_manager sets to
    # the `perl -M{module} -e1` presence probe) so freeze's _map_install threads it → validated==ran.
    _record_engine_smoke(result, env_name, verify_command)
    if pipeline_id:
        result["pipeline_merge"] = _ms._merge_simple_install(
            pipeline_id, step, result, name=module, channel="cpan", tool="cpanm",
            command=f"cpanm {distribution or module}",
            purpose=f"Install Perl module {module}",
        )
    return _ms._shrink_stdio_for_response(result, label=f"perl.{env_name}.{module}")


@mcp.tool()
def install_cargo_tool(
    env_name: str,
    crate: str,
    version: str = "",
    binary_name: str = "",
    git_url: str = "",
    verify_command: str = "",
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Install a Rust crate's binary via `cargo install` (Tier: cargo) — Rust
    tools not on bioconda. Requires rust+cargo in the env (conda: `rust`).
    Installs with --root {env} so the binary lands on the env PATH; `binary_name`
    (defaults to crate) is the cli_which anchor. `git_url` installs from a git
    repo instead of crates.io. Pin `version` for reproducibility.

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    `verify_command` = a SELF-CONTAINED functional smoke that RUNS the built binary
    on inline-generated data and exits 0 (e.g. `cd /tmp && printf '@r\\nACGT\\n+\\nIIII\\n'
    > /tmp/in.fq && nanoq -i /tmp/in.fq -o /tmp/out.fq && test -s /tmp/out.fq`). It is
    run best-effort in the env now AND recorded into install_method["evidence"] so freeze
    re-runs it as the in-image VALIDATED_IN_IMAGE evidence — letting a cargo tool prove
    validated==ran, not merely that `{bin} --version` answers (the generator default).
    Freeze is the AUTHORITATIVE locus (it refuses if the evidence fails in the shipped
    image), so a non-zero host rc here is DISCLOSED, never fatal. Empty ⇒ the default probe.

    NOTE many Rust genomics tools (sylph, skani, sourmash) are ALSO on bioconda —
    prefer install_conda_packages when available; this is the fallback. With
    pipeline_id, records the install_step + caches the verify.

    Returns: {success, crate, binary_name, verify_command, verify_output, install_method, log}.
    """
    result = _ms._env_mgr.install_cargo_tool(env_name, crate, version, binary_name, git_url)
    # Best-effort in-env functional smoke (non-gating: freeze is authoritative). Recorded
    # into install_method["evidence"] (NOT the top-level `verify_command`, which env_manager
    # sets to the `which {bin}` presence probe) so freeze's _map_install threads it → validated==ran.
    _record_engine_smoke(result, env_name, verify_command)
    if pipeline_id:
        name = binary_name or crate
        result["pipeline_merge"] = _ms._merge_simple_install(
            pipeline_id, step, result, name=name, channel="cargo", tool="cargo",
            command=f"cargo install {git_url or crate}" + (f" --version {version}" if version else ""),
            purpose=f"Install Rust tool {name}",
        )
    return _ms._shrink_stdio_for_response(result, label=f"cargo.{env_name}.{crate}")


@mcp.tool()
def install_go_tool(
    env_name: str,
    package: str,
    version: str = "latest",
    binary_name: str = "",
    verify_command: str = "",
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Install a Go tool via `go install pkg@version` (Tier: go) — Go tools not
    on bioconda. Requires go in the env (conda: `go`). Sets GOBIN={env}/bin so
    the binary lands on the env PATH; `binary_name` (defaults to the last path
    segment of `package`) is the cli_which anchor. Pin `version` (not "latest")
    for reproducibility. With pipeline_id, records the install_step + caches the
    verify.

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    `verify_command` = a SELF-CONTAINED functional smoke that RUNS the built binary on
    inline-generated data and exits 0 (e.g. `cd /tmp && printf '>r\\nACGT\\n' > /tmp/r.fa &&
    printf '>q\\nACGA\\n' > /tmp/q.fa && gofasta snps -r /tmp/r.fa -q /tmp/q.fa -o /tmp/o.csv
    && test -s /tmp/o.csv`). It is run best-effort in the env now AND recorded into
    install_method["evidence"] so freeze re-runs it as the in-image VALIDATED_IN_IMAGE
    evidence — letting a go tool prove validated==ran, not merely `{bin} --version` (the
    generator default). Freeze is AUTHORITATIVE (it refuses if the evidence fails in the
    shipped image), so a non-zero host rc here is DISCLOSED, never fatal. Empty ⇒ default probe.

    NOTE the go tier needs a replace-directive-free go.mod: `go install pkg@version` refuses
    a module with `replace` directives (shenwei356 tools like seqkit/csvtk vendor libs that
    way → clone-and-build-only, not go-install-able); prefer a tool with a clean go.mod.

    Returns: {success, package, binary_name, verify_command, verify_output, install_method, log}.
    """
    result = _ms._env_mgr.install_go_tool(env_name, package, version, binary_name)
    _record_engine_smoke(result, env_name, verify_command)
    if pipeline_id:
        name = binary_name or package.rstrip("/").split("/")[-1]
        result["pipeline_merge"] = _ms._merge_simple_install(
            pipeline_id, step, result, name=name, channel="go", tool="go",
            command=f"go install {package}@{version}",
            purpose=f"Install Go tool {name}",
        )
    return _ms._shrink_stdio_for_response(result, label=f"go.{env_name}.{package}")


@mcp.tool()
def install_jar_tool(
    env_name: str,
    tool_name: str,
    jar_url: str,
    java_flags: list[str] = [],
    wrapper_name: str = "",
    verify_command: str = "",
    java_version: str = "",
    pipeline_id: str = "",
    step: int = 0,
) -> dict:
    """Install a Java JAR-based tool end-to-end (Exomiser, Picard, GATK, snpEff, …).

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    `java_version` = the JRE the tool REQUIRES, e.g. "21" for Exomiser 14+ (a bare
    major is the normal form; "21.0.9" also works). Leave it empty and the frozen
    image gets apt's default JRE, which on the shipped Debian base is Java 17 — fine
    for Picard/GATK, wrong for anything needing a newer runtime. Naming a version
    switches the frozen image to a conda-forge `openjdk={version}` instead, and adds
    its OWN in-image check that greps `java -version` for it, so freeze REFUSES rather
    than shipping a tool whose JRE requirement was not actually met. That check is a
    separate row on the openjdk package — your `verify_command` below is untouched and
    stays the tool's evidence. There is no apt route: openjdk-21 has no candidate in
    Debian bookworm main, security or backports.

    The env must already have `openjdk` (and `unzip` if `jar_url` is a .zip) — if you
    passed `java_version`, install THAT openjdk here too, or the host smoke below runs
    under a different JRE than the one the image will ship.
    Downloads the JAR (curl with a progress bar — watchdog-friendly), unpacks if
    it's a distribution zip, picks the primary jar (heuristic: name contains
    `tool_name`, shortest matches first), and writes a wrapper script at
    {env}/bin/{wrapper_name or tool_name} that runs `java {java_flags} -jar JAR "$@"`.

    java_flags default: ["-Xmx4g"]. Override for memory-hungry tools (Exomiser
    typically wants -Xmx6g or higher).

    `verify_command` = a SELF-CONTAINED smoke that RUNS the tool via its wrapper and
    exits 0 (e.g. `cd /tmp && picard CreateSequenceDictionary -R r.fa -O r.dict &&
    test -s r.dict`). It is run best-effort in the env now (jars are arch-independent
    bytecode, so a host run under the env's JRE is representative) AND recorded so
    freeze re-runs it as the in-image VALIDATED_IN_IMAGE evidence — letting a jar
    prove validated==ran, not merely that the wrapper + JRE resolve (the presence
    default). Freeze is the AUTHORITATIVE locus (it refuses if the evidence fails in
    the shipped image), so a non-zero host rc here never fails the install: the record
    comes back `degraded` (env_manager.jar_verify_failed) with the command, its exit code
    and its output, and the freeze would fail on the same command. Empty ⇒ freeze falls
    back to the presence probe.

    If pipeline_id is supplied, records an install_step (tool=jar, subcommand=install)
    with installed_packages=[{name=tool_name, channel=github (if URL host is github.com),
    else external, source=jar_url}], so the finalize-time package derivation picks it
    up automatically and the spec ends up with install_method.type=jar.
    """
    flags = list(java_flags) if java_flags else ["-Xmx4g"]
    # The recipe downloads the jar AGAIN inside the build container, where this machine's
    # files do not exist: only a URL the build can fetch is a reproducible source.
    from urllib.parse import urlparse as _urlparse
    scheme = (_urlparse(jar_url).scheme or "").lower()
    if scheme not in ("http", "https", "ftp"):
        return refused("env_manager.jar_url_not_fetchable", success=False,
                       error=f"jar_url {jar_url!r} is not a URL the image build can fetch "
                             f"({'scheme ' + scheme if scheme else 'no scheme'}): freeze downloads the jar again "
                             f"inside the build container, where a file on this machine does not exist",
                       remedy="pass the URL the authors publish for the release (https://…); a jar already on "
                              "disk is not a reproducible source")
    result = _ms._env_mgr.install_jar_tool(
        env_name      = env_name,
        tool_name     = tool_name,
        jar_url       = jar_url,
        java_flags    = flags,
        wrapper_name  = wrapper_name,
    )
    # Best-effort in-env smoke (non-gating: freeze is authoritative). Recorded below
    # into install_method.verify_command so freeze's _map_install threads it.
    verify_rc = None
    if verify_command and result.get("success"):
        vr = _ms._env_mgr.run_in_env(env_name, verify_command, timeout=300)
        verify_rc = vr.get("returncode")
        result["verify_command"]    = verify_command
        result["verify_output"]     = ((vr.get("stdout") or "") + (vr.get("stderr") or "")).strip()[-2000:]
        result["verify_returncode"] = verify_rc
    if pipeline_id:
        from urllib.parse import urlparse
        from agent.skills.env_manager import parse_version_from_url
        host = urlparse(jar_url).netloc or ""
        channel = "github" if "github.com" in host else "external"
        version = parse_version_from_url(jar_url)
        install_method = {"type": "jar", "source": jar_url}
        # Recorded so freeze's _map_install jar branch can route the tier to
        # conda-forge openjdk and assert the version in-image. Absent ⇒ apt default.
        if java_version.strip():
            install_method["java_version"] = java_version.strip()
        # The caller's smoke (empty ⇒ freeze uses the presence default). freeze's
        # _map_install jar branch re-runs THIS in-image as VALIDATED_IN_IMAGE
        # evidence, so a jar can prove validated==ran (parity with source's
        # verify_command threading).
        if verify_command:
            install_method["verify_command"] = verify_command
        ip_record = {
            "name":    tool_name,
            "channel": channel,
            "source":  jar_url,
            "install_method": install_method,
        }
        if version:
            ip_record["version"] = version
        step_data = {
            "tool":        "jar",
            "subcommand":  "install",
            "purpose":     f"Install {tool_name} JAR from {host}",
            "command":     f"install_jar_tool --jar-url {jar_url}",
            "returncode":  0 if result.get("success") else 1,
            "installed_packages": [ip_record],
        }
        if result.get("success"):
            step_data["installed_packages"][0]["install_method"]["jar_path"]        = result.get("jar_path")
            step_data["installed_packages"][0]["install_method"]["wrapper_script"]  = result.get("wrapper_path")
            step_data["installed_packages"][0]["install_method"]["java_flags"]      = flags
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        # Cache the smoke output so the env report surfaces it (mirrors
        # install_git_repo). A jar's anchor is the sha256-pinned bytes + this run,
        # not a registry-anchored verify(); a smoke that did not exit 0 verified nothing.
        if result.get("success") and verify_rc == 0 and result.get("verify_output"):
            _ms._pipeline_state.cache_verification(pipeline_id, tool_name, {
                "verify_command": result.get("verify_command"),
                "verify_output":  result.get("verify_output"),
            })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    if verify_rc not in (0, None):
        result = degraded(
            "env_manager.jar_verify_failed",
            error=(f"`{verify_command}` exited {verify_rc} in {env_name}: "
                   f"{last_informative_line(result.get('verify_output')) or 'nothing on stdout or stderr'}. "
                   "The jar and its wrapper are on disk; freeze re-runs this command inside the shipped "
                   "image as the tool's evidence, so the build fails on it as it stands. Record a verify "
                   "that runs the tool and exits 0 (install_jar_tool again with verify_command=…), or fix "
                   "the install it exposes."),
            **{k: v for k, v in result.items() if k not in ("outcome", "code")})
    return _ms._shrink_stdio_for_response(result, label=f"jar.{env_name}.{tool_name}")


@mcp.tool()
def install_r_package(
    env_name: str,
    name: str,
    source: str,
    pipeline_id: str = "",
    step: int = 0,
    deps_first: list[str] = [],
    functional_check: str = "",
) -> dict:
    """Install an R package end-to-end with category-correct discovery built in, into an
    env that EXISTS (create one first: install_conda_packages(env_name, [{'spec': 'r-base=4.5',
    'channel': 'conda-forge'}]) — an install never creates the env it targets, because the
    R it runs under is your choice).

    `source` is one of:
      cran          — install.packages("name") from CRAN
      bioconductor  — BiocManager::install("name")
      github:owner/repo  — remotes::install_github("owner/repo", dependencies=FALSE)
                          (use deps_first to pre-install undeclared transitive deps)

    `functional_check` (optional but STRONGLY preferred for tools where import ≠
    works): a SELF-CONTAINED R expression that actually RUNS the package on tiny
    inline-generated data and `stop()`s if it doesn't produce a valid result — no
    external data file (it becomes the freeze-side VALIDATED_IN_IMAGE evidence, so
    it must run inside the ship image with nothing staged). The default validation
    is only a `requireNamespace()` load-or-die = "the namespace loads"; that is NOT
    proof the tool works. The GAPIT probe confirmed the hazard: a package can
    `library()` an UNDECLARED dep inside a rarely-hit code path, install clean,
    import clean, and fail only at runtime. When `functional_check` is given it
    runs after the import check AND is recorded as install_method.functional_evidence
    so `freeze` proves the tool RAN, not merely imported — mirroring the functional
    smoke `install_release_binary`/`install_git_repo` already carry. Example (GAPIT):
    `m<-matrix(sample(0:2,600,TRUE),60); ... myGAPIT<-GAPIT(...); if(is.null(myGAPIT))stop('GAPIT produced no result')`.

    Encapsulates the R-install category knowledge so the agent never has to
    carry it in prose:
      - Library isolation via $CONDA_PREFIX/lib/R/library (R_LIBS_USER hazard)
      - Auto-installed BiocManager bootstrap if missing
      - Post-install requireNamespace() load-or-die check baked into the
        Rscript itself (catches the "install printed ERROR but rc=0" failure)
      - Auto-records install_method.type='r_install' with the source URL
    `pipeline_id`: lands an install_step automatically. Use `step=N` to replace
    a failed prior attempt (retry semantics) — note that when the previous
    attempt at slot N FAILED (returncode != 0) and this one succeeds, the new
    step is APPENDED at the end of install_steps rather than overwriting slot N
    (see pipeline_state._add_to_step_list). This keeps the replay order = the
    actual successful install order even when a missing dep was discovered
    mid-install.

    Returns the run_install_command shape; failure cases include both R
    install errors and load-failures with a clean signal. On failure, the
    return ALSO includes `missing_packages: [name, ...]` parsed from stderr —
    a structured surface for the autonomy loop. R's package-not-available
    errors are wordy ("Error : Package 'snpStats' not available after install
    attempt"; "there is no package called 'snpStats'") — parsing them here so
    the caller doesn't have to. The caller installs each missing package then
    retries this install, no string-handling round trip.
    """
    # Every `Rscript -e` payload below is ONE shell-quoted token, so the R code —
    # and the agent's functional_check inside it — may use either quote style.
    # Names the agent supplied become R string literals through _r_str.
    if source.startswith("github:"):
        owner_repo = source[len("github:"):].strip()
        # Pre-install undeclared transitive deps if requested.
        pre_lines = []
        if deps_first:
            pre = ",".join(_r_str(d) for d in deps_first)
            pre_lines.append(
                f'BiocManager::install(c({pre}), lib=lib, ask=FALSE, update=FALSE)'
            )
        install_expr = (
            f"remotes::install_github({_r_str(owner_repo)}, lib=lib, dependencies=FALSE)"
        )
        check_name = name
        install_block = "; ".join(pre_lines + [install_expr])
        channel = "github"
        source_url = f"https://github.com/{owner_repo}"
        im_source = f"remotes::install_github({_r_str(owner_repo)})"
    elif source == "cran":
        install_block = (
            f"install.packages({_r_str(name)}, lib=lib, repos='https://cloud.r-project.org')"
        )
        channel = "cran"
        source_url = f"https://CRAN.R-project.org/package={name}"
        im_source = f"install.packages({_r_str(name)})"
        check_name = name
    elif source == "bioconductor":
        install_block = (
            f"BiocManager::install({_r_str(name)}, lib=lib, ask=FALSE, update=FALSE)"
        )
        channel = "bioconductor"
        source_url = f"https://bioconductor.org/packages/{name}/"
        im_source = f"BiocManager::install({_r_str(name)})"
        check_name = name
    else:
        return refused("install.r_unknown_source", success=False,
                       error=f"unknown R source: {source!r} (use cran|bioconductor|github:owner/repo)")

    # Wrap with library isolation + BiocManager bootstrap + load-or-die check.
    # The load-or-die is what makes this honest: rc != 0 if the install
    # silently failed but Rscript would otherwise exit 0.
    rscript = (
        "lib <- file.path(Sys.getenv('CONDA_PREFIX'),'lib','R','library'); "
        # Pin the canonical Bioconductor mirror BEFORE any BiocManager call. A stale
        # BioC_mirror in the ambient R config (observed: a leaked mirrors.ustc.edu.cn
        # in a conda r-base base config) silently breaks BiocManager::install with a
        # 404/unreachable mirror. The freeze-side generator (ic.r_package) already
        # pins this; the host primitive must match so install==ship behaves the same.
        "options(BioC_mirror='https://bioconductor.org'); "
        "if(!requireNamespace('BiocManager',quietly=TRUE)) "
        "install.packages('BiocManager',lib=lib,repos='https://cloud.r-project.org'); "
        f"{install_block}; "
        f"if(!requireNamespace({_r_str(check_name)},quietly=TRUE,lib.loc=lib)) "
        f"stop({_r_str(f'install reported success but {check_name} is not loadable')});"
    )
    command = f"Rscript -e {_sh_payload(rscript)}"
    verify_command = "Rscript -e " + _sh_payload(
        f"if(!requireNamespace({_r_str(check_name)},quietly=TRUE)) quit(status=1); "
        f"cat(as.character(packageVersion({_r_str(check_name)})))")
    # FUNCTIONAL evidence (optional): actually RUN the package. Wrapped so the tool
    # is loaded then the agent's self-contained expression exercises it; a stop()
    # inside → non-zero → the install is judged FAILED (imports-but-doesn't-run is a
    # real failure). This command is what freeze re-runs for VALIDATED_IN_IMAGE, so
    # "validated" means "ran".
    functional_command = ""
    if functional_check:
        functional_command = "Rscript -e " + _sh_payload(
            f"suppressPackageStartupMessages(library({_r_str(check_name)})); {functional_check}")

    if not (_ms._env_mgr.envs_dir / env_name).exists():
        return _ms._env_mgr.env_missing_refusal("env_manager.r_env_missing", env_name, needs=("r-base=4.5",))
    result = _ms._env_mgr.run_in_env(env_name, command, timeout=1800)
    # On failure, surface every package R complained was missing as a structured
    # field. R logs these in TWO distinct shapes — both load-bearing in the wild:
    #   • `Error : Package 'X' not available after install attempt` — BiocManager
    #     trying to install a dep that doesn't exist on the resolved mirror
    #     (often: foreign Bioc mirror unreachable; or a CRAN/Bioc-only dep
    #     opportunistically pulled by remotes during install_github)
    #   • `there is no package called 'X'` — load failure of a transitive dep
    #     (e.g. R CMD INSTALL byte-compiling lazy bindings that touch X)
    # Both shapes mean the same thing for the caller: install X then retry me.
    if result.get("returncode") != 0:
        import re as _re
        stderr_blob = (result.get("stderr") or "") + "\n" + (result.get("stdout") or "")
        missing: list[str] = []
        seen: set[str] = set()
        for pat in (r"Package '([A-Za-z][A-Za-z0-9._]*)' not available",
                    r"there is no package called '([A-Za-z][A-Za-z0-9._]*)'"):
            for m in _re.finditer(pat, stderr_blob):
                pkg = m.group(1)
                if pkg != check_name and pkg not in seen:
                    # don't include the package WE were trying to install — its
                    # own load-or-die failure already telegraphs that; missing_packages
                    # is specifically the OTHER packages this install depends on.
                    seen.add(pkg)
                    missing.append(pkg)
        if missing:
            result["missing_packages"] = missing
    if result.get("returncode") == 0:
        vresult = _ms._env_mgr.run_in_env(env_name, verify_command, timeout=60)
        if vresult.get("returncode") != 0:
            result["returncode"] = vresult.get("returncode") or 1
            result["success"]    = False
            result["stderr"]     = (result.get("stderr") or "") + (
                f"\n[verify failed — {check_name} is not loadable]\n"
                f"{(vresult.get('stderr') or '')[-200:]}"
            )
        else:
            r_version = (vresult.get("stdout") or "").strip()
            result["verify_command"]  = verify_command
            result["verify_output"]   = (vresult.get("stdout") or "")[:500]
            result["resolved_version"] = r_version
            # FUNCTIONAL check: import passed — now prove it RUNS. A failure here is a
            # real install failure (imports but doesn't work), surfaced loudly.
            if functional_command:
                fresult = _ms._env_mgr.run_in_env(env_name, functional_command, timeout=600)
                if fresult.get("returncode") != 0:
                    result["returncode"] = fresult.get("returncode") or 1
                    result["success"]    = False
                    result["functional_check_failed"] = True
                    result["stderr"] = (result.get("stderr") or "") + (
                        f"\n[functional check failed — {check_name} imports but did not run]\n"
                        f"{(fresult.get('stderr') or '')[-300:]}")
                else:
                    result["functional_command"] = functional_command
                    result["functional_output"]  = (fresult.get("stdout") or "")[:500]

    if pipeline_id:
        im_record = {"type": "r_install", "source": im_source}
        # Carry the FUNCTIONAL evidence into install_method so freeze re-runs it for
        # VALIDATED_IN_IMAGE (validated == RAN, not just imported). Absent → freeze
        # falls back to the import-only evidence (back-compat).
        if result.get("functional_command"):
            im_record["functional_evidence"] = result["functional_command"]
        ip_record = {
            "name":    check_name,
            "channel": channel,
            "source":  im_source,
            "install_method": im_record,
        }
        if result.get("resolved_version"):
            ip_record["version"] = result["resolved_version"]
        step_data = {
            "tool":        "Rscript",
            "subcommand":  source,
            "purpose":     f"Install R package {check_name} from {source}",
            "command":     command,
            "returncode":  result.get("returncode"),
            "runtime_seconds": result.get("runtime_seconds"),
            "installed_packages": [ip_record],
        }
        if result.get("verify_command"):
            step_data["verify_command"] = result["verify_command"]
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        # Cache the load-or-die verify on the draft (mirrors verify_installation /
        # install_git_repo), so the install journey records what was checked.
        if result.get("success") and result.get("verify_output"):
            _ms._pipeline_state.cache_verification(pipeline_id, check_name, {
                "verify_command": result.get("verify_command"),
                "verify_output":  result.get("verify_output"),
            })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return _ms._shrink_stdio_for_response(
        _install_outcome(result, "env_manager.r_installed", "env_manager.r_install_failed"),
        label=f"r.{source}.{env_name}.{name}")


def _sh_payload(code: str) -> str:
    """One shell token carrying a `-c`/`-e` program the agent wrote.

    Single-quoted when the code has no single quote (the usual Python form); double-
    quoted when it has single quotes but nothing the shell expands inside double quotes
    (the usual R form, `library('x')`); otherwise shlex-quoted, which is always correct
    and merely harder to read. The recorded command stays legible in the common cases
    and never breaks on a quote."""
    if "'" not in code:
        return shlex.quote(code)
    if not re.search(r'["$`\\]', code):
        return '"' + code + '"'
    return shlex.quote(code)


def _r_str(s: str) -> str:
    """An R string literal for agent-supplied text (single-quoted, escapes escaped)."""
    return "'" + str(s).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _install_outcome(result: dict, ok_code: str, failed_code: str) -> dict:
    """Re-tag an install result with the tool's OWN code. The install ran through
    `run_in_env`, whose tag says only that a command ran; the verify and functional
    checks that follow can fail the install while that tag still reads proven. One
    code per route also lets a reader (or an experiment's `required_codes`) see which
    route an env took."""
    ok = result.get("success") is not False and result.get("returncode") in (0, None)
    fields = {k: v for k, v in result.items() if k not in ("outcome", "code")}
    if not ok and not fields.get("error"):
        fields["error"] = (last_informative_line(result.get("stderr")) or last_informative_line(result.get("stdout"))
                           or f"exit {result.get('returncode')} with nothing on stderr")
    return proven(ok_code, **fields) if ok else broke(failed_code, **fields)


@mcp.tool()
def install_pip_package(
    env_name: str,
    name: str,
    version: str = "",
    pip_flags: OptStrList = None,
    pipeline_id: str = "",
    step: int = 0,
    functional_check: str = "",
) -> dict:
    """Install a pip package end-to-end with an auto-verify_command, into an env that
    EXISTS (create one first: install_conda_packages(env_name, [{'spec': 'python=3.12',
    'channel': 'conda-forge'}, {'spec': 'pip', 'channel': 'conda-forge'}]) — an install
    never creates the env it targets, because the Python it runs under is your choice).

    Equivalent to running pip install + python -c "import name" inside the env.
    The import-check is the load-or-die: if pip says it installed but the
    package isn't importable, the step is recorded as failed.

    `functional_check` (optional but preferred where import ≠ works): a Python
    expression that actually RUNS the package and raises if the result is wrong
    (the payload is shell-quoted as a whole, so the expression may use either
    quote style). When the package's module has the package's own name (lower
    case, `-` as `_`) it runs as `python -c "import <name>; <functional_check>"`
    and can assume that import. A package whose module is named otherwise
    (biopython installs `Bio`, scikit-learn `sklearn`, pyyaml `yaml`) is checked
    by `pip show`, the answer says so, and the expression runs alone: it imports
    what it uses (`from Bio.Seq import Seq; assert …`). It executes after that
    check (installed-but-doesn't-run is a FAILED install) and is recorded as
    install_method.functional_evidence, so freeze's VALIDATED_IN_IMAGE proves
    the package RAN, not merely imported — the pip analog of
    install_r_package's functional_check (import success is not run success).

    `pip_flags` (NEW): extra flags passed verbatim to pip install. Use for
    `--no-binary :all:` (force source compile), `--no-build-isolation`,
    `--index-url`, etc. PERSISTED on `install_method.pip_flags` so freeze's
    replay path emits the SAME flags inside the shipped image — otherwise
    pip's default wheel substitution would silently downgrade the validated
    source compile. Pass as a list of
    tokens (`['--no-binary', ':all:']`); we shlex-quote each. Flag-bearing
    pip installs land in the freeze build as engine-coupled long-tail steps,
    not via `pixi add --pypi` (uv doesn't honor pip flags).

    Notes:
      - pip's canonical name is preserved (e.g. open-cravat stays hyphenated)
      - resolved_version is filled from `pip list --format=json` at finalize
        when no explicit version is passed
    """
    pip_flags = list(pip_flags or [])
    spec = f"{name}=={version}" if version else name
    # Module name for the import check: pip's canonical hyphenated names use
    # underscores at import time (open-cravat → import cravat or open_cravat).
    # We default to the lowercased name; agents can override with verify_command
    # post-hoc if the import path differs.
    import_check_name = name.replace("-", "_").lower()
    if not (_ms._env_mgr.envs_dir / env_name).exists():
        return _ms._env_mgr.env_missing_refusal("env_manager.pip_env_missing", env_name,
                                                needs=("python=3.12", "pip"))
    _flag_str = " ".join(shlex.quote(f) for f in pip_flags)
    command = " ".join(part for part in (f"pip install", _flag_str, shlex.quote(spec)) if part)
    import_command = f"python -c {_sh_payload(f'import {import_check_name}')}"
    listed_command = f"pip show {shlex.quote(name)} > /dev/null"
    verify_command = f"{import_command} || {listed_command}"

    result = _ms._env_mgr.run_in_env(env_name, command, timeout=600)
    if result.get("returncode") == 0:
        # The two halves of the check are run apart, so the record says which one passed:
        # a package whose module is not named after it is listed by pip and not imported.
        vresult = _ms._env_mgr.run_in_env(env_name, import_command, timeout=30)
        imported = vresult.get("returncode") == 0
        if not imported:
            vresult = _ms._env_mgr.run_in_env(env_name, listed_command, timeout=30)
        if vresult.get("returncode") != 0:
            result["returncode"] = vresult.get("returncode") or 1
            result["success"]    = False
            result["stderr"]     = (result.get("stderr") or "") + (
                f"\n[verify failed: cannot import {import_check_name} and pip show {name} did not find it]"
            )
        else:
            result["verify_command"] = verify_command
            result["verify_output"]  = (vresult.get("stdout") or "")[:200] or (
                "(import succeeded)" if imported else
                f"(pip lists {name}; `import {import_check_name}` did not import it: "
                f"its module has another name)")
            # FUNCTIONAL check: installed — now prove it RUNS (validated == ran). The whole
            # -c payload is one shell token, so the expression may use either quote style;
            # it can assume the import only when that import is one that works.
            if functional_check:
                assumed = f"import {import_check_name}; " if imported else ""
                functional_command = f"python -c {_sh_payload(assumed + functional_check)}"
                fresult = _ms._env_mgr.run_in_env(env_name, functional_command, timeout=600)
                if fresult.get("returncode") != 0:
                    result["returncode"] = fresult.get("returncode") or 1
                    result["success"]    = False
                    result["functional_check_failed"] = True
                    why = (f"{name} imports but did not run" if imported else
                           f"{name} is installed and the check did not pass; `import "
                           f"{import_check_name}` does not import it, so the check runs as "
                           f"written and must import what it uses")
                    result["stderr"] = (result.get("stderr") or "") + (
                        f"\n[functional check failed — {why}]\n"
                        f"{(fresult.get('stderr') or '')[-300:]}")
                else:
                    result["functional_command"] = functional_command
                    result["functional_output"]  = (fresult.get("stdout") or "")[:500]

    if pipeline_id:
        # `pip_flags` persists on install_method so freeze's replay re-emits the
        # SAME flags inside the shipped image. Without this, env_freeze would
        # reconstruct the pip spec from {name, version} alone and silently drop
        # the flags — the P2 trust violation (validated source compile →
        # shipped manylinux wheel).
        im: dict = {"type": "pip", "source": command}
        if pip_flags:
            im["pip_flags"] = list(pip_flags)
        # functional_evidence → freeze uses it as the in-image verify (validated == ran).
        if result.get("functional_command"):
            im["functional_evidence"] = result["functional_command"]
        ip_record = {
            "name":    name,
            "channel": "pip",
            "source":  command,
            "install_method": im,
        }
        if version:
            ip_record["version"] = version
        step_data = {
            "tool":               "pip",
            "subcommand":         "install",
            "purpose":            f"Install pip package {name}",
            "command":            command,
            "returncode":         result.get("returncode"),
            "runtime_seconds":    result.get("runtime_seconds"),
            "installed_packages": [ip_record],
        }
        if result.get("verify_command"):
            step_data["verify_command"] = result["verify_command"]
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        # Cache the import-check verify on the draft (R packages cache theirs the
        # same way), so the install journey records what was checked.
        if result.get("success") and result.get("verify_output"):
            _ms._pipeline_state.cache_verification(pipeline_id, name, {
                "verify_command": result.get("verify_command"),
                "verify_output":  result.get("verify_output"),
            })
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    return _ms._shrink_stdio_for_response(
        _install_outcome(result, "env_manager.pip_installed", "env_manager.pip_install_failed"),
        label=f"pip.{env_name}.{name}")


# ---------------------------------------------------------------------------
# Docker


@mcp.tool()
def run_install_command(
    env_name: str,
    command: str,
    installed_packages: list[dict] = [],
    working_dir: str = "",
    timeout_seconds: int = 1800,
    pipeline_id: str = "",
    step: int = 0,
    tool: str = "",
    subcommand: str = "",
    purpose: str = "",
    verify_command: str = "",
) -> dict:
    """Run an install command inside a conda environment (BiocManager::install,
    remotes::install_github, pip install, downloading reference DBs, etc.).

    The env must already exist — an install never creates the env it targets, because the
    runtime it runs under is your choice and is recorded. Create it with create_conda_env, or
    install_conda_packages(env_name, [{'spec': '<runtime>', 'channel': 'conda-forge'}]).

    This is the install-side mirror of run_in_env: same shape, same semantics,
    but the resulting step lands in draft.install_steps (not pipeline_steps)
    so the environment-build journey is recorded separately from the actual
    algorithm/analysis runs.

    PREFER A TYPED INSTALL PRIMITIVE. `install_conda_packages`, `install_pip_package`,
    `install_r_package`, `install_jar_tool`, `install_release_binary`,
    `install_git_repo`, `install_perl_package`, `install_cargo_tool` and
    `install_go_tool` each DERIVE an `install_method` onto every package they record,
    and that derived type is what freeze's adopt-vs-build decision reads. This tool
    derives none. Reach for it only when no typed primitive fits the install.

    installed_packages should list what this command installed:
        [{name: 'GAPIT', version: '4.1.0', channel: 'github', source: '...'}, ...]
    These power the side-by-side "command → packages" rendering in the report.

    THEY DO NOT CARRY AN `install_method`, AND THAT HAS CONSEQUENCES — two, both
    real:

      * freeze's adopt-vs-build gate reads `install_method.type` and defaults a
        missing one to "conda", so a `pip install` recorded here leaves the env
        LOOKING pure-conda — the shape that adopts a BioContainer without the
        package. `freeze.unaccounted_install_steps` catches that by reading the
        COMMAND, so the env correctly container-native-builds — but it builds
        because a gate caught you, not because the record was right.
      * freeze's version slot is filled from `installed_packages`
        (`_resolve_versions_from_install_record`). With no version recorded here, a
        request_key degrades from `busco=6.0.0|linux/amd64|none` to
        `busco|linux/amd64|none`. NOTHING catches that one — record `version` on
        every entry.

    Pass `step=N` to replace install_step N (for retries). Default is append.

    verify_command: an optional shell command run AFTER the install command in the
    same env. If supplied AND the install command returns 0, but the verify command
    returns non-zero, the step is recorded as failed (returncode=verify exit code,
    stderr includes the verify output). This catches silent-success cases like
    `R install.packages` printing 'ERROR: lazy loading failed' while the Rscript
    process still exits 0. Recommended for R installs:
        verify_command="Rscript -e 'if(!requireNamespace(\"GAPIT\")) quit(status=1)'"
    and for pip-source installs:
        verify_command="python -c 'import mypkg'"

    Return keys: returncode, stdout, stderr, success, command, runtime_seconds,
                 inputs, detected_outputs, [verify_returncode, verify_output],
                 [pipeline_merge]."""
    result = _ms._env_mgr.run_in_env(
        env_name, command,
        working_dir=working_dir or None,
        timeout=timeout_seconds,
        inputs=[],
        watch_dir=None,
    )
    if verify_command and result.get("returncode") == 0:
        vresult = _ms._env_mgr.run_in_env(
            env_name, verify_command,
            working_dir=working_dir or None,
            timeout=120,
        )
        verify_rc  = vresult.get("returncode", 1)
        verify_out = ((vresult.get("stdout") or "") + (vresult.get("stderr") or ""))[:500]
        result["verify_command"]   = verify_command
        result["verify_returncode"] = verify_rc
        result["verify_output"]    = verify_out
        if verify_rc != 0:
            result["returncode"] = verify_rc
            result["success"]    = False
            result["stderr"]     = (result.get("stderr") or "") + (
                f"\n\n[verify_command failed: {verify_command}]\n{verify_out}"
            )
    if pipeline_id:
        step_data = {
            "tool":               tool or default_step_tool(command),
            "subcommand":         subcommand or None,
            "purpose":            purpose or None,
            "command":            command,
            "returncode":         result.get("returncode"),
            "runtime_seconds":    result.get("runtime_seconds"),
            "installed_packages": installed_packages or [],
        }
        if verify_command:
            step_data["verify_command"]   = verify_command
            step_data["verify_returncode"] = result.get("verify_returncode")
        step_data = {k: v for k, v in step_data.items() if v is not None}
        idx = _ms._pipeline_state.add_install_step(pipeline_id, step_data, replace_step=step)
        # No more dual-write to draft.packages. The finalize-time package
        # builder picks up every `installed_packages` entry from successful
        # install_steps automatically — single source of truth.
        result["pipeline_merge"] = (
            {"status": "merged", "pipeline_id": pipeline_id, "install_step_index": idx}
            if idx is not None else
            {"status": "unknown_pipeline_id", "pipeline_id": pipeline_id}
        )
    _label_suffix = tool or subcommand or "cmd"
    return _ms._shrink_stdio_for_response(
        _install_outcome(result, "env_manager.install_command_ok", "env_manager.install_command_failed"),
        label=f"install.{env_name}.{_label_suffix}")


