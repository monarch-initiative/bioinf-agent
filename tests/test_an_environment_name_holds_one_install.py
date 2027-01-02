"""An environment's name holds one install, and a name that is left out is made from its tools.

A frozen environment is kept under its name: the folder of its record, the stem of every
file in it, and what a pipeline stage writes as `env:`. Two installs under one name would
share those files, the second's report and recipe replacing the first's; an install under
two names would leave the first name's files describing a record that has moved.

The rule (`agent/skills/env_names.py`): a name the caller gives is the name; one left out
is the tools' names in lower case, sorted and joined by `_`; when that name is another
install's, one tool asked for at a version takes `<name>_<version>` and anything else
the next of `_v2`, `_v3`. No install is written over another: a given name that another
install holds is refused, and the cache refuses it again where the record is written.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from agent import mcp_server as _ms
from agent.mcp_tools import freeze_tools
from agent.skills import env_names, freeze, workspace
from agent.skills import freeze_from_image as F
from agent.skills.freeze import EnvCache, NameTaken, parse_tools
from env_records import env_record
from freeze_fixtures import mock_docker


def _first(tools, n: int) -> list[str]:
    names = env_names.candidates(tools)
    return [next(names) for _ in range(n)]


# ── the names a set of tools may take ────────────────────────────────────────

def test_one_tool_is_named_after_itself_then_with_its_version_then_counted():
    assert _first([("samtools", "1.21")], 4) == ["samtools", "samtools_1.21", "samtools_1.21_v2", "samtools_1.21_v3"]


def test_one_tool_with_no_version_is_counted():
    assert _first([("samtools", None)], 3) == ["samtools", "samtools_v2", "samtools_v3"]


def test_several_tools_are_joined_in_sorted_order_with_no_version():
    asked = [("samtools", "1.21"), ("bwa", "0.7.18")]
    assert _first(asked, 3) == ["bwa_samtools", "bwa_samtools_v2", "bwa_samtools_v3"]
    assert _first(list(reversed(asked)), 1) == ["bwa_samtools"], "the same tools in another order are one name"


def test_a_name_is_lower_case_and_holds_only_what_a_file_name_can():
    assert _first([("STAR", None)], 1) == ["star"]
    assert _first([("Google Cloud SDK", None)], 1) == ["google_cloud_sdk"]
    assert _first([("github:owner/repo", None)], 1) == ["github_owner_repo"]
    assert _first([("bioconductor-deseq2", "1.42.0")], 2) == ["bioconductor-deseq2", "bioconductor-deseq2_1.42.0"]
    for name in _first([("  .Odd--Tool. ", "2.0")], 3):
        assert workspace.not_a_file_name(name, "environment name") == ""


@pytest.mark.parametrize("tool, part", [("foo. bar", "foo_bar"), ("a..b", "a_b"), ("x-_y", "x_y"), ("p__q", "p_q")])
def test_a_made_name_is_one_an_image_can_be_tagged_with(tool, part):
    """A built image is tagged with its environment's name, and a tag holds no two
    separators in a row."""
    image_name = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
    assert _first([(tool, None)], 2) == [part, f"{part}_v2"]
    for tools in ([(tool, None)], [("STAR", "2.7.11b")], [("bwa", None), ("Samtools", "1.21")], [("bioconductor-deseq2", "1.42.0")]):
        assert all(image_name.fullmatch(name) for name in _first(tools, 4)), _first(tools, 4)


@pytest.mark.parametrize("spec", ["samtools>=1.2", "samtools<=1.2", "samtools=>1.2", "samtools=1.2 build 3"])
def test_a_range_of_versions_is_not_a_version_in_a_name(spec):
    assert _first(parse_tools([spec]), 2) == ["samtools", "samtools_v2"]


def test_the_same_tool_asked_for_twice_is_one_part_of_the_name():
    assert _first([("samtools", "1.21"), ("samtools", "1.20")], 2) == ["samtools", "samtools_v2"]


@pytest.mark.parametrize("tools", [[], [("", None)], [("  ", "1.0")], [("...", None)]])
def test_tools_with_no_name_make_no_name(tools):
    assert list(env_names.candidates(tools)) == []


# ── the name a freeze goes under ─────────────────────────────────────────────

def _cache(tmp_path, **named: str) -> EnvCache:
    """A cache holding one record per `request_key=name`."""
    cache = EnvCache(tmp_path / "_env_cache.json")
    for key, name in named.items():
        cache.register(key, env_record(name=name, shipped_binaries=[], tool_identities=[]))
    return cache


SAMTOOLS = [("samtools", "1.21")]


def test_a_name_left_out_is_made_from_the_tools(tmp_path):
    assert env_names.resolve("", SAMTOOLS, "k", _cache(tmp_path)) == ("samtools", None)
    assert env_names.resolve("", [("samtools", "1.21"), ("bwa", None)], "k", _cache(tmp_path)) == ("bwa_samtools", None)


def test_a_made_name_that_is_another_installs_takes_the_version(tmp_path):
    cache = _cache(tmp_path, other="samtools")
    assert env_names.resolve("", SAMTOOLS, "k", cache) == ("samtools_1.21", None)


def test_then_it_is_counted(tmp_path):
    cache = _cache(tmp_path, a="samtools", b="samtools_1.21", c="samtools_1.21_v2")
    assert env_names.resolve("", SAMTOOLS, "k", cache) == ("samtools_1.21_v3", None)


def test_a_tool_with_no_version_and_a_set_of_tools_are_counted(tmp_path):
    cache = _cache(tmp_path, a="samtools", b="bwa_samtools", c="bwa_samtools_v2")
    assert env_names.resolve("", [("samtools", None)], "k", cache) == ("samtools_v2", None)
    assert env_names.resolve("", [("bwa", "0.7.18"), ("samtools", "1.21")], "k", cache) == ("bwa_samtools_v3", None)


def test_a_name_that_differs_only_in_case_is_the_same_name(tmp_path):
    cache = _cache(tmp_path, other="Samtools")
    assert env_names.resolve("", SAMTOOLS, "k", cache) == ("samtools_1.21", None)
    name, refusal = env_names.resolve("SAMTOOLS", SAMTOOLS, "k", cache)
    assert name == "" and refusal["code"] == "freeze.name_taken"


def test_an_install_that_is_frozen_keeps_its_name(tmp_path):
    cache = _cache(tmp_path, k="my_aligner")
    assert env_names.resolve("", SAMTOOLS, "k", cache) == ("my_aligner", None)
    assert env_names.resolve("my_aligner", SAMTOOLS, "k", cache) == ("my_aligner", None)


def test_a_given_name_that_is_free_is_the_name(tmp_path):
    cache = _cache(tmp_path, other="samtools")
    assert env_names.resolve("Variant_Calling.v2", SAMTOOLS, "k", cache) == ("Variant_Calling.v2", None)
    long_name = "the_users_own_long_name_for_this_environment"
    assert len(long_name) > env_names.NAME_LIMIT
    assert env_names.resolve(long_name, SAMTOOLS, "k", cache) == (long_name, None), "the limit is for made names"


def test_a_given_name_that_another_install_holds_is_refused_with_the_name_it_would_get(tmp_path):
    cache = _cache(tmp_path, other="aligners", more="samtools")
    name, refusal = env_names.resolve("aligners", SAMTOOLS, "k", cache, arg="env_name")
    assert name == ""
    assert (refusal["outcome"], refusal["code"], refusal["success"]) == ("refused", "freeze.name_taken", False)
    assert refusal["name"] == "aligners" and refusal["held_by"] == ["other"]
    assert refusal["free_name"] == "samtools_1.21"
    assert "'aligners'" in refusal["error"] and "other" in refusal["error"]
    assert "`env_name`" in refusal["remedy"] and "'samtools_1.21'" in refusal["remedy"]


def test_a_second_name_for_an_install_that_is_frozen_is_refused(tmp_path):
    cache = _cache(tmp_path, k="first")
    name, refusal = env_names.resolve("second", SAMTOOLS, "k", cache)
    assert name == ""
    assert (refusal["outcome"], refusal["code"]) == ("refused", "freeze.frozen_under_another_name")
    assert refusal["name"] == "second" and refusal["frozen_as"] == "first"
    assert "'first'" in refusal["error"] and "'first'" in refusal["remedy"]


def test_a_made_name_over_the_limit_is_refused_for_a_short_one(tmp_path):
    tools = [(tool, None) for tool in ("bcftools", "bwa", "fastqc", "multiqc", "samtools")]
    name, refusal = env_names.resolve("", tools, "k", _cache(tmp_path), arg="env_name")
    assert name == ""
    assert (refusal["outcome"], refusal["code"]) == ("refused", "freeze.name_needed")
    assert refusal["made_name"] == "bcftools_bwa_fastqc_multiqc_samtools" and refusal["limit"] == 25
    assert "36 characters" in refusal["error"] and "`env_name`" in refusal["remedy"]
    assert env_names.resolve("align_and_qc", tools, "k", _cache(tmp_path)) == ("align_and_qc", None)


def test_the_limit_is_twenty_five_characters(tmp_path):
    assert env_names.NAME_LIMIT == 25
    at_the_limit, over = "a" * 25, "a" * 26
    assert env_names.resolve("", [(at_the_limit, None)], "k", _cache(tmp_path)) == (at_the_limit, None)
    assert env_names.resolve("", [(over, None)], "k", _cache(tmp_path))[1]["code"] == "freeze.name_needed"


def test_a_name_made_too_long_by_its_version_is_refused_too(tmp_path):
    cache = _cache(tmp_path, other="bioconductor-deseq2")
    name, refusal = env_names.resolve("", [("bioconductor-deseq2", "1.42.0")], "k", cache)
    assert name == "" and refusal["made_name"] == "bioconductor-deseq2_1.42.0"


def test_tools_with_no_name_and_no_name_given_are_refused(tmp_path):
    name, refusal = env_names.resolve("", [], "k", _cache(tmp_path))
    assert name == "" and refusal["code"] == "freeze.name_needed" and refusal["made_name"] == ""
    assert "names no tool" in refusal["error"]


def test_where_the_key_is_made_from_the_name_the_record_under_it_may_be_another_install(tmp_path):
    """An image built here is tagged with its name, so a second build under the name has
    the first one's key: whether it is the same install is the door's to say."""
    cache = _cache(tmp_path, **{"image:tool:latest": "tool"})
    key = lambda name: f"image:{name}:latest"
    assert env_names.resolve("", [("tool", None)], key, cache, same=lambda record: True) == ("tool", None)
    assert env_names.resolve("", [("tool", None)], key, cache, same=lambda record: False) == ("tool_v2", None)
    name, refusal = env_names.resolve("tool", [("tool", None)], key, cache, same=lambda record: False)
    assert name == "" and refusal["code"] == "freeze.name_taken"
    assert refusal["held_by"] == ["image:tool:latest"] and refusal["free_name"] == "tool_v2"


def test_a_name_two_installs_already_share_is_not_kept(tmp_path):
    """A workspace frozen before the rule can hold two installs under one name."""
    cache = EnvCache(tmp_path / "_env_cache.json")
    cache._save({key: env_record(name="aligners", shipped_binaries=[], tool_identities=[]) for key in ("k", "other")})
    assert env_names.resolve("", SAMTOOLS, "k", cache) == ("samtools", None)
    assert env_names.resolve("aligners", SAMTOOLS, "k", cache)[1]["code"] == "freeze.name_taken"


# ── where the record is written ──────────────────────────────────────────────

FILES = [("env_report", "aligners.ENV.html", lambda: "<html>the second install</html>"),
         ("recipe", "aligners.recipe.yaml", lambda: "name: second\n")]


def _record(name: str, **over) -> dict:
    return env_record(name=name, shipped_binaries=[], tool_identities=[], **over)


def test_the_cache_refuses_a_record_under_a_name_another_install_holds(tmp_path):
    cache = _cache(tmp_path, first="aligners")
    before = cache.path.read_text()
    wrote = []
    with pytest.raises(NameTaken) as refused:
        cache.register("second", _record("aligners"), write=lambda: wrote.append(True))
    assert refused.value.name == "aligners" and refused.value.held_by == ["first"]
    assert wrote == [] and cache.path.read_text() == before


def test_the_cache_refuses_a_name_that_differs_only_in_case(tmp_path):
    cache = _cache(tmp_path, first="aligners")
    with pytest.raises(NameTaken):
        cache.register("second", _record("Aligners"))


def test_an_install_replaces_its_own_record_and_writes_its_files_first(tmp_path):
    cache = _cache(tmp_path, first="aligners")
    seen = []
    cache.register("first", _record("aligners", image="demo:2.0"),
                   write=lambda: seen.append(cache.lookup("first")["image"]))
    assert seen == ["demo:1.0"], "the files are written before the entry"
    assert cache.lookup("first")["image"] == "demo:2.0"


def test_a_record_with_no_name_holds_no_name(tmp_path):
    cache = EnvCache(tmp_path / "_env_cache.json")
    unnamed = _record("x")
    del unnamed["name"]
    cache.register("a", unnamed)
    cache.register("b", dict(unnamed))
    assert set(cache.all()) == {"a", "b"}


def test_a_freeze_that_ends_under_a_taken_name_leaves_the_other_installs_files_as_they_were(tmp_path):
    cache = _cache(tmp_path, first="aligners")
    env_dir = tmp_path / "aligners"
    env_dir.mkdir()
    (env_dir / "aligners.ENV.html").write_text("<html>the first install</html>")
    (env_dir / "aligners.recipe.yaml").write_text("name: first\n")
    with pytest.raises(NameTaken):
        freeze.commit(cache, "second", _record("aligners"), env_dir, FILES)
    assert (env_dir / "aligners.ENV.html").read_text() == "<html>the first install</html>"
    assert (env_dir / "aligners.recipe.yaml").read_text() == "name: first\n"
    assert sorted(p.name for p in env_dir.iterdir()) == ["aligners.ENV.html", "aligners.recipe.yaml"]
    assert set(cache.all()) == {"first"}


# ── the doors ────────────────────────────────────────────────────────────────

def _key(*tools: str) -> str:
    """The request key `freeze(tools=[…])` asks for."""
    return _ms._freeze.request_key([(n, v or "") for n, v in parse_tools(list(tools))], "linux-64", "none",
                                   gated=False, accel_policy=_ms._synth_accelerator_from_request("none", "", None),
                                   licenses=[])


def _files(name: str) -> dict[str, str]:
    """Every file under the environment `name`, with what it holds."""
    folder = workspace.environments_dir() / name
    return {p.name: p.read_text() for p in sorted(folder.iterdir())} if folder.is_dir() else {}


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """The three doors over a real cache on a real file, the machine stood in for: no
    published container, a build that answers at once, the image it made present."""
    cache = EnvCache(tmp_path / "_env_cache.json")
    monkeypatch.setattr(_ms, "_env_cache", cache)
    monkeypatch.setattr(_ms, "_check_disk_failsafe", lambda: None)
    monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
    monkeypatch.setattr(_ms._container_build, "image_present", lambda ref: True)
    monkeypatch.setattr(_ms._biocontainers, "resolve_biocontainer", lambda parsed, **kw: {"found": False})
    monkeypatch.setattr(_ms._docker, "image_digest", lambda image: "")
    monkeypatch.setattr(_ms._docker, "save_archive", lambda image, path: {"success": False})
    monkeypatch.setattr(_ms._locus, "image_arch", lambda image: {"resolved": True, "arch": "amd64"})
    monkeypatch.setattr(_ms._locus, "image_accelerator", lambda image: None)

    class Machine:
        builds: list[dict] = []
        locks: list[dict] = []
        during_build = staticmethod(lambda: None)

    def build(spec, *, name, primary_tools, **kw):
        Machine.builds.append({"name": name, "tools": list(primary_tools)})
        Machine.during_build()
        return {"success": True, "image": f"{name}:built", "image_digest": f"sha256:{name}",
                "longtail_steps": [],
                "verifications": [{"label": tool, "tool": tool, "check": f"{tool} --version", "rc": 0,
                                   "passed": True, "out": f"{tool} 1"} for tool in primary_tools]}

    def lock(env_name, platforms=None, out_path=None):
        Machine.locks.append({"host": env_name, "out_path": out_path})
        return {"success": False}
    monkeypatch.setattr(_ms._env_freeze, "build_env_image", build)
    monkeypatch.setattr(_ms._env_mgr, "generate_lock", lock)
    Machine.cache, Machine.builds, Machine.locks = cache, [], []
    return Machine


def test_a_freeze_with_no_name_is_named_after_its_tool_and_says_so(machine):
    out = freeze_tools.freeze(tools=["samtools=1.20"])
    assert out["success"] and out["name"] == "samtools", out
    assert machine.builds == [{"name": "samtools", "tools": ["samtools"]}]
    assert sorted(_files("samtools")) == [f"samtools{suffix}" for suffix in sorted(workspace.ENV_RECORD_SUFFIXES)]
    assert machine.cache.lookup(_key("samtools=1.20"))["name"] == "samtools"


def test_a_second_version_of_the_tool_gets_its_own_environment_and_the_first_is_untouched(machine):
    freeze_tools.freeze(tools=["samtools=1.20"])
    first = _files("samtools")
    out = freeze_tools.freeze(tools=["samtools=1.21"])
    assert out["success"] and out["name"] == "samtools_1.21", out
    assert _files("samtools") == first
    assert sorted(_files("samtools_1.21")) == [f"samtools_1.21{suffix}" for suffix in sorted(workspace.ENV_RECORD_SUFFIXES)]
    assert {r["name"] for r in machine.cache.all().values()} == {"samtools", "samtools_1.21"}


def test_a_second_set_of_the_same_tools_is_counted(machine):
    assert freeze_tools.freeze(tools=["samtools=1.21", "bwa=0.7.18"])["name"] == "bwa_samtools"
    assert freeze_tools.freeze(tools=["bwa=0.7.17", "samtools=1.20"])["name"] == "bwa_samtools_v2"
    assert freeze_tools.freeze(tools=["bwa=0.7.16", "samtools=1.19"])["name"] == "bwa_samtools_v3"


def test_a_given_name_is_the_name(machine):
    out = freeze_tools.freeze(env_name="aligners", tools=["bwa=0.7.18"])
    assert out["success"] and out["name"] == "aligners" and "aligners.ENV.html" in _files("aligners")
    assert freeze_tools.freeze(tools=["samtools=1.21"], pipeline_name="variant_calling")["name"] == "variant_calling"


def test_a_second_install_under_a_name_in_use_is_refused_before_any_work(machine):
    freeze_tools.freeze(env_name="aligners", tools=["bwa=0.7.18"])
    first, built = _files("aligners"), list(machine.builds)
    out = freeze_tools.freeze(env_name="aligners", tools=["samtools=1.21"])
    assert (out["outcome"], out["code"], out["success"]) == ("refused", "freeze.name_taken", False), out
    assert out["held_by"] == [_key("bwa=0.7.18")] and out["free_name"] == "samtools"
    assert "`env_name`" in out["remedy"]
    assert machine.builds == built, "nothing is built for a name that is taken"
    assert _files("aligners") == first and set(machine.cache.all()) == {_key("bwa=0.7.18")}


def test_the_refusal_names_the_argument_the_name_came_in(machine):
    freeze_tools.freeze(env_name="aligners", tools=["bwa=0.7.18"])
    out = freeze_tools.freeze(tools=["samtools=1.21"], pipeline_name="aligners")
    assert out["code"] == "freeze.name_taken" and "`pipeline_name`" in out["remedy"]


def test_a_request_that_is_frozen_is_served_under_its_name_when_none_is_given(machine):
    freeze_tools.freeze(env_name="my_aligner", tools=["bwa=0.7.18"])
    out = freeze_tools.freeze(tools=["bwa=0.7.18"])
    assert out["cache_hit"] is True and out["name"] == "my_aligner" and "other_name" not in out, out
    assert len(machine.builds) == 1


def test_evidence_brought_under_another_name_does_not_freeze_the_request_again(machine):
    """Evidence for a tool a record only probed freezes the request again. Under another
    name that would move the record to the new name and leave the old name's files."""
    freeze_tools.freeze(tools=["samtools=1.21"])
    first = _files("samtools")
    out = freeze_tools.freeze(env_name="smoke", tools=["samtools=1.21"],
                              evidence={"samtools": "samtools sort /in.bam -o /out.bam"})
    assert (out["outcome"], out["code"]) == ("degraded", "freeze.cache_hit_other_name"), out
    assert out["name"] == "samtools" and out["other_name"]["asked"] == "smoke"
    assert out["evidence_not_run"]["samtools"]["given"] == "samtools sort /in.bam -o /out.bam"
    assert len(machine.builds) == 1 and _files("samtools") == first and _files("smoke") == {}


