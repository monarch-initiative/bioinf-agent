"""Honesty-surface fixes: places where a durable artifact or a refusal message said
LESS or OTHER than what the record beside it knew.

  - The ENV report prints the outcome tag (`degraded`) and names every coverage gap;
    a record that fails the contract gets no tag.
  - The recipe warning states the observable fact (no build transcript, or the lock
    as the anchor), never a false age or a re-freeze that reproduces the warning.
  - The evidence refusal points at the command when output was captured, and the
    pipe-shape refusal names the command's actual last stage and a safe remedy.
  - The ENV report's empty long-tail state never calls a pip-built env pure conda.
  - list_jobs reports returncode and tool, newest first.
  - A step is titled by its work, not by its shell prelude.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from env_records import env_record  # noqa: E402

from agent.models.core_data import default_step_tool  # noqa: E402
from agent.skills import env_honesty as H  # noqa: E402
from agent.skills.env_recipe_render import render_recipe_markdown  # noqa: E402
from agent.skills.env_report_html import render_env_report_html  # noqa: E402


# ---------------------------------------------------------------------------
# CS14 / CS62 — the ENV report prints the outcome tag + the coverage advisory
# ---------------------------------------------------------------------------

def test_env_report_prints_degraded_and_the_advisory_for_an_unobserved_record():
    rec = env_record()   # clean contract, several UNOBSERVED clauses
    assert not H.check_build(rec)
    assert H.evaluate_build(rec).unobserved, "fixture must have coverage gaps"
    html = render_env_report_html(rec)
    assert ">degraded<" in html, "the README's word must appear on the deliverable"
    # the page says in plain words that the tag is about coverage, and names every
    # gap — the same facts coverage_disclosure writes into the freeze return, so the
    # page and the chat answer stay checkable against each other through the ids
    # in the coverage table
    assert "could not be examined" in html
    for c in H.evaluate_build(rec).unobserved:
        assert c.clause in html


def test_env_report_prints_no_outcome_tag_over_a_failed_contract():
    """proven/degraded is vocabulary for REGISTERED envs. A record that fails the
    contract gets the ⛔ section; printing either tag next to it would soften it."""
    rec = env_record(verifications=[{
        "label": "multiqc", "tool": "multiqc",
        "check": "multiqc --help | head -5", "rc": 0, "passed": True, "out": "x"}])
    assert H.check_build(rec), "fixture must violate the contract"
    html = render_env_report_html(rec)
    assert ">degraded<" not in html
    assert ">proven<" not in html


# ---------------------------------------------------------------------------
# CS63 — the recipe warning states the observable fact, not a false age
# ---------------------------------------------------------------------------

def _longtail_recipe(**over) -> dict:
    rec = {
        "recipe_version": 3, "name": "demo", "version": "1.0",
        "platform": "linux/amd64", "build_method": "container-native-build",
        "primary_tools": ["demo"], "conda_deps": [], "conda_lock": {},
        "apt_snapshot": "", "content_digest": "sha256:x", "built_commands": [],
        "install_steps": [{"tool": "demo", "returncode": 0, "installed_packages": [
            {"name": "demo", "version": "1.0",
             "install_method": {"type": "pip", "package": "demo",
                                "version": "1.0"}}]}],
    }
    rec.update(over)
    return rec


def test_recipe_warning_no_longer_asserts_an_age_or_an_unworkable_remedy():
    md = render_recipe_markdown(_longtail_recipe(), env_record())
    assert "Derived, not recorded" in md, "fixture must reach the warning branch"
    assert "was frozen before the build transcript was captured" not in md
    assert "Re-freeze to get the verbatim transcript" not in md
    assert "no verbatim build transcript" in md


def test_recipe_warning_names_the_lock_as_the_anchor_when_one_is_carried():
    md = render_recipe_markdown(
        _longtail_recipe(conda_lock={"pixi.lock": "version: 6"}), env_record())
    assert "Derived, not recorded" in md, "fixture must reach the warning branch"
    assert "pinned by the lock" in md


# ---------------------------------------------------------------------------
# CS16 — the refusal must not assert what the record beside it disproves
# ---------------------------------------------------------------------------

def test_evidence_passed_refusal_points_at_the_command_when_output_was_captured():
    """bwa RAN and printed its banner; the evidence command's redirect order was
    broken. The old message said "the tool is not provably present/runnable in
    what we ship" — an image-level conclusion the same JSON object disproved."""
    rec = env_record(verifications=[{
        "label": "bwa", "tool": "bwa",
        "check": "set -o pipefail; bwa 2>&1 > /tmp/h.txt; grep -q 'Program: bwa' /tmp/h.txt",
        "rc": 1, "passed": False,
        "out": "\nProgram: bwa (alignment via Burrows-Wheeler transformation)\n"}])
    msgs = [v["message"] for v in H.check_build(rec)
            if v["invariant"] == "VALIDATED_IN_IMAGE.evidence_passed"]
    assert msgs, "an unpassed evidence must still refuse"
    assert "CAPTURED OUTPUT" in msgs[0]
    assert "Program: bwa" in msgs[0]          # the disproof is quoted, not buried
    assert "not provably present" not in msgs[0]


