"""A module binds each of its top-level names once.

A second `NAME = …` further down a module replaces the first without a word, and every
reader of the first then reads the second. The ENV report's module did that with its table
of words for a check that ran the tool or only found it: a later table of the same name
replaced it, and the Tools table printed the bare label where the sentence was meant.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULES = sorted(p for d in ("agent", "scripts") for p in (ROOT / d).rglob("*.py"))


def _bound_twice(source: str) -> list[str]:
    seen: set[str] = set()
    twice: list[str] = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            names = [node.target.id]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        else:
            names = []
        for name in names:
            if name in seen:
                twice.append(f"{name} (line {node.lineno})")
            seen.add(name)
    return twice


def test_the_check_sees_a_second_binding():
    assert _bound_twice("A = 1\ndef f(): pass\nA = 2\n") == ["A (line 3)"]
    assert _bound_twice("A = 1\ndef A(): pass\n") == ["A (line 2)"]
    assert _bound_twice("A: int = 1\nB = 2\nA: int\n") == []


@pytest.mark.parametrize("module", MODULES, ids=lambda p: str(p.relative_to(ROOT)))
def test_no_module_binds_a_top_level_name_twice(module):
    assert _bound_twice(module.read_text()) == []


def test_the_env_report_says_what_a_check_showed_in_words():
    from agent.skills.env_report_html import _evidence_cell
    ran = _evidence_cell({"tool": "odd", "check": "odd --version", "rc": 0, "passed": True, "out": "odd 1.0"}, "odd")
    found = _evidence_cell({"tool": "odd", "check": "command -v odd", "rc": 0, "passed": True,
                            "out": "/usr/local/bin/odd"}, "odd")
    assert "ran in the shipped image" in ran
    assert "found present in the shipped image" in found and "not exercised" in found
