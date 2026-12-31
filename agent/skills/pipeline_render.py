"""
pipeline_render — the pipeline DIRECTORY: one record, one way to run it, written once.

`render_pipeline_files(record, env=)` is pure: it generates the Nextflow files (`main.nf`,
`nextflow.config`, `params.yaml`, `samples.csv`, `launcher.sh`), runs the honesty lint
over them, adds the explain page, the record itself and a manifest, and returns
`{relative path: text}`. `write_pipeline_dir` writes a file set under a directory the
caller names, and `replaceable` says whether a build may be written there: never over a
directory whose files were edited since they were written. A build writes its file set
twice: into the directory its proof runs in, and — once that run has passed, with the
record, the page and the manifest carrying the proof (`with_proof`) — into
`workspace.pipelines_dir()/<name>`, which holds nothing of a build before then.

The honesty lint — `check_rendered_commands`
-------------------------------------------
The page's footer claims the generation is mechanical: every command main.nf carries is
the command its stage's author wrote, with nothing but its placeholders bound. The lint
is what makes that a checked claim rather than a sentence. It extracts the commands each
process will actually execute (the script block of every `process` in main.nf) and
requires each to match its stage's command MODULO BINDING: the command is cut at every
`{PLACEHOLDER}` and the literal text between them must appear verbatim, in order, with
no command added or dropped. HOW a placeholder is spelled (`${params.stranded}`,
`${meta.sample}`) is the generator's business and its own tests' job; that the written
text around the placeholders survived is this module's. A generated command that fails
is refused, never written.

The directory, LOCKED
---------------------
    pipeline.html               the explain page: what this is and how to run it
    main.nf                     one inline process per stage
    nextflow.config             local (docker) and slurm (apptainer) profiles, each
                                naming its image; sizing; run records
    params.yaml                 the shared parameters
    samples.csv                 one row per sample
    launcher.sh                 the cluster job: `sbatch launcher.sh`
    bin/<script>                every script a stage runs (only when there is one)
    .pipeline/pipeline.yaml     the record — the ONE input of every file beside it,
                                holding the description the pipeline was built from
    .pipeline/MANIFEST.sha256   `sha256sum -c .pipeline/MANIFEST.sha256`, run from the
                                directory, checks every file but itself
    results/ runs/ work/        made by a run, never by this module, never listed

The six files a person touches sit at the top; what only this system reads sits under
`.pipeline/`.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Mapping, Optional

from agent.skills.pipeline_page_html import render_pipeline_page
from agent.models.core_data import SLOT_RE, sha256_text
from agent.skills.pipeline_record import (RECORD_FILENAME, PipelineRecord, PipelineRefusal, PipelineStage,
                                          collapse_whitespace, record_yaml, render_samplesheet)
from agent.skills.pipeline_render_nextflow import render_nextflow

PAGE_FILENAME = "pipeline.html"
SAMPLESHEET_FILENAME = "samples.csv"
RECORD_DIR = ".pipeline"
RECORD_PATH = f"{RECORD_DIR}/{RECORD_FILENAME}"
MANIFEST_FILENAME = "MANIFEST.sha256"
MANIFEST_PATH = f"{RECORD_DIR}/{MANIFEST_FILENAME}"

#: A manifest line, as `sha256sum` writes and reads it.
_MANIFEST_LINE_RE = re.compile(r"^([0-9a-f]{64})  (.+)$")
#: What a bound placeholder may render as: a Groovy expression or a name — never
#: whitespace and never a shell operator, so a command with something appended after
#: its last binding does not pass as "the binding spelled longer".
_BOUND_UNIT = r"([^\s|;&<>]+?)"


class PipelineRenderError(PipelineRefusal):
    """A refusal as the directory is written: a generated command drifted from its
    stage's, the files cannot carry the record, or the target directory holds edits.
    Same shape as a description's refusal (`code`, `error`, `remedy`) so one wrapper
    handles both."""


# ── the honesty lint ────────────────────────────────────────────────────────


def _binding_pattern(template: str) -> re.Pattern:
    """`template` with every `{PLACEHOLDER}` replaced by a wildcard and every literal
    piece escaped."""
    parts: list[str] = []
    pos = 0
    for m in SLOT_RE.finditer(template):
        parts.append(re.escape(collapse_whitespace(template[pos:m.start()])))
        parts.append(_BOUND_UNIT)
        pos = m.end()
    parts.append(re.escape(collapse_whitespace(template[pos:])))
    return re.compile("".join(parts))


def command_matches_template(rendered: str, template: str) -> bool:
    """Does `rendered` equal `template` modulo binding? Whitespace runs compare equal;
    everything else outside the placeholders must be verbatim."""
    return _binding_pattern(template.strip()).fullmatch(
        collapse_whitespace(rendered.strip())) is not None


def _nextflow_commands(files: Mapping[str, str], stage: PipelineStage) -> Optional[list[str]]:
    """The lines of `process <stage> { … script: \"\"\" … \"\"\" }` in main.nf; None when
    main.nf is absent, [] when the process is."""
    text = files.get("main.nf")
    if text is None:
        return None
    lines = text.splitlines()
    head = re.compile(r"^\s*process\s+" + re.escape(stage.name) + r"\s*\{")
    i = next((k for k, ln in enumerate(lines) if head.match(ln)), None)
    if i is None:
        return []
    depth, k = 0, i
    while k < len(lines):
        depth += lines[k].count("{") - lines[k].count("}")
        if lines[k].strip() == '"""':
            body: list[str] = []
            k += 1
            while k < len(lines) and lines[k].strip() != '"""':
                body.append(lines[k])
                k += 1
            return body
        if depth <= 0 and k > i:
            break
        k += 1
    return []


