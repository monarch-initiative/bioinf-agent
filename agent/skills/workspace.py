"""Where things live: the SYSTEM (the repo) and the ARTIFACTS (outside it).

The paradigm: tools/system in one place, the data and artifacts they produce
in another. Concretely:

``code_root()`` — THE SYSTEM
    The git checkout, self-contained: code, the per-clone conda + runtime
    (``.miniforge`` / ``.conda_runtime``), the tool environments it bootstraps
    (``envs/``) and the core/test data it validates with (``resources/``) —
    the last two generated, untracked, and rebuilt by setup. Clone it and it
    works; delete it and the *system* is gone, but never your artifacts.

``workspace_root()`` — THE ARTIFACTS
    Everything the agent PRODUCES: one directory per environment holding its
    image tarball, ENV report, recipes and attestation (``environments/<name>/``),
    built pipelines (``pipelines/``), job
    state and drafts (``scratch/``). Default ``~/bioinf_workspace`` —
    deliberately the same place the config menu offers as the local compute
    env's zone defaults, so one folder holds everything the agent makes.
    A NEW VERSION OF THE SYSTEM PLUGS INTO THE ARTIFACTS THAT ALREADY EXIST:
    the record is digest-addressed yaml, coupled to schemas, never to clones.

External to both, and owned by the user: ``~/.bioinf_agent/projects_access.yaml``
(see ``projects_access_path``) and the user's real data, wherever it lives.

RESOLUTION IS DETERMINISTIC AND NEVER RAISES. ``$BIOINF_WORKSPACE`` overrides
the artifact root (the test suite's sandbox seam, and the relocation hatch);
otherwise it is ``~/bioinf_workspace``, unconditionally — resolution consults
no filesystem state, so it cannot silently answer differently tomorrow.
Nothing here raises, deliberately: ``mcp_server`` builds artifact paths at
IMPORT, so a resolver that refuses costs the agent its entire tool surface.
Unusable roots are diagnosed by ``scripts/doctor.py``, where a human can act.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

#: The artifact root's directory name under $HOME. A default CONVENTION, not a
#: requirement — the config menu offers the same name as the local compute
#: env's zone defaults, and $BIOINF_WORKSPACE relocates it wholesale.
# Deliberately NOT "bioinf_agent": colliding with the repo's own directory
# name makes the split read as a leak rather than a design.
DEFAULT_WORKSPACE_NAME = "bioinf_workspace"


def code_root() -> Path:
    """The git checkout — this file is ``<root>/agent/skills/workspace.py``."""
    return Path(__file__).resolve().parents[2]


def runtime_env_dir() -> Path:
    """The runtime env setup.sh builds in the checkout (``.conda_runtime``): the
    interpreter the agent runs on, and nextflow with its own Java for running a
    rendered pipeline on this machine. ``scripts/activate.sh`` puts it on PATH."""
    return code_root() / ".conda_runtime"


def workspace_source() -> str:
    """WHICH of the two answers resolution used: ``env`` · ``default``.
    Reported by the doctor and by ``agent_status``, so a surprising path can
    be traced to the thing that chose it without reading this code."""
    return "env" if os.environ.get("BIOINF_WORKSPACE", "").strip() else "default"


def workspace_root() -> Path:
    """The artifact root. Never raises; see the module docstring.

    An override holding something that is not a path (an embedded NUL, a
    partial value) falls back rather than propagating: `Path.resolve` raises
    on those, and this function is on the import path of every tool the agent
    has.
    """
    raw = os.environ.get("BIOINF_WORKSPACE", "").strip()
    if raw:
        try:
            return Path(raw).expanduser().resolve()
        except (OSError, ValueError):
            pass
    return Path.home() / DEFAULT_WORKSPACE_NAME


# ---------------------------------------------------------------------------
# Zones
# ---------------------------------------------------------------------------
# Five, split across the two roots, and each answers "may I delete this?"
# differently — which is what makes the taxonomy teachable rather than
# arbitrary:
#
#   SYSTEM (in the checkout, untracked — setup rebuilds them):
#     envs         delete, rebuild from the recipe
#     resources    expensive to refetch, but refetchable — setup pulls them
#
#   ARTIFACTS (under workspace_root() — they outlive any clone):
#     scratch       delete freely — job state, drafts, step logs, the bridge's receipts
#     environments  NEVER delete — one directory per env: the record (ENV report,
#                   recipes, attestation) beside the image tarball it describes; the registry
#                   (_env_cache.json) at the top. The tarball alone is rebuildable
#                   from the recipe; the rest IS the deliverable
#     pipelines     delete, rebuild from the description its record carries   hand over as a directory
#     common_data   delete, refetch from the source URL the record names
#     experiments   delete freely — headless runs of the agent (scripts/experiments.py),
#                   each one a transcript plus the isolated workspace it produced
#
# Local zones auto-create on demand. The no-auto-mkdir rule is a CLUSTER rule
# about the user's territory; here the agent owns these directories, and a
# resolver that raised at import would leave the server with no tools at all.


def _zone(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _envs_path() -> Path:
    raw = os.environ.get("BIOINF_ENVS", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return code_root() / "envs"


def conda_envs_dir() -> Path:
    """Host conda tool envs — pre-freeze iteration. Part of the SYSTEM: lives
    in the checkout (untracked), rebuilt by the install primitives, dies with
    the clone. ``$BIOINF_ENVS`` overrides — the test suite's sandbox seam.
    """
    return _zone(_envs_path())


ENVIRONMENTS = "environments"
ENV_CACHE_FILE = "_env_cache.json"
def environments_dir() -> Path:
    """The environments zone — ``<workspace>/environments``, the same folder the
    config menu offers as the local compute env's container zone. One
    subdirectory per frozen env (``env_dir``) and the registry at the top
    (``env_cache_path``)."""
    return _zone(workspace_root() / ENVIRONMENTS)


_FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class NotAFileName(ValueError):
    """A name that was about to become a file or directory name and cannot be one."""


def not_a_file_name(name: str, what: str) -> str:
    """Why `name` cannot be the name of ONE file or directory, or "" when it can: letters,
    digits, `.`, `_` and `-`, beginning with a letter or digit, at most 128 characters.
    `what` says what the name is for (`environment name`, `job_id`).

    An environment, an install draft and a job are each kept under the name a caller typed.
    A slash, a `..` or a leading dot in that name would place the file somewhere else, so a
    tool that takes a new name refuses with this reason, and a lookup by such a name finds
    nothing."""
    if isinstance(name, str) and _FILE_NAME_RE.fullmatch(name):
        return ""
    return (f"{what} {name!r} cannot be a file name: use letters, digits, '.', '_' and '-', "
            "beginning with a letter or digit (at most 128 characters)")


def file_name(name: str, what: str) -> str:
    """`name`, for the path being built from it; raises `NotAFileName` when it cannot be
    one (`not_a_file_name`). Every path made from a caller's name is built through here,
    so a door that forgot to refuse still writes nothing outside its folder."""
    why = not_a_file_name(name, what)
    if why:
        raise NotAFileName(why)
    return name


def env_dir(name: str) -> Path:
    """One frozen environment's directory: ``<name>.tar`` once it ships, the ENV
    report, attestation and both recipe forms. Created on demand — the caller is
    about to write."""
    return _zone(environments_dir() / file_name(name, "environment name"))


#: A frozen env's record: what it holds and how it was proven (the ENV report),
#: where it came from (the attestation), and how to rebuild it (both recipe forms).
ENV_RECORD_SUFFIXES = (".ENV.html", ".attestation.json", ".recipe.yaml", ".recipe.md")


def env_record_files(name: str) -> list[Path]:
    """The files of frozen env `name`'s record that exist in its directory."""
    if not_a_file_name(name, "environment name"):
        return []
    d = environments_dir() / name
    return [d / f"{name}{s}" for s in ENV_RECORD_SUFFIXES if (d / f"{name}{s}").is_file()]


