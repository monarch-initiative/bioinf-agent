"""
Snapshot the on-disk file structure of a project's authorized directories.

Constrained operation contract
------------------------------
The agent's ONLY shell invocation through this module is `find` with a
fixed `-printf` template — plus, in deep mode, an optional `-name <glob>`
and a `| head -n <cap>`, and in summary mode `-name <glob>` and a fixed
`awk` program that adds the sizes up, under `timeout`. The path and glob
are the only string variables; both are `shlex.quote`'d before remote
(SSH) invocation, the cap is a validated int, and local invocation uses NO
subprocess at all.

Three modes (the `file_name_only` contract)
-------------------------------------------
OVERVIEW (no `path` argument): every authorized dir at ONE level — the
root + its immediate children, subdirs by name only. This is the cheap
orientation call and its shape is unchanged.

DEEP LISTING (`path=` under any granted dir): RECURSIVE, the whole
subtree, optionally filtered by `name_glob`, capped at `max_entries` per
call. The cap is a transport bound, not a visibility bound: it is
caller-raisable without ceiling, and a truncated result SAYS so
(`truncated: true` + a note naming the remedy) — never silently short.
Why the cap, not a declare-every-subdir rule: on a dir that also grants
`exec`, a job could emit a recursive listing anyway, so per-subdir
declarations would bound the polite path while bounding nothing real;
what actually needs bounding is a single call hanging a network
filesystem or returning an unbounded blob, which the cap + glob handle
honestly.
The grant itself is still the boundary: a `path` outside every granted
directory raises PermissionDenied before any subprocess.

SUMMARY (`path=` and `summary=True`): the file count and total bytes per
child of `path`, added up where the files are, so a tree of any size
answers in one row per child; a walk that could not read everything, or
ran out of time, says so beside totals that leave the rest out.

Permission gate
---------------
Before any subprocess runs, every directory we plan to walk is verified:
project-declared paths via `compute_access.check_permission(project, env,
path, 'snapshot')` (requires `file_name_only` in the entry's permissions),
and env-level scratch/common_data targets via
`check_env_target_capability` (see `_snapshot_paths_for_env`). A path in
neither, or with the wrong permissions, raises `PermissionDenied` —
fail-closed, no shell, no leak.

Multi-env projects
------------------
A project may list multiple envs in `compute_envs:`. The snapshot
iterates each, walks each env's authorized directories, and aggregates
the result with `compute_env` tagged on every entry so the downstream
consumer can partition by env.

This module exposes a single function: `snapshot_project(project_name)`.
Adding a new operation (one not already in
`compute_access.OPERATION_REQUIRES`) requires a new entry there, a new
gate call, and a new cheat-guard test under
tests/integration/honesty/L14_compute_env_safety/.
"""
from __future__ import annotations

import fnmatch
import os
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent.skills import compute_access
from agent.skills.outcomes import refused
from agent.skills.transfer import _under


# The single shell shape this module emits. Pinned by a test.
# %p path, %s size in bytes, %T@ mtime (unix epoch float), %y type (f|d|l).
_FIND_PRINTF = r"%p\t%s\t%T@\t%y\n"


