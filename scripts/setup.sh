#!/usr/bin/env bash
# setup.sh — the one-command setup for bioinf-agent.
#
#   ./scripts/setup.sh            # the system builds itself (one mode, no options)
#   ./scripts/setup.sh --check    # systems check only (scripts/doctor.py) — changes nothing
#
# UNATTENDED — no questions, no prompts, same result on every machine. Everything
# it installs lands inside the repo dir, untracked: the clone stays small (git
# tracks only code + the download instructions), and deleting the clone undoes
# all of it. What the agent later PRODUCES (environments, pipelines) goes outside the
# repo — see agent/skills/workspace.py.
#
# The five steps:
#   1. Install a repo-private miniforge at ./.miniforge — unconditionally, never
#      a machine conda. No shell integration, nothing outside the repo dir.
#   2. Create the repo-local RUNTIME env at ./.conda_runtime (Python 3.11) —
#      the interpreter that runs the MCP server.
#   3. `pip install -e ".[dev,hpc]"` into that env (editable; [hpc] carries the
#      Globus CLI).
#   4. Bootstrap the core toolkit env (./envs/bioinf_core_tools) + the test-data
#      corpus (./resources/: chr22 reference + the read datasets + phenopacket).
#      Multi-GB of downloads — this is most of setup's wall clock.
#   5. Run the systems check (doctor.py), whatever step 4 answered. Every FAIL
#      names its fix.
#
# It ends with "setup complete." and status 0 only when step 4 put every dataset
# the corpus requires on disk and the check has no FAIL row. Otherwise its last
# lines say what is not there, and it exits 1.
#
# Idempotent: re-running skips what already exists and re-verifies the rest.
# It never deletes anything.
set -euo pipefail

# Conda + interpreter resolution: scripts/_env.sh, shared with the launcher, the
# bootstrap wrapper and the doctor.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/_env.sh"

PROJECT_ROOT="$BIOINF_ROOT"
RUNTIME="$BIOINF_RUNTIME"
RUNTIME_PY="$BIOINF_RUNTIME_PY"
PRIVATE_CONDA="$BIOINF_PRIVATE_CONDA"
PYTHON_VERSION="3.11"

# What setup downloads is pinned, so every clone starts from the same bytes: one
# Miniforge release, whose installer is run only when its sha256 is the one that
# release publishes for this platform, and one Nextflow version.
MINIFORGE_VERSION="26.7.2-0"
NEXTFLOW_VERSION="26.04.6"

# The sha256 the pinned Miniforge release publishes for one platform's installer;
# nothing for a platform setup has no installer for.
miniforge_sha256() {
    case "$1" in
        Linux-x86_64)  echo "281b0ac7d550802efc81af633225a5e6116d29ae72f3ab4eae7168c3931a4c05" ;;
        Linux-aarch64) echo "89b786c8d2c8b0fda7553914c1314ae4ddaa094503802f279377b19ac4463cb2" ;;
        MacOSX-arm64)  echo "d70bfa2e97afcda96927c9b9ca0e2316cb7750e4ce651c94388267cbe9588711" ;;
        MacOSX-x86_64) echo "b00e7798658f92721a3ae2f6b9832695ffc6baf07758894d726268055359f6c5" ;;
    esac
}

say() { echo "[setup] $*"; }

MODE="setup"
for arg in "$@"; do
    case "$arg" in
        --check) MODE="check" ;;
        # --yes was non-interactive consent back when setup asked questions; it
        # asks none now. Accepted so older scripts and docs don't break.
        --yes|-y) ;;
        *) echo "usage: ./scripts/setup.sh [--check]" >&2; exit 2 ;;
    esac
done

sha256_of() {
    shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1 || sha256sum "$1" | cut -d' ' -f1
}

