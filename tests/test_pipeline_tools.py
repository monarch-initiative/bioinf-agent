"""The pipeline layer's two MCP tools, driven directly in the per-test sandbox workspace.

`build_pipeline` checks a written description, reads what it names on this machine,
generates `<workspace>/pipelines/<name>/` and proves it (the proof is stood in for here;
`test_pipeline_proof.py` pins it). Pinned: the proven answer and the directory it names
(the locked file set), what the description's stage sizing and a compute env add (the
launcher's policy, the modules, the .sif in the slurm profile), and every refusal it can
return, each before a file is written: a description that does not parse or check, a
path or script it names that cannot be read, an environment that is not frozen, is
ambiguous, breaks its contract or records no image, an unknown compute env, no docker,
a stage image that is not here, a directory that holds edits or is not a build, and
files the generator cannot write or wrote unlike the description.

`run_command` tries one command line in a frozen image. Pinned: every refusal it can
return before anything runs, the command as it ran, the files it wrote and the line it
appends to `.run_command.jsonl`, and a failure's answer. The mount rule is pinned in
`test_container_run_mounts.py`.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pipeline_fixtures import (DIGEST, ENV_NAME, ENV_NAME_DE, ENVS, IMAGE, REQUEST_KEY, de_description,
                               description_on_disk, fake_proof, frozen_envs, probe_description)

from agent import mcp_server as ms
from agent.mcp_tools import pipeline_tools as PT
from agent.skills import compute_access, workspace
from agent.skills.outcomes import refused
from agent.skills.pipeline_record import load_pipeline_record

ENV = {"name": "cluster", "type": "ssh", "host": "h", "user": "u",
       "apptainer_module": "apptainer/1.4.1", "nextflow_module": "nextflow/25.04.7",
       "slurm": {"account": "acct_demo", "partition": "cpu_part"},
       "container_upload_target": {"path": "/cluster/CLAUDE_CONTAINERS/",
                                   "permissions": ["file_name_only", "upload", "download"]}}
#: The directory, locked.
FILES = [".pipeline/MANIFEST.sha256", ".pipeline/pipeline.yaml", "launcher.sh", "main.nf",
         "nextflow.config", "params.yaml", "pipeline.html", "samples.csv"]


@pytest.fixture
def frozen(monkeypatch) -> dict:
    """The fixture's environments stand in for the EnvCache, their images taken as present."""
    return frozen_envs(monkeypatch)


@pytest.fixture
def proof(monkeypatch) -> list:
    """The build ends with a proof run (docker + nextflow); these tests pin the build and
    the record, so the proof is stood in for."""
    return fake_proof(monkeypatch)


@pytest.fixture
def description(tmp_path, frozen, proof) -> dict:
    return description_on_disk(tmp_path)


def test_a_build_keeps_what_each_shared_file_was(description, tmp_path):
    """What a later launch is compared with: a file by its content, a prefix's family
    and a directory by every file's name and size."""
    from agent.models.core_data import listing_of
    out = PT.build_pipeline(description=description)
    assert out["outcome"] == "proven", out
    anchors = {i.param: i for i in load_pipeline_record(Path(out["dir"]) / ".pipeline" / "pipeline.yaml").inputs}
    gtf = anchors["gtf"]
    assert (gtf.kind, gtf.listing) == ("file", None) and len(gtf.sha256) == 64 and gtf.size_bytes > 0
    index = anchors["hisat2_index"]
    assert (index.kind, index.sha256, index.size_bytes) == ("prefix", None, None)
    assert index.listing == listing_of([(f"chr22.{i}.ht2", 1) for i in range(1, 9)])


