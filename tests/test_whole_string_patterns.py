"""A pattern written `^…$` means the whole string, and `.match` does not hold it to that:
`$` also matches before a final newline, so `"/work/run\\n"` passed a path check and went
on to name a directory. Every pattern anchored at both ends is matched with `.fullmatch`."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent.skills import cluster_jobs, cluster_modules, workflow_render

AGENT = Path(__file__).resolve().parents[1] / "agent"
_DEFINED = re.compile(r"""^\s*(\w+)\s*=\s*_?re\.compile\(\s*r?f?r?(["'])\^.*\$\2""", re.M)
_INLINE = re.compile(r"""\b_?re\.match\(\s*r?f?r?(["'])\^[^"']*\$\1""")


def test_no_pattern_anchored_at_both_ends_is_matched_as_a_prefix():
    texts = {p: p.read_text() for p in sorted(AGENT.rglob("*.py"))}
    names = {m.group(1) for text in texts.values() for m in _DEFINED.finditer(text)}
    assert len(names) > 20, f"the scan no longer finds the patterns it is about: {sorted(names)}"
    use = re.compile(r"\b(" + "|".join(sorted(names)) + r")\.match\(")
    found = [f"{p.relative_to(AGENT.parent)}:{no}: {line.strip()}"
             for p, text in texts.items() for no, line in enumerate(text.splitlines(), 1)
             if use.search(line) or _INLINE.search(line)]
    assert not found, "match these with .fullmatch (`$` lets a final newline through):\n" + "\n".join(found)


@pytest.mark.parametrize("check", [
    lambda: cluster_jobs._validate_job_id("12345\n"),
    lambda: workflow_render._check_safe_token("partition", "general\n"),
    lambda: workflow_render._check_module("nextflow_module", "nextflow/25.04.7\n"),
    lambda: workflow_render._check_email("someone@example.org\n"),
    lambda: cluster_modules.validate_pattern("nextflow\n"),
], ids=["job id", "token", "module", "email", "module pattern"])
def test_a_value_with_a_final_newline_is_refused(check):
    with pytest.raises(ValueError):
        check()


def test_a_path_with_a_final_newline_never_reaches_ssh(monkeypatch):
    monkeypatch.setattr(cluster_jobs.subprocess, "run", lambda *a, **kw: pytest.fail("ssh was reached"))
    out = cluster_jobs.remote_paths_exist({"host": "h.example.edu", "user": "u"}, ["/work/run\n"])
    assert (out["outcome"], out["code"]) == ("refused", "cluster.unsafe_input_path"), out