def _local_walk(path: str) -> list[dict]:
    """The local-mode walk — root + IMMEDIATE children only, no recursion.

    Mirrors the SSH mode's `find -maxdepth 1`. The one-level contract is
    deliberate (see module docstring): a single declaration buys the agent
    visibility into exactly one directory's contents, not its subtree.
    Subdirs are listed BY NAME (so the agent can SEE "there's a samples/
    dir") but their interiors require a separate declaration.

    Uses pathlib directly — ZERO subprocess. The shell surface for local
    snapshots is empty. GNU find's `-printf` isn't portable to BSD find
    (macOS), and we don't want to depend on `gfind` being installed; a
    handful of `stat()` calls is bounded, cancelable, and platform-
    independent. Same return shape as the SSH/find parser, so downstream
    code treats both modes identically."""
    root = Path(path)
    if not root.exists():
        return []
    targets: list[Path] = [root]
    if root.is_dir():
        try:
            targets.extend(root.iterdir())
        except (PermissionError, OSError):
            # Read on the directory denied (rare for an authorized path,
            # but a hostile mount could surface it). Return just the root.
            pass
    out: list[dict] = []
    for p in targets:
        try:
            st = p.stat()
        except (OSError, FileNotFoundError):
            continue
        if p.is_file():
            t = "file"
        elif p.is_dir():
            t = "dir"
        elif p.is_symlink():
            t = "link"
        else:
            t = "?"
        out.append({"path": str(p), "size": st.st_size,
                    "mtime": float(st.st_mtime), "type": t})
    return out


def _ssh_remote_cmd(path: str) -> str:
    """The remote-mode command string passed as `ssh user@host '<this>'`.
    Path is the ONLY interpolated piece and is `shlex.quote`'d. Returns the
    literal string that the remote shell will execute. Pinned by a test
    asserting this exact shape.

    `-maxdepth 1` enforces the one-level visibility contract on the remote
    side, matching the local walk. The agent sees the root + its
    immediate children; the subtree below is invisible until the user
    declares it as a separate authorized directory."""
    q = shlex.quote(path)
    return (f"find {q} -maxdepth 1 '(' -type f -o -type d ')' "
            f"-printf {shlex.quote(_FIND_PRINTF)}")


#: How long a recursive walk runs where the files are before it stops and says so,
#: under the stream watchdog. A walk the caller has stopped waiting for would otherwise
#: go on reading the tree on the login node.
_WALK_S = 480


def _ssh_remote_cmd_deep(path: str, name_glob: Optional[str],
                         max_entries: int) -> str:
    """The deep-mode remote command: recursive find, optional basename glob,
    capped by `head`. Pinned by a test, like the overview shape.

    The cap asks for ONE MORE line than the caller's limit — seeing cap+1
    lines is how truncation is DETECTED rather than guessed. The command's
    status is the walk's own, except that a walk `head` ended by closing the
    pipe (141, the cap) is a success: so a walk `timeout` stopped at `_WALK_S`
    (124) or one that could not read everything never reads as whole. path and
    glob are shlex.quote'd; the cap is an int by the time it is interpolated
    (validated at the entry point)."""
    q = shlex.quote(path)
    glob_part = f"-name {shlex.quote(name_glob)} " if name_glob else ""
    walk = (f"timeout {_WALK_S} find {q} '(' -type f -o -type d ')' {glob_part}"
            f"-printf {shlex.quote(_FIND_PRINTF)} | head -n {int(max_entries) + 1}; "
            f's=${{PIPESTATUS[0]}}; [ "$s" -ne 141 ] || exit 0; exit "$s"')
    return f"bash -c {shlex.quote(walk)}"


def _remote_error(env_name: str, env: dict, path: str, rc: int, stderr: str, error: str) -> dict:
    """One env's failure, as the listing and the summary report it."""
    err: dict = {"compute_env": env_name, "path": path, "error": error, "stderr": (stderr or "")[-500:]}
    if (hint := _ssh_failure_hint(stderr or "", env.get("host", ""))) is not None:
        err["hint"] = hint
    return err


