"""
run_production — run a BUILT pipeline in production on a compute env.

ONE verb, `run_production_pipeline(project_name, compute_env_name, pipeline, run_dir, …)`. The pipeline
directory — what `build_pipeline` wrote under <workspace>/pipelines/<name>/ — is copied
into `run_dir` on the env named, the caller's samplesheet becomes its samples.csv, and
the run starts the one way a pipeline runs: `sbatch launcher.sh` on an ssh env,
`nextflow run main.nf -profile local …` in the background on a local env. The submission
is documented in a manifest and the call returns; it polls nothing (`cluster_job_status`
/ `check_job` do).

Every path the run binds — the shared path parameters and every path cell of the
samplesheet — must lie where projects_access.yaml lets the project read on that env
(`authorize_inputs`): its part of the agent's scratch, the common-data and pipelines
zones, or a directory it grants with `exec`. That is asked of the access file alone,
before any of those paths is looked at.

Before anything is copied or launched it then checks, AT THE LOCUS: every image the
stages run in is there (the staged .sif on a cluster, the docker image on a laptop);
every path the run binds exists; and a shared file the pipeline was BUILT with still
holds what it held then (`data_pins`). A file that changed launches, reported as
`degraded`, never as a bare success; so does a shared value the proof never ran the
pipeline with (`value_check`).

A run directory is Nextflow's launch directory, and `-resume` only works from the same
one. The first launch creates it (on a cluster, as one transfer of the whole directory),
or fills one that exists and holds nothing the launch writes — the project's own
directory, or an empty one made by hand — leaving its other files alone (on a cluster
the transfer lands under a staging name inside it and is moved into place by name);
a second call naming a `run_dir` that holds this pipeline launches there again without
re-copying (the samples.csv in place is the one used); when the directory holds an
EARLIER build of it — a script fixed, a stage re-sized — the files the build changed
are rewritten first (never params.yaml, launcher.sh or samples.csv, the run's own), so
`-resume` re-runs only the stages that read a changed file. Any other existing directory
is refused: one holding a different pipeline, one holding part of this one, one holding a
file or directory this launch would write, or one whose hand-edited file the new build
would write over.
"""
from __future__ import annotations

import csv
import glob
import hashlib
import io
import os
import base64
import re
import shlex
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Collection

import yaml

from agent.models import core_data
from agent.skills import cluster_jobs, compute_access, data_pins, stage_apptainer, submit_workflow, transfer, workspace
from agent.skills.container_build import image_present as _docker_image_present
from agent.skills.outcomes import proven, refused, broke, degraded, loop
from agent.skills.pipeline_record import PipelineRecord, load_pipeline_record, record_identity
from agent.skills.pipeline_render import (MANIFEST_PATH, RECORD_PATH, SAMPLESHEET_FILENAME,
                                          _edited_since_render, parse_manifest)
from agent.skills.pipeline_render_nextflow import OUTDIR_PARAM, RUN_LOCAL, SAMPLESHEET_PARAM, params_yaml_line
from agent.skills.snapshot import _SEEN_FN, _login_shell, _ssh_argv, _ssh_failure_hint

#: A params= value: a path, a word, a number. Nextflow pastes params into the pipeline's
#: shell commands, so a value never carries a character a shell would act on.
_VALUE_RE = re.compile(r"^[A-Za-z0-9_./+:,=@%-]{0,4096}$")
#: A SLURM walltime: minutes, M:S, H:M:S, D-H, D-H:M, D-H:M:S.
_WALLTIME_RE = re.compile(r"^(\d+|\d+:\d{2}|\d+:\d{2}:\d{2}|\d+-\d+|\d+-\d+:\d{2}|\d+-\d+:\d{2}:\d{2})$")
_SAMPLE_KEY = "sample"
_SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PARAMS_FILE = "params.yaml"
_LAUNCHER = "launcher.sh"
#: What a launch reads of a run directory beyond which files are there: the manifest
#: that names its build, the record that names its pipeline, the two files a launch's
#: params= and walltime= go into, and the samplesheet a re-launch runs.
_RUN_TEXTS = (MANIFEST_PATH, RECORD_PATH, _PARAMS_FILE, _LAUNCHER, SAMPLESHEET_FILENAME)
#: base64 sent per ssh hop by `_write_remote`: under the one-argument limit of a Linux
#: command line (128 KiB) with room for the paths around it. A multiple of 4, so a file
#: cut into pieces of this length is cut between base64 groups.
_WRITE_HOP_BYTES = 96_000
#: What a launch makes in a run directory beside the files it carries: Nextflow's own
#: directories, the launcher's, and the published results (the default outdir).
_LAUNCH_MAKES = ("work", "runs", ".nextflow", ".nextflow_home", OUTDIR_PARAM[1])
#: Where a first launch into a directory that already exists lands on the cluster before
#: its files are moved into place by name.
_INCOMING = ".incoming"


class _Refusal(Exception):
    """A gate said no before anything was copied or launched; carries the tagged return."""
    def __init__(self, result: dict):
        super().__init__(str(result.get("error", "")))
        self.result = result


def _refuse(code: str, error: str, **fields) -> _Refusal:
    return _Refusal(refused(code, success=False, error=error, **fields))


# ---------------------------------------------------------------------------
# The built pipeline
# ---------------------------------------------------------------------------

def _load_pipeline(pipeline: str, *, proving: bool = False) -> tuple[PipelineRecord, Path, dict[str, str], list[str]]:
    """The record, its directory, the manifest {relative path: sha256} and the files
    edited since it was built. `pipeline` is a name under the pipelines zone or an absolute
    path to a pipeline directory.

    A directory whose record carries no passed proof is not a built pipeline: a build
    writes its files into the scratch zone to prove them, and keeps that directory when
    the proof fails. Only the proof run itself (`proving`) launches one."""
    if not isinstance(pipeline, str) or not pipeline.strip():
        raise _refuse("run_production.pipeline_required",
                      "name a built pipeline, or give its directory",
                      remedy="list_installed_pipelines shows what is built; build_pipeline makes one")
    p = Path(pipeline)
    zone = workspace.pipelines_dir()
    pdir = p if p.is_absolute() else zone / pipeline

    def built() -> list[str]:
        return sorted(d.name for d in zone.iterdir() if (d / RECORD_PATH).is_file()) if zone.is_dir() else []
    if not (pdir / RECORD_PATH).is_file() or not (pdir / MANIFEST_PATH).is_file():
        raise _refuse("run_production.no_built_pipeline",
                      f"{pdir} is not a built pipeline (no {RECORD_PATH})",
                      built_pipelines=built(),
                      remedy="build_pipeline(description=…) first, or name one of built_pipelines")
    try:
        record = load_pipeline_record(pdir / RECORD_PATH)
    except Exception as e:
        raise _refuse("run_production.pipeline_record_invalid",
                      f"{pdir / RECORD_PATH} does not load as a pipeline record of this version "
                      f"(one built by an earlier version, or not one this system wrote): "
                      f"{type(e).__name__}: {str(e)[:300]}",
                      remedy="build the pipeline again from its description")
    if not proving and (record.proof is None or record.proof.verdict != "passed"):
        raise _refuse("run_production.pipeline_not_proven",
                      f"{pdir} is not a built pipeline: its record carries no passed proof. It is the directory "
                      f"a proof run was launched from, which a build keeps when that run fails",
                      built_pipelines=built(),
                      remedy="name a pipeline build_pipeline kept (built_pipelines); when its proof failed, change "
                             "the description and build again")
    manifest = parse_manifest((pdir / MANIFEST_PATH).read_text())
    return record, pdir, manifest, _edited_since_render(pdir, manifest)


def _carried_files(pdir: Path, manifest: Mapping[str, str]) -> list[str]:
    """Relative paths copied into a run directory: every file of the pipeline but the
    example samplesheet, plus the manifest that identifies the build."""
    rels = [rel for rel in sorted(manifest) if rel != SAMPLESHEET_FILENAME and (pdir / rel).is_file()]
    if MANIFEST_PATH not in rels:
        rels.append(MANIFEST_PATH)
    return rels


def _parse_params(text: str, where: str) -> dict:
    """params.yaml's values, as text — the file, not the record, because the file is
    the one a person edits after the build."""
    try:
        raw = yaml.safe_load(text) or {}
    except Exception as e:
        raise _refuse("run_production.params_unreadable",
                      f"{where} is not valid YAML: {type(e).__name__}: {str(e)[:200]}",
                      remedy="fix the file; it is read as `-params-file`")
    if not isinstance(raw, dict):
        raise _refuse("run_production.params_unreadable", f"{where} is not a mapping",
                      remedy="one `key: value` per line")
    return {str(k): ("" if v is None else str(v)) for k, v in raw.items()}


def _check_params(overrides: Optional[Mapping], text: str, where: str) -> None:
    """Refuse a params= key the pipeline lacks, or a value that is not a path, a word
    or a number — before anything is asked of the env."""
    allowed = set(_parse_params(text, where)) - {SAMPLESHEET_PARAM[0]}
    for key, value in (overrides or {}).items():
        k, sv = str(key), str(value)
        if k not in allowed:
            raise _refuse("run_production.unknown_param", f"{k!r} is not a parameter of this pipeline",
                          params=sorted(allowed),
                          remedy=f"params= takes the keys of {_PARAMS_FILE}; the samplesheet is always "
                                 f"{SAMPLESHEET_FILENAME} in the run directory")
        if not _VALUE_RE.fullmatch(sv):
            raise _refuse("run_production.unsafe_param_value",
                          f"params[{k!r}] is not a path, a word or a number: {sv[:80]!r}",
                          remedy=f"edit {_PARAMS_FILE} in the run directory for anything else")


