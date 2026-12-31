"""
transfer_providers — the wire-protocol layer for ssh-mode compute envs.

The unified `transfer.upload` / `transfer.download` primitives go
through a TransferProvider for everything that touches the remote:
the no-overwrite pre-check, parent-dir preparation, AND the byte
movement + verification. The primitive owns the POLICY (validate
paths, refuse an overwrite, anchor the local sha256, journal the
result); the provider owns the MECHANISM for its transport.

This split is deliberate: an ssh-connected env can use Globus as its
data plane, and the no-overwrite check / parent-dir mkdir must NOT
assume ssh just because the control plane is ssh. Each provider
answers `remote_exists` and `ensure_parent_dir` in its own transport,
so a Globus transfer needs no ssh session at all.

Two providers live here today:

  ScpHeadNodeProvider — the default. scp over ssh + sha256sum
    round-trip on the remote side; we compare hashes ourselves. Its
    no-overwrite check is the login-node `seen` over ssh; its parent-dir
    prep is `ssh mkdir -p`. Fine for small files; pisses off head-node policy
    when used for the GB-scale .sif images that stage_apptainer_image
    ships.

  GlobusProvider — `globus transfer` end-to-end, fully off the head
    node. Its no-overwrite check is `globus stat` on the path (a
    read-only op that doesn't even need data_access consent); its
    parent-dir prep is a NO-OP because the Globus Transfer service
    auto-creates the destination directory tree. Net effect: a Globus
    transfer makes ZERO ssh calls — submit, poll, verify, all via the
    `globus` CLI.

LOCAL-mode envs do NOT go through a provider. They use direct
shutil.copy in the primitives; the provider abstraction is explicitly
for ssh-mode wire-protocol selection.

The interface is four methods:

  remote_exists(env, abs_remote_path, timeout)        → {exists} | {error}
  ensure_parent_dir(env, abs_remote_path, timeout)    → None | {error}
  upload_one(env, local_path, abs_remote_path, local_sha256, timeout, tree)
  download_one(env, abs_remote_path, local_path, timeout)

A path may be a directory. An upload names it by passing `tree` (its
{relative path: sha256}); a download finds out from the source. Either way
a directory's success carries `checksums`, the {relative path: sha256} of
what was moved, and symlinks are never followed.

In either direction the bytes land under the destination's hidden partial
sibling (`transfer.partial_path`) and take its name only once verified.

The transfer methods return a dict-in-dict-out shape: success path has
{success: True, bytes, duration_s, transferred_at, provider,
 remote_sha256?, task_id?, verified_method}; failure surfaces as
{error: "...", hint?, ...}.

`verified_method` is the provider's testimony for how it knows the
bytes arrived intact:
  sha256_round_trip — provider computed both ends + compared (scp)
  globus_end_to_end — Globus's own end-to-end checksum + task SUCCEEDED
"""
from __future__ import annotations

import shlex
import re
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from agent.skills import compute_access
from agent.skills.backgroundable import detached
from agent.skills.outcomes import proven, refused, broke, loop


def _display_cmd(argv: list) -> str:
    """Render an argv list as a single copy-pasteable shell command
    string (each token shell-quoted). Used to record the ACTUAL command
    a transfer ran in the manifest."""
    return " ".join(shlex.quote(str(a)) for a in argv)


class TransferProvider:
    """Base class. Each concrete provider implements upload_one +
    download_one. Providers are stateless; the env dict is passed on
    every call (so a single instance can serve many envs)."""

    name: str = ""

    def remote_exists(self, *, env: dict, abs_remote_path: str,
                      timeout: int) -> dict:
        """No-overwrite pre-check: does `abs_remote_path` already exist
        on the remote? Transport-specific (ssh `seen` vs `globus
        stat`). Returns {exists: bool} or {error: ...}. The PRIMITIVE owns
        the policy (refuse when exists); the PROVIDER owns the mechanism
        so the check doesn't assume ssh on a Globus data plane."""
        raise NotImplementedError

    def ensure_parent_dir(self, *, env: dict, abs_remote_path: str,
                          timeout: int) -> Optional[dict]:
        """Make sure the destination's parent directory exists before
        the transfer. Transport-specific: ssh `mkdir -p`, or a no-op for
        transports (Globus) that auto-create the destination tree.
        Returns None on success, {error: ...} on failure."""
        raise NotImplementedError

    def upload_one(self, *, env: dict, local_path: Path,
                   abs_remote_path: str, local_sha256: str,
                   timeout: int,
                   label: Optional[str] = None,
                   tree: Optional[dict] = None,
                   on_task: Optional[Callable[[str], None]] = None) -> dict:
        """Provider-side upload. Blocks until the bytes are moved AND
        verified; `verified_method` records how the provider knows. A
        provider whose transfer is a task that outlives the call hands the
        task's id to `on_task` the moment it exists."""
        raise NotImplementedError

    def download_one(self, *, env: dict, abs_remote_path: str,
                     local_path: Path, timeout: int,
                     label: Optional[str] = None,
                     on_task: Optional[Callable[[str], None]] = None) -> dict:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _ssh_run(env: dict, cmd: str, timeout: int) -> subprocess.CompletedProcess:
    """One command on the env's login node; raises TimeoutExpired."""
    from agent.skills.snapshot import _ssh_argv
    return subprocess.run(_ssh_argv(env, cmd), capture_output=True, text=True,
                          timeout=timeout)


def _ssh_quietly(env: dict, cmd: str, timeout: int) -> None:
    """Best effort, for clearing a partial: the next attempt clears it anyway."""
    try:
        _ssh_run(env, cmd, min(timeout, 60))
    except (subprocess.TimeoutExpired, OSError):
        pass


def _hint(hint: Optional[str]) -> dict:
    return {"hint": hint} if hint else {}


def _discard_local(p: Path) -> None:
    """Remove what a download attempt left at `p`, its partial name. A destination an
    unended Globus task still lands at is held before this runs, while the env that
    task ran on can resolve it."""
    import shutil
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        elif p.exists() or p.is_symlink():
            p.unlink()
    except OSError:
        pass


def _put_in_place(part: Path, dst: Path, done: dict, *,
                  appeared: str = "transfer.local_exists") -> dict:
    """`done`, once the verified copy at `part` has `dst`'s name; refused as `appeared`
    when something arrived at `dst` meanwhile (the copy is discarded, nothing replaced),
    and broke when the rename itself fails (the copy is discarded)."""
    from agent.skills.transfer import TransferError, _into_place
    said = {k: done[k] for k in ("provider", "task_id", "command") if k in done}
    try:
        _into_place(part, dst)
    except TransferError as e:
        return refused(appeared, error=str(e), **said)
    except OSError as e:
        _discard_local(part)
        return broke("transfer.local_io_failed", error=(
            f"renaming the verified copy to {dst} failed ({type(e).__name__}: {e}); "
            f"the copy was removed"), **said)
    return done


# ---------------------------------------------------------------------------
# ScpHeadNodeProvider
#
# The wire is scp+ssh+sha256sum round-trip. Helpers (_scp_argv,
# _compute_local_sha256, _remote_sha256_cmd, _parse_sha256sum_output live in
# transfer.py; _ssh_argv, _ssh_failure_hint in snapshot.py) are imported here
# rather than copied.
# NB: the remote-target and remote-sha256 steps are written INLINE below on
# purpose — inline is the only copy; keep it that way.
# ---------------------------------------------------------------------------

