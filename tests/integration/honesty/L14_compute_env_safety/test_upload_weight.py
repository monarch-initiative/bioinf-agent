"""
L14 cheat-guards — what one upload may weigh is the wire's to say.

An upload heavier than `transfer._MAX_TRANSFER_BYTES` (5 GiB; a directory weighs
what its files weigh together) is:

  - never sent through a head node (scp), whoever makes the call: receiving and
    hashing it there loads the node every user of the cluster shares;
  - on another wire (Globus, a local copy) sent by a detached call
    (`background=True`) only. A call that waits may be ended by its client's
    watchdog before the bytes are hashed and landed, so it is refused with that
    remedy before a byte is read; the detached call sends it whatever its size.

At or under that weight every wire sends it from a call that waits.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent.skills import transfer
from agent.skills.backgroundable import DETACHED_ENV
from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
from tests.integration.honesty.L14_compute_env_safety.test_transfers_land_whole import (
    _TASK_ID, _globus_access)

_CAP = 16                       # the weight these tests set, in bytes
_HEAVY = b"x" * (_CAP + 1)
_DEST = "/w/scratch/demo_project/reads.bin"


@pytest.fixture(autouse=True)
def _a_light_cap(monkeypatch):
    monkeypatch.setattr(transfer, "_MAX_TRANSFER_BYTES", _CAP)


@pytest.fixture
def seen(monkeypatch) -> dict:
    """What a call did: the commands it ran (a Globus that sends and lands
    everything it is given) and the files it hashed."""
    seen: dict = {"ran": [], "hashed": []}

    def fake_run(argv, *a, **kw):
        seen["ran"].append(argv)
        if argv[:2] == ["globus", "stat"]:
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"code": "NotFound"}))
        if argv[:2] == ["globus", "transfer"]:
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
        if argv[:2] == ["globus", "rename"]:
            return MagicMock(returncode=0, stderr="", stdout="")
        return MagicMock(returncode=0, stderr="", stdout=json.dumps(
            {"status": "SUCCEEDED", "nice_status": None, "files_transferred": 1}))
    monkeypatch.setattr(subprocess, "run", fake_run)

    real = transfer._compute_local_sha256
    monkeypatch.setattr(transfer, "_compute_local_sha256",
                        lambda p: (seen["hashed"].append(Path(p).name), real(p))[1])
    return seen


def _heavy(tmp_path: Path) -> Path:
    src = tmp_path / "reads.bin"
    src.write_bytes(_HEAVY)
    return src


class TestThroughAHeadNode:
    @pytest.mark.integration
    @pytest.mark.parametrize("detached", [False, True], ids=["a_call_that_waits", "a_detached_call"])
    def test_a_heavier_upload_is_never_sent(self, tmp_path, monkeypatch, seen, detached):
        if detached:
            monkeypatch.setenv(DETACHED_ENV, "upload")
        out = transfer.upload("demo_project", "hpc", str(_heavy(tmp_path)), _DEST,
                              access_path=str(_globus_access(tmp_path, wire="scp")))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.validation_error"), out
        assert "head node" in out["error"] and "type globus" in out["error"]
        assert "background=True" not in out["error"], "no flag sends it through a head node"
        assert seen == {"ran": [], "hashed": []}, "refused before a byte is read or a command runs"


class TestOnGlobus:
    @pytest.mark.integration
    def test_a_call_that_waits_is_refused_with_the_flag_that_sends_it(self, tmp_path, seen):
        out = transfer.upload("demo_project", "hpc", str(_heavy(tmp_path)), _DEST,
                              access_path=str(_globus_access(tmp_path)))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.validation_error"), out
        assert "background=True" in out["error"] and "head node" not in out["error"]
        assert seen == {"ran": [], "hashed": []}, "refused before a byte is read or a command runs"

    @pytest.mark.integration
    def test_a_detached_call_sends_it(self, tmp_path, monkeypatch, seen):
        monkeypatch.setenv(DETACHED_ENV, "upload")
        out = transfer.upload("demo_project", "hpc", str(_heavy(tmp_path)), _DEST,
                              access_path=str(_globus_access(tmp_path)))
        assert (out["outcome"], out["provider"]) == ("proven", "globus"), out
        assert seen["hashed"] == ["reads.bin"]
        assert [c[:2] for c in seen["ran"]] == [["globus", "stat"], ["globus", "endpoint"],
                                               ["globus", "transfer"], ["globus", "task"],
                                               ["globus", "rename"]]


class TestALocalCopy:
    def _upload(self, tmp_path: Path, src: Path) -> dict:
        access = _make_access(tmp_path, scratch_path=str(tmp_path / "scratch"))
        return transfer.upload("demo_project", "fakehpc", str(src),
                               str(tmp_path / "scratch" / "demo_project" / src.name),
                               access_path=str(access))

    @pytest.mark.integration
    def test_a_call_that_waits_is_refused_and_a_detached_call_copies_it(self, tmp_path, monkeypatch):
        src = _heavy(tmp_path)
        out = self._upload(tmp_path, src)
        assert (out["outcome"], out["code"]) == ("refused", "transfer.validation_error"), out
        assert "background=True" in out["error"]
        assert not (tmp_path / "scratch" / "demo_project").exists()

        monkeypatch.setenv(DETACHED_ENV, "upload")
        out = self._upload(tmp_path, src)
        assert (out["outcome"], out["bytes"]) == ("proven", _CAP + 1), out
        assert (tmp_path / "scratch" / "demo_project" / "reads.bin").read_bytes() == _HEAVY

    @pytest.mark.integration
    def test_at_the_weight_a_call_that_waits_sends_it(self, tmp_path):
        src = tmp_path / "reads.bin"
        src.write_bytes(b"x" * _CAP)
        out = self._upload(tmp_path, src)
        assert (out["outcome"], out["bytes"]) == ("proven", _CAP), out

    @pytest.mark.integration
    def test_a_directory_weighs_what_its_files_weigh_together(self, tmp_path):
        src = tmp_path / "run"
        (src / "sub").mkdir(parents=True)
        (src / "a.bin").write_bytes(b"x" * (_CAP - 1))
        assert self._upload(tmp_path, src)["outcome"] == "proven"

        (src / "sub" / "b.bin").write_bytes(b"xx")
        out = self._upload(tmp_path / "again", src)
        assert (out["outcome"], out["code"]) == ("refused", "transfer.validation_error"), out
        assert "background=True" in out["error"]
