#!/usr/bin/env python3
"""doctor.py — the bioinf-agent systems check.

One row per requirement, PASS/FAIL/SKIP, and every FAIL names its own fix —
"the gate is the guide", applied to setup. Run via `./scripts/setup.sh --check`
(preferred: uses the runtime env's python) or directly with any python3.

Deliberately stdlib-only: this script must be able to DIAGNOSE a machine where
the repo's dependencies are not installed yet, so it may not import them at
module level. Checks that need a dependency probe it in a subprocess of the
runtime env's python, which is the interpreter whose health is in question.

Exit code = number of FAIL rows (0 == healthy).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_SH = ROOT / "scripts" / "_env.sh"

# The resolver is stdlib-only and carries no third-party import, so it is safe to
# use from a script whose job is to diagnose a machine with no dependencies
# installed. Importing it — rather than re-deriving the layout here — is the whole
# point: a systems check that computes paths its own way can report PASS for
# directories the agent never looks at.
sys.path.insert(0, str(ROOT))
from agent.skills import workspace   # noqa: E402

ROWS: list[tuple[str, str, str, str]] = []   # (verdict, name, detail, fix)


def row(verdict: str, name: str, detail: str, fix: str = "") -> None:
    ROWS.append((verdict, name, detail, fix))


def run(argv: list[str], timeout: int = 15, cwd: str | None = None) -> tuple[int, str]:
    """rc + combined output; never raises."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           timeout=timeout, cwd=cwd or str(ROOT))
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"


_RUNTIME_PY_FALLBACK = ROOT / ".conda_runtime" / "bin" / "python"


def _runtime_py() -> Path:
    """The runtime interpreter, per scripts/_env.sh — its CLI prints the path whether
    or not the env exists, so a missing runtime can still be reported by path. Falls
    back to the literal if _env.sh is absent or answers something unexpected;
    check_runtime_env then reports the missing env, which is the real finding."""
    if not ENV_SH.is_file():
        return _RUNTIME_PY_FALLBACK
    _, out = run(["bash", str(ENV_SH), "runtime-python"])
    line = out.splitlines()[-1].strip() if out else ""
    return Path(line) if line.endswith("bin/python") else _RUNTIME_PY_FALLBACK


RUNTIME_PY = _runtime_py()


# --- conda -------------------------------------------------------------------
def check_conda() -> None:
    """Ask scripts/_env.sh rather than carrying a second path list, so this row
    reports on the same conda setup.sh and the launcher use."""
    if not ENV_SH.is_file():
        row("FAIL", "conda", "scripts/_env.sh missing — cannot resolve conda",
            "restore it from git; it is the single conda/interpreter resolver")
        return
    rc, conda = run(["bash", str(ENV_SH), "conda"])
    if rc != 0 or not conda:
        row("FAIL", "conda", "no repo-private miniforge at ./.miniforge (the ONE conda "
                             "this system uses — machine condas are never consulted)",
            "run ./scripts/setup.sh — it installs it automatically, nothing outside the repo dir")
        return
    conda = conda.splitlines()[-1].strip()
    rc, out = run([conda, "--version"])
    row("PASS" if rc == 0 else "FAIL", "conda",
        f"{out.splitlines()[0] if out else conda} ({conda})",
        "" if rc == 0 else "conda exists but won't run — reinstall miniforge")


# --- the runtime env ---------------------------------------------------------
def check_nextflow() -> None:
    """The samplesheet form of a rendered pipeline runs on Nextflow, and the agent
    proves it here before handing it over — so the engine has to be in the runtime env."""
    prefix = RUNTIME_PY.parent.parent
    nf = prefix / "bin" / "nextflow"
    if not nf.exists():
        row("FAIL", "nextflow", "not in .conda_runtime — re-run ./scripts/setup.sh (it installs "
                                "nextflow into the runtime env)")
        return
    # Nextflow's launcher honours JAVA_HOME/JAVA_CMD over the JDK beside it; point it at
    # the runtime env's own so a stray system Java cannot answer for it.
    jvm = prefix / "lib" / "jvm"
    env = dict(os.environ, JAVA_HOME=str(jvm), JAVA_CMD=str(jvm / "bin" / "java"))
    try:
        run_ = subprocess.run([str(nf), "-v"], capture_output=True, text=True, timeout=120, env=env)
        out = (run_.stdout + run_.stderr).strip()
        rc = run_.returncode
    except Exception as e:
        row("FAIL", "nextflow", f"{nf} does not answer: {type(e).__name__}: {e}")
        return
    if rc != 0:
        row("FAIL", "nextflow", f"{nf} -v failed: {out.splitlines()[-1] if out else rc}",
            "re-run ./scripts/setup.sh (re-installs nextflow and its JDK into the runtime env)")
        return
    row("PASS", "nextflow", (out.splitlines()[-1] if out else str(nf)) + " (runtime env)")