class ScpHeadNodeProvider(TransferProvider):
    """Legacy default. scp + ssh sha256sum round-trip. Each method does
    the byte movement only; the caller has already handled path safety,
    no-overwrite check, and (for upload) parent-dir mkdir."""

    name = "scp_head_node"

    def remote_exists(self, *, env: dict, abs_remote_path: str,
                      timeout: int) -> dict:
        """ssh `seen` no-overwrite check. Delegates to the shared
        helper in transfer.py (which carries the ControlMaster-aware
        failure hint). Needs a live ssh session."""
        from agent.skills.transfer import _remote_existence_check
        return _remote_existence_check(env, abs_remote_path, timeout)

    def ensure_parent_dir(self, *, env: dict, abs_remote_path: str,
                          timeout: int) -> Optional[dict]:
        """ssh `mkdir -p` on the parent dir. Delegates to the shared
        helper; returns None on success or {error: ...}."""
        from agent.skills.transfer import _remote_mkdir_parent_ssh
        return _remote_mkdir_parent_ssh(env, abs_remote_path, timeout)

    def upload_one(self, *, env: dict, local_path: Path,
                   abs_remote_path: str, local_sha256: str,
                   timeout: int,
                   label: Optional[str] = None,
                   tree: Optional[dict] = None,
                   on_task: Optional[Callable[[str], None]] = None) -> dict:
        # scp is synchronous by nature; label and on_task are ignored.
        # We accept them so callers don't have to special-case the
        # provider when threading the flag through.
        from agent.skills.transfer import (
            _scp_argv, _remote_sha256_cmd, _parse_sha256sum_output,
            _remote_tree_cmd, _parse_tree_listing, _tree_mismatch, partial_path)
        from agent.skills.snapshot import _SEEN_FN, _ssh_failure_hint

        # The bytes go to the partial name and are renamed into place only once
        # they match, so an interrupted upload never leaves a file that looks done.
        host = env["host"]
        user = env.get("user")
        target_host = f"{user}@{host}" if user else host
        part = partial_path(abs_remote_path)
        q_part, q_dest = shlex.quote(part), shlex.quote(abs_remote_path)

        started = time.perf_counter()

        def failed(code: str, error: str, **extra) -> dict:
            _ssh_quietly(env, f"rm -rf -- {q_part}", timeout)
            return broke(code, error=error, provider=self.name, **extra)

        # 0) A partial an earlier attempt left would take a directory copy inside it.
        try:
            clear = _ssh_run(env, f"rm -rf -- {q_part}", timeout)
        except subprocess.TimeoutExpired as e:
            return broke("transfer.scp_upload_timeout", provider=self.name,
                         error=f"clearing {part} timed out after {e.timeout}s")
        if clear.returncode != 0:
            return broke("transfer.scp_upload_failed", provider=self.name,
                         error=f"could not clear {part} (rc={clear.returncode}): "
                               f"{(clear.stderr or '').strip()[:300]}",
                         **_hint(_ssh_failure_hint(clear.stderr or "", host)))

        # 1) scp the file, or the directory.
        argv = _scp_argv(env, str(local_path), f"{target_host}:{part}",
                         tree=tree is not None)
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return failed("transfer.scp_upload_timeout",
                          f"scp timed out after {e.timeout}s")
        if res.returncode != 0:
            return failed("transfer.scp_upload_failed",
                          f"scp failed (rc={res.returncode}): "
                          f"{(res.stderr or '').strip()[:500]}",
                          **_hint(_ssh_failure_hint(res.stderr or "", host)))

        # 2) Verify via remote sha256sum: of the file, or of every file (in bash,
        # whatever the login shell is).
        sha_cmd = (_remote_sha256_cmd(part) if tree is None
                   else f"bash -c {shlex.quote(_remote_tree_cmd(part))}")
        try:
            sh_res = _ssh_run(env, sha_cmd, timeout)
        except subprocess.TimeoutExpired as e:
            return failed("transfer.scp_upload_verify_timeout",
                          f"remote sha256sum timed out after {e.timeout}s")
        if sh_res.returncode != 0:
            return failed("transfer.scp_upload_verify_failed",
                          f"remote sha256sum failed (rc={sh_res.returncode}): "
                          f"{(sh_res.stderr or '').strip()[:500]}")
        remote_sha = None
        if tree is not None:
            mismatch = _tree_mismatch(tree, _parse_tree_listing(sh_res.stdout or "")[0])
            if mismatch:
                return failed("transfer.scp_upload_tree_mismatch",
                              f"the directory sent to {part} differs from "
                              f"{local_path}: {mismatch}")
        else:
            remote_sha = _parse_sha256sum_output(sh_res.stdout or "")
            if not remote_sha:
                return failed("transfer.scp_upload_verify_unparseable",
                              f"remote sha256sum stdout unparseable: "
                              f"{(sh_res.stdout or '').strip()[:500]!r}")
            if remote_sha != local_sha256:
                return failed("transfer.scp_upload_sha_mismatch",
                              f"sha256 mismatch on upload: local={local_sha256} "
                              f"remote={remote_sha}")

        # 3) Into place — unless something arrived at the destination meanwhile.
        rename = (_SEEN_FN + f"if seen {q_dest}; then echo EXISTS; "
                  f"else mv -- {q_part} {q_dest} && echo MOVED; fi")
        try:
            mv = _ssh_run(env, f"bash -c {shlex.quote(rename)}", timeout)
        except subprocess.TimeoutExpired as e:
            return failed("transfer.scp_upload_rename_failed",
                          f"renaming {part} into place timed out after {e.timeout}s")
        said = (mv.stdout or "").splitlines()
        if "EXISTS" in said:
            _ssh_quietly(env, f"rm -rf -- {q_part}", timeout)
            return refused("transfer.remote_exists", provider=self.name,
                           error=f"{abs_remote_path} appeared while the transfer ran; "
                                 f"upload refuses overwrites, so the copy was discarded")
        if mv.returncode != 0 or "MOVED" not in said:
            return failed("transfer.scp_upload_rename_failed",
                          f"renaming {part} to {abs_remote_path} failed "
                          f"(rc={mv.returncode}): {(mv.stderr or '').strip()[:300]}")

        common = dict(success=True, provider=self.name, command=_display_cmd(argv),
                      duration_s=round(time.perf_counter() - started, 3),
                      transferred_at=_now_iso(), verified_method="sha256_round_trip")
        if tree is not None:
            return proven("transfer.scp_uploaded_tree", checksums=tree, **common)
        return proven("transfer.scp_uploaded", bytes=local_path.stat().st_size,
                      remote_sha256=remote_sha, **common)

    def download_one(self, *, env: dict, abs_remote_path: str,
                     local_path: Path, timeout: int,
                     label: Optional[str] = None,
                     on_task: Optional[Callable[[str], None]] = None) -> dict:
        # label and on_task ignored — scp is sync-only.
        from agent.skills.transfer import (
            TransferError, _scp_argv, _remote_sha256_cmd, _parse_sha256sum_output,
            _compute_local_sha256, _remote_tree_cmd, _parse_tree_listing,
            _scan_tree, _tree_mismatch, partial_path)
        from agent.skills.snapshot import _SEEN_FN, _ssh_argv, _ssh_failure_hint

        # The bytes land under the partial name and take the final one only once
        # they match, so a copy cut off midway never leaves a file that looks done.
        host = env["host"]
        user = env.get("user")
        target_host = f"{user}@{host}" if user else host
        scp_src = f"{target_host}:{abs_remote_path}"
        part = Path(partial_path(str(local_path)))

        started = time.perf_counter()

        # 1) Pre-anchor: compute the remote sha BEFORE transfer so we have
        # the expected hash to compare against once the file lands locally;
        # for a directory, every file's. In bash, whatever the login shell is.
        # `seen` first: a path another node just wrote can read as missing.
        probe = (_SEEN_FN + f"seen {shlex.quote(abs_remote_path)}; "
                 f"if [ -d {shlex.quote(abs_remote_path)} ]; then echo TREE; "
                 f"{_remote_tree_cmd(abs_remote_path)}; "
                 f"else {_remote_sha256_cmd(abs_remote_path)}; fi")
        sh_argv = _ssh_argv(env, f"bash -c {shlex.quote(probe)}")
        try:
            sh_res = subprocess.run(sh_argv, capture_output=True, text=True,
                                    timeout=timeout)
        except subprocess.TimeoutExpired as e:
            return broke("transfer.scp_download_verify_timeout", error=
                f"remote sha256sum timed out after {e.timeout}s",
                provider=self.name)
        if sh_res.returncode != 0:
            hint = _ssh_failure_hint(sh_res.stderr or "", host)
            out = {
                "error":
                    f"remote sha256sum failed (rc={sh_res.returncode}): "
                    f"{(sh_res.stderr or '').strip()[:500]}",
                "provider": self.name,
            }
            if hint:
                out["hint"] = hint
            return broke("transfer.scp_download_verify_failed", **out)
        tree = "TREE" in (sh_res.stdout or "").splitlines()
        if tree:
            source, not_files = _parse_tree_listing(sh_res.stdout or "")
            if not_files:
                return refused("transfer.scp_download_tree_not_files", error=
                    f"{abs_remote_path} holds {len(not_files)} entr(ies) that "
                    f"are not files (first: {not_files[0]}); a directory "
                    f"transfers as regular files and directories only",
                    provider=self.name)
        else:
            remote_sha = _parse_sha256sum_output(sh_res.stdout or "")
            if not remote_sha:
                return broke("transfer.scp_download_verify_unparseable", error=
                    f"remote sha256sum stdout unparseable: "
                    f"{(sh_res.stdout or '').strip()[:500]!r}",
                    provider=self.name)

        # 2) scp the file (or the directory) back to the partial name; one an earlier
        # attempt left would take a directory copy inside it.
        _discard_local(part)
        argv = _scp_argv(env, scp_src, str(part), tree=tree)
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except subprocess.TimeoutExpired as e:
            _discard_local(part)
            return broke("transfer.scp_download_timeout",
                    error=f"scp timed out after {e.timeout}s; what had arrived was removed",
                    provider=self.name)
        if res.returncode != 0:
            _discard_local(part)
            return broke("transfer.scp_download_failed", provider=self.name,
                         error=f"scp failed (rc={res.returncode}): "
                               f"{(res.stderr or '').strip()[:500]}",
                         **_hint(_ssh_failure_hint(res.stderr or "", host)))

        # 3) Compute local sha + compare, then into place — unless something arrived
        # at the destination meanwhile (the copy is then discarded and nothing replaced).
        if tree:
            try:
                landed, nbytes = _scan_tree(part)
            except (OSError, TransferError) as e:
                _discard_local(part)
                return broke("transfer.scp_download_tree_unreadable", error=
                    f"the directory scp wrote at {part} can't be read "
                    f"back: {e}; it was removed", provider=self.name)
            mismatch = _tree_mismatch(source, landed)
            if mismatch:
                _discard_local(part)
                return broke("transfer.scp_download_tree_mismatch", error=
                    f"the directory scp wrote at {part} differs from "
                    f"{abs_remote_path}: {mismatch}; it was removed",
                    provider=self.name)
            return _put_in_place(part, local_path, proven("transfer.scp_downloaded_tree",
                success=          True,
                provider=         self.name,
                command=          _display_cmd(argv),
                bytes=            nbytes,
                duration_s=       round(time.perf_counter() - started, 3),
                transferred_at=   _now_iso(),
                checksums=        landed,
                verified_method=  "sha256_round_trip",
            ))
        local_sha = _compute_local_sha256(part)
        if local_sha != remote_sha:
            _discard_local(part)
            return broke("transfer.scp_download_sha_mismatch", error=
                f"sha256 mismatch on download: remote={remote_sha} "
                f"local={local_sha}",
                provider=self.name)

        duration = time.perf_counter() - started
        return _put_in_place(part, local_path, proven("transfer.scp_downloaded",
            success=          True,
            provider=         self.name,
            command=          _display_cmd(argv),
            bytes=            part.stat().st_size,
            duration_s=       round(duration, 3),
            transferred_at=   _now_iso(),
            remote_sha256=    remote_sha,
            local_sha256=     local_sha,
            verified_method=  "sha256_round_trip",
        ))