def test_evidence_brought_with_no_name_freezes_the_request_again_under_its_own(machine):
    freeze_tools.freeze(env_name="my_samtools", tools=["samtools=1.21"])
    out = freeze_tools.freeze(tools=["samtools=1.21"], evidence={"samtools": "samtools sort /in.bam -o /out.bam"})
    assert out["cache_hit"] is False and out["name"] == "my_samtools", out
    assert [b["name"] for b in machine.builds] == ["my_samtools", "my_samtools"]
    assert set(machine.cache.all()) == {_key("samtools=1.21")}


def test_a_record_whose_image_is_gone_is_frozen_again_under_its_name_and_no_other(machine, monkeypatch):
    freeze_tools.freeze(env_name="my_samtools", tools=["samtools=1.21"])
    monkeypatch.setattr(_ms._container_build, "image_present", lambda ref: False)
    out = freeze_tools.freeze(env_name="renamed", tools=["samtools=1.21"])
    assert (out["outcome"], out["code"]) == ("refused", "freeze.frozen_under_another_name"), out
    assert out["frozen_as"] == "my_samtools" and len(machine.builds) == 1
    again = freeze_tools.freeze(tools=["samtools=1.21"])
    assert again["cache_hit"] is False and again["name"] == "my_samtools"
    assert _files("renamed") == {}


