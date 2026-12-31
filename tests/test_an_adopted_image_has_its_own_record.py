"""An image frozen as it is has a record of its own.

`freeze_from_image` and `build_env_from_authors_recipe` register the image they were
given. Its key is that image and the platform (`freeze.image_request_key`), never a
tool's name with a version the caller typed: such a key is the key of an install that
asks for that package at that version, so that install would be answered with the
image, and freezing the image would replace the record of an environment already
frozen from the package. The version asked for stays on the record, where the reports
read it for the tool the image is for.
"""
from __future__ import annotations

import inspect
import re

import pytest

from agent.skills import freeze
from agent.skills import freeze_from_image as F
from agent.skills.env_report_helpers import requested_versions, version_divergences
from agent.skills.env_report_html import render_env_report_html
from agent.skills.freeze import EnvCache
from env_records import env_record, shipped_binary
from freeze_fixtures import mock_docker

SAMTOOLS = "quay.io/biocontainers/samtools:1.21--h50ea8bc_0"
SAMTOOLS_KEY = f"image:{SAMTOOLS}|linux/amd64|none"


def _adopt(cache, env_dir, *, image=SAMTOOLS, name="st_img", version="",
           tools=("samtools",), platform="linux/amd64") -> dict:
    out = F.freeze_from_image(
        image=image, name=name, version=version, platform=platform,
        tools=[{"name": t, "evidence": f"{t} --version"} for t in tools],
        env_cache=cache, env_dir=env_dir / name)
    assert out["outcome"] == "proven", out
    return out


@pytest.fixture
def cache(tmp_path, monkeypatch) -> EnvCache:
    mock_docker(monkeypatch)
    return EnvCache(tmp_path / "environments" / "_env_cache.json")


# ── the key ──────────────────────────────────────────────────────────────────

def test_the_key_is_the_image_and_the_platform():
    assert freeze.image_request_key(SAMTOOLS, "linux/amd64") == SAMTOOLS_KEY
    # one platform, however it is spelled
    assert freeze.image_request_key(SAMTOOLS, "linux-64") == SAMTOOLS_KEY
    assert freeze.image_request_key(SAMTOOLS, "linux/arm64") != SAMTOOLS_KEY


@pytest.mark.parametrize("specs", [
    ["samtools=1.19"], ["samtools"], ["bwa=0.7.18", "samtools=1.21"], ["notebook<7"], ["image-tools=2"],
])
def test_a_request_for_packages_never_has_an_images_key(specs):
    key = freeze.request_key([(n, v or "") for n, v in freeze.parse_tools(specs)], "linux-64")
    assert not key.startswith(freeze.IMAGE_KEY), key


def test_the_image_path_takes_no_key_from_its_caller():
    assert "request_key" not in inspect.signature(F.freeze_from_image).parameters
    assert "request_key" not in inspect.signature(F.build_from_authors_recipe).parameters


def test_what_is_said_about_the_image_is_not_in_its_key(cache, tmp_path):
    keys = {
        _adopt(cache, tmp_path)["request_key"],
        _adopt(cache, tmp_path, version="1.19")["request_key"],
        _adopt(cache, tmp_path, version="1.21", name="other")["request_key"],
        _adopt(cache, tmp_path, tools=("bcftools", "samtools"))["request_key"],
    }
    assert keys == {SAMTOOLS_KEY}
    assert list(cache.all()) == [SAMTOOLS_KEY]


def test_another_platform_of_the_image_is_another_record(cache, tmp_path, monkeypatch):
    import agent.skills.locus as locus
    _adopt(cache, tmp_path)
    monkeypatch.setattr(locus, "image_arch", lambda ref: {"resolved": True, "arch": "arm64"})
    arm = _adopt(cache, tmp_path, name="st_arm", platform="linux/arm64")["request_key"]
    assert arm == f"image:{SAMTOOLS}|linux/arm64|none" and len(cache.all()) == 2


# ── the two failures the old key made ────────────────────────────────────────

def test_an_install_by_version_is_not_answered_with_the_image(cache, tmp_path):
    """The image holds samtools 1.21 and is frozen with 1.19 typed as its version."""
    _adopt(cache, tmp_path, version="1.19")
    asked = freeze.request_key([("samtools", "1.19")], "linux-64")
    assert cache.lookup(asked) is None
    assert cache.lookup_anchored(asked, lambda ref: True) is None


