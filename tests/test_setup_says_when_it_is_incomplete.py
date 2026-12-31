"""Setup does not end as complete with part of the test-data corpus missing, and the systems
check does not pass on a partial corpus.

One function says which datasets `config/core_datasets.yaml` declares that the manifest
does not list (`core_test_data.corpus_gaps`). The bootstrap's exit status, the systems
check's `core data` row and the last lines of `scripts/setup.sh` are each driven here.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent.skills.core_test_data import BEST_EFFORT_GROUPS, corpus_gaps

ROOT = Path(__file__).resolve().parent.parent

DECLARED = {
    "short_read": [{"accession": "SRR1"}, {"accession": "SRR2"}],
    "long_read": [{"accession": "ERR9"}],
    "pod5": [{"accession": "POD5_1", "source_path": "seed/x.pod5"}],
    "phenopackets": [{"source_url": "https://example.test/P1.json"}],
}


def _manifest(core: Path, accessions: list[str], phenopackets: list[str]) -> Path:
    core.mkdir(parents=True, exist_ok=True)
    (core / "manifest.yaml").write_text(yaml.safe_dump({
        "sequencing_data": {"short_read": {"paired_end": {"wgs": [{"accession": a} for a in accessions]}}},
        "phenopackets": [{"phenopacket_id": Path(url).stem, "source_url": url} for url in phenopackets]}))
    return core


def _load(script: str):
    spec = importlib.util.spec_from_file_location(f"_setup_{script}", ROOT / "scripts" / f"{script}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


# ── which declared datasets the corpus lacks ─────────────────────────────────

def test_a_corpus_that_lists_everything_declared_has_no_gaps(tmp_path):
    core = _manifest(tmp_path, ["SRR1", "SRR2", "ERR9", "POD5_1", "one_the_user_added"], ["https://example.test/P1.json"])
    assert corpus_gaps(core, DECLARED) == {"required": [], "best_effort": []}


def test_a_missing_read_dataset_or_phenopacket_is_a_required_gap(tmp_path):
    core = _manifest(tmp_path, ["SRR1", "ERR9", "POD5_1"], [])
    assert corpus_gaps(core, DECLARED) == {"required": ["SRR2", "https://example.test/P1.json"], "best_effort": []}


def test_a_missing_long_read_or_pod5_dataset_is_a_best_effort_gap(tmp_path):
    core = _manifest(tmp_path, ["SRR1", "SRR2"], ["https://example.test/P1.json"])
    assert corpus_gaps(core, DECLARED) == {"required": [], "best_effort": ["ERR9", "POD5_1"]}
    assert BEST_EFFORT_GROUPS == ("long_read", "pod5")


@pytest.mark.parametrize("manifest", [None, "{not: yaml: at all", "- a list\n"])
def test_no_readable_manifest_lists_nothing(tmp_path, manifest):
    if manifest is not None:
        (tmp_path / "manifest.yaml").write_text(manifest)
    assert corpus_gaps(tmp_path, DECLARED) == {
        "required": ["SRR1", "SRR2", "https://example.test/P1.json"], "best_effort": ["ERR9", "POD5_1"]}


def test_the_shipped_corpus_declares_required_and_best_effort_datasets():
    declared = yaml.safe_load((ROOT / "config" / "core_datasets.yaml").read_text())
    gaps = corpus_gaps(Path("/nonexistent"), declared)
    assert len(gaps["required"]) == len(declared["short_read"]) + len(declared["phenopackets"]) > 0
    assert len(gaps["best_effort"]) == len(declared["long_read"]) + len(declared["pod5"])


# ── the bootstrap's exit status ──────────────────────────────────────────────

@pytest.fixture
def bootstrap(monkeypatch, tmp_path, capsys):
    """`bootstrap_core.main()` with every step that installs or downloads replaced; the
    corpus it is judged on is the manifest under the test's own resources folder."""
    module = _load("bootstrap_core")
    monkeypatch.setattr(module.workspace, "resources_root", lambda: tmp_path)
    monkeypatch.setattr(module, "install_core_tools", lambda config: {"skipped": True, "env_path": "/envs/core"})
    monkeypatch.setattr(module, "download_and_index_genome", lambda config, build: {"fasta": "/r/chr22.fa"})
    monkeypatch.setattr(module, "download_datasets", lambda config, cfg, build: {
        "short_read": [], "long_read": [], "pod5": [], "phenopackets": []})
    monkeypatch.setattr(module, "load_datasets", lambda: DECLARED)
    monkeypatch.setattr(sys, "argv", ["bootstrap_core.py", "--skip-smoke"])

    def run(accessions: list[str], phenopackets: list[str]) -> tuple[int, str]:
        _manifest(tmp_path / "core_test_data_hg38", accessions, phenopackets)
        try:
            module.main()
            status = 0
        except SystemExit as stop:
            status = int(stop.code or 0)
        return status, capsys.readouterr().out
    return run