def check_runtime_env() -> None:
    if not RUNTIME_PY.exists():
        row("FAIL", "runtime env", ".conda_runtime/ missing — the MCP server has no interpreter",
            "run ./scripts/setup.sh (creates it and installs the agent into it)")
        return
    rc, out = run([str(RUNTIME_PY), "-c",
                   "import sys, fastmcp; print(sys.version.split()[0], fastmcp.__version__)"])
    if rc != 0:
        row("FAIL", "runtime env",
            f".conda_runtime exists but can't import the deps: {out.splitlines()[-1] if out else 'unknown'}",
            "re-run ./scripts/setup.sh (re-installs the agent into the runtime env)")
        return
    pyver, mcpver = (out.split() + ["?", "?"])[:2]
    row("PASS", "runtime env", f".conda_runtime — Python {pyver}, fastmcp {mcpver}")


def check_agent_import() -> None:
    if not RUNTIME_PY.exists():
        row("SKIP", "agent import", "no runtime env (see above)")
        return
    rc, out = run([str(RUNTIME_PY), "-c",
                   "import agent, os; print(os.path.dirname(os.path.abspath(agent.__file__)))"])
    if rc != 0:
        row("FAIL", "agent import", out.splitlines()[-1] if out else "import failed",
            "re-run ./scripts/setup.sh (editable-installs this checkout into the runtime env)")
        return
    where = Path(out.splitlines()[-1])
    if ROOT in where.parents or where == ROOT / "agent":
        row("PASS", "agent import", f"agent @ {where} (this checkout)")
    else:
        row("FAIL", "agent import", f"agent resolves to {where}, not this checkout",
            "a site-packages copy is shadowing the editable install — "
            "pip uninstall bioinf-agent in the runtime env, then re-run ./scripts/setup.sh")


# --- docker ------------------------------------------------------------------
def check_docker() -> None:
    rc, out = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20)
    if rc == 0 and out:
        row("PASS", "docker", f"daemon up (server {out.splitlines()[-1]})")
        # The daemon's VM is what a build and a local run get; a genome-scale build or
        # run needs more memory than the default, and the limit is otherwise invisible.
        rc2, size = run(["docker", "info", "--format", "{{.MemTotal}} {{.NCPU}}"], timeout=20)
        parts = size.split()[-2:] if rc2 == 0 else []
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            gib = int(parts[0]) / 1024 ** 3
            row("PASS", "docker vm",
                f"{gib:.0f} GiB memory, {parts[1]} cpus for builds and local runs"
                + ("" if gib >= 16 else
                   " (a genome-scale build or run may need more: Docker Desktop → Settings → Resources)"))
    elif rc == 127:
        row("FAIL", "docker", "docker CLI not found",
            "install Docker Desktop (macOS; or colima for a no-Desktop daemon: "
            "`brew install colima docker && colima start`) or docker-ce (Linux); "
            "freeze/validate need the daemon")
    else:
        row("FAIL", "docker", "daemon not reachable",
            "start Docker Desktop (or `colima start`) / `systemctl start docker`, "
            "then re-run --check")


# --- MCP registration --------------------------------------------------------
def check_mcp_registration() -> None:
    mcp_json = ROOT / ".mcp.json"
    launcher = ROOT / "scripts" / "start_mcp_server.sh"
    if not mcp_json.exists():
        row("FAIL", "mcp register", ".mcp.json missing from the repo root",
            "restore it from git — MCP clients discover the server through this file")
        return
    try:
        servers = json.loads(mcp_json.read_text()).get("mcpServers", {})
    except Exception as e:
        row("FAIL", "mcp register", f".mcp.json unparseable: {e!r}",
            "restore it from git")
        return
    if "bioinf" not in servers:
        row("FAIL", "mcp register", f".mcp.json has servers {sorted(servers)} — no 'bioinf'",
            "restore .mcp.json from git")
        return
    if not os.access(launcher, os.X_OK):
        row("FAIL", "mcp register", "scripts/start_mcp_server.sh is not executable",
            "chmod +x scripts/start_mcp_server.sh")
        return
    row("PASS", "mcp register", ".mcp.json → bioinf via scripts/start_mcp_server.sh")


# --- workspace ---------------------------------------------------------------
def check_workspace() -> None:
    """PRINT the resolved locations. Two surfaces disagreeing about where a file
    lives is invisible until something reports both, so this row states the
    artifact root and how it was chosen. The default (~/bioinf_workspace) is
    the normal converged state, not a missing choice."""
    z = workspace.zones()
    root = Path(z["workspace_root"])
    src = {"env":     "from $BIOINF_WORKSPACE",
           "default": "the default"}[z["workspace_source"]]

    err = workspace.home_containment_error(root)
    if err:
        row("FAIL", "artifacts", err,
            "set $BIOINF_WORKSPACE to a directory under $HOME")
    else:
        row("PASS", "artifacts", f"{root} — {src}")


