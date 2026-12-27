"""workflow_tools — the install draft, the inventory of what is built, and the R-deps helper.

The install draft (start / show / patch / discard) is where the install primitives
record their steps for `freeze` to replay inside the image; `list_installed_pipelines`
answers what is already frozen and built here; `fetch_r_package_deps` reads an R
package's DESCRIPTION before it is installed from GitHub.
"""
from __future__ import annotations

import json
import re
import urllib.request

# IMPORT-BINDING NOTE: singletons that tests monkeypatch (the L5 conftest
# swaps `_pipeline_state` to a tmp-rooted instance per test) MUST be reached
# through the mcp_server MODULE attribute, not captured as a bare name at
# import time — otherwise `monkeypatch.setattr(mcp_server, "_pipeline_state",
# ...)` only updates the module attr, not the bare ref this module would
# have captured. The pattern below (`_ms._pipeline_state` inside each tool)
# survives monkeypatching. `config` is included because tests can swap the
# config too, and the cost of going through `_ms.` is one attribute lookup.
from agent import mcp_server as _ms
from agent.mcp_server import mcp  # the FastMCP app is never monkeypatched
from agent.skills.outcomes import broke, proven  # terminal outcome tags


@mcp.tool()
def list_installed_pipelines(detail: bool = False) -> dict:
    """What has ALREADY been built here — check this before solving a tool again.

    Returns both layers:
      `envs[]`      — the frozen, content-addressed environments in the EnvCache.
                      These are the reusable "solved components": ask for one of
                      these tools again and freeze serves it BY DIGEST instead of
                      rebuilding. An env's `name` is what a pipeline stage's `env:`
                      and `run_command(env=…)` take.
      `pipelines[]` — the pipelines built here (`build_pipeline`): the directory,
                      the stages with the env each runs in, and the verdict of the
                      build's own proof run.

    COMPACT BY DEFAULT — enough to answer "do I already have this, and would it
    still be served?". Pass `detail=True` for image/content digests, platform,
    validation_locus, created_at, per-clause contract coverage, full per-tool
    version records and artifact paths (~5x larger).

    **`contract_ok` is earned, not remembered.** Every env is re-anchored against
    the full honesty contract AS YOU ASK (`env_honesty.check_build`, the same
    question freeze, run_command, build_pipeline and stage_apptainer_image ask at
    serve time). `contract_ok: False` means "on disk, but the serving paths would
    REFUSE it today" — a record whose green has expired, e.g. because a gate got
    stronger since it was frozen.

    **`assurance_unproven[]` — a green that rests on less.** `contract_ok` is a
    two-state answer to a three-state question: a clause can pass, fail, or have had
    NOTHING TO LOOK AT, and only the first two reach a boolean. This field names the
    ASSURANCE clauses that reached no verdict, so a record which passed without ever
    being tested on a point is distinguishable from one that was. Most commonly
    `VALIDATED_IN_IMAGE.discriminates` — the evidence was never re-run in a control
    image lacking the tool, so nothing establishes it would FAIL there. Absent when the
    contract was fully observed; re-freeze to earn it. (Disclosure-only shortfalls, like
    `shipped_binaries` on an adopt, stay on `detail=True` — they are unobserved on
    nearly every adopt record, and a warning that is always present is one nobody reads.)

    Compaction never hides a problem: `contract_violations[]` (naming the failing
    clause), `assurance_unproven[]`, a tool whose installed version DIVERGES from what
    was requested, and a pipeline whose proof did not pass all appear in the compact
    form too. Omitting what is absent or default is compression; omitting a warning is
    something else.
    """
    return _ms._list_pipelines(_ms.config, env_cache=_ms._env_cache, detail=detail)


# ---------------------------------------------------------------------------
# R package utilities
# ---------------------------------------------------------------------------

def _parse_dcf(text: str) -> dict[str, str]:
    """Parse a Debian Control File (R DESCRIPTION format) into a flat dict."""
    fields: dict[str, str] = {}
    current_key: str | None = None
    for line in text.splitlines():
        if line.startswith((" ", "\t")):
            if current_key:
                fields[current_key] += " " + line.strip()
        elif ":" in line:
            key, _, val = line.partition(":")
            current_key = key.strip()
            fields[current_key] = val.strip()
    return fields


_R_RUNTIME_INSTALL_RE = re.compile(
    r"""(?:BiocManager::install
        |install\.packages
        |requireNamespace            # if(!requireNamespace("X")) is the canonical lazy-install signal
        |library
        |require)
        \s*\(
    """,
    re.VERBOSE,
)

_R_RUNTIME_QUOTED_RE = re.compile(r"""(['"])([A-Za-z0-9._]+)\1""")