def env_cache_path() -> Path:
    """The registry of frozen envs (the EnvCache file)."""
    return environments_dir() / ENV_CACHE_FILE


def common_data_dir() -> Path:
    """Reference data the agent downloads for a LOCAL run — genomes, annotations,
    public databases — under ``<workspace>/common_data``, the same folder the config
    menu offers as the local compute env's common-data zone, so a local download
    lands where a cluster download lands on its env. Refetchable from its source URL;
    a pipeline's record pins a file it read by content, not by location."""
    return _zone(workspace_root() / "common_data")


def pipelines_dir() -> Path:
    """Built pipelines — one directory per pipeline (the typed record, the
    stage scripts, main.nf and nextflow.config, the samplesheet template, the
    explain page). An ARTIFACT: generated by build_pipeline from a written
    description, handed over as a directory, run without the agent."""
    return _zone(workspace_root() / "pipelines")


def experiments_dir() -> Path:
    """Headless runs of the agent (scripts/experiments.py) — one directory per
    experiment, one per run under it, each holding the transcript and the isolated
    workspace that run produced. An ARTIFACT: delete freely."""
    return _zone(workspace_root() / "experiments")


def scratch_dir(*parts: str) -> Path:
    """Transient state: job status, pipeline drafts, render staging, receipts.

    ``scratch_dir("jobs")`` rather than ``scratch_dir() / "jobs"`` so the
    subdirectory is created too — every caller wanted that and half of them
    remembered.
    """
    return _zone(workspace_root().joinpath("scratch", *parts))


