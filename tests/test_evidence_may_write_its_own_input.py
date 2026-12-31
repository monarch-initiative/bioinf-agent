"""Evidence may write a small input and run the tool on it.

`printf '>s\\nACGT\\n' > in.fa && samtools faidx in.fa` is the best evidence there is: the
tool runs on data. The shape rule refused it as "only echoes a string" because it looked at
the first word alone, while the same line behind `cd /tmp &&` passed. A pipe INTO the tool
(`printf … | samtools faidx -`) was refused as one that hides the tool's status, though a
pipeline exits with its last stage's status and the last stage is the tool.
"""
from __future__ import annotations

import pytest

from agent.skills import env_honesty as H

FASTA = "printf '>s\\nACGT\\n'"


# ── set-up, then the tool ────────────────────────────────────────────────────

@pytest.mark.parametrize("check", [
    f"{FASTA} > in.fa && samtools faidx in.fa",
    f"{FASTA} > in.fa && samtools faidx in.fa && test -s in.fa.fai",
    "echo '>s' > in.fa; echo ACGT >> in.fa; samtools faidx in.fa",
    "printf 'a;b && c | d || e' > in.txt && samtools faidx in.txt",
    "echo start 2>&1 && samtools --version",
    f"{FASTA} | samtools faidx -",
    f"set -o pipefail; {FASTA} | samtools faidx -",
    f"{FASTA} | samtools faidx - && echo done",
])
def test_a_check_that_writes_its_input_and_runs_the_tool_is_accepted(check):
    assert H.evidence_shape_violation(check, "samtools") is None
    assert H.evidence_kind(check, "samtools") == H.EVIDENCE_RAN


@pytest.mark.parametrize("check", [
    'echo "samtools 1.21"',
    "printf samtools",
    "echo samtools && true",
    "echo samtools; echo done",
    "echo samtools || samtools --version",      # the echo succeeds, so the tool never runs
    "printf x > f && cat f",
    "printf samtools > f && grep -q samtools f",  # the tool's name is only a pattern
    "echo checking && command -v samtools",
])
def test_a_check_that_runs_nothing_past_its_echoes_is_still_refused(check):
    why = H.evidence_shape_violation(check, "samtools")
    assert why and "only echoes a string" in why


def test_the_same_check_is_judged_the_same_with_or_without_a_first_word():
    check = f"{FASTA} > in.fa && samtools faidx in.fa"
    assert H.evidence_shape_violation(check, "samtools") is None
    assert H.evidence_shape_violation(f"cd /tmp && {check}", "samtools") is None


def test_a_command_the_package_ships_counts_past_the_echoes():
    check = "printf 'x\\n' > in.txt && gcloud --version"
    assert "only echoes" in H.evidence_shape_violation(check, "google-cloud-sdk")
    assert H.evidence_shape_violation(check, "google-cloud-sdk", ["gcloud"]) is None
    # before the image is built the package's commands are not known: only the echoes are judged
    assert H.evidence_shape_violation(check, "google-cloud-sdk", require_tool_token=False) is None
    assert "only echoes" in H.evidence_shape_violation("echo gcloud", "google-cloud-sdk",
                                                       require_tool_token=False)


def test_evidence_for_no_tool_is_held_to_the_same_rule():
    assert "only echoes" in H.evidence_shape_violation("echo ok")
    assert "only echoes" in H.evidence_shape_violation("echo ok && test -f /opt/x/run.py")
    assert H.evidence_shape_violation("echo ok > in.txt && python /opt/x/run.py --version in.txt") is None


@pytest.mark.parametrize("ex, rest", [
    ("echo a && tool x", "tool x"),
    ("echo a; printf b > f; tool x", "tool x"),
    ("printf a | tool -", "tool -"),
    ("echo a || tool x", "echo a || tool x"),
    ("echo a", "echo a"),
    ("echo 'a && b' && tool x", "tool x"),
    ('echo "a \\" ; b" ; tool x', "tool x"),
    ("echo a 2>&1 && tool x", "tool x"),
    ("echo a >| f && tool x", "tool x"),
    ("tool x && echo a", "tool x && echo a"),
])
def test_what_is_left_past_the_echoes(ex, rest):
    assert H._past_echoes(ex) == rest


# ── a pipe into the tool ─────────────────────────────────────────────────────

@pytest.mark.parametrize("check, last", [
    ("samtools --version | head -1", "head"),
    ("samtools --version 2>&1 | grep -q samtools", "grep"),
    ("samtools view x | grep y || samtools --version", "grep"),
    (f"{FASTA} | samtools faidx - | head -1", "head"),
    (f"{FASTA} | head -1", "head"),
])
def test_a_pipe_out_of_the_tool_is_refused_and_names_the_stage_that_decides(check, last):
    why = H.evidence_shape_violation(check, "samtools")
    assert why and "pipes into another command" in why
    assert f"reports `{last}`, not the tool" in why


def test_a_pipe_into_another_program_named_like_the_tool_s_argument_is_still_refused():
    why = H.evidence_shape_violation("cat samtools.txt | wc -l", "samtools")
    assert why and "reports `wc`, not the tool" in why