def test_a_directory_a_description_names_is_anchored_by_its_listing(tmp_path, frozen, proof):
    from agent.models.core_data import listing_of
    from agent.skills import pipeline_description as pd
    cache = tmp_path / "cache"
    (cache / "sub").mkdir(parents=True)
    (cache / "a.tbl").write_text("aaaa")
    (cache / "sub" / "b.tbl").write_text("bb")
    desc = probe_description({"look": {"run": "tool look {cache} > {sample}.txt", "out": {"txt": "{sample}.txt"}}},
                             params={"cache": {"file": str(cache)}})
    (anchor,), problems = PT._local_inputs(pd.parse(desc))
    assert problems == []
    assert (anchor.param, anchor.kind, anchor.sha256, anchor.size_bytes) == ("cache", "directory", None, None)
    assert anchor.listing == listing_of([("a.tbl", 4), ("sub/b.tbl", 2)])


def _cluster(monkeypatch, env: dict) -> None:
    monkeypatch.setattr(compute_access, "load_access", lambda path=None: {"compute_envs": [env]})
    monkeypatch.setattr(compute_access, "get_compute_env", lambda name, access: env)


class _Cache:
    """An EnvCache whose name lookup and verified read answer as given."""
    def __init__(self, named, verified=(None, ["absent"]), every=None):
        self._named, self._verified, self._all = named, verified, every or {}

    def named(self, name):
        return list(self._named)

    def all(self):
        return dict(self._all)

    def lookup_verified(self, key):
        return self._verified


# ── build_pipeline: built ─────────────────────────────────────────────────


class TestBuilt:
    def test_builds_the_locked_directory_under_the_pipelines_zone(self, description):
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "proven" and out["code"] == "pipeline.built", out
        d = Path(out["dir"])
        assert d == workspace.pipelines_dir() / "rnaseq_counts" and out["pipeline"] == "rnaseq_counts"
        assert out["files"] == FILES
        for rel in FILES:
            assert (d / rel).is_file(), rel
        assert Path(out["page"]) == d / "pipeline.html"
        assert Path(out["record"]) == d / ".pipeline" / "pipeline.yaml"
        assert out["compute_env"] is None and out["sif"] == []
        assert [s["name"] for s in out["stages"]] == ["HISAT2", "SAMTOOLS", "HTSEQ_COUNT"]
        assert all(s["sized"] is False for s in out["stages"])
        assert [s["env"] for s in out["stages"]] == [ENV_NAME] * 3
        assert out["samplesheet_columns"] == ["sample", "reads"] and out["example_rows"] == 3
        assert {p["name"]: p["default"] for p in out["params"]}["stranded"] == "reverse"
        assert out["scripts"] == [] and out["replaced_previous_build"] is False and out["removed"] == []
        assert load_pipeline_record(Path(out["record"])).description == description

    def test_the_build_records_how_this_machine_provides_nextflow(self, description):
        """The page's local step sources the checkout's activation script; the record
        carries its path and whether the runtime env's nextflow was present."""
        out = PT.build_pipeline(description=description)
        activate = workspace.code_root() / "scripts" / "activate.sh"
        assert activate.is_file()
        rec = load_pipeline_record(Path(out["record"]))
        nf = workspace.runtime_env_dir() / "bin" / "nextflow"
        assert rec.local_runtime is not None and rec.local_runtime.activate == str(activate)
        assert rec.local_runtime.nextflow == (str(nf) if nf.is_file() else None)
        assert out["run"]["laptop"].startswith(f"cd <a copy of {out['dir']}> && source {activate} && ")
        assert f"source {activate}" in (Path(out["dir"]) / "pipeline.html").read_text()

    def test_the_description_name_picks_the_directory_and_the_record_name(self, tmp_path, frozen, proof):
        out = PT.build_pipeline(description=description_on_disk(tmp_path, name="rnaseq_v2"))
        assert Path(out["dir"]) == workspace.pipelines_dir() / "rnaseq_v2"
        assert load_pipeline_record(Path(out["record"])).name == "rnaseq_v2"

    def test_a_stage_sized_in_the_description_is_reported_sized(self, tmp_path, frozen, proof):
        desc = description_on_disk(tmp_path, sized={"hisat2": {"cpus": 4, "mem": "16G", "time": "2:00:00"}})
        out = PT.build_pipeline(description=desc)
        assert {s["name"]: s["sized"] for s in out["stages"]} == {"HISAT2": True, "SAMTOOLS": False, "HTSEQ_COUNT": False}

    def test_a_compute_env_reaches_the_launcher_and_the_slurm_profiles_container(self, description, monkeypatch):
        """With a cluster named, the launcher carries its policy and modules, and the
        slurm profile's container is the .sif stage_apptainer_image writes: the env's
        container zone, the frozen env's name, the first 12 hex of its image digest.
        params.yaml never says where the pipeline runs."""
        _cluster(monkeypatch, ENV)
        out = PT.build_pipeline(description=description, compute_env="cluster")
        assert out["outcome"] == "proven", out
        sif = f"/cluster/CLAUDE_CONTAINERS/{ENV_NAME}_{DIGEST.split(':')[1][:12]}.sif"
        assert out["compute_env"] == "cluster" and out["sif"] == [sif]
        d = Path(out["dir"])
        launcher = (d / "launcher.sh").read_text()
        assert "#SBATCH --account=acct_demo" in launcher
        assert "module load apptainer/1.4.1 nextflow/25.04.7" in launcher
        config = (d / "nextflow.config").read_text()
        assert f"container = '{sif}'" in config and f"container = '{DIGEST}'" in config
        assert "sif" not in (d / "params.yaml").read_text()
        assert sif in (d / "pipeline.html").read_text()

    def test_a_compute_env_without_a_container_zone_leaves_the_sif_absent_not_guessed(self, description, monkeypatch):
        _cluster(monkeypatch, {k: v for k, v in ENV.items() if k != "container_upload_target"})
        out = PT.build_pipeline(description=description, compute_env="cluster")
        assert out["outcome"] == "proven" and out["sif"] == []
        config = (Path(out["dir"]) / "nextflow.config").read_text()
        assert "container = ''" in config and "SET ME" in config

    def test_re_building_an_unedited_directory_replaces_it(self, description):
        PT.build_pipeline(description=description)
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "proven" and out["replaced_previous_build"] is True