def check_rendered_commands(record: PipelineRecord, files: Mapping[str, str]) -> None:
    """Refuse unless every command main.nf will execute is its stage's command modulo
    binding, with none added and none dropped, and the samplesheet is the record's own
    rendering. main.nf missing entirely is a refusal too — a lint that finds nothing to
    check must not pass."""
    for stage in record.stages:
        rendered = _nextflow_commands(files, stage)
        if rendered is None:
            raise PipelineRenderError(
                "pipeline.render_drift",
                f"main.nf was not generated, so stage {stage.name}'s commands cannot be checked",
                "this is a generator defect, not a problem in the description; report it")
        if len(rendered) != len(stage.commands):
            raise PipelineRenderError(
                "pipeline.render_drift",
                f"main.nf, stage {stage.name}: the process executes {len(rendered)} command(s) "
                f"but the stage has {len(stage.commands)}: {rendered!r}",
                "this is a generator defect, not a problem in the description; report it")
        for got, template in zip(rendered, stage.commands):
            if not command_matches_template(got, template):
                raise PipelineRenderError(
                    "pipeline.render_drift",
                    f"main.nf, stage {stage.name}: the generated command is not the stage's "
                    f"command with only its placeholders bound.\n"
                    f"  written:   {collapse_whitespace(template.strip())}\n"
                    f"  generated: {collapse_whitespace(got.strip())}",
                    "this is a generator defect, not a problem in the description; report it")
    if files.get(SAMPLESHEET_FILENAME) != render_samplesheet(record):
        raise PipelineRenderError(
            "pipeline.render_drift",
            f"{SAMPLESHEET_FILENAME} is not the record's own samplesheet rendering",
            "this is a generator defect, not a problem in the description; report it")


# ── the file set ────────────────────────────────────────────────────────────


def _manifest(files: Mapping[str, str]) -> str:
    """`sha256sum` format over every file but the manifest itself, sorted by path."""
    lines = [f"{sha256_text(files[path])}  {path}"
             for path in sorted(files) if path != MANIFEST_PATH]
    return "\n".join(lines) + "\n"


def parse_manifest(text: str) -> dict[str, str]:
    """`{path: sha256}` from a manifest's text; a malformed line is a ValueError."""
    out: dict[str, str] = {}
    for ln in text.splitlines():
        if not ln.strip():
            continue
        m = _MANIFEST_LINE_RE.fullmatch(ln)
        if not m:
            raise ValueError(f"malformed manifest line: {ln!r}")
        out[m.group(2)] = m.group(1)
    return out


def render_pipeline_files(record: PipelineRecord, *, env: Optional[Mapping] = None) -> dict[str, str]:
    """Every file of the pipeline directory, `{relative path: text}`, linted. Pure.

    `env` is a compute-env block from projects_access.yaml, handed to the Nextflow
    generator for the launcher's SLURM policy and the modules. A refusal from the
    generator (a `ValueError` naming its remedy) is re-raised as `PipelineRenderError`
    so the caller sees one exception family."""
    try:
        files = dict(render_nextflow(record, env=dict(env) if env is not None else None))
    except PipelineRefusal:
        raise
    except ValueError as e:
        raise PipelineRenderError(
            "pipeline.form_refused", f"the Nextflow files cannot carry this pipeline: {e}",
            "change the description as the message says") from e
    for reserved in (RECORD_PATH, PAGE_FILENAME, MANIFEST_PATH):
        if reserved in files:
            raise PipelineRenderError(
                "pipeline.render_drift", f"the generator wrote the reserved file {reserved}",
                "this is a generator defect, not a problem in the description; report it")
    check_rendered_commands(record, files)
    files[RECORD_PATH] = record_yaml(record)
    files[PAGE_FILENAME] = render_pipeline_page(record)
    files[MANIFEST_PATH] = _manifest(files)
    return files


