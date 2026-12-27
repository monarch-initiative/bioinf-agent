"""What a downloaded reference records, and where.

`download_reference_database` writes two files beside what it fetched: the sha256 of
the bytes the URL served (`<local_path>.source.sha256`) and where they came from
(`<local_path>.source.json`: name, version, url, description). The source record is
the last link of the download chain, so it exists only for a download that finished;
a reference whose version was not given says `unknown` rather than inventing one.

The install draft's patch funnel names the open drafts when it is handed an id that is
not one of them.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess

import pytest

from agent.skills.pipeline_state import PipelineState


# ── the record beside a downloaded reference ─────────────────────────────────

_FAKE_CURL = """#!/bin/bash
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out="$2"; shift; fi
  shift
done
{body}
"""


@pytest.fixture
def download(monkeypatch, tmp_path):
    """Run the command `download_reference_database` hands its job runner, with a
    `curl` on PATH that either serves fixed bytes or fails as an HTTP error does."""
    from agent import mcp_server as ms
    from agent.mcp_tools import data_tools
    started = {}
    monkeypatch.setattr(ms._job_manager, "start",
                        lambda cmd, job_id="", tool="": started.update(cmd=cmd) or
                        {"job_id": job_id, "status_path": "s", "log_path": "l"})

    def run(*, serves: bytes | None, **kw):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        body = (f"printf '%b' {serves.decode()!r} > \"$out\"" if serves is not None
                else "echo 'curl: (22) The requested URL returned error: 404' >&2; exit 22")
        (bin_dir / "curl").write_text(_FAKE_CURL.format(body=body))
        (bin_dir / "curl").chmod(0o755)
        r = data_tools.download_reference_database(**kw)
        done = subprocess.run(["bash", "-c", started["cmd"]], capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"})
        return r, done
    return data_tools, run


def test_a_finished_download_records_its_source_beside_the_file(download, tmp_path):
    data_tools, run = download
    target = tmp_path / "refs" / "chr22.gtf"
    r, done = run(serves=b"chr22\tHAVANA\tgene\n", name="chr22_gtf", url="https://example.org/chr22.gtf",
                  local_path=str(target), version="47", description="GENCODE 47, chr22", extract=False)
    assert done.returncode == 0, done.stderr
    assert r["local_path"] == str(target) and target.read_bytes() == b"chr22\tHAVANA\tgene\n"
    sidecar = (tmp_path / "refs" / "chr22.gtf.source.sha256").read_text().strip()
    assert sidecar == hashlib.sha256(b"chr22\tHAVANA\tgene\n").hexdigest()
    record = json.loads((tmp_path / "refs" / f"chr22.gtf{data_tools.SOURCE_RECORD_SUFFIX}").read_text())
    assert record == {"name": "chr22_gtf", "version": "47", "url": "https://example.org/chr22.gtf",
                      "description": "GENCODE 47, chr22"}


def test_a_download_with_no_version_says_unknown_rather_than_inventing_one(download, tmp_path):
    data_tools, run = download
    target = tmp_path / "a.vcf"
    _, done = run(serves=b"##fileformat=VCFv4.2\n", name="vcf", url="https://example.org/a.vcf",
                  local_path=str(target), extract=False)
    assert done.returncode == 0, done.stderr
    record = json.loads(open(f"{target}{data_tools.SOURCE_RECORD_SUFFIX}").read())
    assert record["version"] == "unknown" and record["description"] is None


def test_a_failed_download_leaves_no_source_record(download, tmp_path):
    data_tools, run = download
    target = tmp_path / "gone.gtf"
    _, done = run(serves=None, name="gtf", url="https://example.org/gone.gtf",
                  local_path=str(target), version="47", extract=False)
    assert done.returncode != 0
    assert not os.path.exists(f"{target}{data_tools.SOURCE_RECORD_SUFFIX}")
    assert not os.path.exists(f"{target}.source.sha256")


# ── the install draft's patch funnel ─────────────────────────────────────────

def test_an_unknown_pipeline_id_lists_the_open_drafts():
    ps = PipelineState({})
    pid = ps.start("demo", "d")["pipeline_id"]
    r = ps.patch("nope", {"description": "x"})
    assert r["code"] == "pipeline_state.unknown_pipeline" and r["open_drafts"] == [pid] and pid in r["error"]
