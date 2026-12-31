"""A check that only found the tool is recorded as one that found it.

The default check of a tool installed from a release, from source or as a script tries
the usual flags and ends by falling back to a PATH lookup
(`bwa --help || bwa --version || bwa -h || command -v bwa`). Read as one command it names
the tool as a command word, so it was recorded as a run, also when nothing but the lookup
passed: for a tool that knows none of those flags, and for one that cannot start at all.

A build now runs such a check in its two parts. The part before the lookup decides when
it passes. The lookup is asked only when the tool started and ended by itself, and is
then the check the row records, with what was tried beside it. A tool the shell could not
start, a tool a signal killed, a wrapper whose program died and a check that timed out
fail the row.
"""
from __future__ import annotations

import pytest

from agent.skills import env_build as eb
from agent.skills import env_honesty as H
from agent.skills import install_commands as ic
from agent.skills.env_report_html import _evidence_cell, _found_only_tools

FLAGS = "odd --help >/dev/null 2>&1 || odd --version >/dev/null 2>&1 || odd -h >/dev/null 2>&1"
LOOKUP = "command -v odd"
DEFAULT = f"{FLAGS} || {LOOKUP}"


# ── which checks end in a lookup ─────────────────────────────────────────────

@pytest.mark.parametrize("check, parts", [
    (DEFAULT, (FLAGS, LOOKUP)),
    ("foo --version 2>&1 || foo version 2>&1 || command -v foo", ("foo --version 2>&1 || foo version 2>&1", "command -v foo")),
    ("foo --version || which foo", ("foo --version", "which foo")),
    ("{ foo --x; } || command -v 'my tool' >/dev/null 2>&1", ("{ foo --x; }", "command -v 'my tool' >/dev/null 2>&1")),
    # not an ending: more follows the lookup, or the lookup is not what the check falls back to
    ("foo --version || command -v foo && foo --go", ("", "")),
    ("foo --version || command -v foo; echo done", ("", "")),
    ("command -v foo && java -version", ("", "")),
    # the last `||` is not at the top of the command
    ('bash -c "foo --version || command -v foo"', ("", "")),
    ("( foo --version || command -v foo )", ("", "")),
    # nothing to split
    ("command -v foo", ("", "")),
    ("|| command -v foo", ("", "")),
    ("foo --version", ("", "")),
    ("foo --version || true", ("", "")),
    ("", ("", "")),
])
def test_a_check_ends_in_a_lookup_only_when_the_lookup_is_what_it_falls_back_to(check, parts):
    assert H.lookup_ending(check) == parts


@pytest.mark.parametrize("rc, may", [
    (1, True), (2, True), (123, True), (255, True),       # the tool ran and ended by itself
    (0, False),                                           # nothing to answer for
    (126, False), (127, False),                           # the shell could not start it
    (129, False), (137, False), (139, False), (192, False),  # a signal killed it
    (124, False), (125, False), (None, False), ("1", False),  # timed out, or never ran
])
def test_the_lookup_answers_only_for_a_tool_that_ran_and_ended_by_itself(rc, may):
    assert H.lookup_may_answer(rc) is may
    assert H.lookup_may_answer(rc, "usage: odd <in>") is may


@pytest.mark.parametrize("out", [
    "/usr/local/bin/odd: line 3:    12 Segmentation fault      (core dumped) odd.real --help",
    "/usr/local/bin/odd: line 2:     7 Killed                  java -jar /opt/odd.jar",
    "Illegal instruction",
])
def test_the_lookup_does_not_answer_for_a_wrapper_whose_program_died(out):
    assert H.lookup_may_answer(1, out) is False


@pytest.mark.parametrize("spec", [
    ic.release_binary("odd", "https://example.org/odd"),
    ic.local_artifact("odd", "odd"),
    ic.source("odd", "https://example.org/odd.git"),
    ic.cargo("odd"),
    ic.go("odd", "example.org/x/odd"),
    ic.script_repo("odd", "https://example.org/odd.git"),
], ids=["release_binary", "local_artifact", "source", "cargo", "go", "script_repo"])
def test_every_default_that_falls_back_to_a_lookup_is_one_the_build_takes_apart(spec):
    before, lookup = H.lookup_ending(spec["evidence"])
    assert lookup == "command -v odd"
    assert before and "command -v" not in before
    assert H.evidence_kind(before, "odd") == H.EVIDENCE_RAN
    assert H.evidence_kind(lookup, "odd") == H.EVIDENCE_FOUND
    assert H.evidence_shape_violation(lookup, "odd") is None


# ── what the build records ───────────────────────────────────────────────────

def _build(answers: dict, monkeypatch, *, check=DEFAULT, workdir=""):
    asked, controls = [], []

    class FakeCB:
        platform = "linux/amd64"
        longtail: list = []

        def validate_in_image(self, image, checks, probe_tools=None, workdirs=None):
            asked.append((list(checks), dict(workdirs or {})))
            return {"checks": {c: dict(answers[c]) for c in checks}, "banners": {}}

        def probe_versions(self, image, probes):
            return {}

    def control(platform, command):
        controls.append(command)
        return "discriminating", "stub"
    monkeypatch.setattr("agent.skills.freeze_from_image._evidence_discriminates", control)
    inst = eb.EnvBuild.__new__(eb.EnvBuild)
    inst.cb = FakeCB()
    inst.captured_versions = {}
    inst.verifications = [{"label": "odd (source @ v1)", "tool": "odd", "check": check,
                           "engine_coupled": False, "workdir": workdir}]
    out = inst.verify_in_image("img")
    return out, asked, controls


