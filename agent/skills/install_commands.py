"""
Install-command generators — per-tier "how to install" knowledge in ONE place.

The container-native model replaces the freeze-time `_emit_*` translators: each
generator returns the SHELL COMMAND that installs a long-tail tool IN the build
container. `ContainerBuild.run()` executes it + proves it; freeze bakes it
VERBATIM (no translation, no per-tier freeze branch). The knowledge lives here,
once — never split across an install primitive, an install_method record and a
freeze-side dispatch.

SELF-CONTAINED tiers (here): release binaries, git-source built with the apt C
toolchain, and the MANUAL tier (the agent records its own ad-hoc commands via
ContainerBuild.run — no generator needed; the container is the captured state,
so there are no host orphans). These install to /usr/local/bin and need no
engine env at runtime.

TOOLCHAIN-COUPLED tiers: cargo→rust, go→go, perl→perl, r_package→R, pip-with-flags
→python all need a conda-provided toolchain to BUILD, so each sets
`engine_coupled: True` and its command is wrapped in `engine.run(...)` — it executes
with the solved env on PATH, not just the pixi launcher. `synthesized`, `script_repo`
and `jar` set it conditionally, from their commands / interpreter / requested java.

The two that DELIBERATELY stay uncoupled, and why — do not "fix" these:
  - `release_binary` — a static prebuilt binary needs no toolchain at all.
  - `source` — builds with the apt C toolchain (`build-essential`) by design.

WHAT THE SHIPPED IMAGE NEEDS IS DECLARED, NOT SNIFFED. Every generator returns
`runtime_packages: list[str]` — the apt packages its tool needs AT RUNTIME, which
`emit_dockerfile` unions into the slim runtime stage. Today only `jar` names one
(`_JRE_APT`, and only on its apt route); the rest state `[]` explicitly, because
absence must be STATED by the producer, not defaulted into existence (the
ShippedBinary rule, core_data.py).
`source`, `synthesized` and `script_repo` also ACCEPT the field, since only their
caller knows what an arbitrary entrypoint execs.

This replaced a branch that decided the runtime JRE by string-matching a step's
`purpose` — a human-facing prose field rendered as a Dockerfile comment. Under that
rule only the jar tier could ever earn a JRE, so a java tool arriving via
synthesized / script_repo / release_binary (an snpEff or Trimmomatic zip is exactly
that shape) installed its JRE into the BUILDER and then shipped a runtime image with
no `/usr/bin/java`. VALIDATED_IN_IMAGE did not catch it: those tiers' default
evidence ends in `command -v {wrap}`, which passes on a wrapper whose interpreter is
gone. Names are filtered through `container_build._SAFE_APT_PKG` before reaching the
Dockerfile — the apt line is bare-interpolated into a RUN.

THE JRE VERSION IS SELECTABLE — `jar(java_version=...)`, and the request is OBSERVED,
not just honoured. Apt's default on the `debian:bookworm-slim` base
(container_build.BASE_IMAGE) is Java 17, and Exomiser needs 21; openjdk-21 has no
candidate in bookworm main, security OR backports — on either arch — so no apt
package name fixes this. A requested version therefore comes from conda-forge
(`jar_conda_specs` → `openjdk={v}`, solved into pixi.lock), and it is VERIFIED as its
own in-image row against the openjdk package (`java_version_check`, wired by
env_freeze) rather than on the jar tool's evidence — which an authored functional
smoke replaces outright, taking any assertion parked there with it. A request the
solve didn't satisfy therefore refuses at freeze instead of shipping. Unset stays
byte-identical to the apt route. Whether a tier needs conda on the builder's PATH
is decided by `engine_coupled` at the generator, not by prose.

Pure (params in → command string out), unit-testable.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

_TOOLS = "/opt/tools"
#: Where a HUMAN-SUPPLIED artifact lands inside the BUILD stage. Deliberately NOT
#: under `_TOOLS`, which the runtime stage COPYs wholesale — a licence-gated tarball
#: must not ride into the shipped image as a redistributable copy of itself. The
#: install extracts FROM here INTO `_TOOLS`; only the extracted product ships.
#: Defined here, beside `_TOOLS`, because it is the same kind of thing: a path
#: contract between the generator that writes the command and the locus that puts
#: the bytes there. `container_build` imports it rather than re-spelling it.
STAGED = "/opt/staged"
# The apt package a `java -jar` wrapper needs AT RUNTIME. Stated ONCE here and
# carried to the shipped image as data (`runtime_packages`), never re-derived by
# string-matching a step's human-facing `purpose`.
_JRE_APT = "default-jre-headless"
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".zip")


def dq_literal(s: str) -> str:
    """`s` as a double-quoted string literal that Python AND R read back as `s`
    (json.dumps: `"` and `\\` backslash-escaped, control characters as `\\n` /
    `\\uXXXX`). For a name spliced into a `python -c` / `Rscript -e` payload that is
    then shlex-quoted as a whole: the single quotes shlex adds and the double quotes
    the literal uses never collide, so an ordinary name renders cleanly."""
    return json.dumps(s)


def _jar_select_sh(dest: str, name: str) -> str:
    """Shell that picks the PRIMARY jar out of an unpacked distribution.

    THE RULE, and it is `EnvManager._select_jar`'s: among jars whose BASENAME contains
    the tool name, take the shortest basename; with `name=""`, take the shortest basename
    overall (the fallback). `tests/test_jar_selection.py` runs this shell and that Python
    over the same trees and requires the same answer, because the two cannot share code
    across the language boundary and this repo's signature defect is one truth in N
    places, drifting in N-1.

    WHY NOT `find … -name '*.jar' | grep -i <name> | head -n1`: `grep` matches the
    whole PATH, and the unpack destination is `/opt/tools/<name>` — so for exomiser
    EVERY jar line contains "exomiser", including
    `.../exomiser-cli-15.1.0/lib/ontologizer-0.0.1.jar`. The filter selects nothing,
    `head -n1` takes `find`'s directory order, and the wrapper runs a DEPENDENCY jar.
    A host-side pick that matches `Path.name` passes while the in-image wrapper picks
    wrong — the class of fault VALIDATED_IN_IMAGE exists to catch.

    `awk -F/` so `$NF` IS the basename: the program is written in the one form that
    cannot match a directory component."""
    prog = ('BEGIN{best="";bl=0} '
            '{b=$NF; lb=tolower(b); '
            + (f'if (index(lb, tolower(n))==0) next; ' if name else '')
            + 'if (best=="" || length(b)<bl) {best=$0; bl=length(b)}} '
            'END{print best}')
    awk = (f"awk -F/ -v n={shlex.quote(name)} {shlex.quote(prog)}" if name
           else f"awk -F/ {shlex.quote(prog)}")
    return f"find {shlex.quote(dest)} -name '*.jar' | {awk}"


def release_binary(name: str, url: str, *, sha256: str = "", binary_in_archive: str = "",
                   wrapper: str = "", evidence: str = "") -> dict[str, Any]:
    """Precompiled binary on a release/vendor URL: download → optional sha256
    verify → extract (archive) or place (bare) → chmod → /usr/local/bin wrapper.
    A sha256 mismatch hard-fails; a smoke (evidence) catches a wrong-arch binary."""
    wrap = wrapper or name
    asset = url.rsplit("/", 1)[-1]
    is_archive = asset.lower().endswith(_ARCHIVE_SUFFIXES)
    dest = f"{_TOOLS}/{name}"
    q_asset, q_dest, q_wrap = shlex.quote(asset), shlex.quote(dest), shlex.quote(wrap)
    parts = [f"mkdir -p {q_dest}", "cd /tmp", f"curl -fsSL -o {q_asset} {shlex.quote(url)}"]
    if sha256:
        parts.append(f"echo {shlex.quote(f'{sha256.lower()}  {asset}')} | sha256sum -c -")
    if is_archive:
        parts.append(f"unzip -o {q_asset} -d {q_dest}" if asset.lower().endswith(".zip")
                     else f"tar -xf {q_asset} -C {q_dest}")
        base = PurePosixPath(binary_in_archive or name).name
        parts += [f'BIN="$(find {q_dest} -type f -name {shlex.quote(base)} | head -n1)"',
                  'test -n "$BIN"',
                  'chmod +x "$BIN"', f'ln -sf "$BIN" /usr/local/bin/{q_wrap}']
    else:
        parts.append(f"install -m 0755 {q_asset} /usr/local/bin/{q_wrap}")
    cmd = "set -eux; " + "; ".join(parts)
    ev = evidence or f"{q_wrap} --version 2>&1 || {q_wrap} version 2>&1 || command -v {q_wrap}"
    return {"command": cmd, "evidence": ev, "tool": wrap, "purpose": f"{name} (release binary)",
            "runtime_packages": []}


def local_artifact(name: str, artifact_name: str, *, sha256: str = "",
                   binary_in_archive: str = "", wrapper: str = "",
                   evidence: str = "") -> dict[str, Any]:
    """A HUMAN-SUPPLIED artifact, already carried into the build at `STAGED`:
    verify → extract (archive) or place (bare) → chmod → /usr/local/bin wrapper.

    The same shape as `release_binary` MINUS the download, and that subtraction is
    the whole point. `release_binary` bakes `curl <url>` into the Dockerfile, which
    presumes the bytes are re-fetchable at build time. A licence-gated tarball is
    exactly the artifact for which that is false, so its bytes are COPYd into the
    build context instead (see `ContainerBuild.stage_artifact`) and this generator
    reads them from disk.

    The sha256 check is KEPT even though nothing was downloaded. It is not
    proving the network delivered the right bytes — it proves the COPY did, i.e.
    that the artifact the operator handed us at install time is the artifact baked
    into the image. That is the only install→ship integrity statement available on
    this path, and unlike the URL tier's it is not a comparison of a file with
    itself: the install-time hash was taken on the operator's disk, this one runs
    inside the image on bytes that crossed the build-context boundary."""
    wrap = wrapper or name
    is_archive = artifact_name.lower().endswith(_ARCHIVE_SUFFIXES)
    dest = f"{_TOOLS}/{name}"
    src = f"{STAGED}/{artifact_name}"
    q_src, q_dest, q_wrap = shlex.quote(src), shlex.quote(dest), shlex.quote(wrap)
    parts = [f"mkdir -p {q_dest}", f"test -f {q_src}"]
    if sha256:
        parts.append(f"echo {shlex.quote(f'{sha256.lower()}  {src}')} | sha256sum -c -")
    if is_archive:
        parts.append(f"unzip -o {q_src} -d {q_dest}"
                     if artifact_name.lower().endswith(".zip")
                     else f"tar -xf {q_src} -C {q_dest}")
        base = PurePosixPath(binary_in_archive or name).name
        parts += [f'BIN="$(find {q_dest} -type f -name {shlex.quote(base)} | head -n1)"',
                  'test -n "$BIN"',
                  'chmod +x "$BIN"', f'ln -sf "$BIN" /usr/local/bin/{q_wrap}']
    else:
        parts.append(f"install -m 0755 {q_src} /usr/local/bin/{q_wrap}")
    cmd = "set -eux; " + "; ".join(parts)
    ev = evidence or f"{q_wrap} --version 2>&1 || {q_wrap} version 2>&1 || command -v {q_wrap}"
    return {"command": cmd, "evidence": ev, "tool": wrap,
            "purpose": f"{name} (operator-supplied artifact)", "runtime_packages": []}


def jar_conda_specs(java_version: str = "") -> list[str]:
    """The conda specs a jar tool adds to the solved env — `[]` unless a specific
    java was REQUESTED, in which case conda-forge is the only route that has it
    (see the module docstring for the measurement).

    THE one reading of what `java_version` means. `jar()` below reads it to decide
    engine coupling and the runtime apt package; `env_freeze.plan_conda` reads it to
    decide what to solve. Those two answers have to agree — a hand-copy in the second
    place is exactly the drift this codebase keeps paying for."""
    v = (java_version or "").strip()
    return [f"openjdk={v}"] if v else []


def java_version_check(version: str) -> str:
    """In-image evidence that the `java` on PATH IS the requested version — the
    verification for the openjdk CONDA PACKAGE a versioned jar pulls in, not for the
    jar tool itself. Keeping it on the package is what makes the claim survive: a jar
    that records a functional smoke REPLACES `ic.jar`'s default evidence outright, so
    a version assertion living there would silently vanish in exactly the case a real
    tool is being installed. The JRE is a package; verify the package.

    `java -version` writes `openjdk version "21.0.9" 2025-10-21` to STDERR, hence the
    2>&1. The `openjdk` token is what conda-forge's build actually prints (and anchors
    env_honesty's word-boundary rule on the package name); the trailing boundary stops
    a request for `2` from matching `21`.

    `set -o pipefail` LEADS the list, and that placement is load-bearing twice over.
    Without it at all the pipeline reports grep's status and passes in an image with
    no java — env_honesty's fourth laundering shape, which its shape rule refuses.
    And moved to the right of an `&&`, as in `command -v X && set -o pipefail; java …
    | grep …`, it is worse than useless: the `;` closes the `&&` list, so a failing
    left side SKIPS the pipefail and leaves the pipeline as the last command, whose
    status becomes the answer."""
    pat = 'openjdk version "' + version.strip().replace(".", r"\.") + '([."]|$)'
    return f"set -o pipefail; java -version 2>&1 | grep -Eq {shlex.quote(pat)}"


def jar(name: str, jar_url: str, *, sha256: str = "", java_flags: list[str] | None = None,
        wrapper: str = "", evidence: str = "", java_version: str = "") -> dict[str, Any]:
    """Java tool: get a JRE, download the jar (arch-independent bytecode), optional
    sha256 verify, then write a `java -jar` wrapper on PATH. A single-.jar URL
    (Picard/GATK) and a .zip distribution (Exomiser; the jar is auto-located) are
    both handled.

    TWO JRE ROUTES, and `java_version` picks between them:

    - **unset (default) — apt `default-jre-headless`**, installed only when `java` is
      absent so N jars don't re-apt. SELF-CONTAINED: base PATH, no engine coupling,
      so the wrapper runs under a plain `apptainer exec`. Java 17 on this base.
    - **set — conda-forge `openjdk={java_version}`** (`jar_conda_specs`), solved into
      pixi.lock by `env_freeze.plan_conda`. No apt JRE is installed and none is
      declared as a runtime package. The command and evidence become `engine_coupled`,
      because only `pixi run` reaches the solved env in the BUILDER stage — the
      shipped image needs no coupling, since the runtime stage bakes the env prefix
      onto PATH (`container_build.PixiEngine.runtime_lines`), which is also the PATH
      in-image validation re-runs the raw evidence under.

    The requested version is asserted on the openjdk PACKAGE (`java_version_check`,
    wired by env_freeze), never here — see that function for why putting it on the
    tool's evidence would lose it precisely when the tool is a real one.

    Default evidence proves the wrapper is installed AND the JRE runs; the jar's own
    execution is proven by `evidence=` that runs it, or by a command run in the frozen
    image (run_command)."""
    wrap = wrapper or name
    # Each flag is ONE argument of the wrapper's `exec java` line, quoted for the
    # wrapper's own shell; the whole line is quoted again below for the build shell.
    flags = " ".join(shlex.quote(f) for f in (java_flags or ["-Xmx4g"]))
    asset = jar_url.rsplit("/", 1)[-1] or f"{name}.jar"
    dest = f"{_TOOLS}/{name}"
    jar_path = f"{dest}/{asset}"
    q_dest, q_jar, q_wrap = shlex.quote(dest), shlex.quote(jar_path), shlex.quote(wrap)
    coupled = bool(jar_conda_specs(java_version))
    parts = [] if coupled else [
        'command -v java >/dev/null 2>&1 || { apt-get update && '
        f'apt-get install -y --no-install-recommends {_JRE_APT} && '
        'rm -rf /var/lib/apt/lists/*; }',
    ]
    parts += [
        f"mkdir -p {q_dest}",
        f"curl -fsSL -o {q_jar} {shlex.quote(jar_url)}",
    ]
    if sha256:
        parts.append(f"echo {shlex.quote(f'{sha256.lower()}  {jar_path}')} | sha256sum -c -")
    if asset.lower().endswith(".zip"):
        # The selected jar's path is expanded by the BUILD shell (`"$JAR"`) and lands
        # in the wrapper as written; `"$@"` stays literal for the wrapper's shell.
        head = shlex.quote(f"exec java {flags} -jar ")
        parts += [
            f"unzip -o {q_jar} -d {q_dest}",
            f'JAR="$({_jar_select_sh(dest, name)})"',
            f'JAR="${{JAR:-$({_jar_select_sh(dest, "")})}}"', 'test -n "$JAR"',
            f"printf '%s\\n' '#!/bin/sh' {head}\"$JAR\"' \"$@\"' > /usr/local/bin/{q_wrap}",
        ]
    else:
        runline = f'exec java {flags} -jar {q_jar} "$@"'
        parts.append(
            f"printf '%s\\n' '#!/bin/sh' {shlex.quote(runline)} > /usr/local/bin/{q_wrap}")
    parts.append(f"chmod +x /usr/local/bin/{q_wrap}")
    cmd = "set -eux; " + "; ".join(parts)
    return {"command": cmd, "evidence": evidence or f"command -v {q_wrap} && java -version",
            "tool": wrap, "purpose": f"{name} (java jar)", "engine_coupled": coupled,
            # The conda route ships its JRE inside the env prefix the runtime stage
            # copies, so declaring the apt one too would install a SECOND, older java
            # into the shipped image — one the baked PATH would then shadow anyway.
            "runtime_packages": [] if coupled else [_JRE_APT]}


def source(name: str, repo_url: str, *, ref: str = "", build_command: str = "make",
           bin_path: str = "", wrapper: str = "", evidence: str = "",
           runtime_packages: list[str] | None = None) -> dict[str, Any]:
    """Git-source tool built with the apt C toolchain: clone → checkout pinned ref
    → build → MANUAL install of the built binary to /usr/local/bin (most academic
    tools have no `make install` target — that's the half-baked norm). Locally
    built ⇒ can't be wrong-arch, so presence (command -v) is the honest anchor.

    Clone goes through `_swh_clone` (installed in the builder stage) so a rebuild
    when the upstream repo is dead falls back to Software Heritage's vault for
    the same commit. `git checkout <ref>` after still proves the bytes match —
    SWH can't lie about a commit SHA's contents."""
    src = f"{_TOOLS}/{name}/src"
    binp = bin_path or name
    wrap = wrapper or name
    q_src, q_bin, q_wrap = shlex.quote(src), shlex.quote(f"{src}/{binp}"), shlex.quote(wrap)
    parts = [f"_swh_clone {shlex.quote(repo_url)} {shlex.quote(ref)} {q_src}",
             f"cd {q_src}"]
    if ref:
        parts.append(f"git checkout {shlex.quote(ref)}")
    parts += [build_command,
              f"test -f {q_bin}",
              f"install -m 0755 {q_bin} /usr/local/bin/{q_wrap}"]
    cmd = "set -eux; " + "; ".join(parts)
    # N3: wrapper-smoke evidence — INVOKE the binary to prove it
    # runs, not just that the file exists. A C source build CAN produce a
    # binary that runs into shared-lib failures at exec time; `command -v`
    # passed those cases silently. Chain mirrors release_binary's default.
    ev = evidence or (
        f"{q_wrap} --help >/dev/null 2>&1 || {q_wrap} --version >/dev/null 2>&1 || "
        f"{q_wrap} -h >/dev/null 2>&1 || command -v {q_wrap}"
    )
    return {"command": cmd, "evidence": ev, "tool": wrap,
            "purpose": f"{name} (source @ {ref or 'HEAD'})",
            "runtime_packages": list(runtime_packages or [])}


def cargo(name: str, crate: str = "", *, version: str = "", git_url: str = "",
          binary_name: str = "", evidence: str = "") -> dict[str, Any]:
    """Rust crate (TOOLCHAIN-COUPLED): built with the engine's rust toolchain
    (declare ['rust'] first), output to /usr/local/bin via --root. --locked uses
    the crate's Cargo.lock. The OUTPUT binary is self-contained at runtime; only
    the BUILD needs the engine, so it runs via engine.run() (engine_coupled)."""
    binp = binary_name or crate or name
    if git_url:
        src = f"--git {shlex.quote(git_url)}"
    else:
        src = shlex.quote(crate or name) + (f" --version {shlex.quote(version)}" if version else "")
    # N3: smoke-test evidence — INVOKE the binary, don't just check
    # that the file exists. Cargo's --root produces a binary in /usr/local/bin
    # that's self-contained AT BUILD TIME, but a botched build or a binary
    # with missing dynamic deps would silently pass `command -v`.
    q_bin = shlex.quote(binp)
    return {"command": f"cargo install {src} --root /usr/local --locked",
            "evidence": evidence or (
                f"{q_bin} --help >/dev/null 2>&1 || {q_bin} --version >/dev/null 2>&1 || "
                f"{q_bin} -h >/dev/null 2>&1 || command -v {q_bin}"),
            "tool": binp,
            "purpose": f"{name} (cargo, via engine rust)", "engine_coupled": True,
            "runtime_packages": []}


def go(name: str, package: str, *, version: str = "latest", binary_name: str = "",
       evidence: str = "") -> dict[str, Any]:
    """Go tool (TOOLCHAIN-COUPLED): built with the engine's go toolchain (declare
    ['go'] first), output to /usr/local/bin via GOBIN. Self-contained at runtime."""
    binp = binary_name or package.rstrip("/").split("/")[-1]
    spec = f"{package}@{version}" if version else package
    q_bin = shlex.quote(binp)
    return {"command": f"GOBIN=/usr/local/bin GOFLAGS=-mod=mod go install {shlex.quote(spec)}",
            # N3: same smoke-test treatment as cargo/source/script_repo.
            "evidence": evidence or (
                f"{q_bin} --help >/dev/null 2>&1 || {q_bin} --version >/dev/null 2>&1 || "
                f"{q_bin} -h >/dev/null 2>&1 || command -v {q_bin}"),
            "tool": binp,
            "purpose": f"{name} (go, via engine go)", "engine_coupled": True,
            "runtime_packages": []}


def perl_cpanm(module: str, *, distribution: str = "", cpanm_flags: str = "--notest",
               build_env: str = "", evidence: str = "") -> dict[str, Any]:
    """CPAN module (TOOLCHAIN-COUPLED): installed into the engine's perl via cpanm
    (declare ['perl','perl-app-cpanminus', and for XS 'c-compiler'/'cxx-compiler']
    first). Both install AND the `perl -M{module} -e1` load run via engine.run(),
    since the module lives in the engine's perl. PREFER conda when the module is
    packaged (perl-* on bioconda) — this is the unpackaged-residue fallback.
    build_env (e.g. HTSLIB_DIR=$CONDA_PREFIX) handles XS link hints.

    XS-against-conda-perl hardening (C2): conda perl (5.32) still #includes
    <xlocale.h>, which modern glibc folded into <locale.h> — so we shim it in the
    engine perl's include dir BEFORE cpanm compiles. $CONDA_PREFIX resolves under
    engine.run() (the env is active), and the conda c-/cxx-compiler (declared in the
    env) gives XS perl's OWN toolchain (the system gcc has the wrong sysroot). The
    shim is harmless for pure-perl modules (an unused header)."""
    target = distribution or module
    pre = f"{build_env} " if build_env.strip() else ""
    shim = 'printf "#include <locale.h>\\n" > "$CONDA_PREFIX/include/xlocale.h" 2>/dev/null || true'
    return {"command": f"{shim}; {pre}cpanm {cpanm_flags} {shlex.quote(target)}",
            "evidence": evidence or f"perl {shlex.quote('-M' + module)} -e1", "tool": module,
            "purpose": f"{module} (cpanm, via engine perl)", "engine_coupled": True,
            "version_probe": perl_version_probe(module),
            "runtime_packages": []}


# A CPAN module name: identifier segments joined by `::` (Statistics::Descriptive).
_PERL_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z0-9_]+)*$")
# An R package name: CRAN/Bioconductor allow letters, digits and dots, leading letter.
_R_PACKAGE = re.compile(r"^[A-Za-z][A-Za-z0-9.]*$")


def perl_version_probe(module: str) -> str:
    """`$Module::VERSION` — the version perl ITSELF reports for an installed module,
    read out of the loaded package's own symbol table. '' for a name that isn't a
    plain module identifier (no probe rather than a crafted string in a shell line)."""
    if not _PERL_MODULE.fullmatch(module or ""):
        return ""
    return f"perl -M{module} -e 'print $" + module + "::VERSION' 2>/dev/null"


def r_version_probe(name: str) -> str:
    """`packageVersion()` — the version R ITSELF reports, read from the installed
    package's DESCRIPTION. '' for a name that isn't a plain R package identifier."""
    if not _R_PACKAGE.fullmatch(name or ""):
        return ""
    inner = f'cat(as.character(packageVersion("{name}")))'
    return f"Rscript -e {shlex.quote(inner)} 2>/dev/null"


def r_package(name: str, *, source: str = "cran", repos: str = "https://cloud.r-project.org",
              bioc_mirror: str = "https://bioconductor.org",
              evidence: str = "") -> dict[str, Any]:
    """R package (TOOLCHAIN-COUPLED): installed into the engine's R via Rscript
    (declare ['r-base'] first — and the conda c-/cxx-compiler when a source build
    compiles C/C++/Fortran). source = 'cran' | 'bioconductor' | 'github:owner/repo'.
    Verified in-image by `library(name)` (loads or exits non-zero). PREFER conda when
    the package is on bioconda (r-* / bioconductor-* install far more reliably) — this
    is the unpackaged-residue fallback, the R analog of perl_cpanm.

    Every install command ends with a `requireNamespace || stop()` load-or-die check
    so a silent-success — BiocManager's mirror auto-detect picking an unreachable
    mirror is the load-bearing case, observed under conda r-base where auto-select
    pulls a foreign Bioconductor mirror that 404s — fails the build AT THIS STEP with
    the install tool's actual warnings/error, instead of slipping past returncode 0
    and surfacing later at the evidence stage with no diagnostic. The bioconductor
    branch also pins `options(BioC_mirror = bioc_mirror)` so the auto-select wildcard
    is out of the picture entirely. The github branch passes `dependencies = FALSE`
    so transitive deps must come from conda or earlier R install steps (the install
    plan is the source of truth, not remotes' opportunistic auto-resolution)."""
    load_or_die = (f'if(!requireNamespace("{name}",quietly=TRUE)) '
                   f'stop("install reported success but \'{name}\' is not loadable")')
    if source == "bioconductor":
        inst = (f'options(BioC_mirror="{bioc_mirror}"); '
                f'if(!requireNamespace("BiocManager",quietly=TRUE)) '
                f'install.packages("BiocManager",repos="{repos}"); '
                f'BiocManager::install("{name}",ask=FALSE,update=FALSE); '
                f'{load_or_die}')
    elif source.startswith("github:"):
        repo = source.split(":", 1)[1]
        inst = (f'if(!requireNamespace("remotes",quietly=TRUE)) '
                f'install.packages("remotes",repos="{repos}"); '
                f'remotes::install_github("{repo}",dependencies=FALSE); '
                f'{load_or_die}')
    else:  # cran (default)
        inst = f'install.packages("{name}",repos="{repos}"); {load_or_die}'
    cmd = f"Rscript -e {shlex.quote(inst)}"
    # The default evidence loads the package and prints its version. The version
    # is NOT this string's job, though — it is `version_probe`'s, and the split
    # matters: `evidence` is OVERRIDDEN the moment the caller passes a
    # `functional_check`, which the install primitive actively encourages ("so
    # validated means RAN, not merely imported"). Piggy-backing the version onto
    # it meant taking the better evidence COST you the version — an env with a
    # real functional check for BiocGenerics rendered its installed version as
    # '—' while an env with the weaker default check rendered 0.58.1. The probe
    # below is separate, unconditional, and synthesized from the package token,
    # so the two can never trade off against each other again.
    ev = evidence or (
        f"Rscript -e "
        f"{shlex.quote(f'suppressPackageStartupMessages(library({name})); cat(as.character(packageVersion(' + repr(name) + ')))')}"
    )
    return {"command": cmd, "evidence": ev, "tool": name,
            "purpose": f"{name} (R {source})", "engine_coupled": True,
            "version_probe": r_version_probe(name),
            "runtime_packages": []}


def pip_install_with_flags(name: str, *, version: str = "",
                           flags: list[str] | None = None,
                           evidence: str = "") -> dict[str, Any]:
    """Pip install that needs FLAGS the engine can't express (`--no-binary`,
    `--no-build-isolation`, `--index-url`, etc.). Routes as an engine-coupled
    long-tail step run AFTER the pixi/micromamba layer materializes python.

    Why a separate generator (not the engine's --pypi path): `pixi add --pypi`
    is backed by uv and defaults to wheels. It doesn't accept pip flags, so a
    `pip install --no-binary :all: pysam` request taken through the engine
    silently SUBSTITUTES a manylinux wheel for the validated source compile —
    the pysam-stress P2 trust violation (validated source-built pysam==0.24.0
    cp311 → shipped pysam==0.24.0 cp314 manylinux wheel).

    By contrast, this generator emits a literal `pip install <flags> <spec>`
    that runs under the engine's python (engine_coupled=True), so the flags
    are honored verbatim and the shipped artifact matches the validated one.
    Verifications use the same dist-metadata probe as the engine pip path,
    so the env report renders consistently regardless of route.

    Trade-off: the flag-bearing install is NOT in the engine lock (uv can't
    represent it). The recipe replays the exact command — same source compile,
    same env — so reproducibility is preserved at the command level even
    though the lock can't see this install."""
    flags = list(flags or [])
    spec = f"{name}=={version}" if version else name
    flag_str = " ".join(shlex.quote(f) for f in flags)
    # `python -m pip install` (not bare `pip install`) because pixi/uv envs
    # don't always put a `pip` binary on PATH — engine pip uses uv. The module
    # form works whenever both python AND the pip module are in the env
    # (env_freeze.ensure_python_for_pip declares both when pip_with_flags is
    # non-empty).
    cmd = f"python -m pip install {flag_str} {shlex.quote(spec)}".strip()
    # collapse the double-space when flag_str is empty (defensive — caller
    # should not pass empty flags, but we don't want a malformed command if so)
    cmd = " ".join(cmd.split())
    # Dist-metadata probe (same shape as env_freeze._pip_presence_check): robust
    # to import-name mismatches like pyyaml→yaml. Anchored on the package name
    # so the env_honesty shape rule (word-boundary tool-token) still binds.
    probe = f"import importlib.metadata as _m; _m.version({dq_literal(name)})"
    ev = evidence or f"python -c {shlex.quote(probe)}"
    return {"command": cmd, "evidence": ev, "tool": name,
            "purpose": f"{name} (pip with flags)", "engine_coupled": True,
            "runtime_packages": []}


def synthesized(name: str, commands: list[dict], *, tool: str = "", evidence: str = "",
                engine_coupled: bool = False, repo: str = "", commit: str = "",
                runtime_packages: list[str] | None = None) -> dict[str, Any]:
    """The UNIVERSAL long-tail installer — the ONE shape the bespoke tail (compiled
    source / run-by-path script / release binary / jar / half-baked) collapses into.
    Instead of enumerating a generator per tool, the AGENT reads the tool's own
    build files and submits a VALIDATED, provenance-tagged command sequence; this
    runs it VERBATIM in the build container (joined under `set -eux`, one shell so
    `cd` persists) and proves it with a single `evidence` check. Safe because every
    command was gated by provenance + grounding (synthesis.validate_submission) and
    the result is gated by the honesty contract (the tool must run in the shipped
    image). `commands` = [{command, provenance, engine_coupled?}]; the per-command
    provenance rides into the recipe (the longtail) for audit + verify-by-rebuild.

    If ANY command is engine-coupled (built against an engine toolchain), the whole
    sequence runs with the engine env active — harmless for the plain steps."""
    seq = [c["command"] for c in commands if c.get("command")]
    cmd = "set -eux; " + "; ".join(seq)
    wrap = tool or name
    coupled = engine_coupled or any(c.get("engine_coupled") for c in commands)
    return {"command": cmd, "evidence": evidence or f"command -v {wrap}", "tool": wrap,
            "purpose": f"{name} (synthesized @ {(commit or 'HEAD')[:12]})",
            "runtime_packages": list(runtime_packages or []),
            "engine_coupled": coupled,
            "provenance": {"source": "synthesized", "repo": repo, "commit": commit,
                           "commands": [{"command": c.get("command"),
                                         "provenance": c.get("provenance")} for c in commands]}}


def script_repo(name: str, repo_url: str, *, ref: str = "", script_rel: str = "",
                interpreter: str = "", build_command: str = "",
                wrapper: str = "", evidence: str = "",
                runtime_packages: list[str] | None = None) -> dict[str, Any]:
    """Clone-and-run script repo, with optional in-image build step.

    Three shapes, one generator:
      1. PURE RUN-BY-PATH (academic norm): a Python/Perl script collection,
         no packaging. Clone → chmod the entry script → /usr/local/bin
         wrapper that execs it (optionally via `interpreter`). No build.
      2. BUILD + SCRIPT-ENTRY: a project that builds compiled
         assets but is invoked through a script entrypoint (yarn-PnP Node:
         `yarn install && yarn build` then `node dist/main.js`; pip-editable
         + module: `pip install -e .` then `python -m foo`). Pass
         `build_command` (runs at the clone dir) AND `script_rel` +
         `interpreter`. The wrapper runs the entrypoint AFTER the build has
         produced its artifacts.
      3. (existing) PURE BUILD (no entrypoint, no script_rel): use the
         `source` generator instead — it writes a wrapper around the
         built binary at `bin_path`.

    Default evidence is wrapper-smoke: `{wrap} --help || {wrap} --version
    || {wrap} -h || command -v {wrap}`. The plain `command -v` fallback used
    to be the ONLY evidence; it passed when the wrapper file existed even
    if executing it crashed (an unbuilt `dist/main.js` crashes every real
    invocation with MODULE_NOT_FOUND while `command -v` still passes). Try the
    real invocation first; fall back to `command -v` only when none of the
    standard help/version flags exist (the truly-no-args-no-help case)."""
    clone = f"{_TOOLS}/{name}"
    wrap = wrapper or name
    entry = f"{clone}/{script_rel}" if script_rel else f"{clone}/{name}"
    q_clone, q_entry, q_wrap = shlex.quote(clone), shlex.quote(entry), shlex.quote(wrap)
    # SWH-fallback clone (see `source` for the contract).
    parts = [f"_swh_clone {shlex.quote(repo_url)} {shlex.quote(ref)} {q_clone}",
             f"cd {q_clone}"]
    if ref:
        parts.append(f"git checkout {shlex.quote(ref)}")
    # OPTIONAL build: runs at the clone dir before the wrapper is written,
    # so the wrapper points at assets the build actually produced.
    if build_command:
        parts.append(build_command)
    parts.append(f"chmod +x {q_entry} 2>/dev/null || true")
    # `interpreter` is a command prefix (it may carry its own flags) and is written as
    # given, as env_manager's host wrapper spells it; the entry path is one argument.
    runline = f'exec {interpreter} {q_entry} "$@"' if interpreter else f'exec {q_entry} "$@"'
    parts.append(f"printf '%s\\n' '#!/bin/sh' {shlex.quote(runline)} > /usr/local/bin/{q_wrap}")
    parts.append(f"chmod +x /usr/local/bin/{q_wrap}")
    cmd = "set -eux; " + "; ".join(parts)
    # N3: wrapper-smoke evidence — actually INVOKE the wrapper to
    # prove it runs, not just that the file exists. Mirrors release_binary's
    # default. Multiple flag tries so we handle CLIs that use --help vs -h vs
    # --version, and CLIs that exit non-zero on `--help` (some do; the >/dev/
    # null + chain on || tolerates either exit code as long as exec didn't
    # crash before the binary started).
    ev = evidence or (
        f"{q_wrap} --help >/dev/null 2>&1 || {q_wrap} --version >/dev/null 2>&1 || "
        f"{q_wrap} -h >/dev/null 2>&1 || command -v {q_wrap}"
    )
    # ENGINE COUPLING (Talos, batch-N): a run-by-path repo whose interpreter is a
    # CONDA-PROVIDED language runtime (python/Rscript/perl) needs the conda env
    # ACTIVE for BOTH the build (`pip install -e .` — pip/python live in the env,
    # not on the builder's base PATH) AND the wrapper-smoke evidence (`python
    # entry` — same). Without this the build dies `pip: command not found`. The
    # coupling is applied by container_build.run() (wraps in `pixi run bash -c`),
    # correct in the build container AND when the longtail step is baked. node/
    # yarn and make/gcc (C tools via the `source` gen) are system
    # toolchains → stay UNcoupled (still on PATH inside/outside pixi run anyway).
    engine_coupled = interpreter in {"python", "python3", "Rscript", "perl"}
    spec = {"command": cmd, "evidence": ev, "tool": wrap,
            "purpose": f"{name} (script repo @ {ref or 'HEAD'})",
            "runtime_packages": list(runtime_packages or []),
            "engine_coupled": engine_coupled}
    if script_rel:
        # The entrypoint IS the tool for a run-by-path repo: `python run_x.py -h` from
        # the clone proves the repo's code is present and answers, as surely as the
        # wrapper does. The honesty rule's token anchor accepts these names beside the
        # wrapper's — structural, set here from the install arguments, never from the
        # evidence text itself.
        entry_name = PurePosixPath(script_rel).name
        spec["tool_aliases"] = sorted({entry_name, PurePosixPath(entry_name).stem} - {wrap})
    if evidence:
        # A caller-supplied `verify_command` runs on the HOST from the clone dir
        # (`env_manager` passes `working_dir=share_dir`, as its docstring promises).
        # The same string arrives here as the IN-IMAGE evidence and must resolve
        # against the SAME root: for a run-by-path repo the cwd IS part of how the
        # tool is invoked, and one command resolved against two roots fails in-image
        # with a path artifact (`No module named '<tool>'`) that buries the true
        # cause the host run already named.
        #
        # A WORKDIR, NOT A `cd` PREFIX ON THE STRING. Wrapping the evidence as
        # `cd /opt/tools/{name} && (…)` is a trap: the clone path CONTAINS THE TOOL
        # NAME, so it satisfies `evidence_shape_violation`'s word-boundary token rule
        # all by itself — `python -c "import foo"` is correctly refused for never
        # naming the tool, and the same string under that prefix passes. The
        # anti-echo-cheat rule must keep seeing the author's raw command, so the cwd
        # travels as execution metadata instead.
        spec["evidence_workdir"] = clone
    return spec
