"""`list_installed_pipelines` must be cheap to call, and must not get cheap by lying.

The protocol tells an agent to call this FIRST, before solving a tool again. It was
~811 tokens per env and its records — 5,622 for a 7-env tree, and a LINEAR 40,000 at 50
envs, to answer "do I already have this?". In one real session it was called 9 times:
31,142 tokens of the same inventory. The cliff arrives exactly as the tool becomes
useful, which is the worst possible time.

Compaction is easy to do dishonestly, and this file is mostly about that half. Dropping
a field that is absent or at its default is compression. Dropping a field that carries a
WARNING — a contract violation, a version that diverges from what was requested, the
reason a pipeline's own run did not pass — is a smaller payload that means something different,
and it is the exact substitution ("never present a request as an observation") the
report-honesty work exists to prevent.

So: four warnings must survive compaction, and each is tested against a record built
to trigger it. The fourth arrived last and is the subtlest — not a failure but a PASS
that rests on less, which `contract_ok: true` cannot express and which detail=True had
been disclosing to almost nobody.
"""
from __future__ import annotations

import json

import pytest

from agent.skills import resources


def _size(o) -> int:
    """Serialised length. A CHARACTER count, not a token count, deliberately.

    The claim under test is a RATIO — "compact is much smaller than detail" — and
    characters carry that just as well as tokens for JSON of the same kind. The first
    version of this file imported tiktoken for it and went red in CI, because tiktoken
    is a local analysis tool that nothing declares. Reaching for a dev-only dependency
    to compute a ratio is a bad trade; the exact token figures belong in the commit
    message, where they were measured once, not in a test that has to run everywhere.
    """
    return len(json.dumps(o, default=str))


class _Cache:
    """Minimal EnvCache stand-in: `all()` + `contract_report()` is the whole surface
    list_pipelines uses."""

    def __init__(self, records, violations=(), unobserved=()):
        self._records = records
        self._violations = list(violations)
        self._unobserved = list(unobserved)

    def all(self):
        return self._records

    def contract_report(self, rec):
        viol = self._violations
        unobs = self._unobserved

        class _R:
            violations = viol
            unobserved = unobs

            def summary(self):
                return {"observed": 3, "total": 4}
        return _R()


def _cfg(tmp_path):
    """`list_pipelines` reads the workspace reports zone — already this test's
    tmp_path via the root conftest — so there is no path to pass. The argument
    stays for the config the function still takes."""
    return {}


def _rec(**over):
    r = {"name": "envA", "requested_tools": ["samtools=1.21"], "image": "img:1",
         "image_digest": "sha256:" + "a" * 64, "content_digest": "sha256:" + "b" * 64,
         "build_method": "container-native", "platform": "linux/amd64",
         "validation_locus": "native", "created_at": "2026-01-01T00:00:00+00:00",
         "resolved_packages": [{"name": "samtools", "version": "1.21"}]}
    r.update(over)
    return r


def test_compact_is_the_default_and_is_much_smaller(tmp_path):
    cache = _Cache({"samtools=1.21|linux/amd64|none": _rec()})
    compact = resources.list_pipelines(_cfg(tmp_path), env_cache=cache)
    detail = resources.list_pipelines(_cfg(tmp_path), env_cache=cache, detail=True)
    assert _size(compact) < _size(detail) / 2, (
        f"compact {_size(compact)} vs detail {_size(detail)} chars — not worth the "
        f"extra parameter unless it is a real reduction")


def test_compact_still_answers_the_question_it_exists_for(tmp_path):
    """'Do I already have this, and would it still be served?' — the request_key to
    match against, the tools, and the earned contract verdict."""
    cache = _Cache({"samtools=1.21|linux/amd64|none": _rec()})
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=cache)["envs"][0]
    assert row["request_key"] == "samtools=1.21|linux/amd64|none"
    assert row["contract_ok"] is True
    assert any("samtools" in str(t) for t in row["tools"])
    assert any("1.21" in str(t) for t in row["tools"]), "the version must survive"


def test_detail_still_carries_the_digests(tmp_path):
    """The opt-in must actually opt IN to something — these are what a caller pinning
    an env by digest needs."""
    cache = _Cache({"k": _rec()})
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=cache, detail=True)["envs"][0]
    for k in ("image_digest", "content_digest", "platform", "validation_locus",
              "created_at", "contract_coverage"):
        assert k in row, f"detail=True dropped {k}"


# --- the three warnings that must survive compaction -------------------------------

def test_a_contract_violation_is_never_compacted_away(tmp_path):
    """`contract_ok: false` with no clause sends the reader back for a second call to
    find out what is wrong with an artifact we just told them not to trust."""
    cache = _Cache({"k": _rec()}, violations=["I13.gated_license_recorded"])
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=cache)["envs"][0]
    assert row["contract_ok"] is False
    assert row["contract_violations"] == ["I13.gated_license_recorded"]


def test_a_diverging_tool_version_is_never_compacted_away(tmp_path):
    """The compact tool form is the string "samtools 1.21". A tool whose INSTALLED
    version differs from what was REQUESTED keeps its full record instead — that flag is
    the entire reason the row exists, and collapsing it to one version string would be
    presenting one number where two disagreed."""
    rec = _rec(requested_tools=["samtools=1.21"],
               resolved_packages=[{"name": "samtools", "version": "1.19"}])
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({"k": rec}))["envs"][0]
    entry = row["tools"][0]
    assert isinstance(entry, dict), f"a divergence was flattened to a string: {entry!r}"
    assert entry["diverges"] is True
    assert entry["requested"] == "1.21" and entry["installed"] == "1.19"


