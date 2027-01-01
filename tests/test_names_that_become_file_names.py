"""A name a caller types for an environment, an install draft or a job becomes a file or a
directory name. One rule (`workspace.not_a_file_name`) says which names can: a tool that
takes a new name refuses any other, a lookup by one finds nothing, and no path is built
from one, so nothing is written, read or deleted outside the folder the thing is kept in.
"""
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from agent.mcp_tools import freeze_tools
from agent.skills import workspace
from agent.skills.env_manager import EnvManager
from agent.skills.job_manager import JobManager
from agent.skills.pipeline_state import PipelineState

CONFIG = yaml.safe_load((Path(__file__).resolve().parent.parent / "config" / "agent_config.yaml").read_text())

#: Each would put its file somewhere else, or nowhere a listing shows.
NOT_NAMES = ["../x", "a/b", "/abs", "..", ".hidden", "", "x y", "x\n", "-x", "x" * 129]


def _everything_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# ── the rule ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    "bwa", "smoke_samtools", "A1", "0x", "x" * 128,
    "upload.my_project.2b4cc36f", "stage_apptainer_image.samtools-1.21-linux-amd64-none.39c03e73"])
def test_a_plain_name_is_a_file_name(name):
    assert workspace.not_a_file_name(name, "name") == ""
    assert workspace.file_name(name, "name") == name


@pytest.mark.parametrize("name", NOT_NAMES + [None, 5])
def test_any_other_name_is_not_and_the_reason_names_it(name):
    why = workspace.not_a_file_name(name, "job_id")
    assert why.startswith(f"job_id {name!r} cannot be a file name") and "letters, digits" in why
    with pytest.raises(workspace.NotAFileName) as raised:
        workspace.file_name(name, "job_id")
    assert str(raised.value) == why


# ── install drafts ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", NOT_NAMES)
def test_a_draft_is_not_started_under_a_name_that_is_not_a_file_name(name):
    drafts = PipelineState(CONFIG)
    answer = drafts.start(name, "an install")
    assert (answer["outcome"], answer["code"], answer["success"]) == (
        "refused", "pipeline_state.name_not_a_file_name", False)
    assert repr(name) in answer["error"]
    assert _everything_under(drafts.drafts_dir.parent) == [drafts.drafts_dir.name]


def test_a_lookup_by_such_a_name_finds_no_draft_and_touches_no_file():
    drafts = PipelineState(CONFIG)
    beside = drafts.drafts_dir.parent / "x.draft.yaml"       # where "../x" would point
    beside.write_text("pipeline_name: someone elses\n")
    assert drafts.get_draft("../x") is None
    assert drafts.cache_search_result("../x", "samtools", {"description": "d"}) is False
    assert drafts.discard("../x") == {"pipeline_id": "../x", "existed": False}
    drafts.delete_draft_file("../x")
    assert beside.read_text() == "pipeline_name: someone elses\n"
    assert not list(drafts.drafts_dir.parent.glob("*.lock"))
    with pytest.raises(workspace.NotAFileName):
        drafts._draft_path("../x")


def test_a_draft_under_a_plain_name_is_started_found_and_discarded():
    drafts = PipelineState(CONFIG)
    assert drafts.start("smoke_flagstat", "an install")["pipeline_id"] == "smoke_flagstat"
    assert (drafts.drafts_dir / "smoke_flagstat.draft.yaml").is_file()
    assert drafts.get_draft("smoke_flagstat")["pipeline_name"] == "smoke_flagstat"
    assert drafts.discard("smoke_flagstat") == {"pipeline_id": "smoke_flagstat", "existed": True}
    assert not (drafts.drafts_dir / "smoke_flagstat.draft.yaml").exists()


# ── background jobs ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("job_id", [n for n in NOT_NAMES if n])     # an empty id asks for a generated one
def test_a_job_is_not_started_under_an_id_that_is_not_a_file_name(job_id, tmp_path):
    jobs = JobManager(CONFIG)
    marker = tmp_path / "ran"
    answer = jobs.start(command=f"touch {marker}", job_id=job_id)
    assert (answer["outcome"], answer["code"]) == ("refused", "job_manager.job_id_not_a_file_name")
    assert repr(job_id) in answer["error"]
    assert not marker.exists() and _everything_under(jobs.jobs_dir.parent) == [jobs.jobs_dir.name]


def test_a_lookup_by_such_an_id_finds_no_job_and_signals_nothing():
    jobs = JobManager(CONFIG)
    bystander = subprocess.Popen(["sleep", "60"])
    try:
        beside = jobs.jobs_dir.parent / "x.status.json"      # where "../x" would point
        beside.write_text(json.dumps({"job_id": "../x", "state": "running", "pid": bystander.pid,
                                      "start_time": 0, "command": "sleep 60"}))
        assert jobs.check("../x")["code"] == "job_manager.unknown_job_check"
        assert jobs.cancel("../x", force=True)["code"] == "job_manager.unknown_job_cancel"
        assert bystander.poll() is None
        assert json.loads(beside.read_text())["state"] == "running"
        for path_of in (jobs._status_path, jobs.args_path, jobs.result_path, jobs.done_path, jobs._log_path):
            with pytest.raises(workspace.NotAFileName):
                path_of("../x")
    finally:
        bystander.kill()
        bystander.wait()


