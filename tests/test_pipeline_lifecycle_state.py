"""The ONE lifecycle answer for an install draft, re-earned from artifacts every read.

`current_state()` collapses "how far has this install got?" into one deriver:

  ABSENT < DRAFT < ENV_BUILT < ENV_FROZEN

with the frozen state confirmed by an injected check (never trusted-because-stored), and
the check REQUIRED (an unwired call raises, never silently assumes). The `frozen_as`
pointer freeze writes is the draft's only lifecycle field, and no patch can forge it.
"""
from __future__ import annotations

import pytest

from agent.skills.pipeline_state import (
    ABSENT, DRAFT, ENV_BUILT, ENV_FROZEN,
    PipelineState, current_state, state_checks,
)


# ── current_state: the decision, with injected checks ──────────────────────────

def _checks(frozen=False):
    """Fake the re-earned check so the deriver's decision logic is tested in isolation
    (state_checks itself is tested separately, against a stand-in EnvCache)."""
    return {"verify_frozen": lambda rk: frozen}


def test_absent_when_no_draft():
    assert current_state(None, **_checks()) == ABSENT
    assert current_state({}, **_checks()) == ABSENT


def test_draft_when_bare():
    assert current_state({"pipeline_name": "x"}, **_checks()) == DRAFT


def test_env_built_needs_conda_env_and_an_install_step():
    assert current_state({"conda_env": "e"}, **_checks()) == DRAFT           # no install step yet
    assert current_state({"conda_env": "e", "install_steps": [{"step": 1}]}, **_checks()) == ENV_BUILT


def test_env_frozen_requires_a_verified_pointer():
    d = {"conda_env": "e", "install_steps": [{"step": 1}], "frozen_as": "rk-1"}
    assert current_state(d, **_checks(frozen=True)) == ENV_FROZEN
    # eviction / a forged pointer self-heals DOWN — the check re-earns, so a
    # frozen_as the honesty contract no longer backs does NOT read as frozen
    assert current_state(d, **_checks(frozen=False)) == ENV_BUILT


def test_unwired_checks_raise_never_silently_assume():
    """The injected checks are REQUIRED — an unwired call must RAISE, not default
    to a permissive verdict ('gate present in code, absent in effect')."""
    with pytest.raises(TypeError):
        current_state({"pipeline_name": "x"})


# ── state_checks: the real re-earned checks against real deps ──────────────────

class _FakeEnvCache:
    def __init__(self, verified=None):
        # verified: {request_key: (record_or_None, violations_list)}
        self._verified = verified or {}

    def lookup_verified(self, key):
        if key == "raises":
            raise OSError("the cache cannot be read")
        return self._verified.get(key, (None, []))


def test_verify_frozen_true_only_when_green():
    ec = _FakeEnvCache(verified={
        "green":     ({"image_digest": "sha256:A"}, []),
        "violated":  ({"image_digest": "sha256:A"}, [{"clause": "VALIDATED_IN_IMAGE"}]),
        "missing":   (None, []),
    })
    checks = state_checks(ec)
    assert set(checks) == {"verify_frozen"}
    assert checks["verify_frozen"]("green") is True
    assert checks["verify_frozen"]("violated") is False
    assert checks["verify_frozen"]("missing") is False
    assert checks["verify_frozen"]("raises") is False


# ── the pointer writers on a real PipelineState ────────────────────────────────

def _ps(tmp_path):
    return PipelineState({})


def test_set_frozen_pointer_writes_and_persists(tmp_path):
    ps = _ps(tmp_path)
    ps.start("p1", "desc")
    ps.set_frozen_pointer("p1", "rk-123")
    assert ps.get_draft("p1")["frozen_as"] == "rk-123"
    # persisted: a fresh PipelineState reloads it
    assert _ps(tmp_path).get_draft("p1")["frozen_as"] == "rk-123"


def test_the_pointer_writer_is_a_noop_on_an_unknown_pipeline(tmp_path):
    ps = _ps(tmp_path)
    ps.set_frozen_pointer("ghost", "rk")             # must not raise
    assert ps.get_draft("ghost") is None


def test_start_stamps_no_status_fields(tmp_path):
    ps = _ps(tmp_path)
    ps.start("p1", "desc")
    d = ps.get_draft("p1")
    assert "env_status" not in d and "pipeline_status" not in d


def test_lifecycle_pointers_are_blocked_from_patch(tmp_path):
    ps = _ps(tmp_path)
    ps.start("p1", "desc")
    out = ps.patch("p1", {"frozen_as": "rk-forged"})
    assert out.get("code") == "pipeline_state.blocked_keys"
    assert "frozen_as" not in (ps.get_draft("p1") or {})
