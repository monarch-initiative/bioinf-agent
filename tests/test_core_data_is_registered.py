"""A dataset the core-data tools fetch is registered by rebuilding the manifest. That step
runs on the interpreter this process runs on, and a tool whose manifest was not rebuilt
says so instead of reporting the dataset as added.
"""
import gzip
import json
import random
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from agent.skills import core_test_data
from agent.skills.core_test_data import (_registered, add_core_pod5_data, add_core_test_data,
                                         add_phenopacket)


@pytest.fixture
def manifest_script(monkeypatch, tmp_path):
    """Stands in for the manifest script: keeps each command line, exits as told."""
    script = SimpleNamespace(ran=[], returncode=0, stderr="")

    def fake_run(argv, **kw):
        script.ran.append(argv)
        return SimpleNamespace(returncode=script.returncode, stdout="", stderr=script.stderr)

    monkeypatch.setattr(core_test_data.subprocess, "run", fake_run)
    monkeypatch.setattr(core_test_data.workspace, "resources_root", lambda: tmp_path)
    return script


def _a_download_of(monkeypatch, payload: bytes) -> None:
    resp = MagicMock()
    resp.read.side_effect = [payload, b""]
    resp.__enter__ = lambda s: resp
    resp.__exit__ = lambda s, *a: None
    monkeypatch.setattr(core_test_data.urllib.request, "urlopen", lambda *a, **kw: resp)


def _fetch_reads(monkeypatch) -> dict:
    def stream(url, dst, num_reads):
        bases = random.Random(7)
        with gzip.open(dst, "wt") as f:
            for i in range(60):
                f.write(f"@r{i}\n{''.join(bases.choice('ACGT') for _ in range(50))}\n+\n{'I' * 50}\n")
        return True

    monkeypatch.setattr(core_test_data, "_stream_subset", stream)
    return add_core_test_data({}, accession="SRR0000001", assay_type="wgs", end_type="single_end",
                              sample="S1", subset="500")


def _fetch_pod5(monkeypatch) -> dict:
    _a_download_of(monkeypatch, b"POD5" * 16)
    return add_core_pod5_data({}, accession="S1_pod5", sample="S1", source_url="https://example.test/s1.pod5")


def _fetch_phenopacket(monkeypatch) -> dict:
    _a_download_of(monkeypatch, json.dumps({"id": "PMID_1_X"}).encode())
    return add_phenopacket({}, source_url="https://example.test/PMID_1_X.json")


TOOLS = [pytest.param(_fetch_reads, id="add_core_test_data"),
         pytest.param(_fetch_pod5, id="add_core_pod5_data"),
         pytest.param(_fetch_phenopacket, id="add_phenopacket")]


@pytest.mark.parametrize("fetch", TOOLS)
def test_the_manifest_is_rebuilt_on_this_process_interpreter(fetch, manifest_script, monkeypatch, tmp_path):
    answer = fetch(monkeypatch)
    assert answer["success"] is True and answer.get("outcome") != "broke", answer
    assert len(manifest_script.ran) == 1
    interpreter, script, flag, core_dir = manifest_script.ran[0]
    assert interpreter == sys.executable
    assert script.endswith("scripts/gen_manifest.py") and flag == "--core-dir"
    assert core_dir == str(tmp_path / "core_test_data_hg38")
    assert answer["log"][-1] == "Manifest rebuilt."


@pytest.mark.parametrize("fetch", TOOLS)
def test_a_dataset_the_manifest_does_not_list_is_not_reported_as_added(fetch, manifest_script, monkeypatch, tmp_path):
    manifest_script.returncode, manifest_script.stderr = 1, "ModuleNotFoundError: No module named 'yaml'\n"
    answer = fetch(monkeypatch)
    assert (answer["outcome"], answer["code"], answer["success"]) == (
        "broke", "core_test_data.manifest_not_rebuilt", False)
    fetched = answer["on_disk"]
    assert fetched.startswith(str(tmp_path)) and Path(fetched).is_file()
    assert "No module named 'yaml'" in answer["error"] and fetched in answer["error"]
    assert "Manifest rebuilt." not in answer["log"]


def test_a_failed_rebuild_that_printed_nothing_names_its_exit_status(manifest_script, tmp_path):
    manifest_script.returncode = 3
    answer = _registered(tmp_path, [], "/data/x.pod5", {"success": True})
    assert answer["code"] == "core_test_data.manifest_not_rebuilt" and "exit status 3" in answer["error"]


def test_the_real_manifest_script_runs_on_this_interpreter(monkeypatch, tmp_path):
    """No stand-in: the script itself, started the way the tools start it."""
    core_dir = tmp_path / "core_test_data_hg38"
    (core_dir / "phenopackets").mkdir(parents=True)
    log: list[str] = []
    answer = _registered(core_dir, log, "/data/x.pod5", {"success": True})
    assert answer == {"success": True} and log == ["Manifest rebuilt."]
    assert yaml.safe_load((core_dir / "manifest.yaml").read_text())["genome_build"] == "hg38"