# ---------------------------------------------------------------------------
# GlobusProvider
#
# Shells out to the `globus` CLI (setup.sh installs it into the runtime
# env via the [hpc] extra; the launcher puts that bin/ on PATH; the user
# runs `globus login`). Tokens live in ~/.globus/ out-of-band from us,
# same posture as ssh-agent.
#
# Per-transfer shape (sync default):
#   1. Submit:  `globus transfer <src_ep>:<src> <dst_ep>:<dst>
#                   --label "..." --encrypt-data --format json`
#                Parse `task_id` from JSON stdout. Exit-code 0 = submitted.
#   2. Poll:    `globus task show <task_id> --format json`
#                Statuses: ACTIVE | INACTIVE | SUCCEEDED | FAILED.
#                INACTIVE = creds expired / endpoint needs activation —
#                we surface as a clear actionable error rather than
#                waiting indefinitely.
#                Loop with sleep until SUCCEEDED (success) or FAILED
#                (error with `fatal_error.code/description` exposed).
#
# The wait is capped (_SYNC_WAIT_S_DEFAULT). Past the cap we STOP WAITING but
# Globus does NOT stop transferring — the task runs on server-side, and
# globus_task_status(task_id) is how the caller finds out how it ended.
#
# PERMISSION_DENIED diagnosis — Globus surfaces this nice_status for
# at least three root causes that demand DIFFERENT fixes:
#
#   1) local_path_not_allowed — Globus Connect Personal on the laptop
#      refuses to scan a source path outside its Accessible Folders
#      (default $HOME only). The fix is a GUI config change in GCP
#      preferences. Common; especially trips up new users staging
#      from /tmp or system dirs.
#   2) remote_consent_missing — GCS v5's data_access scope hasn't
#      been granted for the destination collection's host GCS. The
#      fix is `globus login --gcs <UUID>`. The UUID is discovered via
#      `globus gcs collection show <remote_ep>` (globus-cli prints it
#      in a MissingLoginError when the scope is needed).
#   3) remote_filesystem — POSIX permissions / quota / ACL on the
#      cluster. The fix is on the cluster, not Globus.
#
# All three present identically as nice_status=PERMISSION_DENIED at the
# task level; the ONLY way to tell them apart is to fetch the task's
# event list and read which endpoint reported the error. The classifier
# (_classify_permission_denied → _permission_denied_error) does exactly
# that and routes the actionable hint by classification. Without it the
# hint would always point at #2 — misleading users hitting #1 or #3 into
# running a `--gcs` login that fixes nothing.
# ---------------------------------------------------------------------------

_GLOBUS_TERMINAL_STATUSES = {"SUCCEEDED", "FAILED"}


def _tree_shortfall(task: dict, files: Optional[int] = None) -> Optional[str]:
    """Why a SUCCEEDED task did not copy a whole directory, or None: Globus
    skipped files, or left symlinks behind (a Globus directory transfer does
    not follow them), or moved a different number of files than the
    directory holds (when that number is known)."""
    if task.get("files_skipped"):
        return f"Globus skipped {task['files_skipped']} file(s)"
    if task.get("symlinks"):
        return (f"the source holds {task['symlinks']} symlink(s), which a "
                f"directory transfer does not follow")
    if files is not None and task.get("files_transferred") != files:
        return (f"Globus moved {task.get('files_transferred')} file(s) and "
                f"the directory holds {files}")
    return None

# Globus surfaces this nice_status whenever ANY endpoint in the
# transfer (local or remote) refuses an operation: GCP path not in
# Accessible Folders, GCS data_access consent missing, remote POSIX
# permissions, etc. We detect it in the poll loop and call
# _classify_permission_denied to figure out WHICH endpoint reported
# the error before building the user-facing hint.
_PERMISSION_DENIED_TOKEN = "PERMISSION_DENIED"

# When we detect PERMISSION_DENIED in the poll loop we fetch the task's
# event list (one shellout) to surface the underlying error.endpoint +
# context.path. The classifier uses these patterns to decide which
# root cause to surface.
import re as _re
_UUID_RE = _re.compile(compute_access.UUID_PATTERN, _re.IGNORECASE)      # found inside an event's text
# GCP refuses to scan paths outside its Accessible Folders config with
# this exact FTP-style body. Distinctive enough to key off of.
_GCP_PATH_BLOCK_BODY_RE = _re.compile(r"path not allowed", _re.IGNORECASE)