def _pipeline(name: str = "p", verdict: str | None = "passed", reason: str = "every task completed") -> None:
    """A built pipeline's record in the pipelines zone, as `build_pipeline` writes it, with
    the proof `verdict` (none at all when None)."""
    from pipeline_fixtures import rnaseq_record

    from agent.skills import workspace
    from agent.skills.pipeline_record import PipelineProof, record_yaml
    rec = rnaseq_record(["SRR1039508"], name=name)
    if verdict is not None:
        rec.proof = PipelineProof(verdict=verdict, reason=reason, stamp="s", locus="local", job_id=None, run_dir="/scratch/p/s", run_record="runs/s",
                                  launch="nextflow run main.nf -profile local", samples=["SRR1039508"],
                                  tasks_expected=3, tasks=[], results=[], nextflow_exit=0, duration_s=1.0)
    d = workspace.pipelines_dir() / name / ".pipeline"
    d.mkdir(parents=True)
    (d / "pipeline.yaml").write_text(record_yaml(rec))


def test_a_proof_that_did_not_pass_keeps_its_reason(tmp_path):
    """`failed` alone cannot say whether a task broke or a published result was empty —
    two very different facts about the same directory."""
    _pipeline(verdict="failed", reason="every task completed with exit 0, but 1 published result(s) are missing")
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({}))["pipelines"][0]
    assert row["proof"] == "failed"
    assert row["proof_reason"] == "every task completed with exit 0, but 1 published result(s) are missing"


def test_a_passed_proof_does_not_carry_a_redundant_reason(tmp_path):
    """The other direction — compaction has to actually compact in the common case."""
    _pipeline()
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({}))["pipelines"][0]
    assert row["proof"] == "passed"
    assert "proof_reason" not in row


def test_a_pipeline_never_proven_says_so(tmp_path):
    _pipeline(verdict=None)
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({}))["pipelines"][0]
    assert row["proof"] == "not_run" and "proof_reason" not in row


def test_a_record_that_cannot_be_read_is_listed_with_the_reason(tmp_path):
    from agent.skills import workspace
    d = workspace.pipelines_dir() / "broken" / ".pipeline"
    d.mkdir(parents=True)
    (d / "pipeline.yaml").write_text("name: broken\n")
    out = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({}))
    (row,) = out["pipelines"]
    assert row["dir"] == str(workspace.pipelines_dir() / "broken") and row["error"].startswith("record not readable: ")
    assert out["counts"]["pipelines"] == 1


def test_a_green_that_proved_less_says_so_in_compact_form(tmp_path):
    """The fourth warning, added after it was measured missing (G3 phase 5).

    `contract_ok` is a two-state answer to a three-state question: a clause can pass,
    fail, or have had NOTHING TO LOOK AT. Only the first two reach the boolean. detail=True
    has carried `contract_unobserved` since it was written — with a comment saying an
    inventory that hid it "would be making exactly the claim this field exists to
    qualify" — but the compact branch is the DEFAULT, so the disclosure lived on the path
    almost nobody takes.

    Measured: `repeatmasker_ancient` froze `outcome: degraded` with
    `VALIDATED_IN_IMAGE.discriminates` unobserved — nothing established its evidence would
    FAIL in an image lacking the tool — and its inventory row was an unqualified
    `contract_ok: true`. Across the real corpus the field separates 4 fully-proven envs
    from 11 that were previously indistinguishable from them.
    """
    class _Clause:
        def __init__(self, clause, establishes):
            self.clause, self.establishes = clause, establishes

    cache = _Cache({"k": _rec()}, unobserved=[
        _Clause("VALIDATED_IN_IMAGE.discriminates", "assurance"),
        _Clause("WELL_FORMED.shipped_binaries", "disclosure"),
    ])
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=cache)["envs"][0]
    assert row["contract_ok"] is True, "this is a PASS — the point is that it proved less"
    assert row["assurance_unproven"] == ["VALIDATED_IN_IMAGE.discriminates"]
    assert "WELL_FORMED.shipped_binaries" not in row["assurance_unproven"], (
        "disclosure shortfalls stay on detail=True: shipped_binaries is unobserved on "
        "essentially every adopt record, and a field that is always present carries no "
        "signal and trains the reader to skip it")


def test_a_fully_observed_env_carries_no_unproven_field(tmp_path):
    """The other direction — compaction has to actually compact in the common case, and
    an always-present warning is one nobody reads."""
    row = resources.list_pipelines(_cfg(tmp_path),
                                   env_cache=_Cache({"k": _rec()}))["envs"][0]
    assert "assurance_unproven" not in row


def test_a_gated_env_says_so_in_compact_form(tmp_path):
    """I13's subject. A licence-gated artifact must not look unremarkable in the
    inventory just because we were saving tokens."""
    cache = _Cache({"k": _rec(license_gated=True)})
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=cache)["envs"][0]
    assert row["license_gated"] is True


@pytest.mark.parametrize("detail", [False, True])
def test_the_stages_and_the_verdict_are_correct_in_both_forms(detail, tmp_path):
    """Both renderings of the row name every stage with the environment it runs in and
    the verdict of the pipeline's own run."""
    _pipeline()
    row = resources.list_pipelines(_cfg(tmp_path), env_cache=_Cache({}), detail=detail)["pipelines"][0]
    assert row["name"] == "p" and row["proof"] == "passed"
    assert row["stages"] == [{"stage": s, "env": "rnaseq_cli", "per": "per_sample"}
                             for s in ("HISAT2", "SAMTOOLS", "HTSEQ_COUNT")]
    assert ("proof_samples" in row) is detail
    if detail:
        assert row["proof_samples"] == ["SRR1039508"] and row["record"].endswith("p/.pipeline/pipeline.yaml")