# ── build_pipeline: refused ───────────────────────────────────────────────


def _nothing_built(name: str = "rnaseq_counts") -> bool:
    return not (workspace.pipelines_dir() / name).exists()


class TestBuildRefusals:
    def test_a_description_that_is_not_a_mapping_is_refused_with_its_shape(self, frozen, proof):
        out = PT.build_pipeline(description=["name", "stages"])
        assert out["outcome"] == "refused" and out["code"] == "pipeline.description_invalid"
        assert out["error"] == "the description must be a mapping with name, samples, stages and results, got list"
        assert out["remedy"].startswith("the shape is: name: <lower_case_name>") and "problems" not in out

    def test_an_unknown_key_is_refused_naming_where_it_is(self, description):
        description["stages"]["hisat2"]["threads"] = 4
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.description_invalid"
        assert out["problems"] == ["stages.hisat2.threads: Extra inputs are not permitted"]
        assert _nothing_built()

    def test_a_check_problem_reaches_the_caller_with_its_code(self, description):
        description["stages"]["samtools"]["run"] = "samtools index {hisat2.bam} {nothing}"
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.description_invalid"
        assert out["problems"] == ["stage samtools: {nothing} is not a column, a param or a built-in "
                                   "(sample, cpus, samplesheet); declare it or fix the name"]
        assert _nothing_built()

    def test_a_shared_path_not_on_this_machine_is_refused_naming_each(self, description):
        gtf = Path(description["params"]["gtf"]["file"])
        gtf.unlink()
        index = description["params"]["hisat2_index"]["prefix"]
        for f in Path(index).parent.iterdir():
            f.unlink()
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.description_invalid"
        assert out["problems"] == [f"param hisat2_index: no file starts with the prefix {index}",
                                   f"param gtf: {gtf} is not a file or a directory on this machine"]
        assert _nothing_built()

    def test_a_script_that_cannot_be_read_or_is_data_sized_is_refused(self, tmp_path, frozen, proof):
        from agent.skills import pipeline_description as pd
        desc = de_description(scripts_by_path=True)
        big = tmp_path / "deseq2.R"
        big.write_text("#" * (pd.SCRIPT_CAP_BYTES + 1))
        desc["params"]["merge_script"]["script"] = str(tmp_path / "absent.R")
        desc["params"]["deseq2_script"]["script"] = str(big)
        out = PT.build_pipeline(description=desc)
        assert out["code"] == "pipeline.description_invalid"
        assert out["problems"][:2] == [
            f"param merge_script: script {tmp_path / 'absent.R'} cannot be read as text (FileNotFoundError)",
            f"param deseq2_script: script {big} is over {pd.SCRIPT_CAP_BYTES // 1024} KiB; a file that large is "
            f"data, pass it as {{file: <path>}}"]
        assert _nothing_built("rnaseq_counts_de")

    def test_an_environment_not_frozen_is_refused_naming_the_frozen_ones(self, description):
        description["stages"]["samtools"]["env"] = "samtools_env"
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.env_not_frozen"
        assert out["frozen_envs"] == sorted([ENV_NAME, ENV_NAME_DE]) and out["pipeline"] == "rnaseq_counts"
        assert _nothing_built()

    def test_an_unknown_compute_env_is_refused(self, description):
        out = PT.build_pipeline(description=description, compute_env="no_such_env")
        assert out["code"] == "pipeline.env_unknown" and "projects_access.yaml" in out["remedy"]
        assert _nothing_built()

    def test_no_docker_is_the_preflight_refusal_before_a_file_is_written(self, description, monkeypatch):
        stop = refused("docker.daemon_unavailable", success=False, message="no daemon")
        monkeypatch.setattr(ms, "_check_docker_available", lambda: stop)
        assert PT.build_pipeline(description=description) == stop
        assert _nothing_built()

    def test_a_stage_image_not_in_the_daemon_is_refused_before_a_file_is_written(self, description, monkeypatch):
        monkeypatch.setattr(PT, "_image_ready",
                            lambda rec, code: (rec["image"], PT.broke(code, success=False, error="absent")))
        out = PT.build_pipeline(description=description)
        assert out["outcome"] == "broke" and out["code"] == "pipeline.proof_image_missing"
        assert out["pipeline"] == "rnaseq_counts" and _nothing_built()

    def test_an_edited_directory_is_refused_until_overwrite(self, description):
        first = PT.build_pipeline(description=description)
        params = Path(first["dir"]) / "params.yaml"
        params.write_text(params.read_text() + "stranded: 'yes'\n")
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.dir_edited" and "params.yaml" in out["error"]
        assert "stranded: 'yes'" in params.read_text()
        out = PT.build_pipeline(description=description, overwrite=True)
        assert out["outcome"] == "proven" and "stranded: 'yes'" not in params.read_text()

    def test_a_directory_this_system_did_not_write_is_refused_until_overwrite(self, description):
        d = workspace.pipelines_dir() / "rnaseq_counts"
        d.mkdir(parents=True)
        (d / "mine.txt").write_text("the user's\n")
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.dir_not_a_render" and "overwrite=True" in out["remedy"]
        assert sorted(p.name for p in d.iterdir()) == ["mine.txt"]
        out = PT.build_pipeline(description=description, overwrite=True)
        assert out["outcome"] == "proven" and (d / "mine.txt").is_file()

    def test_files_the_generator_cannot_write_are_refused(self, frozen, proof):
        """Two pattern outputs that would be staged under one name pass the description's
        check; the generator refuses them, naming the remedy, before a file is written."""
        desc = probe_description(
            {"fastqc": {"run": "fastqc -o . {reads}", "out": {"html": "*_fastqc.html", "htm": "*_fastqc-html"}},
             "multiqc": {"run": "multiqc -o . {fastqc.html} {fastqc.htm}", "out": {"report": "multiqc_report.html"}}},
            columns={"reads": "file"}, rows=[{"sample": "s1", "reads": "/d/s1.fq"}], results=["multiqc.report"])
        out = PT.build_pipeline(description=desc)
        assert out["code"] == "pipeline.form_refused", out
        assert "two inputs would be staged as ['fastqc_html']" in out["error"]
        assert out["remedy"] == "change the description as the message says" and _nothing_built("probe")

    def test_a_generated_command_unlike_the_written_one_is_refused(self, description, monkeypatch):
        from agent.skills import pipeline_render as R
        real = R.render_nextflow
        monkeypatch.setattr(R, "render_nextflow",
                            lambda record, **kw: {**real(record, **kw),
                                                  "main.nf": real(record, **kw)["main.nf"].replace("-f bam", "-f sam")})
        out = PT.build_pipeline(description=description)
        assert out["code"] == "pipeline.render_drift" and "HTSEQ_COUNT" in out["error"]
        assert "generator defect" in out["remedy"] and _nothing_built()