def _with_params(text: str, overrides: Optional[Mapping], where: str) -> tuple[str, dict]:
    """params.yaml with each override written onto its key's own line, every other
    line (comments included) as it was, and the values it then holds. A key that is
    not on one `key: value` line of its own is refused, as is a file that does not
    read back each override as written."""
    _check_params(overrides, text, where)
    lines = text.splitlines(keepends=True)
    for key, value in (overrides or {}).items():
        k = str(key)
        at = [i for i, line in enumerate(lines) if line.split(":", 1)[0] == k]
        if len(at) == 1:
            lines[at[0]] = params_yaml_line(k, str(value)) + "\n"
        try:
            reads_back = len(at) == 1 and _parse_params("".join(lines), where).get(k) == str(value)
        except _Refusal:
            reads_back = False          # the line was part of a longer value: the edit broke it
        if not reads_back:
            raise _refuse("run_production.param_line_not_found",
                          f"{where} does not hold {k!r} on one `{k}: value` line of its own",
                          remedy=f"set it in {where} by hand, or launch without params[{k!r}]")
    return "".join(lines), _parse_params("".join(lines), where)


def _params_with_new_keys(text: str, template: str, where: str) -> tuple[str, list[str]]:
    """`text` (a run directory's params.yaml) with every key the pipeline's `template` has
    and it lacks appended as the template writes it, the comment above it included, so
    a run directory holding an earlier build takes a parameter the new build added;
    returns the text and the keys added. The run's own values are never touched."""
    have = set(_parse_params(text, where))
    lines = template.splitlines()
    added: list[str] = []
    blocks: list[str] = []
    for i, line in enumerate(lines):
        if line.startswith("#") or not line.strip() or ":" not in line:
            continue
        key = line.split(":", 1)[0]
        if key in have:
            continue
        comment = [lines[i - 1]] if i and lines[i - 1].startswith("#") else []
        blocks.append("\n".join(comment + [line]))
        added.append(key)
    if not added:
        return text, []
    return text.rstrip("\n") + "\n" + "\n".join(blocks) + "\n", added


_TIME_LINE_RE = re.compile(r"(?m)^#SBATCH --time=(\S*)")


def _launcher_args(over: Mapping[str, str]) -> list[str]:
    """The launcher's command line for this launch's values: `--key value` pairs, which
    launcher.sh forwards to Nextflow, where they win over params.yaml for that run."""
    return [a for k, v in over.items() for a in (f"--{k}", v)]


def _with_walltime(launcher: str, walltime: str, where: str) -> str:
    """launcher.sh with the manager job's time limit set to `walltime`."""
    text, n = _TIME_LINE_RE.subn(f"#SBATCH --time={walltime}", launcher, count=1)
    if not n:
        raise _refuse("run_production.launcher_without_time", f"{where} has no `#SBATCH --time=` line",
                      remedy=f"add one to {where} by hand, or launch without walltime=")
    return text


def _read_samplesheet(path: str, record: PipelineRecord) -> tuple[list[str], list[dict], str]:
    """The caller's samplesheet, checked against the columns the pipeline reads: its
    header, its rows, and the text the run keeps as its samples.csv (`_plain_sheet`)."""
    sp = Path(path)
    if not sp.is_file():
        raise _refuse("run_production.samplesheet_missing", f"samplesheet {path!r} is not a file on this machine",
                      remedy="give the local path of a CSV with one row per sample")
    try:
        text = sp.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise _refuse("run_production.samplesheet_not_utf8",
                      f"samplesheet {path!r} is not UTF-8 text ({e.reason} at byte {e.start})",
                      remedy="save it as `CSV UTF-8 (comma delimited)`; a spreadsheet's `Unicode Text` is "
                             "UTF-16 and tab-separated")
    header, rows = _check_samplesheet(text, record, path)
    return header, rows, _plain_sheet(text)


def _sheet_lines(text: str) -> list[list[str]]:
    """A samplesheet's lines as Nextflow's `splitCsv` reads them: split on every comma,
    blank lines skipped, nothing unquoted or trimmed. What a spreadsheet adds when it
    saves one is no part of any value: a byte-order mark (`CSV UTF-8`), and Windows or
    old-Mac line endings."""
    plain = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return [r for r in csv.reader(io.StringIO(plain), quoting=csv.QUOTE_NONE) if r]


def _plain_sheet(text: str) -> str:
    """`text` as a run keeps it for its samples.csv: the lines the launch read and
    checked (`_sheet_lines`), each ended by one newline, and nothing else. A script
    that reads the file itself then sees what Nextflow sees: no carriage return on a
    row's last value, no mark before the header, no last row a `read` loop drops for
    want of a newline."""
    return "".join(",".join(r) + "\n" for r in _sheet_lines(text))


def _check_samplesheet(text: str, record: PipelineRecord, where: str) -> tuple[list[str], list[dict]]:
    """A samplesheet's header and rows (`_sheet_lines`). Refused unless every row has
    the header's fields, no cell holds a quote or a leading or trailing space (Nextflow
    keeps both in the value), every column the pipeline reads is there, and every cell
    can be run: the sample names a directory and the files under it, a value a stage
    binds is pasted into its shell command (the rule params= values follow), and a path
    is absolute and plain."""
    lines = _sheet_lines(text)
    header = lines[0] if lines else []
    if "" in header:
        raise _refuse("run_production.samplesheet_malformed",
                      f"samplesheet {where}: the header {','.join(header)!r} has an empty column name; "
                      f"Nextflow refuses the sheet",
                      remedy="name every column, or drop the trailing comma from every line")
    for row in lines:
        if len(row) != len(header):
            raise _refuse("run_production.samplesheet_malformed",
                          f"samplesheet {where}: row {','.join(row)[:80]!r} has {len(row)} field(s) and the "
                          f"header {len(header)}; Nextflow drops extra fields and reads missing ones as empty",
                          remedy="one value per column on every row; a value holding a comma cannot be a cell")
        odd = [c for c in row if '"' in c or c != c.strip()]
        if odd:
            raise _refuse("run_production.samplesheet_unsafe_cell",
                          f"samplesheet {where}: {odd[:3]} keep their quotes or spaces as Nextflow reads them "
                          f"(unquoted, untrimmed)",
                          remedy="write each cell bare: no quotes, no spaces around the value")
    rows = [dict(zip(header, r)) for r in lines[1:]]
    need = [c.name for c in record.samplesheet.columns]
    missing = [c for c in need if c not in header]
    if missing:
        raise _refuse("run_production.samplesheet_columns",
                      f"samplesheet {where} lacks column(s) {missing}; the pipeline reads {need}",
                      required_columns=need, remedy="add the column(s); columns beyond these are carried through")
    if not rows:
        raise _refuse("run_production.samplesheet_empty", f"samplesheet {where} has no rows",
                      remedy="one row per sample under the header line")
    ids = [r.get(_SAMPLE_KEY, "") for r in rows]
    if any(not s for s in ids) or len(set(ids)) != len(ids):
        raise _refuse("run_production.samplesheet_sample_ids",
                      "every row needs a unique, non-empty `sample`",
                      remedy="`sample` is the row key: it tags every task and names results/<sample>/")
    for col in record.samplesheet.columns:
        cells = [r.get(col.name, "") for r in rows]
        if col.name == _SAMPLE_KEY:
            bad, rule = [c for c in cells if not _SAMPLE_RE.fullmatch(c)], \
                "letters, digits and ._-, starting with a letter or digit (it names a directory)"
        elif col.value_kind in ("path", "prefix"):
            relative = [c for c in cells if not c.startswith("/")]
            if relative:
                raise _refuse("run_production.samplesheet_relative_path",
                              f"column {col.name!r} must hold absolute paths at the locus; got {relative[:3]}",
                              remedy="absolute paths for data: a run resolves relative ones against its launch directory")
            bad, rule = [c for c in cells if not cluster_jobs._ABS_SAFE_PATH_RE.fullmatch(c)], "an absolute path of letters, digits and ._/+-"
        elif col.placeholder != col.name:                       # binds a placeholder of a stage's command
            bad, rule = [c for c in cells if not _VALUE_RE.fullmatch(c)], "a path, a word or a number (it is pasted into a command)"
        else:                                                   # read only by a script, through the sheet
            continue
        if bad:
            raise _refuse("run_production.samplesheet_unsafe_cell",
                          f"samplesheet {where}: column {col.name!r} holds {bad[:3]}; each cell must be {rule}",
                          remedy=f"rename or move the value(s) so column {col.name!r} holds {rule}")
    return header, rows


def _bound_paths(record: PipelineRecord, effective: Mapping[str, str], rows: list[dict]) -> tuple[dict[str, str], list[str], list[str]]:
    """What the run binds at the locus: {param key: absolute path} for the shared path
    parameters, the prefixes (an index family) among them, and every file the run
    stages: each shared file, each path cell of the samplesheet, and the index files
    the record stages beside a path. A path one parameter names as a file and another
    as a prefix (a FASTA, and the index built beside it) is in both lists. A relative
    parameter value names a file inside the run directory (a carried script) and is
    not checked at the locus."""
    shared: dict[str, str] = {}
    prefixes: list[str] = []
    files: list[str] = []

    def stage(path: str, indexes, what: str) -> None:
        for p in [path, *(ix.beside(path) for ix in indexes)]:
            if p is None:
                exts = [ix.strip for ix in indexes if ix.beside(path) is None]
                raise _refuse("run_production.index_not_beside",
                              f"{what} is {path!r}, which does not end in {exts[0]!r}: the file the "
                              f"description names beside it by that ending cannot be found beside this one",
                              remedy=f"give a path ending in {exts[0]!r}, with its companion file beside it")
            if p not in files:
                files.append(p)

    for p in record.params:
        if p.kind != "shared" or p.value_kind not in ("path", "prefix"):
            continue
        key = p.name.lower()
        val = effective.get(key, "")
        if not val.startswith("/"):
            continue
        shared[key] = val
        if p.value_kind == "prefix":
            prefixes.append(val)
        else:
            stage(val, p.index_files, f"params.{key}")
    for r in rows:
        for c in record.samplesheet.columns:
            if c.value_kind == "path" and r.get(c.name):
                stage(r[c.name], c.index_files, f"column {c.name!r} of sample {r.get(_SAMPLE_KEY)!r}")
    return shared, prefixes, files


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------