def _ssh_remote_cmd_summary(path: str, name_glob: Optional[str]) -> str:
    """The summary-mode remote command: each file's size and path under `path`,
    added up on the remote side per child of `path` (`.` for the files directly
    in it), so the answer is one line per child however many files there are.
    `find` stops at `_WALK_S` and pipefail carries its status out, so a
    walk that was cut short or could not read everything never reads as whole.
    A line that does not open with a size (a name with a newline in it) is not
    counted twice. path and glob are shlex.quote'd."""
    glob_part = f"-name {shlex.quote(name_glob)} " if name_glob else ""
    size_and_path = shlex.quote(r"%s\t%P\n")
    tab = shlex.quote(r"\t")
    add_up = shlex.quote(r'$1 ~ /^[0-9]+$/ && NF > 1 {i = index($2, "/"); k = i ? substr($2, 1, i - 1) : "."; '
                         r'n[k]++; b[k] += $1} END {for (k in n) printf "%s\t%d\t%.0f\n", k, n[k], b[k]}')
    walk = (f"set -o pipefail; timeout {_WALK_S} find {shlex.quote(path)} -type f {glob_part}"
            f"-printf {size_and_path} | awk -F {tab} {add_up}")
    return f"bash -c {shlex.quote(walk)}"


def _local_summary(path: str, name_glob: Optional[str]) -> tuple[list[dict], list[str]]:
    """`_ssh_remote_cmd_summary`'s answer for a path on this machine — regular files
    only, as `find -type f` counts them — and what could not be read."""
    root = Path(path)
    if root.is_file():
        return [{"name": ".", "files": 1, "bytes": root.stat().st_size}], []
    if not root.exists():
        return [], [f"{path}: no such file or directory"]
    unread: list[str] = []
    totals: dict[str, list[int]] = {}
    for dirpath, _dirs, filenames in os.walk(root, onerror=lambda e: unread.append(f"{e.filename}: {e.strerror}")):
        for name in filenames:
            f = Path(dirpath, name)
            if (name_glob and not fnmatch.fnmatch(name, name_glob)) or f.is_symlink() or not f.is_file():
                continue
            parts = f.relative_to(root).parts
            t = totals.setdefault(parts[0] if len(parts) > 1 else ".", [0, 0])
            t[0] += 1
            t[1] += f.stat().st_size
    return [{"name": k, "files": n, "bytes": b} for k, (n, b) in totals.items()], unread


def _parse_summary(stdout: str) -> list[dict]:
    """`name<TAB>files<TAB>bytes` lines; any other line (a login banner) is skipped."""
    out = []
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            out.append({"name": parts[0], "files": int(parts[1]), "bytes": int(parts[2])})
    return out


def _local_walk_deep(path: str, name_glob: Optional[str],
                     max_entries: int) -> tuple[list[dict], bool]:
    """The local deep walk — recursive, glob-filtered, capped. ZERO
    subprocess, mirroring `_local_walk`. Returns (entries, truncated);
    the walk STOPS as soon as the cap is exceeded, so a huge tree costs
    what the cap allows, not what the tree holds."""
    root = Path(path)
    if not root.exists():
        return [], False

    def entry(p: Path) -> Optional[dict]:
        try:
            st = p.stat()
        except (OSError, FileNotFoundError):
            return None
        t = "file" if p.is_file() else "dir" if p.is_dir() else \
            "link" if p.is_symlink() else "?"
        return {"path": str(p), "size": st.st_size,
                "mtime": float(st.st_mtime), "type": t}

    matches = (lambda name: True) if not name_glob else \
        (lambda name: fnmatch.fnmatch(name, name_glob))
    out: list[dict] = []
    if root.is_file():
        if matches(root.name) and (e := entry(root)) is not None:
            out.append(e)
        return out, False
    if matches(root.name) and (e := entry(root)) is not None:
        out.append(e)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames) + sorted(filenames):
            if not matches(name):
                continue
            if (e := entry(Path(dirpath) / name)) is not None:
                out.append(e)
            if len(out) > max_entries:
                return out[:max_entries], True
    return out, False


def _ssh_argv(env: dict, remote_cmd: str) -> list[str]:
    """Build the ssh argv. user@host comes from the validated compute_env;
    remote_cmd is the pre-built (and quoted) find invocation."""
    host = env["host"]
    user = env.get("user")
    target = f"{user}@{host}" if user else host
    # `-n`: ssh reads its stdin and forwards it to the remote command. This
    # process's stdin is the MCP transport, so ssh gets /dev/null instead.
    # `-o BatchMode=yes` so a missing ssh-agent fails fast instead of
    # interactively prompting for a password (which would deadlock the agent).
    return ["ssh", "-n", "-o", "BatchMode=yes", target, remote_cmd]


