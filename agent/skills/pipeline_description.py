"""
pipeline_description — a pipeline as its author writes it, and the record built from it.

The description is the whole statement of a pipeline. Nothing in it is inferred from a
run: which inputs differ per sample, which stage reads which file, what is a result —
each is written down, and `check` answers every mistake in it at once.

    name: rnaseq_counts
    about: gene-level counts from single-end reads            # optional, here and on any param or stage
    samples:
      columns: {r1: file, strand: value}                     # besides `sample`, the row key
      rows:                                                  # the rows the pipeline is proven on
        - {sample: SRR1039508, r1: /data/a.fastq.gz, strand: "no"}
        - {sample: SRR1039509, r1: /data/b.fastq.gz, strand: "no"}
    params:                                                  # one value for every sample
      index: {prefix: /refs/chr22}                           # a family of files, /refs/chr22*
      gtf:   {file: /refs/chr22.gtf}                         # a file or a directory
      fasta: {file: /refs/chr22.fa, with: [".fai"]}          # and the files a tool finds beside it
      mapq:  {value: 10}                                     # text pasted into the command
      plot:  {script: /work/plot.R}                          # carried into bin/; or {script: {name, text}}
    stages:                                                  # in order
      align:
        env: rnaseq                                          # a frozen environment
        cpus: 4                                              # sizing: cpus, mem (8G), time (HH:MM:SS), gpus
        run: hisat2 -p {cpus} -x {index} -U {r1} | samtools sort -@ {cpus} -o {sample}.bam -
        out: {bam: "{sample}.bam"}
      count:
        env: rnaseq
        run: htseq-count -f bam -s {strand} {align.bam} {gtf} > {sample}.counts.tsv
        out: {counts: "{sample}.counts.tsv"}
      compare:
        per: cohort                                          # once, over every sample
        env: deseq2
        run: Rscript {plot} {count.counts} {samplesheet} de.tsv
        out: {table: de.tsv}
    results: [count.counts, compare.table]                   # what is published under results/

The rules
---------
  * ONE command line per stage, run in the stage's own working directory: it writes its
    files there, by the names `out` gives. An output is a file, a directory, or a pattern
    (`*_fastqc.zip`); a list of names is files that travel together (`x.bam`, `x.bam.bai`).
  * A `{placeholder}` is a samplesheet column, a param, another stage's output
    (`{align.bam}`: the file's name, staged beside the command), or one of three built
    in: `{sample}` the row's name, `{cpus}` the stage's CPU request, `{samplesheet}` the
    pipeline's samples.csv. A cohort stage that names a per-sample output receives a
    directory holding every sample's file.
  * A stage reads only the stages before it. A cohort stage has no sample and no columns.
    The file it collects per sample is named after `{sample}` (or is a pattern), so the
    copies sit side by side.
  * In the generated Nextflow a stage `align` is the process `ALIGN`.
  * A command holds no `$`, backslash or `\"\"\"` (Nextflow rewrites them in transit):
    logic that needs one belongs in a script.

`build_record` is pure — the environments, the scripts' text and the files' anchors are
handed in — and returns the `PipelineRecord` every later step reads.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Iterable, Literal, Mapping, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.models.core_data import SLOT_RE, default_step_tool, sha256_text, slots_in
from agent.skills.cluster_jobs import _ABS_SAFE_PATH_RE
from agent.skills.env_honesty import image_mutation
from agent.skills.pipeline_record import (NEXTFLOW_QUEUE_SIZE, NEXTFLOW_SUBMIT_RATE, SCRIPT_DIR,
                                          SHEET_CELL_BREAKERS, BoundInput, IndexFile, LocalRuntime,
                                          PipelineDefault, PipelineParam, PipelineRecord, PipelineRefusal,
                                          PipelineScript, PipelineStage, Samplesheet, SamplesheetColumn,
                                          StageInput, StageOutput, StageResources)
from agent.skills.pipeline_render_nextflow import (ARTIFACT_RE, OUTDIR_PARAM, PUBLISH_MODE_PARAM, RESERVED_NAMES,
                                                   SCRIPT_NAME_RE)
from agent.skills.workflow_render import _MEM_RE, _TIME_RE

#: A name the description declares: a stage, a param, a column, an output.
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
#: The placeholders every command may use without declaring them.
BUILT_INS = ("sample", "cpus", "samplesheet")
#: Names a description cannot declare: the built-ins, and the params every pipeline
#: already carries.
_TAKEN = frozenset({*BUILT_INS, OUTDIR_PARAM[0], PUBLISH_MODE_PARAM[0], "run_stamp"})
#: A sample's name: it tags every task and names results/<sample>/.
SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
#: Text that can be pasted into a command line as one word: a path, a word, a number.
VALUE_RE = re.compile(r"^[A-Za-z0-9_./+:,=@%-]{0,4096}$")
#: A placeholder as a description and `run_command` spell it: `{name}` or `{stage.output}`.
REF_RE = re.compile(r"\{([a-z][a-z0-9_]*)(?:\.([a-z][a-z0-9_]*))?\}")
#: Anything in single braces that reads like a name: the shape of a placeholder written wrong.
BRACED_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_.]*)\}")
#: An absolute path written into a command (`/data/idx/chr22`); a placeholder's own
#: `{index}/x.bam` is not one.
_ABS_PATH_RE = re.compile(r"(?<![\w{}])/(?:[\w.@%+-]+/)*[\w.@%+-]+")
#: What Nextflow's script block rewrites in transit, and how the refusal names each.
_NOT_EXPRESSIBLE = (('"""', 'three double quotes'), ("\\", "a backslash"), ("$", "a `$`"))
#: What a file's path may be made of, in words: the rule a launch holds every path to.
_PATH_RULE = "an absolute path of letters, digits and `._/+-`"
#: Interpreters whose first argument is the script that names the stage.
_INTERPRETERS = frozenset({"Rscript", "python", "python3", "bash", "sh", "perl", "julia"})
#: A script's text is carried in the record; above this it is data, passed as a file.
SCRIPT_CAP_BYTES = 64 * 1024


