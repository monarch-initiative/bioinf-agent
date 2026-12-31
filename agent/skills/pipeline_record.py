"""
pipeline_record — the typed PIPELINE record: what a pipeline directory is generated from.

A pipeline is WRITTEN by its author as a description (`pipeline_description`): the
samples' columns and the rows it is proven on, the parameters every sample shares, and
the stages in order — the environment each runs in, one command line, the files it
writes. `pipeline_description.build_record` turns that description into this record,
the ONE thing the Nextflow generator, the explain page, the proof and the production
launch read. The record carries the description verbatim, so a pipeline directory says
what it was built from, and the anchors of the shared files the proof read, so a later
run can say whether it is reading the same ones.

Vocabulary
----------
  stage      one command line that runs as ONE job, in one frozen environment's image
  scope      per_sample: once per samples.csv row · cohort: once, over every row
  artifact   a file a stage writes, by the name its author gave it; placeholders in the
             name are bound per row (`{SAMPLE}.counts.tsv`), a `*` matches by pattern
  samplesheet  `sample` (the row key) first, then one column per per-sample input; the
             rows are the ones the proof ran, the worked example a user replaces
  thread slot  `{cpus}` in a command: the stage's CPU request (`task.cpus`), so the
             command and the request cannot disagree
  samplesheet slot  `{samplesheet}` in a command: the pipeline's own samples.csv,
             handed to the stage as a file
  collected input  a cohort stage reading a per-sample stage's output: every row's copy,
             staged into one directory
  script     a file the author wrote and a stage runs: its text is in the record, the
             generated directory carries it under `bin/`, and params.yaml points there
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict

from agent.models.core_data import FileListing, slots_in as placeholders

#: Where a script lands in the generated directory (Nextflow's own convention).
SCRIPT_DIR = "bin"

#: The request a stage gets when its author sized nothing. A job script must carry
#: SOME request; this one is labelled as unsized wherever it is rendered, and the
#: record's `requested_by: default` is what the page reads to say so.
DEFAULT_STAGE_REQUEST: dict[str, Any] = {"time": "4:00:00", "mem": "8G", "cpus": 1}
#: The manager job: tiny, long-lived, never does the work.
MANAGER_JOB_REQUEST: dict[str, Any] = {"time": "2-00:00:00", "mem": "4G", "cpus": 1}
#: Nextflow's slurm throughput, stated in the record's `defaults` table: at most this
#: many jobs queued or running at once, submitted at no more than this rate. One
#: pipeline then never floods the scheduler or pins a user's whole job allowance, and a
#: second pipeline can run beside it. Both are per-pipeline knobs in nextflow.config.
NEXTFLOW_QUEUE_SIZE = 500
NEXTFLOW_SUBMIT_RATE = "100/1min"

ScopeT = Literal["per_sample", "cohort"]


class PipelineRefusal(ValueError):
    """A pipeline that cannot be built as asked. `code` is the outcome tag the MCP
    wrapper emits; `remedy` names what to change."""

    def __init__(self, code: str, error: str, remedy: str = ""):
        super().__init__(error)
        self.code, self.error, self.remedy = code, error, remedy


# ── the record ──────────────────────────────────────────────────────────────


class IndexFile(BaseModel):
    """A file a tool finds beside its input by name (an index): the input's path with
    the ending `strip` removed (or nothing removed) and `add` appended."""
    model_config = ConfigDict(extra="forbid")
    strip: str                                 # "" for x.bam.bai; ".bam" for x.bai
    add: str

    def beside(self, path: str) -> Optional[str]:
        """This index's path beside `path`; None when `path` lacks the ending it replaces."""
        if not self.strip:
            return path + self.add
        return path[:-len(self.strip)] + self.add if path.endswith(self.strip) else None