# ── the environment a tool names: both tools refuse alike ─────────────────


def _call(tool: str, env: str, tmp_path) -> dict:
    if tool == "run_command":
        return PT.run_command(env, "samtools --version")
    desc = description_on_disk(tmp_path)
    desc["stages"] = {k: {**v, "env": env} for k, v in desc["stages"].items()}
    return PT.build_pipeline(description=desc)


@pytest.mark.parametrize("tool", ["run_command", "build_pipeline"])
class TestEnvironmentRefusals:
    def test_not_frozen_lists_the_frozen_environments(self, tool, tmp_path, monkeypatch, proof):
        frozen_envs(monkeypatch)
        out = _call(tool, "bwa", tmp_path)
        assert out["code"] == "pipeline.env_not_frozen" and out["error"].startswith("no frozen environment is named 'bwa'")
        assert out["frozen_envs"] == sorted([ENV_NAME, ENV_NAME_DE])

    def test_two_environments_of_one_name_are_ambiguous(self, tool, tmp_path, monkeypatch, proof):
        monkeypatch.setattr(ms, "_env_cache", _Cache([("k1", {"name": "x"}), ("k2", {"name": "x"})]))
        out = _call(tool, "x", tmp_path)
        assert out["code"] == "pipeline.env_ambiguous" and out["request_keys"] == ["k1", "k2"]
        assert out["error"] == "2 frozen environments are named 'x'"

    def test_an_environment_that_breaks_its_contract_says_so(self, tool, tmp_path, monkeypatch, proof):
        monkeypatch.setattr(ms, "_env_cache", _Cache([(REQUEST_KEY, ENVS[ENV_NAME])],
                                                     verified=(None, [{"clause": "VALIDATED_IN_IMAGE"}])))
        out = _call(tool, ENV_NAME, tmp_path)
        assert out["code"] == "pipeline.env_contract_violated"
        assert out["honesty_violations"] == [{"clause": "VALIDATED_IN_IMAGE"}] and out["remedy"] == "freeze it again"

    def test_an_environment_without_an_image_says_so(self, tool, tmp_path, monkeypatch, proof):
        rec = {**ENVS[ENV_NAME], "image": ""}
        monkeypatch.setattr(ms, "_env_cache", _Cache([(REQUEST_KEY, rec)], verified=(rec, [])))
        out = _call(tool, ENV_NAME, tmp_path)
        assert out["code"] == "pipeline.env_without_image"
        assert out["error"] == f"the frozen environment {ENV_NAME!r} records no image"