# ── the directory ───────────────────────────────────────────────────────────


def _edited_since_render(out_dir: Path, manifest: Mapping[str, str]) -> list[str]:
    """Files the manifest lists whose bytes on disk no longer hash to it (or are gone)."""
    edited = []
    for rel, digest in sorted(manifest.items()):
        p = out_dir / rel
        if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            edited.append(rel)
    return edited


def replaceable(out_dir: Path, *, overwrite: bool = False) -> dict[str, str]:
    """The manifest of the build `out_dir` holds — `{}` when it is absent or empty — or
    a refusal when a build may not be written there.

    An existing, non-empty directory is replaced only when it is a pipeline this system
    wrote before (it carries `.pipeline/MANIFEST.sha256`) whose files are unedited: a
    hand-edited samples.csv or params.yaml is the user's work. `overwrite=True` writes
    into it anyway."""
    out_dir = Path(out_dir)
    if not out_dir.is_dir() or not any(out_dir.iterdir()):
        return {}
    manifest_path = out_dir / MANIFEST_PATH
    if not manifest_path.is_file():
        if not overwrite:
            raise PipelineRenderError(
                "pipeline.dir_not_a_render",
                f"{out_dir} exists and holds files this system did not write "
                f"(no {MANIFEST_PATH})",
                "give the pipeline another name, or pass overwrite=True to write into it anyway")
        return {}
    try:
        previous = parse_manifest(manifest_path.read_text())
    except ValueError as e:
        if not overwrite:
            raise PipelineRenderError(
                "pipeline.dir_not_a_render",
                f"{manifest_path} is not a manifest this system wrote: {e}",
                "give the pipeline another name, or pass overwrite=True") from e
        return {}
    edited = _edited_since_render(out_dir, previous)
    if edited and not overwrite:
        raise PipelineRenderError(
            "pipeline.dir_edited",
            f"{out_dir} was built before and {len(edited)} file(s) were edited "
            f"since: {edited}",
            "copy the edits aside and build again, or pass overwrite=True to replace them")
    return previous


def write_pipeline_dir(files: Mapping[str, str], out_dir: Path, previous: Mapping[str, str]) -> dict:
    """Write the file set into `out_dir` and return what was written. Files of the
    `previous` build that this one does not produce are removed; anything its manifest
    never listed (`results/`, `runs/`, `work/`, the user's own files) is left alone.
    Every `*.sh` and every script under `bin/` is made executable."""
    out_dir = Path(out_dir)
    removed = []
    for rel in sorted(previous):
        if rel not in files and (out_dir / rel).is_file():
            (out_dir / rel).unlink()
            removed.append(rel)
    out_dir.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        p = out_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        if rel.endswith(".sh") or rel.startswith("bin/"):
            p.chmod(p.stat().st_mode | 0o111)
    return {
        "dir": str(out_dir),
        "files": sorted(files),
        "page": str(out_dir / PAGE_FILENAME),
        "record": str(out_dir / RECORD_PATH),
        "manifest": str(out_dir / MANIFEST_PATH),
        "replaced_previous_render": bool(previous),
        "removed": removed,
    }


def render_pipeline_dir(record: PipelineRecord, out_dir: Path, *,
                        env: Optional[Mapping] = None,
                        overwrite: bool = False) -> dict:
    """Generate the directory of `record` and write it into `out_dir`: the file set
    (`render_pipeline_files`), where it may be written (`replaceable`), the write
    (`write_pipeline_dir`)."""
    files = render_pipeline_files(record, env=env)
    return write_pipeline_dir(files, out_dir, replaceable(out_dir, overwrite=overwrite))


def with_proof(files: Mapping[str, str], record: PipelineRecord) -> dict[str, str]:
    """The file set of a directory whose record has gained its proof. The record, the page
    and the manifest are written again from the record; every other file is the one handed
    in, byte for byte, so what a build keeps is what its proof ran."""
    out = dict(files)
    out[RECORD_PATH] = record_yaml(record)
    out[PAGE_FILENAME] = render_pipeline_page(record)
    out[MANIFEST_PATH] = _manifest(out)
    return out


__all__ = ["PipelineRenderError", "PAGE_FILENAME", "SAMPLESHEET_FILENAME", "RECORD_DIR",
           "RECORD_PATH", "MANIFEST_FILENAME", "MANIFEST_PATH", "command_matches_template",
           "check_rendered_commands", "parse_manifest", "render_pipeline_files",
           "replaceable", "write_pipeline_dir", "render_pipeline_dir", "with_proof"]