def test_the_bootstrap_fails_when_a_required_dataset_is_not_in_the_corpus(bootstrap):
    status, said = bootstrap(["SRR1", "ERR9", "POD5_1"], ["https://example.test/P1.json"])
    assert status == 3
    assert "NOT COMPLETE: 1 dataset(s) the corpus declares are not in it: SRR2" in said
    assert "Run ./scripts/setup.sh again" in said


def test_the_bootstrap_passes_with_only_best_effort_datasets_missing_and_names_them(bootstrap):
    status, said = bootstrap(["SRR1", "SRR2"], ["https://example.test/P1.json"])
    assert status == 0 and "NOT COMPLETE" not in said
    assert "Not fetched (best-effort, nothing in setup needs them): ERR9, POD5_1" in said


def test_the_bootstrap_summary_says_the_tools_were_already_there(bootstrap):
    status, said = bootstrap(["SRR1", "SRR2", "ERR9", "POD5_1"], ["https://example.test/P1.json"])
    assert status == 0 and "Core tools env: /envs/core (already installed)" in said
    assert "Spec:" not in said and "Not fetched" not in said


# ── the core tools are installed once ────────────────────────────────────────

class _Manager:
    """Stands in for the host-environment manager: answers each tool's probe as told."""
    silent: set[str] = set()
    asked: list[str] = []
    made: list[str] = []

    def __init__(self, config):
        pass

    def verify(self, env_name, package, check):
        self.asked.append(package)
        return {"success": package not in self.silent}

    def create(self, env_name):
        self.made.append(env_name)
        return {"success": False, "error": "stop here"}


@pytest.fixture
def core_tools(monkeypatch, tmp_path):
    module = _load("bootstrap_core")
    monkeypatch.setattr(module, "EnvManager", _Manager)
    monkeypatch.setattr(module.workspace, "conda_envs_dir", lambda: tmp_path)
    monkeypatch.setattr(module.PackageSearch, "search", lambda self, name, version: {"found": False})
    _Manager.silent, _Manager.asked, _Manager.made = set(), [], []
    return module, {"core_tools": {"env_name": "bioinf_core_tools"}, "conda": {"python_version": "3.11"}}


def test_core_tools_that_all_answer_are_not_installed_again(core_tools, tmp_path):
    module, config = core_tools
    (tmp_path / "bioinf_core_tools").mkdir()
    assert module.install_core_tools(config) == {"skipped": True, "env_path": str(tmp_path / "bioinf_core_tools")}
    assert _Manager.made == []
    # the same tools the install itself verifies
    assert _Manager.asked == [name for name, *_ in module.CORE_TOOLS_PACKAGES if name != "conda-pack"]
    assert len(_Manager.asked) >= 4


@pytest.mark.parametrize("there, silent", [(True, {"bwa"}), (False, set())], ids=["a-tool-is-silent", "no-env"])
def test_core_tools_are_installed_when_the_env_is_missing_or_a_tool_does_not_answer(core_tools, tmp_path, there, silent):
    module, config = core_tools
    if there:
        (tmp_path / "bioinf_core_tools").mkdir()
    _Manager.silent = silent
    assert module.install_core_tools(config)["error"] == "env creation failed"
    assert _Manager.made == ["bioinf_core_tools"]


# ── the systems check ────────────────────────────────────────────────────────

@pytest.fixture
def core_data_row(monkeypatch, tmp_path):
    """The systems check's `core data` row for a corpus holding the given accessions."""
    doctor = _load("doctor")
    monkeypatch.setattr(doctor, "RUNTIME_PY", Path(sys.executable))
    monkeypatch.setattr(doctor.workspace, "zones", lambda: {"resources": str(tmp_path), "envs": str(tmp_path / "envs")})
    core = tmp_path / "core_test_data_hg38"
    (core / "genome").mkdir(parents=True)
    (core / "genome" / "chr22.fa").write_text(">chr22\nACGT\n")
    (tmp_path / "envs" / "bioinf_core_tools").mkdir(parents=True)
    shipped = yaml.safe_load((ROOT / "config" / "core_datasets.yaml").read_text())

    def row(leave_out: tuple[str, ...] = (), runtime: Path | None = None) -> tuple[str, str, str]:
        if runtime is not None:
            monkeypatch.setattr(doctor, "RUNTIME_PY", runtime)
        accessions = [d["accession"] for group in ("short_read", "long_read", "pod5") for d in shipped[group]]
        _manifest(core, [a for a in accessions if a not in leave_out],
                  [d["source_url"] for d in shipped["phenopackets"]])
        doctor.ROWS.clear()
        doctor.check_core_data()
        (verdict, name, detail, fix), = doctor.ROWS
        assert name == "core data"
        return verdict, detail, fix
    return row, shipped