class PipelineParam(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str                                  # the placeholder, e.g. STRANDED; its params.yaml key is the lower case
    kind: Literal["shared", "per_sample", "cpus", "samplesheet"]
    #   shared: one value for every sample, in params.yaml · per_sample: a samplesheet column ·
    #   cpus: the thread slot, bound to the stage's CPU request · samplesheet: the pipeline's own
    #   samples.csv
    value_kind: Literal["path", "prefix", "value"]   # prefix: names a FAMILY of files (an aligner index)
    default: Optional[str]                     # a shared param's value in the description; None for a per-sample one, whose values are the samplesheet's rows
    description: Optional[str]                 # the author's own words for it, if any
    used_by: list[str]                         # stage names
    index_files: list[IndexFile]               # staged beside a path input, as the description names them


class StageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str                                  # a placeholder, or an artifact name
    origin: Literal["param", "column", "stage", "request", "samplesheet", "collect"]
    #   request: the stage's own cpus (the thread slot) · samplesheet: the pipeline's samples.csv ·
    #   collect: every row's copy of a per-sample artifact, from `from_stage`
    from_stage: Optional[str]
    artifact: Optional[str]                    # origin=stage|collect: the artifact (templated basename or pattern)


class StageOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str                                  # the author's name for it, as other stages refer to it
    artifact: str                              # the file's name: placeholders bound per row, `*` a pattern
    consumed_by: list[str]
    published: bool                            # into results/: one of the description's `results`


class StageResources(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpus: Optional[int]
    mem: Optional[str]
    time: Optional[str]
    gpus: int
    requested_by: Literal["caller", "default"]   # caller: the description sizes the stage
    threads_slot: Optional[str]                # the thread slot the stage's command binds to task.cpus, else None


class PipelineStage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    index: int
    scope: ScopeT
    commands: list[str]                        # the command, placeholders intact
    tool: str
    image: Optional[str]
    image_digest: Optional[str]
    request_key: Optional[str]
    env_name: Optional[str]                    # the frozen env's name (EnvCache), what the .sif is named after
    sif_path: Optional[str]                    # where the .sif lives on the cluster the caller named, else None
    inputs: list[StageInput]
    outputs: list[StageOutput]
    resources: StageResources


class SamplesheetColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str                                  # column header
    placeholder: str                           # the per-sample input it binds, or the column name for a column a stage reads only through the samplesheet
    value_kind: Literal["path", "prefix", "value"]
    description: Optional[str]
    read_by: list[str]                         # stages that read the column THROUGH the samplesheet slot; [] for a bound input
    index_files: list[IndexFile]               # staged beside every row's file (a path column)


class Samplesheet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    columns: list[SamplesheetColumn]           # `sample` first, always
    rows: list[dict[str, str]]                 # the rows the proof runs — the worked example


class PipelineDefault(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str
    value: str
    source: Literal["default", "caller"]


class PipelineScript(BaseModel):
    """A script a stage runs, carried verbatim: the directory holds it as `bin/<name>`
    and the param that names it defaults to that path."""
    model_config = ConfigDict(extra="forbid")
    param: str                                 # the placeholder bound to it
    name: str                                  # its basename, the file under bin/
    sha256: str
    content: str
    read_from: Optional[str]                   # the file its text was read from; None when the description carried the text


class BoundInput(BaseModel):
    """A shared file the description names, as it was when the pipeline was built: what a
    later run's reference is compared with. One anchor rule: a file up to the hash cap by
    sha256 and a larger one by size (`core_data.anchor_for_path`); a directory or a
    prefix's family by its `listing`, every file's name and size
    (`core_data.listing_for_path`). A pipeline proven on a cluster names cluster paths,
    which are never hashed from here: `sha256` is then the hash the path's download left
    beside it (`<path>.source.sha256`) when there is one, and a file states its size."""
    model_config = ConfigDict(extra="forbid")
    param: str                                 # the params.yaml key
    path: str
    kind: Literal["file", "directory", "prefix"]
    sha256: Optional[str]
    size_bytes: Optional[int]
    listing: Optional[FileListing]             # a directory's or a family's files; None for one file, and for a directory of more files than are listed


class LocalRuntime(BaseModel):
    """How nextflow is made available on the machine that built the pipeline: the
    checkout's own runtime env, entered by sourcing one script."""
    model_config = ConfigDict(extra="forbid")
    activate: str                              # `source` this: the runtime env's nextflow and its Java on PATH
    nextflow: Optional[str]                    # the nextflow binary it puts on PATH; None when absent at build time


class ProofTask(BaseModel):
    """One task of the proof run, as Nextflow's trace recorded it."""
    model_config = ConfigDict(extra="forbid")
    name: str                                  # `STAGE (sample)`, as the trace names it
    status: str                                # COMPLETED / FAILED / ABORTED
    exit: str                                  # the task's exit code, as the trace spells it
    realtime: str
    peak_rss: str
    container: str


class ProofResult(BaseModel):
    """One published file of the proof run: where it landed under results/, and what it
    held. A file above the hash cap states its size alone, and so does every result of a
    proof that ran on a cluster: nothing is hashed on its login node."""
    model_config = ConfigDict(extra="forbid")
    path: str                                  # relative to results/
    stage: str
    output: str                                # the author's name for the output it belongs to
    size_bytes: int
    sha256: Optional[str]


class PipelineProof(BaseModel):
    """The pipeline's own run: the directory, as written, run once with Nextflow over the
    description's rows, so what the user plugs in is what ran — on the machine that built
    it (`-profile local`, docker), or on the compute env the pipeline was built for
    (`sbatch launcher.sh`: `-profile slurm`, each stage in its staged .sif). Written into
    the record and shown on the page; the run's records (trace.txt, report.html,
    nextflow.log) sit under `run_record` inside the pipeline directory."""
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["passed", "failed", "timed_out"]
    reason: str
    stamp: str
    locus: Literal["local", "cluster"]         # local: the machine that built it · cluster: the record's compute_env
    job_id: Optional[str]                      # the manager's SLURM job of a cluster proof, else None
    run_dir: str                               # where the proof ran: the scratch zone here, or the agent's scratch on the cluster
    run_record: str                            # runs/<stamp>, inside the pipeline directory
    launch: str                                # the command line the proof ran
    samples: list[str]
    tasks_expected: int
    tasks: list[ProofTask]
    results: list[ProofResult]                 # every published file the run left, each present and non-empty when the verdict is passed
    nextflow_exit: Optional[int]               # Nextflow's exit status; of a cluster proof, the manager job's, None when a signal ended it
    duration_s: float                          # the run here; on a cluster, from the job's submission to its end, queue time included

    def tasks_of(self, stage_name: str) -> list[ProofTask]:
        """A stage's tasks among the run's: the trace names a per-sample stage's task
        `STAGE (sample)` and a cohort stage's `STAGE`."""
        return [t for t in self.tasks if t.name == stage_name or t.name.startswith(f"{stage_name} (")]


class PipelineRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    version: str
    created_at: str
    description: dict[str, Any]                # the pipeline as its author wrote it — the source of everything below
    env_digests: list[str]
    params: list[PipelineParam]
    samplesheet: Samplesheet                   # always; `sample` first, the description's rows as the example
    compute_env: Optional[str]                 # the compute env the cluster files were written for, else None
    modules: list[str]                         # Lmod modules that env loads before apptainer/nextflow run
    local_runtime: Optional[LocalRuntime]      # how this machine provides nextflow, else None
    stages: list[PipelineStage]
    scripts: list[PipelineScript]              # the scripts the stages run, written into bin/
    inputs: list[BoundInput]                   # the shared files the description names, anchored when the pipeline was built
    defaults: list[PipelineDefault]
    notes: list[str]
    proof: Optional[PipelineProof] = None      # the pipeline's own run over the description's rows

    def stage(self, name: str) -> PipelineStage:
        for s in self.stages:
            if s.name == name:
                return s
        raise KeyError(name)

    def param(self, name: str) -> PipelineParam:
        for p in self.params:
            if p.name == name:
                return p
        raise KeyError(name)


def collapse_whitespace(piece: str) -> str:
    """Collapse runs of whitespace but KEEP a boundary space — the pieces of a command
    around a placeholder end or begin with the space that separates it."""
    return re.sub(r"\s+", " ", piece)


#: What Nextflow's `splitCsv(header: true)` reads as structure, or keeps as part of a
#: cell, in samples.csv: it does not unquote and does not trim.
SHEET_CELL_BREAKERS = re.compile(r'[,"\r\n]|^\s|\s$')


# ── the samplesheet, ONE rendering ──────────────────────────────────────────


def render_samplesheet(record: PipelineRecord) -> str:
    """`samples.csv`: the record's columns as the header, the description's rows as the
    worked example. The Nextflow generator ships this text and the lint compares against
    it — ONE rendering."""
    cols = [c.name for c in record.samplesheet.columns]
    lines = [",".join(cols)]
    for row in record.samplesheet.rows:
        lines.append(",".join(str(row.get(c, "")) for c in cols))
    return "\n".join(lines) + "\n"


# ── disk ────────────────────────────────────────────────────────────────────

RECORD_FILENAME = "pipeline.yaml"


def record_yaml(record: PipelineRecord) -> str:
    """THE text of a pipeline record on disk — explicit nulls kept so it round-trips.
    One rendering, so the directory writer's manifest and a reader cannot disagree about
    the bytes."""
    return yaml.safe_dump(record.model_dump(), sort_keys=False, default_flow_style=False)


def record_identity(text: str) -> Optional[str]:
    """The pipeline a record's text names, read without validating the whole record, so a
    run directory written by an earlier version of this system still says which pipeline
    it holds; None when the text is not a record with a name."""
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    name = raw.get("name") if isinstance(raw, dict) else None
    return name if isinstance(name, str) and name else None


def load_pipeline_record(path: Path) -> PipelineRecord:
    """THE typed reader for a pipeline record — a malformed file fails here, loudly."""
    raw = yaml.safe_load(Path(path).read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"pipeline record at {path} is not a mapping")
    return PipelineRecord.model_validate(raw)


__all__ = [
    "PipelineRefusal", "PipelineRecord", "PipelineStage", "PipelineParam", "IndexFile",
    "StageInput", "StageOutput", "StageResources", "Samplesheet", "SamplesheetColumn", "LocalRuntime",
    "PipelineDefault", "PipelineScript", "BoundInput", "ProofTask", "ProofResult",
    "PipelineProof", "record_yaml", "record_identity", "load_pipeline_record", "placeholders",
    "collapse_whitespace", "RECORD_FILENAME", "DEFAULT_STAGE_REQUEST", "MANAGER_JOB_REQUEST",
    "NEXTFLOW_QUEUE_SIZE", "NEXTFLOW_SUBMIT_RATE", "SCRIPT_DIR", "SHEET_CELL_BREAKERS", "render_samplesheet",
]