class GlobusProvider(TransferProvider):
    name = "globus"

    # Submit happens via a short subprocess; the cluster doesn't see
    # this. The poll cadence is what matters for the watchdog.
    _SUBMIT_TIMEOUT_S = 60
    _POLL_INTERVAL_S = 10
    # Hard ceiling on the sync wait — bounded so the agent's stream-watchdog
    # (~600s silent kill) never takes the whole call down with no record. Past
    # it we return globus_sync_wait_exceeded WITH the task_id; the transfer is
    # still running server-side and globus_task_status resolves it.
    _SYNC_WAIT_S_DEFAULT = 540
    #: Polls in a row that may go unanswered (the CLI timed out, the connection dropped)
    #: before a wait gives its task up as unobserved.
    _POLL_MISSES = 3
    #: Polls in a row that may report a file of the task as not found before the wait
    #: cancels it: two minutes. Globus tries such a file again for a day (measured: after
    #: 3 s, 36 s, 85 s, then minutes apart), and a file another node wrote a moment ago
    #: can read as missing for a minute where the endpoint looks, so the first reports
    #: are not yet the answer.
    _MISSING_POLLS = 12

    def __init__(self, globus_block: dict):
        # Validated at config-load time, so these four keys are guaranteed
        # present + well-shaped if we got here.
        self._local_ep = globus_block["local_endpoint_id"]
        self._local_name = globus_block["local_endpoint_name"]
        self._remote_ep = globus_block["remote_endpoint_id"]
        self._remote_name = globus_block["remote_endpoint_name"]

    # ─── public API ────────────────────────────────────────────────────

    def upload_one(self, *, env: dict, local_path: Path,
                   abs_remote_path: str, local_sha256: str,
                   timeout: int,
                   label: Optional[str] = None,
                   tree: Optional[dict] = None,
                   on_task: Optional[Callable[[str], None]] = None) -> dict:
        """To the partial name, renamed into place once Globus reports the task
        SUCCEEDED (its own end-to-end checksum), so a final name is never a
        file still arriving or one a failed task left behind."""
        from agent.skills.transfer import partial_path
        part = partial_path(abs_remote_path)
        pr = self._run_transfer(
            src_ep=self._local_ep, src_path=str(local_path),
            dst_ep=self._remote_ep, dst_path=part,
            direction="upload",
            local_path=local_path, local_sha256=local_sha256,
            timeout=timeout, label=label, tree=tree, on_task=on_task)
        if pr.get("outcome") == "loop":             # the task may still run: its end is unobserved
            pr["partial_path"] = part
            pr["error"] += (f" The bytes are landing at {part}; globus_task_status renames "
                            f"them to {abs_remote_path} once the task has SUCCEEDED.")
            return pr
        if "error" in pr:
            return pr
        moved = self.rename(part, abs_remote_path)
        if "error" not in moved:
            return pr
        return broke("transfer.globus_rename_failed", provider=self.name, partial_path=part,
                     task_id=pr.get("task_id"), command=pr.get("command"),
                     error=f"{moved['error']}; the verified bytes were sent to {part}")

    def download_one(self, *, env: dict, abs_remote_path: str,
                     local_path: Path, timeout: int,
                     label: Optional[str] = None,
                     on_task: Optional[Callable[[str], None]] = None) -> dict:
        """To the partial name beside `local_path`, put in place once Globus reports
        the task SUCCEEDED and what landed has been read, so a final name is never a
        file still arriving or one a failed task left behind."""
        from agent.skills.transfer import partial_path
        part = Path(partial_path(str(local_path)))
        _discard_local(part)    # an earlier attempt's; one whose task may still run holds the path
        pr = self._run_transfer(
            src_ep=self._remote_ep, src_path=abs_remote_path,
            dst_ep=self._local_ep, dst_path=str(part),
            direction="download",
            local_path=part, local_sha256="",
            timeout=timeout, label=label, on_task=on_task)
        if pr.get("outcome") == "loop":             # the task may still run: its end is unobserved
            pr["partial_path"] = str(part)
            pr["error"] += (f" The bytes are landing at {part}; globus_task_status puts "
                            f"them at {local_path} once the task has SUCCEEDED.")
            return pr
        if "error" in pr:
            _discard_local(part)    # the task is over or stopped; nothing still writes
            return pr
        return _put_in_place(part, local_path, pr)

    def remote_exists(self, *, env: dict, abs_remote_path: str,
                      timeout: int) -> dict:
        """Globus-native no-overwrite check — NO ssh. `globus stat` on the path
        itself: it sees hidden names a listing leaves out, and it says "not
        found" (code NotFound, exit 0) only when nothing is there. Any other
        failure (auth, consent, permissions) is surfaced, never read as absent."""
        import json as _json
        argv = ["globus", "stat", f"{self._remote_ep}:{abs_remote_path}",
                "--format", "json"]
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except FileNotFoundError:
            return broke("transfer.globus_ls_cli_missing", error=
                "globus CLI not on PATH for the no-overwrite check. "
                "Re-run ./scripts/setup.sh (installs globus-cli into the "
                "runtime env; the launcher puts its bin/ on PATH) and `globus "
                "login`, then retry.",
                provider=self.name)
        except subprocess.TimeoutExpired as e:
            return broke("transfer.globus_ls_timeout", error=
                f"`globus stat` (no-overwrite check) timed out after "
                f"{e.timeout}s",
                provider=self.name)
        if res.returncode != 0:
            return self._cli_failed("transfer.globus_ls_failed",
                                    "`globus stat` no-overwrite check failed", res)
        try:
            payload = _json.loads(res.stdout or "{}")
        except _json.JSONDecodeError as e:
            return broke("transfer.globus_ls_bad_json", error=
                f"`globus stat` returned 0 but stdout was not valid JSON: "
                f"{e}. raw: {(res.stdout or '').strip()[:200]!r}",
                provider=self.name)
        if payload.get("code") == "NotFound":
            return {"exists": False}
        if payload.get("type") or payload.get("name"):
            return {"exists": True}
        return broke("transfer.globus_ls_bad_json", error=
            f"`globus stat` answered neither a path nor NotFound: "
            f"{(res.stdout or '').strip()[:200]!r}", provider=self.name)

    def ensure_parent_dir(self, *, env: dict, abs_remote_path: str,
                          timeout: int) -> Optional[dict]:
        """No-op for Globus. The Transfer service auto-creates the
        destination's parent directory tree during the transfer, so
        there's nothing to do here — and crucially, nothing that needs
        an ssh hop. Returns None (success)."""
        return None

    def rename(self, src: str, dst: str, *, timeout: int = 60) -> dict:
        """Move a verified partial into place. Globus refuses when `dst`
        already exists, so this never overwrites."""
        argv = ["globus", "rename", self._remote_ep, src, dst]
        try:
            res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as e:
            return broke("transfer.globus_rename_failed", provider=self.name, partial_path=src,
                         error=f"`globus rename` to {dst} did not run ({e})")
        except subprocess.TimeoutExpired:
            return broke("transfer.globus_rename_failed", provider=self.name, partial_path=src,
                         error=f"`globus rename` to {dst} did not answer within {timeout}s; "
                               f"it may have been made")
        if res.returncode != 0:
            return self._cli_failed("transfer.globus_rename_failed", f"`globus rename` to {dst} failed",
                                    res, partial_path=src)
        return {"renamed_to": dst}

    def _stopped(self, out: dict, task_id: str) -> dict:
        """`out`, for a task that cannot finish without someone acting (expired
        credentials, a denied path), once the task is cancelled: left alive it
        resumes when that is fixed, and a retry would race it. When the cancel
        fails, the task's end is unobserved and the result says so."""
        try:
            res = subprocess.run(["globus", "task", "cancel", task_id],
                                 capture_output=True, text=True,
                                 timeout=self._SUBMIT_TIMEOUT_S)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            res = None
        if res is not None and res.returncode == 0:
            out["error"] += " The task was cancelled, so a retry cannot race it."
            return out
        fields = {k: v for k, v in out.items() if k not in ("outcome", "code", "error")}
        return loop("transfer.globus_task_unobserved", **fields, error=(
            f"{out['error']} Cancelling the task failed, so it may resume once that is fixed: "
            f"globus_task_status with task_id '{task_id}' says how it ended; retry only after it does."))

    # ─── internals ─────────────────────────────────────────────────────

    def _run_transfer(self, *, src_ep: str, src_path: str,
                      dst_ep: str, dst_path: str, direction: str,
                      local_path: Path, local_sha256: str,
                      timeout: int,
                      label: Optional[str],
                      tree: Optional[dict] = None,
                      on_task: Optional[Callable[[str], None]] = None) -> dict:
        started = time.perf_counter()

        # 0) This machine's endpoint. Globus accepts a task for an endpoint that is not
        # connected and then lets it wait, which reads as a slow transfer.
        down = self._local_endpoint_down(timeout=self._SUBMIT_TIMEOUT_S)
        if down is not None:
            return down

        # 1) Submit.
        sub = self._submit_transfer(
            src_ep=src_ep, src_path=src_path,
            dst_ep=dst_ep, dst_path=dst_path,
            label=label or f"bioinf-agent {direction}",
            timeout=self._SUBMIT_TIMEOUT_S,
            mirror=tree is not None)
        if "error" in sub:
            return sub
        task_id = sub["task_id"]
        command = sub.get("command")
        if on_task is not None:
            on_task(task_id)

        # 2) Poll to terminal.
        # Sync — block until terminal or watchdog ceiling (a detached job has no
        # watchdog over it, so it waits out its whole timeout).
        wait_cap = timeout if detached() else min(timeout, self._SYNC_WAIT_S_DEFAULT)
        wait_started = time.perf_counter()
        last_status = None
        unanswered = missing = 0
        while True:
            status = self._task_show(task_id, timeout=self._SUBMIT_TIMEOUT_S)
            if "error" in status:
                unanswered += 1
                if (unanswered < self._POLL_MISSES and status.get("code") != "transfer.globus_show_cli_missing"
                        and (time.perf_counter() - wait_started) <= wait_cap):
                    time.sleep(self._POLL_INTERVAL_S)
                    continue
                fields = {k: v for k, v in status.items() if k not in ("outcome", "code", "error")}
                return loop("transfer.globus_task_unobserved", **fields, task_id=task_id, error=(
                    f"{status['error']}. Globus task {task_id} was submitted and its end was "
                    f"not observed: globus_task_status with task_id '{task_id}' says how it "
                    f"ended; do not re-run the transfer before it does."))
            unanswered = 0
            last_status = status
            # PERMISSION_DENIED while ACTIVE — task will hang indefinitely
            # (Globus keeps retrying the doomed operation). Classify the
            # event-list immediately and surface the right fix rather
            # than burning the sync-wait cap on a task that can't recover.
            if self._is_permission_denied(status):
                return self._stopped(self._permission_denied_error(task_id, status), task_id)
            if status.get("status") in _GLOBUS_TERMINAL_STATUSES:
                break
            if status.get("status") == "INACTIVE":
                # Don't spin on a task that's stuck waiting for activation —
                # surface with the nice_status (Creds Expired, etc.)
                return self._stopped(broke("transfer.globus_task_inactive",
                    error=
                        f"Globus task {task_id} is INACTIVE: "
                        f"{status.get('nice_status') or 'unknown reason'}. "
                        f"This usually means a credential or activation "
                        f"expired. Run `globus session update` (or "
                        f"`globus endpoint activate <UUID>`) and retry.",
                    provider=self.name,
                    task_id= task_id,
                    hint=    "globus credential / activation expired",
                ), task_id)
            nice = str(status.get("nice_status") or "").upper()
            # A file of the task that is not there: Globus would try it again for a day.
            missing = missing + 1 if nice == "FILE_NOT_FOUND" else 0
            if missing >= self._MISSING_POLLS:
                return self._stopped(broke("transfer.globus_source_missing",
                    error=(f"Globus task {task_id} reported FILE_NOT_FOUND on {missing} polls in a row: "
                           f"{src_path}, or a file under it, is not there (or went away while the task "
                           f"ran), and Globus would go on trying it for a day."),
                    provider=self.name, task_id=task_id,
                    hint="the source is not there: check the path"), task_id)
            if (time.perf_counter() - wait_started) > wait_cap:
                waiting_on = (f"Globus reports this machine's endpoint as {nice}: the task moves again "
                              f"once Globus Connect Personal is running here. "
                              if nice in ("GC_NOT_CONNECTED", "GC_PAUSED") else
                              f"Globus reports the task's state as {nice}: it may not move until that is "
                              f"put right. " if nice not in ("", "OK", "QUEUED") else "")
                return loop("transfer.globus_sync_wait_exceeded",
                    error=
                        f"Globus task {task_id} did not reach a terminal "
                        f"state within the {wait_cap}s sync-wait cap. {waiting_on}The "
                        f"task is still {status.get('status')!r} — WE stopped "
                        f"waiting; Globus did NOT stop transferring. It keeps "
                        f"running server-side, so the bytes may well land. "
                        f"Poll it with globus_task_status with task_id "
                        f"'{task_id}' until SUCCEEDED/FAILED (or "
                        f"`globus task wait {task_id}` by hand). Do NOT assume "
                        f"the transfer failed, and do NOT re-run it blind — a "
                        f"second transfer of the same bytes races the first. "
                        f"A transfer that may run this long is one to start with "
                        f"background=True: it then waits it out and checks what "
                        f"arrived, file by file for a directory.",
                    provider=self.name,
                    task_id= task_id,
                    hint=    f"still running server-side — poll "
                             f"globus_task_status with task_id '{task_id}'",
                )
            time.sleep(self._POLL_INTERVAL_S)

        # 3) Inspect the terminal status.
        if last_status.get("status") == "FAILED":
            fe = last_status.get("fatal_error") or {}
            # FAILED with PERMISSION_DENIED → run the same classifier
            # as the ACTIVE-detector to figure out which endpoint
            # refused (local GCP path / remote consent / remote fs).
            if self._is_permission_denied(last_status):
                return self._permission_denied_error(task_id, last_status)
            return broke("transfer.globus_task_failed",
                error=
                    f"Globus task {task_id} FAILED: "
                    f"{fe.get('code', '?')}: "
                    f"{fe.get('description', '(no description)')}",
                provider=self.name,
                task_id= task_id,
                status=  last_status,
            )

        # SUCCEEDED. The Globus task object reports bytes_transferred +
        # in-flight checksum verification — that's our trust anchor here.
        # For downloads, also record the local sha256 of what landed (the
        # agent's content anchor; Globus already verified bytes match end-
        # to-end): of the file, or of every file of a directory.
        out_sha = ""
        checksums = tree
        if direction == "download":
            from agent.skills.transfer import (
                TransferError, _compute_local_sha256, _scan_tree)
            try:
                if local_path.is_dir():
                    checksums = _scan_tree(local_path)[0]
                else:
                    out_sha = _compute_local_sha256(local_path)
            except (OSError, TransferError) as e:
                return broke("transfer.globus_local_unreadable",
                    error=
                        f"Globus task {task_id} SUCCEEDED but what landed "
                        f"at {local_path} is unreadable for sha256: {e}",
                    provider=self.name,
                    task_id= task_id,
                )
        # A directory: Globus checksummed each file it moved; it must have
        # moved every one.
        shortfall = (None if checksums is None
                     else _tree_shortfall(last_status, len(checksums)))
        if shortfall:
            return broke("transfer.globus_tree_incomplete",
                error=
                    f"Globus task {task_id} SUCCEEDED, but {shortfall}"
                    + (f"; what arrived is at {dst_path}" if direction == "upload" else ""),
                provider=self.name,
                task_id= task_id,
            )

        duration = time.perf_counter() - started
        result: dict = {
            "success":          True,
            "provider":         self.name,
            "command":          command,
            "task_id":          task_id,
            "verified_method":  "globus_end_to_end",
            "direction":        direction,
            "duration_s":       round(duration, 3),
            "transferred_at":   _now_iso(),
            "bytes":            last_status.get("bytes_transferred", 0),
            "files_transferred": last_status.get("files_transferred", 0),
            "globus_status":    "SUCCEEDED",
        }
        if checksums is not None:
            result["checksums"] = checksums
        elif direction == "upload":
            result["local_sha256_pre_transfer"] = local_sha256
        else:
            result["local_sha256"] = out_sha
        return proven("transfer.globus_transferred", **result)

    def _local_endpoint_down(self, *, timeout: int) -> Optional[dict]:
        """The error for a transfer this machine's endpoint cannot carry, because Globus
        Connect Personal is not running or is paused; None when Globus says neither. An
        answer that cannot be read stops nothing: the submission that follows reports
        its own failure."""
        import json as _json
        try:
            res = subprocess.run(["globus", "endpoint", "show", self._local_ep, "--format", "json"],
                                 capture_output=True, text=True, timeout=timeout)
            ep = _json.loads(res.stdout) if res.returncode == 0 else {}
        except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, TypeError):
            return None
        if not isinstance(ep, dict):
            return None
        if ep.get("gcp_connected") is False:
            state, remedy = "is not connected", ("open the Globus Connect Personal app (on Linux, "
                                                 "`globusconnectpersonal -start &`)")
        elif ep.get("gcp_paused") is True:
            state, remedy = "is paused", "resume it in the Globus Connect Personal app"
        else:
            return None
        return broke("transfer.globus_local_endpoint_down", provider=self.name, hint=remedy,
                     error=(f"Globus Connect Personal on this machine (endpoint {self._local_name!r}) {state}, "
                            f"so no transfer can start: {remedy}, then retry. Nothing was submitted."))

    def _submit_transfer(self, *, src_ep: str, src_path: str,
                         dst_ep: str, dst_path: str, label: str,
                         timeout: int, mirror: bool = False) -> dict:
        """Run `globus transfer ... --format json`, parse task_id. `mirror`: a
        directory upload, whose partial copy must hold exactly the source's
        files even when an earlier attempt left some there."""
        import json as _json
        argv = [
            "globus", "transfer",
            f"{src_ep}:{src_path}",
            f"{dst_ep}:{dst_path}",
            "--label", label,
            "--encrypt-data",
            *(["--recursive", "--delete-destination-extra"] if mirror else []),
            "--format", "json",
        ]
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except FileNotFoundError:
            return broke("transfer.globus_submit_cli_missing",
                error=
                    "globus CLI not on PATH. Re-run ./scripts/setup.sh "
                    "(installs globus-cli into the runtime env; the launcher "
                    "puts its bin/ on PATH), authenticate (`globus login`), "
                    "then retry.",
                provider=self.name,
                hint=    "globus CLI not installed",
            )
        except subprocess.TimeoutExpired as e:
            return broke("transfer.globus_submit_timeout", error=
                f"`globus transfer` submission timed out after "
                f"{e.timeout}s",
                provider=self.name)

        if res.returncode != 0:
            return self._cli_failed("transfer.globus_submit_failed", "`globus transfer` failed", res,
                                    hint=self._path_hint(res))

        try:
            payload = _json.loads(res.stdout or "{}")
        except _json.JSONDecodeError as e:
            return broke("transfer.globus_submit_bad_json",
                error=
                    f"`globus transfer` returned 0 but stdout was not "
                    f"valid JSON: {e}. raw: "
                    f"{(res.stdout or '').strip()[:200]!r}",
                provider=self.name,
            )
        task_id = payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return broke("transfer.globus_submit_no_task_id",
                error=
                    "`globus transfer` JSON had no task_id. raw: "
                    f"{(res.stdout or '').strip()[:200]!r}",
                provider=self.name,
            )
        return {"task_id": task_id, "submit_payload": payload,
                "command": _display_cmd(argv)}

    def _task_show(self, task_id: str, *, timeout: int) -> dict:
        """Run `globus task show <id> --format json`, return the
        decoded task object. {error: ...} on shell or parse failure."""
        import json as _json
        argv = ["globus", "task", "show", task_id, "--format", "json"]
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except FileNotFoundError:
            return broke("transfer.globus_show_cli_missing", error=
                "globus CLI not on PATH (mid-task — was it uninstalled?)",
                provider=self.name)
        except subprocess.TimeoutExpired as e:
            return broke("transfer.globus_show_timeout", error=
                f"`globus task show {task_id}` timed out after {e.timeout}s",
                provider=self.name)
        if res.returncode != 0:
            return self._cli_failed("transfer.globus_show_failed", f"`globus task show {task_id}` failed", res)
        try:
            return _json.loads(res.stdout or "{}")
        except _json.JSONDecodeError as e:
            return broke("transfer.globus_show_bad_json",
                error=
                    f"`globus task show {task_id}` returned 0 but stdout "
                    f"was not valid JSON: {e}. raw: "
                    f"{(res.stdout or '').strip()[:200]!r}",
                provider=self.name,
            )

    @staticmethod
    def _is_permission_denied(task: dict) -> bool:
        """Does this task object carry a PERMISSION_DENIED signal? Globus
        surfaces it in nice_status while the task is ACTIVE (the most
        common case — task hangs forever), and again in fatal_error.code
        if it later goes FAILED. Either is enough to short-circuit."""
        nice = (task.get("nice_status") or "").upper()
        if _PERMISSION_DENIED_TOKEN in nice:
            return True
        fe = task.get("fatal_error") or {}
        code = (fe.get("code") or "").upper()
        return _PERMISSION_DENIED_TOKEN in code

    def _fetch_task_events(self, task_id: str, *, timeout: int) -> dict:
        """`globus task event-list <id> --format json` → decoded payload.
        Returns {'events': [{...}, ...]} on success or {'error': '...'}
        on failure. Used by the PERMISSION_DENIED classifier to figure
        out WHICH endpoint reported the error."""
        import json as _json
        argv = ["globus", "task", "event-list", task_id, "--format", "json"]
        try:
            res = subprocess.run(argv, capture_output=True, text=True,
                                 timeout=timeout)
        except FileNotFoundError:
            return broke("transfer.globus_events_cli_missing", error=
                "globus CLI not on PATH (mid-classify — was it uninstalled?)")
        except subprocess.TimeoutExpired as e:
            return broke("transfer.globus_events_timeout", error=
                f"`globus task event-list {task_id}` timed out after "
                f"{e.timeout}s")
        if res.returncode != 0:
            return self._cli_failed("transfer.globus_events_failed",
                                    f"`globus task event-list {task_id}` failed", res)
        try:
            payload = _json.loads(res.stdout or "{}")
        except _json.JSONDecodeError as e:
            return broke("transfer.globus_events_bad_json", error=
                f"event-list stdout not valid JSON: {e}. raw: "
                f"{(res.stdout or '').strip()[:200]!r}")
        return {"events": payload.get("DATA") or []}

    # Globus sets the TASK's nice_status to PERMISSION_DENIED before it writes
    # the error EVENT that says which endpoint refused and why. We detect the
    # status in the poll loop and classify immediately, so the first event-list
    # read can legitimately come back empty — and an empty history is
    # indistinguishable here from a cause we cannot decode.
    #
    # Without the retry, a download whose LOCAL destination sits outside
    # Globus Connect Personal's Access list — the most common setup mistake
    # there is, and one the classifier has a bucket for
    # (`local_path_not_allowed`) — lands as `unknown` purely because it asked
    # too early: the bucket and the hint exist, and the user still gets the
    # generic fallback.
    #
    # Retrying costs nothing on the success path (first read classifies) and is
    # bounded: the task is already terminal-for-our-purposes, so there is no
    # race to lose by waiting a few seconds.
    _CLASSIFY_ATTEMPTS = 3
    _CLASSIFY_BACKOFF_S = 2.0

    def _classify_permission_denied(self, task_id: str,
                                    *, timeout: int = 30,
                                    attempts: Optional[int] = None,
                                    backoff_s: Optional[float] = None) -> dict:
        """Pull the task's event list and classify the root cause of the
        PERMISSION_DENIED into one of four buckets. The event details
        carry an `error.endpoint` field (display name + UUID) and a
        `context[].path` — together they tell us WHICH endpoint refused
        WHICH path, which is what determines the actionable hint.

        Retries the fetch (see the race note above) because the event we need
        may not be written yet. `attempts`/`backoff_s` exist so tests can pin
        the timing rather than sleep.

        Returns a dict with `classification`, `endpoint`, `endpoint_id`,
        `endpoint_is_local`, `path`, `body`, `operation`. If event-list
        is unavailable for any reason, classification is `'unknown'`
        and the caller surfaces a generic-but-honest hint."""
        attempts = self._CLASSIFY_ATTEMPTS if attempts is None else attempts
        backoff_s = (self._CLASSIFY_BACKOFF_S if backoff_s is None
                     else backoff_s)
        attempts = max(1, int(attempts))
        for attempt in range(attempts):
            evs = self._fetch_task_events(task_id, timeout=timeout)
            if "error" in evs:
                # The CLI itself failed — retrying cannot help.
                return {"classification": "unknown",
                        "fetch_error": evs["error"]}
            hit = self._scan_events_for_error(evs["events"])
            if hit is not None:
                return hit
            if attempt < attempts - 1:
                time.sleep(backoff_s)
        return {"classification": "unknown",
                "fetch_error": (
                    f"no decodable error event in task history after "
                    f"{attempts} attempt(s) over "
                    f"~{backoff_s * (attempts - 1):.0f}s")}

    def _scan_events_for_error(self, events: list) -> Optional[dict]:
        """Find the first decodable error event and classify it, or None if
        the history holds none yet. Split out of _classify_permission_denied
        so the fetch can be RETRIED: see the race note there."""
        import json as _json
        # Walk the events newest-first looking for the first error event
        # we can decode. Globus may emit multiple identical events (one
        # per retry) — first decodable one is enough to classify.
        for ev in events:
            if not ev.get("is_error"):
                continue
            details_raw = ev.get("details") or ""
            if not details_raw:
                continue
            try:
                details = _json.loads(details_raw)
            except _json.JSONDecodeError:
                continue
            err = details.get("error") or {}
            ctx_list = details.get("context") or []
            endpoint_str = err.get("endpoint") or ""
            body = err.get("body") or ""
            path = ""
            operation = ""
            if ctx_list:
                first = ctx_list[0]
                path = first.get("path") or ""
                operation = first.get("operation") or ""
            # Pull the UUID out of the "Display Name (uuid)" wrapper.
            m = _UUID_RE.search(endpoint_str)
            endpoint_id = m.group(0).lower() if m else ""
            is_local = (endpoint_id == self._local_ep.lower())
            is_remote = (endpoint_id == self._remote_ep.lower())
            # Now classify:
            if is_local and _GCP_PATH_BLOCK_BODY_RE.search(body):
                classification = "local_path_not_allowed"
            elif is_local:
                classification = "local_other"
            elif is_remote and "data_access" in body.lower():
                classification = "remote_consent_missing"
            elif is_remote:
                # Generic remote PERMISSION_DENIED — POSIX perms, quota,
                # filesystem ACL. We can't distinguish without a probe;
                # surface the raw body so the user has the real reason.
                classification = "remote_filesystem"
            else:
                classification = "unknown_endpoint"
            return {
                "classification": classification,
                "endpoint":       endpoint_str,
                "endpoint_id":    endpoint_id,
                "endpoint_is_local":  is_local,
                "endpoint_is_remote": is_remote,
                "path":           path,
                "body":           body.strip(),
                "operation":      operation,
            }
        return None

    def _permission_denied_error(self, task_id: str, task: dict,
                                 *, timeout: int = 30) -> dict:
        """Build the structured error + actionable hint after detecting
        PERMISSION_DENIED on a task. Fetches event-list, classifies the
        root cause, and routes the hint accordingly. Three real fix-it
        paths surface different actions:

          local_path_not_allowed — GCP refuses to scan a local path
            outside its Accessible Folders. Fix is GUI-side (GCP
            Preferences → Access tab) or move the file under $HOME.
          remote_consent_missing — the destination GCS endpoint needs
            data_access consent. Fix is `globus login --gcs <UUID>`.
            We don't claim to know the GCS UUID — point at the
            discovery command.
          remote_filesystem — POSIX perms / quota / ACL on the cluster.
            Fix is cluster-side, not Globus-side.

        The fourth case (unknown / event-list unavailable) returns an
        honest 'we don't know' message that points at globus task
        event-list for manual inspection."""
        cls = self._classify_permission_denied(task_id, timeout=timeout)
        classification = cls.get("classification", "unknown")
        ep_display = cls.get("endpoint") or "(unknown endpoint)"
        path = cls.get("path") or "(unknown path)"
        body = cls.get("body") or ""
        # Shared structured fields.
        common: dict = {
            "provider":             self.name,
            "task_id":              task_id,
            "remote_endpoint":      self._remote_ep,
            "remote_endpoint_name": self._remote_name,
            "globus_status":        task.get("status"),
            "nice_status":          task.get("nice_status"),
            "classification":       classification,
            "denied_endpoint":      ep_display,
            "denied_path":          path,
            "raw_body":             body,
        }
        if classification == "local_path_not_allowed":
            return broke("transfer.globus_denied_local_path", **{
                **common,
                "error": (
                    f"Globus task {task_id} blocked: Globus Connect "
                    f"Personal on your laptop refuses to scan {path!r} "
                    f"({ep_display}) — that path is not in GCP's "
                    f"Accessible Folders list. Fix: open Globus Connect "
                    f"Personal → Preferences → Access tab, add the "
                    f"folder containing {path!r}, then retry. Or stage "
                    f"the file under $HOME (always accessible by "
                    f"default). This is a local GCP config issue, NOT "
                    f"a cluster permissions problem."),
                "hint": "GCP Accessible Folders restriction on local source",
            })
        if classification == "remote_consent_missing":
            return broke("transfer.globus_denied_remote_consent", **{
                **common,
                "error": (
                    f"Globus task {task_id} blocked on remote "
                    f"collection {self._remote_name!r} "
                    f"({self._remote_ep}): {body or 'PERMISSION_DENIED'}. "
                    f"This is GCS v5's data_access consent gate. Run "
                    f"`globus gcs collection show {self._remote_ep}` — "
                    f"globus-cli will print the exact `globus login "
                    f"--gcs <UUID>` command for the GCS that hosts "
                    f"this collection. Run that, then retry."),
                "hint": "missing data_access consent on remote GCS",
            })
        if classification == "remote_filesystem":
            return broke("transfer.globus_denied_remote_fs", **{
                **common,
                "error": (
                    f"Globus task {task_id} blocked by remote-side "
                    f"permissions on {ep_display}: path {path!r} is "
                    f"not writable (or readable, for downloads) by "
                    f"your user. Underlying error: {body!r}. This is a "
                    f"cluster-side permissions issue (POSIX / ACL / "
                    f"quota), not a Globus consent problem. Fix on "
                    f"the cluster, then retry."),
                "hint": "remote filesystem permission denied",
            })
        if classification == "local_other":
            return broke("transfer.globus_denied_local_other", **{
                **common,
                "error": (
                    f"Globus task {task_id} blocked on local endpoint "
                    f"{ep_display}: {body!r}. Path: {path!r}. Inspect "
                    f"GCP's state (running? Accessible Folders set?) "
                    f"and check `globus task event-list {task_id}` for "
                    f"more detail."),
                "hint": "local Globus Connect Personal blocked the operation",
            })
        # 'unknown' or 'unknown_endpoint' — be honest about not knowing
        fetch_err = cls.get("fetch_error", "")
        suffix = (f" (event-list fetch failed: {fetch_err})"
                  if fetch_err else "")
        return broke("transfer.globus_denied_unclassified", **{
            **common,
            "error": (
                f"Globus task {task_id} reports PERMISSION_DENIED but "
                f"the cause could not be auto-classified{suffix}. "
                f"Inspect manually: `globus task event-list {task_id} "
                f"--format json` will show which endpoint refused the "
                f"operation and why."),
            "hint": "PERMISSION_DENIED (unclassified — see event-list)",
        })

    def _cli_failed(self, code: str, what: str, res: subprocess.CompletedProcess, *,
                    hint: Optional[str] = None, **fields) -> dict:
        """A `globus` command that exited non-zero, as an answer. The CLI says why in a
        JSON object, kept here only in part. When it says the user's own login stands
        in the way, the command that puts that right LEADS the error, so every caller
        that hands the error on hands the remedy on with it."""
        login = self._login_hint(res)
        lead = f"{login[:1].upper()}{login[1:]}. " if login else ""
        return broke(code, provider=self.name, **_hint(login or hint), **fields,
                     error=f"{lead}{what} (rc={res.returncode}): {(res.stderr or '').strip()[:500]}")

    @staticmethod
    def _path_hint(res: subprocess.CompletedProcess) -> Optional[str]:
        """What to check when a submission names a path the service cannot reach."""
        msg_l = ((res.stderr or "") + " " + (res.stdout or "")).lower()
        if "no such file or directory" in msg_l or "not found" in msg_l:
            return ("source path or destination is unreachable — check "
                    "the path is correct + (for local endpoints) inside "
                    "the folder Globus Connect Personal serves")
        return None

    @staticmethod
    def _login_hint(res: subprocess.CompletedProcess) -> Optional[str]:
        """The command that puts the user's Globus login right, when a failed command's
        own words say the login is the cause: a session too old for the endpoint, no
        login at all, an endpoint to activate, a consent to give."""
        msg = (res.stderr or "") + " " + (res.stdout or "")
        msg_l = msg.lower()
        # A collection that requires a recent login with a given identity answers with
        # `authorization_parameters`; the domain it names is the argument of the command
        # that satisfies it.
        if "session_required" in msg_l or "reauthentication required" in msg_l:
            domains = re.findall(r'"session_required_single_domain":\s*\[([^\]]*)\]', msg)
            names = re.findall(r'"([^"]+)"', domains[0]) if domains else []
            target = " ".join(names) if names else ""
            return (f"the endpoint requires a recent login with your {target} identity — run "
                    f"`globus session update {target}` (browser), then retry" if target else
                    "the endpoint requires a recent login — run `globus session update` "
                    "(browser), then retry")
        if "no globus login" in msg_l or "missing tokens" in msg_l or \
           "no valid auth" in msg_l:
            return "run `globus login` to authenticate first"
        if "endpoint not activated" in msg_l or \
           "needs activation" in msg_l:
            return ("an endpoint needs activation — run "
                    "`globus session update` or "
                    "`globus endpoint activate <UUID>`")
        if "consent required" in msg_l:
            return ("missing OAuth consent — run "
                    "`globus session consent <scope>`")
        return None


