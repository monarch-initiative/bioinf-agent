"""Anaconda's `defaults` channel is not one this system draws on: its terms of service ask a
paid licence of larger organizations. No shipped setting names it, so an install, a search
and an exported environment file name it only when a caller asks for it.
"""
import json
from pathlib import Path
from types import SimpleNamespace

import yaml

from agent.skills import package_search
from agent.skills.env_manager import EnvManager

CONFIG = yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "agent_config.yaml").read_text())


def _manager(monkeypatch, tmp_path) -> EnvManager:
    monkeypatch.setattr(EnvManager, "_detect_conda", staticmethod(lambda: "conda"))
    manager = EnvManager(CONFIG)
    manager.envs_dir = tmp_path
    (tmp_path / "bioinf_x").mkdir()
    return manager


def test_the_configured_channels_are_bioconda_and_conda_forge():
    assert CONFIG["conda"]["base_channels"] == ["bioconda", "conda-forge"]


def test_a_conda_install_names_only_the_configured_channels(monkeypatch, tmp_path):
    manager = _manager(monkeypatch, tmp_path)
    ran = {}

    def apply(env_name, cmd, **kw):
        ran["cmd"] = cmd
        return {"success": True, "stdout": "", "stderr": "", "returncode": 0}

    monkeypatch.setattr(manager, "apply", apply)
    assert manager._install("bioinf_x", [{"spec": "samtools=1.21", "channel": "bioconda"}])["success"] is True
    assert [ran["cmd"][i + 1] for i, word in enumerate(ran["cmd"]) if word == "-c"] == ["bioconda", "conda-forge"]


def test_an_exported_environment_file_names_only_the_configured_channels(monkeypatch, tmp_path):
    manager = _manager(monkeypatch, tmp_path)
    exported = yaml.safe_dump({"name": "bioinf_x", "channels": ["bioconda"], "dependencies": ["samtools=1.21"]})
    monkeypatch.setattr(manager, "_run", lambda cmd, **kw: {"returncode": 0, "stdout": exported, "stderr": ""})
    assert yaml.safe_load(manager.export_environment_yml("bioinf_x"))["channels"] == ["bioconda", "conda-forge"]


def test_a_search_asks_only_bioconda_conda_forge_and_pypi(monkeypatch):
    asked: list[str] = []

    def get(url, timeout=None):
        asked.append(url)
        return SimpleNamespace(status_code=404)

    def conda_search(argv, **kw):
        asked.extend(argv)
        return SimpleNamespace(stdout=json.dumps({"exception_name": "PackagesNotFoundError"}), returncode=1)

    monkeypatch.setattr(package_search.requests, "get", get)
    monkeypatch.setattr(package_search.subprocess, "run", conda_search)
    answer = package_search.PackageSearch({}).search("no-such-tool")
    assert answer["code"] == "package_search.not_found" and "defaults" not in answer["error"]
    assert [url for url in asked if url.startswith("https://")] == [
        "https://api.anaconda.org/package/bioconda/no-such-tool",
        "https://api.anaconda.org/package/conda-forge/no-such-tool",
        "https://pypi.org/pypi/no-such-tool/json"]
    assert [asked[i + 1] for i, word in enumerate(asked) if word == "-c"] == ["bioconda", "conda-forge"]
