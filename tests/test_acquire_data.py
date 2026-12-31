"""Tests for acquire_data — reference data fetched onto the cluster by a compute node.

Covers:
  - the simple SLURM download-script renderer (resumable, sidecar, extract, header)
  - acquire_to_cluster refusals (bad name / no url / non-ssh / no common_data /
    remote_dir outside common_data) + happy path (mocked transfer + sbatch), and the
    submission manifest that records what was fetched, from where, at which version
  - a re-submit, which runs the acquisition's own script again and never races a job
  - the recipe runner's provenance sweep, and a data step run inside a staged image
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from agent.skills import acquire_data, compute_access, workflow_render


_FAKE_ACCESS = {
    "compute_envs": [{
        "name": "hpc", "type": "ssh", "host": "hpc-test", "email": "a@b.org",
        "agent_common_data_target": {
            "path": "/work/common",
            "permissions": ["file_name_only", "upload", "download", "exec"],
        },
    }],
    "projects": [],
}


def _slurm_v():
    return workflow_render._check_slurm(dict(acquire_data._DEFAULT_DL_SLURM))


# ---------------------------------------------------------------------------
# Renderer
# ---------------------------------------------------------------------------

class TestRenderDownloadScript:
    def test_header_and_resumable_fetch_and_sidecar(self):
        s = acquire_data.render_download_script(
            name="gnomad", url="https://x.org/g.vcf.bgz",
            dest_filename="g.vcf.bgz", extract=False, slurm_v=_slurm_v(), email="")
        assert s.startswith("#!/usr/bin/env bash\n")
        assert "#SBATCH --job-name=acquire_gnomad" in s
        assert "#SBATCH --output=%x-%j.out" in s
        # resumable: both wget -c and curl -C - present (fallback chain)
        assert "wget -c" in s
        assert "curl -L --fail -C -" in s
        # sha256 sidecar anchor
        assert "g.vcf.bgz.source.sha256" in s
        # runs on a compute node via SLURM_SUBMIT_DIR
        assert 'cd "${SLURM_SUBMIT_DIR:-' in s
        assert "set -euo pipefail" in s

    def test_no_email_no_mail_lines(self):
        s = acquire_data.render_download_script(
            name="x", url="https://x.org/f.dat", dest_filename="f.dat",
            extract=False, slurm_v=_slurm_v(), email="")
        assert "--mail-user" not in s

    def test_extract_block_per_archive_type(self):
        for fn, tool in (("d.zip", "unzip -o"), ("d.tar.gz", "tar -xzf"),
                         ("d.tgz", "tar -xzf"), ("d.tar", "tar -xf")):
            s = acquire_data.render_download_script(
                name="x", url=f"https://x.org/{fn}", dest_filename=fn,
                extract=True, slurm_v=_slurm_v(), email="")
            assert tool in s, f"{fn} should render {tool}"

    def test_no_extract_block_for_plain_file(self):
        s = acquire_data.render_download_script(
            name="x", url="https://x.org/f.vcf.gz", dest_filename="f.vcf.gz",
            extract=True, slurm_v=_slurm_v(), email="")
        # a .vcf.gz is not an archive we unpack; no tar/unzip
        assert "tar -x" not in s and "unzip" not in s


class TestTheDownloadJobItself:
    """The job script run through bash as a compute node runs it, `wget` a script that
    serves fixed bytes or fails as an HTTP error does."""

    def _run(self, tmp_path, *, serves, **kw):
        acq = tmp_path / "acq"
        acq.mkdir(parents=True)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        body = (f"printf '%s' {serves!r} > \"$3\"" if serves is not None
                else "echo 'ERROR 404: Not Found.' >&2; exit 8")
        (bin_dir / "wget").write_text(f"#!/bin/bash\n{body}\n")      # wget -c -O <dest> <url>
        (bin_dir / "wget").chmod(0o755)
        script = acquire_data.render_download_script(extract=False, slurm_v=_slurm_v(), email="", **kw)
        done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=acq,
                              env={"PATH": f"{bin_dir}:/usr/bin:/bin", "SLURM_SUBMIT_DIR": str(acq)})
        return acq, done

    def test_a_finished_download_has_its_source_record_beside_it_as_a_local_one_has(self, tmp_path):
        said = "GENCODE 47, chr22; it's the 'primary' set"
        acq, done = self._run(tmp_path, serves="chr22 gene", name="chr22_gtf", url="https://example.org/a/chr22.gtf",
                              dest_filename="chr22.gtf", version="47", description=said)
        assert done.returncode == 0, done.stderr
        assert (acq / "chr22.gtf.source.sha256").read_text().strip() == hashlib.sha256(b"chr22 gene").hexdigest()
        record = json.loads((acq / f"chr22.gtf{acquire_data.SOURCE_RECORD_SUFFIX}").read_text())
        assert record == {"name": "chr22_gtf", "version": "47", "url": "https://example.org/a/chr22.gtf", "description": said}
        assert (acq / acquire_data.acquired_marker("chr22_gtf")).is_file()
        from agent.mcp_tools import data_tools
        assert data_tools.SOURCE_RECORD_SUFFIX == acquire_data.SOURCE_RECORD_SUFFIX == ".source.json"

    def test_a_version_nobody_gave_is_unknown_and_a_failed_download_leaves_no_record(self, tmp_path):
        acq, done = self._run(tmp_path / "a", serves="x", name="db", url="https://example.org/f.dat", dest_filename="f.dat")
        assert done.returncode == 0, done.stderr
        record = json.loads((acq / "f.dat.source.json").read_text())
        assert record["version"] == "unknown" and record["description"] is None
        acq, done = self._run(tmp_path / "b", serves=None, name="db", url="https://example.org/f.dat",
                              dest_filename="f.dat", version="1")
        assert done.returncode != 0
        assert sorted(os.listdir(acq)) == [], "no record, no sidecar, no marker"


class TestAcquireToClusterRefusals:
    def test_bad_name(self):
        r = acquire_data.acquire_to_cluster(
            name="bad name!", url="https://x.org/f", compute_env="hpc")
        assert r["outcome"] == "refused" and r["code"] == "acquire.bad_name"

    def test_no_url(self, monkeypatch):
        r = acquire_data.acquire_to_cluster(
            name="ok", url="", compute_env="hpc")
        assert r["code"] == "acquire.no_url"

    def test_non_ssh_env(self, monkeypatch):
        acc = {"compute_envs": [{"name": "lap", "type": "local"}], "projects": []}
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: acc)
        r = acquire_data.acquire_to_cluster(
            name="ok", url="https://x.org/f", compute_env="lap")
        assert r["code"] == "acquire.not_ssh_env"

    def test_no_common_data(self, monkeypatch):
        acc = {"compute_envs": [{"name": "hpc", "type": "ssh", "host": "h"}],
               "projects": []}
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: acc)
        r = acquire_data.acquire_to_cluster(
            name="ok", url="https://x.org/f", compute_env="hpc")
        assert r["code"] == "acquire.no_common_data"

    def test_remote_dir_outside_common_data(self, monkeypatch):
        monkeypatch.setattr(compute_access, "load_access",
                            lambda *_a, **_k: _FAKE_ACCESS)
        r = acquire_data.acquire_to_cluster(
            name="ok", url="https://x.org/f", compute_env="hpc",
            remote_dir="/somewhere/else")
        assert r["code"] == "acquire.remote_dir_outside_common_data"


class TestAcquireToClusterHappyPath:
    def test_an_upload_not_yet_in_place_is_handed_back_with_the_call_that_places_it(self, monkeypatch):
        from agent.skills import transfer
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: _FAKE_ACCESS)
        monkeypatch.setattr(transfer, "upload", lambda **kw: {
            "outcome": "loop", "code": "transfer.globus_rename_unanswered",
            "error": "`globus rename` did not answer within 60s; it may have been made",
            "task_id": "33333333-3333-3333-3333-333333333333"})
        r = acquire_data.acquire_to_cluster(
            name="exomiser_hg38", url="https://x.org/exomiser_2402.zip", compute_env="hpc")
        assert (r["outcome"], r["code"]) == ("loop", "acquire.upload_still_running"), r
        assert "not yet in place" in r["error"] and "or says why it cannot" in r["remedy"]

    def test_submits_and_records_what_was_fetched_in_the_manifest(self, monkeypatch):
        from agent.skills import transfer, submit_workflow

        monkeypatch.setattr(compute_access, "load_access",
                            lambda *_a, **_k: _FAKE_ACCESS)
        captured = {}

        def fake_upload(**kw):
            captured["remote_abs_path"] = kw["remote_abs_path"]
            return {"success": True, "remote_abs_path": kw["remote_abs_path"]}

        def fake_sbatch(env, workflow_dir, **kw):
            captured["workflow_dir"] = workflow_dir
            return {"job_id": "999001", "launcher": f"{workflow_dir}/launcher.sh"}

        monkeypatch.setattr(transfer, "upload", fake_upload)
        monkeypatch.setattr(submit_workflow, "sbatch_via_ssh", fake_sbatch)
        monkeypatch.setattr(submit_workflow, "_write_submission_manifest",
                            lambda **kw: captured.setdefault("manifest", kw["manifest"]) and "/tmp/manifest.json")

        r = acquire_data.acquire_to_cluster(
            name="exomiser_hg38", url="https://x.org/exomiser_2402.zip",
            compute_env="hpc", version="2402", description="Exomiser hg38 data")

        assert r["outcome"] == "proven" and r["success"] is True
        assert r["job_id"] == "999001"
        # landed under common_data/<name>
        assert captured["workflow_dir"] == "/work/common/exomiser_hg38"
        assert captured["remote_abs_path"] == "/work/common/exomiser_hg38/launcher.sh"
        # archive → db_path is the extracted DIR
        assert r["db_path"] == "/work/common/exomiser_hg38"
        assert r["manifest_path"] == "/tmp/manifest.json"
        # the manifest is the record: what was fetched, from where, at which version, to where
        m = captured["manifest"]
        assert m["kind"] == "reference_data_acquisition" and m["job_id"] == "999001"
        assert m["source_url"] == "https://x.org/exomiser_2402.zip"
        assert m["version"] == "2402" and m["description"] == "Exomiser hg38 data"
        assert m["db_path"] == "/work/common/exomiser_hg38" and m["compute_env"] == "hpc"
        assert m["sidecar"].startswith("/work/common/exomiser_hg38/") and m["sidecar"].endswith(".source.sha256")

    def test_a_download_with_no_version_says_unknown_rather_than_inventing_one(self, monkeypatch):
        from agent.skills import transfer, submit_workflow
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: _FAKE_ACCESS)
        monkeypatch.setattr(transfer, "upload", lambda **kw: {"success": True})
        monkeypatch.setattr(submit_workflow, "sbatch_via_ssh", lambda env, d, **kw: {"job_id": "1"})
        seen = {}
        monkeypatch.setattr(submit_workflow, "_write_submission_manifest",
                            lambda **kw: seen.setdefault("m", kw["manifest"]) and "/tmp/m.json")
        acquire_data.acquire_to_cluster(name="gtf", url="https://x.org/g.gtf.gz", compute_env="hpc")
        assert seen["m"]["version"] == "unknown" and "description" not in seen["m"]


class TestResubmit:
    """An acquisition that has not reported finishing is resumed by submitting it
    again. Its job script is already in the directory, so a re-submit runs that one
    again (the job resumes) — once no job of it is still queued or running there, and
    only when the script there is this acquisition's own."""

    def _resubmit(self, tmp_path, monkeypatch, *, squeue: str, there: str | bytes | None = None,
                  second: dict | None = None, ssh_down: bool = False, profile: str = ""):
        import os
        import shlex
        import subprocess
        from agent.skills import submit_workflow, transfer
        common = tmp_path / "common"
        acq = common / "gnomad"
        acq.mkdir(parents=True)
        access = {"compute_envs": [{**_FAKE_ACCESS["compute_envs"][0],
                                    "agent_common_data_target": {"path": str(common),
                                                                 "permissions": ["upload", "download", "exec"]}}],
                  "projects": []}
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: access)
        sent = {}

        def fake_upload(**kw):                   # the first submit's script is the one there
            dest = Path(kw["remote_abs_path"])
            if dest.exists():
                return {"outcome": "refused", "code": "transfer.remote_exists", "error": "exists"}
            dest.write_bytes(Path(kw["local_path"]).read_bytes() if there is None else
                             there if isinstance(there, bytes) else there.encode())
            return {"success": True}
        monkeypatch.setattr(transfer, "upload", fake_upload)
        monkeypatch.setattr(submit_workflow, "sbatch_via_ssh",
                            lambda env, d, **kw: sent.setdefault("sbatch", []).append(d) or {"job_id": "77"})
        monkeypatch.setattr(submit_workflow, "_write_submission_manifest", lambda **kw: str(tmp_path / "m.json"))
        bin_dir = tmp_path / "bin"; bin_dir.mkdir()
        (bin_dir / "squeue").write_text("#!/bin/bash\n" + squeue.replace("{acq}", str(acq)))
        (bin_dir / "squeue").chmod(0o755)
        real = subprocess.run

        def via_bash(argv, *a, **kw):
            if ssh_down:
                return subprocess.CompletedProcess(argv, 255, stdout=b"", stderr=b"Connection refused")
            # `profile`: what a login shell's profile prints before the probe runs
            return real(["bash", "-c", profile + shlex.split(argv[-1])[-1]], capture_output=True, text=kw.get("text"),
                        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "USER": "u"})
        monkeypatch.setattr(acquire_data.subprocess, "run", via_bash)

        def submit(**kw):
            return acquire_data.acquire_to_cluster(name="gnomad", url="https://x.org/g.vcf.bgz",
                                                   compute_env="hpc", **kw)
        first = submit()
        return first, submit(**(second or {})), sent

    def test_a_resubmit_runs_its_own_script_again(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="echo '9 RUNNING /elsewhere'\n")
        assert first["outcome"] == "proven" and again["outcome"] == "proven", again
        assert len(sent["sbatch"]) == 2

    def test_a_job_still_running_there_is_never_raced(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="echo '77 RUNNING {acq}'\n")
        assert (again["outcome"], again["code"]) == ("refused", "acquire.still_running"), again
        assert again["jobs"] == ["77 RUNNING"] and len(sent["sbatch"]) == 1

    def test_a_scheduler_that_cannot_answer_submits_nothing(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch,
                                            squeue="echo 'Socket timed out' >&2; exit 1\n")
        assert (again["outcome"], again["code"]) == ("broke", "acquire.resubmit_unchecked"), again
        assert "Socket timed out" in again["error"] and len(sent["sbatch"]) == 1

    def test_a_cluster_that_cannot_be_asked_submits_nothing(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="true\n", ssh_down=True)
        assert (again["outcome"], again["code"]) == ("broke", "acquire.resubmit_unchecked"), again
        assert "Connection refused" in again["error"] and len(sent["sbatch"]) == 1

    def test_a_script_that_differs_only_in_its_slurm_request_says_so(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="true\n",
                                            second={"slurm": {"time": "3-00:00:00", "mem": "4g"}})
        assert (again["outcome"], again["code"]) == ("refused", "acquire.slurm_differs"), again
        assert "resumes where it stopped" in again["remedy"] and len(sent["sbatch"]) == 1

    def test_another_acquisitions_script_is_refused_not_overwritten(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="true\n", there="#!/bin/bash\nother\n")
        assert (again["outcome"], again["code"]) == ("refused", "acquire.acq_dir_holds_another"), again

    @pytest.mark.parametrize("there", [
        b"#!/bin/bash\nBIOINF_FILE_END\nLIVE=12 RUNNING\nSHA=x\n",   # lines that look like the probe's own
        b"\xff\xfe\x00binary",                                        # not text at all
    ], ids=["probe_lines_inside", "not_utf8"])
    def test_a_file_is_the_same_only_byte_for_byte(self, tmp_path, monkeypatch, there):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="true\n", there=there)
        assert (again["outcome"], again["code"]) == ("refused", "acquire.acq_dir_holds_another"), again
        assert len(sent["sbatch"]) == 1

    @pytest.mark.parametrize("squeue,code", [("echo '77 RUNNING {acq}'\n", "acquire.still_running"),
                                             ("echo 'Socket timed out' >&2; exit 1\n", "acquire.resubmit_unchecked")],
                             ids=["job_still_running", "scheduler_cannot_answer"])
    def test_a_login_profile_that_leaves_a_line_open_hides_nothing(self, tmp_path, monkeypatch, squeue, code):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue=squeue,
                                            profile="printf 'modules loaded. '; ")
        assert again["code"] == code and len(sent["sbatch"]) == 1, again

    def test_this_script_with_its_line_endings_changed_is_another_file(self, tmp_path, monkeypatch):
        first, again, sent = self._resubmit(tmp_path, monkeypatch, squeue="true\n")
        script = next((tmp_path / "common" / "gnomad").glob("*.sh"))
        script.write_bytes(script.read_bytes().replace(b"\n", b"\r\n"))
        third = acquire_data.acquire_to_cluster(name="gnomad", url="https://x.org/g.vcf.bgz",
                                                compute_env="hpc")
        assert (third["outcome"], third["code"]) == ("refused", "acquire.acq_dir_holds_another"), third
        assert len(sent["sbatch"]) == 2