def test_a_job_under_a_plain_id_keeps_its_files_in_the_jobs_folder():
    jobs = JobManager(CONFIG)
    assert [p.name for p in (jobs._status_path("j.1"), jobs.args_path("j.1"), jobs.result_path("j.1"),
                             jobs.done_path("j.1"), jobs._log_path("j.1"))] == [
        "j.1.status.json", "j.1.args.json", "j.1.result.json", "j.1.done", "j.1.log"]
    assert jobs._status_path("j.1").parent == jobs.jobs_dir


# ── frozen environments ──────────────────────────────────────────────────────

@pytest.mark.parametrize("name", NOT_NAMES)
def test_no_environment_folder_is_made_for_a_name_that_is_not_a_file_name(name):
    root = workspace.environments_dir()
    with pytest.raises(workspace.NotAFileName):
        workspace.env_dir(name)
    assert workspace.env_record_files(name) == []
    assert _everything_under(root.parent) == [root.name]


def test_a_record_kept_elsewhere_is_not_read_as_an_environments():
    root = workspace.environments_dir()
    (root.parent / "x").mkdir()
    (root.parent / "x.ENV.html").write_text("<html>not a record of this workspace</html>")   # where "../x" would point
    assert workspace.env_record_files("../x") == []


def test_an_environment_folder_is_made_for_a_plain_name():
    assert workspace.env_dir("bwa") == workspace.environments_dir() / "bwa"
    assert (workspace.environments_dir() / "bwa").is_dir()


@pytest.fixture
def no_machine_check(monkeypatch):
    """The name is refused before the machine is looked at: either check here is a failure."""
    def looked(*a, **kw):
        raise AssertionError("the machine was checked before the name")
    monkeypatch.setattr(freeze_tools._ms, "_check_disk_failsafe", looked)
    monkeypatch.setattr(freeze_tools._ms, "_check_docker_available", looked)


@pytest.mark.parametrize("call", [
    lambda: freeze_tools.freeze(env_name="../x", tools=["samtools=1.21"]),
    lambda: freeze_tools.freeze(env_name="", tools=["samtools=1.21"]),
    lambda: freeze_tools.freeze(env_name="samtools", tools=["samtools=1.21"], pipeline_name="a/b"),
    lambda: freeze_tools.freeze_from_image(image="quay.io/x/y:1", tools=[{"name": "y", "evidence": "y -h"}], name="../x"),
    lambda: freeze_tools.build_env_from_authors_recipe(repo="https://github.com/x/y", tools=[{"name": "y", "evidence": "y -h"}], name="../x"),
    lambda: freeze_tools._named_build_preflight({"env_name": "samtools", "pipeline_name": "a/b"}),
    lambda: freeze_tools._named_build_preflight({"name": "../x"}),
], ids=["freeze", "freeze-empty", "freeze-pipeline_name", "freeze_from_image", "authors_recipe",
        "background-freeze", "background-name"])
def test_a_freeze_refuses_a_name_that_is_not_a_file_name(call, no_machine_check):
    answer = call()
    assert (answer["outcome"], answer["code"], answer["success"]) == (
        "refused", "freeze.name_not_a_file_name", False)
    assert "cannot be a file name" in answer["error"]
    assert not workspace.environments_dir().parent.joinpath("x").exists()


def test_a_plain_name_goes_on_to_the_machine_checks(monkeypatch):
    monkeypatch.setattr(freeze_tools._ms, "_check_disk_failsafe", lambda: {"outcome": "refused", "code": "disk.full"})
    assert freeze_tools._named_build_preflight({"env_name": "samtools", "pipeline_name": ""})["code"] == "disk.full"
    assert freeze_tools._named_build_preflight({"name": "bwa"})["code"] == "disk.full"
    assert freeze_tools.freeze(env_name="samtools", tools=["samtools=1.21"])["code"] == "disk.full"


# ── host conda environments ──────────────────────────────────────────────────

@pytest.mark.parametrize("name", NOT_NAMES)
def test_a_host_environment_is_not_made_under_a_name_that_is_not_a_file_name(name, monkeypatch, tmp_path):
    monkeypatch.setattr(EnvManager, "_detect_conda", staticmethod(lambda: "conda"))
    manager = EnvManager(CONFIG)
    manager.envs_dir = tmp_path / "checkout" / "envs"
    manager.envs_dir.mkdir(parents=True)

    def ran(*a, **kw):
        raise AssertionError("conda was run for a name that is not a file name")
    monkeypatch.setattr(manager, "apply", ran)
    monkeypatch.setattr(manager, "_run", ran)
    for answer in (manager.create(name), manager.install(name, [{"spec": "samtools=1.21", "channel": "bioconda"}])):
        assert (answer["outcome"], answer["code"]) == ("refused", "env_manager.env_name_not_a_file_name")
    assert _everything_under(tmp_path / "checkout") == ["envs"]
