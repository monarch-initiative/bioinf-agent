"""A command never writes beside its inputs: it runs IN its own directory.

With no `out_dir`, `run_command` gives the command a fresh directory under the scratch
zone as its working directory, inside the frozen image; a named `out_dir` is the working
directory too, created when missing. A relative output lands there, and nothing lands
beside the inputs: a path value's directory is mounted at its own path for the absolute
paths the command names. The answer names the directory, so the agent can pass a file in
it on as a pipeline param. The image the command runs in is the one the record pins.
`run_in_env` (the host env, before a freeze) follows the same rule, except that an
explicit `working_dir` is honoured as the working directory.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pipeline_fixtures import DIGEST, ENV_NAME, ENVS, IMAGE, frozen_envs

from agent import mcp_server as m
from agent.mcp_tools import pipeline_tools as PT
from agent.skills import workspace


def _stub(captured: dict):
    def _run(env_name, command, working_dir=None, timeout=1800, inputs=None, watch_dir=None):
        captured.update(working_dir=working_dir, watch_dir=watch_dir)
        return {"returncode": 0, "stdout": "", "stderr": "", "command": command, "success": True,
                "detected_outputs": [], "inputs": inputs or [], "runtime_seconds": 0.01,
                "resource_usage": {"wall_seconds": 0.01, "peak_rss_mb": 1.0, "max_cpu_percent": 1.0}}
    return _run


def test_run_in_env_defaults_the_same_way_when_given_neither_directory(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(m._env_mgr, "run_in_env", _stub(captured))
    resp = m.run_in_env(env_name="e", command="true")
    assert captured["working_dir"] == captured["watch_dir"]
    assert Path(captured["watch_dir"]).parent == workspace.scratch_dir("step_outputs")
    assert resp["watch_dir"] == captured["watch_dir"]


def test_run_in_env_keeps_a_caller_working_dir_as_the_watched_directory(monkeypatch, tmp_path):
    captured: dict = {}
    monkeypatch.setattr(m._env_mgr, "run_in_env", _stub(captured))
    resp = m.run_in_env(env_name="e", command="true", working_dir=str(tmp_path))
    assert captured == {"working_dir": str(tmp_path), "watch_dir": str(tmp_path)}
    assert resp["watch_dir"] == str(tmp_path)


def test_run_in_env_runs_in_a_named_watch_dir_when_no_working_dir_is_given(monkeypatch, tmp_path):
    captured: dict = {}
    monkeypatch.setattr(m._env_mgr, "run_in_env", _stub(captured))
    m.run_in_env(env_name="e", command="true", watch_dir=str(tmp_path))
    assert captured == {"working_dir": str(tmp_path), "watch_dir": str(tmp_path)}


# ---------------------------------------------------------------------------
# the same rule inside the frozen image
# ---------------------------------------------------------------------------

@pytest.fixture()
def container(monkeypatch):
    """run_command with the daemon stood in for; the working-directory, mount and image
    computation is real (`docker image inspect` answers present unless a test says
    otherwise). Returns a callable (record overrides, **run_command kwargs) → (answer,
    what the container runner was given)."""
    real_image_ready = PT._image_ready
    monkeypatch.setattr(m, "_check_docker_available", lambda: None)
    monkeypatch.setattr(m._docker, "_run", lambda *a, **k: {"returncode": 0, "stdout": "", "stderr": ""})
    seen: dict = {}

    def _fake_run(image, command, mounts=None, workdir=None, platform=None, timeout=None, **kw):
        seen.update(mounts=list(mounts or []), workdir=workdir, image=image)
        return {"returncode": 0, "stdout": "", "stderr": "",
                "resource_usage": {"wall_seconds": 0.01, "peak_rss_mb": 1.0, "max_cpu_percent": 1.0}}
    monkeypatch.setattr(m._docker, "run_in_container", _fake_run)

    def _run(record=None, command="tool", **kw):
        frozen_envs(monkeypatch, {ENV_NAME: {**ENVS[ENV_NAME], **(record or {})}})
        monkeypatch.setattr(PT, "_image_ready", real_image_ready)
        return PT.run_command(ENV_NAME, command, **kw), seen
    return _run


def test_run_command_defaults_to_a_fresh_directory_as_its_cwd(container, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "r1.fq").write_text("@r")
    resp, seen = container(command="tool {reads} > out.txt", values={"reads": str(data / "r1.fq")})
    wd = Path(seen["workdir"])
    assert wd.is_dir() and wd.parent == workspace.scratch_dir("commands").resolve()
    assert wd != data.resolve(), "the data directory is never the working directory"
    assert (str(wd), str(wd)) in seen["mounts"], "the working directory is mounted at its own path"
    assert (str(data.resolve()), str(data)) in seen["mounts"], "the data directory is mounted"
    assert resp["out_dir"] == str(wd)


def test_two_commands_get_two_directories(container):
    first, _ = container(command="true")
    second, _ = container(command="true")
    assert first["out_dir"] != second["out_dir"]


def test_run_command_runs_in_a_named_out_dir(container, tmp_path):
    out = tmp_path / "step_out"
    resp, seen = container(out_dir=str(out))
    assert seen["workdir"] == str(out.resolve()) and out.is_dir(), "created, and the cwd"
    assert resp["out_dir"] == str(out.resolve())


def test_the_no_output_note_names_the_directory_the_command_ran_in(container, tmp_path):
    resp, seen = container(out_dir=str(tmp_path / "o"))
    assert seen["workdir"] in resp["note"]


def test_the_frozen_image_runs_by_the_digest_its_record_pins(container, tmp_path):
    """A tag is a name: it can move, and the daemon has failed to resolve a short one for
    an image it held. The command runs the content the record pins."""
    resp, seen = container()
    assert seen["image"] == DIGEST and resp.get("success"), resp


def test_an_image_built_here_that_is_gone_is_named_and_never_pulled(container, monkeypatch):
    calls = []

    def daemon(argv, **kw):
        calls.append(argv)
        return {"returncode": 1, "stdout": "", "stderr": "Error: No such image"}
    monkeypatch.setattr(m._docker, "_run", daemon)
    resp, seen = container()
    assert (resp["outcome"], resp["code"]) == ("broke", "command.image_missing"), resp
    assert IMAGE in resp["error"] and "freeze" in resp["remedy"]
    assert all(argv[:2] != ["docker", "pull"] for argv in calls), "an image built here has no registry"
    assert seen == {}, "nothing ran"


def test_an_adopted_image_is_pulled_by_its_pinned_ref(container, monkeypatch):
    pinned = "quay.io/biocontainers/samtools@sha256:" + "b" * 64
    calls = []

    def daemon(argv, **kw):
        calls.append(argv)
        return {"returncode": 1 if argv[:3] == ["docker", "image", "inspect"] else 0, "stdout": "", "stderr": ""}
    monkeypatch.setattr(m._docker, "_run", daemon)
    resp, seen = container(record={"image": pinned})
    assert ["docker", "pull", "--platform", "linux/amd64", pinned] in calls
    assert seen["image"] == pinned


def test_one_rule_names_the_frozen_image_everywhere_it_runs():
    from agent.models.core_data import frozen_image_ref
    assert frozen_image_ref("q.io/x@sha256:" + "b" * 64, "sha256:" + "c" * 64) == "q.io/x@sha256:" + "b" * 64
    assert frozen_image_ref("x:latest", "sha256:" + "c" * 64) == "sha256:" + "c" * 64


def test_a_pruned_registry_image_is_pulled_by_its_pinned_ref(container, tmp_path, monkeypatch):
    pinned = "ghcr.io/lab/tool@sha256:" + "d" * 64
    calls = []

    def daemon(argv, **kw):
        calls.append(argv)
        return {"returncode": 1 if argv[:3] == ["docker", "image", "inspect"] else 0, "stdout": "", "stderr": ""}
    monkeypatch.setattr(m._docker, "_run", daemon)
    resp, seen = container(record={"image": "ghcr.io/lab/tool:1.2", "image_by_digest": pinned})
    assert ["docker", "pull", "--platform", "linux/amd64", pinned] in calls and seen["image"] == pinned


def test_a_missing_image_with_its_saved_archive_says_load_it_not_refreeze_it(container, tmp_path, monkeypatch):
    """A new freeze makes a new digest, which no pipeline built on this one names; the
    archive saved at freeze brings back the very image."""
    from agent.skills import freeze
    archive = tmp_path / "tool.tar"
    archive.write_bytes(b"x")
    monkeypatch.setattr(freeze, "tarball_path", lambda rec: str(archive))
    monkeypatch.setattr(m._docker, "_run", lambda argv, **kw: {"returncode": 1, "stdout": "", "stderr": "No such image"})
    resp, _ = container()
    assert resp["code"] == "command.image_missing" and resp["remedy"] == f"docker load -i {archive} (the image as it was frozen)"