def test_a_name_too_long_to_make_is_asked_for_before_any_work(machine):
    tools = ["bcftools=1.21", "bwa=0.7.18", "fastqc=0.12.1", "multiqc=1.25", "samtools=1.21"]
    out = freeze_tools.freeze(tools=tools)
    assert (out["outcome"], out["code"]) == ("refused", "freeze.name_needed"), out
    assert out["made_name"] == "bcftools_bwa_fastqc_multiqc_samtools" and machine.builds == []
    assert freeze_tools.freeze(env_name="align_and_qc", tools=tools)["name"] == "align_and_qc"


def test_a_name_that_cannot_be_a_file_name_is_still_refused(machine):
    out = freeze_tools.freeze(env_name="a/b", tools=["samtools=1.21"])
    assert out["code"] == "freeze.name_not_a_file_name" and machine.builds == []


def test_a_freeze_with_no_name_goes_on_to_the_machine_checks(monkeypatch):
    monkeypatch.setattr(freeze_tools._ms, "_check_disk_failsafe", lambda: {"outcome": "refused", "code": "disk.full"})
    assert freeze_tools._named_build_preflight({"tools": ["samtools=1.21"]})["code"] == "disk.full"
    assert freeze_tools.freeze(tools=["samtools=1.21"])["code"] == "disk.full"