_ZONE_TARGET = {"scratch": compute_access.get_agent_scratch_target,
                "pipelines": compute_access.get_agent_pipelines_target}


def _results_dir(run_dir: str, effective: Mapping[str, str]) -> str:
    """Where the run publishes: params.yaml's outdir, resolved against the run
    directory Nextflow starts in. An empty outdir is refused: main.nf publishes to
    `${params.outdir}/<sample>`, which would be `/<sample>`."""
    outdir = effective.get(OUTDIR_PARAM[0], OUTDIR_PARAM[1])
    if not outdir.strip():
        raise _refuse("run_production.outdir_empty", "params.yaml sets outdir to nothing; every sample "
                      "would publish to /<sample>",
                      remedy=f"set outdir to a directory (the default is {OUTDIR_PARAM[1]!r}, inside the run directory)")
    return os.path.normpath(os.path.join(run_dir, outdir))


def _authorize_outdir(project: dict, env: dict, outdir: str) -> None:
    """An outdir outside the run directory, with exec checked for it: the job writes
    the results there. A zone for reference data or images is refused."""
    zone = transfer._classify_zone_and_authorize(project=project, env=env, remote_abs_path=outdir,
                                                 primitive_name="run_production_pipeline")["zone"]
    if zone in ("common_data", "container_upload"):
        raise _refuse("run_production.outdir_zone",
                      f"outdir {outdir} is in the env's {zone} zone, which holds reference data and images, not results",
                      remedy="publish inside the run directory (the default), or to a directory the project grants with exec")


def _authorize_run_dir(project: dict, env: dict, env_name: str, run_dir: str) -> str:
    """The zone `run_dir` falls in, with upload AND exec checked for it: a run writes
    files there and the job runs there."""
    zone = transfer._classify_zone_and_authorize(
        project=project, env=env, remote_abs_path=f"{run_dir}/main.nf", primitive_name="upload")
    name = zone["zone"]
    if name in ("common_data", "container_upload"):
        raise _refuse("run_production.run_dir_zone",
                      f"{run_dir} is in the env's {name} zone, which holds reference data and images, not runs",
                      remedy="use the env's pipelines zone, the agent's scratch, or a directory the project grants with upload+exec")
    if name == "project_path":
        compute_access.check_permission(project, env_name, run_dir, "run_production_pipeline")
    else:
        compute_access.check_env_target_capability(project, env_name, _ZONE_TARGET[name](env),
                                                   "run_production_pipeline", zone["auth_target"])
    return name


def may_read(project: dict, env: dict, path: str) -> Optional[str]:
    """None when a run of `project` may read `path` on `env`, or why it may not. A run
    reads where the project lets a job work (`OPERATION_REQUIRES["pipeline_input"]`):
    its own part of the agent's scratch, the env's common-data and pipelines zones, and
    the directories it grants with `exec`. A `..` segment is refused: the path a job
    opens is the one written, which a link can lead elsewhere than its tidied form."""
    if ".." in path.split("/"):
        return f"path {path!r} holds a '..' segment; write the path it names"
    try:
        transfer._classify_zone_and_authorize(project=project, env=env, remote_abs_path=path,
                                              primitive_name="pipeline_input")
    except compute_access.PermissionDenied as e:
        return str(e)
    return None


def authorize_inputs(project: dict, env: dict, paths: Collection[str], prefixes: Collection[str] = ()) -> None:
    """Refuse (`run_production.inputs_not_granted`) a run that binds a path the project
    may not read on the env (`may_read`). Read off projects_access.yaml alone, so it is
    asked before anything looks at a path. A prefix names a family of files beside it,
    so the directory that holds the family is what must be readable: a prefix that is a
    granted directory's own path would take in that directory's neighbours."""
    name, env_name = project.get("name", "?"), env.get("name", "?")
    denied: dict[str, str] = {}
    for path, where in [*((p, p) for p in paths), *((p, os.path.dirname(p)) for p in prefixes)]:
        # a `..` anywhere in what was written is refused as written, a prefix's last part included
        why = may_read(project, env, path if ".." in path.split("/") else where)
        if why is not None:
            denied.setdefault(path, why)
    if not denied:
        return
    scratch = (compute_access.get_agent_scratch_target(env) or {}).get("path") or ""
    roots = [f"{scratch.rstrip('/')}/{name}" if scratch else "",
             *((get(env) or {}).get("path") or "" for get in (compute_access.get_agent_common_data_target,
                                                               compute_access.get_agent_pipelines_target)),
             *(d.get("path") or "" for d in compute_access.get_project_directories(project, env_name))]
    # each as a folder's path, however the access file spells it (a zone's path often ends in `/`)
    readable = [r for r in dict.fromkeys(root.rstrip("/") or root for root in roots)
                if r and may_read(project, env, r) is None]
    first = next(iter(denied))
    raise _refuse("run_production.inputs_not_granted",
                  f"{len(denied)} path(s) the run would read lie outside what project {name!r} may read on "
                  f"{env_name!r}: {list(denied)[:5]}" + (f" (+{len(denied) - 5} more)" if len(denied) > 5 else "")
                  + f". {denied[first]}",
                  **_first("inputs_not_granted", list(denied)),
                  **_first("folders", sorted({os.path.dirname(p) for p in denied})),
                  may_read=readable,
                  remedy=f"none of these paths was looked at and nothing was launched. Put the data under one "
                         f"of `may_read` (upload(…) sends it there), or grant its folder: in projects_access.yaml "
                         f"(./scripts/config.sh), a `directories` entry of project {name!r} with env {env_name!r}, "
                         f"the folder's path and permissions that include `exec`")


# ---------------------------------------------------------------------------
# The locus: images, paths, the data pins
# ---------------------------------------------------------------------------

def _stage_images(record: PipelineRecord) -> list[dict]:
    """One entry per distinct image the stages run in."""
    seen: dict[str, dict] = {}
    for s in record.stages:
        key = s.image or s.name
        if key not in seen:
            seen[key] = {"image": s.image, "sif_path": s.sif_path, "request_key": s.request_key,
                         "env_name": s.env_name, "stages": []}
        seen[key]["stages"].append(s.name)
    return list(seen.values())


def _check_images_local(record: PipelineRecord) -> None:
    missing = [im for im in _stage_images(record) if not im["image"] or not _docker_image_present(im["image"])]
    if missing:
        raise _refuse("run_production.image_missing",
                      f"{len(missing)} image(s) the pipeline runs in are not in the local Docker daemon: "
                      f"{[im['image'] for im in missing]}",
                      missing_images=missing,
                      remedy="`docker pull <image>` for one named by a registry digest, `docker load -i "
                             "<workspace>/environments/<env>/<env>.tar` for one built here, or freeze the env again")


def _check_images_cluster(record: PipelineRecord, env: dict, env_name: str, project_name: str, timeout: int) -> None:
    images = _stage_images(record)
    unnamed = [im for im in images if not im["sif_path"]]
    if unnamed:
        raise _refuse("run_production.built_without_cluster",
                      f"the pipeline was built without a .sif path for {[im['image'] for im in unnamed]}",
                      remedy=f"build_pipeline(description=<the `description` in {RECORD_PATH}>, compute_env="
                             f"{env_name!r}, overwrite=True) so nextflow.config names the staged images")
    zone = str((compute_access.get_container_upload_target(env) or {}).get("path") or "").rstrip("/")
    elsewhere = [im for im in images
                 if zone and not (im["sif_path"] == zone or im["sif_path"].startswith(zone + "/"))]
    if elsewhere:
        # Staging writes into the env's CURRENT container zone; a pipeline built before that
        # zone moved names paths nothing will ever stage to, so "stage it" would loop.
        raise _refuse("run_production.built_for_other_zone",
                      f"the pipeline was built when {env_name!r} kept its images elsewhere: "
                      f"{[im['sif_path'] for im in elsewhere]} are not under its container zone {zone!r}",
                      sif_paths=[im["sif_path"] for im in elsewhere], container_zone=zone,
                      remedy=f"build it again so nextflow.config names the current zone: build_pipeline("
                             f"description=<the `description` in {RECORD_PATH}>, compute_env={env_name!r}, "
                             f"overwrite=True)")
    not_staged = []
    for im in images:
        staged = stage_apptainer._remote_sif_exists(env, im["sif_path"], timeout=min(timeout, 120))
        if staged is None:
            # No answer is not "not staged": staging again would build and send an image
            # that may be there already.
            raise _Refusal(broke("run_production.input_check_ssh_failed",
                                 error=f"could not ask {env_name!r} whether {im['sif_path']} is staged: "
                                       f"the ssh hop gave no answer",
                                 remedy=f"nothing was launched; check the ssh session to "
                                        f"{env.get('host', env_name)!r} is open, then launch again"))
        if not staged:
            not_staged.append(im)
    if not_staged:
        calls = [f"stage_apptainer_image(project_name={project_name!r}, compute_env_name={env_name!r}, "
                 f"freeze_request_key={im['request_key']!r})" for im in not_staged]
        raise _refuse("run_production.sif_not_staged",
                      f"{len(not_staged)} image(s) are not staged on {env_name!r}: "
                      f"{[im['sif_path'] for im in not_staged]}",
                      not_staged=not_staged, remedy="stage each first: " + "; ".join(calls))


#: The most names, values or paths one list in a launch's answer holds: a samplesheet
#: may hold thousands of rows.
_LISTED = 50