# ── run_command ───────────────────────────────────────────────────────────


class _Container:
    """The daemon as run_command sees it: every call is recorded (image, script, mounts,
    workdir) and answers `answer`, after writing `writes` (name -> text) into the
    working directory."""
    def __init__(self):
        self.calls: list[dict] = []
        self.writes: dict[str, str] = {}
        self.answer = {"returncode": 0, "stdout": "ok\n", "stderr": "",
                       "resource_usage": {"wall_seconds": 0.1, "peak_rss_mb": 1.0, "max_cpu_percent": 1.0}}

    def run_in_container(self, image, command, mounts=None, workdir=None, platform=None, timeout=None, **kw):
        self.calls.append({"image": image, "command": command, "mounts": list(mounts or []), "workdir": workdir,
                           "platform": platform, "timeout": timeout})
        for name, text in self.writes.items():
            (Path(workdir) / name).write_text(text)
        return dict(self.answer)


@pytest.fixture
def container(monkeypatch, frozen) -> _Container:
    c = _Container()
    monkeypatch.setattr(ms, "_check_docker_available", lambda: None)
    monkeypatch.setattr(ms._docker, "run_in_container", c.run_in_container)
    return c


class TestRunCommandRefusals:
    @pytest.mark.parametrize("command", ["", "   ", "samtools view a.bam\nsamtools index a.bam"])
    def test_a_command_that_is_not_one_line_is_refused(self, container, command):
        out = PT.run_command(ENV_NAME, command)
        assert out["code"] == "command.not_one_line" and out["error"] == "command must be ONE non-empty line"
        assert container.calls == []

    def test_a_placeholder_without_a_value_is_refused_naming_it(self, container):
        out = PT.run_command(ENV_NAME, "samtools view -q {min_mapq} {bam}", values={"bam": "x"})
        assert out["code"] == "command.unbound" and out["error"] == "no value for ['{min_mapq}']"
        assert out["placeholders"] == ["min_mapq", "bam"] and out["values_given"] == ["bam"]
        assert container.calls == []

    def test_a_placeholder_not_in_lower_case_is_refused_naming_it(self, container):
        out = PT.run_command(ENV_NAME, "tool {Sample} {READS} {ok}", values={"ok": "1", "Sample": "a", "READS": "b"})
        assert out["code"] == "command.unbound"
        assert out["error"] == "['{Sample}', '{READS}'] are not placeholders (write `{name}` in lower case)"
        assert container.calls == []

    def test_a_relative_out_dir_is_refused(self, container):
        out = PT.run_command(ENV_NAME, "samtools --version", out_dir="work/here")
        assert out["code"] == "command.out_dir_relative" and out["error"] == "out_dir 'work/here' is not an absolute path"
        assert container.calls == []

    def test_an_out_dir_in_the_shared_test_data_is_refused(self, container):
        res = workspace.resources_root().resolve()
        out = PT.run_command(ENV_NAME, "samtools --version", out_dir=str(res / "core_test_data_hg38" / "x"))
        assert out["code"] == "command.out_dir_read_only"
        assert out["error"] == f"{res / 'core_test_data_hg38' / 'x'} is inside the shared test data ({res}), which is read-only"
        assert str(workspace.common_data_dir()) in out["remedy"] and container.calls == []

    def test_a_path_value_not_on_this_machine_is_refused_naming_it(self, container, tmp_path):
        (tmp_path / "here.bam").write_text("x")
        out = PT.run_command(ENV_NAME, "samtools view {bam} {other} {mode}",
                             values={"bam": str(tmp_path / "here.bam"), "other": "/nowhere/x.bam", "mode": "fast"})
        assert out["code"] == "command.path_missing"
        assert out["error"] == "value(s) name a path that is not on this machine: ['other=/nowhere/x.bam']"
        assert container.calls == []

    def test_no_docker_is_the_preflight_refusal(self, container, monkeypatch):
        stop = refused("docker.daemon_unavailable", success=False, message="no daemon")
        monkeypatch.setattr(ms, "_check_docker_available", lambda: stop)
        assert PT.run_command(ENV_NAME, "samtools --version") == stop
        assert container.calls == []