def test_a_name_taken_while_the_freeze_ran_is_refused_at_the_end_and_what_it_wrote_is_removed(machine, monkeypatch):
    """Two freezes started together can both find a name free. The one that ends second
    is refused where its record would be written; the archive it saved under the name is
    not the other install's, so it goes."""
    archive = workspace.environments_dir() / "samtools" / "samtools.tar"

    def save(image, path):
        Path(path).write_text("the second freeze's image")
        return {"success": True, "tarball": str(path)}
    monkeypatch.setattr(_ms._docker, "save_archive", save)

    def the_other_freeze_ends():
        folder = workspace.env_dir("samtools")
        (folder / "samtools.ENV.html").write_text("<html>the first freeze</html>")
        machine.cache.register("the other request", _record("samtools"))
    machine.during_build = staticmethod(the_other_freeze_ends)

    out = freeze_tools.freeze(tools=["samtools=1.21"])
    assert (out["outcome"], out["code"], out["success"]) == ("refused", "freeze.name_taken", False), out
    assert out["name"] == "samtools" and out["held_by"] == ["the other request"]
    assert _files("samtools") == {"samtools.ENV.html": "<html>the first freeze</html>"} and not archive.exists()
    assert set(machine.cache.all()) == {"the other request"}


# ── a draft's host environment is not the frozen environment's name ──────────