def _first(key: str, items: list[str]) -> dict:
    """{key: the first `_LISTED` of `items`}, and `<key>_count` when that is not all of them."""
    return {key: items[:_LISTED], **({f"{key}_count": len(items)} if len(items) > _LISTED else {})}


def _missing_inputs(missing: list[str], where: str, locus: str, remedy: str) -> _Refusal:
    return _refuse("run_production.inputs_missing",
                   f"{len(missing)} bound path(s) do not exist {where}: {missing[:5]}"
                   + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""),
                   **_first("missing_inputs", missing), locus=locus, remedy=remedy)


def _check_paths_local(paths: list[str], prefixes: list[str]) -> None:
    missing = [p for p in paths if not os.path.exists(p)]
    missing += [p for p in prefixes if not glob.glob(p + "*")]
    if missing:
        raise _missing_inputs(missing, "on this machine", "local",
                              "fix the samplesheet or params.yaml; a prefix names a family of files (<prefix>*)")


def _remote_prefixes_exist(env: dict, prefixes: list[str], *, timeout: int) -> dict:
    """{ok, missing} for index-family prefixes: a prefix exists when `<prefix>*` matches."""
    clean = [p for p in prefixes if p]
    if not clean:
        return {"ok": True, "missing": []}
    bad = [p for p in clean if not cluster_jobs._ABS_SAFE_PATH_RE.fullmatch(p)]
    if bad:
        raise _refuse("run_production.unsafe_input_path",
                      f"path(s) hold characters a remote check cannot carry: {bad[:5]}")
    checks = _SEEN_FN + "; ".join(f'fresh "$(dirname {shlex.quote(p)})"; compgen -G {shlex.quote(p + "*")} > /dev/null '
                                  f'|| echo MISSING:{shlex.quote(p)}' for p in clean)
    argv = _ssh_argv(env, _login_shell(checks))
    res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
        raise _Refusal(broke("run_production.input_check_ssh_failed",
                             error=f"remote prefix check ssh failed (rc={res.returncode}): "
                                   f"{(res.stderr or '').strip()[:300]}", **({"hint": hint} if hint else {})))
    missing = [ln.split("MISSING:", 1)[1] for ln in (res.stdout or "").splitlines() if ln.startswith("MISSING:")]
    return {"ok": not missing, "missing": missing}


def _remote_listings(env: dict, *, families: list[str], directories: list[str], timeout: int) -> dict:
    """{"family": {prefix: listing}, "directory": {path: listing}} for index families and
    directories on the cluster: each file's name and size from one `find` per path (a
    family's files beside the prefix, a directory's tree), one ssh hop, no file read.
    Links are read through, as `core_data.listing_for_path` reads them here. A listing
    is a `core_data.FileListing`, or None for a path holding more than
    `LISTING_MAX_FILES` files: the walk stops there, since it runs on a login node."""
    asked = [("family", p) for p in families if p] + [("directory", p) for p in directories if p]
    out: dict[str, dict] = {"family": {}, "directory": {}}
    if not asked:
        return out
    bad = [p for _, p in asked if not cluster_jobs._ABS_SAFE_PATH_RE.fullmatch(p)]
    if bad:
        raise _refuse("run_production.unsafe_input_path",
                      f"path(s) hold characters a remote check cannot carry: {bad[:5]}")
    q, cap = shlex.quote, core_data.LISTING_MAX_FILES + 1
    finds = []
    for i, (kind, path) in enumerate(asked):
        if kind == "family":
            beside, stem = os.path.split(path)
            where, name = f"{q(beside)} -mindepth 1 -maxdepth 1 -name {q(stem + '*')}", "%f"
        else:
            beside, where, name = path, q(path), "%P"
        fmt = f"LISTED {i} %s {name}\\n"                    # the newline is find's to write
        # -L: a link is the file or directory it leads to; `-type l` is then a link to nothing
        finds.append(f"fresh {q(beside)}; find -L {where} \\( -type f -o -type l \\) -printf {q(fmt)} "
                     f"2>/dev/null | head -n {cap}")
    res = subprocess.run(_ssh_argv(env, _login_shell(_SEEN_FN + "; ".join(finds))), capture_output=True,
                         text=True, timeout=timeout)
    if res.returncode != 0:
        hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
        raise _Refusal(broke("run_production.input_check_ssh_failed",
                             error=f"remote listing ssh failed (rc={res.returncode}): "
                                   f"{(res.stderr or '').strip()[:300]}", **({"hint": hint} if hint else {})))
    seen: dict[int, list[tuple[str, int]]] = {i: [] for i in range(len(asked))}
    for line in (res.stdout or "").splitlines():
        m = re.fullmatch(r"LISTED (\d+) (\d+) (.+)", line)
        if m and int(m[1]) in seen:
            seen[int(m[1])].append((m[3], int(m[2])))
    for i, (kind, path) in enumerate(asked):
        out[kind][path] = core_data.listing_of(seen[i]) if len(seen[i]) < cap else None
    return out


def _check_paths_cluster(env: dict, paths: list[str], prefixes: list[str], *, timeout: int) -> None:
    res = cluster_jobs.remote_paths_exist(env, paths, timeout=timeout)
    if "error" in res and not res.get("missing_paths"):
        raise _Refusal({**res, "code": "run_production.input_check_ssh_failed"} if res.get("outcome") == "broke"
                       else res)
    missing = [*res.get("missing_paths", []), *_remote_prefixes_exist(env, prefixes, timeout=timeout)["missing"]]
    if missing:
        raise _missing_inputs(missing, "on the cluster", "cluster",
                              "upload the data (or point the samplesheet / params.yaml at data already there)")


def _value_check(record: PipelineRecord, effective: Mapping[str, str], rows: list[dict]) -> dict:
    """The values this launch binds against what the proof ran the pipeline with:
    {status: checked, unproven: [{param, values, proven}], new_samplesheet_values: [the same]}.

    `unproven` is a SHARED value (a params.yaml key) the proof never ran: one setting for
    every sample, so another value is the pipeline in a mode it was not proven in.
    Legitimate, but not one to start without being told, and the launch is marked for it.

    `new_samplesheet_values` is a samplesheet value column (never the sample's name)
    holding a value the build's rows did not: what a samplesheet is for (a seed, an
    accession, a condition), so it is listed and the launch is not marked. A column
    whose every row is its own value lists its first `_LISTED` and states how many
    there are (`values_count`)."""
    def new(bound: dict[str, set], ran_with: dict[str, set]) -> list[dict]:
        return [{"param": name.lower(), **_first("values", sorted(values - ran_with[name])),
                 **_first("proven", sorted(ran_with[name]))}
                for name, values in sorted(bound.items()) if values - ran_with[name]]

    shared = [p for p in record.params if p.kind == "shared" and p.value_kind == "value"]
    columns = [c for c in record.samplesheet.columns if c.value_kind == "value" and c.name != _SAMPLE_KEY]
    return {"status": "checked",
            "unproven": new({p.name: {effective.get(p.name.lower(), "")} for p in shared},
                            {p.name: {str(p.default or "")} for p in shared}),
            "new_samplesheet_values": new(
                {c.placeholder: {r.get(c.name, "") for r in rows} for c in columns if rows},
                {c.placeholder: {r.get(c.name, "") for r in record.samplesheet.rows} for c in columns})}


def _observe_cluster(env: dict, paths: list[str], *, timeout: int) -> dict:
    """{path: {exists, sha256, is_dir, size_bytes}} observed on the cluster: the sidecar
    hash where the download job left one, never a hash computed on the head node; a
    file's size, and whether the path is a directory."""
    from agent.skills.acquire_data import _probe_cluster_path
    observed: dict[str, dict] = {}
    for path in paths:
        probe = _probe_cluster_path(env, path, timeout=timeout)
        if "error" in probe:
            observed[path] = {"exists": None, "sha256": "", "probe_error": probe["error"]}
        else:
            observed[path] = {"exists": bool(probe.get("exists")), "sha256": probe.get("sha256") or "",
                              "is_dir": bool(probe.get("is_dir")), "size_bytes": probe.get("size_bytes")}
    return observed


def _reference_check(record: PipelineRecord, shared: Mapping[str, str], *, locus: str,
                     env: dict, timeout: int) -> dict:
    """The shared files this run binds against what the pipeline was BUILT with
    (`record.inputs`); one verdict (`data_pins.status_of`). A prefix parameter names a
    family of files (an index), observed as such rather than as one file; a path another
    parameter also names as a file is observed as that file too, each under its own
    parameter."""
    if not shared:
        return {"status": data_pins.NOT_ATTEMPTED, "reason": "the pipeline binds no shared path parameter",
                "locus": locus, "findings": []}
    observed: dict[str, dict] = {}
    if locus == "cluster":
        families = {p.name.lower() for p in record.params if p.kind == "shared" and p.value_kind == "prefix"}
        plain = sorted({path for slot, path in shared.items() if slot not in families})
        seen = _observe_cluster(env, plain, timeout=timeout) if plain else {}
        listed = _remote_listings(env, families=sorted({path for slot, path in shared.items() if slot in families}),
                                  directories=[path for path in plain if seen[path].get("is_dir")], timeout=timeout)
        for slot, path in shared.items():
            if slot in families:
                listing = listed["family"][path]            # None: more files than are listed
                observed[slot] = {"exists": listing is None or listing.files > 0,
                                  "listing": listing.model_dump() if listing else None}
            else:
                listing = listed["directory"].get(path)
                observed[slot] = {**seen[path], "listing": listing.model_dump() if listing else None}
    # Five answers, stated apart (`data_pins.status_of`): a file the pipeline was built with
    # that CHANGED (diverged: the run launches, downgraded); one that could not be compared
    # at this locus (unverified: downgraded too, the anchor existed); every one matched by
    # content (verified); every one matched or, having no content hash, agreed by size
    # (same_size); and a file the pipeline was never built with (unanchored: a new
    # reference, nothing to compare, said so, never rounded up into a verdict either way).
    check = data_pins.check_bound_inputs([i.model_dump() for i in record.inputs], shared, locus=locus,
                                         observed=observed)
    out = {"status": check["status"], "findings": check["findings"], "counts": check["counts"], "locus": locus}
    out["summary"] = data_pins.summarize(out)
    return out


