"""A frozen environment's files are written whole, and its record is registered last.

The cache entry is what makes a request frozen: the next call for it is answered from
the cache and writes nothing. So a process that dies as a freeze ends (with auto-reload
on, the server exits within seconds of a code change) must leave a request that is not
frozen yet, each file whole or absent, and never a registered environment whose recipe
is cut short or missing. `freeze.commit` is that ending, and both freeze paths end in it.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from agent.skills import freeze
from agent.skills import freeze_from_image as F
from agent.skills import workspace
from agent.skills.freeze import EnvCache
from env_records import env_record
from freeze_fixtures import FakeCache, mock_docker

AGENT = Path(__file__).resolve().parents[1] / "agent"


class Died(BaseException):
    """The process ending: nothing that catches Exception sees it."""


def _hidden(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith("."))


# ── one file, whole or not at all ────────────────────────────────────────────

def test_a_file_is_written_whole_and_nothing_is_left_beside_it(tmp_path):
    freeze.write_whole(tmp_path / "a.recipe.yaml", "name: a\n")
    assert (tmp_path / "a.recipe.yaml").read_text() == "name: a\n"
    assert [p.name for p in tmp_path.iterdir()] == ["a.recipe.yaml"]


@pytest.mark.parametrize("dies_in", ["replace", "fsync"])
def test_a_write_that_dies_keeps_the_earlier_file(tmp_path, monkeypatch, dies_in):
    target = tmp_path / "a.recipe.yaml"
    target.write_text("the earlier recipe\n")

    beside = []

    def die(*args, **kwargs):
        beside.extend(p.name for p in tmp_path.iterdir() if p != target)
        raise Died()
    monkeypatch.setattr(freeze.os, dies_in, die)
    with pytest.raises(Died):
        freeze.write_whole(target, "half of the new")
    assert target.read_text() == "the earlier recipe\n" and [p.name for p in tmp_path.iterdir()] == [target.name]
    # while it is being written the new text sits in one hidden file, not under a record's name
    (name,) = beside
    assert name.startswith(".a.recipe.yaml.") and name.endswith(".tmp")


def test_a_first_write_that_fails_leaves_no_file(tmp_path, monkeypatch):
    def full(fd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(freeze.os, "fsync", full)
    with pytest.raises(OSError):
        freeze.write_whole(tmp_path / "a.ENV.html", "<html>")
    assert list(tmp_path.iterdir()) == []


def test_a_written_file_has_the_permissions_of_any_new_file(tmp_path):
    (tmp_path / "plain.txt").write_text("x")
    freeze.write_whole(tmp_path / "whole.txt", "x")
    mode = lambda name: (tmp_path / name).stat().st_mode & 0o777
    assert mode("whole.txt") == mode("plain.txt")


def test_text_is_written_as_utf8(tmp_path):
    freeze.write_whole(tmp_path / "a.recipe.md", "µ — é · 1")
    assert (tmp_path / "a.recipe.md").read_bytes() == "µ — é · 1".encode("utf-8")


def test_the_cache_is_written_the_same_way(tmp_path, monkeypatch):
    cache = EnvCache(tmp_path / "store" / "_env_cache.json")
    cache._save({"k": {"name": "first"}})
    monkeypatch.setattr(freeze.os, "replace", lambda *a: (_ for _ in ()).throw(Died()))
    with pytest.raises(Died):
        cache._save({"k": {"name": "second"}})
    assert cache._load() == {"k": {"name": "first"}} and _hidden(tmp_path / "store") == []


# ── the files, then the record ───────────────────────────────────────────────

FILES = [("env_report", "a.ENV.html", lambda: "<html>a</html>"),
         ("attestation", "a.attestation.json", lambda: "{}"),
         ("recipe", "a.recipe.yaml", lambda: "name: a\n"),
         ("recipe_md", "a.recipe.md", lambda: "# a\n")]
NAMES = sorted(name for _label, name, _render in FILES)


class Watching(FakeCache):
    """A cache that notes which files were on disk when it was asked to register."""
    def __init__(self, folder: Path):
        super().__init__()
        self.folder, self.on_disk_at_register = folder, None

    def register(self, key, record, write=None):
        if write is not None:
            write()
        self.on_disk_at_register = sorted(p.name for p in self.folder.iterdir())
        super().register(key, record)


def test_every_file_is_on_disk_when_the_record_is_registered(tmp_path):
    cache = Watching(tmp_path)
    paths = freeze.commit(cache, "key", {"name": "a"}, tmp_path, FILES)
    assert cache.on_disk_at_register == NAMES and cache.registered == {"key": {"name": "a"}}
    assert paths == {label: str(tmp_path / name) for label, name, _render in FILES}
    assert (tmp_path / "a.recipe.yaml").read_text() == "name: a\n"


def test_a_file_that_cannot_be_rendered_says_so_and_the_record_is_still_registered(tmp_path):
    def broken():
        raise ValueError("no such field")
    files = [FILES[0], ("recipe", "a.recipe.yaml", broken), FILES[3]]
    cache = FakeCache()
    paths = freeze.commit(cache, "key", {"name": "a"}, tmp_path, files)
    assert paths["recipe"] == "(recipe render failed: ValueError('no such field'))"
    assert paths["env_report"] == str(tmp_path / "a.ENV.html") and paths["recipe_md"] == str(tmp_path / "a.recipe.md")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.ENV.html", "a.recipe.md"]
    assert cache.registered == {"key": {"name": "a"}}


def test_a_freeze_that_dies_between_two_files_is_not_frozen_and_the_next_one_completes_it(tmp_path, monkeypatch):
    cache = EnvCache(tmp_path / "_env_cache.json")
    env_dir = tmp_path / "a"
    env_dir.mkdir()
    record = env_record(name="a", shipped_binaries=[], tool_identities=[])
    write_whole, written = freeze.write_whole, []

    def dies_on_the_third(path, text):
        if path.parent == env_dir:      # the cache's own file is written as ever
            if len(written) == 2:
                raise Died()
            written.append(path.name)
        write_whole(path, text)
    monkeypatch.setattr(freeze, "write_whole", dies_on_the_third)
    with pytest.raises(Died):
        freeze.commit(cache, "key", record, env_dir, FILES)
    assert cache.lookup("key") is None, "a request whose files are not all written is not frozen"
    assert sorted(p.name for p in env_dir.iterdir()) == ["a.ENV.html", "a.attestation.json"]
    assert (env_dir / "a.attestation.json").read_text() == "{}"

    monkeypatch.setattr(freeze, "write_whole", write_whole)
    freeze.commit(cache, "key", record, env_dir, FILES)
    assert cache.lookup("key")["name"] == "a" and sorted(p.name for p in env_dir.iterdir()) == NAMES


# ── both freeze paths end there ──────────────────────────────────────────────

def test_an_adopted_image_has_its_four_files_when_it_is_registered(tmp_path, monkeypatch):
    mock_docker(monkeypatch)
    cache = Watching(tmp_path)
    out = F.freeze_from_image(
        image="ghcr.io/org/talos@sha256:abc", name="talos_authors", version="11.0.0",
        tools=[{"name": "talos", "evidence": "python -m talos --help"}],
        build_method="adopt-image", env_cache=cache, env_dir=tmp_path)
    assert out["outcome"] == "proven", out
    assert cache.on_disk_at_register == sorted(f"talos_authors{suffix}" for suffix in workspace.ENV_RECORD_SUFFIXES)
    assert {out[label] for label in ("env_report", "attestation", "recipe", "recipe_md")} == {
        str(tmp_path / name) for name in cache.on_disk_at_register}


def _calls(attr: str):
    """(module, enclosing function, receiver) of every `<receiver>.<attr>(…)` call in agent/."""
    for path in sorted(AGENT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for func in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            for node in ast.walk(func):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == attr:
                    yield str(path.relative_to(AGENT)), func.name, ast.unparse(node.func.value)


def test_only_the_commit_registers_a_record_in_the_cache():
    registers = {(module, func) for module, func, receiver in _calls("register") if "cache" in receiver.lower()}
    assert registers == {("skills/freeze.py", "commit")}, registers
    committed = {module for module, _func, receiver in _calls("commit") if receiver.endswith("_freeze")}
    assert committed == {"mcp_tools/freeze_tools.py", "skills/freeze_from_image.py"}


def test_no_record_file_is_written_in_place():
    """The four files beside a record go through `write_whole`: none is opened for writing
    under its own name by the server's code."""
    in_place = [(module, func, receiver) for module, func, receiver in _calls("write_text")
                if any(suffix in receiver for suffix in workspace.ENV_RECORD_SUFFIXES)]
    assert in_place == []
