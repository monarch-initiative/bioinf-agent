"""The README's example is a captured run, and the texts that teach it are one example.

`scripts/readme_example.py` runs `examples/mapped_reads/description.yaml` through the
server's own tools and keeps what came back under `examples/mapped_reads/captured/`; the
README's example section is rendered from those files. Pinned here, with no Docker and
no test data on disk:

  * the README section is exactly what the captured files render, so neither is edited
    without the other;
  * the description the example runs passes the checker, so a change to the grammar
    cannot leave the README teaching a description the server refuses;
  * `build_pipeline`'s own description teaches the same pipeline: the same stages,
    commands, outputs, columns, params and results;
  * no path of the machine that captured the run is in a captured file.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("readme_example", ROOT / "scripts" / "readme_example.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["readme_example"] = mod
    spec.loader.exec_module(mod)
    return mod


rx = _load()


def _taught_example(doc: str) -> dict:
    """The description `build_pipeline`'s own text shows, parsed."""
    lines = doc.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "name: mapped_reads")
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = []
    for line in lines[start:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        block.append(line[indent:])
    return yaml.safe_load("\n".join(block))


def test_the_readme_section_is_what_the_captured_run_renders():
    assert rx.readme_section((ROOT / "README.md").read_text()) == rx.render_block(), (
        "README.md's example section and examples/mapped_reads/captured/ disagree: run "
        "scripts/readme_example.py to capture again, never edit the section by hand")


def test_the_description_the_example_runs_passes_the_checker(tmp_path):
    from agent.skills import pipeline_description as pd

    desc = rx.description(str(tmp_path))
    for row in desc["samples"]["rows"]:
        for column in ("r1", "r2"):
            reads = Path(row[column])
            reads.parent.mkdir(parents=True, exist_ok=True)
            reads.write_text("@r\nA\n+\nI\n")
    index = Path(desc["params"]["index"]["prefix"])
    index.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".bwt"):
        Path(f"{index}{suffix}").write_text("x")

    assert pd.check(pd.parse(desc)) == []


def test_the_tool_description_teaches_the_pipeline_the_example_runs():
    from agent.mcp_tools import pipeline_tools

    taught = _taught_example(pipeline_tools.build_pipeline.__doc__)
    run = yaml.safe_load(rx.DESCRIPTION.read_text())

    def rows(desc):                      # the file columns differ by design: /data/… against the test data
        return [{k: v for k, v in r.items() if k not in ("r1", "r2")} for r in desc["samples"]["rows"]]

    def kinds(desc):                     # each param's kind; a value param in full
        return {name: (spec if "value" in spec else sorted(spec)) for name, spec in desc["params"].items()}

    assert taught["name"] == run["name"]
    assert taught["samples"]["columns"] == run["samples"]["columns"]
    assert rows(taught) == rows(run)
    assert kinds(taught) == kinds(run)
    assert list(taught["stages"]) == list(run["stages"]) and taught["stages"] == run["stages"]
    assert taught["results"] == run["results"]


def test_no_path_of_the_capturing_machine_is_in_a_captured_file():
    texts = {p.name: p.read_text() for p in sorted(rx.CAPTURED.iterdir()) if p.is_file()}
    texts["README section"] = rx.readme_section((ROOT / "README.md").read_text())
    assert set(texts) >= {"session.txt", "tree.txt", "mapped_reads.tsv", "main.nf"}
    for name, text in texts.items():
        assert not re.search(r"/(Users|home)/\w", text), f"{name} carries a home-directory path"
