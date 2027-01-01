"""
pipeline_render_nextflow — the NEXTFLOW form of a pipeline record.

One pure function, `render_nextflow(record, env=None)`, turns a `PipelineRecord`
(built from a written description by `pipeline_description`) into the files of a
Nextflow DSL2 pipeline: strings in, `{relative path: content}` out, nothing read from
disk and nothing run. A refusal is a `ValueError` that names the remedy.

The file set
------------
  main.nf            one INLINE process per stage, in stage order, wired in `workflow {}`,
                     which opens by writing runs/<stamp>/params.json (every param as
                     resolved) and copying the samplesheet beside it, before any task runs
  nextflow.config    `local` (docker, local executor) and `slurm` (apptainer, SLURM
                     executor) profiles, each naming the image it runs — the docker tag
                     locally, the .sif on the cluster; per-stage resources; trace, report
                     and timeline under runs/<stamp>/, one directory per run
  params.yaml        the shared parameters with the description's values, the
                     samplesheet, the output directory and how outputs are published
                     there — nothing about WHERE the pipeline runs; that is
                     nextflow.config's
  samples.csv        `pipeline_record.render_samplesheet`, the ONE rendering; a CSV
                     cannot carry the leading comment the other files do (splitCsv
                     would read it as the header)
  launcher.sh        the manager job: `sbatch launcher.sh` on the cluster, its SLURM logs
                     moved under runs/<stamp>/ once the stamp exists. On a laptop the run
                     is one line, `RUN_LOCAL`, which pipeline.html shows
  bin/<script>       every script a stage runs, verbatim from the record;
                     params.yaml points at it (`bin/<script>`, relative to the run
                     directory) and the stage stages it like any other path input

The binding table — how a placeholder reaches a process script
--------------------------------------------------------------
The record spells a description's `{strand}` as `{STRAND}`, and a stage `align` as the
process `ALIGN`.
  shared value param         {STRANDED}      ->  ${params.stranded}
  shared path param          {GTF}           ->  ${gtf}          staged: `path gtf` <- file(params.gtf)
  shared prefix param        {HISAT2_INDEX}  ->  ${file(params.hisat2_index).name}
                                                 staged: `path hisat2_index_files`
                                                         <- files("${params.hisat2_index}*")
  per-sample path column     {READS}         ->  ${reads}        `path(reads)` inside the meta tuple
  per-sample value column    {SAMPLE}        ->  ${meta.sample}  (a row that stages no path
                                                 takes `val(meta)` alone: a tuple needs two)
  thread slot                {CPUS}          ->  ${task.cpus}    the stage's cpus request
                                                 (locally at most this machine's cpus)
  samplesheet slot           {SAMPLESHEET}   ->  ${samplesheet}  staged: `path samplesheet`
                                                 <- file(params.samplesheet)
  collected input            {COUNT_COUNTS}  ->  count_counts    staged: `path 'count_counts/*'` <-
                                                 every row's copy of the per-sample artifact, collected
  an earlier stage's file    {SAMPLE}.bam    ->  ${meta.sample}.bam   staged under its own name
  An index file the description names beside a path input (x.bam.bai, ref.fa.fai) is
  staged with it: `path(reads_index)` in the row's tuple, `path gtf_index` for a shared path.
  A prior stage's glob artifact (`*_fastqc.html`) is staged as a variable, under the
  files' own names; the command never names it.
  `bound_commands` is that table applied to a stage — the page's command column, so
  the page shows the line main.nf runs and never a paraphrase of it.

Channels
--------
`rows` emits one `tuple(meta, <path columns>...)` per samples.csv row (bare `meta`
when the sheet has no path column); `meta` holds `sample` plus every value column a
command binds (a column only a script reads through the samplesheet stays out). A
stage consuming artifacts from prior stages receives their `tuple(meta, path)` output
channels `.join()`ed on meta; one that also consumes a path column joins `rows` last
(projected to the columns it uses); one consuming only columns takes `rows`; one
consuming only the row identity takes `val(meta)`.

A COHORT stage has no meta: it runs once. Each of its collected inputs is the
producer's `(meta, path)` channel through `every_row`: the paths of every row in one
list, staged into one directory named after the placeholder — and nothing when a row
did not get that far, so the process runs over every row or not at all; an artifact
from another cohort stage is that stage's plain `path` channel; it publishes flat
under `params.outdir`.

What is refused: a `$`, a backslash or a `\"\"\"` in a command (the script
block is a Groovy triple-quoted string, which rewrites all three in transit); a stage,
param or artifact name that is not a safe token; a stage that names no image; a
script whose name is not a bare filename.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

import yaml

from agent.models.core_data import SLOT_RE, frozen_image_ref
from agent.skills import compute_access
from agent.skills.pipeline_record import (DEFAULT_STAGE_REQUEST, MANAGER_JOB_REQUEST,
                                          NEXTFLOW_QUEUE_SIZE, NEXTFLOW_SUBMIT_RATE, SCRIPT_DIR, PipelineParam,
                                          PipelineRecord, PipelineStage, placeholders,
                                          render_samplesheet)
from agent.skills.submit_workflow import _resolve_slurm_and_email
from agent.skills.workflow_render import (_GPU_PLACEMENT_HEADER_NOTE, _MEM_RE, _TIME_RE,
                                          _check_email, _check_module, _check_safe_token,
                                          _check_slurm, _nf_quote, _render_sbatch_header)

#: A Groovy identifier — a process name, a params key, an emit name, a staged-input name.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Names that match _IDENT_RE and still cannot be a staged-input or params name: Groovy's
#: keywords (`path package` does not compile), and the names every rendered process already
#: binds or reads (`meta`, `task`, `params`, `workflow`, `nextflow`, and `keep_inputs`, the
#: helper a process calls before its command), which an input of the same name would shadow.
RESERVED_NAMES = frozenset({
    "abstract", "as", "assert", "boolean", "break", "byte", "case", "catch", "char", "class",
    "const", "continue", "def", "default", "do", "double", "else", "enum", "extends", "false",
    "final", "finally", "float", "for", "goto", "if", "implements", "import", "in",
    "instanceof", "int", "interface", "long", "native", "new", "null", "package", "permits",
    "private", "protected", "public", "record", "return", "sealed", "short", "static",
    "strictfp", "super", "switch", "synchronized", "this", "threadsafe", "throw", "throws",
    "trait", "transient", "true", "try", "var", "void", "volatile", "while", "yield",
    "meta", "task", "params", "workflow", "nextflow", "keep_inputs",
})
#: An artifact as the record names it: a bare filename, a glob, or a templated name.
ARTIFACT_RE = re.compile(r"^[A-Za-z0-9_.\-*?{}]+$")
#: A script's file name under bin/: a bare filename, nothing a shell or a path would read.
SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")
#: A default that renders as a Groovy/YAML number and still reads back as the same
#: text. Integers only: a leading zero is an octal literal in Groovy and a decimal
#: loses its trailing zeros through YAML.
_INT_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_PLACEHOLDER_RE = SLOT_RE
_NOT_EXPRESSIBLE = ("which a Nextflow script block rewrites in transit; move that logic into a "
                    "script the stage calls")
_INDENT = "    "

STRICT_MODE_LINE = ("set -euo pipefail   # bash strict mode: stop at the first failing command, "
                    "an unset variable, or a failure inside a pipe")
_RUN_LINE = "nextflow run main.nf -profile {profile} -params-file params.yaml -resume"
#: How a run starts at each locus — the ONE spelling the launcher and the page share.
RUN_LOCAL = _RUN_LINE.format(profile="local")
RUN_HPC = "sbatch launcher.sh"
#: The launcher's own nextflow line: RUN_LOCAL on the slurm profile, with Nextflow's log
#: pointed into the run directory. `-log` is read before anything else, so the launcher
#: takes the stamp itself and hands it on as --run_stamp; the caller's arguments follow.
RUN_STAMP_LINE = "RUN_STAMP=$(date +%Y%m%d_%H%M%S)"
RUN_HPC_NEXTFLOW = (_RUN_LINE.format(profile="slurm").replace("nextflow run", 'nextflow -log "runs/$RUN_STAMP/nextflow.log" run', 1)
                    + ' --run_stamp "$RUN_STAMP" "$@"')
#: SLURM opens the manager's .out and .err beside launcher.sh as the job starts, before the
#: stamp exists; once it does, the launcher moves them under the run's records, where a
#: rename leaves an open file in place and the rest of the log lands with it. The names
#: follow the sbatch header's `%x-%j`; a log the sbatch line sent elsewhere is not found
#: and stays put, and outside SLURM the names are empty and nothing matches.
MANAGER_LOG_LINES = (
    'mkdir -p "runs/$RUN_STAMP"',
    'for f in "${SLURM_JOB_NAME:-}-${SLURM_JOB_ID:-}".{out,err}; do',
    '    if [ -e "$f" ]; then mv "$f" "runs/$RUN_STAMP/"; fi',
    'done',
)
#: The manager's two SLURM logs, as the run-records table names them.
MANAGER_LOG_NAMES = ("<pipeline>-<job id>.out", "<pipeline>-<job id>.err")
#: What a run leaves under runs/<stamp>/: each file, what it holds, and which rendered
#: file DEFINES it — params.yaml for the two the workflow writes as it opens (every param
#: as resolved, the samplesheet as read), nextflow.config for the three observers,
#: launcher.sh for Nextflow's own log (a laptop run keeps it at .nextflow.log unless
#: started with the same `-log`) and for the manager's two SLURM logs, which exist only
#: on a cluster (MANAGER_LOG_LINES moves them under the stamp). The workflow block, the
#: config, the launcher and the page name these from here.
RUN_RECORDS = (
    ("params.json", "every param as resolved; re-runs as `-params-file`", "params.yaml"),
    ("samples.csv", "a copy of the samplesheet as read", "params.yaml"),
    ("trace.txt", "every task: status, when, how long, cpu and memory, work dir, command", "nextflow.config"),
    ("report.html", "Nextflow's run report", "nextflow.config"),
    ("timeline.html", "Nextflow's timeline", "nextflow.config"),
    ("nextflow.log", "Nextflow's own log — through the launcher, or a laptop run started with `-log`",
     "launcher.sh"),
    (MANAGER_LOG_NAMES[0], "the manager job's SLURM log (a cluster run): what Nextflow printed; the launcher "
                           "moves it here once the stamp exists", "launcher.sh"),
    (MANAGER_LOG_NAMES[1], "the manager job's SLURM error log (a cluster run), moved here with the .out",
     "launcher.sh"),
)
RUN_RECORD_FILES = tuple(name for name, _, _ in RUN_RECORDS)
#: The trace's columns: which task, which SLURM job, how it ended, when, how long, what it
#: cost, where it ran. One line per task: `script` is left out because Nextflow writes it
#: over several lines, and the command is in the task's .command.sh and on the page.
TRACE_FIELDS = ("task_id,native_id,name,status,exit,submit,start,complete,realtime,%cpu,peak_rss,"
                "container,workdir")
#: The file Nextflow's wrapper makes in a task's work directory as the task starts: there
#: for every task that began, whatever became of it, and not for one that was never run.
TASK_BEGAN = ".command.begin"
#: THE RUN RECORDS — the standard of every rendered pipeline: two blocks, verbatim. The
#: config names the run (one stamp, a params entry because the strict config parser allows
#: no variables) and points Nextflow's three observers into runs/<stamp>/; the workflow
#: opens by writing the two files only the script can write at start — every param as
#: resolved and the samplesheet as read. One name, params.run_stamp, joins them, and
#: nothing else about a run's records lives anywhere else.
RUN_RECORD_CONFIG = f"""\
// One directory per run, runs/<stamp>/, named by its launch time and never overwritten:
// trace.txt (every task: status, when, how long, resources, work dir), then
// report.html and timeline.html at the end; main.nf adds params.json and the samplesheet
// as read, before any task runs; launcher.sh adds Nextflow's own log by taking the stamp
// first and passing it as --run_stamp, which wins over the one set here.
// (A params entry rather than a variable: the strict config parser allows no
// declarations beside config statements.)
params.run_stamp = new java.util.Date().format('yyyyMMdd_HHmmss')
trace {{
    enabled = true
    file = "runs/${{params.run_stamp}}/trace.txt"
    fields = '{TRACE_FIELDS}'
}}
report {{
    enabled = true
    file = "runs/${{params.run_stamp}}/report.html"
}}
timeline {{
    enabled = true
    file = "runs/${{params.run_stamp}}/timeline.html"
}}"""
#: The block's log line ends in a newline so Nextflow's own first banner line stays off it.
RUN_RECORD_BLOCK = """\
    // runs/<stamp>/: every param as resolved and the samplesheet as read, written before
    // any task runs; nextflow.config writes trace.txt, report.html and timeline.html there.
    // The stamp is left out of params.json so the file re-runs as -params-file.
    run_dir = file("runs/${params.run_stamp}")
    run_dir.mkdirs()
    file(params.samplesheet, checkIfExists: true).copyTo(run_dir.resolve('samples.csv'))
    run_dir.resolve('params.json').text = groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(params.findAll { k, v -> k != 'run_stamp' }))
    log.info "run records: runs/${params.run_stamp}/\\n"
