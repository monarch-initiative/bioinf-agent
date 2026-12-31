"""`run_command` mounts what its values name: every absolute path value is visible inside
the image at the path the command names, without a mount argument for each.

Pinned: a file is mounted by its directory, a directory by itself, an index prefix by
the directory its family sits in, and the working directory at its own path; a path
already under a mount adds no second one; a value that is not a path is no mount; a
path that is not here is refused, not mounted. A file reached through a symlinked
directory is seen at the path as written, the directory's real place mounted there;
a file that is itself a link also gets the directory its target is in, so the link
resolves inside the image.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from pipeline_fixtures import ENV_NAME, frozen_envs

from agent import mcp_server as m
from agent.mcp_tools import pipeline_tools as PT


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run_command with the daemon stood in for; the mount computation is real. Returns
    a callable (command, values) -> (answer, mounts the container got), the working
    directory `tmp_path/work`."""
    frozen_envs(monkeypatch)
    monkeypatch.setattr(m, "_check_docker_available", lambda: None)
    seen: dict = {}

    def _fake_run(image, command, mounts=None, workdir=None, platform=None, timeout=None, **kw):
        seen["mounts"] = list(mounts or [])
        return {"returncode": 0, "stdout": "", "stderr": "",
                "resource_usage": {"wall_seconds": 0.01, "peak_rss_mb": 1.0, "max_cpu_percent": 1.0}}
    monkeypatch.setattr(m._docker, "run_in_container", _fake_run)

    def _run(command: str, values: dict):
        out = PT.run_command(ENV_NAME, command, values=values, out_dir=str(tmp_path / "work"))
        return out, seen.get("mounts", [])
    return _run


def _work(tmp_path) -> tuple[str, str]:
    w = str((tmp_path / "work").resolve())
    return (w, w)


def test_a_files_directory_a_directory_and_the_working_directory_are_mounted(run, tmp_path):
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    (script_dir / "run_deseq2.R").write_text("cat(1)")
    counts = tmp_path / "common_data" / "counts"
    counts.mkdir(parents=True)
    out, mounts = run("Rscript {script} {counts} > table.tsv",
                      {"script": str(script_dir / "run_deseq2.R"), "counts": str(counts)})
    assert out["code"] == "command.ran", out
    assert mounts == [(str(script_dir.resolve()), str(script_dir)), (str(counts.resolve()), str(counts)),
                      _work(tmp_path)]


def test_a_path_already_under_a_mount_adds_no_second_mount(run, tmp_path):
    data = tmp_path / "data"
    (data / "reads").mkdir(parents=True)
    (data / "reads" / "r1.fq").write_text("@r")
    out, mounts = run("tool --root {data} {r1}", {"data": str(data), "r1": str(data / "reads" / "r1.fq")})
    assert out["code"] == "command.ran", out
    assert mounts == [(str(data.resolve()), str(data)), _work(tmp_path)]


def test_an_index_prefix_mounts_the_familys_directory(run, tmp_path):
    """`hisat2 -x {index}` names `…/hisat2_chr22_index/chr22`, a prefix of `chr22.1.ht2` …;
    nothing exists at the value itself, and the directory the family sits in is mounted."""
    idx = tmp_path / "common_data" / "hisat2_chr22_index"
    idx.mkdir(parents=True)
    for i in range(1, 9):
        (idx / f"chr22.{i}.ht2").write_text("x")
    out, mounts = run("hisat2 -x {index} -U {reads} -S a.sam", {"index": f"{idx}/chr22", "reads": "a.fq"})
    assert out["code"] == "command.ran", out
    assert mounts == [(str(idx.resolve()), str(idx)), _work(tmp_path)]


def test_a_value_that_is_not_an_absolute_path_is_no_mount(run, tmp_path):
    out, mounts = run("tool -s {stranded} {reads}", {"stranded": "reverse", "reads": "relative/a.fq"})
    assert out["code"] == "command.ran", out
    assert mounts == [_work(tmp_path)]


def test_a_missing_path_is_refused_not_a_mount_to_invent(run, tmp_path):
    (tmp_path / "d").mkdir()
    out, mounts = run("tool {a} {b}", {"a": str(tmp_path / "nowhere" / "x.txt"), "b": str(tmp_path / "d" / "absent.txt")})
    assert out["code"] == "command.path_missing", out
    assert out["error"] == ("value(s) name a path that is not on this machine: "
                            f"['a={tmp_path / 'nowhere' / 'x.txt'}', 'b={tmp_path / 'd' / 'absent.txt'}']")
    assert mounts == []


def test_a_file_reached_through_a_symlinked_directory_is_seen_at_the_path_as_written(run, tmp_path):
    real = tmp_path / "store" / "reads"
    real.mkdir(parents=True)
    (real / "r1.fq").write_text("@r")
    link = tmp_path / "project" / "reads"
    link.parent.mkdir()
    link.symlink_to(real, target_is_directory=True)
    out, mounts = run("tool {reads}", {"reads": str(link / "r1.fq")})
    assert out["code"] == "command.ran", out
    assert out["command"] == f"tool {link / 'r1.fq'}"
    assert mounts == [(str(real.resolve()), str(link)), _work(tmp_path)]


def test_a_file_that_is_itself_a_link_also_gets_its_targets_directory(run, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    (store / "r1.fq").write_text("@r")
    data = tmp_path / "data"
    data.mkdir()
    (data / "r1.fq").symlink_to(store / "r1.fq")
    out, mounts = run("tool {reads}", {"reads": str(data / "r1.fq")})
    assert out["code"] == "command.ran", out
    assert mounts == [(str(data.resolve()), str(data)), (str(store.resolve()), str(store.resolve())), _work(tmp_path)]


def test_a_link_whose_target_is_written_through_a_symlinked_directory_resolves_inside_the_image(run, tmp_path):
    """The link's own text names `alias/r1.fq`, `alias` a link to `store`: inside the image
    the link is followed by that text, so the directory it names must be there at that path."""
    store = tmp_path / "store"
    store.mkdir()
    (store / "r1.fq").write_text("@r")
    alias = tmp_path / "alias"
    alias.symlink_to(store, target_is_directory=True)
    data = tmp_path / "data"
    data.mkdir()
    (data / "r1.fq").symlink_to(alias / "r1.fq")
    out, mounts = run("tool {reads}", {"reads": str(data / "r1.fq")})
    assert out["code"] == "command.ran", out
    seen_at = {c for _, c in mounts}
    target = Path(os.readlink(data / "r1.fq"))
    assert any(target.parent == Path(c) or Path(c) in target.parents for c in seen_at), (target, mounts)