# Public — the async-task polling primitive uses this from outside.
def globus_task_status(env: dict, task_id: str, *, timeout: int = 30) -> dict:
    """Look up the current state of a Globus transfer task by ID.

    WHERE THE task_id COMES FROM: the SYNC transfer path. Every successful
    globus upload/download journals its `globus_task_id` into the transfer
    manifest (transfer.py's _journal), so any transfer record is a valid input
    here. This is NOT an async-only tool: every task_id is minted synchronously.

    THE FAILURE IT ANSWERS: a sync wait is capped at _SYNC_WAIT_S_DEFAULT and
    `timeout` is not on the MCP surface, so a transfer past that cap returns
    `globus_sync_wait_exceeded` while the task KEEPS RUNNING server-side. This
    is the only way to ask "did it finish after all?" — and that cap has bound
    in real usage.

    Returns the decoded `globus task show --format json` fields: `status`,
    `nice_status`, `bytes_transferred`, `files_transferred`, `files_skipped`,
    `symlinks`, `fatal_error`.

    The outcome tag reflects the TASK's state, not merely the query's:
      SUCCEEDED        → proven  (success=True)
      SUCCEEDED, but files skipped or symlinks left behind
                       → broke   (success=False) — not a whole copy of a
                         directory
      FAILED           → broke   (success=False) — a task that failed must never
                         read as green; the caller branches on this to decide
                         whether the bytes are actually there
      ACTIVE/INACTIVE  → loop    (success=False) — not done yet, poll again"""
    if env.get("type") != "ssh":
        return refused("transfer.task_status_not_ssh", error=
            "globus_task_status is only for ssh-mode envs; got "
            f"type={env.get('type')!r}")
    g = compute_access.get_globus_endpoints(env)
    if g is None:
        return refused("transfer.task_status_not_globus", error=
            "this env does not declare data_transfer.type=globus; "
            "there's no Globus task on it to poll")
    # Validate the task_id shape BEFORE shelling out — Globus task IDs
    # are UUIDs. Defense against any caller smuggling a metacharacter
    # into the argv.
    if not compute_access.is_uuid(task_id):
        return refused("transfer.task_status_bad_uuid", error=
            f"task_id {task_id!r} is not a canonical UUID — refused "
            f"before any subprocess")
    provider = GlobusProvider(g)
    obj = provider._task_show(task_id, timeout=timeout)
    if "error" in obj:
        return obj
    status = obj.get("status")
    out = {
        "task_id":            task_id,
        "status":             status,
        "nice_status":        obj.get("nice_status"),
        "bytes_transferred":  obj.get("bytes_transferred", 0),
        "files_transferred":  obj.get("files_transferred", 0),
        "files_skipped":      obj.get("files_skipped", 0),
        "symlinks":           obj.get("symlinks", 0),
        "fatal_error":        obj.get("fatal_error"),
        "type":               obj.get("type"),
        "captured_at":        _now_iso(),
    }
    # The QUERY succeeding says nothing about the TASK succeeding. Reporting
    # success=True on a FAILED task is a false green in the one place a caller
    # asks "are my bytes there?" — so branch on the observed status.
    shortfall = _tree_shortfall(obj)
    if status == "SUCCEEDED" and shortfall:
        return broke("transfer.task_incomplete", success=False,
                     error=f"the task SUCCEEDED, but {shortfall}", **out)
    if status == "SUCCEEDED":
        return proven("transfer.task_status_ok", success=True, **out)
    if status == "FAILED":
        fe = obj.get("fatal_error") or {}
        return broke("transfer.task_failed", success=False,
                     error=(fe.get("description") or fe.get("code")
                            or "globus reports the task FAILED"), **out)
    # ACTIVE / INACTIVE — still running server-side; recoverable by polling again.
    return loop("transfer.task_still_running", success=False,
                hint=f"task {task_id} is {status}; poll again "
                     f"(or `globus task wait {task_id}` by hand)", **out)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