def print_layout() -> None:
    """The resolved zones, listed after the rows. Informational, not a verdict:
    an absent zone is created on first write, so its absence says "nothing has
    run here yet", not "broken"."""
    z = workspace.zones()
    print("\nlayout")
    print(f"  system      {z['code_root']}  (the checkout — code + envs + test data)")
    for key in ("envs", "resources"):
        mark = "*" if Path(z[key]).exists() else " "
        print(f"   {mark} {key:<10} {z[key]}")
    print(f"  artifacts   {z['workspace_root']}  (what the agent produces — outlives any clone)")
    for key in ("environments", "scratch", "pipelines", "common_data", "experiments"):
        mark = "*" if Path(z[key]).exists() else " "
        print(f"   {mark} {key:<10} {z[key]}")
    print("  (* = present; the rest are created on first write)")


# --- core data ---------------------------------------------------------------
def check_core_data() -> None:
    z = workspace.zones()
    core = Path(z["resources"]) / "core_test_data_hg38"
    # manifest.yaml enumerates the read-dataset corpus; setup pulls the whole
    # corpus (there is no partial mode), so its absence means an incomplete
    # bootstrap, same as a missing genome.
    chr22 = core / "genome" / "chr22.fa"
    manifest = core / "manifest.yaml"
    core_env = Path(z["envs"]) / "bioinf_core_tools"
    missing = [str(p) for p in (chr22, manifest, core_env) if not p.exists()]
    if missing:
        row("FAIL", "core data", f"missing: {', '.join(missing)}",
            "run ./scripts/setup.sh (bootstraps the core_tools env + the test-data corpus)")
        return
    # A manifest is there once ONE dataset is: compare it with the corpus setup declares.
    declared = ROOT / "config" / "core_datasets.yaml"
    code = ("import json, sys, yaml; from pathlib import Path; "
            "from agent.skills.core_test_data import corpus_gaps; "
            "print(json.dumps(corpus_gaps(Path(sys.argv[1]), yaml.safe_load(Path(sys.argv[2]).read_text()) or {})))")
    rc, out = run([str(RUNTIME_PY), "-c", code, str(core), str(declared)], timeout=60)
    gaps = _first_json_line(out) if rc == 0 else None
    if not isinstance(gaps, dict):
        row("SKIP", "core data", "chr22 reference, a manifest and the core_tools env are there; the corpus could "
            f"not be compared with {declared.name}: {out.splitlines()[-1] if out else rc}")
        return
    if gaps.get("required"):
        row("FAIL", "core data", f"{len(gaps['required'])} dataset(s) setup declares are not in the corpus: "
            f"{', '.join(gaps['required'])}",
            "run ./scripts/setup.sh again: it keeps what is there and fetches only what is missing")
        return
    optional = gaps.get("best_effort") or []
    row("PASS", "core data", "chr22 reference + core_tools env + every required dataset present"
        + (f" (not fetched, best-effort: {', '.join(optional)})" if optional else ""))


# --- HPC bridge (optional) ---------------------------------------------------
def check_hpc_config() -> None:
    cfg = Path(workspace.zones()["projects_access"])
    if not cfg.exists():
        row("SKIP", "compute envs", "no projects_access.yaml — no declared compute "
            "envs (fine; ./scripts/config.sh declares where the agent may run jobs: "
            "this machine, an HPC cluster, or both)")
        return
    if not RUNTIME_PY.exists():
        row("SKIP", "hpc bridge", "projects_access.yaml present, but no runtime env to parse it with")
        return
    # Delegate to the menu's own --validate: it runs compute_access.load_access,
    # which is the loader the agent enforces at drive time. A shallow parse here
    # would report PASS on a file the first bridge call rejects.
    # --file pins it to the file checked above. Without it the menu resolves its
    # own default, so this check could report on a different path than the one it
    # just found.
    rc, out = run([str(RUNTIME_PY), str(ROOT / "scripts" / "configure.py"),
                   "--validate", "--file", str(cfg)])
    if rc != 0:
        detail = out.splitlines()[-1].strip() if out else "?"
        row("FAIL", "hpc bridge", f"projects_access.yaml is not loadable: {detail}",
            "run ./scripts/config.sh — it validates every save against the same loader")
        return
    rc, out = run([str(RUNTIME_PY), "-c", (
        "import yaml, pathlib; "
        f"d = yaml.safe_load(pathlib.Path({str(cfg)!r}).read_text()) or {{}}; "
        "print(len(d.get('compute_envs') or []), len(d.get('projects') or []))")])
    n_envs, n_projects = (out.split() + ["0", "0"])[:2]
    row("PASS", "hpc bridge", f"projects_access.yaml — {n_envs} compute env(s), "
        f"{n_projects} project(s), loads clean (reachability is probed at drive time)")
    check_bridge_prerequisites(cfg)


