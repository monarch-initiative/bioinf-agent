"""A Python package is checked under the name of the module it installs.

biopython installs `Bio`, scikit-learn `sklearn`, pyyaml `yaml`. The pip install's own
check imported the package's name, fell back to `pip show`, and recorded "(import
succeeded)" either way; a functional check was run behind that same import, so it could
not pass for such a package; and a check that did import the real module was refused in
the image for never naming the package.

The install now runs the two halves of its check apart and says which one passed, runs
a functional check behind the import only when that import works, and the names a
package answers to in an image (read off the image, `container_build.package_commands_sh`)
include the modules it installs.
"""
from __future__ import annotations

import subprocess
import sys

import pytest

import agent.mcp_server as ms
from agent.mcp_tools import env_tools
from agent.skills import container_build as CB
from agent.skills import env_honesty as H

BIO_CHECK = "python -c 'from Bio.Seq import Seq; assert str(Seq(\"ATGC\").reverse_complement()) == \"GCAT\"'"


# ── the modules a distribution installs, read where it is installed ──────────

def _dist(site, name, version, *, top_level=None, files=()):
    info = site / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    if top_level is not None:
        (info / "top_level.txt").write_text(top_level)
    (info / "RECORD").write_text("".join(f"{f},,\n" for f in (*files, f"{info.name}/METADATA", f"{info.name}/RECORD")))


def _modules(site, name) -> list[str]:
    done = subprocess.run([sys.executable, "-c", CB._MODULES_PY, name], capture_output=True, text=True,
                          env={"PYTHONPATH": str(site), "PATH": ""})
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


def test_the_modules_are_what_the_distribution_lists(tmp_path):
    _dist(tmp_path, "biopython", "1.85", top_level="Bio\nBioSQL\n_hidden\n")
    assert _modules(tmp_path, "biopython") == ["Bio", "BioSQL"]


def test_with_no_list_they_are_read_off_the_files_it_installed(tmp_path):
    _dist(tmp_path, "scikit_learn", "1.7.2", files=(
        "sklearn/__init__.py", "sklearn/linear_model/_base.py",
        "scikit_learn.libs/libgomp-a34b3233.so.1.0.0",        # shared libraries, not a module
        "single.py", "fast.cpython-312-x86_64-linux-gnu.so",  # one-file modules
        "_private.py", "__pycache__/single.cpython-312.pyc",
        "../../bin/sk-tool", "LICENSE"))
    assert _modules(tmp_path, "scikit_learn") == ["fast", "single", "sklearn"]
    # the name as the user typed it finds the same distribution
    assert _modules(tmp_path, "scikit-learn") == ["fast", "single", "sklearn"]


def test_a_name_that_is_no_distribution_prints_nothing(tmp_path):
    assert _modules(tmp_path, "not-a-package") == []


def test_the_probe_reads_the_commands_and_the_modules():
    sh = CB.package_commands_sh("biopython")
    assert "/opt/conda/conda-meta/biopython-*.json" in sh
    assert "command -v python || command -v python3" in sh and "importlib.metadata" in sh
    assert sh.rstrip().endswith("| sort -u; exit 0")
    assert CB.parse_command_names("Bio\nBioSQL\n\nnot a name!\n") == ["Bio", "BioSQL"]


# ── a check that imports the module names the package ────────────────────────

def test_a_check_on_the_module_is_refused_without_the_packages_modules():
    assert "never references the tool token" in H.evidence_shape_violation(BIO_CHECK, "biopython")


def test_a_check_on_the_module_names_the_package_once_its_modules_are_known():
    assert H.evidence_shape_violation(BIO_CHECK, "biopython", ["Bio", "BioSQL"]) is None
    assert H.evidence_kind(BIO_CHECK, "biopython", ["Bio", "BioSQL"]) == H.EVIDENCE_RAN
    # a module of another package still does not name this one
    assert H.evidence_shape_violation(BIO_CHECK, "pyyaml", ["yaml"]) is not None


# ── the pip install's own check ──────────────────────────────────────────────

def _install(monkeypatch, *, imports: bool, listed: bool = True, check_passes: bool = True, **kw):
    (ms._env_mgr.envs_dir / "e").mkdir(parents=True, exist_ok=True)
    ran = []

    def run_in_env(env_name, command, timeout=0):
        ran.append(command)
        if command.startswith("pip install"):
            ok = True
        elif command.startswith("pip show"):
            ok = listed
        elif command.startswith("python -c 'import ") and command.endswith("'") and ";" not in command:
            ok = imports
        else:
            ok = check_passes
        return {"returncode": 0 if ok else 1, "stdout": "", "command": command,
                "stderr": "" if ok else "Traceback: AssertionError"}
    monkeypatch.setattr(ms._env_mgr, "run_in_env", run_in_env)
    return env_tools.install_pip_package(env_name="e", pipeline_id="", **kw), ran


def test_a_package_that_imports_under_its_name_says_so(monkeypatch):
    r, ran = _install(monkeypatch, imports=True, name="requests",
                      functional_check="assert requests.codes.ok == 200")
    assert (r["outcome"], r["verify_output"]) == ("proven", "(import succeeded)")
    assert r["functional_command"] == "python -c 'import requests; assert requests.codes.ok == 200'"
    assert not any(c.startswith("pip show") for c in ran), "the import answered; pip was not asked"


def test_a_package_whose_module_has_another_name_is_recorded_as_listed_not_imported(monkeypatch):
    r, _ = _install(monkeypatch, imports=False, name="biopython")
    assert r["outcome"] == "proven"
    assert "import succeeded" not in r["verify_output"]
    assert "pip lists biopython" in r["verify_output"] and "`import biopython` did not import it" in r["verify_output"]
    # what the image replays is the whole check, as before
    assert r["verify_command"] == "python -c 'import biopython' || pip show biopython > /dev/null"


def test_its_functional_check_runs_as_written(monkeypatch):
    check = 'from Bio.Seq import Seq; assert str(Seq("ATGC").reverse_complement()) == "GCAT"'
    r, ran = _install(monkeypatch, imports=False, name="biopython", functional_check=check)
    assert r["outcome"] == "proven", r
    assert r["functional_command"] == ran[-1]
    assert "import biopython" not in r["functional_command"]
    assert r["functional_command"].startswith("python -c ") and "from Bio.Seq import Seq" in r["functional_command"]


def test_a_functional_check_that_fails_says_what_is_true_of_the_package(monkeypatch):
    r, _ = _install(monkeypatch, imports=False, check_passes=False, name="biopython",
                    functional_check="from Bio.Seq import Seq; assert False")
    assert (r["outcome"], r["code"]) == ("broke", "env_manager.pip_install_failed")
    assert r["functional_check_failed"] is True
    assert "imports but did not run" not in r["stderr"]
    assert "biopython is installed and the check did not pass" in r["stderr"]
    assert "must import what it uses" in r["stderr"]

    r, _ = _install(monkeypatch, imports=True, check_passes=False, name="requests",
                    functional_check="assert False")
    assert "requests imports but did not run" in r["stderr"]


def test_a_package_that_is_neither_imported_nor_listed_fails_the_install(monkeypatch):
    r, _ = _install(monkeypatch, imports=False, listed=False, name="biopython")
    assert (r["outcome"], r["code"]) == ("broke", "env_manager.pip_install_failed")
    assert "cannot import biopython and pip show biopython did not find it" in r["stderr"]