_PROVIDERS = {
    "scp_head_node": ScpHeadNodeProvider,
    "globus":        GlobusProvider,
}


def get_transfer_provider(env: dict) -> Optional[TransferProvider]:
    """Return the configured TransferProvider for an ssh-mode env, or
    None for local-mode envs (those handle byte movement via shutil.copy
    in the primitives themselves, not through a wire-protocol provider).

    Reads `env.data_transfer.type`; defaults to scp_head_node when the
    block is absent (back-compat for envs that haven't been migrated to
    Globus yet). The schema validator has already enforced that
    type ∈ {scp_head_node, globus} and that the globus block is shaped
    correctly when type=globus."""
    if env.get("type") == "local":
        return None
    if env.get("type") != "ssh":
        raise compute_access.ConfigError(
            f"transfer providers are only for ssh / local envs; got "
            f"type={env.get('type')!r}")
    kind = compute_access.get_data_transfer_kind(env)
    cls = _PROVIDERS.get(kind)
    if cls is None:
        # Schema validator should have caught this; defense-in-depth.
        raise compute_access.ConfigError(
            f"unknown data_transfer.type {kind!r}; expected one of "
            f"{sorted(_PROVIDERS)!r}")
    if kind == "globus":
        return cls(compute_access.get_globus_endpoints(env))
    return cls()