def test_the_lock_is_read_from_the_drafts_host_environment_and_kept_under_the_frozen_name(machine, monkeypatch):
    draft = {"conda_env": "bioinf_host", "install_steps": [
        {"tool": "conda", "subcommand": "install", "command": "conda install samtools=1.21", "returncode": 0,
         "installed_packages": [{"name": "samtools", "version": "1.21", "channel": "bioconda"}]}]}
    monkeypatch.setattr(_ms._pipeline_state, "get_draft", lambda pid: draft)
    monkeypatch.setattr(_ms._pipeline_state, "set_frozen_pointer", lambda pid, key: None)
    out = freeze_tools.freeze(tools=["samtools=1.21"], pipeline_id="an_install")
    assert out["success"] and out["name"] == "samtools", out
    assert machine.locks == [{"host": "bioinf_host",
                              "out_path": str(workspace.environments_dir() / "samtools" / "samtools.conda-lock.yml")}]
    assert not (workspace.environments_dir() / "bioinf_host").exists()


def test_a_freeze_with_no_draft_and_no_name_has_no_host_environment_to_lock(machine):
    assert freeze_tools.freeze(tools=["samtools=1.21"])["success"]
    assert machine.locks == []


def test_a_freeze_with_no_draft_reads_the_lock_from_the_environment_it_names(machine):
    freeze_tools.freeze(env_name="samtools_host", tools=["samtools=1.21"])
    assert [lock["host"] for lock in machine.locks] == ["samtools_host"]


