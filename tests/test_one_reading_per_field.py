"""Once a field has a designated reader, nothing else may read it raw.

This codebase's most expensive recurring defect is one fact spelled out in N places and
drifting in N-1: a field read two different ways, a three-state fact flattened to a bool
on one page and not on another, a legacy spelling one reader forgot. A paragraph in the
docs does not find the next instance. This does.

The rule is mechanical and narrow: a field listed in OWNED_BY has one reader, and any
other module in agent/ that reads it directly must appear in ALLOWED with a stated
reason. Writing is untouched — producers must write these fields, and forbidding that
would be nonsense. Only READS are the drift surface, because a read is where a second
interpretation gets invented.

An entry in ALLOWED is not a defeat. Several are correct: passing a whole sub-record
through to a payload, or quoting the publisher's own words. What the allowlist buys is
that each one was LOOKED AT and its reason written down, instead of being
indistinguishable from the next silent copy.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parent.parent / "agent"

#: field name -> the ONE function in agent/models/core_data.py that reads it.
OWNED_BY = {
    # The legacy `gated` spelling is the reason the leaf exists: a record carrying only
    # that key must not pass the licence firewall by default.
    "license_gated":      "record_is_gated",
    "gated":              "record_is_gated",
    # `license` has two natural readers — the resolver classifying a registry's published
    # string, and the contract classifying one observed in the shipped image — and the
    # reading is a keyword match, the single easiest thing to re-spell as
    # `"commercial" in lic`. A tool that is commercial at freeze and free at resolve is
    # the drift this prevents.
    "license":            "license_disposition",
}

#: "<path>:<field>" -> why reading it raw here is correct.
#: Every entry is a claim someone checked. Adding one without a reason defeats the lint.
ALLOWED = {
    "mcp_tools/freeze_tools.py:license_gated":
        "Reads a pipeline DRAFT, not an EnvCache record. Drafts are written only by "
        "patch_pipeline, which writes the canonical key — the legacy `gated` spelling "
        "the leaf exists to absorb has never appeared in a draft.",
    "skills/env_recipe.py:license_gated":
        "Reads back a recipe dict this same module wrote ~20 lines earlier with the "
        "canonical key. A closed loop, so there is no second spelling to absorb.",
    "skills/resolver.py:license":
        "Several reads, none of them an interpretation. probe_conda / probe_pypi / "
        "probe_cran CAPTURE the string off the registry response into our record (a "
        "producer — the AST cannot see the difference); identity_facts quotes it verbatim "
        "as a fact and hands that same string to the leaf on the next line; the disclosure "
        "quotes it again in the message so the agent sees the registry's own words. All "
        "three probes capture it because reading it from conda alone made the resolver's "
        "only gatedness signal an artifact of which tier happened to win — and a gated "
        "tool is off bioconda BECAUSE it is gated. What must never be re-spelled here is "
        "the CLASSIFICATION, and a sibling test asserts this module holds no copy of the "
        "keyword lists.",
    "skills/attestation.py:license":
        "Passes the observed string through VERBATIM as a purl annotation. An attestation "
        "quotes the publisher's own words so a downstream consumer can apply their own "
        "policy; substituting our three-state reading for the licence text would be this "
        "codebase deciding on their behalf, which is the opposite of what the field is "
        "for. No classification happens here.",
    "skills/env_honesty.py:license":
        "Reads `license` off a row that core_data.restricted_packages ALREADY selected — "
        "quoting the evidence back in the refusal so it names the package and its own "
        "words. Reading the leaf's output is not a second reading of the field; the "
        "selection it depends on happened in the leaf.",
    "skills/package_search.py:license":
        "Two CAPTURES, from the anaconda.org and PyPI responses, straight into the "
        "search_package payload. search_package has surfaced the licence to the agent as "
        "a bare string since long before anything classified it — that is precisely how "
        "novoalign's 'Commercial (requires license for use)' stayed on the wire and "
        "unread. Passing it through is right; deciding what it means here would be the "
        "second reading.",
}


def _raw_reads(path: Path) -> list[tuple[int, str]]:
    """Every `x.get("field")` / `x["field"]` READ of an owned field in one file.

    Store context is skipped: `d["license_gated"] = True` is a producer writing, which
    is exactly what should keep happening.
    """
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError:                                    # pragma: no cover
        return []
    found = []
    for n in ast.walk(tree):
        field = None
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "get" and n.args
                and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, str)):
            field = n.args[0].value
        elif (isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load)
              and isinstance(n.slice, ast.Constant)
              and isinstance(n.slice.value, str)):
            field = n.slice.value
        if field in OWNED_BY:
            found.append((n.lineno, field))
    return found


def _files() -> list[Path]:
    # core_data.py is where the leaves live; models/ declares the fields.
    return sorted(p for p in AGENT.rglob("*.py")
                  if p.name != "core_data.py" and "__pycache__" not in p.parts)


@pytest.mark.parametrize("path", _files(), ids=lambda p: p.name)
def test_no_module_reads_an_owned_field_without_going_through_its_leaf(path):
    rel = str(path.relative_to(AGENT))
    offenders = [(ln, f) for ln, f in _raw_reads(path)
                 if f"{rel}:{f}" not in ALLOWED]
    assert not offenders, (
        "\n".join(
            f"  {rel}:{ln} reads {f!r} directly — go through "
            f"core_data.{OWNED_BY[f]}()" for ln, f in offenders)
        + "\n\nThis field has ONE designated reader. Every time a second reading of a "
          "shared fact has been written in this codebase it eventually disagreed with "
          "the first, and the copy that disagreed was the one facing the user.\n"
          "If the raw read is genuinely right here (a pass-through, or a sibling key "
          "the leaf does not answer), add 'path:field' to ALLOWED in this file WITH "
          "the reason.")


def test_every_owned_field_actually_has_its_leaf():
    """A registry pointing at a function that no longer exists silently protects
    nothing — the same failure the invariant roster lint exists to catch."""
    from agent.models import core_data
    for field, leaf in sorted(OWNED_BY.items()):
        assert callable(getattr(core_data, leaf, None)), (
            f"OWNED_BY maps {field!r} to core_data.{leaf}(), which does not exist. "
            f"Either the leaf was renamed (update this map) or it was deleted (and "
            f"every caller has quietly gone back to its own reading).")


def test_the_allowlist_has_no_stale_entries():
    """An exemption for a read that no longer exists is a licence sitting open for the
    next person who writes one at that path."""
    live = {f"{p.relative_to(AGENT)}:{f}" for p in _files() for _, f in _raw_reads(p)}
    stale = sorted(set(ALLOWED) - live)
    assert not stale, (
        f"ALLOWED exempts reads that are no longer there: {stale}. Drop them — an "
        f"exemption nobody needs is one nobody re-examines.")


def test_the_lint_catches_a_planted_copy(tmp_path):
    """A lint nobody has seen fire is a lint nobody knows the shape of."""
    f = tmp_path / "sneaky.py"
    f.write_text('def verdict(record):\n'
                 '    return "gated" if record.get("license_gated") else "free"\n')
    assert _raw_reads(f) == [(2, "license_gated")]

    ok = tmp_path / "fine.py"
    ok.write_text('def verdict(record):\n'
                  '    d = {}\n'
                  '    d["license_gated"] = True      # a WRITE, not a read\n'
                  '    return record_is_gated(record)\n')
    assert _raw_reads(ok) == [], "a producer writing the field must not be flagged"
