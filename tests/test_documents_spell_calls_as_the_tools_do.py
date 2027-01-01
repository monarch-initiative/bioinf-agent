"""A call spelled in a document a reader starts from uses the tool's own argument names.

The README, CLAUDE.md, the server's instructions, `docs/*.md` and every tool's own
description are read for calls written out (`upload(project_name, compute_env_name, …)`).
In each, a `name=` must be a parameter of that tool, and a bare word standing in an
argument's place must be the name of the parameter in that place. A value (a quoted
string, a number, a list, `<a placeholder>`, `…`) is not judged.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = [ROOT / "README.md", ROOT / "CLAUDE.md", ROOT / "agent" / "operator_instructions.md",
             *sorted((ROOT / "docs").glob("*.md"))]

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_KEYWORD = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_ELLIPSES = {"…", "..."}


def _arguments(text: str, start: int) -> list[str] | None:
    """The top-level arguments of a call whose `(` is just before `start`; None when the
    paragraph ends before the call closes."""
    open_brackets: list[str] = []
    quote, parts, current = "", [], ""
    for i in range(start, len(text)):
        c = text[i]
        if quote:
            current += c
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote, current = c, current + c
        elif c in _CLOSERS:
            open_brackets.append(_CLOSERS[c])
            current += c
        elif open_brackets and c == open_brackets[-1]:
            open_brackets.pop()
            current += c
        elif c == ")" and not open_brackets:
            return [part.strip() for part in [*parts, current] if part.strip()]
        elif c == "," and not open_brackets:
            parts.append(current)
            current = ""
        elif text.startswith("\n\n", i):
            return None
        else:
            current += c
    return None


def wrong_names(text: str, tools: dict[str, list[str]]) -> list[str]:
    """One line per call in `text` that names an argument the tool does not have."""
    call = re.compile(r"(?<![A-Za-z0-9_.])(" + "|".join(sorted(map(re.escape, tools), key=len, reverse=True)) + r")\(")
    found = []
    for match in call.finditer(text):
        tool, params = match.group(1), tools[match.group(1)]
        args = _arguments(text, match.end())
        problems, in_place = [], True
        for position, arg in enumerate(args or []):
            keyword = _KEYWORD.match(arg)
            if keyword:
                if keyword.group(1) not in params:
                    problems.append(f"`{keyword.group(1)}=` is not one of its arguments")
            elif arg in _ELLIPSES:
                in_place = False
            elif _WORD.match(arg):
                expected = params[position] if in_place and position < len(params) else None
                if arg not in params or (in_place and arg != expected):
                    problems.append(f"`{arg}` stands where `{expected}` is" if expected else f"`{arg}` is not one of its arguments")
        if problems:
            line = text.count("\n", 0, match.start()) + 1
            found.append(f"line {line}: {tool}({', '.join(args)}): {'; '.join(problems)} "
                         f"(its arguments: {', '.join(params)})")
    return found


@pytest.fixture(scope="module")
def served() -> list:
    from agent.mcp_server import mcp
    return asyncio.run(mcp.list_tools())


@pytest.fixture(scope="module")
def tools(served) -> dict[str, list[str]]:
    return {t.name: list((t.parameters or {}).get("properties", {})) for t in served}


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_a_document_spells_each_call_with_the_tools_own_argument_names(document, tools):
    assert wrong_names(document.read_text(), tools) == []


def test_every_tool_description_spells_each_call_with_the_tools_own_argument_names(served, tools):
    wrong = {t.name: found for t in served if (found := wrong_names(t.description or "", tools))}
    assert wrong == {}


def test_the_documents_and_descriptions_do_spell_calls(served, tools):
    """The reading finds the calls: a pattern that matched nothing would pass everything."""
    spelled = re.compile(r"(?<![A-Za-z0-9_.])(" + "|".join(map(re.escape, tools)) + r")\([^)\n]")
    assert [document.name for document in DOCUMENTS[:3]] == ["README.md", "CLAUDE.md", "operator_instructions.md"]
    assert all(spelled.search(document.read_text()) for document in DOCUMENTS[:3])
    assert sum(1 for t in served if spelled.search(t.description or "")) >= 10


# ── the reading itself ───────────────────────────────────────────────────────

TOOLS = {"upload": ["project_name", "compute_env_name", "local_path", "remote_abs_path", "background"],
         "freeze": ["env_name", "tools", "pipeline_id", "evidence"]}


@pytest.mark.parametrize("text", [
    "`upload(project_name, compute_env_name, local_path, remote_abs_path)`",
    "upload(project_name, compute_env_name, '/a/b, c', remote_abs_path=<a path there>, background=True)",
    'freeze(env_name, tools=["samtools=1.21"], evidence={"samtools": "samtools view -c (x)"})',
    "freeze(env_name, tools=[samtools, bwa, bcftools], evidence={a: x, b: y, c: z})",
    'upload(project_name, compute_env_name, "one, two, three", remote_abs_path)',
    "freeze(…, pipeline_id=…) and freeze(..., evidence={…})",
    "freeze(…, tools) carries the draft's id",
    "a transfer.upload(project, env) inside the code, and my_upload(project) elsewhere",
    "an upload (project, env) with a space is prose, and so is upload without a call",
    "freeze(env_name == 'x')",
])
def test_a_call_in_the_tools_own_words_is_accepted(text):
    assert wrong_names(text, TOOLS) == []


@pytest.mark.parametrize("text, says", [
    ("upload(project, env, local_path, remote_abs_path)",
     ["`project` stands where `project_name` is; `env` stands where `compute_env_name` is"]),
    ("upload(project_name, compute_env_name, remote_abs_path, local_path)",
     ["`remote_abs_path` stands where `local_path` is; `local_path` stands where `remote_abs_path` is"]),
    ("freeze(env_name, tools=[…], accelerator=…)", ["`accelerator=` is not one of its arguments"]),
    ("freeze(…, draft)", ["`draft` is not one of its arguments"]),
    ("freeze(env_name, tools, pipeline_id, evidence, more)", ["`more` is not one of its arguments"]),
    ("first line\n\nthen `freeze(name,\n tools=[1, 2])`", ["line 3: freeze(name, tools=[1, 2]): `name` stands where `env_name` is"]),
])
def test_a_call_with_a_name_the_tool_does_not_have_is_named(text, says):
    found = wrong_names(text, TOOLS)
    assert len(found) == len(says) and all(expected in line for expected, line in zip(says, found)), found
    assert all("(its arguments: " in line for line in found)


def test_a_call_cut_off_by_the_end_of_its_paragraph_is_not_judged():
    assert wrong_names("the tool `upload(` takes a path\n\nand elsewhere project, env)", TOOLS) == []