def test_a_tool_that_answers_a_flag_is_recorded_as_run(monkeypatch):
    out, asked, controls = _build({FLAGS: {"rc": 0, "out": ""}}, monkeypatch)
    (row,) = out["verifications"]
    assert out["success"] is True
    assert (row["check"], row["passed"], row["evidence"]) == (FLAGS, True, "ran")
    assert "not_run" not in row
    assert [checks for checks, _ in asked] == [[FLAGS]], "the lookup was never asked"
    assert controls == [FLAGS]


def test_a_tool_that_knows_none_of_the_flags_is_recorded_as_found(monkeypatch):
    out, asked, controls = _build({FLAGS: {"rc": 1, "out": "usage: odd <in>"},
                                   LOOKUP: {"rc": 0, "out": "/usr/local/bin/odd"}}, monkeypatch)
    (row,) = out["verifications"]
    assert out["success"] is True
    assert (row["check"], row["passed"], row["evidence"]) == (LOOKUP, True, "found")
    assert row["out"] == "/usr/local/bin/odd"
    assert row["not_run"] == {"check": FLAGS, "rc": 1, "out": "usage: odd <in>"}
    assert [checks for checks, _ in asked] == [[FLAGS], [LOOKUP]]
    assert controls == [LOOKUP], "the control experiment is about the check that passed"


@pytest.mark.parametrize("rc", [126, 127, 139, 124, None])
def test_a_tool_that_cannot_run_fails_and_the_lookup_is_never_asked(monkeypatch, rc):
    out, asked, controls = _build({FLAGS: {"rc": rc, "out": "odd: cannot execute binary file"}}, monkeypatch)
    (row,) = out["verifications"]
    assert out["success"] is False
    assert (row["check"], row["passed"], row["rc"]) == (FLAGS, False, rc)
    assert "not_run" not in row
    assert [checks for checks, _ in asked] == [[FLAGS]] and controls == []


def test_a_wrapper_whose_program_died_fails_and_the_lookup_is_never_asked(monkeypatch):
    died = "/usr/local/bin/odd: line 3:    12 Segmentation fault      (core dumped) odd.real"
    out, asked, controls = _build({FLAGS: {"rc": 1, "out": died}}, monkeypatch)
    (row,) = out["verifications"]
    assert out["success"] is False
    assert (row["check"], row["passed"], row["rc"], row["out"]) == (FLAGS, False, 1, died)
    assert "not_run" not in row
    assert [checks for checks, _ in asked] == [[FLAGS]] and controls == []


def test_a_tool_that_is_not_there_either_fails_on_what_was_tried(monkeypatch):
    out, _, _ = _build({FLAGS: {"rc": 1, "out": ""}, LOOKUP: {"rc": 1, "out": ""}}, monkeypatch)
    (row,) = out["verifications"]
    assert out["success"] is False
    assert (row["check"], row["passed"], row["rc"]) == (FLAGS, False, 1) and "not_run" not in row


def test_a_check_with_no_lookup_ending_is_run_and_recorded_whole(monkeypatch):
    check = "odd --version"
    out, asked, _ = _build({check: {"rc": 0, "out": "odd 1.0"}}, monkeypatch, check=check)
    (row,) = out["verifications"]
    assert (row["check"], row["evidence"]) == (check, "ran")
    assert [checks for checks, _ in asked] == [[check]]


def test_the_part_that_is_run_runs_where_the_check_was_to_run(monkeypatch):
    _, asked, _ = _build({FLAGS: {"rc": 0, "out": ""}}, monkeypatch, workdir="/opt/tools/odd")
    assert asked[0] == ([FLAGS], {FLAGS: "/opt/tools/odd"})


# ── what the reader is shown ─────────────────────────────────────────────────

def test_the_report_says_found_and_shows_what_was_tried():
    row = {"label": "odd", "tool": "odd", "check": LOOKUP, "rc": 0, "passed": True,
           "out": "/usr/local/bin/odd", "control": "discriminating",
           "not_run": {"check": FLAGS, "rc": 1, "out": "usage: odd <in>"}}
    cell = _evidence_cell(row, "odd")
    assert "</span> found" in cell and "not exercised" in cell
    assert "it did not pass" in cell and "odd --help" in cell and "(exit 1)" in cell
    assert "</span> ran" not in cell
    assert _found_only_tools({"verifications": [row]}) == ["odd"]


def test_the_report_adds_nothing_to_a_row_that_was_run():
    row = {"label": "odd", "tool": "odd", "check": FLAGS, "rc": 0, "passed": True, "out": ""}
    cell = _evidence_cell(row, "odd")
    assert "</span> ran" in cell and "it did not pass" not in cell and "not exercised" not in cell
