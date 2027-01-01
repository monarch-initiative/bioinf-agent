"""A freeze of a request that is already frozen answers with what its record holds.

The request key names the tools, the platform and the policy: not the environment's name
and not the evidence. So a hit used to answer `proven` whatever name and evidence the call
brought, and whatever tag the record had earned when it was frozen. These tests hold a
hit to the record: its own name, the checks it ran, the tag its own contract earns, and
a second freeze when the call brings evidence the record never had.
"""
from __future__ import annotations

import pytest

from agent import mcp_server as _ms
from agent.mcp_tools import freeze_tools
from agent.skills.freeze import EnvCache
from env_records import env_record


class FrozenAgain(Exception):
    """Raised where a first freeze starts its work: the call was not served from the cache."""


def _row(check: str = "samtools --version", **over) -> dict:
    row = {"label": "samtools", "tool": "samtools", "check": check, "rc": 0, "passed": True,
           "out": "samtools 1.21", "control": "discriminating",
           "control_note": "fails in a control image without the tool (rc=127)"}
    row.update(over)
    return row


def _record(name: str = "samtools", rows: list[dict] | None = None, **over) -> dict:
    """A record with every clause of its contract observed, as a freeze with evidence leaves it."""
    return env_record(name=name, platform="linux-64", image_arch="amd64", requested_tools=["samtools"],
                      verifications=[_row()] if rows is None else rows,
                      shipped_binaries=[], tool_identities=[], **over)


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    """A real EnvCache on a real file, its image reported present, and the first step of a
    fresh freeze replaced by a marker. Returns `put(record)`, which registers the record
    under the key `freeze(tools=["samtools=1.21"])` asks for."""
    cache = EnvCache(tmp_path / "_env_cache.json")
    monkeypatch.setattr(_ms, "_env_cache", cache)
    monkeypatch.setattr(_ms, "_check_disk_failsafe", lambda: None)
    monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
    monkeypatch.setattr(_ms._container_build, "image_present", lambda ref: True)

    def again(parsed):
        raise FrozenAgain(parsed)
    monkeypatch.setattr(_ms._biocontainers, "resolve_biocontainer", again)
    key = _ms._freeze.request_key([("samtools", "1.21")], "linux-64", "none", gated=False,
                                  accel_policy=_ms._synth_accelerator_from_request("none", "", None),
                                  licenses=[])

    def put(record: dict) -> str:
        cache.register(key, record)
        return key
    return put


def _freeze(**kw) -> dict:
    return freeze_tools.freeze(**{"env_name": "samtools", "tools": ["samtools=1.21"], **kw})


def test_the_same_request_under_the_same_name_is_served(frozen):
    key = frozen(_record())
    out = _freeze()
    assert (out["outcome"], out["code"]) == ("proven", "freeze.cache_hit"), out
    assert out["cache_hit"] is True and out["request_key"] == key
    assert out["contract_coverage"]["fully_observed"] is True
    assert "other_name" not in out and "evidence_not_run" not in out


def test_a_record_frozen_under_another_name_says_its_name(frozen):
    frozen(_record(name="smoke_samtools"))
    out = _freeze()
    assert (out["outcome"], out["code"]) == ("degraded", "freeze.cache_hit_other_name"), out
    assert out["name"] == "smoke_samtools"
    assert out["other_name"]["asked"] == "samtools" and out["other_name"]["frozen_as"] == "smoke_samtools"
    assert "'smoke_samtools'" in out["other_name"]["note"]


def test_the_name_asked_for_is_pipeline_name_when_one_is_given(frozen):
    frozen(_record(name="aligners"))
    assert _freeze(pipeline_name="aligners")["code"] == "freeze.cache_hit"
    assert _freeze(pipeline_name="other")["other_name"]["asked"] == "other"


def test_a_record_with_no_name_is_served_without_a_word_about_names(frozen):
    record = _record()
    del record["name"]
    frozen(record)
    assert _freeze()["code"] == "freeze.cache_hit"


def test_a_record_frozen_degraded_is_served_degraded(frozen):
    """The default probe is never run against an image without the tool, so the clause
    that asks whether the evidence discriminates has nothing to read."""
    frozen(_record(rows=[_row(check="test -d /usr/local/conda-meta && ls /usr/local/conda-meta/samtools-*.json",
                              control=None, control_note=None)]))
    out = _freeze()
    assert (out["outcome"], out["code"]) == ("degraded", "freeze.cache_hit_unobserved"), out
    assert out["contract_coverage"]["fully_observed"] is False
    assert "VALIDATED_IN_IMAGE.discriminates" in out["coverage_advisory"]


@pytest.mark.parametrize("control", [None, "unchecked", "not_applicable"])
def test_evidence_for_a_tool_the_record_only_probed_freezes_again(frozen, control):
    """The remedy a degraded freeze names is to freeze again with evidence. That call must
    reach the work, not the record it is meant to replace."""
    frozen(_record(rows=[_row(control=control)]))
    with pytest.raises(FrozenAgain):
        _freeze(evidence={"samtools": "samtools sort /in.bam -o /out.bam"})


def test_evidence_for_a_tool_the_record_has_no_check_for_freezes_again(frozen):
    frozen(_record())
    with pytest.raises(FrozenAgain):
        _freeze(evidence={"samtools": "samtools --version", "bcftools": "bcftools --version"})


def test_the_same_evidence_again_is_served(frozen):
    frozen(_record())
    out = _freeze(evidence={"samtools": "samtools --version"})
    assert out["code"] == "freeze.cache_hit" and "evidence_not_run" not in out


def test_other_evidence_for_a_tool_the_record_already_proved_is_served_and_says_it_did_not_run(frozen):
    frozen(_record())
    out = _freeze(evidence={"samtools": "samtools sort /in.bam -o /out.bam"})
    assert (out["outcome"], out["code"]) == ("proven", "freeze.cache_hit"), out
    assert out["evidence_not_run"] == {"samtools": {"given": "samtools sort /in.bam -o /out.bam",
                                                    "record_ran": "samtools --version"}}


def test_an_empty_evidence_entry_asks_nothing(frozen):
    frozen(_record(rows=[_row(control=None)]))
    out = _freeze(evidence={"samtools": ""})
    assert out["code"] == "freeze.cache_hit_unobserved" and "evidence_not_run" not in out