def test_freezing_an_image_replaces_no_other_environments_record(cache, tmp_path):
    from_the_package = freeze.request_key([("samtools", "1.21")], "linux-64")
    cache.register(from_the_package, env_record(name="smoke"))
    _adopt(cache, tmp_path, name="other", version="1.21")
    assert cache.lookup(from_the_package) == env_record(name="smoke")
    assert {r["name"] for r in cache.all().values()} == {"smoke", "other"}


def test_two_images_declared_alike_keep_two_records(cache, tmp_path):
    a = _adopt(cache, tmp_path, name="a", version="1.21")["request_key"]
    b = _adopt(cache, tmp_path, name="b", version="1.21",
               image="ghcr.io/lab/samtools-patched:1.21")["request_key"]
    assert a != b
    assert {k: r["name"] for k, r in cache.all().items()} == {a: "a", b: "b"}


def test_the_same_image_again_replaces_its_own_record(cache, tmp_path):
    _adopt(cache, tmp_path, tools=("samtools",))
    _adopt(cache, tmp_path, tools=("samtools", "bcftools"))
    (record,) = cache.all().values()
    assert record["requested_tools"] == ["samtools", "bcftools"]


# ── the version that was asked for ───────────────────────────────────────────

def _record(**over) -> dict:
    """An adopted image holding talos 7.0.1 and bcftools 1.21, as the path records it."""
    rec = {
        "name": "talos", "mode": "adopt", "build_method": "adopt-image",
        "image": "ghcr.io/populationgenomics/talos:7.0.2",
        "image_digest": "sha256:65a4f9715a2b" + "0" * 52, "content_digest": "sha256:def456",
        "platform": "linux/amd64", "created_at": "2026-07-07T00:00:00Z",
        "request_key": "image:ghcr.io/populationgenomics/talos:7.0.2|linux/amd64|none",
        "version": "7.0.2",
        "requested_tools": ["talos", "bcftools"],
        "resolved_packages": [],
        "verifications": [
            {"label": t, "tool": t, "check": f"{t} --version", "rc": 0, "passed": True, "out": f"{t} {v}"}
            for t, v in (("talos", "7.0.1"), ("bcftools", "1.21"))],
        "shipped_binaries": [shipped_binary(t, version=v, provenance="validated in the adopt-image image")
                             for t, v in (("talos", "7.0.1"), ("bcftools", "1.21"))],
        "validation_locus": "adopted",
    }
    rec.update(over)
    return rec


def _tool_rows(html: str) -> dict[str, list[str]]:
    table = re.search(r"<h2>Tools.*?</section>", html, re.S).group(0)
    rows = [[re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
             for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            for row in re.findall(r"<tr>(.*?)</tr>", table, re.S)]
    return {cells[0]: cells for cells in rows if cells}


def test_the_asked_version_is_the_first_tools_and_no_other(cache, tmp_path):
    assert requested_versions(_record()) == {"talos": "7.0.2"}
    assert version_divergences(_record()) == [{"tool": "talos", "requested": "7.0.2", "installed": "7.0.1"}]
    rows = _tool_rows(render_env_report_html(_record()))
    assert rows["talos"][1] == "7.0.2" and "≠ requested 7.0.2" in rows["talos"][2]
    assert rows["bcftools"][1] == "any" and rows["bcftools"][2] == "1.21"


def test_no_version_asked_reads_as_none_asked():
    record = _record(version="")
    assert requested_versions(record) == {} and version_divergences(record) == []
    rows = _tool_rows(render_env_report_html(record))
    assert rows["talos"][1] == "any" and rows["bcftools"][1] == "any"
    # nothing of the image's digest stands where a version would
    assert "65a4f9715a2b" not in " ".join(rows["talos"][:3])


def test_the_record_keeps_the_version_it_was_asked_for(cache, tmp_path):
    _adopt(cache, tmp_path, version="1.19")
    (record,) = cache.all().values()
    assert record["version"] == "1.19" and requested_versions(record) == {"samtools": "1.19"}


def test_a_record_under_an_earlier_key_reads_as_it_did():
    record = _record(request_key="talos=7.0.2|linux/amd64|none", version="")
    assert requested_versions(record) == {"talos": "7.0.2"}