#: Shell functions for a check the login node makes. The cluster filesystem is mounted
#: there over NFS, which keeps a lookup's "not there" for up to a minute, so a path
#: another node wrote since (a Globus transfer, a compute job) still reads as missing.
#: `seen P` is `[ -e P ]` that, before answering no, opens the nearest directory the
#: node can see (`fresh`; opening one makes the client re-read it) and looks again.
_SEEN_FN = ('fresh() { d=$1; until [ -d "$d" ]; do d=$(dirname "$d"); done; : 2>/dev/null <"$d" || :; }; '
            'seen() { [ -e "$1" ] || { fresh "$(dirname "$1")"; [ -e "$1" ]; }; }; ')


def _login_shell(script: str) -> str:
    """`script` as ssh runs it in a login shell, which reads the profile that puts the
    cluster's tools (module, sacct, sbatch, apptainer) on PATH. Its output starts on a
    line of its own: a profile that prints without a final newline would otherwise
    glue its text onto the first line a check reads."""
    return f"bash -lc {shlex.quote('echo; ' + script)}"


def _ssh_failure_hint(stderr: str, host: str) -> Optional[str]:
    """Detect well-known ssh failure modes and return a user-facing hint.

    The most common failure in our setup is "no open ControlMaster
    connection" — the user hasn't run `ssh <host>` in their interactive
    terminal yet (or has closed it). BatchMode then tries to authenticate
    with no method available and dies with "Permission denied".

    Returning a concrete next-step message in the snapshot result means the
    user sees "run `ssh hpc-agent` to open a session" instead of an opaque
    rc=255. Returns None if no known pattern matches."""
    s = stderr or ""
    if ("Permission denied" in s
            or "Connection closed by remote host" in s
            or "no matching host key" in s
            or "Host key verification failed" in s):
        return (
            f"Looks like there's no open ssh session to '{host}'. "
            f"Open a terminal and run `ssh {host}` to authenticate "
            f"(you'll be prompted for your password by ssh itself; the "
            f"agent never sees or stores it). Leave that terminal open, "
            f"then retry the snapshot. The agent piggybacks on your open "
            f"session — closing the terminal cleanly ends everything.")
    if "Could not resolve hostname" in s or "Name or service not known" in s:
        return (
            f"ssh can't resolve hostname '{host}'. Check `~/.ssh/config` "
            f"for the Host alias, or your network connection.")
    if "Connection timed out" in s or "Network is unreachable" in s:
        return (
            f"ssh to '{host}' timed out / network unreachable. "
            f"Are you on the right VPN / network?")
    return None


def _parse_find_output(stdout: str) -> list[dict]:
    """Parse the tab-separated output of `find -printf '%p\\t%s\\t%T@\\t%y\\n'`
    into the canonical entry-dict shape. A stray line (ssh banner, etc.)
    fails parsing and is dropped silently — the captured returncode
    would have caught a real find failure already."""
    out: list[dict] = []
    for line in stdout.splitlines():
        try:
            path, size, mtime, type_char = line.split("\t")
            out.append({
                "path":  path,
                "size":  int(size),
                "mtime": float(mtime),
                "type":  {"f": "file", "d": "dir", "l": "link"}.get(type_char, "?"),
            })
        except ValueError:
            continue
    return out


#: The env zones a project may list, each with its getter and whether what it lists is
#: the project's own namespace under the zone (scratch) or the zone itself — the rule
#: transfer applies to uploads and downloads, so what the agent can write it can see.
_LISTABLE_ZONES = (
    ("agent_scratch_target", compute_access.get_agent_scratch_target, True),
    ("agent_common_data_target", compute_access.get_agent_common_data_target, False),
    ("container_upload_target", compute_access.get_container_upload_target, False),
    ("agent_pipelines_target", compute_access.get_agent_pipelines_target, False),
)