# ── an image frozen as it is ─────────────────────────────────────────────────

TALOS = [{"name": "talos", "evidence": "python -m talos --help"}]


@pytest.fixture
def images(machine, monkeypatch):
    mock_docker(monkeypatch)
    return machine


def _image_key(image: str) -> str:
    return freeze.image_request_key(image, "linux/amd64")


def test_an_image_frozen_with_no_name_is_named_after_its_tool_and_says_so(images):
    out = freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=TALOS)
    assert out["outcome"] == "proven" and out["name"] == "talos", out
    assert "talos.ENV.html" in _files("talos")
    assert images.cache.lookup(_image_key("ghcr.io/org/talos@sha256:abc"))["name"] == "talos"


def test_a_second_image_of_the_tool_takes_the_version_asked_for_or_is_counted(images):
    freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=TALOS)
    out = freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:def", tools=TALOS, version="11.0.0")
    assert out["name"] == "talos_11.0.0", out
    assert freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:123", tools=TALOS)["name"] == "talos_v2"


def test_an_image_of_two_tools_is_named_after_both(images):
    tools = [{"name": "samtools", "evidence": "samtools --version"}, {"name": "bcftools", "evidence": "bcftools --version"}]
    assert freeze_tools.freeze_from_image(image="quay.io/x/both:1", tools=tools, version="1.21")["name"] == "bcftools_samtools"