def _scan_r_runtime_installs(github_repo: str, ref: str) -> list[str]:
    """Look for `BiocManager::install("X")` / `install.packages("X")` calls in the
    R/ source directory of a GitHub R package. Returns a deduplicated list of
    package names. Best-effort — failures are silent (we still want the
    DESCRIPTION info to be returned)."""
    api_url = f"https://api.github.com/repos/{github_repo}/contents/R?ref={ref}"
    try:
        with urllib.request.urlopen(api_url, timeout=15) as resp:
            listing = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    found: set[str] = set()
    for entry in listing:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name", "")
        if not name.endswith(".R") and not name.endswith(".r"):
            continue
        raw_url = entry.get("download_url")
        if not raw_url:
            continue
        try:
            with urllib.request.urlopen(raw_url, timeout=15) as f:
                source = f.read().decode("utf-8", errors="replace")
        except Exception:
            continue
        # Strip comment lines so we don't grab examples from comments.
        cleaned = "\n".join(
            line for line in source.splitlines()
            if not line.lstrip().startswith("#")
        )
        # Find each call site, then pluck every quoted name from the argument list.
        for m in _R_RUNTIME_INSTALL_RE.finditer(cleaned):
            # The regex captures only the first name; scan the substring containing
            # the call's arg list for all quoted strings (handles c('a','b','c')).
            start = m.start()
            depth = 0
            i = start
            while i < len(cleaned) and cleaned[i] != "(":
                i += 1
            arglist_start = i + 1
            depth = 1
            i = arglist_start
            while i < len(cleaned) and depth > 0:
                if cleaned[i] == "(":
                    depth += 1
                elif cleaned[i] == ")":
                    depth -= 1
                i += 1
            arglist = cleaned[arglist_start:i-1]
            for q in _R_RUNTIME_QUOTED_RE.finditer(arglist):
                pkg = q.group(2)
                # Filter out obvious non-package strings (version numbers, paths, options)
                if pkg and not pkg.startswith(("/", "./", "http", "https")) and "." not in pkg[:1]:
                    if re.match(r"^[A-Za-z][A-Za-z0-9._]*$", pkg):
                        found.add(pkg)
    return sorted(found)


def _parse_pkg_list(raw: str) -> list[str]:
    """Extract bare package names from a comma-separated dep field, stripping version specs."""
    names = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name = re.split(r"[\s(]", item)[0].strip()
        if name and name != "R":
            names.append(name)
    return names


@mcp.tool()
def fetch_r_package_deps(github_repo: str, ref: str = "HEAD") -> dict:
    """Fetch the DESCRIPTION file from a GitHub R package and parse all dependencies.

    Use this BEFORE installing any R package from GitHub so you can pre-install
    all dependencies, then call remotes::install_github(..., dependencies=FALSE).

    github_repo: owner/repo, e.g. "jiabowang/GAPIT3"
    ref:         branch, tag, or commit SHA (default HEAD → main/master)

    Returns:
      package_name, version, r_version_required
      imports, depends, suggests, linking_to — raw dep name lists
      all_required  — union of imports + depends + linking_to (what must be installed)
      install_strategy — ordered steps: conda first, then BiocManager for everything
                         else (BiocManager resolves both CRAN and Bioconductor),
                         GitHub last with dependencies=FALSE."""
    url = f"https://raw.githubusercontent.com/{github_repo}/{ref}/DESCRIPTION"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            content = resp.read().decode("utf-8")
    except Exception as e:
        return broke("fetch_r_deps.fetch_failed", success=False, error=str(e), url=url)

    fields = _parse_dcf(content)

    imports    = _parse_pkg_list(fields.get("Imports", ""))
    depends    = _parse_pkg_list(fields.get("Depends", ""))
    suggests   = _parse_pkg_list(fields.get("Suggests", ""))
    linking_to = _parse_pkg_list(fields.get("LinkingTo", ""))

    r_ver_match = re.search(r"R\s*\(>=[^)]*\)", fields.get("Depends", ""))
    r_version_required = r_ver_match.group(0) if r_ver_match else ""

    all_required = sorted(set(imports + depends + linking_to))

    # Hunt for *undeclared* transitive deps — R packages whose .onLoad hooks or
    # zzz.R do `BiocManager::install("X")` / `install.packages("X")` for things
    # not listed in DESCRIPTION. GAPIT does this with snpStats; without this
    # discovery the agent learns about it only by the install failing.
    undeclared_runtime_installs = _scan_r_runtime_installs(github_repo, ref)
    undeclared_set = sorted({
        pkg for pkg in undeclared_runtime_installs
        if pkg not in set(all_required + suggests) and pkg != fields.get("Package", "")
    })

    return proven(
        "fetch_r_deps.parsed",
        success=True,
        github_repo=github_repo,
        ref=ref,
        url=url,
        package_name=fields.get("Package", ""),
        **{
        "version": fields.get("Version", ""),
        "r_version_required": r_version_required,
        "imports": imports,
        "depends": depends,
        "suggests": suggests,
        "linking_to": linking_to,
        "all_required": all_required,
        "undeclared_runtime_installs": undeclared_set,
        "install_strategy": [
            "1. For each dep in all_required, call search_package to check conda-forge "
            "(r-{lowercase}) and bioconda (bioconductor-{lowercase}) availability.",
            "2. Install all conda-available deps in one install_conda_packages call.",
            "3. For deps not found on conda, install via BiocManager — it resolves both "
            "CRAN and Bioconductor packages without needing to know which is which: "
            "Rscript -e \"lib<-file.path(Sys.getenv('CONDA_PREFIX'),'lib','R','library'); "
            "if(!requireNamespace('BiocManager',quietly=TRUE)) "
            "install.packages('BiocManager',lib=lib); "
            "BiocManager::install(c('pkg1','pkg2'), lib=lib, ask=FALSE, update=FALSE)\"",
            f"4. Finally: remotes::install_github('{github_repo}', "
            "lib=file.path(Sys.getenv('CONDA_PREFIX'),'lib','R','library'), "
            "dependencies=FALSE)",
        ],
    })