def _snapshot_paths_for_env(project: dict, env_name: str,
                            env: dict) -> list[dict]:
    """The list of directories the agent will walk on `env_name` for this
    project. Each entry is a tagged dict so the caller can apply the
    right permission gate per source:

      {"path": <abs>, "kind": "project_directory"}
        — from project's compute_env_access[].directories[]; the path
          must advertise `file_name_only` in its permissions[]. The
          Phase-1 `check_permission` gate is applied.

      {"path": <abs>, "kind": "env_target",
       "target_kind": one of _LISTABLE_ZONES, "target_block": <dict>}
        — from the env-level zone blocks, by the rule transfer applies to
          uploads and downloads: the scratch zone is the project's own
          namespace under it (<scratch>/<project>); common_data, the
          container zone and the pipelines zone are shared, so the zone
          itself is listed. The env-implicit `check_env_target_capability`
          gate is applied.

    Upload-only dirs (no `file_name_only`) are authorized for upload
    but invisible to the snapshot — they don't appear here."""
    out: list[dict] = []
    # Source 1: the project's directories[] on this env
    for d in compute_access.get_project_directories(project, env_name):
        if "file_name_only" in (d.get("permissions") or []):
            p = d.get("path")
            if isinstance(p, str):
                out.append({"path": p, "kind": "project_directory"})
    # Source 2: the env-level zones — visible if the zone's permissions include
    # `file_name_only`; the scratch zone as this project's namespace, the rest as
    # themselves.
    proj_name = project.get("name", "")
    for target_kind, getter, namespaced in _LISTABLE_ZONES:
        blk = getter(env)
        if blk is None:
            continue
        if "file_name_only" not in (blk.get("permissions") or []):
            continue
        root = (blk.get("path") or "").rstrip("/")
        if not root:
            continue
        out.append({
            "path": f"{root}/{proj_name}" if namespaced else root,
            "kind": "env_target",
            "target_kind": target_kind,
            "target_block": blk,
        })
    return out