"""
#: The two params every pipeline carries beside its own: (key, value) as params.yaml
#: and main.nf spell them. The page reads the same pair.
SAMPLESHEET_PARAM = ("samplesheet", "samples.csv")
OUTDIR_PARAM = ("outdir", "results")
PUBLISH_MODE_PARAM = ("publish_dir_mode", "copy")
#: What PUBLISH_MODE_PARAM says, in both files that set it.
_PUBLISH_MODE_NOTE = ("How outputs are published: copy, or link (a hard link, so no second copy on disk; "
                      "results/ and work/ must share a filesystem)")


# ── refusals ────────────────────────────────────────────────────────────────


def _check_command_expressible(stage: PipelineStage, command: str) -> None:
    """The script block is a Groovy triple-double-quoted string: `$` interpolates,
    a backslash starts an escape, `\"\"\"` ends the block. Each would reach the
    compute node as a different command from the written one, so all three refuse."""
    for needle, what in (('"""', 'a `"""`'), ("\\", "a backslash"), ("$", "a `$`")):
        if needle in command:
            raise ValueError(
                f"stage {stage.name}: the command {command!r} contains {what}, "
                f"{_NOT_EXPRESSIBLE}")


def _check_identifier(label: str, value: str, remedy: str) -> None:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise ValueError(f"{label} {value!r} is not a Groovy identifier (letters, digits, "
                         f"`_`, not starting with a digit); {remedy}")
    if value in RESERVED_NAMES:
        raise ValueError(f"{label} {value!r} is a Groovy keyword or a name every rendered process "
                         f"already uses, so main.nf would not compile or would shadow it; {remedy}")


def _check_artifact(stage: PipelineStage, artifact: str, known: set[str]) -> None:
    if not isinstance(artifact, str) or not artifact or not ARTIFACT_RE.fullmatch(artifact) \
            or ".." in artifact.split("/"):
        raise ValueError(
            f"stage {stage.name}: artifact {artifact!r} is not a bare filename or glob "
            f"(letters, digits, `_.-*?` and placeholders); name the stage's output as a bare "
            f"file name in the description")
    unknown = [p for p in placeholders(artifact) if p not in known]
    if unknown:
        raise ValueError(
            f"stage {stage.name}: artifact {artifact!r} names placeholder(s) {unknown} that "
            f"are not parameters of the record; declare them in the description")


def _check_record(record: PipelineRecord) -> None:
    _check_safe_token("record.name", record.name)
    if len(record.name) > 64:
        raise ValueError(f"record.name length {len(record.name)} > 64 (it is the SLURM "
                         f"job name); give the description a shorter name")
    if not record.stages:
        raise ValueError("the record has no stages; a description has at least one")
    known = {p.name for p in record.params}
    for p in record.params:
        _check_identifier(f"param {p.name}: params key", p.name.lower(),
                          "rename it in the description")
        if p.default is not None:
            try:
                _nf_quote(p.default)
            except ValueError:
                raise ValueError(
                    f"param {p.name}: default {p.default!r} contains a single quote or a "
                    f"newline and cannot be written into main.nf; give a value free of "
                    f"both") from None
    for s in record.stages:
        _check_identifier(f"stage {s.name}: process name", s.name,
                          "rename the stage in the description")
        if not (s.image or s.image_digest):
            raise ValueError(
                f"stage {s.name} names no image; its environment must be a frozen one")
        for c in s.commands:
            _check_command_expressible(s, c)
        for i in s.inputs:
            if i.origin in ("stage", "collect"):
                _check_artifact(s, i.artifact or i.name, known)
            if i.origin == "collect":
                _check_identifier(f"stage {s.name}: collected input {i.name}: staged directory", i.name.lower(),
                                  "rename the stage or its output in the description")
        for o in s.outputs:
            _check_artifact(s, o.artifact, known)
    for sc in record.scripts:
        if not SCRIPT_NAME_RE.fullmatch(sc.name):
            raise ValueError(
                f"script {sc.name!r} is not a bare filename (letters, digits, `_.-`); rename "
                f"the script")


