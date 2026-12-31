"""
PipelineState — server-side accumulator for in-progress pipeline installs.

Each merging MCP tool can optionally pass `pipeline_id`; the accumulator
appends or patches the right slot in a disk-backed draft so the LLM never
has to hand-assemble the record freeze reads.

  Draft path  → <workspace>/scratch/pipeline_drafts/{pipeline_id}.draft.yaml

Drafts are in-flight state and live in the scratch zone, never beside the
deliverables: a listing of environments/<name>/ shows only what shipped (the
image, its ENV report, recipes and attestation), so a
half-finished install is never confused with a frozen artifact.

The accumulator is opt-in: every merging tool also works without a
pipeline_id (no merge, original return value unchanged). This preserves
ad-hoc and debug flows.

Disk writes are atomic (tempfile + os.replace) so a crash mid-write
cannot leave a half-written draft.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional

import yaml

from agent.skills import store_lock as _store_lock
from agent.skills import typed_nouns
from agent.skills.outcomes import refused
from agent.skills import workspace


class PipelineState:
    def __init__(self, config: dict):
        self.config = config
        # Drafts live in scratch, NOT with the deliverables — see module docstring.
        # A draft is in-flight state: listing the environments zone must show only
        # what shipped.
        self.drafts_dir = workspace.scratch_dir("pipeline_drafts")
        self._drafts: dict[str, dict] = {}
        self._load_existing_drafts()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self, pipeline_name: str, description: str) -> dict:
        """Initialize a draft, or resume the existing one (silent resume).

        Resume-vs-new is decided from the FILE, inside one lock — not from `self._drafts`.
        Deciding it from the cache is the destructive form of cache staleness: a
        second process calling `start("p")` sees "p" missing from its OWN map, creates
        a fresh empty draft, and persists it over a draft the first process has been
        filling. Everything already recorded — packages, install steps — gone, and
        reported as a clean new pipeline rather than as an error."""
        why = workspace.not_a_file_name(pipeline_name, "pipeline_name")
        if why:
            return refused("pipeline_state.name_not_a_file_name", success=False,
                           pipeline_name=pipeline_name, error=why)
        path = self._draft_path(pipeline_name)
        with _store_lock.locked(path):
            existing = self._read_draft_file(pipeline_name)
            if existing is not None:
                self._drafts[pipeline_name] = existing
                return {
                    "pipeline_id": pipeline_name,
                    "draft_path":  str(path),
                    "resumed":     True,
                }
            # No env_status/pipeline_status stamp: they were written 'in_progress' here
            # and NEVER transitioned, so they answered nothing while LOOKING like a
            # state machine. `current_state()` derives the real lifecycle position from
            # the artifacts on every read instead.
            draft = {
                "pipeline_name":   pipeline_name,
                "description":     description,
                "packages":        [],
                "install_steps":   [],
                "pipeline_steps":  [],
            }
            self._drafts[pipeline_name] = draft
            self._write_draft_file(pipeline_name, draft)
        return {
            "pipeline_id": pipeline_name,
            "draft_path":  str(path),
            "resumed":     False,
        }

    def discard(self, pipeline_id: str) -> dict:
        """Delete a draft and clear in-memory state."""
        existed = pipeline_id in self._drafts
        self._drafts.pop(pipeline_id, None)
        if not self._can_be_a_draft(pipeline_id):
            return {"pipeline_id": pipeline_id, "existed": False}
        path = self._draft_path(pipeline_id)
        if path.exists():
            path.unlink()
        # ...and its lock sentinel, so discarded drafts don't leave litter in drafts_dir.
        # Safe to unlink even if another process holds it: flock is on the INODE, so a
        # holder keeps its lock and the next acquirer simply creates a fresh file. The
        # only cost of that race is two writers briefly locking different inodes, which
        # cannot happen here — discard means nobody is writing this draft any more.
        lock = _store_lock.lock_path_for(path)
        if lock.exists():
            try:
                lock.unlink()
            except OSError:
                pass
        return {"pipeline_id": pipeline_id, "existed": existed}

    def get_draft(self, pipeline_id: str) -> Optional[dict]:
        """The draft AS IT IS ON DISK, under a shared (read) lock.

        THE RETURNED DICT IS A COPY. Mutating it changes nothing — the write is
        silently discarded; go through a mutator.

        RE-READ FROM DISK PER CALL, never `self._drafts.get(...)`: a map populated
        once at `__init__` is merely a cache in one process, and with two processes
        it is a LIE — and there are two whenever a primitive runs in a detached
        child. A background install writes its `install_step` to disk and exits; a
        long-lived server's map would still hold the pre-install draft, and a reader
        of the draft would not see the step that did the work.

        Re-reading also refreshes the cache, so the in-memory copy converges on disk
        instead of drifting further from it with every call.

        FALLBACK, and why it is not a hole: an unreadable or absent file falls back to
        the in-memory copy. Absent is a real answer for a draft that was discarded (we
        then return None from the map too), and unreadable must not be allowed to erase
        a live draft — the same best-effort posture `_read_draft_file` already documents.

        STILL A WRITE-SIDE HOLE, deliberately out of scope here: the ordinary mutators
        continue to persist a whole in-memory copy, so two processes MUTATING one draft
        still lose an update, and `start()` decides resume-vs-new from the map alone.
        Both need the exclusive lock, which is the write-side conversion."""
        if not self._can_be_a_draft(pipeline_id):
            return None
        path = self._draft_path(pipeline_id)
        # Only lock a draft that EXISTS. `locked()` creates its sentinel on acquire, so
        # locking unconditionally would litter drafts_dir with a .lock for every id ever
        # asked about — including typos and discarded drafts.
        if not path.exists():
            return self._drafts.get(pipeline_id)
        try:
            with _store_lock.locked(path, shared=True):
                on_disk = self._read_draft_file(pipeline_id)
        except _store_lock.StoreLockTimeout:
            # A writer is mid-write. Its in-flight bytes are NOT a better answer than our
            # last known-good copy, and blocking a read forever is worse than both.
            return self._drafts.get(pipeline_id)
        if on_disk is None:
            return self._drafts.get(pipeline_id)
        self._drafts[pipeline_id] = on_disk
        return on_disk

    def unknown_draft_refusal(self, code: str, pipeline_id: str, **fields) -> dict:
        """The one refusal for a pipeline_id no draft answers to: it lists the drafts
        that are open, so the caller can pick the right one or start one."""
        open_ids = sorted(self.all_drafts())
        where = (f"open drafts: {open_ids}" if open_ids
                 else "no draft is open — start_pipeline opens one")
        return refused(code, success=False, pipeline_id=pipeline_id, open_drafts=open_ids,
                       error=f"unknown pipeline_id: {pipeline_id!r}; {where}", **fields)

    def all_drafts(self) -> dict[str, dict]:
        """Every draft, keyed by pipeline_id, re-read from disk.

        Exists so no caller outside this class touches `self._drafts`, which holds what
        the server saw at startup; every read here goes back to disk."""
        out: dict[str, dict] = {}
        for pid in set(self._drafts) | self._known_draft_ids():
            draft = self.get_draft(pid)
            if draft is not None:
                out[pid] = draft
        return out

    def _known_draft_ids(self) -> set[str]:
        """Draft ids present on disk right now. One reading of "which drafts
        exist", shared by `all_drafts` and `_load_existing_drafts`."""
        if not self.drafts_dir.exists():
            return set()
        return {f.name.removesuffix(".draft.yaml") for f in self.drafts_dir.glob("*.draft.yaml")}

    def pop_for_finalize(self, pipeline_id: str) -> Optional[dict]:
        """Remove the in-memory draft and return it. Caller deletes the file."""
        return self._drafts.pop(pipeline_id, None)

    def _mutate(self, pipeline_id: str, apply, default=None):
        """The one write path: lock, re-read from disk, apply, write, refresh the cache.

        Returns `(ok, result)`; `ok=False` when there is no draft to mutate, in which
        case `result` is `default` and nothing was written. A failed re-read refuses
        rather than falling back to the cached copy, which could be stale."""
        if not self._can_be_a_draft(pipeline_id):
            return False, default
        with _store_lock.locked(self._draft_path(pipeline_id)):
            draft = self._read_draft_file(pipeline_id)
            if draft is None:
                return False, default
            result = apply(draft)
            # Write BEFORE refreshing the cache: the write is the typed-record
            # gate (typed_nouns.check_draft raises on an ENFORCED-noun
            # violation), and a refused mutation must leave NEITHER copy
            # mutated — cache-then-write kept the bad draft in memory while
            # disk held the good one.
            self._write_draft_file(pipeline_id, draft)
            self._drafts[pipeline_id] = draft
        return True, result

    def mutate_on_disk(self, pipeline_id: str, apply) -> bool:
        """`_mutate` as a bool — kept for callers that only need "did it happen".

        This was once the ONLY re-reading writer, carved out for `set_frozen_pointer`
        because a detached `freeze(background=True)` child wrote `frozen_as` and the
        parent's next whole-copy write erased it. Every mutator now takes that path, so
        this is a thin wrapper rather than a special case."""
        ok, _ = self._mutate(pipeline_id, apply)
        return ok

    def set_frozen_pointer(self, pipeline_id: str, request_key: str) -> None:
        """Record which frozen env (by request_key) this pipeline produced, so
        `current_state` can RE-EARN ENV_FROZEN via the honesty contract. A best-
        effort ORIENTATION pointer — never authoritative (current_state re-checks
        it) and never allowed to fail the freeze that calls it.

        Written through `mutate_on_disk` because the caller may be a background-freeze
        SUBPROCESS (see that method)."""
        def _set(draft):
            draft["frozen_as"] = request_key
        self.mutate_on_disk(pipeline_id, _set)

    def delete_draft_file(self, pipeline_id: str) -> None:
        if not self._can_be_a_draft(pipeline_id):
            return
        path = self._draft_path(pipeline_id)
        if path.exists():
            path.unlink()

    # ------------------------------------------------------------------
    # Merge operations (each returns True/index on success, None/False if
    # the pipeline_id is unknown — callers translate to error responses)
    # ------------------------------------------------------------------

    def add_package(self, pipeline_id: str, package_record: dict) -> Optional[int]:
        """Append a PackageRecord, or update by name if it already exists."""
        def _apply(draft):
            pkgs = draft.setdefault("packages", [])
            for i, p in enumerate(pkgs):
                if p.get("name") == package_record.get("name"):
                    pkgs[i] = {**p, **package_record}
                    return i
            pkgs.append(package_record)
            return len(pkgs) - 1
        return self._mutate(pipeline_id, _apply)[1]

    def cache_search_result(self, pipeline_id: str, name: str, entry: dict) -> bool:
        """Store search_package metadata (description, homepage, input/output types)
        keyed by package name."""
        def _apply(draft):
            cache = draft.setdefault("search_cache", {})
            cache[name] = {**(cache.get(name) or {}), **entry}
        return self._mutate(pipeline_id, _apply)[0]

    def cache_verification(self, pipeline_id: str, name: str, entry: dict) -> bool:
        """Store verify_installation result (verify_command, verify_output)
        keyed by package name."""
        def _apply(draft):
            verifications = draft.setdefault("verifications", {})
            verifications[name] = {**(verifications.get(name) or {}), **entry}
        return self._mutate(pipeline_id, _apply)[0]

    def patch_package(self, pipeline_id: str, package_name: str, patch: dict) -> bool:
        def _apply(draft):
            for p in draft.get("packages", []):
                if p.get("name") == package_name:
                    p.update(patch)
                    return True
            return False
        ok, found = self._mutate(pipeline_id, _apply, default=False)
        return bool(ok and found)

    def set_conda_env(
        self, pipeline_id: str, env_name: str, python_version: str = ""
    ) -> bool:
        def _apply(draft):
            draft["conda_env"] = env_name
            if python_version:
                draft["python_version"] = python_version
        return self._mutate(pipeline_id, _apply)[0]

    def add_step(
        self,
        pipeline_id: str,
        step_data: dict,
        replace_step: int = 0,
    ) -> Optional[int]:
        """Append (default) or replace step N (1-based) in pipeline_steps.
        Returns the step number."""
        return self._add_to_step_list(pipeline_id, "pipeline_steps", step_data, replace_step)

    def add_install_step(
        self,
        pipeline_id: str,
        step_data: dict,
        replace_step: int = 0,
    ) -> Optional[int]:
        """Append (default) or replace step N (1-based) in install_steps.
        Returns the step number."""
        return self._add_to_step_list(pipeline_id, "install_steps", step_data, replace_step)

    def _add_to_step_list(
        self,
        pipeline_id: str,
        list_name: str,
        step_data: dict,
        replace_step: int,
    ) -> Optional[int]:
        """Append (default) or replace step N. `replace_step=N` always REMOVES
        the prior entry at slot N — the caller is asserting 'this IS my step
        N, throw away whatever was there'. The new entry's POSITION depends
        on chronological-order semantics:

          - existing FAILED (rc != 0, != None) AND new SUCCEEDED (rc == 0):
            the new entry lands at the END (after any intervening successful
            steps). Preserves the install-order replay invariant: a retry of
            step N after the agent installed the missing dep at N+1 must
            replay AS step N+1 (after the dep), not at the original N.

          - all other cases: the new entry lands at slot N (edit in place).
            Agent is e.g. bumping a version on an already-successful step.

        Either way the prior entry at N is DELETED and none of its fields survive
        into the new one — appending without removal leaves both the rc=1 and rc=0
        records in install_steps and surfaces as duplicate installs in the freeze
        replay; merging would let a re-run inherit fields that describe the
        execution it replaced.
        """
        def _apply(draft):
            nonlocal step_data
            steps = draft.setdefault(list_name, [])
            if replace_step > 0 and replace_step <= len(steps):
                existing = steps[replace_step - 1]
                existing_rc = existing.get("returncode")
                new_rc = step_data.get("returncode")
                # ALWAYS remove the prior entry at this slot first — the user's
                # contract: 'replace_step=N means throw away whatever was at N'.
                del steps[replace_step - 1]
                if existing_rc not in (0, None) and new_rc == 0:
                    # Smart-replace: previous attempt failed, new succeeded → new
                    # lands at end (after any intervening successful steps).
                    new_index = len(steps) + 1
                    step_data = {**step_data, "step": new_index}
                    steps.append(step_data)
                    # Re-number any subsequent steps so step fields stay 1-based-
                    # contiguous (we just removed at replace_step - 1 and appended
                    # at end; everything between shifted down by one).
                    for i, st in enumerate(steps, start=1):
                        if isinstance(st, dict):
                            st["step"] = i
                    return new_index
                # Edit-in-place (success-keeps-position OR rc unknown): the new
                # record IS slot N. Nothing is carried over from the entry it
                # replaces — its outputs, resource usage and return code describe
                # ONE execution, and a re-run earns its own or has none.
                steps.insert(replace_step - 1, {**step_data, "step": replace_step})
                return replace_step
            new_index = len(steps) + 1
            step_data = {**step_data, "step": new_index}
            steps.append(step_data)
            return new_index
        return self._mutate(pipeline_id, _apply)[1]

    # What the agent may patch: the fields no primitive captures. Everything an install
    # tool or the freeze writes is blocked, or the record could claim what nothing observed.
    PATCHABLE_KEYS: frozenset[str] = frozenset({
        "description", "notes", "final_summary",
        "conda_env", "created_at", "python_version",
        "runtime_environment",
        # Acceleration + licensing claims. Agent-authored, but their internal
        # consistency is guarded by I12 / I13 (an inconsistent claim — e.g.
        # runtime_verified with no probe, or license_gated + redistributable —
        # is rejected at freeze). The resolver is the *detector*; these
        # invariants are the *guard*.
        "accelerator", "license_gated", "licenses", "redistributable",
    })

    # Runtime-captured keys, blocked from patch entirely: each has one producer (an
    # install primitive, run_in_env, freeze).
    BLOCKED_PATCH_KEYS: frozenset[str] = frozenset({
        "pipeline_steps", "install_steps", "packages",
        "verifications", "search_cache", "docker",
        "env_status", "docker_status", "lock_sha256",
        "frozen_as",
    })

    def patch(self, pipeline_id: str, patches: dict) -> dict:
        """Deep-merge agent-authored patches into the draft.

        Only keys in PATCHABLE_KEYS are accepted. Patches to runtime-captured
        or finalize-derived fields are rejected with a clear violation —
        those have to flow through their dedicated primitive so the draft's
        claims stay anchored to observed reality.
        """
        # Key validation needs no draft, so it stays OUTSIDE the lock — a rejected patch
        # should not queue behind a writer, and holding the lock to answer "that key is
        # not patchable" would serialise every caller on a question about a constant.
        rejected = [k for k in patches if k in self.BLOCKED_PATCH_KEYS]
        unknown  = [k for k in patches if k not in self.PATCHABLE_KEYS and k not in self.BLOCKED_PATCH_KEYS]
        if rejected:
            return refused(
                "pipeline_state.blocked_keys",
                error=(
                    f"patch refused — these keys are runtime-captured and cannot be "
                    f"hand-supplied: {rejected}. Use the dedicated primitive (an install "
                    f"tool, verify_installation, freeze) so the record stays anchored to "
                    f"observed reality."
                ),
                rejected_keys=rejected,
                patchable_keys=sorted(self.PATCHABLE_KEYS),
            )
        if unknown:
            return refused(
                "pipeline_state.unknown_keys",
                error=(
                    f"patch refused — unknown keys: {unknown}. "
                    f"Did you mean one of {sorted(self.PATCHABLE_KEYS)}?"
                ),
                unknown_keys=unknown,
                patchable_keys=sorted(self.PATCHABLE_KEYS),
            )

        try:
            ok, _ = self._mutate(pipeline_id, lambda draft: _deep_merge(draft, patches))
        except typed_nouns.TypedNounViolation as e:
            # The write funnel refused the merged draft: a patched record does not fit
            # its typed model. Nothing landed; the message names the field.
            return refused("pipeline_state.record_malformed", success=False,
                           patched_keys=list(patches), error=str(e))
        if not ok:
            return self.unknown_draft_refusal("pipeline_state.unknown_pipeline", pipeline_id)
        return {
            "draft_path":   str(self._draft_path(pipeline_id)),
            "patched_keys": list(patches.keys()),
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _can_be_a_draft(pipeline_id: str) -> bool:
        """False for an id no draft can have (`start` refuses it): a lookup by one finds
        nothing, without a path being built from it."""
        return not workspace.not_a_file_name(pipeline_id, "pipeline_id")

    def _draft_path(self, pipeline_id: str) -> Path:
        return self.drafts_dir / f"{workspace.file_name(pipeline_id, 'pipeline_id')}.draft.yaml"

    def _write_draft_file(self, pipeline_id: str, draft: dict) -> None:
        """The atomic write itself — assumes the caller holds the lock."""
        # Typed-record gate (agent/skills/typed_nouns.py). This is the one exit every
        # draft mutation takes — _mutate, patch, upsert, all of them — so hooking here
        # means no per-mutator wiring exists to forget. ENFORCED nouns raise (the write
        # never lands); SHADOW nouns log mismatches to scratch and never block.
        typed_nouns.check_draft(draft, source=f"draft:{pipeline_id}")
        path = self._draft_path(pipeline_id)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=str(path.parent),
            prefix=path.stem, suffix=".tmp", delete=False,
        ) as f:
            # safe_dump, not dump: the READER is `yaml.safe_load` (`_read_draft_file`), and
            # the unsafe dumper could emit a `!!python/...` tag its own reader refuses.
            yaml.safe_dump(draft, f, default_flow_style=False, sort_keys=False)
            tmp = f.name
        os.replace(tmp, path)

    def _read_draft_file(self, pipeline_id: str) -> Optional[dict]:
        """Re-read one draft from disk, or None if it is absent/unreadable. Absent is a
        real answer (the draft was discarded); unreadable returns None too so a writer
        falls back to its in-memory copy rather than destroying the file with a partial
        one — the pointer this serves is explicitly best-effort."""
        if not self._can_be_a_draft(pipeline_id):
            return None
        path = self._draft_path(pipeline_id)
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, yaml.YAMLError):
            return None
        return data if isinstance(data, dict) else None

    def _load_existing_drafts(self) -> None:
        """Recover drafts from disk on server startup."""
        if not self.drafts_dir.exists():
            return
        for f in self.drafts_dir.glob("*.draft.yaml"):
            pid = f.name.removesuffix(".draft.yaml")
            try:
                with open(f) as fp:
                    self._drafts[pid] = yaml.safe_load(fp) or {}
            except Exception:
                continue