def _deep_listing(project: dict, access: dict, path: str,
                  name_glob: Optional[str], max_entries: int,
                  timeout: int, summary: bool = False) -> dict:
    """The recursive, capped listing under ONE granted path. Authorization
    first, subprocess after, truncation stated — see the module docstring's
    deep-mode contract."""
    if not path.startswith("/"):
        return refused("snapshot.deep_path_not_absolute",
                       error=f"path must be absolute (got {path!r})")
    if "/../" in path or path.rstrip("/").endswith("/.."):
        raise compute_access.PermissionDenied(
            f"path {path!r} contains a traversal component")
    if not isinstance(max_entries, int) or max_entries < 1:
        return refused("snapshot.deep_bad_cap",
                       error=f"max_entries must be a positive int (got {max_entries!r})"
                             " — raise it as high as the listing needs; the cap"
                             " bounds one call's output, never what is reachable")
    if name_glob is not None and (
            not name_glob or "/" in name_glob or name_glob.startswith("-")):
        return refused("snapshot.deep_bad_glob",
                       error=f"name_glob must be a non-empty basename pattern "
                             f"with no '/' and no leading '-' (got {name_glob!r})")

    # Which envs may walk this path: a project directory covering it whose
    # grant includes file_name_only (check_permission enforces both), or an
    # env zone — the scratch zone only through this project's own namespace,
    # so one project's deep listing can never wander into another's.
    proj_name = project.get("name", "")
    plans: list[tuple[str, dict]] = []
    last_denial: Optional[Exception] = None
    for block in project.get("compute_env_access") or []:
        env_name = block.get("compute_env")
        env = compute_access.get_compute_env(env_name, access)
        authorized = False
        try:
            compute_access.check_permission(project, env_name, path, "snapshot")
            authorized = True
        except compute_access.PermissionDenied as e:
            last_denial = e
        if not authorized:
            for target_kind, getter, namespaced in _LISTABLE_ZONES:
                blk = getter(env)
                root = ((blk or {}).get("path") or "").rstrip("/")
                if not root or not _under(f"{root}/{proj_name}" if namespaced else root, path):
                    continue
                compute_access.check_env_target_capability(
                    project, env_name, blk, "snapshot", target_kind)
                authorized = True
                break
        if authorized:
            plans.append((env_name, env))
    if not plans:
        envs = [b.get("compute_env") for b in project.get("compute_env_access") or []]
        raise compute_access.PermissionDenied(
            f"path {path!r} is not under any directory project {proj_name!r} may list on "
            f"its compute envs {envs}: not a directories[] grant with file_name_only, nor "
            f"an env zone (scratch under <scratch>/{proj_name}/, common_data, containers, "
            f"pipelines)" + (f" — {last_denial}" if last_denial and len(envs) == 1 else ""))

    if summary:
        return _summary(proj_name, plans, path, name_glob, timeout)

    all_entries: list[dict] = []
    per_env_counts: dict[str, int] = {}
    errors: list[dict] = []
    truncated = stopped = False
    for env_name, env in plans:
        env_type = env.get("type")
        if env_type == "local":
            env_entries, env_trunc = _local_walk_deep(path, name_glob, max_entries)
        elif env_type == "ssh":
            try:
                res = subprocess.run(
                    _ssh_argv(env, _ssh_remote_cmd_deep(path, name_glob, max_entries)),
                    capture_output=True, text=True, timeout=max(timeout, _WALK_S + 30))
            except subprocess.TimeoutExpired as e:
                errors.append({"compute_env": env_name, "path": path,
                               "error": f"no answer from {env_name} within {e.timeout}s"})
                continue
            if res.returncode == 124:
                stopped = True
                errors.append({"compute_env": env_name, "path": path,
                               "error": f"the walk stopped at {_WALK_S}s; the listing holds only what it reached"})
            elif res.returncode != 0:
                errors.append(_remote_error(env_name, env, path, res.returncode, res.stderr,
                                            f"find could not read everything (rc={res.returncode}); the "
                                            f"listing leaves out what it could not read"))
            parsed = _parse_find_output(res.stdout)
            env_trunc = len(parsed) > max_entries
            env_entries = parsed[:max_entries]
        else:
            errors.append({"compute_env": env_name, "path": path,
                           "error": f"unsupported compute_env type: {env_type!r}"})
            continue
        for e in env_entries:
            e["compute_env"] = env_name
        all_entries.extend(env_entries)
        per_env_counts[env_name] = len(env_entries)
        truncated = truncated or env_trunc

    out = {
        "project":        proj_name,
        "mode":           "deep_listing",
        "path":           path,
        "name_glob":      name_glob,
        "entry_cap":      max_entries,
        "truncated":      truncated or stopped,
        "compute_envs":   [n for n, _ in plans],
        "captured_at":    datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "entries":        all_entries,
        "entry_count":    len(all_entries),
        "per_env_counts": per_env_counts,
    }
    if truncated:
        out["note"] = (f"listing capped at {max_entries} entries per env — "
                       f"nothing is lost on disk; re-call with a larger "
                       f"max_entries, a deeper path, or a name_glob to get "
                       f"the rest")
    elif stopped:
        out["note"] = (f"the tree is too large to walk in {_WALK_S}s, so the listing is short: list a "
                       f"deeper path, one child at a time (summary=True sizes them)")
    if errors:
        out["errors"] = errors
    return out