# ── the render context ─────────────────────────────────────────────────────


def _slug(artifact: str) -> str:
    """An emit name: the artifact's literal parts as an identifier —
    `{SAMPLE}.counts.tsv` -> counts_tsv, `aligned.bam.bai` -> aligned_bam_bai."""
    s = _PLACEHOLDER_RE.sub("", artifact)
    s = re.sub(r"[^A-Za-z0-9_]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s or s[0].isdigit():
        s = "out_" + s
    return s


def _nf_memory(mem: str) -> str:
    """SLURM `32G` / `12000M` -> Nextflow `'32 GB'` / `'12000 MB'`."""
    if not isinstance(mem, str) or not _MEM_RE.fullmatch(mem):
        raise ValueError(f"mem={mem!r} must look like 6G / 45g / 12000M; size the stage "
                         f"with `mem: <N>G`")
    return f"'{mem[:-1]} {mem[-1].upper()}B'"


def _nf_time(t: str) -> str:
    """SLURM `HH:MM:SS` / `D-HH:MM:SS` / `D-` -> Nextflow's unit form (`'4h'`,
    `'1d 12h 30m'`). The colon form is SLURM's, not Nextflow's, so it is converted
    rather than quoted through."""
    if not isinstance(t, str) or not _TIME_RE.fullmatch(t):
        raise ValueError(f"time={t!r} must look like HH:MM:SS, D-HH:MM:SS, or D-; size the "
                         f"stage with `time: HH:MM:SS`")
    days, hms = (t.split("-", 1) + [""])[:2] if "-" in t else ("", t)
    h, m, s = (int(x) for x in hms.split(":")) if hms else (0, 0, 0)
    parts = [f"{int(days)}d" if days and int(days) else "", f"{h}h" if h else "",
             f"{m}m" if m else "", f"{s}s" if s else ""]
    return "'" + (" ".join(p for p in parts if p) or "0s") + "'"


class _RowFile:
    """One file position of a samples.csv row's tuple: a path column, or the index
    files staged beside one (`<column>_index`, never named in a command)."""

    def __init__(self, name: str, expr: str, placeholder: str):
        self.name, self.expr, self.placeholder = name, expr, placeholder


def _index_expr(base: str, ix) -> str:
    """The Groovy path of an index file beside the path `base`."""
    if ix.strip:
        return f"{base}.replaceFirst(/{re.escape(ix.strip)}$/, '{ix.add}')"
    return f"{base} + '{ix.add}'"


def _index_list(base: str, indexes) -> str:
    return "[" + ", ".join(f"file({_index_expr(base, ix)}, checkIfExists: true)" for ix in indexes) + "]"


class _Context:
    """Everything the five files share: the images (docker tag and .sif, per stage),
    the env's SLURM policy merged for the manager job, the module names, the emit
    slugs."""

    def __init__(self, record: PipelineRecord, env: Mapping):
        self.record = record
        self.env = dict(env)
        self.header = f"pipeline {record.name}, generated from its description " \
                      f"(.pipeline/pipeline.yaml) — edit params.yaml / samples.csv, not this file"
        self.script_of = {sc.param: sc.name for sc in record.scripts}
        # images, first-appearance order, keyed by digest (falling back to the ref)
        self.images: list[dict] = []
        self.image_of: dict[str, dict] = {}        # stage name -> its image
        for s in record.stages:
            key = s.image_digest or s.image
            hit = next((im for im in self.images if im["key"] == key), None)
            if hit is None:
                hit = {"key": key, "ref": s.image or s.image_digest, "digest": s.image_digest,
                       "sif_path": s.sif_path}
                self.images.append(hit)
            self.image_of[s.name] = hit
        # the env's SLURM policy, merged the way every job header is
        merged, email, _ = _resolve_slurm_and_email(dict(MANAGER_JOB_REQUEST), self.env)
        self.manager_slurm = _check_slurm(merged)
        self.email = _check_email(email or "")
        self.account = self.manager_slurm.get("account")
        self.cpu_partition = self.manager_slurm.get("partition")
        mods = compute_access.get_container_modules(self.env) if env else {}
        for k, v in mods.items():
            _check_module(k, v)
        self.apptainer_module = mods.get("apptainer_module")
        self.nextflow_module = mods.get("nextflow_module")
        # emit slugs, unique within a stage
        self.slugs: dict[tuple[str, str], str] = {}
        for s in record.stages:
            seen: set[str] = set()
            for o in s.outputs:
                base = _slug(o.artifact)
                slug, k = base, 2
                while slug in seen:
                    slug, k = f"{base}_{k}", k + 1
                seen.add(slug)
                self.slugs[(s.name, o.artifact)] = slug
        # the samplesheet's columns by placeholder
        cols = record.samplesheet.columns
        self.col_of = {c.placeholder: c.name for c in cols}
        self.path_cols: list[_RowFile] = []
        for c in cols:
            if c.value_kind not in ("path", "prefix"):
                continue
            self.path_cols.append(_RowFile(c.name, f"file(r.{c.name}, checkIfExists: true)", c.placeholder))
            if c.index_files:
                self.path_cols.append(_RowFile(f"{c.name}_index", _index_list(f"r.{c.name}", c.index_files),
                                               c.placeholder))
        # the values a command binds ride in meta; a column only a script reads through the
        # samplesheet (placeholder == name) stays in samples.csv alone
        self.value_cols = [c for c in cols if c.value_kind == "value" and c.name != "sample"
                           and c.placeholder != c.name]

    def param(self, name: str) -> PipelineParam:
        return self.record.param(name)

    # ── the binding table ──────────────────────────────────────────────────

    def binding(self, ph: str) -> str:
        """The Groovy expression a placeholder becomes inside a script block."""
        p = self.param(ph)
        low = p.name.lower()
        if p.kind == "cpus":
            return "${task.cpus}"
        if p.kind == "samplesheet":
            return "${" + low + "}"
        if p.kind == "per_sample":
            if ph not in self.col_of:
                raise ValueError(f"per-sample input {ph} has no samplesheet column")
            if p.value_kind == "value":
                return "${meta." + self.col_of[ph] + "}"
            return "${" + self.col_of[ph] + "}"
        if p.value_kind == "value":
            return "${params." + low + "}"
        if p.value_kind == "prefix":
            return "${file(params." + low + ").name}"
        return "${" + low + "}"

    def bind(self, stage: PipelineStage, text: str) -> str:
        """Bind every placeholder in a command or an artifact's name."""
        collected = {i.name: i.name.lower() for i in stage.inputs if i.origin == "collect"}

        def sub(m: re.Match) -> str:
            if m.group(1) in collected:
                return collected[m.group(1)]              # the staged directory, every row's copy inside
            try:
                return self.binding(m.group(1))
            except KeyError:
                raise ValueError(
                    f"stage {stage.name}: placeholder {{{m.group(1)}}} is not a parameter "
                    f"of the record") from None
        return _PLACEHOLDER_RE.sub(sub, text)

    def words(self, artifact: str) -> str:
        """An artifact as a comment names it: a placeholder becomes its samplesheet column
        (`{SAMPLE}.counts.tsv` -> `<sample>.counts.tsv`), so no placeholder reaches a file."""
        return _PLACEHOLDER_RE.sub(lambda m: f"<{self.col_of.get(m.group(1), m.group(1).lower())}>", artifact)

    def artifact_expr(self, stage: PipelineStage, artifact: str) -> str:
        """A `path(...)` argument for an artifact: single-quoted when literal,
        double-quoted when a per-sample placeholder is interpolated."""
        bound = self.bind(stage, artifact)
        return f"'{bound}'" if "$" not in bound else f'"{bound}"'


# ── main.nf ────────────────────────────────────────────────────────────────


def _param_comment(ctx: _Context, p: PipelineParam) -> str:
    kind = {"path": "a path", "prefix": "a prefix naming a family of files",
            "value": "a value"}[p.value_kind]
    bits = [f"{p.name.lower()} — {kind}"]
    if p.name in ctx.script_of:
        bits.append(f"a script, {SCRIPT_DIR}/{ctx.script_of[p.name]} beside this file — edit it there")
    if p.description:
        bits.append(p.description)
    if p.used_by:
        bits.append("used by " + ", ".join(p.used_by))
    return "; ".join(bits)


def _param_default_expr(p: PipelineParam) -> str:
    if p.default is None:
        return "null"
    if _INT_RE.fullmatch(p.default):
        return p.default
    return _nf_quote(p.default)


def _render_params_block(record: PipelineRecord, ctx: _Context) -> str:
    lines: list[str] = []
    for p in record.params:
        if p.kind != "shared":
            continue                                  # a samplesheet column, a thread slot or a sheet slot, not a param
        lines.append(f"// {_param_comment(ctx, p)}.")
        lines.append("// The default is the value the pipeline was proven with."
                     if p.name not in ctx.script_of else
                     "// The default is the script the pipeline was proven with, copied beside this file.")
        lines.append(f"params.{p.name.lower()} = {_param_default_expr(p)}")
    cols = ", ".join(c.name for c in record.samplesheet.columns)
    lines.append(f"// The samplesheet: one row per sample, columns {cols}.")
    lines.append(f"params.{SAMPLESHEET_PARAM[0]} = {_nf_quote(SAMPLESHEET_PARAM[1])}")
    lines.append("// Where published outputs land, one directory per sample, shared by every stage"
                 + ("; a cohort stage publishes flat into it." if any(s.scope == "cohort" for s in record.stages)
                    else "."))
    lines.append(f"params.{OUTDIR_PARAM[0]} = {_nf_quote(OUTDIR_PARAM[1])}")
    lines.append(f"// {_PUBLISH_MODE_NOTE}.")
    lines.append(f"params.{PUBLISH_MODE_PARAM[0]} = {_nf_quote(PUBLISH_MODE_PARAM[1])}")
    return "\n".join(lines)


def _stage_inputs(stage: PipelineStage, ctx: _Context) -> dict[str, list]:
    """The stage's inputs sorted into the four plumbing classes, record order kept."""
    arts = [i for i in stage.inputs if i.origin == "stage"]
    collects = [i for i in stage.inputs if i.origin == "collect"]
    sheets = [i for i in stage.inputs if i.origin == "samplesheet"]
    names = {i.name for i in stage.inputs if i.origin in ("param", "column")}
    params = [ctx.param(i.name) for i in stage.inputs if i.origin in ("param", "column")]
    shared_paths = [p for p in params if p.kind == "shared" and p.value_kind == "path"]
    prefixes = [p for p in params if p.kind == "shared" and p.value_kind == "prefix"]
    path_cols = [c for c in ctx.path_cols if c.placeholder in names]
    # the files a person edits in place, by the params that name them: the samplesheet a
    # stage reads as a file, and each script it calls
    edited = [SAMPLESHEET_PARAM[0] for _ in sheets[:1]] + [p.name.lower() for p in shared_paths
                                                           if p.name in ctx.script_of]
    return {"artifacts": arts, "collects": collects, "sheets": sheets, "shared_paths": shared_paths,
            "prefixes": prefixes, "path_cols": path_cols, "edited": edited}


def _producer_slug(stage: PipelineStage, inp, ctx: _Context) -> str:
    art = inp.artifact or inp.name
    slug = ctx.slugs.get((inp.from_stage or "", art))
    if slug is None:
        raise ValueError(
            f"stage {stage.name} consumes {art!r} from stage {inp.from_stage!r}, which does "
            f"not produce it")
    return slug


def _rows_expr(path_cols: list, ctx: _Context) -> str:
    """The rows channel as a stage consumes it: as-is when the stage uses every path
    column, projected to the ones it uses otherwise."""
    if [c.name for c in path_cols] == [c.name for c in ctx.path_cols]:
        return "rows"
    all_names = ", ".join(["meta"] + [c.name for c in ctx.path_cols])
    keep = ", ".join(["meta"] + [c.name for c in path_cols])
    return f"rows.map {{ {all_names} -> tuple({keep}) }}"


def _stage_call(stage: PipelineStage, ctx: _Context) -> tuple[str, Optional[str]]:
    """`STAGE(<args>)` and, when channels are joined, the comment explaining it."""
    io = _stage_inputs(stage, ctx)
    args: list[str] = []
    comment = None
    if stage.scope == "cohort":
        # once over every row: each collected input is its producer's channel through
        # every_row — the process runs when every row has emitted, and not when one did not;
        # a cohort artifact is its producer's plain path channel
        for i in io["collects"]:
            args.append(f"{_EVERY_ROW_FN}({i.from_stage}.out.{_producer_slug(stage, i, ctx)})")
        args += [f"{i.from_stage}.out.{_producer_slug(stage, i, ctx)}" for i in io["artifacts"]]
        if io["collects"]:
            what = " + ".join(f"every row's {ctx.words(i.artifact or i.name)} from {i.from_stage}" for i in io["collects"])
            comment = f"runs once, after {what}"
    else:
        chans = [f"{i.from_stage}.out.{_producer_slug(stage, i, ctx)}" for i in io["artifacts"]]
        items = [[i.artifact or i.name] for i in io["artifacts"]]
        if io["path_cols"]:
            chans.append(_rows_expr(io["path_cols"], ctx))
            items.append([c.name for c in io["path_cols"]])
        if chans:
            primary = chans[0] + "".join(f".join({c})" for c in chans[1:])
            if len(chans) > 1:
                shapes = ["(meta, " + ", ".join(it) + ")" for it in items]
                joined = ", ".join(x for it in items for x in it)
                comment = ".join() on meta: " + " + ".join(shapes) + f" -> (meta, {joined})"
        elif ctx.path_cols:
            primary = "rows.map { it[0] }"
        else:
            primary = "rows"
        args.append(primary)
    args += [f"file(params.{SAMPLESHEET_PARAM[0]}, checkIfExists: true)" for _ in io["sheets"]]
    for p in io["shared_paths"]:
        args.append(f"file(params.{p.name.lower()})")
        if p.index_files:
            args.append(_index_list(f"params.{p.name.lower()}", p.index_files))
    args += ['files("${params.' + p.name.lower() + '}*")' for p in io["prefixes"]]
    if io["edited"]:
        args.append(f"{_CHECKSUM_FN}([" + ", ".join(f"params.{n}" for n in io["edited"]) + "])")
    return f"{stage.name}({', '.join(args)})", comment


def _render_process(record: PipelineRecord, stage: PipelineStage, ctx: _Context) -> str:
    io = _stage_inputs(stage, ctx)
    n = len(record.stages)
    cohort = stage.scope == "cohort"
    head = [f"// stage {stage.index + 1} of {n} · {stage.tool} · image {stage.image_digest or stage.image}"]
    if cohort:
        froms = sorted({i.from_stage for i in io["collects"] if i.from_stage})
        head.append("// A cohort stage: runs ONCE, over every row"
                    + (f", after {', '.join(froms)} has finished for every sample; not at all when a "
                       f"sample failed on the way ({_EVERY_ROW_FN})" if froms else "") + ".")

    body: list[str] = []
    # Closures, not strings: a directive that names a task input must be evaluated
    # per task, and the strict parser refuses the string form outright.
    if not cohort:
        body.append("tag { meta.sample }")
    published = [o for o in stage.outputs if o.published]
    if published:
        # One results directory per row, shared by every stage. What the description
        # lists under `results` is published; when the stage writes more, `saveAs` keeps
        # to the output block's own names for it. Names are unique within a row by
        # construction (a description gives every output file its own name).
        # `overwrite: true` because Nextflow's default is false
        # on -resume: a stage re-executed after a parameter change must replace its
        # stale published copy. A cohort stage publishes flat: it has no row.
        base = '{ "${params.outdir}" }' if cohort else '{ "${params.outdir}/${meta.sample}" }'
        line = f"publishDir {base}, mode: params.{PUBLISH_MODE_PARAM[0]}, overwrite: true"
        if len(published) < len(stage.outputs):
            names = ", ".join(ctx.artifact_expr(stage, o.artifact) for o in published)
            line += f",\n{_INDENT * 2}saveAs: {{ f -> {_DECLARED_FN}(f, [{names}]) ? f : null }}"
        body.append(line)

    # inputs. A consumed artifact is staged under its own name: a glob as a variable,
    # because a pattern input renames what it stages (`*_fastqc.html` -> `1_fastqc.html`).
    def staged(i) -> str:
        art = i.artifact or i.name
        if not any(c in art for c in "*?"):
            return ctx.artifact_expr(stage, art)
        return _slug(art) if _slug(art) not in RESERVED_NAMES else f"{_slug(art)}_files"
    named = [staged(i) for i in io["artifacts"]] + [c.name for c in io["path_cols"]] \
        + [i.name.lower() for i in (*io["collects"], *io["sheets"])] \
        + [n for p in io["shared_paths"] for n in (p.name.lower(), *([f"{p.name.lower()}_index"] if p.index_files else []))] \
        + [f"{p.name.lower()}_files" for p in io["prefixes"]] \
        + [_CHECKSUM_INPUT for _ in io["edited"][:1]]
    clash = sorted({n for n in named if named.count(n) > 1})
    if clash:
        raise ValueError(f"stage {stage.name}: two inputs would be staged as {clash}; rename one "
                         f"of them in the description")
    ins: list[str] = []
    if cohort:
        for i in io["collects"]:
            ins.append(f"path '{i.name.lower()}/*'" + " " * max(1, 28 - len(i.name) - 9)
                       + f"// every row's {ctx.words(i.artifact or i.name)}, from {i.from_stage}, in one directory")
        ins += [f"path {staged(i)}" for i in io["artifacts"]]
    else:
        parts = ["val(meta)"]
        parts += [f"path({staged(i)})" for i in io["artifacts"]]
        parts += [f"path({c.name})" for c in io["path_cols"]]
        # a Nextflow tuple needs two elements: a stage that stages no path with its row
        # (a samplesheet of values only, its files from bin/ or shared params) takes the meta alone
        ins.append("tuple " + ", ".join(parts) if len(parts) > 1 else parts[0])
    ins += [f"path {i.name.lower()}" + " " * max(1, 28 - len(i.name) - 5)
            + "// the samplesheet itself, as this run read it" for i in io["sheets"]]
    for p in io["shared_paths"]:
        ins.append(f"path {p.name.lower()}")
        if p.index_files:
            ins.append(f"path {p.name.lower()}_index" + " " * max(1, 22 - len(p.name))
                       + f"// its index file(s), staged beside it for the tool to find")
    ins += [f"path {p.name.lower()}_files" for p in io["prefixes"]]
    if io["edited"]:
        # Nextflow keys a file input by path, size and (off the cluster) date, never by what
        # the file holds; this input is what the files a person edits in place hold.
        files = io["edited"]
        what = (f"{files[0]} holds" if len(files) == 1 else
                f"{', '.join(files[:-1])} and {files[-1]} hold")
        ins.append(f"val {_CHECKSUM_INPUT}" + " " * max(1, 28 - len(_CHECKSUM_INPUT) - 4)
                   + f"// what {what}: -resume runs this stage again after an edit")

    # outputs
    outs: list[str] = []
    for o in stage.outputs:
        slug = ctx.slugs[(stage.name, o.artifact)]
        expr = ctx.artifact_expr(stage, o.artifact)
        outs.append(f"path({expr}), emit: {slug}" if cohort else f"tuple val(meta), path({expr}), emit: {slug}")

    script = [ctx.bind(stage, c) for c in stage.commands]
    guard = _keep_inputs_call(stage, ctx)

    lines = head + [f"process {stage.name} {{"]
    lines += [_INDENT + b for b in body]
    if body:
        lines.append("")
    if ins:
        lines += [_INDENT + "input:"] + [_INDENT + i for i in ins] + [""]
    if outs:
        lines += [_INDENT + "output:"] + [_INDENT + o for o in outs] + [""]
    lines += [_INDENT + "script:"] + ([_INDENT + guard] if guard else []) + [_INDENT + '"""'] \
             + [_INDENT + s for s in script] + [_INDENT + '"""', "}"]
    return "\n".join(lines)


#: The helper a stage calls before its command when it reads files that keep their own
#: names (a samplesheet column's file, a param's file or family of files, a script, the
#: samplesheet), and how main.nf defines it. Nextflow links a task's inputs into the
#: directory the task runs in and a stage writes its outputs there by name, so an input
#: named like an output is written over through the link, where the file lives. A file
#: an earlier stage wrote cannot be: a description gives every output its own name.
_KEEP_INPUTS_FN = "keep_inputs"
_KEEP_INPUTS_DEF = "\n".join([
    f"// {_KEEP_INPUTS_FN}(inputs, outputs): a task's input files are linked into the directory it runs in, under",
    "// their own names, and the stage writes its outputs there by name. An input named like an output would be",
    "// written over, where it lives, through the link: such a run stops here, before the command runs.",
    f"def {_KEEP_INPUTS_FN}(List inputs, List outputs) {{",
    f"{_INDENT}def named = inputs.flatten().collect {{ it.name }}",
    f"{_INDENT}def hit = outputs.collect {{ it.toString() }}.find {{ it in named }}",
    f"{_INDENT}if (hit) error \"an input file is named ${{hit}}, and ${{hit}} is a file this stage writes: its command would \" +",
    f"{_INDENT * 2}\"write over the input where it lives. Rename the input file, or give the output another name in the description.\"",
    "}"])


def _keep_inputs_call(stage: PipelineStage, ctx: _Context) -> Optional[str]:
    """`keep_inputs([<the inputs that keep their own names>], [<the files the stage writes>])`,
    or None when the stage reads no such input or names no output outright (a pattern
    names what the tool chooses to write, which nothing here can know)."""
    io = _stage_inputs(stage, ctx)
    kept = [c.name for c in io["path_cols"]] + [i.name.lower() for i in io["sheets"]] \
        + [n for p in io["shared_paths"] for n in (p.name.lower(), *([f"{p.name.lower()}_index"] if p.index_files else []))] \
        + [f"{p.name.lower()}_files" for p in io["prefixes"]]
    written = [ctx.artifact_expr(stage, o.artifact) for o in stage.outputs
               if not any(c in o.artifact for c in "*?")]
    if not kept or not written:
        return None
    return f"{_KEEP_INPUTS_FN}([{', '.join(kept)}], [{', '.join(written)}])"


def _reads_the_sheet(record: PipelineRecord, ctx: _Context) -> bool:
    """Whether a stage takes the samplesheet as a file (a script of its own reads it)."""
    return any(_stage_inputs(s, ctx)["sheets"] for s in record.stages)


def _render_workflow_block(record: PipelineRecord, ctx: _Context) -> str:
    lines = ["workflow {"]
    # Refuse before any job is submitted when the slurm profile names no .sif: an empty
    # process.container would run every tool on the bare compute node instead, failing
    # one job at a time. Nextflow exposes the resolved container as workflow.container —
    # a string for one image, empty (falsy) when unset; with several images a map that
    # holds ONLY the processes whose container is set, so every stage is looked up by
    # name rather than the map's values scanned.
    digests = ", ".join(im["digest"] or im["ref"] for im in ctx.images)
    if len(ctx.images) == 1:
        empty = "!workflow.container"
    else:
        names = ", ".join(f"'{s.name}'" for s in record.stages)
        empty = (f"!(workflow.container instanceof Map ? [{names}].every {{ workflow.container[it] }} "
                 f": workflow.container)")
    lines.append(
        f"{_INDENT}if (workflow.profile.tokenize(',').contains('slurm') && {empty})"
        f"\n{_INDENT * 2}error \"nextflow.config, profile slurm: process.container is empty; set it "
        f"to the .sif built from image {digests}\"")
    if _reads_the_sheet(record, ctx):
        lines.append(f"{_INDENT}{_PLAIN_SHEET_FN}(file(params.{SAMPLESHEET_PARAM[0]}, checkIfExists: true))"
                     f"   // before anything reads it")
    # The launch record: what the run was given, written before any task runs so a run
    # killed hard still has it (RUN_RECORD_BLOCK, the standard of every rendered pipeline).
    lines.append(RUN_RECORD_BLOCK)
    meta = ", ".join(["sample: r.sample"] + [f"{c.name}: r.{c.name}" for c in ctx.value_cols])
    files = [c.expr for c in ctx.path_cols]
    item = f"tuple([{meta}], " + ", ".join(files) + ")" if files else f"[{meta}]"
    shape = "(meta, " + ", ".join(c.name for c in ctx.path_cols) + ")" if files else "meta"
    lines += [
        f"{_INDENT}rows = channel.fromPath(params.samplesheet, checkIfExists: true)",
        f"{_INDENT * 2}.splitCsv(header: true)",
        f"{_INDENT * 2}.map {{ r -> {item} }}   // one {shape} per samples.csv row",
        "",
    ]
    for s in record.stages:
        call, comment = _stage_call(s, ctx)
        lines.append(_INDENT + call + (f"   // {comment}" if comment else ""))
    lines.append("}")
    return "\n".join(lines)


#: The helper a stage's `saveAs` asks; main.nf defines it when a stage publishes part,
#: but not all, of what it writes.
_DECLARED_FN = "declared"
_DECLARED_DEF = "\n".join([
    f"// {_DECLARED_FN}(name, results): whether a file a stage wrote is one of the results it publishes;",
    "// `results` are the output block's own names, a pattern where the description gives one.",
    f"def {_DECLARED_FN}(String name, List results) {{",
    f"{_INDENT}results.any {{ r ->",
    f"{_INDENT * 2}if (r.toString() == name) return true",
    f"{_INDENT * 2}try {{ return java.nio.file.FileSystems.getDefault().getPathMatcher(\"glob:${{r}}\")"
    ".matches(java.nio.file.Path.of(name)) }",
    f"{_INDENT * 2}catch (java.util.regex.PatternSyntaxException e) {{ return false }}   // a name, not a glob",
    f"{_INDENT}}}",
    "}"])


#: The input a stage that reads the samplesheet or calls a script takes beside it, and the
#: helper main.nf defines to fill it. Nextflow reuses a task on -resume when its command, its
#: image and its inputs are the same, and it knows a file input by path and size (and by
#: date, which the slurm profile leaves out): an edit that keeps a file's size would leave
#: the stage's old result standing. samples.csv and the scripts in bin/ are the files a
#: person edits in place, so those are compared by what they hold.
_CHECKSUM_FN = "checksum_of"
_CHECKSUM_INPUT = "content_checksum"
_CHECKSUM_DEF = "\n".join([
    f"// {_CHECKSUM_FN}(files): one checksum of what the named files hold. A stage that reads the samplesheet or",
    "// calls a script takes it as an input, so -resume runs that stage again after an edit to one of them,",
    "// also an edit that leaves the file's size as it was.",
    f"def {_CHECKSUM_FN}(List files) {{",
    f"{_INDENT}files.collect {{ f -> file(f, checkIfExists: true).bytes.sha256() }}.join(' ')",
    "}"])


#: The helper that leaves the samplesheet as plain lines before anything reads it; main.nf
#: defines it when a stage reads the samplesheet as a file. Nextflow's own reader drops what
#: a spreadsheet adds (a byte-order mark, a carriage return ending each line); a script that
#: reads the file does not, and a `read` loop never sees a last row with no newline after it.
#: A launch through `run_production_pipeline` writes the run's samples.csv plain already
#: (`run_production._plain_sheet`); this is for the sheet a person writes and runs by hand.
#: Bytes are rewritten, never characters, so nothing else in the file can change.
_PLAIN_SHEET_FN = "plain_sheet"
_PLAIN_SHEET_DEF = "\n".join([
    f"// {_PLAIN_SHEET_FN}(sheet): the samplesheet, rewritten where it is as plain lines when a spreadsheet saved it",
    "// (a byte-order mark, Windows or old-Mac line endings, no newline after the last row), so a script that",
    "// reads the file finds the values Nextflow's own reader finds. A sheet that is plain already is not touched.",
    f"def {_PLAIN_SHEET_FN}(sheet) {{",
    f"{_INDENT}def held = new String(sheet.bytes, 'ISO-8859-1')   // one character per byte",
    f"{_INDENT}def marked = held.length() >= 3 && [0xEF, 0xBB, 0xBF] == (0..2).collect {{ held.codePointAt(it) }}",
    f"{_INDENT}def plain = (marked ? held.substring(3) : held).replace('\\r\\n', '\\n').replace('\\r', '\\n')",
    f"{_INDENT}if (plain && !plain.endsWith('\\n')) plain += '\\n'",
    f"{_INDENT}if (plain == held || held.indexOf(0) >= 0) return   // plain already, or no text this can read (UTF-16)",
    f"{_INDENT}try {{ sheet.bytes = plain.getBytes('ISO-8859-1') }}",
    f"{_INDENT}catch (IOException e) {{",
    f"{_INDENT * 2}error \"${{sheet}} was saved by a spreadsheet (a byte-order mark, carriage returns or no last newline) \" +",
    f"{_INDENT * 3}\"and cannot be rewritten here (${{e}}): save it as plain text with Unix line endings\"",
    f"{_INDENT}}}",
    f"{_INDENT}log.info \"${{sheet.name}}: rewritten as plain lines (it was saved by a spreadsheet)\\n\"",
    "}"])


#: What a cohort stage takes from a per-sample stage, and the helper main.nf defines to
#: gather it. A task that fails is set aside and every other sample runs on (nextflow.config,
#: errorStrategy), so a plain `.collect()` would hand a cohort stage the samples that got
#: through and it would publish a result over fewer samples than the samplesheet names.
#: The row count is read with the splitter `rows` is read with, so the two cannot disagree.
_EVERY_ROW_FN = "every_row"
_EVERY_ROW_DEF = "\n".join([
    f"// {_EVERY_ROW_FN}(files): what a cohort stage takes from a per-sample stage: every row's files, in one list.",
    "// Nothing when a row's task failed on the way, so a cohort stage runs over every row of the samplesheet",
    "// or not at all. To run it over fewer samples, launch with a samplesheet that leaves the others out.",
    f"def {_EVERY_ROW_FN}(files) {{",
    f"{_INDENT}def n_rows = file(params.{SAMPLESHEET_PARAM[0]}, checkIfExists: true).splitCsv(header: true).size()",
    f"{_INDENT}files.map {{ meta, f -> f }}.collect(flat: false).filter {{ it.size() == n_rows }}.map {{ it.flatten() }}",
    "}"])


def _render_main(record: PipelineRecord, ctx: _Context) -> str:
    n_cohort = sum(1 for s in record.stages if s.scope == "cohort")
    how = ("each stage run once per samples.csv row" if not n_cohort else
           f"{len(record.stages) - n_cohort} per-sample stage(s) run once per samples.csv row and "
           f"{n_cohort} cohort stage(s) run once over every row")
    parts = [
        f"// {ctx.header}",
        f"// {len(record.stages)} stage(s), {how}; every process runs its command as the "
        f"description states it, with the placeholders bound.",
        "",
        "nextflow.enable.dsl = 2",
        "",
        _render_params_block(record, ctx),
        "",
    ]
    if any(0 < sum(o.published for o in s.outputs) < len(s.outputs) for s in record.stages):
        parts += [_DECLARED_DEF, ""]
    if _reads_the_sheet(record, ctx):
        parts += [_PLAIN_SHEET_DEF, ""]
    if any(_stage_inputs(s, ctx)["edited"] for s in record.stages):
        parts += [_CHECKSUM_DEF, ""]
    if any(s.scope == "cohort" and _stage_inputs(s, ctx)["collects"] for s in record.stages):
        parts += [_EVERY_ROW_DEF, ""]
    if any(_keep_inputs_call(s, ctx) for s in record.stages):
        parts += [_KEEP_INPUTS_DEF, ""]
    for s in record.stages:
        parts += [_render_process(record, s, ctx), ""]
    parts.append(_render_workflow_block(record, ctx))
    return "\n".join(parts) + "\n"


# ── nextflow.config ────────────────────────────────────────────────────────


def _stage_blocks(record: PipelineRecord, lines_of) -> list[str]:
    """One `withName` block per stage that has lines in a profile's process scope."""
    out: list[str] = []
    for s in record.stages:
        lines = lines_of(s)
        if not lines:
            continue
        out.append(f"{_INDENT * 3}withName: '{s.name}' {{")
        out += [f"{_INDENT * 4}{x}" for x in lines]
        out.append(f"{_INDENT * 3}}}")
    return out


def _local_stage_lines(stage: PipelineStage, ctx: _Context) -> list[str]:
    """A stage on this machine: its own image when the pipeline has several, and its
    cpus — capped at this machine's by the profile's resourceLimits — but never the
    cluster's memory or time, which a laptop could not meet."""
    out = []
    if len(ctx.images) > 1:
        im = ctx.image_of[stage.name]
        out.append(f"container = {_nf_quote(_local_image(im))}   // {im['ref']}")
    if stage.resources.cpus is not None:
        out.append(f"cpus = {int(stage.resources.cpus)}"
                   + ("   // the thread count the command runs with, through task.cpus"
                      if stage.resources.threads_slot else ""))
    return out


def _slurm_stage_lines(stage: PipelineStage, ctx: _Context) -> list[str]:
    """A stage on the cluster: its .sif when the pipeline has several, its request,
    and its GPU placement."""
    out = _sif_lines(ctx.image_of[stage.name], ctx) if len(ctx.images) > 1 else []
    out += _sizing_lines(stage)
    if stage.resources.gpus > 0:
        out += _gpu_lines(stage, ctx)
    return out


def _fully_sized(stage: PipelineStage) -> bool:
    r = stage.resources
    return r.cpus is not None and r.mem is not None and r.time is not None


def _sizing_lines(stage: PipelineStage) -> list[str]:
    r = stage.resources
    out = []
    if r.cpus is not None:
        line = f"cpus = {int(r.cpus)}"
        if r.threads_slot:
            line += "   // the thread count the command runs with, through task.cpus"
        out.append(line)
    if r.mem is not None:
        out.append(f"memory = {_nf_memory(r.mem)}")
    if r.time is not None:
        out.append(f"time = {_nf_time(r.time)}")
    return out


def _gpu_lines(stage: PipelineStage, ctx: _Context) -> list[str]:
    """A GPU stage's SLURM placement: the same job-then-env merge every header gets,
    `--gres` + `--qos` + `--account` through clusterOptions (withName replaces the
    profile-wide clusterOptions, so the account rides along), `--nv` for apptainer."""
    r = stage.resources
    req: dict[str, Any] = {"gpus": int(r.gpus)}
    merged, _, placement = _resolve_slurm_and_email(req, ctx.env)
    opts = [f"--gres=gpu:{int(r.gpus)}"]
    if merged.get("qos"):
        _check_safe_token("slurm.qos", merged["qos"])
        opts.append(f"--qos={merged['qos']}")
    if merged.get("account"):
        opts.append(f"--account={merged['account']}")
    out = []
    note = _GPU_PLACEMENT_HEADER_NOTE.get(placement["state"])
    if note:
        out.append("// " + note[2:])
    if merged.get("partition"):
        out.append(f"queue = '{merged['partition']}'")
    out.append(f"clusterOptions = '{' '.join(opts)}'")
    out.append("containerOptions = '--nv'")
    return out


def _sif_lines(im: dict, ctx: _Context) -> list[str]:
    """The slurm profile's container for one image: the path `stage_apptainer_image`
    writes in the named cluster's container zone, with a comment that staging is not
    recorded here, or an empty value that says so; the workflow refuses to start on it
    rather than running the tools on the bare node."""
    digest = im["digest"] or im["ref"]
    if im.get("sif_path"):
        where = f" on {ctx.record.compute_env}" if ctx.record.compute_env else ""
        return [f"// the .sif built from image {digest}: the path stage_apptainer_image writes{where}.",
                "// Staging is not recorded here: run stage_apptainer_image before sbatch launcher.sh unless it is there.",
                f"container = {_nf_quote(im['sif_path'])}"]
    return [f"// SET ME: the .sif built from image {digest}. Build with compute_env= naming the cluster,",
            "// or paste the path stage_apptainer_image reports.",
            "container = ''"]


def _local_image(im: dict) -> str:
    """What the local profile hands docker: an immutable handle. A ref already pinned
    by digest (`repo@sha256:…`) is used as it is; otherwise the image id the frozen
    environment records, which docker runs directly and which no later `docker tag`, rebuild or
    cleanup of a `:latest` tag can move. The tag stays in the comment, for the reader."""
    return frozen_image_ref(im.get("ref") or "", im.get("digest") or "")


def _render_config(record: PipelineRecord, ctx: _Context) -> str:
    L: list[str] = [f"// {ctx.header}", ""]
    # Each profile names the image it runs, so params.yaml carries nothing about WHERE.
    L += ["profiles {", f"{_INDENT}local {{", f"{_INDENT * 2}docker.enabled = true",
          f"{_INDENT * 2}// A task writes only into its own working directory. Docker is handed the folder that",
          f"{_INDENT * 2}// holds everything a task reads (the one its inputs and this directory share, which",
          f"{_INDENT * 2}// can be your home directory), and with this it is handed read-only.",
          f"{_INDENT * 2}docker.writableInputMounts = false",
          f"{_INDENT * 2}process {{", f"{_INDENT * 3}executor = 'local'"]
    if len(ctx.images) == 1:
        im = ctx.images[0]
        L.append(f"{_INDENT * 3}// the frozen image by its immutable id; docker knows it here as {im['ref']}")
        L.append(f"{_INDENT * 3}container = {_nf_quote(_local_image(im))}")
    L.append(f"{_INDENT * 3}resourceLimits = [cpus: Runtime.runtime.availableProcessors()]"
             f"   // no request beyond this machine's cpus")
    L += _stage_blocks(record, lambda s: _local_stage_lines(s, ctx))
    L += [f"{_INDENT * 2}}}", f"{_INDENT}}}", f"{_INDENT}slurm {{",
          f"{_INDENT * 2}apptainer.enabled = true",
          f"{_INDENT * 2}apptainer.autoMounts = true",
          f"{_INDENT * 2}apptainer.runOptions = '--cleanenv'       // the image's own environment, "
          f"never the login node's",
          f"{_INDENT * 2}// Throughput: at most {NEXTFLOW_QUEUE_SIZE} jobs queued or running at once, submitted at no",
          f"{_INDENT * 2}// more than 100 a minute — one pipeline never floods the scheduler or pins a user's",
          f"{_INDENT * 2}// whole job allowance. Raise or lower them here, per pipeline.",
          f"{_INDENT * 2}executor.queueSize = {NEXTFLOW_QUEUE_SIZE}",
          f"{_INDENT * 2}executor.submitRateLimit = '{NEXTFLOW_SUBMIT_RATE}'",
          f"{_INDENT * 2}// work/ lives beside main.nf. It is the heavy directory: point it at scratch when",
          f"{_INDENT * 2}// this filesystem is quota-bound.",
          f"{_INDENT * 2}// workDir = '/path/on/scratch/{ctx.record.name}/work'",
          f"{_INDENT * 2}process {{", f"{_INDENT * 3}executor = 'slurm'"]
    if len(ctx.images) == 1:
        L += [f"{_INDENT * 3}{c}" for c in _sif_lines(ctx.images[0], ctx)]
    L += [f"{_INDENT * 3}// -resume knows an input file by its path and size, not by its date: a shared filesystem",
          f"{_INDENT * 3}// does not keep one date for a file on every node. So a data file replaced in place by one",
          f"{_INDENT * 3}// of the same size is not noticed: take -resume out of launcher.sh for that one run."]
    if any(_stage_inputs(s, ctx)["edited"] for s in record.stages):
        L.append(f"{_INDENT * 3}// The samplesheet and the scripts are known by what they hold (main.nf, {_CHECKSUM_FN}).")
    L.append(f"{_INDENT * 3}cache = 'lenient'")
    if ctx.apptainer_module:
        L.append(f"{_INDENT * 3}beforeScript = 'module load {ctx.apptainer_module}'")
    if ctx.cpu_partition:
        L.append(f"{_INDENT * 3}queue = '{ctx.cpu_partition}'")
    if ctx.account:
        L.append(f"{_INDENT * 3}clusterOptions = '--account={ctx.account}'")
    # The cluster's sizing lives here, never in the local profile: a stage sized for a
    # compute node (128 cpus) would not run on a laptop.
    if not all(_fully_sized(s) for s in record.stages):
        d = DEFAULT_STAGE_REQUEST
        L += [f"{_INDENT * 3}// DEFAULT request — not sized for your data",
              f"{_INDENT * 3}cpus = {int(d['cpus'])}",
              f"{_INDENT * 3}memory = {_nf_memory(str(d['mem']))}",
              f"{_INDENT * 3}time = {_nf_time(str(d['time']))}"]
    L += _stage_blocks(record, lambda s: _slurm_stage_lines(s, ctx))
    L += [f"{_INDENT * 2}}}", f"{_INDENT}}}", "}", ""]

    L += ["process {",
          f"{_INDENT}// A stage's command runs under bash strict mode: it stops at the first failing command, at an",
          f"{_INDENT}// unset variable, and at a failure on the left of a pipe. Without pipefail a stage that runs",
          f"{_INDENT}// `tool | gzip > out.gz` ends clean when the tool failed, and publishes an empty file.",
          f"{_INDENT}shell = ['/bin/bash', '-euo', 'pipefail']",
          f"{_INDENT}// A sample that fails stops only itself: its own later stages are not run and every other",
          f"{_INDENT}// sample runs to the end. Launch again once it is put right: -resume runs the tasks that",
          f"{_INDENT}// failed and what follows them, and nothing that finished.",
          f"{_INDENT}// A task that never started stops the run instead: the scheduler refused its job (a request",
          f"{_INDENT}// no node can meet, a partition or account it does not know, a job limit), or the job was",
          f"{_INDENT}// cancelled or lost while it waited in the queue. No sample caused that. What is running",
          f"{_INDENT}// finishes, nothing more is submitted, and the run's log carries the scheduler's own words.",
          f"{_INDENT}// Set aside like a failed sample, a refused task leaves Nextflow waiting for it until the",
          f"{_INDENT}// manager job's time limit. {TASK_BEGAN} is what a task writes as it starts.",
          f"{_INDENT}errorStrategy = {{ task.workDir?.resolve('{TASK_BEGAN}')?.exists() ? 'ignore' : 'finish' }}",
          "}",
          "// A run in which a task failed ends as a failed run, not as a clean one.",
          "workflow.failOnIgnore = true", ""]

    L.append(RUN_RECORD_CONFIG)
    return "\n".join(L) + "\n"


# ── params.yaml ────────────────────────────────────────────────────────────


def _yaml_line(key: str, value: Any) -> str:
    return yaml.safe_dump({key: value}, default_flow_style=False, width=10 ** 6,
                          allow_unicode=True).rstrip("\n")


#: What Nextflow's YAML reader (SnakeYAML) takes as a float — `1e-5` included, which
#: PyYAML leaves a string — and would hand the command respelled (`1.0E-5`).
_NF_FLOAT_RE = re.compile(r"^[-+]?(\.[0-9]+|[0-9_]+(\.[0-9_]*)?)([eE][-+]?[0-9]+)?$")


def params_yaml_line(key: str, value: str) -> str:
    """One params.yaml line that Nextflow reads back as the value written: an integer
    as a number; a float-shaped value (`1e-5`) or a word YAML would take as something
    else (`yes`) quoted, so the command gets the text, never a respelling."""
    if _INT_RE.fullmatch(value):
        return _yaml_line(key, int(value))
    if _NF_FLOAT_RE.fullmatch(value):
        return f"{key}: '{value}'"
    return _yaml_line(key, value)


def _render_params_yaml(record: PipelineRecord, ctx: _Context) -> str:
    L = [f"# pipeline {record.name}, generated from its description (.pipeline/pipeline.yaml) — "
         f"edit this file and samples.csv, not main.nf",
         "# Every value is what the pipeline was proven with. WHERE the pipeline runs — which",
         "# image, on which machine — is nextflow.config's business, never this file's."]
    for p in record.params:
        if p.kind != "shared":
            continue                                  # a samplesheet column or a thread slot
        L.append(f"# {_param_comment(ctx, p)}")
        L.append(params_yaml_line(p.name.lower(), p.default or ""))
    cols = ", ".join(c.name for c in record.samplesheet.columns)
    L.append(f"# The samplesheet: one row per sample, columns {cols}.")
    L.append(_yaml_line(*SAMPLESHEET_PARAM))
    L.append("# Where published outputs land.")
    L.append(_yaml_line(*OUTDIR_PARAM))
    L.append(f"# {_PUBLISH_MODE_NOTE}.")
    L.append(_yaml_line(*PUBLISH_MODE_PARAM))
    return "\n".join(L) + "\n"


# ── the launchers ──────────────────────────────────────────────────────────


def _render_launcher(record: PipelineRecord, ctx: _Context) -> str:
    """The cluster launcher: `cd` into the pipeline directory, then `sbatch launcher.sh`.
    SLURM starts the job in the directory sbatch was run from, so there is no `cd`."""
    L = ["#!/usr/bin/env bash",
         f"# {ctx.header}",
         "# The manager job: it submits one job per stage and sample, and does none of the work.",
         _render_sbatch_header(record.name, ctx.manager_slurm, ctx.email).rstrip("\n"),
         "",
         STRICT_MODE_LINE,
         ""]
    if ctx.apptainer_module and ctx.nextflow_module:
        L += [f"module load {ctx.apptainer_module} {ctx.nextflow_module}"]
    elif ctx.env:
        L += ["# The env declares no apptainer_module / nextflow_module: make apptainer and",
              "# nextflow available before `sbatch launcher.sh`."]
    else:
        L += ["# Built without a compute env: make apptainer and nextflow available before",
              "# `sbatch launcher.sh`."]
    L += ["",
          "# Nextflow keeps its own files under NXF_HOME, which defaults to $HOME; compute nodes",
          "# may not be able to write there, so it lives inside this directory.",
          'export NXF_HOME="$PWD/.nextflow_home"',
          "",
          "# One directory per run, runs/<stamp>/. The stamp is taken here rather than in",
          "# nextflow.config so Nextflow's own log can join the run records: -log is read before",
          "# anything else, and --run_stamp hands the same stamp to nextflow.config and main.nf.",
          RUN_STAMP_LINE,
          "# SLURM opened this job's .out and .err beside launcher.sh, before the stamp existed. Moved",
          "# under the run's records they keep filling: a rename leaves an open file in place.",
          *MANAGER_LOG_LINES,
          "",
          "# -resume re-runs only the stages whose inputs or parameters changed; drop it for a",
          "# fresh run. Each run leaves its own runs/<timestamp>/ (params.json, samples.csv, trace.txt,",
          "# report.html, timeline.html, nextflow.log, this job's .out and .err), never overwritten.",
          '# "$@" forwards whatever follows launcher.sh on the sbatch line to Nextflow: a value there',
          "# wins over params.yaml for that one run only (sbatch launcher.sh --<param> <value>); to",
          "# change what this directory runs, edit params.yaml.",
          RUN_HPC_NEXTFLOW,
          "",
          "# Work directories are never cleaned for you. Once the published outputs are where",
          "# you want them:  nextflow clean -f"]
    return "\n".join(L) + "\n"


# ── the one entry point ────────────────────────────────────────────────────


def form_problems(record: PipelineRecord) -> list[str]:
    """Every stage sizing the Nextflow files cannot carry, in one list — so a caller who
    wrote `mem: '8 GB'` and `time: '2h'` hears about both at once, not one per render."""
    problems: list[str] = []
    for s in record.stages:
        for field, conv in (("mem", _nf_memory), ("time", _nf_time)):
            value = getattr(s.resources, field, None)
            if value is None:
                continue
            try:
                conv(value)
            except ValueError as e:
                problems.append(f"stage {s.name}: {e}")
    return problems


def render_nextflow(record: PipelineRecord, *, env: Optional[dict] = None) -> dict[str, str]:
    """Render the Nextflow files of `record`: `{relative path: content}` for main.nf,
    nextflow.config, params.yaml, samples.csv and launcher.sh. `env` is a compute-env
    block from projects_access.yaml; it supplies the SLURM policy (account, partitions,
    qos), the notification email and the Lmod module names. Without it the files
    render for a cluster with no policy. Raises ValueError, naming the remedy, on
    anything the files cannot carry."""
    _check_record(record)
    problems = form_problems(record)
    if problems:
        raise ValueError("; ".join(problems))
    ctx = _Context(record, env or {})
    files = {
        "main.nf": _render_main(record, ctx),
        "nextflow.config": _render_config(record, ctx),
        "params.yaml": _render_params_yaml(record, ctx),
        "samples.csv": render_samplesheet(record),
        "launcher.sh": _render_launcher(record, ctx),
    }
    for sc in record.scripts:
        files[f"{SCRIPT_DIR}/{sc.name}"] = sc.content
    return files


def bound_commands(record: PipelineRecord, stage: PipelineStage) -> list[str]:
    """The script lines main.nf runs for `stage`: its commands through the binding
    table. What the page's command column shows, so it can never paraphrase."""
    ctx = _Context(record, {})
    return [ctx.bind(stage, c) for c in stage.commands]


def run_lines(record: PipelineRecord, locus: str) -> list[str]:
    """How a run starts at a locus: `RUN_LOCAL` on a laptop, `RUN_HPC` on the cluster."""
    if locus == "local":
        return [RUN_LOCAL]
    if locus == "hpc":
        return [RUN_HPC]
    raise ValueError(f"locus must be 'local' or 'hpc', got {locus!r}")


__all__ = ["render_nextflow", "bound_commands", "run_lines", "RESERVED_NAMES", "ARTIFACT_RE", "SCRIPT_NAME_RE",
           "RUN_LOCAL", "RUN_HPC", "RUN_HPC_NEXTFLOW",
           "RUN_STAMP_LINE", "MANAGER_LOG_LINES", "MANAGER_LOG_NAMES",
           "STRICT_MODE_LINE", "SAMPLESHEET_PARAM", "OUTDIR_PARAM", "RUN_RECORDS", "RUN_RECORD_FILES",
           "RUN_RECORD_CONFIG", "RUN_RECORD_BLOCK", "TASK_BEGAN"]
