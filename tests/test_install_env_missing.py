"""An install into a conda env that does not exist is REFUSED with the one call that
creates it — on every route. pip and R used to run anyway and report conda's
EnvironmentLocationNotFound as a broken install; the git, jar, binary, perl, cargo and go
routes refused. The env's runtime (which Python, which R) is the agent's recorded choice,
so no install creates the env it targets.

And a `broke` install always names its cause: `error` is the last line of stderr when the
route did not set one.
"""
from __future__ import annotations

import agent.mcp_server as ms
from agent.mcp_tools import env_tools


def _no_envs(monkeypatch, tmp_path):
    monkeypatch.setattr(ms._env_mgr, "envs_dir", tmp_path / "envs")
    calls = []
    monkeypatch.setattr(ms._env_mgr, "run_in_env",
                        lambda *a, **kw: calls.append(a) or {"returncode": 0, "stdout": "", "stderr": ""})
    return calls


def test_pip_into_a_missing_env_is_refused_before_anything_runs(monkeypatch, tmp_path):
    ran = _no_envs(monkeypatch, tmp_path)
    r = env_tools.install_pip_package(env_name="no_such_env", name="pysam")
    assert r["outcome"] == "refused" and r["code"] == "env_manager.pip_env_missing"
    # the remedy is in the shape install_conda_packages takes: a list of {spec, channel}
    assert ("install_conda_packages(env_name='no_such_env', packages=[{'spec': 'python=3.12', "
            "'channel': 'conda-forge'}, {'spec': 'pip', 'channel': 'conda-forge'}])") in r["remedy"]
    assert r["existing_envs"] == [] and r["env_name"] == "no_such_env"
    assert ran == []


def test_r_into_a_missing_env_is_refused_before_anything_runs(monkeypatch, tmp_path):
    ran = _no_envs(monkeypatch, tmp_path)
    r = env_tools.install_r_package(env_name="no_such_env", name="DESeq2", source="bioconductor")
    assert r["outcome"] == "refused" and r["code"] == "env_manager.r_env_missing"
    assert "packages=[{'spec': 'r-base=4.5', 'channel': 'conda-forge'}]" in r["remedy"]
    assert ran == []


def test_every_route_refuses_a_missing_env_with_the_create_call_and_lists_the_envs(monkeypatch, tmp_path):
    _no_envs(monkeypatch, tmp_path)
    (tmp_path / "envs" / "have_this").mkdir(parents=True)
    em = ms._env_mgr
    cases = [
        (em.install_jar_tool("no_such_env", "picard", "https://x/p.jar"), "jar", "openjdk=17"),
        (em.install_git_repo("no_such_env", "t", "https://x/t.git"), "git", "make"),
        (em.install_perl_package("no_such_env", "Bio::DB::HTS"), "perl", "perl-app-cpanminus"),
        (em.install_cargo_tool("no_such_env", "crate"), "cargo", "rust"),
        (em.install_go_tool("no_such_env", "github.com/x/y"), "go", "go"),
    ]
    for r, route, spec in cases:
        assert r["outcome"] == "refused" and r["code"] == f"env_manager.{route}_env_missing", route
        assert f"{{'spec': '{spec}', 'channel': 'conda-forge'}}" in r["remedy"], route
        assert r["existing_envs"] == ["have_this"]
    r = em.install_release_binary("no_such_env", "mosdepth", url="https://x/m")
    assert r["code"] == "env_manager.binary_env_missing"
    assert "create_conda_env(env_name='no_such_env')" in r["remedy"]     # a binary needs nothing from conda


def test_an_existing_env_is_left_alone_by_the_gate(monkeypatch, tmp_path):
    ran = _no_envs(monkeypatch, tmp_path)
    (tmp_path / "envs" / "e").mkdir(parents=True)
    r = env_tools.install_pip_package(env_name="e", name="pysam")
    assert r["code"] == "env_manager.pip_installed" and ran


def test_a_broke_install_names_its_cause():
    r = env_tools._install_outcome({"returncode": 1, "stdout": "", "stderr": "collecting\nERROR: no matching distribution\n"},
                                   "x.ok", "x.failed")
    assert r["outcome"] == "broke" and r["error"] == "ERROR: no matching distribution"
    r = env_tools._install_outcome({"returncode": 2, "stdout": "", "stderr": ""}, "x.ok", "x.failed")
    assert r["error"] == "exit 2 with nothing on stderr"
    r = env_tools._install_outcome({"returncode": 1, "stderr": "x\n", "error": "already said"}, "x.ok", "x.failed")
    assert r["error"] == "already said"
    assert env_tools._install_outcome({"returncode": 0, "stderr": "warn\n"}, "x.ok", "x.failed")["outcome"] == "proven"


def test_running_in_a_missing_env_is_refused_with_the_create_call(monkeypatch, tmp_path):
    monkeypatch.setattr(ms._env_mgr, "envs_dir", tmp_path / "envs")
    (tmp_path / "envs" / "have_this").mkdir(parents=True)
    r = ms._env_mgr.run_in_env("no_such_env", "echo hi")
    assert r["outcome"] == "refused" and r["code"] == "env_manager.run_env_missing"
    assert r["existing_envs"] == ["have_this"] and "create_conda_env(env_name='no_such_env')" in r["remedy"]


def test_a_host_run_against_a_frozen_only_env_names_run_command_and_records_nothing(monkeypatch, tmp_path):
    """The name is a frozen image with no host env: the remedy is run_command with that
    name, and no failed step enters the draft for a command that never ran."""
    from agent.mcp_tools import run_tools as R
    monkeypatch.setattr(ms._env_mgr, "envs_dir", tmp_path / "envs")
    (tmp_path / "envs").mkdir()
    monkeypatch.setattr(ms._env_cache, "all",
                        lambda: {"seqkit=2.8.2|linux/amd64|none": {"name": "seqkit", "image": "x"}})
    recorded = []
    monkeypatch.setattr(ms._pipeline_state, "add_step", lambda *a, **k: recorded.append(a) or 1)
    r = R.run_in_env(env_name="seqkit", command="seqkit stats x.fq", pipeline_id="p")
    assert r["outcome"] == "refused" and r["code"] == "env_manager.run_env_missing"
    assert r["remedy"] == ("'seqkit' is a frozen image with no host env: run the command inside it with "
                           "run_command(env='seqkit', command=…)")
    assert r["frozen_as"] == ["seqkit=2.8.2|linux/amd64|none"]
    assert recorded == [] and "pipeline_merge" not in r, "a command that never ran is not a step"


def test_a_host_run_in_an_env_that_is_nowhere_records_nothing(monkeypatch, tmp_path):
    from agent.mcp_tools import run_tools as R
    monkeypatch.setattr(ms._env_mgr, "envs_dir", tmp_path / "envs")
    (tmp_path / "envs").mkdir()
    monkeypatch.setattr(ms._env_cache, "all", lambda: {})
    recorded = []
    monkeypatch.setattr(ms._pipeline_state, "add_step", lambda *a, **k: recorded.append(a) or 1)
    r = R.run_in_env(env_name="nowhere", command="true", pipeline_id="p")
    assert r["code"] == "env_manager.run_env_missing" and "create_conda_env(env_name='nowhere')" in r["remedy"]
    assert recorded == [] and "frozen_as" not in r
