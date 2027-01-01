"""What a package search answers when a registry has the package but not the version asked
for, and when a registry does not answer at all.

A version that was never released is not the latest one, and a registry that could not be
asked has not said the package is missing. Both registries and the `conda search` fallback
are replaced here; nothing leaves the machine.
"""
import json
from types import SimpleNamespace

import pytest
import requests

from agent.skills import package_search
from agent.skills.package_search import PackageSearch, _version_asked_for


class _Resp:
    def __init__(self, status: int = 200, payload: dict | None = None):
        self.status_code = status
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


def _conda(versions: list[str]) -> _Resp:
    return _Resp(payload={
        "name": "samtools", "summary": "Tools for alignments in the SAM format",
        "versions": versions,
        "files": [{"version": v, "attrs": {"subdir": "linux-64"}} for v in versions]})


def _pypi(latest: str, releases: list[str]) -> _Resp:
    return _Resp(payload={"info": {"name": "samtools", "version": latest, "summary": ""},
                          "releases": {v: [] for v in releases}})


@pytest.fixture
def ask(monkeypatch):
    """Search with the registries replaced: `answers` maps a conda channel, or `pypi`, to its
    response or to the error asking it raises; a registry left out answers 404."""
    def _ask(answers: dict, version: str = "latest", package: str = "samtools") -> dict:
        def fake_get(url, timeout=None):
            registry = "pypi" if url.startswith("https://pypi.org/") else url.split("/package/")[1].split("/")[0]
            answer = answers.get(registry, _Resp(404))
            if isinstance(answer, Exception):
                raise answer
            return answer

        def conda_search_finds_nothing(argv, **kw):
            return SimpleNamespace(stdout=json.dumps({"exception_name": "PackagesNotFoundError"}), returncode=1)

        monkeypatch.setattr(package_search.requests, "get", fake_get)
        monkeypatch.setattr(package_search.subprocess, "run", conda_search_finds_nothing)
        return PackageSearch({}).search(package, version)
    return _ask


# ── which release a pin names ────────────────────────────────────────────────

@pytest.mark.parametrize("released, requested, named", [
    (["1.21", "1.20", "1.2"], "1.2", "1.2"),          # the version itself
    (["1.21", "1.2.3", "1.2.1"], "1.2", "1.2.3"),     # the newest release under it
    (["1.21", "1.20"], "1.2", ""),                    # 1.21 is not a 1.2
    (["1.21", "1.20"], "9.9", ""),
    ([], "1.21", ""),
])
def test_a_pin_names_that_version_or_a_release_under_it(released, requested, named):
    assert _version_asked_for(released, requested) == named


# ── a version the registry does not have ─────────────────────────────────────

def test_a_version_that_was_never_released_is_not_answered_with_the_latest(ask):
    r = ask({"bioconda": _conda(["1.19", "1.21", "1.20"])}, version="9.9")
    assert (r["outcome"], r["code"], r["found"]) == ("refused", "package_search.version_not_found", False)
    assert r["other_versions"] == [{"registry": "bioconda", "versions": ["1.21", "1.20", "1.19"]}]
    assert "has no version 9.9" in r["error"] and "bioconda has 1.21, 1.20, 1.19" in r["error"]
    assert "version" not in r and "conda_spec" not in r


def test_a_short_pin_is_not_matched_by_a_longer_number(ask):
    r = ask({"bioconda": _conda(["1.21", "1.20"])}, version="1.2")
    assert r["code"] == "package_search.version_not_found" and r["found"] is False


def test_a_version_the_registry_has_is_found_at_that_version(ask):
    r = ask({"bioconda": _conda(["1.21", "1.20", "1.19"])}, version="1.20")
    assert (r["found"], r["channel"], r["version"], r["conda_spec"]) == (True, "bioconda", "1.20", "samtools=1.20")
    assert "other_versions" not in r and "unreachable" not in r and "outcome" not in r


def test_latest_is_the_newest_release(ask):
    r = ask({"bioconda": _conda(["1.19", "1.21", "1.20"])})
    assert (r["found"], r["version"]) == (True, "1.21")


def test_pypi_does_not_answer_an_unknown_version_with_its_latest(ask):
    r = ask({"pypi": _pypi("1.85", ["1.79", "1.85", "1.9"])}, version="2.0")
    assert (r["outcome"], r["code"], r["found"]) == ("refused", "package_search.version_not_found", False)
    assert r["other_versions"] == [{"registry": "pypi", "versions": ["1.85", "1.79", "1.9"]}]


def test_pypi_finds_the_release_a_pin_names(ask):
    r = ask({"pypi": _pypi("1.85", ["1.79", "1.85", "1.8.1"])}, version="1.8")
    assert (r["found"], r["channel"], r["version"]) == (True, "pypi", "1.8.1")
    assert r["install_command"] == "pip install samtools==1.8.1"


def test_a_find_says_what_an_earlier_registry_has_under_the_same_name(ask):
    """The same name on PyPI may be another project: the answer keeps what bioconda holds."""
    r = ask({"bioconda": _conda(["1.21", "1.20"]), "pypi": _pypi("0.3", ["0.3"])}, version="0.3")
    assert (r["found"], r["channel"], r["version"]) == (True, "pypi", "0.3")
    assert r["other_versions"] == [{"registry": "bioconda", "versions": ["1.21", "1.20"]}]


def test_a_package_no_registry_has_is_not_found(ask):
    r = ask({}, version="1.0", package="no-such-tool")
    assert (r["outcome"], r["code"], r["found"]) == ("refused", "package_search.not_found", False)
    assert "other_versions" not in r and "unreachable" not in r


# ── a registry that does not answer ──────────────────────────────────────────

def test_a_registry_that_cannot_be_reached_is_not_a_missing_package(ask):
    r = ask({"bioconda": requests.ConnectionError("Name or service not known")})
    assert (r["outcome"], r["code"], r["found"]) == ("broke", "package_search.registry_unreachable", False)
    assert r["unreachable"] == [{"registry": "bioconda", "error": "Name or service not known"}]
    assert "bioconda did not answer" in r["error"] and "says nothing about whether the package exists" in r["error"]


@pytest.mark.parametrize("answer, said", [
    (_Resp(503), "HTTP 503"),
    (_Resp(429), "HTTP 429"),
    (_Resp(200, payload=None), "non-JSON"),
    (requests.Timeout("timed out"), "timed out"),
])
@pytest.mark.parametrize("registry", ["conda-forge", "pypi"])
def test_an_error_answer_is_no_answer(ask, registry, answer, said):
    r = ask({registry: answer})
    assert (r["outcome"], r["code"]) == ("broke", "package_search.registry_unreachable")
    assert [u["registry"] for u in r["unreachable"]] == [registry] and said in r["unreachable"][0]["error"]


def test_a_find_says_which_registry_was_not_asked(ask):
    r = ask({"bioconda": requests.ConnectionError("reset"), "conda-forge": _conda(["1.21"])})
    assert (r["found"], r["channel"], r["version"]) == (True, "conda-forge", "1.21")
    assert r["unreachable"] == [{"registry": "bioconda", "error": "reset"}]


def test_an_unreachable_registry_outranks_a_missing_version(ask):
    """bioconda has other versions and conda-forge did not answer: the version may be there."""
    r = ask({"bioconda": _conda(["1.21"]), "conda-forge": _Resp(503)}, version="1.9")
    assert (r["outcome"], r["code"]) == ("broke", "package_search.registry_unreachable")
    assert r["other_versions"] == [{"registry": "bioconda", "versions": ["1.21"]}]
    assert "at version 1.9" in r["error"]