# ---------------------------------------------------------------------------
# A recipe's provenance sweep, and a data step that lives inside the image
# ---------------------------------------------------------------------------

class TestRecipeRunner:
    def test_the_sweep_hashes_every_produced_file_at_any_depth_and_never_its_own_logs(self, tmp_path, monkeypatch):
        """A setup step that writes into a subdirectory (monarch_kg/…) is anchored file by
        file; the job's own .out/.err, still being written while the sweep runs, are not."""
        import subprocess
        script = acquire_data.render_recipe_runner_script(
            name="kg", recipe_filename="gather.sh", mask_tools=(), slurm_v=_slurm_v(), email="")
        (tmp_path / "gather.sh").write_text("mkdir -p monarch_kg/sub && echo a > monarch_kg/sub/edges.tsv "
                                           "&& echo b > top.txt && ln -s top.txt latest.txt "
                                           "&& echo c > monarch_kg/launcher.sh\n")
        (tmp_path / "acquire_kg-4242.out").write_text("log")
        (tmp_path / "launcher.sh").write_text(script)
        r = subprocess.run(["bash", "launcher.sh"], cwd=tmp_path, capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin:/usr/sbin", "SLURM_SUBMIT_DIR": str(tmp_path)})
        assert r.returncode == 0, r.stderr
        sidecars = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.source.sha256"))
        assert sidecars == ["latest.txt.source.sha256", "monarch_kg/launcher.sh.source.sha256",
                            "monarch_kg/sub/edges.tsv.source.sha256", "top.txt.source.sha256"]


class TestDataStepInsideTheImage:
    KEY = "monarch-phenologs=0.3.0|linux/amd64|none"

    def _call(self, monkeypatch, *, staged=True, granted="/proj/lab", **kw):
        from agent.skills import stage_apptainer, transfer, submit_workflow
        zone = {"permissions": ["file_name_only", "upload", "download", "exec"]}
        access = {"compute_envs": [{**_FAKE_ACCESS["compute_envs"][0],
                                    "apptainer_module": "apptainer/1.5.0",
                                    "agent_scratch_target": {"path": "/work/scratch", **zone},
                                    "agent_pipelines_target": {"path": "/work/pipelines", **zone},
                                    "container_upload_target": {"path": "/work/containers",
                                                                "permissions": ["upload"]}}],
                  "projects": [{"name": "lab", "compute_env_access": [
                      {"compute_env": "hpc", "directories": [{"path": granted, "permissions": ["upload"]}]},
                      {"compute_env": "other", "directories": [{"path": "/elsewhere", "permissions": ["upload"]}]}]}]}
        monkeypatch.setattr(compute_access, "load_access", lambda *_a, **_k: access)
        monkeypatch.setattr(stage_apptainer, "_remote_sif_exists", lambda env, sif, **k: staged)
        sent = {}

        def fake_upload(**kw):
            sent[kw["remote_abs_path"]] = Path(kw["local_path"]).read_text()
            return {"success": True, "remote_abs_path": kw["remote_abs_path"]}
        monkeypatch.setattr(transfer, "upload", fake_upload)
        monkeypatch.setattr(submit_workflow, "sbatch_via_ssh", lambda env, d, **k: {"job_id": "77", "launcher": d})
        monkeypatch.setattr(submit_workflow, "_write_submission_manifest", lambda **k: "/tmp/m.json")

        class Cache:
            def lookup_verified(self, key):
                return ({"name": "monarch_phenologs", "content_digest": "sha256:" + "b8" * 32}, [])
        r = acquire_data.acquire_via_recipe(name="kg_2026", compute_env="hpc", _env_cache=Cache(), **kw)
        return r, sent

    def test_a_command_runs_inside_the_staged_sif(self, monkeypatch):
        r, sent = self._call(monkeypatch, freeze_request_key=self.KEY,
                             command="python /app/python/01_download_and_setup.py -p . -gv 2026-03-06")
        assert r["outcome"] == "proven" and r["recipe"] == "run_in_image.sh", r
        recipe = sent["/work/common/kg_2026/run_in_image.sh"]
        assert "module load apptainer/1.5.0\n" in recipe
        assert ("apptainer exec --cleanenv --bind /work/common:/work/common:ro --bind \"$PWD\" --pwd \"$PWD\" "
                "/work/containers/monarch_phenologs_b8b8b8b8b8b8.sif ") in recipe
        assert r["image"]["digest"] == "sha256:" + "b8" * 32 and "01_download_and_setup.py" in r["note"]
        assert "'python /app/python/01_download_and_setup.py -p . -gv 2026-03-06'" in recipe

    def test_an_image_not_staged_or_a_half_request_is_refused(self, monkeypatch):
        r, _ = self._call(monkeypatch, staged=False, freeze_request_key=self.KEY, command="true")
        assert r["code"] == "acquire.sif_not_staged" and "stage_apptainer_image(" in r["remedy"]
        r, _ = self._call(monkeypatch, staged=None, freeze_request_key=self.KEY, command="true")
        assert r["code"] == "acquire.sif_unreadable", "an ssh failure is not a missing .sif"
        r, _ = self._call(monkeypatch, freeze_request_key=self.KEY)
        assert r["code"] == "acquire.recipe_or_image"
        r, _ = self._call(monkeypatch, freeze_request_key=self.KEY, command="true", remote_dir="/work/common")
        assert r["code"] == "acquire.remote_dir_outside_common_data", "never the zone root itself"

    def test_a_reference_is_built_from_a_file_where_a_download_put_it(self, monkeypatch):
        """The image sees the common-data zone read-only, so a command names the file it
        builds from by its path there; a path in the image itself is the image's own."""
        r, sent = self._call(monkeypatch, freeze_request_key=self.KEY,
                             command="bwa index -p chr22 /work/common/chr22_hg38/chr22.fa.gz && ls /opt/tool/db")
        assert r["outcome"] == "proven", r
        assert "'bwa index -p chr22 /work/common/chr22_hg38/chr22.fa.gz && ls /opt/tool/db'" \
            in sent["/work/common/kg_2026/run_in_image.sh"]

    def test_a_path_is_under_a_zone_by_whole_directory_names(self, monkeypatch):
        """`/work/scratch_old` is not in the scratch zone `/work/scratch`; and a file in the
        common-data zone is seen whatever else is granted around it."""
        r, _ = self._call(monkeypatch, freeze_request_key=self.KEY, command="ls /work/scratch_old/x /work/commons/y")
        assert r["outcome"] == "proven", r
        r, _ = self._call(monkeypatch, granted="/work", freeze_request_key=self.KEY,
                          command="bwa index -p chr22 /work/common/chr22_hg38/chr22.fa.gz")
        assert r["outcome"] == "proven", "the project's directory holds the zone; the zone is still seen"
        r, _ = self._call(monkeypatch, granted="/work", freeze_request_key=self.KEY, command="ls /work/other/x")
        assert r["code"] == "acquire.command_names_unseen_path" and r["paths"] == ["/work/other/x"], r

    @pytest.mark.parametrize("path", ["/work/scratch/lab/assembly.fa", "/work/pipelines/run1/results/x.fa",
                                      "/work/containers/tool.sif", "/proj/lab/assembly.fa"],
                             ids=["scratch", "pipelines", "containers", "a_project_directory"])
    def test_a_command_naming_a_file_the_image_cannot_see_is_refused_before_anything_is_sent(self, monkeypatch, path):
        r, sent = self._call(monkeypatch, freeze_request_key=self.KEY, command=f"bwa index -p chr22 {path}")
        assert (r["outcome"], r["code"]) == ("refused", "acquire.command_names_unseen_path"), r
        assert r["paths"] == [path] and path in r["error"] and "/work/common" in r["remedy"], r
        assert sent == {}, "nothing was sent and no job was submitted"

    def test_a_directory_granted_on_another_env_is_no_reason_to_refuse(self, monkeypatch):
        r, _ = self._call(monkeypatch, freeze_request_key=self.KEY, command="ls /elsewhere/x")
        assert r["outcome"] == "proven", r
