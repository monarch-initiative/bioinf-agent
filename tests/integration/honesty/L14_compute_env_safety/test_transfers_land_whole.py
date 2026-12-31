"""
L14 cheat-guards — a file under its final name is a complete one.

Every check that something "is already there" (the no-overwrite rule either way,
a staged .sif, a launch's inputs, a downloaded output) trusts existence. That trust
holds only if no transport ever leaves a partial file under the final name, so on
every wire and in both directions the bytes go to a hidden partial sibling and are
renamed into place once verified:

  - scp: the partial is checked by sha256 against the other side, then renamed;
    a failed or interrupted copy leaves nothing at the final name;
  - Globus: the task writes the partial and the rename (`globus rename` on the
    cluster, which refuses an existing destination; os.rename here) is made once
    the task SUCCEEDED; past the sync-wait cap the receipt says "still running"
    and names the rename, which globus_task_status makes when it sees the task
    succeed (a download's bytes read first), or clears when it ended otherwise;
  - local copy: the same, with os.rename;
  - a failed download removes what it had written, so a retry is not refused and
    nothing reads a truncated file as the output;
  - a Globus task that cannot finish without someone acting is cancelled, so a
    retry cannot race it;
  - a Globus task whose end was not seen (a status query that failed, a cancel
    that did not take) is "still running", never "failed": it keeps its rename,
    leaves what it wrote alone, and holds its destination against a second copy
    until globus_task_status says how it ended; so does a verified transfer whose
    rename is not made, its receipt "not yet in place".

The scp tests run the real remote commands through bash on this machine.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from agent.skills import transfer, transfer_providers

_REAL_RUN = subprocess.run
_TASK_ID = "33333333-3333-3333-3333-333333333333"
_LOCAL_EP = "11111111-1111-1111-1111-111111111111"
_REMOTE_EP = "22222222-2222-2222-2222-222222222222"
_GLOBUS = {"local_endpoint_id": _LOCAL_EP, "local_endpoint_name": "laptop",
           "remote_endpoint_id": _REMOTE_EP, "remote_endpoint_name": "hpc"}


def _env_ssh() -> dict:
    return {"name": "hpc", "type": "ssh", "host": "hpc.example.edu", "user": "user1"}


@pytest.fixture(autouse=True)
def no_wait_between_polls(monkeypatch):
    """A status poll that goes unanswered is asked again after a pause, and many tests
    here leave a task's end unseen that way: none waits the pause out. A test with a
    clock of its own sets its sleep over this one."""
    monkeypatch.setattr(transfer_providers.time, "sleep", lambda s: None)


def _fake_ssh_and_scp(calls: list, *, corrupt: bool = False, fail_scp: bool = False):
    """ssh runs its remote command through bash here; scp copies with `user@host:`
    stripped. `corrupt` flips the copy's bytes; `fail_scp` writes half the file and
    exits 1, as a dropped connection does."""
    def fake_run(argv, *a, **kw):
        calls.append(argv)
        if argv[0] == "ssh":
            return _REAL_RUN(["bash", "-c", argv[-1]], capture_output=True, text=True)
        src, dst = (s.split(":", 1)[1] if ":" in s else s for s in argv[-2:])
        data = Path(src).read_bytes()
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        if fail_scp:
            Path(dst).write_bytes(data[: len(data) // 2])
            return MagicMock(returncode=1, stdout="", stderr="Connection closed")
        Path(dst).write_bytes(data[::-1] if corrupt else data)
        return MagicMock(returncode=0, stdout="", stderr="")
    return fake_run


def _sha(p: Path) -> str:
    return transfer._compute_local_sha256(p)


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum, as the cluster has")
class TestScpFile:
    @pytest.mark.integration
    def test_an_upload_lands_under_its_final_name_only_once_verified(self, tmp_path, monkeypatch):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _fake_ssh_and_scp(calls))
        src = tmp_path / "reads.fq"
        src.write_bytes(b"@r1\nACGT\n+\nIIII\n")
        dest = tmp_path / "far" / "reads.fq"
        out = transfer_providers.ScpHeadNodeProvider().upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path=str(dest),
            local_sha256=_sha(src), timeout=60)
        assert out["outcome"] == "proven", out
        assert next(c for c in calls if c[0] == "scp")[-1].endswith("/far/.reads.fq.partial")
        assert dest.read_bytes() == src.read_bytes()
        assert not (tmp_path / "far" / ".reads.fq.partial").exists()

    @pytest.mark.integration
    @pytest.mark.parametrize("how", ["corrupt", "fail_scp"])
    def test_bytes_that_do_not_match_never_take_the_final_name(self, tmp_path, monkeypatch, how):
        monkeypatch.setattr(subprocess, "run", _fake_ssh_and_scp([], **{how: True}))
        src = tmp_path / "image.sif"
        src.write_bytes(b"0123456789" * 100)
        dest = tmp_path / "far" / "image.sif"
        out = transfer_providers.ScpHeadNodeProvider().upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path=str(dest),
            local_sha256=_sha(src), timeout=60)
        assert out["outcome"] == "broke", out
        assert not dest.exists(), "a later existence check would read it as staged"
        assert not (tmp_path / "far" / ".image.sif.partial").exists()

    @pytest.mark.integration
    def test_a_download_lands_under_its_final_name_only_once_verified(self, tmp_path, monkeypatch):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _fake_ssh_and_scp(calls))
        far = tmp_path / "far" / "out.bam"
        far.parent.mkdir()
        far.write_bytes(b"BAM\x01" * 50)
        local = tmp_path / "back.bam"
        out = transfer_providers.ScpHeadNodeProvider().download_one(
            env=_env_ssh(), abs_remote_path=str(far), local_path=local, timeout=60)
        assert out["outcome"] == "proven", out
        assert next(c for c in calls if c[0] == "scp")[-1] == str(tmp_path / ".back.bam.partial")
        assert local.read_bytes() == far.read_bytes() and out["local_sha256"] == _sha(far)
        assert not (tmp_path / ".back.bam.partial").exists()

    @pytest.mark.integration
    @pytest.mark.parametrize("how,code", [("fail_scp", "transfer.scp_download_failed"),
                                          ("corrupt", "transfer.scp_download_sha_mismatch")])
    def test_a_failed_download_removes_what_it_wrote(self, tmp_path, monkeypatch, how, code):
        far = tmp_path / "far" / "out.bam"
        far.parent.mkdir()
        far.write_bytes(b"BAM\x01" * 50)
        monkeypatch.setattr(subprocess, "run", _fake_ssh_and_scp([], **{how: True}))
        local = tmp_path / "back.bam"
        out = transfer_providers.ScpHeadNodeProvider().download_one(
            env=_env_ssh(), abs_remote_path=str(far), local_path=local, timeout=60)
        assert out["code"] == code, out
        assert not local.exists(), "a truncated file would be validated as the output"
        assert not (tmp_path / ".back.bam.partial").exists()

    @pytest.mark.integration
    def test_a_download_cut_off_midway_never_takes_the_final_name(self, tmp_path, monkeypatch):
        """The process dies while scp writes (a cancelled background job, a killed
        server): no cleanup runs, and what is left must not read as the output."""
        class Killed(BaseException):
            pass
        fake = _fake_ssh_and_scp([], fail_scp=True)

        def killed_midway(argv, *a, **kw):
            out = fake(argv, *a, **kw)
            if argv[0] == "scp":
                raise Killed
            return out
        monkeypatch.setattr(subprocess, "run", killed_midway)
        far = tmp_path / "far" / "out.bam"
        far.parent.mkdir()
        far.write_bytes(b"BAM\x01" * 50)
        local = tmp_path / "back.bam"
        with pytest.raises(Killed):
            transfer_providers.ScpHeadNodeProvider().download_one(
                env=_env_ssh(), abs_remote_path=str(far), local_path=local, timeout=60)
        assert not local.exists()

    @pytest.mark.integration
    def test_a_destination_that_appears_during_the_download_is_never_replaced(self, tmp_path, monkeypatch):
        scratch = tmp_path / "scratch"
        far = scratch / "demo_project" / "out.bam"
        far.parent.mkdir(parents=True)
        far.write_bytes(b"BAM\x01" * 50)
        local = tmp_path / "back.bam"
        fake = _fake_ssh_and_scp([])

        def another_arrives(argv, *a, **kw):
            out = fake(argv, *a, **kw)
            if argv[0] == "scp":
                local.write_bytes(b"theirs")
            return out
        monkeypatch.setattr(subprocess, "run", another_arrives)
        out = transfer.download("demo_project", "hpc", str(far), str(local),
                                access_path=str(_scp_access(tmp_path, scratch)))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.local_exists"), out
        assert "appeared while the copy ran" in out["error"]
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == "refused"
        assert local.read_bytes() == b"theirs" and not (tmp_path / ".back.bam.partial").exists()

    @pytest.mark.integration
    def test_a_file_that_arrives_during_the_upload_keeps_its_own_refusal(self, tmp_path, monkeypatch):
        """The provider found the destination there at the rename; the caller branches
        on transfer.remote_exists (a staged .sif is then simply there), never on a
        generic provider refusal."""
        monkeypatch.setattr(transfer, "_remote_existence_check", lambda env, p, t: {"exists": False})
        monkeypatch.setattr(transfer, "_remote_mkdir_parent_ssh", lambda env, p, t: None)
        monkeypatch.setattr(transfer_providers.ScpHeadNodeProvider, "upload_one",
                            lambda self, **kw: transfer_providers.refused(
                                "transfer.remote_exists", provider="scp_head_node", error="appeared"))
        acc = tmp_path / "projects_access.yaml"
        acc.write_text(yaml.safe_dump({
            "compute_envs": [{"name": "hpc", "type": "ssh", "host": "h", "user": "u",
                              "agent_scratch_target": {"path": "/w/scratch",
                                                       "permissions": ["upload", "download", "exec"]}}],
            "projects": [{"name": "demo_project", "compute_envs": ["hpc"], "directories": []}]}))
        src = tmp_path / "x.sif"
        src.write_bytes(b"sif")
        out = transfer.upload("demo_project", "hpc", str(src), "/w/scratch/demo_project/x.sif",
                              access_path=str(acc))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.remote_exists"), out

    @pytest.mark.integration
    def test_the_no_overwrite_check_looks_again_before_saying_missing(self, monkeypatch):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: (
            calls.append(argv), MagicMock(returncode=0, stdout="OK\n", stderr=""))[1])
        assert transfer._remote_existence_check(_env_ssh(), "/w/u/x.txt", 30) == {"exists": False}
        assert "seen /w/u/x.txt" in calls[0][-1]


def _scp_access(tmp_path: Path, scratch: Path) -> Path:
    p = tmp_path / "projects_access.yaml"
    p.write_text(yaml.safe_dump({
        "compute_envs": [{"name": "hpc", "type": "ssh", "host": "hpc.example.edu", "user": "u",
                          "agent_scratch_target": {"path": str(scratch),
                                                   "permissions": ["file_name_only", "upload", "download", "exec"]}}],
        "projects": [{"name": "demo_project", "compute_envs": ["hpc"], "directories": []}]}))
    return p


class TestLocalCopy:
    @pytest.mark.integration
    def test_a_local_env_upload_leaves_no_partial(self, tmp_path):
        from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
        access = _make_access(tmp_path)
        src = tmp_path / "x.txt"
        src.write_text("payload")
        dest = tmp_path / "fakescratch" / "demo_project" / "x.txt"
        out = transfer.upload("demo_project", "fakehpc", str(src), str(dest), access_path=str(access))
        assert out["outcome"] == "proven", out
        assert dest.read_text() == "payload"
        assert not (dest.parent / ".x.txt.partial").exists()

    @pytest.mark.integration
    def test_a_destination_that_appears_during_the_copy_is_never_replaced(self, tmp_path, monkeypatch):
        from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
        access = _make_access(tmp_path)
        src = tmp_path / "x.txt"
        src.write_text("payload")
        dest = tmp_path / "fakescratch" / "demo_project" / "x.txt"
        real_copy = shutil.copy

        def copy_while_another_arrives(a, b, *rest, **kw):
            dest.write_text("theirs")
            return real_copy(a, b, *rest, **kw)
        monkeypatch.setattr(transfer.shutil, "copy", copy_while_another_arrives)
        out = transfer.upload("demo_project", "fakehpc", str(src), str(dest), access_path=str(access))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.remote_exists_local"), out
        assert "appeared while the copy ran" in out["error"]
        assert dest.read_text() == "theirs" and not (dest.parent / ".x.txt.partial").exists()

    @pytest.mark.integration
    def test_a_download_destination_that_appears_during_the_copy_is_never_replaced(self, tmp_path, monkeypatch):
        from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
        access = _make_access(tmp_path)
        far = tmp_path / "fakescratch" / "demo_project" / "x.txt"
        far.parent.mkdir(parents=True)
        far.write_text("payload")
        local = tmp_path / "back.txt"
        real_copy = shutil.copy

        def copy_while_another_arrives(a, b, *rest, **kw):
            local.write_text("theirs")
            return real_copy(a, b, *rest, **kw)
        monkeypatch.setattr(transfer.shutil, "copy", copy_while_another_arrives)
        out = transfer.download("demo_project", "fakehpc", str(far), str(local), access_path=str(access))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.local_exists"), out
        assert local.read_text() == "theirs" and not (tmp_path / ".back.txt.partial").exists()
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == "refused"

    @pytest.mark.integration
    def test_a_local_rename_that_fails_is_a_typed_failure_with_its_receipt(self, tmp_path, monkeypatch):
        from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
        access = _make_access(tmp_path)
        far = tmp_path / "fakescratch" / "demo_project" / "x.txt"
        far.parent.mkdir(parents=True)
        far.write_text("payload")

        def refused_by_the_filesystem(part, dst):
            raise PermissionError(13, "Permission denied", str(dst))
        monkeypatch.setattr(transfer, "_into_place", refused_by_the_filesystem)
        local = tmp_path / "back.txt"
        out = transfer.download("demo_project", "fakehpc", str(far), str(local), access_path=str(access))
        assert (out["outcome"], out["code"]) == ("broke", "transfer.local_io_failed"), out
        assert not local.exists() and not (tmp_path / ".back.txt.partial").exists()
        assert json.loads(Path(out["manifest"]).read_text())["zone"] == "scratch"

    @pytest.mark.integration
    def test_a_local_write_that_fails_is_a_typed_failure_not_a_missing_manifest(self, tmp_path):
        from tests.integration.honesty.L14_compute_env_safety.test_transfer_surface import _make_access
        access = _make_access(tmp_path)
        src = tmp_path / "x.txt"
        src.write_text("payload")
        locked = tmp_path / "fakescratch" / "demo_project" / "ro"
        locked.mkdir(parents=True)
        locked.chmod(0o500)
        try:
            out = transfer.upload("demo_project", "fakehpc", str(src), str(locked / "x.txt"),
                                  access_path=str(access))
        finally:
            locked.chmod(0o700)
        assert (out["outcome"], out["code"]) == ("broke", "transfer.local_io_failed"), out
        missing = transfer.upload("demo_project", "fakehpc", str(src), str(locked / "y.txt"),
                                  access_path=str(tmp_path / "nowhere.yaml"))
        assert missing["code"] == "transfer.access_config_missing", missing


class TestADownloadsSourceIsLookedAtFirst:
    """A source that is not there is refused before anything is sent, on either wire.
    Globus accepts a task for one and tries it again for a day: on a cluster, a mistyped
    file name held the call for its whole nine-minute wait, and its local path after."""

    @pytest.mark.integration
    def test_globus_sends_nothing_for_a_source_that_is_not_there(self, tmp_path, monkeypatch):
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"code": "NotFound"}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        local = tmp_path / "back.tsv"
        access = _globus_access(tmp_path)
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/results/nope.tsv", str(local),
                                access_path=str(access))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.remote_missing"), out
        assert out["error"] == ("nothing is at '/w/scratch/demo_project/results/nope.tsv' on 'hpc', "
                                "so nothing was sent")
        assert [c[:3] for c in calls] == [["globus", "stat", f"{_REMOTE_EP}:/w/scratch/demo_project/results/nope.tsv"]]
        assert not local.exists() and not (tmp_path / ".back.tsv.partial").exists()
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == "refused"
        from agent.skills import compute_access
        assert transfer.pending_download(str(local), compute_access.load_access(access)) is None, \
            "nothing holds the path: the corrected download goes"

    @pytest.mark.integration
    def test_a_look_that_fails_is_read_as_neither_there_nor_absent(self, tmp_path, monkeypatch):
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            return MagicMock(returncode=1, stdout="", stderr=json.dumps({
                "authorization_parameters": {"session_required_single_domain": ["example.edu"]},
                "code": "EndpointPermissionDenied", "message": "Session reauthentication required"}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(tmp_path / "out.bam"),
                                access_path=str(_globus_access(tmp_path)))
        assert (out["outcome"], out["code"]) == ("broke", "transfer.remote_exists_check_failed"), out
        assert out["error"].startswith("The endpoint requires a recent login with your example.edu identity")
        assert [c[:2] for c in calls] == [["globus", "stat"]], "nothing was submitted"

    @pytest.mark.integration
    def test_scp_sends_nothing_for_a_source_that_is_not_there(self, tmp_path, monkeypatch):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _fake_ssh_and_scp(calls))
        far = tmp_path / "far"
        (far / "demo_project").mkdir(parents=True)
        access = _two_env_access(tmp_path, hpc_wire="scp", scratch=str(far))
        local = tmp_path / "back.tsv"
        out = transfer.download("demo_project", "hpc", str(far / "demo_project" / "nope.tsv"), str(local),
                                access_path=str(access))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.remote_missing"), out
        assert [c[0] for c in calls] == ["ssh"], "one look, and no copy"
        assert not local.exists()


def _globus_access(tmp_path: Path, *, wire: str = "globus") -> Path:
    p = tmp_path / "projects_access.yaml"
    zone = {"permissions": ["file_name_only", "upload", "download", "exec"]}
    p.write_text(yaml.safe_dump({
        "compute_envs": [{
            "name": "hpc", "type": "ssh", "host": "hpc.example.edu", "user": "u",
            "agent_scratch_target": {"path": "/w/scratch", **zone},
            "agent_common_data_target": {"path": "/w/common", **zone},
            "data_transfer": ({"type": "globus", "globus": _GLOBUS} if wire == "globus"
                              else {"type": "scp_head_node"})}],
        "projects": [{"name": n, "compute_envs": ["hpc"], "directories": []}
                     for n in ("demo_project", "other_project")]}))
    return p


def _unobserved_globus(calls: list, state: dict):
    """Globus whose status query fails after submit until `state["show"]` says how the
    task ended; `globus stat` finds nothing unless `state["there"]` names it."""
    def fake_run(argv, *a, **kw):
        calls.append(argv)
        if argv[:2] == ["globus", "stat"]:
            name = argv[2].split(":", 1)[1]
            if f"unreadable:{name}" in state.get("there", ()):
                return MagicMock(returncode=1, stderr="ConsentRequired", stdout="")
            hit = name in state.get("there", ())
            return MagicMock(returncode=0, stderr="",
                             stdout=json.dumps({"name": "x", "type": "file"} if hit else {"code": "NotFound"}))
        if argv[:2] == ["globus", "transfer"]:
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
        if argv[:2] == ["globus", "rename"]:
            return MagicMock(returncode=1, stderr="No such file", stdout="")
        if state["show"] == "error":
            return MagicMock(returncode=1, stderr="Token expired", stdout="")
        return MagicMock(returncode=0, stderr="", stdout=json.dumps(
            {"status": state["show"], "files_transferred": 1}))
    return fake_run


def _two_env_access(tmp_path: Path, *, hpc_wire: str = "globus", hpc2_wire: str = "scp",
                    scratch: str = "/w/scratch") -> Path:
    """`hpc` and `hpc2`, each on the wire given, both open to both projects."""
    p = tmp_path / "projects_access.yaml"
    zone = {"permissions": ["file_name_only", "upload", "download", "exec"]}
    env = {"type": "ssh", "host": "hpc.example.edu", "user": "u",
           "agent_scratch_target": {"path": scratch, **zone},
           "agent_common_data_target": {"path": "/w/common", **zone}}
    p.write_text(yaml.safe_dump({
        "compute_envs": [{"name": name, **env, "data_transfer": (
            {"type": "globus", "globus": _GLOBUS} if wire == "globus" else {"type": "scp_head_node"})}
            for name, wire in (("hpc", hpc_wire), ("hpc2", hpc2_wire))],
        "projects": [{"name": n, "compute_envs": ["hpc", "hpc2"], "directories": []}
                     for n in ("demo_project", "other_project")]}))
    return p


def _globus_env() -> dict:
    return {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}


def _globus_download(calls: list, state: dict):
    """Globus that lands a download where it was sent (`state["tree"]`, or a small
    file) and whose status query fails until `state["show"]` says how the task ended."""
    def fake_run(argv, *a, **kw):
        calls.append(argv)
        if argv[:2] == ["globus", "stat"]:              # the source, looked at before anything is sent
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"name": "x", "type": "file"}))
        if argv[:2] == ["globus", "transfer"]:
            dst = Path(argv[3].split(":", 1)[1])
            if state.get("tree"):
                shutil.copytree(state["tree"], dst)
            else:
                dst.write_bytes(b"BAM\x01" * 8)
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
        if state["show"] == "error":
            return MagicMock(returncode=1, stderr="Token expired", stdout="")
        return MagicMock(returncode=0, stderr="", stdout=json.dumps({
            "status": state["show"], "files_transferred": 1,
            "fatal_error": {"code": "ENDPOINT_ERROR", "description": "disk full"},
            **state.get("task", {})}))
    return fake_run


class TestGlobus:
    @pytest.mark.integration
    def test_an_upload_stopped_by_a_login_too_old_says_what_renews_it_and_sends_nothing(
            self, tmp_path, monkeypatch):
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            return MagicMock(returncode=1, stdout="", stderr=json.dumps({
                "authorization_parameters": {
                    "session_message": "Session reauthentication required (Globus Transfer)",
                    "session_required_single_domain": ["example.edu"]},
                "code": "EndpointPermissionDenied", "message": "m" * 900}, indent=2))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "big.sif"
        src.write_bytes(b"x" * 64)

        out = transfer.upload("demo_project", "hpc", str(src), "/w/scratch/demo_project/big.sif",
                              access_path=str(_globus_access(tmp_path)))
        assert out["outcome"] == "broke", out
        assert out["error"].startswith("The endpoint requires a recent login with your example.edu "
                                       "identity — run `globus session update example.edu` (browser), "
                                       "then retry. `globus stat` no-overwrite check failed"), out["error"]
        assert [c[:2] for c in calls] == [["globus", "stat"]], "nothing was submitted"

    @pytest.mark.integration
    def test_past_the_wait_cap_a_task_held_up_by_this_machines_endpoint_says_so(self, tmp_path, monkeypatch):
        """The endpoint went away after the submit (the app was closed, the laptop slept)."""
        clock = {"t": 0.0}
        monkeypatch.setattr(transfer_providers.time, "perf_counter", lambda: clock["t"])
        monkeypatch.setattr(transfer_providers.time, "sleep",
                            lambda s: clock.__setitem__("t", clock["t"] + s))

        def fake_run(argv, *a, **kw):
            if argv[:2] == ["globus", "endpoint"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"gcp_connected": True}))
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "ACTIVE", "nice_status": "GC_NOT_CONNECTED"}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "x.txt"
        src.write_text("hi")
        out = transfer_providers.GlobusProvider(_GLOBUS).upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path="/w/u/x.txt", local_sha256="0" * 64, timeout=600)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_sync_wait_exceeded"), out
        assert ("Globus reports this machine's endpoint as GC_NOT_CONNECTED: the task moves again once "
                "Globus Connect Personal is running here.") in out["error"]

    @pytest.mark.integration
    @pytest.mark.parametrize("nice, said", [("ENDPOINT_ERROR", True), ("OK", False), ("Queued", False), (None, False)])
    def test_past_the_wait_cap_a_state_globus_reports_as_not_ok_is_named(self, tmp_path, monkeypatch, nice, said):
        clock = {"t": 0.0}
        monkeypatch.setattr(transfer_providers.time, "perf_counter", lambda: clock["t"])
        monkeypatch.setattr(transfer_providers.time, "sleep",
                            lambda s: clock.__setitem__("t", clock["t"] + s))

        def fake_run(argv, *a, **kw):
            if argv[:2] == ["globus", "endpoint"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"gcp_connected": True}))
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            return MagicMock(returncode=0, stderr="", stdout=json.dumps({"status": "ACTIVE", "nice_status": nice}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "x.txt"
        src.write_text("hi")
        out = transfer_providers.GlobusProvider(_GLOBUS).upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path="/w/u/x.txt", local_sha256="0" * 64, timeout=600)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_sync_wait_exceeded"), out
        assert ("Globus reports the task's state as ENDPOINT_ERROR: it may not move until that is put right."
                in out["error"]) is said
        assert "Globus reports" not in out["error"] or said

    @pytest.mark.integration
    def test_past_the_wait_cap_the_receipt_says_still_running_and_the_status_call_finishes_it(
            self, tmp_path, monkeypatch):
        clock = {"t": 0.0, "done": False}
        monkeypatch.setattr(transfer_providers.time, "perf_counter", lambda: clock["t"])
        monkeypatch.setattr(transfer_providers.time, "sleep",
                            lambda s: clock.__setitem__("t", clock["t"] + s))
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            if argv[:2] == ["globus", "stat"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"code": "NotFound"}))
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:2] == ["globus", "rename"]:
                return MagicMock(returncode=0, stderr="", stdout="")
            status = "SUCCEEDED" if clock["done"] else "ACTIVE"
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": status, "nice_status": None, "files_transferred": 1}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "big.sif"
        src.write_bytes(b"x" * 64)

        out = transfer.upload("demo_project", "hpc", str(src), "/w/scratch/demo_project/big.sif",
                              access_path=str(_globus_access(tmp_path)))
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_sync_wait_exceeded"), out
        assert "this machine's endpoint" not in out["error"]
        assert out["task_id"] == _TASK_ID
        assert out["partial_path"] == "/w/scratch/demo_project/.big.sif.partial"
        assert not any(c[:2] == ["globus", "rename"] for c in calls), "nothing in place yet"
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "still running" and "Failed" not in rec["summary"]
        assert rec["pending_rename"] == {"env": "hpc", "from": "/w/scratch/demo_project/.big.sif.partial",
                                         "to": "/w/scratch/demo_project/big.sif"}

        clock["done"] = True
        env = {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(env, _TASK_ID)
        assert (st["outcome"], st["renamed_to"]) == ("proven", "/w/scratch/demo_project/big.sif"), st
        assert calls[-1] == ["globus", "rename", _REMOTE_EP,
                             "/w/scratch/demo_project/.big.sif.partial",
                             "/w/scratch/demo_project/big.sif"]
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "uploaded" and "pending_rename" not in rec

        calls.clear()
        again = transfer.resolve_globus_task(env, _TASK_ID)
        assert again["outcome"] == "proven" and "renamed_to" not in again
        assert not any(c[:2] == ["globus", "rename"] for c in calls), "renamed once"

    @pytest.mark.integration
    def test_a_task_that_cannot_finish_is_cancelled(self, tmp_path, monkeypatch):
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:3] == ["globus", "task", "cancel"]:
                return MagicMock(returncode=0, stderr="", stdout="")
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "INACTIVE", "nice_status": "Creds Expired"}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "x.txt"
        src.write_text("hi")
        out = transfer_providers.GlobusProvider(_GLOBUS).upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path="/w/u/x.txt",
            local_sha256="0" * 64, timeout=60)
        assert out["code"] == "transfer.globus_task_inactive", out
        assert ["globus", "task", "cancel", _TASK_ID] in calls
        assert "cancelled, so a retry cannot race it" in out["error"]

    @pytest.mark.integration
    def test_an_upload_whose_end_was_not_seen_holds_its_destination_until_resolved(
            self, tmp_path, monkeypatch):
        state = {"show": "error"}
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            if argv[:2] == ["globus", "stat"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"code": "NotFound"}))
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if state["show"] == "error":
                return MagicMock(returncode=1, stderr="Token expired", stdout="")
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "FAILED", "fatal_error": {"code": "ENDPOINT_ERROR", "description": "disk full"}}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "big.sif"
        src.write_bytes(b"x" * 64)
        access = str(_globus_access(tmp_path))
        dest = "/w/scratch/demo_project/big.sif"

        out = transfer.upload("demo_project", "hpc", str(src), dest, access_path=access)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_task_unobserved"), out
        assert out["partial_path"] == "/w/scratch/demo_project/.big.sif.partial"
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "still running" and rec["pending_rename"]["to"] == dest

        again = transfer.upload("demo_project", "hpc", str(src), dest, access_path=access)
        assert (again["outcome"], again["code"]) == ("loop", "transfer.in_flight"), again
        assert "project_name='demo_project', compute_env_name='hpc'" in again["remedy"]
        assert again["task_id"] == _TASK_ID and not any(c[:2] == ["globus", "transfer"] for c in calls[3:])

        state["show"] = "failed"
        env = {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(env, _TASK_ID)
        assert st["code"] == "transfer.task_failed" and st["partial_path"].endswith(".big.sif.partial"), st
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "failed" and "pending_rename" not in rec
        assert transfer.upload("demo_project", "hpc", str(src), dest,
                               access_path=access)["code"] != "transfer.in_flight"

    @pytest.mark.integration
    @pytest.mark.parametrize("again_as,project", [("/w/common/ref/", "demo_project"),
                                                  ("/w/common//ref", "demo_project"),
                                                  ("/w/common/ref", "other_project")],
                             ids=["trailing_slash", "double_slash", "another_project"])
    def test_the_hold_is_on_the_place_however_it_is_named_and_whoever_asks(
            self, tmp_path, monkeypatch, again_as, project):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _unobserved_globus(calls, {"show": "error"}))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert first["code"] == "transfer.globus_task_unobserved", first
        again = transfer.upload(project, "hpc", str(src), again_as, access_path=access)
        assert again["code"] == "transfer.in_flight", again
        assert sum(c[:2] == ["globus", "transfer"] for c in calls) == 1, "one task, never a second"

    @pytest.mark.integration
    def test_a_task_that_succeeded_short_of_the_whole_copy_clears_the_way(self, tmp_path, monkeypatch):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], state))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                                access_path=str(_globus_access(tmp_path)))
        state["show"] = "SUCCEEDED"
        real = subprocess.run

        def skipped(argv, *a, **kw):
            if argv[:3] == ["globus", "task", "show"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                    {"status": "SUCCEEDED", "files_transferred": 0, "files_skipped": 1}))
            return real(argv, *a, **kw)
        monkeypatch.setattr(subprocess, "run", skipped)
        env = {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(env, _TASK_ID)
        assert st["code"] == "transfer.task_incomplete", st
        rec = json.loads(Path(first["manifest"]).read_text())
        assert rec["outcome"] == "failed" and "pending_rename" not in rec

    @pytest.mark.integration
    def test_on_another_wire_the_hold_does_not_apply(self, tmp_path, monkeypatch):
        """globus_task_status cannot resolve a task on an env that no longer speaks Globus,
        so a hold there would never lift."""
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], {"show": "error"}))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=str(_globus_access(tmp_path)))
        monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: MagicMock(returncode=1, stdout="", stderr="no ssh"))
        (tmp_path / "scp").mkdir()
        out = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                              access_path=str(_globus_access(tmp_path / "scp", wire="scp")))
        assert out["code"] != "transfer.in_flight", out

    @pytest.mark.integration
    def test_a_rename_with_nothing_left_to_rename_clears_the_way(self, tmp_path, monkeypatch):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], state))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        state["show"] = "SUCCEEDED"
        env = {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(env, _TASK_ID)
        assert st["code"] == "transfer.task_rename_failed" and "upload it again" in st["remedy"], st
        assert json.loads(Path(first["manifest"]).read_text())["outcome"] == "failed"
        state["show"] = "error"
        assert transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                               access_path=access)["code"] != "transfer.in_flight"

    @pytest.mark.integration
    @pytest.mark.parametrize("there,code,outcome,held,remedy", [
        ({"/w/common/.ref.partial"}, "transfer.task_rename_failed", "not yet in place", True,
         "removed on the cluster, it clears the way"),
        ({"/w/common/.ref.partial", "unreadable:/w/common/ref"}, "transfer.task_rename_failed",
         "not yet in place", True, "can be read: it renames, or says what is at each name"),
        ({"unreadable:/w/common/ref"}, "transfer.task_rename_failed",
         "not yet in place", True, "can be read: it renames, or says what is at each name"),
        ({"/w/common/ref"}, "transfer.task_rename_unconfirmed", "unconfirmed", False, "compare"),
        ({"/w/common/.ref.partial", "/w/common/ref"}, "transfer.task_rename_blocked", "failed", False,
         "upload to another path"),
    ], ids=["partial_only_retries", "destination_unreadable_retries",
            "partial_gone_destination_unreadable_retries", "destination_only_unconfirmed",
            "both_nothing_replaced"])
    def test_a_rename_that_did_not_answer_holds_only_while_a_retry_can_make_it(
            self, tmp_path, monkeypatch, there, code, outcome, held, remedy):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], state))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        state.update(show="SUCCEEDED", there=there)
        env = {**_env_ssh(), "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(env, _TASK_ID)
        assert st["code"] == code and remedy in st["remedy"], st
        rec = json.loads(Path(first["manifest"]).read_text())
        assert rec["outcome"] == outcome
        if held:                    # what was seen at each name, not what the rename said
            seen_partial = ("holds a file" if "/w/common/.ref.partial" in there else "nothing is at")
            assert f"{seen_partial}" in rec["reason"] and "verified bytes" not in rec["reason"]
            assert "verified bytes" not in st["error"]
        state["show"] = "error"
        again = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert (again["code"] == "transfer.in_flight") is held, again

    @pytest.mark.integration
    def test_a_task_resolved_from_another_env_changes_nothing(self, tmp_path, monkeypatch):
        state = {"show": "error"}
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _unobserved_globus(calls, state))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                                access_path=str(_globus_access(tmp_path)))
        state["show"] = "SUCCEEDED"
        other = {**_env_ssh(), "name": "hpc2", "data_transfer": {"type": "globus", "globus": _GLOBUS}}
        st = transfer.resolve_globus_task(other, _TASK_ID)
        assert st["code"] == "transfer.task_other_env", st
        assert "compute_env_name='hpc'" in st["remedy"] and "project_name='demo_project'" in st["remedy"]
        assert not any(c[:2] == ["globus", "rename"] for c in calls)
        assert json.loads(Path(first["manifest"]).read_text())["outcome"] == "still running"

    @pytest.mark.integration
    def test_a_receipt_that_is_not_a_record_is_passed_over(self, tmp_path, monkeypatch):
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], {"show": "error"}))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        (Path(first["manifest"]).parent / "zzzz.json").write_text("[1, 2]")
        again = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert again["code"] == "transfer.in_flight", again

    @pytest.mark.integration
    def test_a_task_whose_cancel_failed_is_still_running_not_failed(self, tmp_path, monkeypatch):
        def fake_run(argv, *a, **kw):
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:3] == ["globus", "task", "cancel"]:
                return MagicMock(returncode=1, stderr="network unreachable", stdout="")
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "INACTIVE", "nice_status": "Creds Expired"}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "x.txt"
        src.write_text("hi")
        out = transfer_providers.GlobusProvider(_GLOBUS).upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path="/w/u/x.txt",
            local_sha256="0" * 64, timeout=60)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_task_unobserved"), out
        assert out["partial_path"] == "/w/u/.x.txt.partial" and "Creds Expired" in out["error"]

    @pytest.mark.integration
    def test_a_download_whose_end_was_not_seen_keeps_what_it_wrote_under_its_partial_name(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "error"}))
        local = tmp_path / "out.bam"
        out = transfer_providers.GlobusProvider(_GLOBUS).download_one(
            env=_env_ssh(), abs_remote_path="/w/u/out.bam", local_path=local, timeout=60)
        assert out["outcome"] == "loop", out
        assert out["partial_path"] == str(tmp_path / ".out.bam.partial")
        assert (tmp_path / ".out.bam.partial").exists(), \
            "deleting it under a live task is a race, not a cleanup"
        assert not local.exists(), "a file still arriving would read as the output"

    @pytest.mark.integration
    def test_a_download_whose_end_was_not_seen_holds_its_destination_and_is_put_in_place(
            self, tmp_path, monkeypatch):
        state = {"show": "error"}
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _globus_download(calls, state))
        access = str(_globus_access(tmp_path))
        local = tmp_path / "out.bam"
        part = tmp_path / ".out.bam.partial"

        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(local), access_path=access)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_task_unobserved"), out
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "still running"
        assert rec["pending_rename"] == {"env": "hpc", "from": str(part), "to": str(local)}

        again = transfer.download("other_project", "hpc", "/w/scratch/other_project/out.bam",
                                  str(local), access_path=access)
        assert (again["outcome"], again["code"]) == ("loop", "transfer.in_flight"), again
        assert sum(c[:2] == ["globus", "transfer"] for c in calls) == 1, "one task, never a second"

        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["renamed_to"]) == ("proven", str(local)), st
        assert local.read_bytes() == b"BAM\x01" * 8 and not part.exists()
        assert st["local_sha256"] == _sha(local)
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "downloaded" and "pending_rename" not in rec
        assert rec["summary"].startswith("Downloaded out.bam") and rec["verified"]

        again = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert again["outcome"] == "proven" and "renamed_to" not in again, "put in place once"

    @pytest.mark.integration
    def test_a_download_whose_task_failed_removes_what_arrived_and_clears_the_way(
            self, tmp_path, monkeypatch):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        access = str(_globus_access(tmp_path))
        local = tmp_path / "out.bam"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(local), access_path=access)
        state["show"] = "FAILED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert st["code"] == "transfer.task_failed" and "partial_path" not in st, st
        assert not local.exists() and not (tmp_path / ".out.bam.partial").exists()
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "failed" and "pending_rename" not in rec
        assert rec["summary"].startswith("Failed to download out.bam from hpc")
        state["show"] = "error"
        assert transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                 str(local), access_path=access)["code"] != "transfer.in_flight"

    @pytest.mark.integration
    @pytest.mark.parametrize("meanwhile,outcome,code,remedy,receipt", [
        ("theirs", "broke", "transfer.task_rename_blocked", "download to another path", "failed"),
        ("gone", "broke", "transfer.task_rename_failed", "download it again", "failed"),
        ("moved", "degraded", "transfer.task_rename_unconfirmed", "compare", "unconfirmed"),
    ], ids=["destination_written_meanwhile", "nothing_left_to_put_in_place",
            "partial_gone_destination_there"])
    def test_a_succeeded_download_that_cannot_be_put_in_place_replaces_nothing(
            self, tmp_path, monkeypatch, meanwhile, outcome, code, remedy, receipt):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        local = tmp_path / "out.bam"
        part = tmp_path / ".out.bam.partial"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(local), access_path=str(_globus_access(tmp_path)))
        if meanwhile == "theirs":
            local.write_bytes(b"theirs")
        elif meanwhile == "gone":
            part.unlink()
        else:                       # a rename made, its receipt never rewritten
            part.rename(local)
        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["code"]) == (outcome, code) and remedy in st["remedy"], st
        assert not part.exists()
        assert {"theirs": local.read_bytes() == b"theirs" if local.exists() else False,
                "gone": not local.exists(),
                "moved": local.exists() and local.read_bytes() == b"BAM\x01" * 8}[meanwhile]
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == receipt
        again = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert again["outcome"] == ("degraded" if meanwhile == "moved" else "broke"), again

    @pytest.mark.integration
    @pytest.mark.parametrize("moved,whole", [(3, True), (2, False)])
    def test_a_directory_download_is_put_in_place_only_holding_every_file_the_task_moved(
            self, tmp_path, monkeypatch, moved, whole):
        tree = tmp_path / "far"
        (tree / "sub").mkdir(parents=True)
        for rel in ("a.txt", "b.txt", "sub/c.txt"):
            (tree / rel).write_text(rel)
        state = {"show": "error", "tree": tree, "task": {"files_transferred": moved}}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        local = tmp_path / "results"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/results",
                                str(local), access_path=str(_globus_access(tmp_path)))
        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert not (tmp_path / ".results.partial").exists()
        if not whole:
            assert st["code"] == "transfer.task_rename_failed" and "moved 2 file(s)" in st["error"], st
            assert not local.exists()
            return
        assert st["outcome"] == "proven" and st["files"] == 3, st
        assert sorted(p.relative_to(local).as_posix() for p in local.rglob("*") if p.is_file()) \
            == ["a.txt", "b.txt", "sub/c.txt"]
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["files"] == 3 and Path(rec["checksums"]).read_text().count("\n") == 3

    @pytest.mark.integration
    def test_a_directory_upload_mirrors_into_its_partial(self, tmp_path, monkeypatch):
        calls: list = []

        def fake_run(argv, *a, **kw):
            calls.append(argv)
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:2] == ["globus", "rename"]:
                return MagicMock(returncode=0, stderr="", stdout="")
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "SUCCEEDED", "nice_status": None, "files_transferred": 1}))
        monkeypatch.setattr(subprocess, "run", fake_run)
        src = tmp_path / "results"
        src.mkdir()
        (src / "a.txt").write_text("a")
        out = transfer_providers.GlobusProvider(_GLOBUS).upload_one(
            env=_env_ssh(), local_path=src, abs_remote_path="/w/u/results",
            local_sha256="", timeout=60, tree=transfer._scan_tree(src)[0])
        assert out["outcome"] == "proven", out
        submit = next(c for c in calls if c[:2] == ["globus", "transfer"])
        assert submit[3] == f"{_REMOTE_EP}:/w/u/.results.partial"
        assert "--delete-destination-extra" in submit, \
            "files an earlier attempt left in the partial must not ride into place"

    @pytest.mark.integration
    @pytest.mark.parametrize("direction", ["upload", "download"])
    def test_a_call_that_dies_while_it_waits_still_holds_its_destination(
            self, tmp_path, monkeypatch, direction):
        """The receipt is written once the task exists, not when the call returns: a
        server restarted, or a background job cancelled, mid-wait leaves the hold."""
        class Died(BaseException):
            pass
        state = {"show": "error"}
        calls: list = []
        fake = (_unobserved_globus if direction == "upload" else _globus_download)(calls, state)

        def dies_while_waiting(argv, *a, **kw):
            if argv[:3] == ["globus", "task", "show"]:
                raise Died
            return fake(argv, *a, **kw)
        access = str(_globus_access(tmp_path))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        local = tmp_path / "out.bam"
        go = {"upload": lambda: transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                                                access_path=access),
              "download": lambda: transfer.download("demo_project", "hpc",
                                                    "/w/scratch/demo_project/out.bam", str(local),
                                                    access_path=access)}[direction]
        monkeypatch.setattr(subprocess, "run", dies_while_waiting)
        with pytest.raises(Died):
            go()
        monkeypatch.setattr(subprocess, "run", fake)
        again = go()
        assert (again["outcome"], again["code"]) == ("loop", "transfer.in_flight"), again
        assert sum(c[:2] == ["globus", "transfer"] for c in calls) == 1, "one task, never a second"
        if direction == "download":
            assert (tmp_path / ".out.bam.partial").exists(), "the live task's bytes stay where they land"

    @pytest.mark.integration
    def test_a_download_still_landing_holds_its_local_path_against_every_env(self, tmp_path, monkeypatch):
        calls: list = []
        monkeypatch.setattr(subprocess, "run", _globus_download(calls, {"show": "error"}))
        access = str(_two_env_access(tmp_path))
        local = tmp_path / "out.bam"
        first = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                  str(local), access_path=access)
        assert first["code"] == "transfer.globus_task_unobserved", first
        again = transfer.download("other_project", "hpc2", "/w/scratch/other_project/out.bam",
                                  str(local), access_path=access)
        assert (again["outcome"], again["code"]) == ("loop", "transfer.in_flight"), again
        assert "project_name='demo_project', compute_env_name='hpc'" in again["remedy"]
        assert (tmp_path / ".out.bam.partial").exists()
        assert not any(c[0] in ("ssh", "scp") for c in calls), "nothing was sent"

    @pytest.mark.integration
    def test_a_download_hold_lifts_once_its_env_no_longer_speaks_globus(self, tmp_path, monkeypatch):
        """globus_task_status cannot resolve a task on an env that no longer speaks Globus,
        so a hold there would never lift."""
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "error"}))
        local = tmp_path / "out.bam"
        transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                          access_path=str(_two_env_access(tmp_path)))
        monkeypatch.setattr(subprocess, "run", lambda argv, *a, **kw: MagicMock(
            returncode=1, stdout="", stderr="no ssh"))
        (tmp_path / "scp").mkdir()
        out = transfer.download("demo_project", "hpc2", "/w/scratch/demo_project/out.bam", str(local),
                                access_path=str(_two_env_access(tmp_path / "scp", hpc_wire="scp",
                                                                hpc2_wire="globus")))
        assert out["code"] != "transfer.in_flight", out

    @pytest.mark.integration
    def test_an_upload_still_landing_does_not_hold_a_download_to_the_same_path(self, tmp_path, monkeypatch):
        zone = tmp_path.resolve() / "zone"
        (zone / "demo_project").mkdir(parents=True)
        access = str(_two_env_access(tmp_path, scratch=str(zone)))
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], {"show": "error"}))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        same = str(zone / "demo_project" / "ref.fa")
        up = transfer.upload("demo_project", "hpc", str(src), same, access_path=access)
        assert up["code"] == "transfer.globus_task_unobserved", up
        down = transfer.download("demo_project", "hpc", str(zone / "demo_project" / "other.fa"), same,
                                 access_path=access)
        assert down["code"] != "transfer.in_flight", down

    @pytest.mark.integration
    def test_a_destination_that_appears_during_a_globus_download_is_never_replaced(
            self, tmp_path, monkeypatch):
        local = tmp_path / "out.bam"
        fake = _globus_download([], {"show": "SUCCEEDED"})

        def another_arrives(argv, *a, **kw):
            out = fake(argv, *a, **kw)
            if argv[:2] == ["globus", "transfer"]:
                local.write_bytes(b"theirs")
            return out
        monkeypatch.setattr(subprocess, "run", another_arrives)
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                                access_path=str(_globus_access(tmp_path)))
        assert (out["outcome"], out["code"]) == ("refused", "transfer.local_exists"), out
        assert out["task_id"] == _TASK_ID and local.read_bytes() == b"theirs"
        assert not (tmp_path / ".out.bam.partial").exists()
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "refused" and "pending_rename" not in rec
        later = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (later["outcome"], later["code"]) == ("broke", "transfer.task_transfer_unplaced"), \
            "a task that succeeded is not a transfer that did"
        assert later["transfer"] == "refused" and later["manifest"] == out["manifest"]

    @pytest.mark.integration
    @pytest.mark.parametrize("direction", ["upload", "download"])
    def test_globus_task_status_leaves_a_transfer_to_the_call_still_waiting_on_it(
            self, tmp_path, monkeypatch, direction):
        """While the call that started a transfer lives, it alone puts the bytes in
        place; globus_task_status, asked meanwhile, says so and changes nothing."""
        meanwhile: dict = {}
        local = tmp_path / "out.bam"

        def globus(argv, *a, **kw):
            if argv[:2] == ["globus", "stat"]:          # an upload's destination is free, a download's source there
                return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                    {"name": "x", "type": "file"} if direction == "download" else {"code": "NotFound"}))
            if argv[:2] == ["globus", "transfer"]:
                if direction == "download":
                    Path(argv[3].split(":", 1)[1]).write_bytes(b"BAM\x01" * 8)
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:2] in (["globus", "rename"], ["globus", "endpoint"]):
                return MagicMock(returncode=0, stderr="", stdout="")
            if "asked" not in meanwhile:            # another process asks while this call waits
                meanwhile["asked"] = None
                meanwhile["asked"] = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "SUCCEEDED", "files_transferred": 1}))
        monkeypatch.setattr(subprocess, "run", globus)
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        out = (transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
               if direction == "upload" else
               transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                                 access_path=access))
        asked = meanwhile["asked"]
        assert (asked["outcome"], asked["code"]) == ("loop", "transfer.task_call_waiting"), asked
        assert "renamed_to" not in asked
        assert out["outcome"] == "proven", out
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == ("uploaded" if direction == "upload" else "downloaded")
        assert "pending_rename" not in rec
        if direction == "download":
            assert local.read_bytes() == b"BAM\x01" * 8

    @pytest.mark.integration
    def test_a_rename_that_fails_keeps_the_task_on_the_receipt(self, tmp_path, monkeypatch):
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "SUCCEEDED"}))

        def refused_by_the_filesystem(part, dst):
            raise PermissionError(13, "Permission denied", str(dst))
        monkeypatch.setattr(transfer, "_into_place", refused_by_the_filesystem)
        local = tmp_path / "out.bam"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                                access_path=str(_globus_access(tmp_path)))
        assert out["outcome"] == "broke" and out["task_id"] == _TASK_ID, out
        assert "Permission denied" in out["error"]
        assert not local.exists() and not (tmp_path / ".out.bam.partial").exists()
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "failed" and rec["globus_task_id"] == _TASK_ID and rec["zone"] == "scratch"
        later = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (later["outcome"], later["code"]) == ("broke", "transfer.task_transfer_unplaced"), later

    @pytest.mark.integration
    def test_the_hold_is_on_the_file_however_its_folder_is_named(self, tmp_path, monkeypatch):
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "error"}))
        access = str(_globus_access(tmp_path))
        first = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                  str(tmp_path / "link" / "out.bam"), access_path=access)
        assert first["code"] == "transfer.globus_task_unobserved", first
        again = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                  str(tmp_path / "real" / "out.bam"), access_path=access)
        assert again["code"] == "transfer.in_flight", again

    @pytest.mark.integration
    def test_an_upload_hold_is_on_its_own_cluster_only(self, tmp_path, monkeypatch):
        """The same path on two clusters is two files."""
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], {"show": "error"}))
        access = str(_two_env_access(tmp_path, hpc2_wire="globus"))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert first["code"] == "transfer.globus_task_unobserved", first
        other = transfer.upload("demo_project", "hpc2", str(src), "/w/common/ref", access_path=access)
        assert other["code"] == "transfer.globus_task_unobserved", other

    @pytest.mark.integration
    def test_a_receipt_finished_before_the_hold_is_read_again_under_it(self, tmp_path, monkeypatch):
        """The call that started the transfer may finish it between globus_task_status
        finding its receipt and taking the hold on it."""
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        local = tmp_path / "out.bam"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                                access_path=str(_globus_access(tmp_path)))
        real_hold = transfer._hold_receipt

        def finished_first(path):
            (tmp_path / ".out.bam.partial").rename(local)
            rec = json.loads(path.read_text())
            rec.pop("pending_rename")
            rec["outcome"] = "downloaded"
            path.write_text(json.dumps(rec))
            return real_hold(path)
        monkeypatch.setattr(transfer, "_hold_receipt", finished_first)
        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert st["outcome"] == "proven" and st["transfer"] == "downloaded", st
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == "downloaded"

    @pytest.mark.integration
    def test_a_hold_that_cannot_be_taken_is_said_and_changes_nothing(self, tmp_path, monkeypatch):
        import errno
        import fcntl
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(tmp_path / "out.bam"), access_path=str(_globus_access(tmp_path)))

        def no_locks(fd, op):
            raise OSError(errno.ENOLCK, "No locks available")
        monkeypatch.setattr(fcntl, "flock", no_locks)
        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["code"]) == ("broke", "transfer.receipt_hold_failed"), st
        assert "No locks available" in st["error"] and "$BIOINF_WORKSPACE" in st["remedy"]
        assert json.loads(Path(out["manifest"]).read_text())["outcome"] == "still running"
        assert (tmp_path / ".out.bam.partial").exists()

    @pytest.mark.integration
    def test_a_rename_globus_task_status_cannot_make_is_held_for_a_retry(self, tmp_path, monkeypatch):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        local = tmp_path / "out.bam"
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam", str(local),
                                access_path=str(_globus_access(tmp_path)))
        real_into_place = transfer._into_place

        def refused_by_the_filesystem(part, dst):
            raise PermissionError(13, "Permission denied", str(dst))
        monkeypatch.setattr(transfer, "_into_place", refused_by_the_filesystem)
        state["show"] = "SUCCEEDED"
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["code"]) == ("broke", "transfer.task_rename_failed"), st
        assert "retries the rename" in st["remedy"] and st["partial_path"] == str(tmp_path / ".out.bam.partial")
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "not yet in place" and "Permission denied" in rec["reason"]
        assert rec["pending_rename"]["to"] == str(local) and "succeeded" in rec["summary"]
        monkeypatch.setattr(transfer, "_into_place", real_into_place)
        again = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert again["renamed_to"] == str(local) and local.read_bytes() == b"BAM\x01" * 8, again
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "downloaded" and "reason" not in rec

    @pytest.mark.integration
    def test_a_sync_upload_whose_rename_did_not_answer_leaves_it_to_globus_task_status(
            self, tmp_path, monkeypatch):
        renames = {"answer": 1}
        calls: list = []

        def globus(argv, *a, **kw):
            calls.append(argv)
            if argv[:2] == ["globus", "stat"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"code": "NotFound"}))
            if argv[:2] == ["globus", "transfer"]:
                return MagicMock(returncode=0, stderr="", stdout=json.dumps({"task_id": _TASK_ID}))
            if argv[:2] == ["globus", "rename"]:
                return MagicMock(returncode=renames["answer"], stderr="Connection reset", stdout="")
            return MagicMock(returncode=0, stderr="", stdout=json.dumps(
                {"status": "SUCCEEDED", "files_transferred": 1}))
        monkeypatch.setattr(subprocess, "run", globus)
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        access = str(_globus_access(tmp_path))
        out = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert (out["outcome"], out["code"]) == ("loop", "transfer.globus_rename_unanswered"), out
        assert out["task_id"] == _TASK_ID and "globus_task_status(" in out["remedy"]
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["globus_task_id"] == _TASK_ID and rec["pending_rename"]["to"] == "/w/common/ref"
        assert rec["command"].startswith("globus transfer") and rec["outcome"] == "not yet in place"
        assert "Connection reset" in rec["reason"]
        again = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref", access_path=access)
        assert again["code"] == "transfer.in_flight" and "not yet in place" in again["error"], again
        assert "not yet in place" in json.loads(Path(again["manifest"]).read_text())["reason"]
        renames["answer"] = 0
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert st["renamed_to"] == "/w/common/ref" and st["manifest"] == out["manifest"], st
        rec = json.loads(Path(out["manifest"]).read_text())
        assert rec["outcome"] == "uploaded" and "reason" not in rec

    @pytest.mark.integration
    def test_a_receipt_older_than_the_partial_name_is_not_read_as_unplaced(self, tmp_path, monkeypatch):
        """Before downloads landed under a partial name, a download past the wait cap
        landed at its destination, its receipt "still running" with no rename."""
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "SUCCEEDED"}))
        day = transfer._record_root() / "transfer_history" / "demo_project" / "2026-10-01"
        day.mkdir(parents=True)
        (day / "2026-10-01T00-00-00Z_download_abc.json").write_text(json.dumps({
            "outcome": "still running", "direction": "download", "transport": "globus",
            "globus_task_id": _TASK_ID, "project": "demo_project"}))
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["transfer"]) == ("proven", "still running"), st

    @pytest.mark.integration
    def test_an_ended_transfer_is_read_without_a_hold(self, tmp_path, monkeypatch):
        import errno
        import fcntl
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "SUCCEEDED"}))
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(tmp_path / "out.bam"), access_path=str(_globus_access(tmp_path)))
        assert out["outcome"] == "proven", out

        def no_locks(fd, op):
            raise OSError(errno.ENOLCK, "No locks available")
        monkeypatch.setattr(fcntl, "flock", no_locks)
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert (st["outcome"], st["transfer"]) == ("proven", "downloaded"), st

    @pytest.mark.integration
    def test_a_transfer_runs_on_where_no_hold_can_be_taken(self, tmp_path, monkeypatch):
        import errno
        import fcntl
        monkeypatch.setattr(subprocess, "run", _globus_download([], {"show": "SUCCEEDED"}))

        def no_locks(fd, op):
            raise OSError(errno.ENOLCK, "No locks available")
        monkeypatch.setattr(fcntl, "flock", no_locks)
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(tmp_path / "out.bam"), access_path=str(_globus_access(tmp_path)))
        assert out["outcome"] == "proven", out

    @pytest.mark.integration
    def test_a_receipt_the_hold_cannot_open_names_the_receipt(self, tmp_path, monkeypatch):
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _globus_download([], state))
        out = transfer.download("demo_project", "hpc", "/w/scratch/demo_project/out.bam",
                                str(tmp_path / "out.bam"), access_path=str(_globus_access(tmp_path)))
        Path(out["manifest"]).chmod(0o444)
        state["show"] = "SUCCEEDED"
        try:
            st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        finally:
            Path(out["manifest"]).chmod(0o644)
        assert st["code"] == "transfer.receipt_hold_failed" and "readable and writable" in st["remedy"], st

    @pytest.mark.integration
    def test_a_rename_that_does_not_answer_is_not_said_to_have_failed(self, monkeypatch):
        def slow(argv, *a, **kw):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        monkeypatch.setattr(subprocess, "run", slow)
        out = transfer_providers.GlobusProvider(_GLOBUS).rename("/w/u/.x.partial", "/w/u/x", timeout=60)
        assert out["code"] == "transfer.globus_rename_failed", out
        assert "did not answer within 60s; it may have been made" in out["error"]
        assert "did not run" not in out["error"]

    @pytest.mark.integration
    def test_a_rename_that_completes_while_it_is_looked_at_is_not_read_as_blocked(
            self, tmp_path, monkeypatch):
        """The partial is seen, then the destination: a rename that had not answered and
        completes between the two looks would leave both seen at once."""
        state = {"show": "error"}
        monkeypatch.setattr(subprocess, "run", _unobserved_globus([], state))
        src = tmp_path / "ref.fa"
        src.write_bytes(b">c\nACGT\n")
        first = transfer.upload("demo_project", "hpc", str(src), "/w/common/ref",
                                access_path=str(_globus_access(tmp_path)))
        looks = {"partial": 0}
        base = _unobserved_globus([], state)

        def completing(argv, *a, **kw):
            if argv[:2] == ["globus", "stat"] and argv[2].endswith("/w/common/.ref.partial"):
                looks["partial"] += 1
                state["there"] = ({"/w/common/.ref.partial", "/w/common/ref"} if looks["partial"] == 1
                                  else {"/w/common/ref"})
            return base(argv, *a, **kw)
        monkeypatch.setattr(subprocess, "run", completing)
        state.update(show="SUCCEEDED", there={"/w/common/.ref.partial"})
        st = transfer.resolve_globus_task(_globus_env(), _TASK_ID)
        assert st["code"] == "transfer.task_rename_unconfirmed", st
        assert json.loads(Path(first["manifest"]).read_text())["outcome"] == "unconfirmed"