class TestImageReady:
    """`_image_ready`, the one reading both tools share: the frozen image by the id the
    record pins, pulled by its registry digest when the daemon lacks it."""
    REC = {"name": ENV_NAME, "image": IMAGE, "image_digest": DIGEST}

    def _docker(self, monkeypatch, inspect_rc: int, pull_rc: int = 0) -> list:
        seen: list = []

        def _run(cmd, timeout=None, **kw):
            seen.append(cmd)
            rc = inspect_rc if cmd[1] == "image" else pull_rc
            return {"returncode": rc, "stdout": "", "stderr": "denied" if rc else ""}
        monkeypatch.setattr(ms._docker, "_run", _run)
        return seen

    def test_an_image_in_the_daemon_is_run_by_the_id_the_record_pins(self, monkeypatch):
        seen = self._docker(monkeypatch, 0)
        assert PT._image_ready(self.REC, "command.image_missing") == (DIGEST, None)
        assert seen == [["docker", "image", "inspect", DIGEST]]

    def test_an_image_nothing_holds_names_how_to_get_it_back(self, monkeypatch):
        self._docker(monkeypatch, 1)
        ref, stop = PT._image_ready(self.REC, "command.image_missing")
        assert stop["outcome"] == "broke" and stop["code"] == "command.image_missing"
        assert stop["error"] == f"the frozen image {IMAGE} ({DIGEST}) is not in the local Docker daemon"
        assert stop["remedy"] == "freeze the environment again: nothing here or in a registry holds this image"

    def test_an_image_held_by_a_registry_is_pulled_by_digest_and_a_failed_pull_says_so(self, monkeypatch):
        by_digest = "ghcr.io/x/rnaseq@sha256:" + "b" * 64
        seen = self._docker(monkeypatch, 1, pull_rc=0)
        assert PT._image_ready({**self.REC, "image_by_digest": by_digest}, "pipeline.proof_image_missing") == (
            by_digest, None)
        assert seen[-1] == ["docker", "pull", "--platform", "linux/amd64", by_digest]
        self._docker(monkeypatch, 1, pull_rc=1)
        _, stop = PT._image_ready({**self.REC, "image_by_digest": by_digest}, "pipeline.proof_image_missing")
        assert stop["code"] == "pipeline.proof_image_missing" and stop["error"] == f"could not pull image {by_digest}: denied"


