"""`PipelineStep` — the record `run_in_env` writes into a draft's pipeline_steps —
refuses every malformed shape at construction.

Each test is one defect class: an undeclared key, a missing returncode, a status
asserted over a failing rc, a fabricated default, a relative input path, an rc=0
step with no resource_usage. Violating records are built as raw dicts ON PURPOSE
(the workflow_records rule: never build one by accident).
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent.models.core_data import (
    PipelineStep, ResourceUsage, StepInput, is_path_like,
)
from workflow_records import pipeline_step, resource_usage


def _valid() -> dict:
    return pipeline_step()


# ---------------------------------------------------------------------------
# Key-dialect drift — the shipped_binaries defect class, one layer up
# ---------------------------------------------------------------------------

def test_a_typod_field_cannot_vanish_into_extras():
    """extra="forbid": a misspelt key (`ouputs`) is refused, never carried as an
    extra while the declared `outputs` reads as absent."""
    bad = _valid()
    bad["ouputs"] = bad.pop("outputs")
    with pytest.raises(ValidationError, match="ouputs"):
        PipelineStep.model_validate(bad)


def test_a_resource_usage_key_dialect_cannot_exist():
    """`peak_cpu_percent` lived in a committed fixture for months — a key no
    producer has ever emitted, green under the walk because the walk only
    looked for wall_seconds/peak_rss_mb."""
    with pytest.raises(ValidationError, match="peak_cpu_percent"):
        ResourceUsage.model_validate({"wall_seconds": 1.0, "peak_rss_mb": 2.0,
                                      "peak_cpu_percent": 3.0})


def test_a_step_input_with_an_undeclared_key_cannot_exist():
    with pytest.raises(ValidationError, match="pth"):
        StepInput.model_validate({"pth": "/abs/in.bam"})


# ---------------------------------------------------------------------------
# Fabricating defaults / silent absences
# ---------------------------------------------------------------------------

def test_a_step_without_a_returncode_cannot_exist():
    """rc used to be Optional and status defaulted to "validated" — a step
    nobody observed running read as a clean one. Every producer observes an
    exit code (env_manager returns -1 even when the spawn fails)."""
    bad = _valid()
    del bad["returncode"]
    with pytest.raises(ValidationError, match="returncode"):
        PipelineStep.model_validate(bad)


def test_status_is_derived_from_returncode_not_asserted():
    """The producer cannot claim "validated" over a failing rc."""
    rec = PipelineStep.model_validate({**_valid(), "returncode": 1,
                                       "status": "validated"})
    assert rec.status == "failed"


def test_outputs_does_not_fabricate_an_empty_list():
    """`outputs` defaults to None, not `[]`: a record that observed no outputs
    does not state "produced nothing". Absence dumps as absence."""
    fields = _valid()
    del fields["outputs"]
    rec = PipelineStep.model_validate(fields)
    assert rec.outputs is None
    assert "outputs" not in rec.model_dump(exclude_none=True)


# ---------------------------------------------------------------------------
# The construction rules: absolute input paths, resource_usage on rc=0
# ---------------------------------------------------------------------------

def test_a_relative_input_path_is_unconstructible():
    bad = {**_valid(), "inputs": [{"path": "data/rel/in.bam"}]}
    with pytest.raises(ValidationError, match="absolute"):
        PipelineStep.model_validate(bad)


def test_placeholders_and_bare_tokens_are_not_paths():
    """The rule is scoped by is_path_like, the ONE reading: `{INPUT_VCF}`, `$HOME`,
    `<stdin>` and bare tokens pass through."""
    ok = {**_valid(),
          "inputs": ["{OUTPUT_DIR}/x.bam", "$TMPDIR/y.txt", "token"]}
    PipelineStep.model_validate(ok)   # must not raise
    assert not is_path_like("{OUTPUT_DIR}/x.bam")
    assert not is_path_like("token")
    assert is_path_like("rel/path.bam")


def test_rc0_without_resource_usage_is_unconstructible():
    bad = _valid()
    del bad["resource_usage"]
    with pytest.raises(ValidationError, match="resource_usage"):
        PipelineStep.model_validate(bad)


def test_a_failed_step_needs_no_resource_usage():
    """A step whose spawn failed (env_manager reports rc=-1) has no monitor
    observation — a step that never ran cannot be asked for cost data."""
    rec = PipelineStep.model_validate({
        "step": 1, "tool": "fastp", "command": "fastp --version",
        "returncode": -1,
    })
    assert rec.status == "failed"


# ---------------------------------------------------------------------------
# The producer constructor
# ---------------------------------------------------------------------------

def test_produce_strips_the_funnel_owned_step_number():
    rec = PipelineStep.produce(
        tool="samtools", command="samtools view /a/in.bam",
        returncode=1, inputs=["/a/in.bam"])
    assert "step" not in rec
    assert rec["status"] == "failed"
    assert rec["inputs"] == [{"path": "/a/in.bam", "references": []}]


def test_produce_refuses_what_the_model_refuses():
    with pytest.raises(ValidationError, match="resource_usage"):
        PipelineStep.produce(tool="samtools", command="c", returncode=0,
                             outputs=["/a/out.bam"])


def test_produce_drops_absent_fields_instead_of_stamping_defaults():
    """The dump a producer hands the funnel carries what was OBSERVED — None
    fields drop out, so an unobserved field gains no outputs=[] and no null key."""
    rec = PipelineStep.produce(
        tool="samtools", command="samtools view /a/in.bam",
        returncode=0, inputs=[], resource_usage=resource_usage())
    assert "outputs" not in rec
    assert "subcommand" not in rec
    assert "runtime_seconds" not in rec


# ---------------------------------------------------------------------------
# Pre-flight: a bad input refuses BEFORE the command executes
# ---------------------------------------------------------------------------

def test_a_bad_input_refuses_before_the_command_runs(monkeypatch):
    """Inputs are the one caller-controlled channel into the record. Without
    the pre-flight, a relative path executes the whole command and then
    crashes record construction — run output and rc all discarded. The
    refusal must arrive with the command NEVER run."""
    from agent import mcp_server as ms
    from agent.mcp_tools import run_tools as R
    ran = []
    monkeypatch.setattr(ms._env_mgr, "run_in_env",
                        lambda *a, **k: ran.append(1), raising=False)
    out = R.run_in_env(env_name="x", command="samtools view rel/in.bam",
                       pipeline_id="p", inputs=["rel/in.bam"])
    assert out["code"] == "run_in_env.invalid_inputs"
    assert not ran, "the command executed despite the input refusal"

    out = R.run_in_env(env_name="x", command="c", pipeline_id="p",
                       inputs=[{"path": "/abs/in.bam", "note": "extra key"}])
    assert out["code"] == "run_in_env.invalid_inputs"
    assert not ran


def test_run_in_env_gates_inputs_only_when_recording(monkeypatch):
    """No pipeline_id → no step record → no shape contract to satisfy."""
    from agent import mcp_server as ms
    from agent.mcp_tools import run_tools as R
    monkeypatch.setattr(ms._env_mgr, "run_in_env",
                        lambda *a, **k: {"returncode": 0, "stdout": "", "stderr": ""},
                        raising=False)
    out = R.run_in_env(env_name="x", command="c", inputs=["rel/in.bam"])
    assert out.get("code") != "run_in_env.invalid_inputs"
    out = R.run_in_env(env_name="x", command="c", inputs=["rel/in.bam"],
                       pipeline_id="p")
    assert out["code"] == "run_in_env.invalid_inputs"


# ---------------------------------------------------------------------------
# Wild-shape parity — the record the producer writes constructs
# ---------------------------------------------------------------------------

def test_the_record_run_in_env_writes_constructs(monkeypatch):
    """The one producer: the step run_in_env hands the draft, built from
    env_manager's result shape, constructs under extra="forbid"."""
    from agent import mcp_server as ms
    from agent.mcp_tools import run_tools as R
    command = "samtools view -b /a/in.sam -o /a/out.bam"
    monkeypatch.setattr(ms._env_mgr, "run_in_env", lambda *a, **k: {
        "returncode": 0, "stdout": "", "stderr": "", "success": True,
        "command": command, "runtime_seconds": 1.4,
        "resource_usage": resource_usage(), "inputs": k.get("inputs") or [],
        "detected_outputs": ["/a/out.bam"]}, raising=False)
    added = []
    monkeypatch.setattr(ms._pipeline_state, "add_step",
                        lambda pid, data, replace_step=0: added.append(data) or 1)
    out = R.run_in_env(env_name="x", command=command, pipeline_id="p",
                       inputs=["/a/in.sam"])
    assert out["pipeline_merge"] == {"status": "merged", "pipeline_id": "p", "step_index": 1}
    rec = PipelineStep.model_validate({"step": 1, **added[0]})
    assert rec.tool == "samtools"
    assert rec.outputs == ["/a/out.bam"]
    assert [i.path for i in rec.inputs] == ["/a/in.sam"]