def _disclose(result: dict, reference_check: Mapping, value_check: Mapping) -> dict:
    """Attach the data-pin verdict and the value check, and DOWNGRADE a launch that
    could not stand behind its data or its shared values. Neither refuses — re-running
    against a newer reference, or in a mode the proof never ran, is legitimate; doing
    it without being told is the failure this closes. A reference that agrees with its
    anchor by size, and a samplesheet value the build's rows did not hold, are stated
    in the answer and downgrade nothing."""
    if not isinstance(result, dict):                            # pragma: no cover
        return result
    out = {**result, "reference_check": dict(reference_check), "value_check": dict(value_check)}
    if out.get("outcome") != "proven":
        return out
    status = reference_check.get("status")
    rest = {k: v for k, v in out.items() if k not in ("outcome", "code")}
    if status == data_pins.DIVERGED:
        return degraded("run_production.reference_diverged", **rest,
                        reference_divergence=reference_check.get("summary", ""))
    if status == data_pins.UNVERIFIED:
        return degraded("run_production.reference_unverified", **rest,
                        reference_divergence=reference_check.get("summary", ""))
    if value_check.get("unproven"):
        return degraded("run_production.values_unproven", **rest)
    return out


# ---------------------------------------------------------------------------
# The run directory
# ---------------------------------------------------------------------------

def _remote_run_dir_state(env: dict, run_dir: str, rels: list[str], *, timeout: int) -> dict:
    """What `run_dir` holds on the cluster: whether it exists, the names at its top,
    which of the carried files `rels` it lacks and the sha256 of those it holds, whether
    it holds a samplesheet, and the text of each of `_RUN_TEXTS` there ("" when absent).
    One ssh hop."""
    q = shlex.quote
    script = (_SEEN_FN + f'seen {q(run_dir)} && echo EXISTS=1 || echo EXISTS=0; '
              + "".join(f'seen {q(run_dir + "/" + rel)} || echo {q("MISSING=" + rel)}; ' for rel in rels)
              + f'seen {q(run_dir + "/" + SAMPLESHEET_FILENAME)} && echo SHEET=1 || echo SHEET=0; '
              # what else is there: a first launch may fill a directory holding nothing it writes
              + f"( cd {q(run_dir)} 2>/dev/null && ls -A1 | sed 's/^/ENTRY /' ); "
              # `echo` after `cat` ends a file that has no last newline before the END line
              + "".join(f'echo {q("BEGIN " + rel)}; cat {q(run_dir + "/" + rel)} 2>/dev/null; echo; '
                        f'echo {q("END " + rel)}; ' for rel in _RUN_TEXTS)
              + f"( cd {q(run_dir)} 2>/dev/null && sha256sum -- {' '.join(q(r) for r in rels)} "
                f"2>/dev/null | sed 's/^/SUM /' ); "
              # the run's own jobs: the manager runs in run_dir, its tasks under run_dir/work
              + cluster_jobs.jobs_in_dir_sh(run_dir))
    argv = _ssh_argv(env, _login_shell(script))
    res = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        hint = _ssh_failure_hint(res.stderr or "", env.get("host", "?"))
        raise _Refusal(broke("run_production.run_dir_probe_failed",
                             error=f"could not inspect {run_dir} on the cluster (rc={res.returncode}): "
                                   f"{(res.stderr or '').strip()[:300]}", **({"hint": hint} if hint else {})))
    lines = (res.stdout or "").splitlines()
    # the scheduler's lines come after every file's text, never read from inside one
    live, said = cluster_jobs.jobs_in_dir(lines[lines.index(f"END {_RUN_TEXTS[-1]}") + 1:])
    if said is not None:
        raise _Refusal(broke("run_production.run_dir_probe_failed",
                             error=f"the scheduler could not say whether a run of {run_dir} is still "
                                   f"queued or running (squeue failed: {said[:300]}); "
                                   f"a launch must not start over one",
                             remedy="launch again in a minute; `squeue -u $USER` on the login node says "
                                    "whether the scheduler answers"))
    head = lines[:lines.index(f"BEGIN {_RUN_TEXTS[0]}")]     # the markers come before any file's text
    texts = {}
    for rel in _RUN_TEXTS:
        a, b = lines.index(f"BEGIN {rel}"), lines.index(f"END {rel}")
        texts[rel] = "\n".join(lines[a + 1:b])
    sums = {m[2]: m[1] for m in (re.fullmatch(r"SUM ([0-9a-f]{64})  (.+)", ln) for ln in lines) if m}
    return {"exists": "EXISTS=1" in lines,
            "entries": [ln[len("ENTRY "):] for ln in head if ln.startswith("ENTRY ")],
            "missing": [ln[len("MISSING="):] for ln in lines if ln.startswith("MISSING=")],
            "samplesheet": "SHEET=1" in lines, "texts": texts, "sums": sums,
            "live": live}


def _local_run_dir_state(run_dir: Path, rels: list[str], jobs: list[dict]) -> dict:
    """`_remote_run_dir_state`, for a run directory on this machine; `jobs` are the
    job manager's running jobs, and one whose working directory is `run_dir` is a run
    in progress."""
    here = run_dir.resolve()
    live = [f"{j.get('job_id')} running" for j in jobs
            if j.get("working_dir") and Path(j["working_dir"]).resolve() == here]
    return {"exists": run_dir.exists(), "missing": [rel for rel in rels if not (run_dir / rel).is_file()],
            "entries": sorted(p.name for p in run_dir.iterdir()) if run_dir.is_dir() else [],
            "samplesheet": (run_dir / SAMPLESHEET_FILENAME).is_file(),
            "texts": {rel: (run_dir / rel).read_text() if (run_dir / rel).is_file() else ""
                      for rel in _RUN_TEXTS},
            "sums": {rel: core_data.sha256_file(run_dir / rel) for rel in rels
                     if (run_dir / rel).is_file()},
            "live": live}


def _write_remote(env: dict, run_dir: str, texts: Mapping[str, str], *, timeout: int,
                  modes: Optional[Mapping[str, int]] = None) -> None:
    """Write files of a run directory on the cluster: each sent as base64 (one line, so
    any login shell passes it intact), written beside the file and moved over it, so a
    failed write never leaves a file half written; a file in `modes` gets those
    permission bits (a script that must stay executable). Files travel in ssh hops of
    at most `_WRITE_HOP_BYTES` of base64 each. A file larger than one hop travels in
    pieces gathered beside it (`<file>.b64`), and is moved over the file only when what
    they decode to has the file's sha256; a hop that fails midway leaves the pieces
    there, and the next write of the file starts them over."""
    if not texts:
        return
    q = shlex.quote
    hops: list[list[str]] = [[]]
    size = 0
    for rel, text in texts.items():
        path = f"{run_dir}/{rel}"
        data = text.encode()
        b64 = base64.b64encode(data).decode()
        make = f"mkdir -p {q(path.rsplit('/', 1)[0])}"
        chmod = f" && chmod {modes[rel]:o} {q(path)}" if modes and rel in modes else ""
        land = f"mv {q(path + '.tmp')} {q(path)}{chmod} && echo {q('WROTE=' + rel)}"
        if len(b64) > _WRITE_HOP_BYTES:
            tmp, gathered = q(path + ".tmp"), q(path + ".b64")
            hops += [[f"{make} && printf %s {b64[i:i + _WRITE_HOP_BYTES]} {'>>' if i else '>'} {gathered}"]
                     for i in range(0, len(b64), _WRITE_HOP_BYTES)]
            # sha256sum is the cluster's; shasum is what a Mac's shell has
            hops.append([f"base64 -d < {gathered} > {tmp} && rm -f {gathered} && "
                         f"if [ \"$( (sha256sum < {tmp} 2>/dev/null || shasum -a 256 < {tmp}) | cut -d' ' -f1)\" "
                         f"= {hashlib.sha256(data).hexdigest()} ]; then {land}; else rm -f {tmp}; "
                         f"echo {q('the pieces of ' + rel + ' did not add up to the file')} >&2; exit 1; fi"])
            hops.append([])
            size = 0
            continue
        if hops[-1] and size + len(b64) > _WRITE_HOP_BYTES:
            hops.append([])
            size = 0
        size += len(b64)
        hops[-1].append(f"{make} && printf %s {b64} | base64 -d > {q(path + '.tmp')} && {land}")
    wrote: list[str] = []
    for hop in filter(None, hops):
        res = subprocess.run(_ssh_argv(env, _login_shell(" && ".join(hop))), capture_output=True, text=True,
                             timeout=timeout)
        wrote += [ln[len("WROTE="):] for ln in (res.stdout or "").splitlines() if ln.startswith("WROTE=")]
        if res.returncode != 0:
            raise _Refusal(broke("run_production.config_write_failed",
                                 error=f"could not rewrite {sorted(set(texts) - set(wrote))} in {run_dir} "
                                       f"(rc={res.returncode}): {(res.stderr or '').strip()[:300]}",
                                 rewritten=wrote))