def _summary(proj_name: str, plans: list[tuple[str, dict]], path: str,
             name_glob: Optional[str], timeout: int) -> dict:
    """The file count and total bytes per child of `path`, largest first, on every
    env that may list it, with the totals."""
    children: list[dict] = []
    errors: list[dict] = []
    for env_name, env in plans:
        if env.get("type") == "local":
            rows, unread = _local_summary(path, name_glob)
            if unread:
                errors.append({"compute_env": env_name, "path": path, "unread": unread[:20],
                               "error": f"{len(unread)} path(s) could not be read; the totals leave them out"})
        else:
            try:
                res = subprocess.run(_ssh_argv(env, _ssh_remote_cmd_summary(path, name_glob)),
                                     capture_output=True, text=True, timeout=max(timeout, _WALK_S + 30))
            except subprocess.TimeoutExpired as e:
                errors.append({"compute_env": env_name, "path": path,
                               "error": f"no answer from {env_name} within {e.timeout}s"})
                continue
            rows = _parse_summary(res.stdout)
            if res.returncode == 124:
                errors.append({"compute_env": env_name, "path": path,
                               "error": f"the walk stopped at {_WALK_S}s; the totals cover only what "
                                        f"it reached — summarize a deeper path"})
            elif res.returncode != 0:
                errors.append(_remote_error(env_name, env, path, res.returncode, res.stderr,
                                            f"find could not read everything (rc={res.returncode}); the "
                                            f"totals leave out what it could not read"))
        children += [{"compute_env": env_name, **r} for r in rows]
    children.sort(key=lambda r: -r["bytes"])
    out = {"project": proj_name, "mode": "summary", "path": path, "name_glob": name_glob,
           "compute_envs": [n for n, _ in plans],
           "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "children": children,
           "files": sum(r["files"] for r in children), "bytes": sum(r["bytes"] for r in children),
           "complete": not errors}
    if errors:
        out["errors"] = errors
    return out