# ---------------------------------------------------------------------------
# The install draft
# ---------------------------------------------------------------------------

@mcp.tool()
def start_pipeline(pipeline_name: str, description: str) -> dict:
    """Open an INSTALL DRAFT (or silently resume an existing one).

    A draft is needed only when a tool is installed by something other than a clean
    conda package (pip, R, a jar, a git repo, a release binary, source): the install
    tools record each step in the draft, and `freeze(env_name, tools, pipeline_id=…)`
    replays those steps inside the image it builds. A tool that bioconda or
    conda-forge ships needs no draft: `freeze(env_name, tools=[…])` alone.

    Returns pipeline_id (= pipeline_name). Pass it to the install tools and to
    freeze. It names the install, not a pipeline you build later: `build_pipeline`
    takes its own name.

    Resume semantics: if a draft for this pipeline_name already exists (e.g.
    after an MCP restart mid-install), it is loaded and resumed silently;
    `resumed: true` is set in the return so you know. On resume, a `summary`
    block says what is already in the draft so you can continue from where the
    prior run left off or call discard_pipeline_draft and start fresh."""
    r = _ms._pipeline_state.start(pipeline_name, description)
    if r.get("resumed"):
        draft = _ms._pipeline_state.get_draft(pipeline_name) or {}
        install_steps = draft.get("install_steps", []) or []
        last_install = install_steps[-1] if install_steps else None
        r["summary"] = {
            "conda_env":            draft.get("conda_env"),
            "frozen_as":            draft.get("frozen_as"),
            "install_steps_count":  len(install_steps),
            "install_steps_failed": sum(1 for s in install_steps if s.get("returncode") not in (None, 0)),
            "packages_recorded":    len(draft.get("packages", []) or []),
            "last_install_tool":    last_install.get("tool") if last_install else None,
        }
    return r


@mcp.tool()
def discard_pipeline_draft(pipeline_id: str) -> dict:
    """Delete an install draft. Use when you want to start fresh with the same
    pipeline_name and don't want resume semantics. A frozen environment built from
    the draft is not touched."""
    return _ms._pipeline_state.discard(pipeline_id)


@mcp.tool()
def show_pipeline_draft(pipeline_id: str) -> dict:
    """Return the current accumulated draft for inspection. Does not modify
    or finalize anything."""
    draft = _ms._pipeline_state.get_draft(pipeline_id)
    if draft is None:
        return _ms._pipeline_state.unknown_draft_refusal("show_draft.unknown_pipeline", pipeline_id)
    return proven("show_draft.ok", pipeline_id=pipeline_id, draft=draft)


@mcp.tool()
def patch_pipeline(pipeline_id: str, patches: dict) -> dict:
    """Deep-merge agent-authored patches into the install draft. Accepts only the
    keys no primitive produces directly (`PipelineState.PATCHABLE_KEYS`):
    description, notes, final_summary, conda_env, created_at, python_version,
    runtime_environment, accelerator, license_gated, licenses, redistributable.

    This is where a licence or an accelerator claim is stated before the freeze:
    `licenses`, `license_gated`, `redistributable` and `accelerator` are read by
    `freeze` and checked against the image it ships.

    Patches to runtime-captured fields (pipeline_steps, install_steps, packages,
    verifications, search_cache, docker, env_status, docker_status, lock_sha256,
    frozen_as) are rejected — use the dedicated primitive instead so the record
    stays anchored to observed reality.

    Deletion: pass the literal string "__DELETE__" as a value inside a
    patchable key's subtree to remove that nested key. e.g.
    {"runtime_environment": {"min_ram_gb": "__DELETE__"}} drops the
    min_ram_gb hint while leaving the rest of runtime_environment intact.
    Use this rather than setting to None — None can trigger downstream
    attribute errors."""
    return _ms._pipeline_state.patch(pipeline_id, patches)