def test_the_check_passes_on_the_whole_corpus(core_data_row):
    row, _shipped = core_data_row
    verdict, detail, _fix = row()
    assert verdict == "PASS" and "every required dataset present" in detail and "not fetched" not in detail


def test_the_check_fails_on_a_corpus_missing_a_required_dataset_and_names_it(core_data_row):
    row, shipped = core_data_row
    gone = shipped["short_read"][0]["accession"]
    verdict, detail, fix = row(leave_out=(gone,))
    assert verdict == "FAIL" and detail.endswith(f"are not in the corpus: {gone}")
    assert "run ./scripts/setup.sh again" in fix


def test_the_check_passes_without_a_best_effort_dataset_and_says_which(core_data_row):
    row, shipped = core_data_row
    gone = shipped["long_read"][0]["accession"]
    verdict, detail, _fix = row(leave_out=(gone,))
    assert verdict == "PASS" and f"(not fetched, best-effort: {gone})" in detail


def test_the_check_does_not_pass_a_corpus_it_could_not_compare(core_data_row, tmp_path):
    row, _shipped = core_data_row
    broken = tmp_path / "stand_in" / "python"
    _script(broken, "#!/bin/sh\necho no module named agent >&2\nexit 1\n")
    verdict, detail, _fix = row(runtime=broken)
    assert verdict == "SKIP" and detail.endswith("could not be compared with core_datasets.yaml: no module named agent")


# ── the end of setup.sh ──────────────────────────────────────────────────────

def _finish_setup(tmp_path: Path, *, data_status: int, check_status: int, docker: bool) -> tuple[int, str, list[str]]:
    """Run setup.sh in a checkout where conda, the runtime env and Nextflow are already
    there. Its interpreter is a stand-in that exits `data_status` for the bootstrap and
    `check_status` for the systems check, and its `docker` one that answers as a running
    daemon or as none, ahead of any docker the machine has. Returns (exit status, output,
    scripts it ran)."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    for name in ("setup.sh", "_env.sh", "setup_core_test_data.sh"):
        _script(repo / "scripts" / name, (ROOT / "scripts" / name).read_text())
    _script(repo / ".miniforge" / "condabin" / "conda", "#!/bin/sh\nexit 0\n")
    _script(repo / ".conda_runtime" / "bin" / "nextflow", "#!/bin/sh\nexit 0\n")
    _script(repo / ".conda_runtime" / "bin" / "python", f"""#!/bin/sh
case "$1" in
  */bootstrap_core.py) echo bootstrap >> {tmp_path / 'ran'}; exit {data_status} ;;
  */doctor.py) echo check >> {tmp_path / 'ran'}; exit {check_status} ;;
esac
exit 0
""")
    tools.mkdir()
    _script(tools / "docker", f"#!/bin/sh\nexit {0 if docker else 1}\n")
    done = subprocess.run(["bash", str(repo / "scripts" / "setup.sh")], capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path / "home"), "PATH": f"{tools}:/usr/bin:/bin"})
    ran = (tmp_path / "ran").read_text().split() if (tmp_path / "ran").exists() else []
    return done.returncode, done.stdout + done.stderr, ran


def test_setup_ends_complete_when_the_data_step_and_the_check_pass(tmp_path):
    status, said, ran = _finish_setup(tmp_path, data_status=0, check_status=0, docker=True)
    assert status == 0 and ran == ["bootstrap", "check"], said
    assert "setup complete." in said and "NOT complete" not in said and "Docker is not running" not in said


def test_setup_says_it_is_not_complete_when_the_data_step_failed_and_still_runs_the_check(tmp_path):
    status, said, ran = _finish_setup(tmp_path, data_status=3, check_status=0, docker=True)
    assert status == 1 and ran == ["bootstrap", "check"], said
    assert "setup is NOT complete: the core toolkit and test-data step ended with status 3" in said
    assert "setup complete." not in said


def test_setup_fails_when_only_the_check_failed(tmp_path):
    status, said, ran = _finish_setup(tmp_path, data_status=0, check_status=2, docker=True)
    assert status == 1 and ran == ["bootstrap", "check"], said
    assert "the systems check has FAIL rows above" in said and "setup complete." not in said


def test_setup_says_at_the_start_that_docker_is_not_running(tmp_path):
    status, said, _ran = _finish_setup(tmp_path, data_status=0, check_status=0, docker=False)
    lines = said.splitlines()
    assert status == 0 and "note: Docker is not running" in lines[0], said