def _resources_path() -> Path:
    raw = os.environ.get("BIOINF_RESOURCES", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return code_root() / "resources"


def resources_root() -> Path:
    """Reference genomes and test datasets. Part of the SYSTEM: setup pulls
    the whole core corpus into the checkout (untracked), so a fresh clone
    bootstraps itself and validates tools without asking where the data is.

    Relocatable via ``$BIOINF_RESOURCES`` for the shared-mount case (one
    institutional corpus feeding N clones) — and the test suite's sandbox seam.
    """
    return _zone(_resources_path())


def projects_access_path() -> Path:
    """The operator's command-and-control file.

    A FIXED machine-level home — ``~/.bioinf_agent/projects_access.yaml`` —
    the ``~/.ssh``/``~/.aws`` pattern: the file
    describes a compute world (clusters, accounts, directory grants) that
    belongs to the MACHINE, not to any clone and not to wherever the
    working-directory default happens to point, and it holds real hostnames
    and usernames, so a checkout is the wrong container twice over.
    DELIBERATELY decoupled from ``workspace_root()``: relocating the products
    must never relocate the config out from under the agent.

    ``$BIOINF_PROJECTS_ACCESS`` overrides with an explicit FILE path — the
    test suite's isolation seam, and the escape hatch for cloud machines
    whose ``$HOME`` is ephemeral.
    """
    env = os.environ.get("BIOINF_PROJECTS_ACCESS", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".bioinf_agent" / "projects_access.yaml"


def zones() -> dict[str, str]:
    """Every resolved location, for the doctor and ``agent_status``.

    The resolved paths have to be readable from inside the running system rather
    than inferred from this file, so that neither an agent nor a user has to
    remember the layout.

    DESCRIBES, never creates. The zone accessors above mkdir on demand because
    their caller is about to write; a report that conjured the directories it is
    reporting on could never say one was missing.
    """
    root = workspace_root()
    return {
        "code_root":        str(code_root()),
        "workspace_root":   str(root),
        "workspace_source": workspace_source(),
        # SYSTEM zones — in the checkout, untracked, rebuilt by setup.
        "envs":             str(_envs_path()),
        "resources":        str(_resources_path()),
        # ARTIFACT zones — under workspace_root(), they outlive any clone.
        "environments":     str(root / ENVIRONMENTS),
        "scratch":          str(root / "scratch"),
        "pipelines":        str(root / "pipelines"),
        "common_data":      str(root / "common_data"),
        "experiments":      str(root / "experiments"),
        # Through the resolver, never re-derived: the config home is DECOUPLED
        # from the workspace (fixed ~/.bioinf_agent), and a second spelling
        # here is exactly how the doctor once validated a file the agent
        # could not see.
        "projects_access":  str(projects_access_path()),
    }


# ---------------------------------------------------------------------------
# Guards — reported, never enforced at import
# ---------------------------------------------------------------------------

def home_containment_error(path: Path | str | None = None) -> str:
    """Why Docker will refuse to bind-mount this workspace, or "" if it won't.

    Docker Desktop shares a fixed set of host prefixes with the VM; a path
    outside them mounts as an empty directory rather than failing loudly, so a
    freeze validating "inside the image" would validate against nothing. Keeping
    the workspace under ``$HOME`` sidesteps the whole question.

    One implementation, two callers (setup and the doctor) — a containment rule
    re-typed at the second call site is how the two come to disagree about which
    machines are usable.
    """
    target = Path(path) if path is not None else workspace_root()
    try:
        target.resolve().relative_to(Path.home().resolve())
    except ValueError:
        return (f"{target} is outside $HOME ({Path.home()}). Docker bind-mounts "
                f"resolve against the Docker VM's shared prefixes, so an env "
                f"frozen here would validate against an empty directory. "
                f"Choose a workspace under $HOME.")
    return ""