def test_evidence_passed_refusal_keeps_the_image_diagnosis_when_nothing_ran():
    rec = env_record(verifications=[{
        "label": "ghost", "tool": "ghost", "check": "ghost --check /tmp/x.txt",
        "rc": 127, "passed": False, "out": ""}])
    msgs = [v["message"] for v in H.check_build(rec)
            if v["invariant"] == "VALIDATED_IN_IMAGE.evidence_passed"]
    assert msgs and "not provably present" in msgs[0]


def test_pipe_shape_refusal_names_the_actual_last_stage_and_a_safe_remedy():
    msg = H.evidence_shape_violation("bwa 2>&1 | grep -q 'Program: bwa'", "bwa")
    assert msg is not None
    assert "`grep`" in msg                       # the real last stage, not `head`/`grep`
    assert "head" not in msg
    # the remedy is the capture idiom with the ORDER called out — not the bare
    # `> /dev/null` that traps every stderr-printing tool
    assert "> /tmp/out.txt 2>&1" in msg
    assert "stderr" in msg


# ---------------------------------------------------------------------------
# CS61 — the empty long-tail state derives from the record's own package kinds
# ---------------------------------------------------------------------------

def test_a_pip_built_env_is_not_called_pure_conda():
    rec = env_record(mode="build",
                     packages=[{"name": "pyphetools", "version": "0.9.119",
                                "kind": "pypi", "license": ""}])
    html = render_env_report_html(rec)
    assert "pure conda env" not in html
    assert "Not a pure-conda env" in html
    assert "pyphetools" in html


def test_a_conda_only_env_still_says_so():
    rec = env_record(mode="build",
                     packages=[{"name": "samtools", "version": "1.21",
                                "kind": "conda", "license": "MIT"}])
    html = render_env_report_html(rec)
    assert "every install came through the conda layer" in html


# ---------------------------------------------------------------------------
# CS17 — the job ledger can answer "which of my jobs failed"
# ---------------------------------------------------------------------------

def test_list_jobs_reports_returncode_tool_and_newest_first(tmp_path):
    import json

    from agent.skills.job_manager import JobManager
    jm = JobManager.__new__(JobManager)
    jm.jobs_dir = tmp_path
    rows = [
        ("a_older", "2026-09-16T05:02:23+00:00", 1, "freeze"),
        ("z_newest", "2026-09-16T05:05:00+00:00", 0, "build_pipeline"),
        ("m_middle", "2026-09-16T05:03:00+00:00", 0, ""),
    ]
    for jid, iso, rc, tool in rows:
        (tmp_path / f"{jid}.status.json").write_text(json.dumps({
            "job_id": jid, "state": "exited", "command": "x" * 200, "tool": tool,
            "returncode": rc, "start_time_iso": iso, "elapsed_seconds": 1.0}))
    out = jm.list_jobs(include_terminated=True)
    assert [r["job_id"] for r in out] == ["z_newest", "m_middle", "a_older"]
    assert out[2]["returncode"] == 1          # a refused job is distinguishable
    assert out[0]["tool"] == "build_pipeline"
    assert out[1]["tool"] == ""               # absence stays absence on old files


# ---------------------------------------------------------------------------
# CS22 — a step is titled by its work, not its shell prelude
# ---------------------------------------------------------------------------

def test_default_step_tool_skips_shell_prelude():
    assert default_step_tool(
        "mkdir -p /w/out && samtools flagstat /w/a.bam") == "samtools"
    assert default_step_tool("set -o pipefail; bwa mem ref.fa") == "bwa"
    assert default_step_tool("env FOO=1 bcftools view a.vcf") == "bcftools"
    assert default_step_tool("/usr/bin/time -v seqkit stats a.fq") == "seqkit"


def test_default_step_tool_skips_a_wrapper_flags_value_not_just_the_flag():
    """`nice -n 10 samtools …` must land on samtools, not on "10" (audit finding:
    popping only `-` tokens left the flag's VALUE as the command word). And a flag
    that takes no value must not eat the command — `time -v STAR` is STAR."""
    assert default_step_tool("nice -n 10 samtools sort /w/a.bam") == "samtools"
    assert default_step_tool("ionice -c 3 bwa mem ref.fa") == "bwa"
    assert default_step_tool("env -u DISPLAY fastqc /w/a.fq") == "fastqc"
    assert default_step_tool("time -v STAR --runMode alignReads") == "STAR"


def test_default_step_tool_states_the_truth_of_a_prelude_only_command():
    assert default_step_tool("mkdir -p /w/out") == "mkdir"
    # a bare wrapper falls back to its own name, never to ""
    assert default_step_tool("env") == "env"
    assert default_step_tool("") == ""