def test_a_command_that_fails_on_the_left_of_a_pipe_fails_the_line(tmp_path):
    """`tool | gzip > out.gz` ends clean under plain bash when the tool was never found, and
    leaves an empty archive that reads as a result. The mode a tried command runs under,
    and the one the generated config gives a stage, both stop there."""
    import subprocess
    from pipeline_fixtures import de_record
    from agent.skills.pipeline_render_nextflow import render_nextflow
    line = "no_such_tool_xyz --in reads.fq | gzip > out.gz"
    plain = subprocess.run(["bash", "-c", line], cwd=tmp_path, capture_output=True)
    assert plain.returncode == 0 and (tmp_path / "out.gz").stat().st_size > 0, "the hole this closes"
    strict = subprocess.run(["bash", "-c", f"{PT.STRICT_SHELL}\n{line}"], cwd=tmp_path, capture_output=True)
    assert strict.returncode != 0
    # a stage runs under the same three flags: one spelling of them in each place
    flags = PT.STRICT_SHELL.split()[1:]
    assert flags == ["-euo", "pipefail"]
    assert f"    shell = ['/bin/bash', '{flags[0]}', '{flags[1]}']\n" in render_nextflow(de_record())["nextflow.config"]


class TestRunCommandRuns:
    def test_the_command_runs_as_written_with_its_values_and_its_record_is_appended(self, container, tmp_path):
        bam = tmp_path / "in" / "a.bam"
        bam.parent.mkdir()
        bam.write_text("x")
        work = tmp_path / "work"
        container.writes = {"a.mapped.txt": "42\n"}
        out = PT.run_command(ENV_NAME, "samtools view -c -q {min_mapq} {bam} > {sample}.mapped.txt",
                             values={"min_mapq": 10, "bam": str(bam), "sample": "a"}, out_dir=str(work))
        assert out["outcome"] == "proven" and out["code"] == "command.ran", out
        literal = f"samtools view -c -q 10 {bam} > a.mapped.txt"
        assert out["command"] == literal and out["env"] == ENV_NAME and out["image"] == IMAGE
        (call,) = container.calls
        assert call["image"] == IMAGE and call["command"] == f"set -euo pipefail\n{literal}"
        assert call["workdir"] == str(work.resolve()) and call["timeout"] == 1800
        assert out["out_dir"] == str(work.resolve()) and out["returncode"] == 0
        assert out["files"] == [{"name": "a.mapped.txt", "size_bytes": 3}] and out["files_written"] == 1
        assert "note" not in out and "error" not in out
        log = [json.loads(line) for line in (work / ".run_command.jsonl").read_text().splitlines()]
        assert out["record"] == str(work.resolve() / ".run_command.jsonl")
        assert [(e["env"], e["image"], e["image_digest"], e["command"], e["returncode"], e["files"]) for e in log] == [
            (ENV_NAME, IMAGE, DIGEST, literal, 0, ["a.mapped.txt"])]
        PT.run_command(ENV_NAME, "samtools --version", out_dir=str(work))
        assert len((work / ".run_command.jsonl").read_text().splitlines()) == 2, "each run appends one line"

    def test_without_an_out_dir_the_command_runs_in_a_fresh_scratch_directory(self, container):
        first = PT.run_command(ENV_NAME, "samtools --version")
        second = PT.run_command(ENV_NAME, "samtools --version")
        commands = workspace.scratch_dir("commands").resolve()
        assert Path(first["out_dir"]).parent == commands and Path(second["out_dir"]).parent == commands
        assert first["out_dir"] != second["out_dir"]

    def test_a_clean_run_that_wrote_no_file_says_so(self, container, tmp_path):
        out = PT.run_command(ENV_NAME, "samtools --version", out_dir=str(tmp_path / "w"))
        assert out["code"] == "command.ran" and out["files"] == [] and out["files_written"] == 0
        assert out["note"].startswith(f"the command exited 0 and wrote no file under {(tmp_path / 'w').resolve()}")

    def test_a_writer_whose_reader_ended_early_is_broke_and_the_answer_says_what_141_is(self, container, tmp_path):
        container.answer = {"returncode": 141, "stdout": "", "stderr": "", "resource_usage": None}
        out = PT.run_command(ENV_NAME, "samtools view a.bam | head -n 5 > a.head.txt", out_dir=str(tmp_path / "w"))
        assert out["outcome"] == "broke" and out["error"] == "exit 141 with nothing on stderr"
        assert out["note"].startswith("exit 141 is a command on the left of a pipe stopped because its reader ended early")
        container.answer["returncode"] = 1
        assert "note" not in PT.run_command(ENV_NAME, "samtools view a.bam | head -n 5 > a.head.txt",
                                            out_dir=str(tmp_path / "w2"))

    def test_a_failed_command_is_broke_with_the_last_line_it_said(self, container, tmp_path):
        container.answer = {"returncode": 2, "stdout": "", "stderr": "[main] reading\nsamtools: no such file a.bam\n",
                                 "resource_usage": None}
        out = PT.run_command(ENV_NAME, "samtools view a.bam", out_dir=str(tmp_path / "w"))
        assert out["outcome"] == "broke" and out["code"] == "command.failed" and out["success"] is False
        assert out["returncode"] == 2 and out["error"] == "samtools: no such file a.bam"
        log = json.loads((tmp_path / "w" / ".run_command.jsonl").read_text())
        assert log["returncode"] == 2 and log["files"] == []

    def test_the_tool_takes_background_named_by_its_environment(self):
        from agent.skills.backgroundable import BACKGROUNDABLE
        assert BACKGROUNDABLE["run_command"] == ("env",)