def _first_json_line(text: str):
    """The first line that parses as JSON, or None. `run` returns stdout and
    stderr concatenated, so a stray warning from the child python must not
    silently turn a declared bridge into zero rows."""
    for line in text.splitlines():
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def check_bridge_prerequisites(cfg: Path) -> None:
    """The two manual prerequisites a declared bridge stands on — a live ssh
    ControlMaster session (the bridge is BatchMode-only and never prompts) and,
    when an env picks the Globus wire, a globus CLI that answers. Probed only
    for what the config actually declares; nothing here opens a new connection."""
    rc, out = run([str(RUNTIME_PY), "-c", (
        "import json, yaml, pathlib; "
        f"d = yaml.safe_load(pathlib.Path({str(cfg)!r}).read_text()) or {{}}; "
        "print(json.dumps([{'name': e.get('name'), 'type': e.get('type'), "
        "'host': e.get('host'), 'user': e.get('user'), "
        "'wire': ((e.get('data_transfer') or {}).get('type'))} "
        "for e in (d.get('compute_envs') or []) if isinstance(e, dict)]))")])
    envs = _first_json_line(out) if rc == 0 else None
    if envs is None:
        row("SKIP", "bridge prereqs",
            f"could not read the env list to probe (rc={rc}) — the rows below "
            f"this one were not checked, not passed")
        return

    for env in envs:
        if env.get("type") != "ssh" or not env.get("host"):
            continue
        target = (f"{env['user']}@{env['host']}" if env.get("user") else env["host"])
        # `ssh -O check` asks the LOCAL ControlMaster socket whether a session is
        # alive — it never dials the host, so this is safe to run unattended.
        rc2, _ = run(["ssh", "-O", "check", target], timeout=10)
        if rc2 == 0:
            row("PASS", f"ssh session ({env['name']})",
                f"live ControlMaster socket for {target}")
        else:
            row("SKIP", f"ssh session ({env['name']})",
                f"no live ControlMaster session for {target} — fine until you "
                f"drive the bridge; then open `ssh {target}` in a separate "
                f"terminal and leave it open (needs a ControlMaster block in "
                f"your ssh config — the bridge rides that socket in BatchMode)")

    if any(env.get("wire") == "globus" for env in envs):
        # PATH first, then the runtime env's copy — setup installs it there, and
        # a broken PATH copy must not mask a working runtime one. FAIL (not SKIP)
        # when neither answers: unlike the ssh session, which is a per-drive
        # manual step, the CLI is setup's job — its absence means a broken install.
        exe = shutil.which("globus") or str(RUNTIME_PY.parent / "globus")
        rc3, _ = run([exe, "version"], timeout=15)
        if rc3 != 0 and exe != str(RUNTIME_PY.parent / "globus"):
            exe = str(RUNTIME_PY.parent / "globus")
            rc3, _ = run([exe, "version"], timeout=15)
        if rc3 == 0:
            row("PASS", "globus CLI",
                f"answers at {exe} (an env declares the Globus wire; login state "
                f"is checked at first transfer — `globus login` if it refuses)")
        else:
            row("FAIL", "globus CLI",
                "an env declares data_transfer: globus but no globus CLI answers",
                "re-run ./scripts/setup.sh (installs globus-cli into the runtime "
                "env), then `globus login`")


def main() -> int:
    print(f"bioinf-agent systems check — {ROOT}")
    check_workspace()
    check_conda()
    check_runtime_env()
    check_nextflow()
    check_agent_import()
    check_docker()
    check_mcp_registration()
    check_core_data()
    check_hpc_config()

    width = max(len(n) for _, n, _, _ in ROWS)
    fails = 0
    for verdict, name, detail, fix in ROWS:
        print(f"[{verdict}] {name.ljust(width)}  {detail}")
        if verdict == "FAIL":
            fails += 1
            if fix:
                print(f"{' ' * (width + 8)}fix: {fix}")
    n_pass = sum(1 for v, *_ in ROWS if v == "PASS")
    n_skip = sum(1 for v, *_ in ROWS if v == "SKIP")
    print(f"{n_pass} passed, {fails} failed, {n_skip} skipped")
    print_layout()
    return fails


if __name__ == "__main__":
    sys.exit(main())