def snapshot_project(project_name: str,
                     *, path: Optional[str] = None,
                     name_glob: Optional[str] = None,
                     max_entries: int = 20000,
                     summary: bool = False,
                     access_path: Optional[str] = None,
                     timeout: int = 120) -> dict:
    """Return a directory snapshot for `project_name` across every compute
    env it touches.

    OVERVIEW (default): walks every dir-access block in the project whose
    `permissions:` include `file_name_only`, on every env declared in the
    project's `compute_env_access[]`, ONE level each. Each entry in the
    result is tagged with the `compute_env` it came from so downstream
    consumers can partition.

    DEEP LISTING (`path=`): the RECURSIVE listing of one subtree under any
    granted directory — optionally filtered by `name_glob` (basename
    pattern, e.g. '*.fastq.gz'), capped at `max_entries` per call with the
    truncation STATED (`truncated` + a note naming the remedy; the cap is
    caller-raisable without ceiling, so a complete sweep is always one
    call away).

    SUMMARY (`path=` and `summary=True`): instead of entries, the file count
    and total bytes per child of `path` (`.` for the files directly in it),
    added up where the files are, so it is one row per child however large
    the tree.

    Returns:
      {
        "project":        <name>,
        "compute_envs":   [<env_name>, ...],   # envs this project spans
        "captured_at":    <iso utc>,
        "entries":        [{compute_env, path, size, mtime, type}, ...],
        "entry_count":    <int>,
        "per_env_counts": {<env_name>: <int>, ...},
      }

    Raises:
      FileNotFoundError    — projects_access.yaml missing
      KeyError             — project / compute_env not found
      PermissionDenied     — a directory isn't authorized for `snapshot`

    Returns {"error": <str>} for:
      - project has no compute_env_access blocks
      - no directory grants `file_name_only` (so snapshot is a no-op)
      - find/ssh non-zero exit (per-env, reported in `errors`)
      - unsupported compute_env type
    """
    access = compute_access.load_access(Path(access_path) if access_path else None)
    project = compute_access.get_project(project_name, access)

    access_blocks = project.get("compute_env_access") or []
    if not access_blocks:
        return refused("snapshot.no_env_access_blocks", error=f"project '{project_name}' has no compute_env_access blocks")

    if path is not None:
        return _deep_listing(project, access, path, name_glob, max_entries, timeout, summary)
    if summary:
        return refused("snapshot.summary_needs_path",
                       error="summary=True adds up one directory: name it with path=")

    # First pass: collect (env_name, env_dict, tagged_paths). Gate every
    # path BEFORE any subprocess runs — defense-in-depth, even though every
    # walked path is by construction in the project's authorized dir set.
    # Tagged paths carry their source so the right gate fires:
    #   project_directory → check_permission (project-level grant)
    #   env_target        → check_env_target_capability (env grant)
    plans: list[tuple[str, dict, list[dict]]] = []
    for block in access_blocks:
        env_name = block.get("compute_env")
        env = compute_access.get_compute_env(env_name, access)
        tagged = _snapshot_paths_for_env(project, env_name, env)
        for t in tagged:
            if t["kind"] == "project_directory":
                compute_access.check_permission(
                    project, env_name, t["path"], "snapshot")
            else:  # env_target
                compute_access.check_env_target_capability(
                    project, env_name, t["target_block"], "snapshot",
                    t["target_kind"])
        plans.append((env_name, env, tagged))

    # If no env contributed any file_name_only directory, the snapshot is a
    # no-op — surface that as a clean error rather than an empty record.
    if not any(tagged for _e, _env, tagged in plans):
        return refused("snapshot.no_file_name_only_dirs", error=(
            f"project '{project_name}' has no directories with "
            f"file_name_only permission — nothing to snapshot"))

    all_entries: list[dict] = []
    per_env_counts: dict[str, int] = {}
    errors: list[dict] = []

    for env_name, env, tagged in plans:
        env_type = env.get("type")
        env_entries: list[dict] = []
        for t in tagged:
            p = t["path"]
            kind = t["kind"]
            if env_type == "local":
                env_entries.extend(_local_walk(p))
                continue
            if env_type == "ssh":
                try:
                    res = subprocess.run(_ssh_argv(env, _ssh_remote_cmd(p)),
                                         capture_output=True, text=True, timeout=timeout)
                except subprocess.TimeoutExpired as e:
                    errors.append({"compute_env": env_name, "path": p,
                                   "error": f"no answer from {env_name} within {e.timeout}s"})
                    continue
                if res.returncode != 0:
                    # An env_target path may not exist yet (project hasn't
                    # uploaded anything to its namespace) — that's not an
                    # error condition, just an empty result. Detect via the
                    # canonical find error and skip silently.
                    is_missing = (
                        kind == "env_target"
                        and ("No such file or directory" in (res.stderr or "")))
                    if is_missing:
                        continue
                    err: dict = {
                        "compute_env": env_name,
                        "path": p,
                        "error": f"find failed (rc={res.returncode})",
                        "stderr": (res.stderr or "")[-500:],
                    }
                    hint = _ssh_failure_hint(res.stderr or "", env.get("host", ""))
                    if hint:
                        err["hint"] = hint
                    errors.append(err)
                    continue
                env_entries.extend(_parse_find_output(res.stdout))
                continue
            errors.append({
                "compute_env": env_name,
                "path": p,
                "error": f"unsupported compute_env type: {env_type!r}",
            })
        # Tag every entry with its compute_env for the aggregated record.
        for e in env_entries:
            e["compute_env"] = env_name
        all_entries.extend(env_entries)
        per_env_counts[env_name] = len(env_entries)

    out = {
        "project":        project_name,
        "compute_envs":   [env_name for env_name, _e, _p in plans],
        "captured_at":    datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "entries":        all_entries,
        "entry_count":    len(all_entries),
        "per_env_counts": per_env_counts,
    }
    if errors:
        out["errors"] = errors
    return out