def _deep_merge(target: dict, source: dict) -> None:
    """Recursively merge source into target (mutates target in place).

    Dicts merge recursively; any other value, a list included, replaces what was there.

    Deletion: set a value to the literal sentinel "__DELETE__" to remove that
    key from target. Lets patch_pipeline express removals without resorting to
    writing null and inviting downstream None-handling bugs.
    """
    for key, val in source.items():
        if val == "__DELETE__":
            target.pop(key, None)
            continue
        if key in target and isinstance(target[key], dict) and isinstance(val, dict):
            _deep_merge(target[key], val)
        else:
            target[key] = val


# ---------------------------------------------------------------------------
# Lifecycle — the ONE answer to "how far has this install got?"
# ---------------------------------------------------------------------------
# Computed every read from the artifacts that own the truth, never a stored flag.

ABSENT     = "absent"        # no draft in the store for this pipeline_id
DRAFT      = "draft"         # a draft exists; nothing installed yet
ENV_BUILT  = "env_built"     # a host conda env + at least one install step
ENV_FROZEN = "env_frozen"    # a frozen env, RE-EARNED against the honesty contract


def current_state(draft: Optional[dict], *, verify_frozen) -> str:
    """The install's highest reached state, RE-EARNED from artifacts.

    The draft carries a `frozen_as` POINTER (written by freeze), and this asks the
    injected check to CONFIRM it every read — so a forged pointer or an evicted env
    falls back to the highest state that still verifies.

    The check is REQUIRED (no default): an unwired call raises rather than silently
    assuming a state. Callers build it once via `state_checks(...)`.
        verify_frozen(request_key) -> bool   # EnvCache.lookup_verified is green"""
    if not draft:
        return ABSENT
    if draft.get("frozen_as") and verify_frozen(draft["frozen_as"]):
        return ENV_FROZEN
    if draft.get("conda_env") and (draft.get("install_steps") or []):
        return ENV_BUILT
    return DRAFT


def state_checks(env_cache) -> dict:
    """Build current_state's RE-EARNED check, bound to the live EnvCache. ONE
    definition, injected by every caller, so each asks the identical question."""

    def verify_frozen(request_key: str) -> bool:
        try:
            rec, violations = env_cache.lookup_verified(request_key)
            return bool(rec) and not violations
        except Exception:
            return False

    return {"verify_frozen": verify_frozen}