# ── the description, as written ─────────────────────────────────────────────


class _Written(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


Companion = Union[str, dict[str, str]]


class ScriptText(_Written):
    name: str
    text: str


class ParamSpec(_Written):
    file: Optional[str] = None
    prefix: Optional[str] = None
    value: Optional[Union[bool, int, float, str]] = None
    script: Optional[Union[str, ScriptText]] = None
    with_: list[Companion] = Field(default_factory=list, alias="with")
    about: Optional[str] = None


class ColumnSpec(_Written):
    kind: Literal["file", "value"]
    with_: list[Companion] = Field(default_factory=list, alias="with")
    about: Optional[str] = None


class SamplesSpec(_Written):
    columns: dict[str, Union[Literal["file", "value"], ColumnSpec]] = Field(default_factory=dict)
    rows: list[dict[str, Union[bool, int, float, str]]]


class StageSpec(_Written):
    env: str
    run: str
    out: dict[str, Union[str, list[str]]]
    per: Literal["sample", "cohort"] = "sample"
    cpus: Optional[int] = None
    mem: Optional[str] = None
    time: Optional[str] = None
    gpus: Optional[int] = None
    about: Optional[str] = None


class PipelineDescription(_Written):
    name: str
    about: Optional[str] = None
    samples: SamplesSpec
    params: dict[str, ParamSpec] = Field(default_factory=dict)
    stages: dict[str, StageSpec]
    results: list[str]


#: The description's shape in one line each, quoted by a refusal so the fix is in reach.
SHAPE = (
    "name: <lower_case_name>",
    "samples: {columns: {<column>: file|value}, rows: [{sample: <name>, <column>: <path or text>}, …]}",
    "params: {<param>: {file: <abs path>} | {prefix: <abs path>} | {value: <text>} | {script: <abs path> | {name, text}}}",
    "stages: {<stage>: {env: <frozen environment>, run: <one command line>, out: {<output>: <file name>}, "
    "per: sample|cohort, cpus, mem, time}}",
    "results: [<stage>.<output>, …]",
)


def parse(raw: Any) -> PipelineDescription:
    """The description as a typed object, or ONE refusal naming every field that does
    not fit the shape."""
    if not isinstance(raw, Mapping):
        raise PipelineRefusal(
            "pipeline.description_invalid",
            f"the description must be a mapping with name, samples, stages and results, got {type(raw).__name__}",
            "the shape is: " + " · ".join(SHAPE))
    try:
        return PipelineDescription.model_validate(dict(raw))
    except ValidationError as e:
        problems = []
        for err in e.errors():
            where = ".".join(str(p) for p in err["loc"] if not str(p).startswith(("literal[", "str", "list[", "int",
                                                                                 "bool", "float", "ColumnSpec",
                                                                                 "ScriptText", "dict[")))
            problems.append(f"{where or 'description'}: {err['msg']}")
        problems = list(dict.fromkeys(problems))
        raise invalid(problems) from None


def invalid(problems: list[str]) -> PipelineRefusal:
    """THE refusal of a description: every problem in one answer."""
    shown = "; ".join(problems[:12]) + (f"; and {len(problems) - 12} more" if len(problems) > 12 else "")
    err = PipelineRefusal("pipeline.description_invalid",
                          f"the description has {len(problems)} problem(s): {shown}",
                          "fix each and build again; the shape is: " + " · ".join(SHAPE))
    err.problems = problems
    return err


# ── reading the description ─────────────────────────────────────────────────


def _column(spec: Union[str, ColumnSpec]) -> ColumnSpec:
    return spec if isinstance(spec, ColumnSpec) else ColumnSpec(kind=spec)


def _param_kind(p: ParamSpec) -> Optional[str]:
    given = [k for k in ("file", "prefix", "value", "script") if getattr(p, k) is not None]
    return given[0] if len(given) == 1 else None


def _text(v: Any) -> Optional[str]:
    """A written value as the text a command gets, or None when YAML read it as something
    whose text is not what was written (a bare `no` is False, `1e-5` a float)."""
    if isinstance(v, bool) or isinstance(v, float):
        return None
    return str(v)


def _companions(base: str, with_: list[Companion], where: str, problems: list[str], *,
                endings: bool = True) -> list[IndexFile]:
    """`with:` entries as index-file rules: `".fai"` is appended to the file's name,
    `{".fa": ".dict"}` replaces its ending. `endings=False` reports only what depends on
    `base`, for a caller that has already had the entries themselves checked."""
    out: list[IndexFile] = []
    for entry in with_:
        if isinstance(entry, str):
            rule = IndexFile(strip="", add=entry)
        elif len(entry) == 1:
            (old, new), = entry.items()
            rule = IndexFile(strip=old, add=new)
        else:
            if endings:
                problems.append(f"{where}: `with` takes an ending to append (\".fai\") or one "
                                f"{{old ending: new ending}} pair per entry, got {entry!r}")
            continue
        if not rule.add or "/" in rule.add or "/" in rule.strip or not VALUE_RE.fullmatch(rule.add + rule.strip):
            if endings:
                problems.append(f"{where}: `with` entry {entry!r} is not a file-name ending")
            continue
        if base and rule.strip and not base.endswith(rule.strip):
            problems.append(f"{where}: `with` replaces the ending {rule.strip!r}, which {base!r} does not have")
            continue
        out.append(rule)
    return out


def _refs(text: str) -> list[tuple[str, Optional[str]]]:
    """Every `{name}` / `{stage.output}` in `text`, first-occurrence order."""
    seen: list[tuple[str, Optional[str]]] = []
    for m in REF_RE.finditer(text):
        ref = (m.group(1), m.group(2))
        if ref not in seen:
            seen.append(ref)
    return seen


def _out_files(spec: Union[str, list[str]]) -> list[str]:
    return [spec] if isinstance(spec, str) else list(spec)


def machine_paths_in(command: str) -> list[str]:
    """Absolute paths in a command that lie under this machine's workspace, test data or
    conda envs, or under the user's home: the places a file a pipeline reads would be
    named from. A path inside the image (`/opt/tool/db`) is none of them and is left alone."""
    from pathlib import Path

    from agent.skills import workspace
    roots: list[str] = []
    for fn in (workspace.workspace_root, workspace.resources_root, workspace.conda_envs_dir, Path.home):
        try:
            roots.append(str(fn()).rstrip("/"))
        except Exception:
            pass
    return paths_under(command, roots)


def paths_under(command: str, roots: Iterable[str]) -> list[str]:
    """The absolute paths a command names that lie under one of `roots`, each once, in
    the order the command names them."""
    under = [r.rstrip("/") for r in roots if r and r.rstrip("/")]
    return [tok for tok in dict.fromkeys(_ABS_PATH_RE.findall(command))
            if any(tok == r or tok.startswith(r + "/") for r in under)]


def check(desc: PipelineDescription) -> list[str]:
    """Every problem in a description, each naming where it is and what to write
    instead. Empty when the description can be built."""
    problems: list[str] = []

    def name_ok(what: str, name: str) -> bool:
        if not NAME_RE.fullmatch(name):
            problems.append(f"{what} {name!r}: names are lower case, start with a letter and use only "
                            f"letters, digits and `_`")
            return False
        if name in RESERVED_NAMES or name in _TAKEN:
            problems.append(f"{what} {name!r}: that name is taken (a built-in placeholder, a param every pipeline "
                            f"has, or a word the generated Nextflow reserves); pick another")
            return False
        return True

    if not NAME_RE.fullmatch(desc.name) or len(desc.name) > 64:
        problems.append(f"name {desc.name!r}: lower case, starting with a letter, letters digits and `_`, at most "
                        f"64 characters (it names the directory and the cluster job)")

    # ── samples ──
    columns = {name: _column(spec) for name, spec in desc.samples.columns.items()}
    for name, col in columns.items():
        name_ok("column", name)
        if col.with_ and col.kind != "file":
            problems.append(f"column {name}: `with` names files beside a file; {name} is a value")
        _companions("", col.with_, f"column {name}", problems)
    if not desc.samples.rows:
        problems.append("samples.rows is empty: give at least one row, the sample(s) the pipeline is proven on")
    want = {"sample", *columns}
    seen_samples: set[str] = set()
    for n, row in enumerate(desc.samples.rows, 1):
        missing, extra = sorted(want - set(row)), sorted(set(row) - want)
        if missing or extra:
            problems.append(f"samples.rows[{n}]: " + " and ".join(
                ([f"missing {missing}"] if missing else []) + ([f"has {extra}, not declared under samples.columns"]
                                                               if extra else [])))
        for key, raw in row.items():
            cell = _text(raw)
            if cell is None:
                problems.append(f"samples.rows[{n}].{key}: {raw!r} was read as a {type(raw).__name__}; put the "
                                f"text in quotes so the command gets what you wrote")
                continue
            if SHEET_CELL_BREAKERS.search(cell):
                problems.append(f"samples.rows[{n}].{key}: {cell!r} holds a comma, quote, line break or outer "
                                f"space, which samples.csv cannot carry")
            elif key == "sample":
                if not SAMPLE_RE.fullmatch(cell):
                    problems.append(f"samples.rows[{n}].sample: {cell!r} must start with a letter or digit and "
                                    f"use only letters, digits, `.`, `_`, `-`")
                if cell in seen_samples:
                    problems.append(f"samples.rows[{n}].sample: {cell!r} names two rows")
                seen_samples.add(cell)
            elif key in columns and columns[key].kind == "file":
                if not _ABS_SAFE_PATH_RE.fullmatch(cell):
                    problems.append(f"samples.rows[{n}].{key}: {cell!r} is not {_PATH_RULE}")
                else:
                    _companions(cell, columns[key].with_, f"samples.rows[{n}].{key}", problems, endings=False)
            elif key in columns and columns[key].kind == "value" and not VALUE_RE.fullmatch(cell):
                problems.append(f"samples.rows[{n}].{key}: {cell!r} is pasted into a command; use letters, "
                                f"digits and `_./+:,=@%-` only")

    # ── params ──
    for name, p in desc.params.items():
        if not name_ok("param", name):
            continue
        if name in columns:
            problems.append(f"param {name}: a column has that name; one placeholder is one thing")
        kind = _param_kind(p)
        if kind is None:
            problems.append(f"param {name}: give exactly one of file, prefix, value, script")
            continue
        if p.with_ and kind != "file":
            problems.append(f"param {name}: `with` names files beside a `file`")
        if kind in ("file", "prefix"):
            path = getattr(p, kind)
            if not _ABS_SAFE_PATH_RE.fullmatch(path):
                problems.append(f"param {name}: {path!r} is not {_PATH_RULE}")
            _companions(path, p.with_, f"param {name}", problems)
        elif kind == "value":
            text = _text(p.value)
            if text is None:
                problems.append(f"param {name}: {p.value!r} was read as a {type(p.value).__name__}; put the "
                                f"text in quotes so the command gets what you wrote")
            elif not VALUE_RE.fullmatch(text):
                problems.append(f"param {name}: {text!r} is pasted into a command; use letters, digits and "
                                f"`_./+:,=@%-` only (longer text belongs in a file the command reads)")
        elif isinstance(p.script, str):
            if not p.script.startswith("/"):
                problems.append(f"param {name}: script {p.script!r} is not an absolute path; or give "
                                f"{{script: {{name: <file name>, text: <the script>}}}}")
            elif not SCRIPT_NAME_RE.fullmatch(PurePosixPath(p.script).name):
                problems.append(f"param {name}: the script's file name {PurePosixPath(p.script).name!r} must use "
                                f"only letters, digits, `_`, `.`, `-`")
        else:
            if not SCRIPT_NAME_RE.fullmatch(p.script.name):
                problems.append(f"param {name}: script name {p.script.name!r} must be a bare file name of "
                                f"letters, digits, `_`, `.`, `-`")
            if len(p.script.text.encode("utf-8")) > SCRIPT_CAP_BYTES:
                problems.append(f"param {name}: the script is over {SCRIPT_CAP_BYTES // 1024} KiB; a file that "
                                f"large is data, pass it as {{file: <path>}}")
    script_names = [(_script_name(p), n) for n, p in desc.params.items() if _param_kind(p) == "script"]
    for sname in {s for s, _ in script_names if s}:
        users = sorted(n for s, n in script_names if s == sname)
        if len(users) > 1:
            problems.append(f"params {users}: two scripts are named {sname!r}; bin/ holds one file per name")

    # ── stages ──
    if not desc.stages:
        problems.append("stages is empty: a pipeline has at least one")
    value_names = {n for n, c in columns.items() if c.kind == "value"} | \
                  {n for n, p in desc.params.items() if _param_kind(p) == "value"}

    def values_of(name: str) -> list[str]:
        """Every text the description gives the value `name`: a param's, or a column's cells."""
        written = [desc.params[name].value] if name in desc.params else \
                  [r[name] for r in desc.samples.rows if name in r]
        return [t for t in map(_text, written) if t is not None]

    declared: dict[str, StageSpec] = {}
    files_seen: dict[str, str] = {}                 # output file name -> "stage.output" that writes it
    used: set[str] = set()
    sheet_stages: list[str] = []
    for sname, st in desc.stages.items():
        name_ok("stage", sname)
        if sname in columns or sname in desc.params:
            problems.append(f"stage {sname}: a column or param has that name; name them apart")
        where = f"stage {sname}"
        cohort = st.per == "cohort"
        run = st.run.strip()
        if not run:
            problems.append(f"{where}: run is empty")
        if "\n" in run or "\r" in run:
            problems.append(f"{where}: run is ONE command line (join commands with `&&` or a pipe; longer logic "
                            f"belongs in a script passed as a param)")
        for needle, what in _NOT_EXPRESSIBLE:
            if needle in run:
                problems.append(f"{where}: run contains {what}, which Nextflow rewrites before the command "
                                f"runs; move that logic into a script and call it ({{script: …}} under params)")
        machine = machine_paths_in(run)
        if machine:
            problems.append(f"{where}: run names a path on this machine ({', '.join(machine[:3])}); a pipeline "
                            f"that carries a machine path runs nowhere else. Declare it under params "
                            f"({{file: …}} or {{prefix: …}}) or as a column, and write its {{name}}")
        patch = image_mutation(run)
        if patch:
            problems.append(f"{where}: run modifies the image before running the tool (`{patch}`); a stage runs "
                            f"in the frozen image as it is, and on a cluster that image is read-only. Build "
                            f"the fix into the environment and freeze that")
        for m in BRACED_RE.finditer(run):
            if not REF_RE.fullmatch(m.group(0)):
                problems.append(f"{where}: {m.group(0)} is not a placeholder; write `{{name}}` or "
                                f"`{{stage.output}}` in lower case")
        for ref, output in _refs(run):
            if output is not None:
                src = declared.get(ref)
                if ref == sname:
                    problems.append(f"{where}: {{{ref}.{output}}} is this stage's own output; its own command "
                                    f"writes the file by name, and `{{stage.output}}` is how a later stage reads it")
                elif src is None:
                    later = ref in desc.stages
                    problems.append(f"{where}: {{{ref}.{output}}} names " + (
                        f"stage {ref}, which comes later (a stage reads only the stages before it)" if later
                        else f"no stage; the stages before it are {sorted(declared) or 'none'}"))
                elif output not in src.out:
                    problems.append(f"{where}: stage {ref} has no output {output!r}; it writes {sorted(src.out)}")
                elif src.per == "cohort" and not cohort:
                    problems.append(f"{where}: {{{ref}.{output}}} is written once for the cohort, and a "
                                    f"per-sample stage cannot read it; pass a shared file as a param instead")
                elif src.per == "sample" and cohort:
                    files = _out_files(src.out[output])
                    if len(files) > 1:
                        problems.append(f"{where}: {{{ref}.{output}}} is {len(files)} files per sample; a cohort "
                                        f"stage collects ONE output per sample, so give the file it needs its own "
                                        f"output name in stage {ref}")
                    elif "{sample}" not in files[0] and not any(c in files[0] for c in "*?"):
                        problems.append(f"{where}: {{{ref}.{output}}} is {files[0]!r} for every sample, so the "
                                        f"collected copies would overwrite each other; put {{sample}} in that "
                                        f"file's name in stage {ref}")
                    if f"{ref}_{output}" in columns or f"{ref}_{output}" in desc.params:
                        problems.append(f"{where}: {{{ref}.{output}}} is staged as the directory {ref}_{output}, "
                                        f"and a column or param has that name; rename one")
                continue
            used.add(ref)
            if ref == "samplesheet":
                sheet_stages.append(sname)
            elif ref in ("sample",) or ref in columns:
                if cohort:
                    problems.append(f"{where}: {{{ref}}} is per sample, but a cohort stage runs once; it reads "
                                    f"{{samplesheet}} or another stage's output")
            elif ref != "cpus" and ref not in desc.params:
                problems.append(f"{where}: {{{ref}}} is not a column, a param or a built-in "
                                f"({', '.join(BUILT_INS)}); declare it or fix the name")
        if not st.out:
            problems.append(f"{where}: out is empty; name the file(s) the command writes")
        for oname, spec in st.out.items():
            name_ok(f"{where} output", oname)
            files = _out_files(spec)
            if not files:
                problems.append(f"{where} output {oname}: no file named")
            for f in files:
                internal = REF_RE.sub(lambda m: "{" + m.group(1).upper() + "}", f)
                if not f or "/" in f or not ARTIFACT_RE.fullmatch(internal) or internal in (".", ".."):
                    problems.append(f"{where} output {oname}: {f!r} must be a bare file name in the stage's "
                                    f"working directory (letters, digits, `_.-`, `*` or `?` for a pattern, "
                                    f"placeholders)")
                    continue
                for m in BRACED_RE.finditer(f):
                    if not REF_RE.fullmatch(m.group(0)):
                        problems.append(f"{where} output {oname}: {m.group(0)} is not a placeholder; write "
                                        f"`{{sample}}` or a value's name in lower case")
                for ref, output in _refs(f):
                    used.add(ref)
                    if output is not None or not (ref == "sample" or ref in value_names):
                        problems.append(f"{where} output {oname}: a file name may hold {{sample}} or a value's "
                                        f"placeholder, not {{{ref}{'.' + output if output else ''}}}")
                    elif cohort and (ref == "sample" or ref in columns):
                        problems.append(f"{where} output {oname}: a cohort stage writes once; {{{ref}}} has no "
                                        f"value there")
                    else:
                        bad = sorted({v for v in values_of(ref)
                                      if "/" in v or f.replace("{" + ref + "}", v) in (".", "..")})
                        if bad:
                            problems.append(f"{where} output {oname}: {{{ref}}} is {bad[0]!r}, so {f!r} would not "
                                            f"be a bare file name; a value used in a file name holds no `/`")
                if f in files_seen:
                    problems.append(f"{where} output {oname}: {f!r} is also written by {files_seen[f]}; every "
                                    f"output file has its own name")
                files_seen.setdefault(f, f"{sname}.{oname}")
        if st.cpus is not None and st.cpus < 1:
            problems.append(f"{where}: cpus must be 1 or more")
        if st.gpus is not None and st.gpus < 0:
            problems.append(f"{where}: gpus cannot be negative")
        if st.mem is not None and not _MEM_RE.fullmatch(st.mem):
            problems.append(f"{where}: mem {st.mem!r} must look like 8G or 12000M")
        if st.time is not None and not _TIME_RE.fullmatch(st.time):
            problems.append(f"{where}: time {st.time!r} must look like HH:MM:SS or D-HH:MM:SS")
        # A stage whose name is refused still counts as one the later stages can read: the
        # name is its one problem, and a read of it is checked like any other read.
        declared[sname] = st

    # ── results, and what nothing uses ──
    if not desc.results:
        problems.append("results is empty: name the outputs to publish under results/, as <stage>.<output>")
    for r in desc.results:
        stage, _, output = r.partition(".")
        if stage not in desc.stages or output not in desc.stages[stage].out:
            problems.append(f"results: {r!r} is not an output; the outputs are "
                            f"{sorted(f'{s}.{o}' for s, st in desc.stages.items() for o in st.out)}")
    if len(set(desc.results)) != len(desc.results):
        problems.append("results: an output is listed twice")
    for name, col in columns.items():
        if name not in used and not (col.kind == "value" and sheet_stages):
            problems.append(f"column {name}: no stage uses {{{name}}}"
                            + ("" if col.kind == "file" else "; a column a script reads from the samplesheet "
                               "needs a stage that takes {samplesheet}"))
    for name in desc.params:
        if name not in used:
            problems.append(f"param {name}: no stage uses {{{name}}}")
    return list(dict.fromkeys(problems))


def _script_name(p: ParamSpec) -> Optional[str]:
    if p.script is None:
        return None
    return PurePosixPath(p.script).name if isinstance(p.script, str) else p.script.name


def env_names(desc: PipelineDescription) -> list[str]:
    """The frozen environments the stages name, first-use order."""
    return list(dict.fromkeys(st.env for st in desc.stages.values()))


def script_files(desc: PipelineDescription) -> dict[str, str]:
    """`{param: path}` for every script the description names by path: the files whose
    text the caller reads and hands to `build_record`."""
    return {n: p.script for n, p in desc.params.items() if isinstance(p.script, str)}


def shared_files(desc: PipelineDescription) -> dict[str, tuple[str, str]]:
    """`{param: (kind, path)}` for every shared file or prefix the description names:
    what the caller anchors and hands to `build_record`."""
    out: dict[str, tuple[str, str]] = {}
    for n, p in desc.params.items():
        kind = _param_kind(p)
        if kind in ("file", "prefix"):
            out[n] = (kind, getattr(p, kind))
    return out


def sample_files(desc: PipelineDescription) -> list[str]:
    """Every path the rows give a `file` column, in row order: what the proof's samples read."""
    files = [name for name, spec in desc.samples.columns.items() if _column(spec).kind == "file"]
    return [str(row[name]) for row in desc.samples.rows for name in files if name in row]


# ── the record ──────────────────────────────────────────────────────────────


def _defaults(sized: bool) -> list[PipelineDefault]:
    return [
        PipelineDefault(key="publish", value="the description's results, into the row's directory (a cohort "
                        "stage's flat under results/), by copy (publish_dir_mode)", source="caller"),
        PipelineDefault(key="resume", value="on: the launch line carries -resume; drop it for a fresh run",
                        source="default"),
        PipelineDefault(key="errors", value="a sample that fails stops only itself: every other sample runs to "
                        "the end and the run then ends as failed; a task that never started (its job refused by "
                        "the scheduler, or cancelled in the queue) stops the run, what is running finishing "
                        "first; `-resume` runs what failed and what follows it; no retries", source="default"),
        PipelineDefault(key="cache", value="lenient on the cluster, standard locally", source="default"),
        PipelineDefault(key="queue_size", value=f"{NEXTFLOW_QUEUE_SIZE} jobs queued or running at once on the cluster",
                        source="default"),
        PipelineDefault(key="submit_rate", value=f"{NEXTFLOW_SUBMIT_RATE}: at most 100 SLURM submissions a minute",
                        source="default"),
        PipelineDefault(key="run_records", value="one directory per run, runs/<timestamp>/, never overwritten: "
                        "params.json (every param as resolved), samples.csv as read, trace.txt (every task), "
                        "report.html, timeline.html", source="default"),
        PipelineDefault(key="cleanup", value="never automatic; `nextflow clean -f` when you are done", source="default"),
        PipelineDefault(key="sheet_preflight", value="the samplesheet and every file column are checked as the run starts",
                        source="default"),
        PipelineDefault(key="resources", value="per-stage requests, as the description sizes them",
                        source="caller" if sized else "default"),
    ]


def build_record(desc: PipelineDescription, *, written: Mapping[str, Any],
                 envs: Mapping[str, Mapping[str, Any]],
                 scripts: Optional[Mapping[str, str]] = None,
                 inputs: Optional[list[BoundInput]] = None,
                 sif_paths: Optional[Mapping[str, str]] = None,
                 compute_env: Optional[str] = None, modules: Optional[list[str]] = None,
                 local_runtime: Optional[LocalRuntime] = None) -> PipelineRecord:
    """The record of a checked description. Pure.

    `written` is the description as its author gave it, kept verbatim in the record.
    `envs` maps each environment a stage names to its frozen record (`image`,
    `image_digest`, `request_key`, `name`); `scripts` maps a param to the text of a script
    the description names by path; `inputs` are the shared files' anchors; `sif_paths`
    maps a request key to where its .sif lives on the cluster `compute_env` names.
    Refuses (`pipeline.description_invalid`) with every problem `check` finds, and
    (`pipeline.env_not_frozen`) when a stage names an environment not in `envs`."""
    problems = check(desc)
    if problems:
        raise invalid(problems)
    unknown = [e for e in env_names(desc) if e not in envs]
    if unknown:
        raise PipelineRefusal(
            "pipeline.env_not_frozen",
            f"stage(s) name environment(s) {unknown}, which are not frozen here; the frozen ones are "
            f"{sorted(envs) or 'none yet'}",
            "freeze the environment first, or name one that is frozen")
    scripts = dict(scripts or {})
    columns = {n: _column(s) for n, s in desc.samples.columns.items()}
    notes: list[str] = []

    # which names the commands and the output file names bind
    bound: set[str] = set()
    sheet_stages: list[str] = []
    for sname, st in desc.stages.items():
        refs = _refs(st.run) + [r for spec in st.out.values() for f in _out_files(spec) for r in _refs(f)]
        bound |= {ref for ref, output in refs if output is None}
        if ("samplesheet", None) in refs:
            sheet_stages.append(sname.upper())

    def artifact(file_name: str) -> str:
        return REF_RE.sub(lambda m: "{" + m.group(1).upper() + "}", file_name)

    # ── params ──
    params: list[PipelineParam] = []
    if "cpus" in bound:
        params.append(PipelineParam(name="CPUS", kind="cpus", value_kind="value", default=None,
                                    description="the stage's CPU request", used_by=[], index_files=[]))
    if "samplesheet" in bound:
        params.append(PipelineParam(name="SAMPLESHEET", kind="samplesheet", value_kind="path", default=None,
                                    description="the pipeline's own samples.csv", used_by=[], index_files=[]))
    if "sample" in bound:
        params.append(PipelineParam(name="SAMPLE", kind="per_sample", value_kind="value", default=None,
                                    description=None, used_by=[], index_files=[]))
    cols = [SamplesheetColumn(name="sample", placeholder="SAMPLE", value_kind="value",
                              description="the row key: it tags every task and names results/<sample>/",
                              read_by=[], index_files=[])]
    for name, col in columns.items():
        indexes = _companions("", col.with_, f"column {name}", [])
        vk = "path" if col.kind == "file" else "value"
        if name in bound:
            params.append(PipelineParam(name=name.upper(), kind="per_sample", value_kind=vk, default=None,
                                        description=col.about, used_by=[], index_files=indexes))
            cols.append(SamplesheetColumn(name=name, placeholder=name.upper(), value_kind=vk,
                                          description=col.about, read_by=[], index_files=indexes))
        else:
            # read by a script through the samplesheet, never pasted into a command
            cols.append(SamplesheetColumn(name=name, placeholder=name, value_kind="value", description=col.about,
                                          read_by=list(sheet_stages), index_files=[]))
            notes.append(f"column {name}: no command names it; {', '.join(sheet_stages)} read(s) it from the samplesheet")
    script_recs: list[PipelineScript] = []
    for name, p in desc.params.items():
        kind = _param_kind(p)
        if kind == "script":
            sname = _script_name(p)
            if isinstance(p.script, str):
                if name not in scripts:
                    raise PipelineRefusal(
                        "pipeline.script_unread", f"param {name}: the text of {p.script} was not read",
                        "the script must be a readable text file on this machine, or be given as {name, text}")
                content, read_from = scripts[name], p.script
            else:
                content, read_from = p.script.text, None
            if len(content.encode("utf-8")) > SCRIPT_CAP_BYTES:
                raise PipelineRefusal(
                    "pipeline.script_too_large",
                    f"param {name}: {sname} is over {SCRIPT_CAP_BYTES // 1024} KiB",
                    "a file that large is data: pass it as {file: <path>}")
            script_recs.append(PipelineScript(param=name.upper(), name=sname, sha256=sha256_text(content),
                                              content=content, read_from=read_from))
            params.append(PipelineParam(name=name.upper(), kind="shared", value_kind="path",
                                        default=f"{SCRIPT_DIR}/{sname}", description=p.about, used_by=[],
                                        index_files=[]))
            continue
        default = _text(p.value) if kind == "value" else getattr(p, kind)
        params.append(PipelineParam(
            name=name.upper(), kind="shared", value_kind={"file": "path", "prefix": "prefix", "value": "value"}[kind],
            default=default, description=p.about, used_by=[],
            index_files=_companions(default, p.with_, f"param {name}", []) if kind == "file" else []))
    by_name = {p.name: p for p in params}

    # ── stages ──
    results = set(desc.results)
    stages: list[PipelineStage] = []
    for index, (sname, st) in enumerate(desc.stages.items()):
        proc = sname.upper()                         # the Nextflow process, and the stage's name in the record
        env = envs[st.env]
        cohort = st.per == "cohort"
        inputs_: list[StageInput] = []
        artifacts: list[StageInput] = []

        def bind(m: re.Match) -> str:
            ref, output = m.group(1), m.group(2)
            if output is None:
                return "{" + ref.upper() + "}"
            src = desc.stages[ref]
            files = [artifact(f) for f in _out_files(src.out[output])]
            if cohort and src.per == "sample":
                slot = f"{ref}_{output}".upper()
                if not any(i.name == slot for i in inputs_):
                    inputs_.append(StageInput(name=slot, origin="collect", from_stage=ref.upper(), artifact=files[0]))
                return "{" + slot + "}"
            for f in files:
                if not any(a.name == f for a in artifacts):
                    artifacts.append(StageInput(name=f, origin="stage", from_stage=ref.upper(), artifact=f))
            return files[0]

        command = REF_RE.sub(bind, st.run.strip())
        collected = {i.name for i in inputs_}
        for ph in slots_in(command):
            if ph in collected:
                continue
            p = by_name[ph]
            p.used_by.append(proc)
            origin = {"per_sample": "column", "cpus": "request", "samplesheet": "samplesheet"}.get(p.kind, "param")
            inputs_.append(StageInput(name=ph, origin=origin, from_stage=None, artifact=None))
        outputs = [StageOutput(name=oname, artifact=artifact(f), consumed_by=[],
                               published=f"{sname}.{oname}" in results)
                   for oname, spec in st.out.items() for f in _out_files(spec)]
        for o in outputs:
            for ph in slots_in(o.artifact):
                if proc not in by_name[ph].used_by:
                    by_name[ph].used_by.append(proc)
        for i in (*inputs_, *artifacts):
            if i.from_stage:
                for o in next(s for s in stages if s.name == i.from_stage).outputs:
                    if o.artifact == i.artifact and proc not in o.consumed_by:
                        o.consumed_by.append(proc)
        sized = any(v is not None for v in (st.cpus, st.mem, st.time, st.gpus))
        tool = str(default_step_tool(command) or sname)
        if tool in _INTERPRETERS:
            # `Rscript {script} …`: the script, not the interpreter, is what the stage does
            m = re.search(re.escape(tool) + r"\s+" + SLOT_RE.pattern, command)
            run_script = next((sc for sc in script_recs if m and sc.param == m.group(1)), None)
            if run_script is not None:
                tool = f"{tool} {run_script.name}"
        stages.append(PipelineStage(
            name=proc, index=index, scope="cohort" if cohort else "per_sample", commands=[command],
            tool=tool,
            image=env.get("image"), image_digest=env.get("image_digest"),
            request_key=env.get("request_key"), env_name=env.get("name"),
            sif_path=(sif_paths or {}).get(str(env.get("request_key"))),
            inputs=inputs_ + artifacts, outputs=outputs,
            resources=StageResources(cpus=st.cpus, mem=st.mem, time=st.time, gpus=int(st.gpus or 0),
                                     requested_by="caller" if sized else "default",
                                     threads_slot="CPUS" if "{CPUS}" in command else None)))

    rows = [{"sample": str(r["sample"]), **{c: str(r[c]) for c in columns}} for r in desc.samples.rows]
    return PipelineRecord(
        name=desc.name, version="1",
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        description=dict(written),
        env_digests=sorted({str(s.image_digest) for s in stages if s.image_digest}),
        params=params, samplesheet=Samplesheet(columns=cols, rows=rows),
        compute_env=compute_env, modules=list(modules or []), local_runtime=local_runtime,
        stages=stages, scripts=script_recs, inputs=list(inputs or []),
        defaults=_defaults(any(s.resources.requested_by == "caller" for s in stages)), notes=notes)


__all__ = ["PipelineDescription", "SHAPE", "BUILT_INS", "NAME_RE", "SAMPLE_RE", "VALUE_RE", "SCRIPT_CAP_BYTES",
           "parse", "check", "invalid", "env_names", "script_files", "shared_files", "build_record"]
