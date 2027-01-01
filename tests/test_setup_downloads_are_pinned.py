"""What setup downloads is pinned: one Miniforge release, whose installer is run only when
its sha256 is the one pinned for the platform, and one Nextflow version.

`scripts/setup.sh` is run for real, in a copy of the scripts folder, against stand-ins for
`curl`, `uname` and conda. Nothing is downloaded and nothing is installed.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = (ROOT / "scripts" / "setup.sh").read_text()
MINIFORGE_VERSION = re.search(r'^MINIFORGE_VERSION="([^"]+)"$', SETUP, re.M).group(1)
NEXTFLOW_VERSION = re.search(r'^NEXTFLOW_VERSION="([^"]+)"$', SETUP, re.M).group(1)

#: (what `uname` prints, what `uname -m` prints) -> the release's name for that platform
PLATFORMS = {("Darwin", "arm64"): "MacOSX-arm64", ("Darwin", "x86_64"): "MacOSX-x86_64",
             ("Linux", "x86_64"): "Linux-x86_64", ("Linux", "aarch64"): "Linux-aarch64"}


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _run_setup(tmp_path: Path, uname: tuple[str, str], *, pin_the_download: bool = False,
               with_conda: bool = False) -> subprocess.CompletedProcess:
    """Run a copy of setup.sh in an empty checkout. `curl` hands over an "installer" that
    only leaves a mark when run; `pin_the_download` makes that file's own sha256 the copy's
    pin for this platform; `with_conda` puts a conda in place that records its arguments."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    installer = f"#!/bin/sh\ntouch {tmp_path / 'installer_ran'}\n"
    setup = SETUP
    if pin_the_download:
        setup, pinned = re.subn(rf'({re.escape(PLATFORMS[uname])}\)\s+echo ")[0-9a-f]{{64}}(")',
                                rf"\g<1>{hashlib.sha256(installer.encode()).hexdigest()}\g<2>", setup)
        assert pinned == 1
    _script(repo / "scripts" / "setup.sh", setup)
    _script(repo / "scripts" / "_env.sh", (ROOT / "scripts" / "_env.sh").read_text())
    (tmp_path / "installer").write_text(installer)
    _script(tools / "curl", f'#!/bin/sh\necho "$2" >> {tmp_path / "asked"}\ncat {tmp_path / "installer"} > "$4"\n')
    _script(tools / "uname", f'#!/bin/sh\nif [ "$1" = "-m" ]; then echo {uname[1]}; else echo {uname[0]}; fi\n')
    if with_conda:
        _script(repo / ".miniforge" / "condabin" / "conda", f'#!/bin/sh\necho "$@" >> {tmp_path / "conda_ran"}\n')
    return subprocess.run(["bash", str(repo / "scripts" / "setup.sh")], capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path / "home"), "PATH": f"{tools}:/usr/bin:/bin",
                               "TMPDIR": str(tmp_path)})


@pytest.mark.parametrize("uname", PLATFORMS, ids=PLATFORMS.values())
def test_a_download_that_is_not_the_pinned_installer_is_not_run(tmp_path, uname):
    ran = _run_setup(tmp_path, uname)
    assert ran.returncode == 1 and "The installer was not run" in ran.stdout, ran.stdout + ran.stderr
    assert (tmp_path / "asked").read_text().split() == [
        f"https://github.com/conda-forge/miniforge/releases/download/{MINIFORGE_VERSION}/"
        f"Miniforge3-{MINIFORGE_VERSION}-{PLATFORMS[uname]}.sh"]
    assert not (tmp_path / "installer_ran").exists() and not (tmp_path / "repo" / ".miniforge").exists()
    assert not list(tmp_path.glob("miniforge_installer.*/miniforge.sh"))


def test_the_pinned_installer_is_run(tmp_path):
    ran = _run_setup(tmp_path, ("Linux", "x86_64"), pin_the_download=True)
    assert f"installer sha256 is the pinned release's ({MINIFORGE_VERSION})" in ran.stdout, ran.stdout + ran.stderr
    assert (tmp_path / "installer_ran").exists()


def test_a_platform_with_no_pinned_installer_downloads_nothing(tmp_path):
    ran = _run_setup(tmp_path, ("Linux", "riscv64"))
    assert ran.returncode == 1 and "no Miniforge installer is pinned for Linux-riscv64" in ran.stdout
    assert not (tmp_path / "asked").exists() and not (tmp_path / "installer_ran").exists()


def test_each_platform_has_its_own_pin():
    pins = dict(re.findall(r'^\s+(\S+)\)\s+echo "([0-9a-f]{64})" ;;$', SETUP, re.M))
    assert sorted(pins) == sorted(PLATFORMS.values()) and len(set(pins.values())) == len(pins)
    assert "releases/latest" not in SETUP


def test_nextflow_is_installed_at_the_pinned_version(tmp_path):
    _run_setup(tmp_path, ("Linux", "x86_64"), with_conda=True)
    installs = [line for line in (tmp_path / "conda_ran").read_text().splitlines() if line.startswith("install ")]
    assert len(installs) == 1 and installs[0].split()[-1] == f"nextflow={NEXTFLOW_VERSION}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", NEXTFLOW_VERSION)