def test_an_image_frozen_again_under_a_second_name_is_refused_and_keeps_its_record(images):
    image = "ghcr.io/org/talos@sha256:abc"
    freeze_tools.freeze_from_image(image=image, tools=TALOS, name="first")
    files = _files("first")
    out = freeze_tools.freeze_from_image(image=image, tools=TALOS, name="second")
    assert (out["outcome"], out["code"]) == ("refused", "freeze.frozen_under_another_name"), out
    assert out["frozen_as"] == "first"
    assert images.cache.lookup(_image_key(image))["name"] == "first" and _files("first") == files and _files("second") == {}


def test_an_image_frozen_again_with_no_name_replaces_its_own_record(images):
    image = "ghcr.io/org/talos@sha256:abc"
    freeze_tools.freeze_from_image(image=image, tools=TALOS, name="first")
    out = freeze_tools.freeze_from_image(image=image, tools=TALOS)
    assert out["outcome"] == "proven" and out["name"] == "first"
    assert list(images.cache.all()) == [_image_key(image)]


def test_an_image_under_a_name_another_install_holds_is_refused(images):
    freeze_tools.freeze(env_name="talos", tools=["samtools=1.21"])
    out = freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=TALOS, name="talos")
    assert out["code"] == "freeze.name_taken" and out["held_by"] == [_key("samtools=1.21")], out
    assert out["free_name"] == "talos_v2" and "`name`" in out["remedy"]
    assert freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=TALOS)["name"] == "talos_v2"


def test_an_image_with_no_tools_and_no_name_is_asked_for_what_it_is_for(images):
    out = freeze_tools.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=[])
    assert out["code"] == "freeze.name_needed" and "`tools`" in out["remedy"]


def test_an_image_whose_name_is_taken_while_it_is_frozen_is_refused_at_the_end(images, tmp_path):
    cache = _cache(tmp_path / "other", first="talos")
    out = F.freeze_from_image(image="ghcr.io/org/talos@sha256:abc", tools=TALOS, name="talos",
                              env_cache=cache, env_dir=tmp_path / "talos")
    assert (out["outcome"], out["code"]) == ("refused", "freeze.name_taken"), out
    assert out["held_by"] == ["first"] and list((tmp_path / "talos").iterdir()) == []


# ── an image built from the authors' recipe ──────────────────────────────────

