"""
Two properties of the skills that build shell lines from agent-supplied text:

  1. Every value that originates from the agent or the user (a package name, a path,
     a URL, a flag) reaches the shell as ONE token via shlex.quote; a whole `-c` / `-e`
     payload is quoted as a whole; a remote `bash -lc` body is quoted as a whole rather
     than hand-wrapped in single quotes. The assertion shape is the same everywhere:
     the rendered line splits back (shlex.split) into exactly the tokens that were
     meant, with the hostile value intact.
  2. A refusal that says "not found" also says what IS there — the registered
     phenopacket ids, the supported install types, the local docker images, the keys
     the EnvCache holds.
"""
from __future__ import annotations

import ast
import base64
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from agent.skills import (acquire_data, cluster_jobs, core_test_data, env_freeze, evidence,
                          freeze_from_image, install_commands as ic, package_search,
                          stage_apptainer, submit_workflow)


HOSTILE = "we ird'name"          # a space AND a single quote: breaks bare and hand-quoted splices


class _CapturingEM:
    def __init__(self):
        self.commands: list[str] = []

    def run_in_env(self, env_name, cmd, timeout=None):
        self.commands.append(cmd)
        return {"returncode": 1, "stdout": ""}


def _run_sh(line: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", line], capture_output=True, text=True,
                          env={**os.environ, **(env or {})})


def _printf_line(command: str, out: Path) -> str:
    """The wrapper-writing `printf … > /usr/local/bin/<wrap>` step of a generated install
    command, redirected to `out` so the test can read what the wrapper would contain."""
    part = next(p for p in command.split("; ") if p.startswith("printf"))
    return part.rsplit(" > ", 1)[0] + f" > {shlex.quote(str(out))}"


# ── evidence.py ───────────────────────────────────────────────────────────────

def test_cli_which_quotes_the_name():
    em = _CapturingEM()
    evidence.cli_which(em, "env", HOSTILE)
    assert em.commands == [f"which {shlex.quote(HOSTILE)} 2>/dev/null"]


def test_r_namespace_quotes_the_whole_rscript_payload():
    em = _CapturingEM()
    evidence.r_namespace(em, "env", "r-ape")
    argv = shlex.split(em.commands[0])
    assert argv[:2] == ["Rscript", "-e"] and len(argv) == 3
    assert argv[2] == ('quit(status=if(requireNamespace("ape",quietly=TRUE) || '
                       'requireNamespace("r-ape",quietly=TRUE)) 0 else 1)')


# ── package_search.py / core_test_data.py ─────────────────────────────────────