# Install conda as a private copy inside the repo, never as a system change: no
# `conda init`, no rc-file edits, nothing outside $PROJECT_ROOT — which is why it
# needs no consent question: deleting .miniforge/ (or the clone) undoes all of it.
# Installed UNCONDITIONALLY when absent, whatever condas the machine already has:
# a machine's own conda carries that machine's variance, and every clone of this
# system is meant to bootstrap identically.
install_private_conda() {
    say "installing the repo-private miniforge at ./.miniforge"
    say "(no shell integration, nothing outside this directory; delete .miniforge/ to remove it)"
    local os platform want got url installer
    os="$(uname)"
    [ "$os" = "Darwin" ] && os="MacOSX"      # the release's name for macOS
    platform="$os-$(uname -m)"
    want="$(miniforge_sha256 "$platform")"
    if [ -z "$want" ]; then
        say "no Miniforge installer is pinned for $platform: setup runs on Linux and macOS, x86_64 and arm64."
        exit 1
    fi
    url="https://github.com/conda-forge/miniforge/releases/download/$MINIFORGE_VERSION/Miniforge3-$MINIFORGE_VERSION-$platform.sh"
    # The installer refuses to run unless $0 ends in ".sh", and mktemp templates
    # can't carry a suffix portably — hence a temp dir holding a correctly named file.
    installer="$(mktemp -d "${TMPDIR:-/tmp}/miniforge_installer.XXXXXX")/miniforge.sh"
    say "downloading $url"
    curl -fsSL "$url" -o "$installer"
    got="$(sha256_of "$installer")"
    if [ "$got" != "$want" ]; then
        say "the download's sha256 is $got"
        say "Miniforge $MINIFORGE_VERSION publishes       $want for $platform."
        say "The installer was not run. Run setup again; a second mismatch means the download is being altered on the way."
        rm -f "$installer"
        exit 1
    fi
    say "installer sha256 is the pinned release's ($MINIFORGE_VERSION)"
    bash "$installer" -b -p "$PROJECT_ROOT/.miniforge" >/dev/null
    rm -f "$installer"
    say "private miniforge installed: $("$PRIVATE_CONDA" --version 2>&1)"
}

# --- mode: --check -----------------------------------------------------------
if [ "$MODE" = "check" ]; then
    if [ -x "$RUNTIME_PY" ]; then
        exec "$RUNTIME_PY" "$PROJECT_ROOT/scripts/doctor.py"
    fi
    # No runtime env yet — run the doctor under any python3; it will report
    # the missing runtime env as its own FAIL row rather than crashing here.
    exec python3 "$PROJECT_ROOT/scripts/doctor.py"
fi

# --- 0. docker, said early -----------------------------------------------------
# Nothing setup does needs Docker and everything the agent does afterwards does, so a
# machine without it hears so before the downloads, not in the last row of the check.
if ! docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then
    say "note: Docker is not running (or not installed). Setup goes on; the systems check at the end fails until it is."
fi

# --- 1. private conda ----------------------------------------------------------
bioinf_find_conda >/dev/null || install_private_conda
# Also puts it on PATH, which is how child scripts and EnvManager find it.
CONDA="$(bioinf_conda_on_path)"
say "conda: $CONDA"

# --- 2. runtime env ----------------------------------------------------------
if [ -x "$RUNTIME_PY" ]; then
    say "runtime env exists at .conda_runtime ($("$RUNTIME_PY" -V 2>&1)) — keeping it"
else
    say "creating runtime env at .conda_runtime (Python $PYTHON_VERSION)..."
    "$CONDA" create -y --prefix "$RUNTIME" "python=$PYTHON_VERSION" >/dev/null
    say "runtime env created ($("$RUNTIME_PY" -V 2>&1))"
fi

# --- 2b. nextflow in the runtime env ------------------------------------------
# A rendered pipeline's samplesheet form runs on Nextflow; the agent proves it on
# this machine before handing it over, so the engine lives in the runtime env
# (conda-forge/bioconda `nextflow` carries its own JDK).
if [ -x "$RUNTIME/bin/nextflow" ]; then
    say "nextflow present in the runtime env — keeping it"
else
    say "installing nextflow $NEXTFLOW_VERSION into the runtime env..."
    "$CONDA" install -y --prefix "$RUNTIME" -c conda-forge -c bioconda "nextflow=$NEXTFLOW_VERSION" >/dev/null
fi

# --- 3. editable install -----------------------------------------------------
say "installing bioinf-agent (editable) into the runtime env..."
# [hpc] carries globus-cli so the Globus wire works out of the box; the only
# step left to the user is `globus login` (interactive OAuth, not ours to run).
"$RUNTIME_PY" -m pip install -q -e "$PROJECT_ROOT[dev,hpc]"
say "installed: $("$RUNTIME_PY" -c 'import fastmcp; print("fastmcp", fastmcp.__version__)')"

# --- 4. core toolkit + test data --------------------------------------------
say "bootstrapping the core toolkit env + test-data corpus..."
data_status=0
"$PROJECT_ROOT/scripts/setup_core_test_data.sh" || data_status=$?

# --- 5. systems check --------------------------------------------------------
# Run whatever step 4 answered, so one pass shows everything that is not right.
say "running the systems check..."
check_status=0
"$RUNTIME_PY" "$PROJECT_ROOT/scripts/doctor.py" || check_status=$?
if [ "$data_status" -ne 0 ]; then
    say "setup is NOT complete: the core toolkit and test-data step ended with status $data_status; its lines above say what failed."
    say "Run ./scripts/setup.sh again: it keeps what is there and fetches only what is missing."
    exit 1
fi
if [ "$check_status" -ne 0 ]; then
    say "setup finished, but the systems check has FAIL rows above — each names its fix."
    exit 1
fi
say "setup complete. Next: run 'claude' from the repo root and drive the bioinf tools."