def _repo(monkeypatch) -> list[list[str]]:
    """`git clone` leaves a checkout with one Dockerfile and `docker buildx build` passes.
    Returns every shell call."""
    calls: list[list[str]] = []

    def fake_sh(argv, timeout=300, **kw):
        calls.append(list(argv))
        if argv[:2] == ["git", "clone"]:
            (Path(argv[-1]) / "Dockerfile").write_text("FROM debian:12\nRUN true\n")
            return {"rc": 0, "out": "", "err": ""}
        if argv[:2] == ["git", "-C"] and "rev-parse" in argv:
            return {"rc": 0, "out": "c" * 40 + "\n", "err": ""}
        if argv[:3] == ["docker", "buildx", "build"]:
            return {"rc": 0, "out": "", "err": ""}
        return {"rc": 1, "out": "", "err": "not mocked"}
    monkeypatch.setattr(F, "_sh", fake_sh)
    return calls


def _tags(calls: list[list[str]]) -> list[str]:
    return [call[call.index("-t") + 1] for call in calls if call[:3] == ["docker", "buildx", "build"]]


TOOL = [{"name": "tool", "evidence": "tool --help"}]


def test_a_build_with_no_name_is_named_after_its_tool_and_tagged_with_that_name(images, monkeypatch):
    calls = _repo(monkeypatch)
    out = freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v1", tools=TOOL)
    assert out["outcome"] == "proven" and out["name"] == "tool", out
    assert _tags(calls) == ["tool:latest"] and out["request_key"] == _image_key("tool:latest")
    assert "tool.ENV.html" in _files("tool")


def test_the_same_repository_at_the_same_ref_replaces_its_own_record(images, monkeypatch):
    calls = _repo(monkeypatch)
    for repo in ("org/tool", "https://github.com/org/tool", "org/tool"):   # one repository, typed two ways
        out = freeze_tools.build_env_from_authors_recipe(repo=repo, ref="v1", tools=TOOL)
        assert out["outcome"] == "proven" and out["name"] == "tool", out
    assert _tags(calls) == ["tool:latest"] * 3 and list(images.cache.all()) == [_image_key("tool:latest")]


@pytest.mark.parametrize("other", [{"repo": "fork/tool", "ref": "v1"}, {"repo": "org/tool", "ref": "v2"}],
                         ids=["another-repository", "another-ref"])
def test_another_build_of_the_tool_is_another_environment(images, monkeypatch, other):
    calls = _repo(monkeypatch)
    freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v1", tools=TOOL)
    first = _files("tool")
    out = freeze_tools.build_env_from_authors_recipe(tools=TOOL, **other)
    assert out["outcome"] == "proven" and out["name"] == "tool_v2", out
    assert _tags(calls) == ["tool:latest", "tool_v2:latest"] and _files("tool") == first
    assert images.cache.lookup(_image_key("tool:latest"))["dockerfile_source"]["tag"] == "v1"


def test_another_build_asked_for_at_a_version_takes_the_version(images, monkeypatch):
    calls = _repo(monkeypatch)
    freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v1", tools=TOOL)
    out = freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v2", tools=TOOL, version="2.0")
    assert out["name"] == "tool_2.0" and _tags(calls)[-1] == "tool_2.0:2.0", out


def test_another_build_under_the_first_ones_name_is_refused_before_anything_is_cloned(images, monkeypatch):
    calls = _repo(monkeypatch)
    freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v1", tools=TOOL, name="tool")
    before = list(calls)
    out = freeze_tools.build_env_from_authors_recipe(repo="org/tool", ref="v2", tools=TOOL, name="tool")
    assert (out["outcome"], out["code"]) == ("refused", "freeze.name_taken"), out
    assert out["held_by"] == [_image_key("tool:latest")] and out["free_name"] == "tool_v2"
    assert calls == before, "no clone and no build for a name that is taken"
    assert images.cache.lookup(_image_key("tool:latest"))["dockerfile_source"]["tag"] == "v1"


# ── the calls the resolver suggests ──────────────────────────────────────────

def test_the_calls_the_resolver_suggests_leave_the_name_to_the_server():
    from agent.skills import resolver as R
    calls = [R._install_call("author_image", "apollo", "", {"ref": "gmod/apollo", "tags": ["2.6.3"]}, ""),
             R._install_call("authors_recipe", "apollo", "", {"repo": "gmod/apollo", "recipe": {"path": "Dockerfile"}}, ""),
             R.pullable_image({"author_image": {"available": True, "ref": "gmod/apollo"}}, "apollo")["adopt_call"]]
    for call in calls:
        assert 'tools=[{"name": "apollo"' in call and "name=" not in call, call