def test_conda_search_fallback_passes_argv_not_a_shell_string(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw

        class P:
            stdout = "{}"
        return P()
    monkeypatch.setattr(package_search.subprocess, "run", fake_run)
    r = package_search.PackageSearch({})._conda_search(HOSTILE, "1.0")
    assert r == {"found": False}
    assert isinstance(seen["argv"], list) and "shell" not in seen["kw"]
    assert seen["argv"][-2:] == [f"{HOSTILE}=1.0", "--json"]


def test_stream_subset_quotes_url_and_destination(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd

        class P:
            returncode = 1
        return P()
    monkeypatch.setattr(core_test_data.subprocess, "run", fake_run)
    url = "https://example.invalid/a b/x'y.fastq.gz"
    dst = tmp_path / "out dir" / "r1.fastq.gz"
    assert core_test_data._stream_subset(url, dst, 10) is False
    assert shlex.quote(url) in seen["cmd"]
    assert seen["cmd"].endswith(f"| gzip > {shlex.quote(str(dst.with_suffix('.tmp.gz')))}")
    assert "head -40" in seen["cmd"]


def test_phenopacket_to_vcf_refusal_lists_registered_ids(monkeypatch, tmp_path):
    pk = tmp_path / "core_test_data_hg38" / "phenopackets"
    pk.mkdir(parents=True)
    for pid in ("PMID_1_ACTB", "PMID_2_BRCA1"):
        (pk / f"{pid}_meta.yaml").write_text("x: 1\n")
    monkeypatch.setattr(core_test_data.workspace, "resources_root", lambda: tmp_path)
    r = core_test_data.phenopacket_to_vcf({}, "nope", str(tmp_path / "o.vcf"))
    assert r["code"] == "core_test_data.phenopacket_meta_missing"
    assert r["registered_phenopackets"] == ["PMID_1_ACTB", "PMID_2_BRCA1"]
    assert "PMID_1_ACTB" in r["error"] and "PMID_2_BRCA1" in r["error"]


def test_phenopacket_to_vcf_refusal_says_when_nothing_is_registered(monkeypatch, tmp_path):
    monkeypatch.setattr(core_test_data.workspace, "resources_root", lambda: tmp_path)
    r = core_test_data.phenopacket_to_vcf({}, "nope", str(tmp_path / "o.vcf"))
    assert r["code"] == "core_test_data.phenopacket_meta_missing"
    assert r["registered_phenopackets"] == [] and "add_phenopacket" in r["error"]


# ── env_freeze.py presence checks ─────────────────────────────────────────────

def _python_literal_in(probe: str) -> str:
    consts = [n.value for n in ast.walk(ast.parse(probe)) if isinstance(n, ast.Constant)]
    assert len(consts) == 1
    return consts[0]


def test_pip_presence_check_is_one_quoted_python_payload():
    argv = shlex.split(env_freeze._pip_presence_check(HOSTILE))
    assert argv[:2] == ["python", "-c"] and len(argv) == 3
    assert _python_literal_in(argv[2]) == HOSTILE


def test_conda_presence_check_quotes_every_name_splice():
    chk = env_freeze._conda_presence_check(HOSTILE)
    assert chk.startswith(f"command -v {shlex.quote(HOSTILE)} || ")
    shlex.split(chk)                                   # balanced — no unterminated quote
    tail = chk.rsplit(" || ", 1)[1]
    argv = shlex.split(tail)
    assert argv[:2] == ["python", "-c"] and _python_literal_in(argv[2]) == HOSTILE
    # ordinary names render without any quoting at all
    plain = env_freeze._conda_presence_check("python-louvain")
    assert plain.startswith("command -v python-louvain || ")
    assert plain.endswith('''python -c 'import importlib.metadata as _m; _m.distribution("python-louvain")\'''')


def test_r_presence_check_is_one_quoted_rscript_payload():
    argv = shlex.split(env_freeze._r_presence_check("bioconductor-de'seq"))
    assert argv[:2] == ["Rscript", "-e"] and len(argv) == 3
    assert argv[2] == ('q(status=as.integer(!(tolower("de\'seq") %in% '
                       'tolower(rownames(installed.packages())))))')


def test_unknown_install_type_refusal_lists_the_supported_types():
    r = env_freeze._map_install_spec({"name": "x", "type": "nope", "install_method": {}})
    assert r["code"] == "build.unknown_install_type"
    assert r["supported_types"] == list(env_freeze._CONTAINER_NATIVE_TYPES)
    for t in env_freeze._CONTAINER_NATIVE_TYPES:
        assert t in r["error"]


@pytest.mark.parametrize("t", env_freeze._CONTAINER_NATIVE_TYPES)
def test_every_listed_install_type_has_a_dispatch_branch(t):
    """The roster the refusal advertises must be the roster the dispatch honours: a type
    named as supported never comes back as unknown (whatever else its record lacks)."""
    r = env_freeze._map_install_spec(
        {"name": "x", "type": t, "install_method": {}},
        resolve_linux_asset=lambda *a, **k: {"found": False, "error": "stub"},
        sha256_of_url=lambda *a, **k: {"ok": False})
    assert r.get("code") != "build.unknown_install_type", r


# ── install_commands.py generators ────────────────────────────────────────────

@pytest.mark.parametrize("gen", [
    lambda: ic.release_binary(HOSTILE, f"https://x/{HOSTILE}.tar.gz", sha256="AB"),
    lambda: ic.release_binary(HOSTILE, f"https://x/{HOSTILE}", sha256="AB"),
    lambda: ic.local_artifact(HOSTILE, f"{HOSTILE}.zip", sha256="AB"),
    lambda: ic.jar(HOSTILE, f"https://x/{HOSTILE}.jar", java_flags=["-Dx=a b"]),
    lambda: ic.jar(HOSTILE, f"https://x/{HOSTILE}.zip"),
    lambda: ic.source(HOSTILE, "https://x/r", ref="v1", bin_path=HOSTILE),
    lambda: ic.script_repo(HOSTILE, "https://x/r", script_rel=f"bin/{HOSTILE}.py", interpreter="python"),
    lambda: ic.cargo(HOSTILE, binary_name=HOSTILE),
    lambda: ic.go(HOSTILE, "github.com/x/y", binary_name=HOSTILE),
    lambda: ic.pip_install_with_flags(HOSTILE, flags=["--no-binary", ":all:"]),
])
def test_generated_command_and_evidence_are_shell_balanced(gen):
    """Every line parses as shell — `bash -n` is a syntax check that runs nothing, and an
    unterminated quote fails it (shlex cannot be the oracle here: a `$(…)` nested inside
    double quotes is beyond it). The tool is named in the evidence as ONE token, and the
    install target is one token, never a bare splice of the name."""
    spec = gen()
    for line in (spec["command"], spec["evidence"]):
        r = subprocess.run(["bash", "-n", "-c", line], capture_output=True, text=True)
        assert r.returncode == 0, (line, r.stderr)
    assert any(HOSTILE in tok for tok in shlex.split(spec["evidence"]))
    if "/usr/local/bin/" in spec["command"]:
        assert f"/usr/local/bin/{shlex.quote(HOSTILE)}" in spec["command"]


def test_jar_wrapper_quotes_flags_and_jar_path_for_the_wrapper_shell(tmp_path):
    cmd = ic.jar("pic ard", "https://x/pic ard.jar", java_flags=["-Xmx2g", "-Dx=a b"])["command"]
    out = tmp_path / "wrapper"
    assert _run_sh(_printf_line(cmd, out)).returncode == 0
    assert out.read_text() == (
        '#!/bin/sh\nexec java -Xmx2g \'-Dx=a b\' -jar \'/opt/tools/pic ard/pic ard.jar\' "$@"\n')


def test_jar_zip_wrapper_takes_the_selected_jar_from_the_build_shell(tmp_path):
    cmd = ic.jar("exo", "https://x/exo.zip", java_flags=["-Xmx8g"])["command"]
    out = tmp_path / "wrapper"
    assert _run_sh(_printf_line(cmd, out), env={"JAR": "/opt/tools/exo/lib/exo-cli.jar"}).returncode == 0
    assert out.read_text() == '#!/bin/sh\nexec java -Xmx8g -jar /opt/tools/exo/lib/exo-cli.jar "$@"\n'


def test_script_repo_wrapper_quotes_the_entry_and_keeps_the_interpreter_prefix(tmp_path):
    cmd = ic.script_repo("my tool", "https://x/r", script_rel="bin/run.py", interpreter="python -u")["command"]
    out = tmp_path / "wrapper"
    assert _run_sh(_printf_line(cmd, out)).returncode == 0
    assert out.read_text() == '#!/bin/sh\nexec python -u \'/opt/tools/my tool/bin/run.py\' "$@"\n'


def test_ordinary_names_render_without_quotes():
    """shlex.quote leaves a safe token alone, so the common case reads exactly as before."""
    assert ic.perl_cpanm("Bio::DB::HTS")["evidence"] == "perl -MBio::DB::HTS -e1"
    assert ic.cargo("nanoq")["evidence"].startswith("nanoq --help ")
    j = ic.jar("picard", "https://x/picard.jar")["command"]
    assert "exec java -Xmx4g -jar /opt/tools/picard/picard.jar \"$@\"" in j
    assert j.endswith("chmod +x /usr/local/bin/picard")


def test_dq_literal_is_a_python_and_r_double_quoted_literal():
    lit = ic.dq_literal('a"b\\c')
    assert lit == '"a\\"b\\\\c"'
    assert ast.literal_eval(lit) == 'a"b\\c'


# ── freeze_from_image.py ──────────────────────────────────────────────────────

def test_self_reported_version_quotes_the_tool(monkeypatch):
    seen = []
    monkeypatch.setattr(freeze_from_image, "_run_in_image",
                        lambda image, platform, command, timeout=300: seen.append(command) or {"rc": 1, "out": ""})
    assert freeze_from_image._self_reported_version("img", "linux/amd64", HOSTILE) is None
    assert seen == [f"{shlex.quote(HOSTILE)} --version 2>&1"]


def test_local_image_tags_is_bounded_and_best_effort(monkeypatch):
    monkeypatch.setattr(freeze_from_image, "_sh",
                        lambda argv, timeout=300: {"rc": 0, "out": "b:2\n<none>:<none>\na:1\n\n", "err": ""})
    assert freeze_from_image._local_image_tags() == ["a:1", "b:2"]
    assert freeze_from_image._local_image_tags(limit=1) == ["a:1"]
    monkeypatch.setattr(freeze_from_image, "_sh",
                        lambda argv, timeout=300: {"rc": 127, "out": "", "err": "docker: not found"})
    assert freeze_from_image._local_image_tags() == []


def test_image_absent_refusal_lists_the_local_images(monkeypatch, tmp_path):
    monkeypatch.setattr(freeze_from_image, "_image_present", lambda image: False)
    monkeypatch.setattr(freeze_from_image, "_local_image_tags", lambda limit=50: ["quay.io/x/samtools:1.21"])
    r = freeze_from_image.freeze_from_image(
        image="nope:1", tools=[{"name": "t", "evidence": "t --version"}], name="n",
        env_cache=None, env_dir=tmp_path, pull_if_absent=False)
    assert r["code"] == "freeze_from_image.image_absent"
    assert r["local_images"] == ["quay.io/x/samtools:1.21"]
    assert "quay.io/x/samtools:1.21" in r["error"]


# ── remote `bash -lc` bodies: stage_apptainer / submit_workflow / acquire_data ──

def _bash(body: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", body], capture_output=True, text=True, timeout=30, **kw)


def test_seen_answers_as_test_e_does_and_looks_again_from_the_nearest_directory_there_is(tmp_path):
    """The login node mounts the cluster filesystem over NFS and keeps a lookup's "not
    there"; `seen` opens the nearest directory that exists before it says no, which
    makes the client re-read it. It answers exactly as `[ -e ]`, quotes and spaces
    travel, every walk up ends (at `/` or `.`), and a login profile's `set -e`
    survives a directory it may not open."""
    from agent.skills.snapshot import _SEEN_FN
    real = tmp_path / "it's a dir"
    (real / "sub").mkdir(parents=True)
    (real / "sub" / "f.txt").write_text("x")
    q = shlex.quote
    ran = _bash(_SEEN_FN + "; ".join([
        f"seen {q(str(real / 'sub' / 'f.txt'))} && echo A", f"seen {q(str(real / 'nope' / 'deeper' / 'f'))} || echo B",
        "seen '' || echo C", "seen relative/x || echo D", "seen / && echo E",
        f"fresh {q(str(real / 'nope' / 'deeper'))}; echo \"F=$d\""]))
    assert ran.stdout.split("\n")[:5] == ["A", "B", "C", "D", "E"], ran.stderr
    assert ran.stdout.splitlines()[5] == f"F={real}"
    shut = real / "shut"
    shut.mkdir(mode=0o100)                          # traverse-only: an open is refused
    try:
        guarded = _bash("set -e; " + _SEEN_FN + f"seen {q(str(shut / 'x'))} || echo MISSING; echo DONE")
    finally:
        shut.chmod(0o755)
    assert guarded.stdout.split() == ["MISSING", "DONE"], guarded.stderr


def test_the_bulk_checks_run_as_written_and_name_only_what_is_missing(tmp_path, monkeypatch):
    """remote_paths_exist and the index-prefix check, their remote bodies run here (on
    paths the safe-path rule admits)."""
    from agent.skills import run_production
    there = tmp_path / "data_dir" / "r1.fq"
    there.parent.mkdir()
    there.write_text("x")
    (tmp_path / "idx").mkdir()
    (tmp_path / "idx" / "chr22.1.ht2").write_text("x")

    real_run = subprocess.run

    def run_here(argv, **kw):                       # the ssh hop, run on this machine instead
        return real_run(["bash", "-c", _remote_argv(argv[-1])[2]], capture_output=True, text=True, timeout=30)
    monkeypatch.setattr(subprocess, "run", run_here)
    gone = str(tmp_path / "no_dir" / "r2.fq")
    res = cluster_jobs.remote_paths_exist({"host": "h"}, [str(there), gone])
    assert res["missing_paths"] == [gone], res
    pre = run_production._remote_prefixes_exist({"host": "h"}, [str(tmp_path / "idx" / "chr22"),
                                                                str(tmp_path / "idx" / "chr21")], timeout=30)
    assert pre == {"ok": False, "missing": [str(tmp_path / "idx" / "chr21")]}


def test_a_long_samplesheets_paths_are_checked_in_hops_that_each_fit_a_command_line(tmp_path, monkeypatch):
    """The whole remote script is one argument of the login node's command line, and
    Linux holds one argument to 128 KiB. Cut by count, four hundred paths of 180
    characters made a script of 150 KiB, and the launch failed on a samplesheet that
    was right. Pinned with fewer, longer names: the cut goes by what the checks weigh."""
    here = tmp_path / "d"
    here.mkdir()
    (here / "there.fq").write_text("x")
    gone = [f"{here}/{'long_run_name_' * 200}{n:03d}.fastq.gz" for n in range(60)]
    assert sum(2 * len(p) for p in gone) > 2 * 128 * 1024, "together, more than two command lines hold"
    paths = [*gone[:30], str(here / "there.fq"), *gone[30:]]

    scripts: list[str] = []
    real_run = subprocess.run

    def run_here(argv, **kw):
        scripts.append(argv[-1])
        return real_run(["bash", "-c", _remote_argv(argv[-1])[2]], capture_output=True, text=True, timeout=60)
    monkeypatch.setattr(subprocess, "run", run_here)
    res = cluster_jobs.remote_paths_exist({"host": "h"}, paths)
    assert res["missing_paths"] == gone, "every path is checked, in order, whichever hop carried it"
    assert len(scripts) > 2 and max(map(len, scripts)) < 128 * 1024
    assert sum(s.count(" || echo MISSING:") for s in scripts) == len(paths), "no path is checked twice or left out"

    scripts.clear()
    assert cluster_jobs.remote_paths_exist({"host": "h"}, [str(here / "there.fq")] * 3) == {
        "ok": True, "checked": [str(here / "there.fq")] * 3}
    assert len(scripts) == 1, "a short list is one hop"


def _remote_argv(cmd: str) -> list[str]:
    argv = shlex.split(cmd)
    assert argv[:2] == ["bash", "-lc"] and len(argv) == 3, cmd
    return argv


def test_a_long_samplesheets_missing_paths_are_counted_whole_and_listed_in_part(tmp_path):
    """A sheet written with the wrong root misses every path it names. The refusal says
    how many, and lists enough to see what is wrong with them."""
    from agent.skills import run_production as rp
    cap = rp._LISTED
    here = tmp_path / "here.fq"
    here.write_text("x")
    gone = [f"/wrong_root/run7/sample_{i:05d}_R1.fastq.gz" for i in range(cap + 900)]
    with pytest.raises(rp._Refusal) as e:
        rp._check_paths_local([str(here), *gone], [])
    r = e.value.result
    assert r["code"] == "run_production.inputs_missing" and r["missing_inputs"] == gone[:cap], r["error"]
    assert r["missing_inputs_count"] == cap + 900 and f"{cap + 900} bound path(s)" in r["error"]
    with pytest.raises(rp._Refusal) as e:
        rp._check_paths_local([str(here), *gone[:cap]], [str(tmp_path / "no_such_prefix")])
    few = e.value.result
    assert few["missing_inputs"] == [*gone[:cap], str(tmp_path / "no_such_prefix")][:cap]
    assert few["missing_inputs_count"] == cap + 1
    with pytest.raises(rp._Refusal) as e:
        rp._check_paths_local(gone[:3], [])
    assert e.value.result["missing_inputs"] == gone[:3] and "missing_inputs_count" not in e.value.result


def test_remote_sif_probe_body_is_one_quoted_argument(monkeypatch, tmp_path):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[-1])

        class P:
            stdout, returncode = "EXISTS\n", 0
        return P()
    monkeypatch.setattr(stage_apptainer.subprocess, "run", fake_run)
    sif = "/w/CLAUDE_CONTAINERS/it's a.sif"
    assert stage_apptainer._remote_sif_exists({"host": "hpc.example.invalid"}, sif) is True
    from agent.skills.snapshot import _SEEN_FN
    body = _remote_argv(seen[0])[2]
    assert body == "echo; " + _SEEN_FN + f"seen {shlex.quote(sif)} && echo EXISTS || echo MISSING"
    # the body itself runs: against a real file whose name carries the quote
    real = tmp_path / "it's a.sif"
    real.write_bytes(b"x")
    local = _SEEN_FN + f"seen {shlex.quote(str(real))} && echo EXISTS || echo MISSING"
    assert "EXISTS" in subprocess.run(["bash", "-c", local], capture_output=True, text=True).stdout


def test_sbatch_via_ssh_body_is_one_quoted_argument(monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[-1])

        class P:
            stdout, stderr, returncode = "4242\n", "", 0
        return P()
    monkeypatch.setattr(submit_workflow.subprocess, "run", fake_run)
    r = submit_workflow.sbatch_via_ssh({"host": "hpc.example.invalid", "user": "u"}, "/work/u/run",
                                       sbatch_args=("--dependency=afterok:41",))
    assert r["job_id"] == "4242"
    from agent.skills.snapshot import _SEEN_FN
    assert _remote_argv(r["sbatch_command"])[2] == \
        "echo; " + _SEEN_FN + "seen /work/u/run; cd /work/u/run && sbatch --parsable --dependency=afterok:41 launcher.sh"
    assert seen == [r["sbatch_command"]]


def test_cluster_probe_body_is_one_quoted_argument(monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv[-1])

        class P:
            stdout, stderr, returncode = "EXISTS=1\nSIZE=12\n", "", 0
        return P()
    monkeypatch.setattr(acquire_data.subprocess, "run", fake_run)
    path = "/data/ref dir/it's.fa"
    r = acquire_data._probe_cluster_path({"host": "hpc.example.invalid"}, path)
    assert r == {"exists": True, "is_dir": False, "size_bytes": 12, "sha256": None}
    from agent.skills.snapshot import _SEEN_FN
    body = _remote_argv(seen[0])[2]
    q, q_side = shlex.quote(path), shlex.quote(path + ".source.sha256")
    assert body == "echo; " + _SEEN_FN + (f"if seen {q}; then echo EXISTS=1; else echo EXISTS=0; fi; "
                    f"if [ -d {q} ]; then echo DIR=1; elif [ -e {q} ]; then du -sbD {q} 2>/dev/null | cut -f1 | "
                    f"sed \"s/^/SIZE=/\"; fi; "
                    f"if seen {q_side}; then head -n1 {q_side} | sed \"s/^/SHA=/\"; fi")


def test_the_run_dir_probe_reads_what_the_cluster_holds_and_the_rewrite_is_exact(tmp_path, monkeypatch):
    """The two remote helpers of a launch, run through bash on this machine: the probe
    reads which carried files are missing, the run's own texts exactly (with or
    without a last newline), and the run's jobs the scheduler still holds; the rewrite
    lands each file whole, whatever its quotes and lines."""
    import subprocess
    from agent.skills import run_production as rp
    run = tmp_path / "run1"
    run.mkdir()
    (run / "main.nf").write_text("x")
    (run / "params.yaml").write_text("a: 1\nnote: it's \"$HOME\" `x`\n")
    (run / "launcher.sh").write_text("#SBATCH --time=01:00:00")       # no last newline
    real = subprocess.run
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "squeue").write_text(f"#!/bin/sh\necho '77 PENDING {run}'\necho '78 RUNNING /elsewhere'\n")
    (bindir / "squeue").chmod(0o755)

    def fake_ssh(argv, **kw):
        return real(["bash", "-c", argv[-1]], capture_output=True, text=True,
                    env={"PATH": f"{bindir}:/usr/bin:/bin", "USER": "u", "HOME": str(tmp_path)})
    monkeypatch.setattr(rp.subprocess, "run", fake_ssh)
    env = {"host": "hpc.example.invalid", "user": "u"}
    state = rp._remote_run_dir_state(env, str(run), ["main.nf", "nextflow.config"], timeout=10)
    assert state["exists"] and state["missing"] == ["nextflow.config"] and state["live"] == ["77 PENDING"]
    assert state["entries"] == ["launcher.sh", "main.nf", "params.yaml"]
    assert state["texts"]["params.yaml"] == (run / "params.yaml").read_text()
    assert state["texts"]["launcher.sh"] == "#SBATCH --time=01:00:00"

    texts = {"params.yaml": "a: 2\nnote: it's \"$HOME\" `x` \\ %s\n", "launcher.sh": "#!/bin/bash\n# two\n"}
    rp._write_remote(env, str(run), texts, timeout=10)
    assert {rel: (run / rel).read_text() for rel in texts} == texts
    assert not list(run.glob("*.tmp"))
    # a refreshed script lands in a directory that was not there, executable as rendered
    rp._write_remote(env, str(run), {"bin/x.sh": "#!/bin/sh\necho x\n"}, timeout=10, modes={"bin/x.sh": 0o755})
    assert (run / "bin" / "x.sh").read_text() == "#!/bin/sh\necho x\n"
    assert (run / "bin" / "x.sh").stat().st_mode & 0o777 == 0o755


def _through_bash(monkeypatch, tmp_path, *, spoil=None) -> list[str]:
    """Run every ssh hop of `run_production` through bash on this machine and return the
    commands sent; `spoil(n, command)` may change the n-th before it runs."""
    import subprocess
    from agent.skills import run_production as rp
    real, sent = subprocess.run, []

    def fake_ssh(argv, **kw):
        sent.append(argv[-1])
        cmd = spoil(len(sent), argv[-1]) if spoil else argv[-1]
        return real(["bash", "-c", cmd], capture_output=True, text=True,
                    env={"PATH": "/usr/bin:/bin", "USER": "u", "HOME": str(tmp_path)})
    monkeypatch.setattr(rp.subprocess, "run", fake_ssh)
    return sent


def test_a_file_larger_than_one_command_is_written_in_pieces_and_lands_whole(tmp_path, monkeypatch):
    """One command line carries about 96 KB of a file (a Linux argument is at most
    128 KiB), and a pipeline's page can be larger. Such a file travels in pieces and is
    moved into place only whole; smaller files beside it travel as they always did."""
    from agent.skills import run_production as rp
    run = tmp_path / "run1"
    run.mkdir()
    (run / "pipeline.html").write_text("the page written before")
    (run / "pipeline.html.b64").write_text("pieces left by a write that did not finish")
    sent = _through_bash(monkeypatch, tmp_path)
    page = "".join(f"<p>row {n}: it's \"$HOME\" `x` \\ %s é 漢</p>\n" for n in range(6000))
    texts = {"a.txt": "small\n", "pipeline.html": page, "bin/z.sh": "#!/bin/sh\necho z\n"}
    assert len(page.encode()) > 2 * rp._WRITE_HOP_BYTES
    rp._write_remote({"host": "hpc.example.invalid", "user": "u"}, str(run), texts, timeout=30,
                     modes={"bin/z.sh": 0o755})
    assert {rel: (run / rel).read_text() for rel in texts} == texts
    assert (run / "bin" / "z.sh").stat().st_mode & 0o777 == 0o755
    assert sorted(p.name for p in run.rglob("*") if p.is_file()) == ["a.txt", "pipeline.html", "z.sh"], "nothing left beside"
    assert all(len(cmd) < 128 * 1024 for cmd in sent), "every command fits in one argument"
    pieces = -(-len(base64.b64encode(page.encode())) // rp._WRITE_HOP_BYTES)
    assert pieces >= 3 and len(sent) == 1 + pieces + 1 + 1, "the file before, the pieces, the move, the file after"


def test_pieces_that_do_not_add_up_to_the_file_are_not_moved_over_it(tmp_path, monkeypatch):
    """A piece that arrives changed must not become the file: what the pieces decode to
    is hashed where they were gathered, and the file there stays as it was."""
    from agent.skills import run_production as rp
    run = tmp_path / "run1"
    run.mkdir()
    (run / "pipeline.html").write_text("the page written before")
    page = "".join(f"<p>row {n}</p>\n" for n in range(12000))
    piece = base64.b64encode(page.encode()).decode()[:rp._WRITE_HOP_BYTES]
    other = base64.b64encode(b"x" * (rp._WRITE_HOP_BYTES * 3 // 4)).decode()
    _through_bash(monkeypatch, tmp_path, spoil=lambda n, cmd: cmd.replace(piece, other) if n == 1 else cmd)
    with pytest.raises(rp._Refusal) as stop:
        rp._write_remote({"host": "hpc.example.invalid", "user": "u"}, str(run), {"pipeline.html": page}, timeout=30)
    out = stop.value.result
    assert out["code"] == "run_production.config_write_failed" and out["rewritten"] == []
    assert "the pieces of pipeline.html did not add up to the file" in out["error"]
    assert (run / "pipeline.html").read_text() == "the page written before"
    assert [p.name for p in run.iterdir()] == ["pipeline.html"], "neither the pieces nor what they decoded to are left"


def _a_pipeline_with_scripts(tmp_path) -> tuple[Path, list[str]]:
    """A pipeline directory as the writer leaves one: its launcher and the scripts under
    bin/ executable, nothing else."""
    pdir = tmp_path / "pipelines" / "p"
    files = {"main.nf": "workflow {}\n", "launcher.sh": "#!/bin/bash\n", "bin/it's a script.py": "#!/usr/bin/env python3\n",
             "bin/merge.R": "#!/usr/bin/env Rscript\n", ".pipeline/pipeline.yaml": "name: p\n"}
    for rel, text in files.items():
        (pdir / rel).parent.mkdir(parents=True, exist_ok=True)
        (pdir / rel).write_text(text)
        (pdir / rel).chmod(0o755 if rel.endswith(".sh") or rel.startswith("bin/") else 0o644)
    (pdir / "bin/merge.R").chmod(0o750)
    return pdir, sorted(files)


def _a_wire_that_keeps_no_modes(monkeypatch, staging: Path) -> None:
    """`transfer.upload` as Globus makes it: the files arrive whole, each with the
    cluster's default mode. The run is assembled under `staging` before it is sent."""
    import shutil
    from agent.skills import transfer

    def upload(project_name, compute_env_name, local_path, remote_abs_path, access_path=None, timeout=600):
        shutil.copytree(local_path, remote_abs_path)
        for f in Path(remote_abs_path).rglob("*"):
            f.chmod(0o755 if f.is_dir() else 0o644)
        return {"remote_abs_path": remote_abs_path}
    monkeypatch.setattr(transfer, "upload", upload)
    staging.mkdir()
    monkeypatch.setattr(transfer, "staging_dir", lambda name: str(staging))


def _modes(run: Path, rels: list[str]) -> dict[str, int]:
    return {rel: (run / rel).stat().st_mode & 0o777 for rel in rels}


@pytest.mark.parametrize("held", [False, True], ids=["a new directory", "a directory that is there"])
def test_a_first_launch_leaves_the_scripts_executable_whatever_the_wire_kept(tmp_path, monkeypatch, held):
    """Globus carries no permission bits. A stage that runs its script by name, with no
    interpreter before it, needs the execute bit: the launch sets it where the files
    landed, from the pipeline directory, and gives no other file one."""
    from agent.skills import run_production as rp
    pdir, rels = _a_pipeline_with_scripts(tmp_path)
    _a_wire_that_keeps_no_modes(monkeypatch, tmp_path / "staging")
    sent = _through_bash(monkeypatch, tmp_path)
    run = tmp_path / "cluster" / "run1"
    if held:
        run.mkdir(parents=True)
        (run / "notes.txt").write_text("mine\n")
    else:
        run.parent.mkdir()
    out = rp._materialize_remote(project_name="demo", env={"host": "hpc.example.invalid", "user": "u"}, env_name="hpc",
                                 run_dir=str(run), pdir=pdir, rels=rels, reused=False,
                                 changed={"samples.csv": "sample\ns0\n"}, refresh=[],
                                 held=["notes.txt"] if held else None, access_path=None, timeout=30)
    assert out["reused"] is False and (run / "samples.csv").read_text() == "sample\ns0\n"
    assert _modes(run, rels) == {".pipeline/pipeline.yaml": 0o644, "bin/it's a script.py": 0o755, "bin/merge.R": 0o750,
                                 "launcher.sh": 0o755, "main.nf": 0o644}
    assert (run / "samples.csv").stat().st_mode & 0o111 == 0
    assert len(sent) == (2 if held else 1) and sent[-1].count("chmod ") == 2, "one hop, one chmod per mode"
    assert not (run / ".incoming").exists()


def test_the_hops_after_a_transfer_look_again_before_they_touch_what_it_wrote(tmp_path, monkeypatch):
    """A login node keeps a lookup's "not there" for a path another node wrote since (NFS):
    on a cluster, chmod was refused the run's files 20 s after Globus had put them in
    place. The hops that follow a transfer ask `seen` about every file they are about to
    touch, before they touch any."""
    from agent.skills import run_production as rp
    from agent.skills.snapshot import _SEEN_FN
    pdir, rels = _a_pipeline_with_scripts(tmp_path)
    _a_wire_that_keeps_no_modes(monkeypatch, tmp_path / "staging")
    sent = _through_bash(monkeypatch, tmp_path)
    run = tmp_path / "cluster" / "run1"
    run.mkdir(parents=True)
    (run / "notes.txt").write_text("mine\n")
    rp._materialize_remote(project_name="demo", env={"host": "hpc.example.invalid", "user": "u"}, env_name="hpc",
                           run_dir=str(run), pdir=pdir, rels=rels, reused=False, changed={}, refresh=[],
                           held=["notes.txt"], access_path=None, timeout=30)
    move, modes = (shlex.split(cmd)[-1].removeprefix("echo; ") for cmd in sent)
    q = shlex.quote
    assert move.startswith(_SEEN_FN) and modes.startswith(_SEEN_FN)
    looked, moved = move[len(_SEEN_FN):].split("cd ", 1)
    assert looked == "".join(f"seen {q(f'{run}/.incoming/{n}')} || :; " for n in [".pipeline", "bin", "launcher.sh", "main.nf"])
    assert moved.count("mv -n ") == 4
    looked, changed = modes[len(_SEEN_FN):].split("chmod ", 1)
    assert looked == "".join(f"seen {q(f'{run}/{rel}')} || :; " for rel in ["bin/merge.R", "bin/it's a script.py", "launcher.sh"])
    survives = _bash("set -e; " + _SEEN_FN + f"seen {q(str(run / 'nope'))} || :; echo DONE")
    assert survives.stdout.split() == ["DONE"], "a login profile's `set -e` does not end the hop at a file that is not there"


def test_a_relaunch_sets_the_bits_again_so_a_launch_that_stopped_before_them_is_put_right(tmp_path, monkeypatch):
    from agent.skills import run_production as rp
    pdir, rels = _a_pipeline_with_scripts(tmp_path)
    run = tmp_path / "cluster" / "run1"
    for rel in rels:                                   # as a first launch over such a wire left it
        (run / rel).parent.mkdir(parents=True, exist_ok=True)
        (run / rel).write_text((pdir / rel).read_text())
        (run / rel).chmod(0o644)
    sent = _through_bash(monkeypatch, tmp_path)
    out = rp._materialize_remote(project_name="demo", env={"host": "hpc.example.invalid", "user": "u"}, env_name="hpc",
                                 run_dir=str(run), pdir=pdir, rels=rels, reused=True, changed={}, refresh=[],
                                 held=None, access_path=None, timeout=30)
    assert out["reused"] is True and out["files_rewritten"] == []
    assert _modes(run, rels)["bin/it's a script.py"] == 0o755 and _modes(run, rels)["main.nf"] == 0o644
    assert len(sent) == 1, "nothing to rewrite: the one hop is the modes'"


def test_bits_that_cannot_be_set_stop_the_launch_and_say_which(tmp_path, monkeypatch):
    from agent.skills import run_production as rp
    run = tmp_path / "run1"
    (run / "bin").mkdir(parents=True)
    (run / "launcher.sh").write_text("#!/bin/bash\n")
    _through_bash(monkeypatch, tmp_path)
    with pytest.raises(rp._Refusal) as stop:
        rp._set_modes_remote({"host": "hpc.example.invalid", "user": "u"}, str(run),
                             {"launcher.sh": 0o755, "bin/gone.py": 0o755}, timeout=30)
    out = stop.value.result
    assert out["outcome"] == "broke" and out["code"] == "run_production.modes_not_set"
    assert "['bin/gone.py', 'launcher.sh']" in out["error"] and "gone.py" in out["error"].split("(rc=")[1]
    assert out["remedy"].startswith("nothing was launched; launch again")
    sent = _through_bash(monkeypatch, tmp_path)
    rp._set_modes_remote({"host": "hpc.example.invalid", "user": "u"}, str(run), {}, timeout=30)
    assert sent == [], "no script, no hop"


def test_a_value_reaches_nextflow_as_written():
    """Nextflow's YAML reader takes `1e-5` as a float and would hand the command
    `1.0E-5`, and `yes` as a boolean: both are quoted; an integer stays a number."""
    from agent.skills.pipeline_render_nextflow import params_yaml_line
    assert params_yaml_line("alpha", "1e-5") == "alpha: '1e-5'"
    assert params_yaml_line("frac", "0.5") == "frac: '0.5'"
    assert params_yaml_line("stranded", "yes") == "stranded: 'yes'"
    assert params_yaml_line("n", "1000") == "n: 1000"
    assert params_yaml_line("prd", "disease") == "prd: disease"


def test_walltime_lands_on_the_time_line_or_is_refused_naming_the_launcher():
    from agent.skills import run_production as rp
    got = rp._with_walltime("#!/bin/bash\n#SBATCH --time=2-00:00:00   # the manager\nrun\n", "12:00:00", "/w/run1/launcher.sh")
    assert got == "#!/bin/bash\n#SBATCH --time=12:00:00   # the manager\nrun\n"
    try:
        rp._with_walltime("#!/bin/bash\nrun\n", "12:00:00", "/w/run1/launcher.sh")
        raise AssertionError("a launcher without a time line must be refused")
    except rp._Refusal as e:
        assert "/w/run1/launcher.sh" in str(e)


def test_params_can_leave_an_option_empty():
    from agent.skills import run_production as rp
    text, effective = rp._with_params("# c\nxtaxon_ids: '9606'\nsamplesheet: samples.csv\n",
                                      {"xtaxon_ids": ""}, "/w/params.yaml")
    assert "\nxtaxon_ids: ''\n" in text and effective["xtaxon_ids"] == ""