def _set_modes_remote(env: dict, run_dir: str, modes: Mapping[str, int], *, timeout: int) -> None:
    """Give files of a run directory on the cluster their permission bits; one ssh hop.
    A wire need not carry them: Globus writes each file with the cluster's default mode,
    and a stage that runs its script by name, with no interpreter before it, is then
    refused by the shell (exit 126)."""
    if not modes:
        return
    q = shlex.quote
    by_mode: dict[int, list[str]] = {}
    for rel, mode in sorted(modes.items()):
        by_mode.setdefault(mode, []).append(q(f"{run_dir}/{rel}"))
    # A transfer wrote these from another node a moment ago, and this node may still hold
    # "not there" for them: `seen` has it look again before chmod is asked.
    script = (_SEEN_FN + "".join(f"seen {path} || :; " for _, paths in sorted(by_mode.items()) for path in paths)
              + " && ".join(f"chmod {mode:o} {' '.join(paths)}" for mode, paths in sorted(by_mode.items())))
    res = subprocess.run(_ssh_argv(env, _login_shell(script)), capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise _Refusal(broke("run_production.modes_not_set",
                             error=f"the run's files are in {run_dir}, but the permission bits of {sorted(modes)} "
                                   f"could not be set (rc={res.returncode}): {(res.stderr or '').strip()[:300]}",
                             remedy="nothing was launched; launch again: the run's files are in place, and every "
                                    "launch sets these bits"))


def _launch_names(rels: Collection[str]) -> set[str]:
    """The top-level names a launch writes in a run directory: the carried files and the
    directories holding them, the samplesheet, what Nextflow and the launcher make, and
    the staging name a cluster launch lands under."""
    return {rel.split("/", 1)[0] for rel in rels} | {SAMPLESHEET_FILENAME, _INCOMING, *_LAUNCH_MAKES}


def _reuse_or_refuse(state: Mapping, *, ours: str, run_dir: str, samplesheet: str, local: bool,
                     names: Collection[str], identity: str) -> tuple[bool, list[str]]:
    """(reused, refresh). reused is True when `run_dir` already holds a run of THIS
    pipeline (`identity`: its name): of this build, a re-launch with nothing copied; or
    of an earlier build of it, and then `refresh` lists the carried files the launch
    rewrites from this build before resuming — never params.yaml,
    launcher.sh or samples.csv, which are the run's own (a re-launch given a samplesheet
    replaces samples.csv itself: `_sheet_change`). reused is False when the
    directory does not exist yet, or exists holding none of `names` (the first launch
    fills it, its other files untouched). Anything else is refused, so a launch never
    writes over files it did not put there, and never starts in a directory its first
    copy did not finish."""
    manifest = state["texts"][MANIFEST_PATH].strip()
    if state["live"]:
        job = state["live"][0].split()[0]
        raise _refuse("run_production.run_in_progress",
                      f"{run_dir} has a run still going (job, state: {state['live']}); a second "
                      f"launch would change what it runs or race it for the directory",
                      remedy=(f"wait for it (check_job(job_id={job!r}, wait_s=300)) or stop it "
                              f"(cancel_job(job_id={job!r})), then launch again" if local else
                              f"wait for it (cluster_job_status(…, job_id={job!r}, wait_s=300)) or cancel it, "
                              f"then launch again"))
    if "main.nf" in state["missing"]:
        taken = sorted(set(state.get("entries", ())) & set(names)) if state["exists"] else []
        if _INCOMING in taken:
            raise _refuse("run_production.run_dir_exists",
                          f"{run_dir} holds {_INCOMING}, left by a launch whose copy did not finish",
                          remedy=f"remove {run_dir}/{_INCOMING} (nothing of it was moved into place), "
                                 f"then launch again")
        if taken:
            raise _refuse("run_production.run_dir_exists",
                          f"{run_dir} already holds {taken}, which this launch writes",
                          remedy="move them aside, or name a run directory the launch may fill: one that "
                                 "does not exist yet, or one holding nothing the launch writes")
        if not samplesheet:
            raise _refuse("run_production.samplesheet_required",
                          f"{run_dir} holds no run yet and no samplesheet was given",
                          remedy="samplesheet=<local CSV>: one row per sample; it becomes the run's samples.csv")
        return False, []
    refresh: list[str] = []
    if manifest and manifest != ours.strip():
        try:
            theirs = parse_manifest(manifest)
        except ValueError:
            theirs = None
        if theirs is None or record_identity(state["texts"].get(RECORD_PATH, "")) != identity:
            raise _refuse("run_production.run_dir_holds_another_pipeline",
                          f"{run_dir} already holds a pipeline that is not this one",
                          remedy="use a new run directory, or launch the pipeline that lives there")
        # An earlier build of this pipeline: what this build changed is rewritten, and
        # -resume re-runs only the stages that read a changed file. A file edited by hand
        # since it was written is never written over.
        own = {_PARAMS_FILE, _LAUNCHER, SAMPLESHEET_FILENAME}
        refresh = sorted(rel for rel, digest in parse_manifest(ours).items()
                         if rel not in own and state["sums"].get(rel) != digest) + [MANIFEST_PATH]
        edited = sorted(rel for rel in refresh
                        if rel in theirs and rel in state["sums"] and state["sums"][rel] != theirs[rel])
        if edited:
            raise _refuse("run_production.run_dir_edited",
                          f"{run_dir} holds {edited}, edited by hand since they were written, which this "
                          f"build would write over",
                          remedy="put them back as written or move them aside, then launch again; "
                                 "or carry the edit into the description and build again")
    missing = [rel for rel in state["missing"] if rel not in refresh]
    if missing:
        raise _refuse("run_production.run_dir_incomplete",
                      f"{run_dir} holds part of this pipeline: it lacks {missing[:5]}",
                      remedy="launch into a new run directory: a run directory holding part of a "
                             "pipeline is not one a launch can resume")
    if not state["samplesheet"] and not samplesheet:
        raise _refuse("run_production.samplesheet_required",
                      f"{run_dir} holds the pipeline but no {SAMPLESHEET_FILENAME}",
                      remedy="samplesheet=<local CSV>: one row per sample; it becomes the run's samples.csv")
    return True, refresh




def _sheet_change(held: str, rows: list[dict]) -> dict:
    """What a re-launch's samplesheet changes in the run's own, by sample: how many rows
    stay as they are, and which are changed, added or dropped (the first `_LISTED`
    names of each). `held` is the samples.csv the run directory
    holds, read as the launch reads one; a sheet with no `sample` column holds no row."""
    lines = _sheet_lines(held)
    header = lines[0] if lines else []
    before = {r[_SAMPLE_KEY]: r for r in (dict(zip(header, ln)) for ln in lines[1:]) if r.get(_SAMPLE_KEY)}
    after = {r[_SAMPLE_KEY]: r for r in rows}
    kinds = {"changed": [s for s in after if s in before and after[s] != before[s]],
             "added": [s for s in after if s not in before],
             "dropped": [s for s in before if s not in after]}
    return {"kept": sum(1 for s in after if s in before and after[s] == before[s]),
            **{k: len(v) for k, v in kinds.items()},
            **{f"samples_{k}": v[:_LISTED] for k, v in kinds.items()}}


def _place_run_files(pdir: Path, rels: list[str], run_dir: Path, texts: Mapping[str, str]) -> list[str]:
    """Create `run_dir` with a run's first contents: every carried file (copied with
    its mode, so the pipeline's scripts stay executable), then each of `texts` written
    as that file: the run's samples.csv (the samplesheet as the launch read it, never a
    copy of the file given) and a carried file this launch changed. Returns the
    relative paths."""
    for rel in rels:
        dst = run_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pdir / rel, dst)
    for rel, text in texts.items():
        (run_dir / rel).write_text(text, encoding="utf-8")
    return [*rels, *(rel for rel in texts if rel not in rels)]


def _materialize_remote(*, project_name: str, env: dict, env_name: str, run_dir: str, pdir: Path,
                        rels: list[str], reused: bool, changed: Mapping[str, str],
                        refresh: list[str], held: Optional[list[str]], access_path: Optional[str],
                        timeout: int) -> dict:
    """Put the run in `run_dir` on the cluster. A re-launch rewrites `changed` in place,
    and `refresh` (the files an earlier build there lacks or had differently) from the
    pipeline directory, each with its permission bits. A
    first launch assembles the run directory here (the carried files, and `changed`:
    its samples.csv and what the launch's params= and walltime= rewrote) and sends it as ONE transfer, which
    creates it on the cluster, and only there, under the path the project is authorized
    to write; when the directory is there already (`held` is what it holds, none of it a
    name the launch writes) the transfer lands under `_INCOMING` inside it and the run's
    files are then moved into place by name, never over anything. Either way the carried
    files that are executable in the pipeline directory (its scripts) are then given
    those bits where they are (`_set_modes_remote`): no wire is trusted to carry them."""
    scripts = {rel: mode for rel in rels if (mode := (pdir / rel).stat().st_mode & 0o777) & 0o111}
    if reused:
        _write_remote(env, run_dir, {**{rel: (pdir / rel).read_text() for rel in refresh}, **changed},
                      modes={rel: (pdir / rel).stat().st_mode & 0o777 for rel in refresh}, timeout=timeout)
        _set_modes_remote(env, run_dir, scripts, timeout=timeout)
        return {"reused": True, "files_uploaded": [], "files_rewritten": sorted(changed),
                **({"render_refreshed": list(refresh)} if refresh else {})}
    into = f"{run_dir}/{_INCOMING}" if held is not None else run_dir
    staged = Path(tempfile.mkdtemp(prefix="run_", dir=transfer.staging_dir("cluster_render_staging")))
    tree = staged / "run"     # made with the usual mode; mkdtemp's 0700 would travel with `scp -p`
    placed = _place_run_files(pdir, rels, tree, changed)
    up = transfer.upload(project_name=project_name, compute_env_name=env_name, local_path=str(tree),
                         remote_abs_path=into, access_path=access_path, timeout=timeout)
    if up.get("outcome") == "loop":
        # The staged copy stays: the transfer may still be reading it.
        then = (f"remove {into} (the copy, arrived late) and launch again with the same run_dir and samplesheet"
                if held is not None else "launch again with the same run_dir and no samplesheet")
        raise _Refusal(loop("run_production.upload_still_running",
                            error=f"the run directory is not yet in place, so nothing was launched: {up['error']}",
                            staged=str(tree), task_id=up.get("task_id"),
                            remedy=f"{transfer.status_call(project_name, env_name, up.get('task_id'))} (it puts "
                                   f"the directory in place, or says why it cannot), then {then}"))
    if "error" in up:
        shutil.rmtree(staged, ignore_errors=True)
        raise _Refusal(broke("run_production.upload_failed",
                             error=f"the run directory did not arrive before launch: {up['error']}",
                             remedy="launch again: nothing was put in the run directory"))
    shutil.rmtree(staged)
    out = {"reused": False, "files_uploaded": [f"{run_dir}/{rel}" for rel in placed]}
    if held is not None:
        _move_incoming_remote(env, run_dir, sorted({rel.split("/", 1)[0] for rel in placed}), timeout=timeout)
        out["run_dir_held"] = held
    _set_modes_remote(env, run_dir, scripts, timeout=timeout)
    return out


