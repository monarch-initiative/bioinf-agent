"""The `{UPPER_SNAKE}` placeholder grammar has ONE home: `core_data.SLOT_RE` and
`core_data.slots_in`. The record, the Nextflow renderer, the pipeline page and the proof
all read it from there; a second spelling is how two readers of one command come to
disagree about which placeholders it holds.
"""
from __future__ import annotations

from pathlib import Path

from agent.models import core_data as CD

AGENT = Path(__file__).resolve().parent.parent / "agent"


def test_no_module_but_core_data_spells_the_slot_grammar():
    """The regex literal exists once; every other module imports it."""
    literal = CD.SLOT_RE.pattern
    offenders = [str(p.relative_to(AGENT)) for p in AGENT.rglob("*.py")
                 if p.name != "core_data.py" and literal in p.read_text()]
    assert offenders == [], f"the placeholder grammar is spelled outside core_data in {offenders}"


def test_slots_in_keeps_first_occurrence_order_without_duplicates():
    assert CD.slots_in("a {B} {A} {B} {out} {C_1}") == ["B", "A", "C_1"]