def _move_incoming_remote(env: dict, run_dir: str, names: list[str], *, timeout: int) -> None:
    """Move a first launch's files from `_INCOMING` into place in an existing `run_dir`,
    by name and never over a file that is there (`mv -n`), then remove the emptied
    staging directory; one ssh hop. A name that appeared meanwhile is left where it is,
    the staging directory cannot be removed, and the launch stops there."""
    q = shlex.quote
    # the transfer wrote the staging directory from another node a moment ago: look again first
    script = (_SEEN_FN + "".join(f"seen {q(f'{run_dir}/{_INCOMING}/{n}')} || :; " for n in names)
              + " && ".join([f"cd {q(run_dir)}"]
                            + [f"mv -n {q(_INCOMING + '/' + n)} {q(n)} && echo {q('MOVED=' + n)}" for n in names]
                            + [f"rmdir {q(_INCOMING)}"]))
    res = subprocess.run(_ssh_argv(env, _login_shell(script)), capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        moved = [ln[len("MOVED="):] for ln in (res.stdout or "").splitlines() if ln.startswith("MOVED=")]
        raise _Refusal(broke("run_production.place_failed",
                             error=f"the run's files arrived under {run_dir}/{_INCOMING} but were not all moved "
                                   f"into place (rc={res.returncode}): {(res.stderr or '').strip()[:300]}",
                             moved=moved,
                             remedy=f"nothing was launched; remove {run_dir}/{_INCOMING} and "
                                    f"{moved or 'nothing else'} from {run_dir}, then launch again"))


def _materialize_local(*, run_dir: str, pdir: Path, rels: list[str], reused: bool,
                       changed: Mapping[str, str], refresh: list[str], held: Optional[list[str]]) -> dict:
    rd = Path(run_dir)
    if reused:
        for rel in refresh:
            (rd / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pdir / rel, rd / rel)
        for rel, text in changed.items():
            (rd / rel).write_text(text, encoding="utf-8")
        return {"reused": True, "files_copied": [], "files_rewritten": sorted(changed),
                **({"render_refreshed": list(refresh)} if refresh else {})}
    return {"reused": False,
            "files_copied": [str(rd / rel) for rel in _place_run_files(pdir, rels, rd, changed)],
            **({"run_dir_held": held} if held is not None else {})}


# ---------------------------------------------------------------------------
# The verb
# ---------------------------------------------------------------------------

def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def run_production_pipeline(project_name: str,
                            compute_env_name: str,
                            pipeline: str,
                            run_dir: str,
                            *,
                            samplesheet: str = "",
                            params: Optional[Mapping] = None,
                            walltime: str = "",
                            launch_params: Optional[Mapping] = None,
                            access_path: Optional[str] = None,
                            timeout: int = 300,
                            proving: bool = False,
                            _job_manager=None) -> dict:
    """Run the built `pipeline` in production in `run_dir` on `compute_env_name`.

    pipeline:    a name under <workspace>/pipelines/, or a pipeline directory's path. Its
                 record must carry a passed proof (`run_production.pipeline_not_proven`).
    run_dir:     an absolute path on the env — the launch directory, created by the first
                 launch (on the cluster, as one transfer), or filled by it when it exists
                 and holds nothing the launch writes (its other files stay); it may be in
                 the env's pipelines zone, the agent's scratch, or a directory the project
                 grants with `upload` and `exec`. A directory that already holds this
                 pipeline is re-launched (`-resume`): nothing copied for the same build,
                 the changed files rewritten for an earlier build of it (`render_refreshed`);
                 one holding another pipeline, part of this one, a name this launch writes,
                 or a hand-edited file the build would write over is refused.
    samplesheet: a local CSV, one row per sample, with the columns the pipeline reads
                 (`sample` first); it becomes the run's samples.csv. Required on the first
                 launch into a directory. On a re-launch it replaces the run's samples.csv
                 (a row fixed, added or dropped) and `-resume` runs the rows that changed;
                 a sheet naming none of the run's samples is another run and is refused.
    params:      {params.yaml key: value}, written into the run directory's params.yaml
                 before the launch, so the directory says what runs in it and a later
                 launch, by this tool or by hand, runs the same. A path, a word or a number.
    walltime:    the manager job's SLURM time limit, written into the run directory's
                 launcher.sh header the same way. ssh envs only.
    launch_params: {params.yaml key: value} for THIS launch only: on the launcher's command line
                 (`launcher.sh --key value`), where Nextflow lets it win over params.yaml for that
                 run; never written into the run directory, which keeps its defaults. Validated
                 like params=.
    proving:     True only from a build's own proof run on a cluster
                 (`pipeline_proof.run_cluster_proof`): the one launch of a directory whose
                 record has no proof yet. No tool passes it on.
    """
    try:
        if walltime and not _WALLTIME_RE.fullmatch(str(walltime)):
            raise _refuse("run_production.bad_walltime", f"walltime {walltime!r} is not a SLURM time",
                          remedy="minutes, MM:SS, HH:MM:SS, D-HH, D-HH:MM or D-HH:MM:SS")
        access = compute_access.load_access(Path(access_path) if access_path else None)
        project = compute_access.get_project(project_name, access)
        env = compute_access.get_compute_env(compute_env_name, access)
        env_type = env.get("type")
        if env_type not in ("local", "ssh"):
            raise _refuse("run_production.unknown_env_type",
                          f"compute env {compute_env_name!r} has type={env_type!r}; "
                          f"run_production_pipeline supports 'local' and 'ssh'")
        locus = "cluster" if env_type == "ssh" else "local"
        if walltime and env_type != "ssh":
            raise _refuse("run_production.walltime_on_local",
                          "walltime= sets a cluster manager job's time limit; a local run has none",
                          remedy="launch without walltime=")

        record, pdir, manifest, edited = _load_pipeline(pipeline, proving=proving)
        rels = _carried_files(pdir, manifest)
        normed_dir = submit_workflow._validate_workflow_dir(run_dir)
        zone = _authorize_run_dir(project, env, compute_env_name, normed_dir)
        if env_type == "ssh" and record.compute_env and record.compute_env != compute_env_name:
            raise _refuse("run_production.built_for_other_env",
                          f"the pipeline was built for compute env {record.compute_env!r}, not "
                          f"{compute_env_name!r}: its nextflow.config names that env's images and modules",
                          remedy=f"build_pipeline(description=<the `description` in {RECORD_PATH}, under a new "
                                 f"name>, compute_env={compute_env_name!r}) for this env")
        if env_type == "local" and Path(normed_dir).resolve() == pdir.resolve():
            raise _refuse("run_production.run_dir_is_the_template",
                          f"{normed_dir} is the pipeline template itself; a run lives in its own directory",
                          remedy="make a new directory for the run; the template stays a template")

        header: list[str] = []
        rows: list[dict] = []
        sheet_text = ""
        if samplesheet:
            header, rows, sheet_text = _read_samplesheet(samplesheet, record)
        _check_params(params, (pdir / _PARAMS_FILE).read_text(), str(pdir / _PARAMS_FILE))
        _check_params(launch_params, (pdir / _PARAMS_FILE).read_text(), str(pdir / _PARAMS_FILE))
        launch_over = {str(k): str(v) for k, v in (launch_params or {}).items()}

        # ─── The run directory, and the configuration that runs there ──
        # params= and walltime= are written into the run's own params.yaml and launcher.sh
        # (a first launch's copies, or a re-launch's files in place), so the directory is
        # the record of what runs in it.
        if env_type == "ssh":
            state = _remote_run_dir_state(env, normed_dir, rels, timeout=timeout)
        else:
            from agent import mcp_server as _ms
            jm = _job_manager or _ms._job_manager
            state = _local_run_dir_state(Path(normed_dir), rels, jm.list_jobs(include_terminated=False))
        reused, refresh = _reuse_or_refuse(state, ours=(pdir / MANIFEST_PATH).read_text(), run_dir=normed_dir,
                                           samplesheet=samplesheet, local=env_type != "ssh",
                                           names=_launch_names(rels), identity=record.name)
        # a first launch into a directory that is there already: what else it holds stays
        held = sorted(state.get("entries", ())) if state["exists"] and not reused else None
        sheet_change: Optional[dict] = None
        if reused and samplesheet:
            # A re-launch given a samplesheet edits the run's own. Each earlier run keeps the
            # sheet it read under runs/<stamp>/; one that shares no sample with the run's own
            # would reuse nothing and put another cohort's results beside this one's.
            held_sheet = state["texts"].get(SAMPLESHEET_FILENAME, "")
            sheet_change = _sheet_change(held_sheet, rows)
            if sheet_change["dropped"] and not (sheet_change["kept"] or sheet_change["changed"]):
                raise _refuse("run_production.samplesheet_of_another_run",
                              f"{normed_dir} holds a run of this pipeline, and the samplesheet given names none "
                              f"of its {sheet_change['dropped']} sample(s): a re-launch edits a run's samplesheet "
                              f"(a row fixed, added or dropped), it does not start another run in its directory",
                              remedy="start these samples in a new run directory, or omit samplesheet= to "
                                     "resume the run as it is")
        elif reused:
            # a re-launch runs the samples.csv the run directory holds: held to the same rules
            held_sheet = state["texts"].get(SAMPLESHEET_FILENAME, "")
            header, rows = _check_samplesheet(held_sheet, record, f"{normed_dir}/{SAMPLESHEET_FILENAME}")
            sheet_text = _plain_sheet(held_sheet)
        if reused:
            # What runs is the run directory's copy, not the template it came from. What a
            # launch writes itself is reported by what it holds (`params`, `walltime`), not
            # as an edit: params.yaml, and launcher.sh's time line.
            launcher_edited = (_TIME_LINE_RE.sub("", state["texts"][_LAUNCHER]).strip()
                               != _TIME_LINE_RE.sub("", (pdir / _LAUNCHER).read_text()).strip())
            edited = sorted(rel for rel, digest in manifest.items()
                            if (rel == _LAUNCHER and launcher_edited)
                            or (rel not in (_PARAMS_FILE, _LAUNCHER) and rel not in refresh
                                and rel in state["sums"] and state["sums"][rel] != digest))
        base = ({rel: state["texts"][rel] for rel in (_PARAMS_FILE, _LAUNCHER)} if reused
                else {rel: (pdir / rel).read_text() for rel in (_PARAMS_FILE, _LAUNCHER)})
        where = {rel: f"{normed_dir}/{rel}" if reused else str(pdir / rel) for rel in base}
        held_text = dict(base)                        # what the run directory holds now
        params_added: list[str] = []
        if refresh:
            # the run's own params.yaml, plus any parameter this build added since the earlier one
            base[_PARAMS_FILE], params_added = _params_with_new_keys(
                base[_PARAMS_FILE], (pdir / _PARAMS_FILE).read_text(), where[_PARAMS_FILE])
        params_text, effective = _with_params(base[_PARAMS_FILE], params, where[_PARAMS_FILE])
        effective = {**effective, **launch_over}      # this launch's command-line values win, as Nextflow reads them
        config = {_PARAMS_FILE: params_text,
                  _LAUNCHER: (_with_walltime(base[_LAUNCHER], walltime, where[_LAUNCHER]) if walltime
                              else base[_LAUNCHER])}
        changed = {rel: text for rel, text in config.items() if text != held_text[rel]}
        # The run's samples.csv holds the sheet as read (`_plain_sheet`): written on a first
        # launch, and on a re-launch when that is not what the directory holds (another sheet
        # was given, or the one held there was saved by a spreadsheet).
        if not reused or sheet_text != state["texts"].get(SAMPLESHEET_FILENAME, ""):
            changed[SAMPLESHEET_FILENAME] = sheet_text
        results = _results_dir(normed_dir, effective)
        if not transfer._under(normed_dir, results):
            _authorize_outdir(project, env, results)
        time_line = _TIME_LINE_RE.search(config[_LAUNCHER])

        shared, prefixes, files = _bound_paths(record, effective, rows)
        # A prefix names a family of files (<prefix>*), never a file of its own.
        plain = sorted((set(shared.values()) - set(prefixes)) | set(files))
        # where the project may read, by the access file alone: before any path is looked at
        authorize_inputs(project, env, plain, prefixes)

        # ─── AT THE LOCUS: images, paths, the data pins ─────────────────
        if env_type == "ssh":
            _check_images_cluster(record, env, compute_env_name, project_name, timeout)
            _check_paths_cluster(env, plain, prefixes, timeout=timeout)
        else:
            docker_refusal = _ms._check_docker_available()
            if docker_refusal:
                return docker_refusal
            if not record.local_runtime or not Path(record.local_runtime.activate).is_file():
                raise _refuse("run_production.no_local_runtime",
                              "the pipeline was built without a local Nextflow runtime for this machine",
                              remedy="build it again on this machine (build_pipeline records scripts/activate.sh), "
                                     "or run `source scripts/activate.sh` and launch by hand")
            _check_images_local(record)
            _check_paths_local(plain, prefixes)
        reference_check = _reference_check(record, shared, locus=locus, env=env, timeout=timeout)
        value_check = _value_check(record, effective, rows)

        # ─── The run directory ──────────────────────────────────────────
        if env_type == "ssh":
            placed = _materialize_remote(project_name=project_name, env=env, env_name=compute_env_name,
                                         run_dir=normed_dir, pdir=pdir, rels=rels,
                                         reused=reused, changed=changed, refresh=refresh, held=held,
                                         access_path=access_path, timeout=timeout)
        else:
            placed = _materialize_local(run_dir=normed_dir, pdir=pdir, rels=rels,
                                        reused=reused, changed=changed, refresh=refresh, held=held)
        if params_added:
            placed["params_added"] = params_added

        # ─── Launch ─────────────────────────────────────────────────────
        submitted_at = datetime.now(timezone.utc).isoformat()
        if env_type == "ssh":
            sb = submit_workflow.sbatch_via_ssh(env, normed_dir, timeout=timeout,
                                                launcher_args=_launcher_args(launch_over))
            if "error" in sb:
                return {**sb, **placed}
            job_id = sb["job_id"]
            launch = sb.get("sbatch_command", "")
            try:                    # cluster_job_status reads a run's tasks where download is granted
                transfer._classify_zone_and_authorize(project=project, env=env, remote_abs_path=normed_dir,
                                                      primitive_name="download")
                tasks = f", run_dir={normed_dir!r}"
            except compute_access.PermissionDenied:
                tasks = ""
            follow_up = {"poll": f"cluster_job_status(project_name={project_name!r}, compute_env_name="
                                 f"{compute_env_name!r}, job_id={job_id!r}{tasks})",
                         **({} if tasks else {"tasks": f"not readable: the grant on {normed_dir} has no "
                                                       f"`download`, which cluster_job_status(run_dir=) needs"}),
                         "results": f"{results}/ — download(…) to fetch",
                         "run_records": f"{normed_dir}/runs/<stamp>/ (params.json, samples.csv, trace.txt, "
                                        f"report.html, timeline.html, nextflow.log, the manager's .out and .err)",
                         "manager_log": f"{normed_dir}/runs/<stamp>/{record.name}-{job_id}.out once the job "
                                        f"starts; beside launcher.sh until then"}
            code = "run_production.submitted"
        else:
            launch = (f"source {shlex.quote(record.local_runtime.activate)} && {RUN_LOCAL}"
                      + "".join(f" {shlex.quote(a)}" for a in _launcher_args(launch_over)))
            started = jm.start(command=launch, job_id=f"pipeline_{record.name}_{_stamp()}",
                               working_dir=normed_dir, tool="run_production_pipeline")
            if "error" in started:
                return {**started, **placed}
            job_id = started.get("job_id", "")
            follow_up = {"poll": f"check_job(job_id={job_id!r}, wait_s=300)",
                         "results": f"{results}/",
                         "run_records": f"{normed_dir}/runs/<stamp>/ (params.json, samples.csv, trace.txt, "
                                        f"report.html, timeline.html); a task that failed is in trace.txt "
                                        f"with its work directory, and .command.log there is what it printed"}
            code = "run_production.local_launched"

        manifest_record = {
            "locus": locus, "project_name": project_name, "compute_env": compute_env_name,
            "pipeline": record.name, "pipeline_dir": str(pdir),
            "env_digests": list(record.env_digests),
            "images": _stage_images(record),
            "run_dir": normed_dir, "run_dir_zone": zone, "job_id": job_id,
            "reused_run_dir": placed["reused"], **{k: v for k, v in placed.items() if k != "reused"},
            "samplesheet": ({"source": samplesheet, "rows": len(rows), "columns": header,
                             **({"replaced": sheet_change} if sheet_change is not None else {})} if samplesheet
                            else {"source": f"{normed_dir}/{SAMPLESHEET_FILENAME} (already there)"}),
            "params": effective, "params_overridden": {str(k): str(v) for k, v in (params or {}).items()},
            "launch_params": launch_over,
            "walltime": (time_line.group(1) if time_line and env_type == "ssh" else None), "launch": launch,
            "edited_since_render": edited, "reference_check": dict(reference_check),
            "value_check": value_check,
            "submitted_at": submitted_at, "follow_up": follow_up,
        }
        manifest_path = submit_workflow._write_submission_manifest(
            project_name=project_name, workflow_name=record.name, job_id=job_id, manifest=manifest_record)

        result = proven(code, success=True, locus=locus, compute_env=compute_env_name,
                        pipeline=record.name, run_dir=normed_dir, job_id=job_id,
                        reused_run_dir=placed["reused"],
                        **{k: v for k, v in placed.items() if k != "reused"},
                        samplesheet=manifest_record["samplesheet"], params=effective, launch_params=launch_over,
                        launch=launch, submitted_at=submitted_at, manifest_path=manifest_path,
                        edited_since_render=edited, follow_up=follow_up)
        return _disclose(result, reference_check, value_check)

    except _Refusal as r:
        return r.result
    except (ValueError, compute_access.PermissionDenied, compute_access.ConfigError) as e:
        return refused("run_production.refused", error=f"{type(e).__name__}: {e}")
    except (FileNotFoundError, KeyError) as e:
        return broke("run_production.failed", error=f"{type(e).__name__}: {e}")
    except subprocess.TimeoutExpired as e:
        return broke("run_production.timeout", error=f"a remote probe timed out after {e.timeout}s")


__all__ = ["authorize_inputs", "may_read", "run_production_pipeline"]
