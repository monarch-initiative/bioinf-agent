"""The explain page: the header banner, the proof run, the picture, the directory, an
example samples.csv, how to run it locally, how to run it on the cluster, the stages,
the description it was built from, the footer — and nothing else. A pipeline
directory offers ONE way to run — every row of samples.csv, with Nextflow — so the
page shows three steps at home (change directory, make nextflow available, run) and
three on the cluster (change directory, submit, watch), and never a by-hand item.
Every run line it prints is the one `pipeline_render_nextflow` spells (`RUN_LOCAL` /
`RUN_HPC`), every stage command is the line main.nf runs (`bound_commands`), and the
two standing params are the pair the generator writes (`SAMPLESHEET_PARAM` /
`OUTDIR_PARAM`), so the page and the files cannot disagree. The page speaks the FILES'
vocabulary — `params.gtf`, the `reads` column, `<sample>.counts.tsv`,
`results/<sample>/` — never the record's `{PLACEHOLDER}`s. The picture is a faithful,
non-overlapping drawing of the record's graph, in which the row key is drawn but never
wired; the directory section draws nothing — it is a two-column box of names, the
files you put there and what a run adds, beside a legend of one line per directory
read off the record (the run records from the generator's own list, each file with
what writes it); what params.yaml holds is read in params.yaml, so the page names
nothing twice. A stage whose command writes its thread count as `{cpus}` runs it as
`${task.cpus}`, and its request says so once the description sizes the stage.

Built from the same fixture the record tests use (`rnaseq_record`: three rows, three
stages, one image), its one-row, cluster-named, two-image and runtime-env variants, the
cohort description (`de_record`), plus a hand-built wide record — 12 stages, 12
params, a fan-out into three side-by-side stages, a fan-in, two long edges — for the
layout guarantees a three-stage pipeline cannot exercise.
"""
from __future__ import annotations

import hashlib
import re
from html import unescape
from html.parser import HTMLParser

import pytest
import yaml
from pipeline_fixtures import (DIGEST, GTF, REQUEST_KEY, de_record, probe_description, record_of,
                               rnaseq_description, rnaseq_record)

from agent.skills import pipeline_record as pr
from agent.skills.env_report_html import _created_line, _e
from agent.skills.pipeline_page_html import (FOOTER, DirEntry, _ticks_to_code, directory_tree, picture_layout,
                                             render_pipeline_page)
from agent.skills.pipeline_render_nextflow import RUN_HPC, RUN_LOCAL, RUN_RECORD_FILES, RUN_RECORDS, bound_commands


@pytest.fixture(autouse=True)
def _proof_is_faked(monkeypatch):
    """A build ends with a proof run (docker + nextflow); these tests pin the page and
    the record, so the proof is stood in for."""
    from pipeline_fixtures import fake_proof
    fake_proof(monkeypatch)

SIF = "/cluster/containers/rnaseq_cli_48ac8c5b25d2.sif"
MODULES = ["apptainer/1.3.2", "nextflow/24.10.0"]
SECTION_IDS = ["proof", "picture", "directory", "samplesheet", "run-local", "run-hpc", "stages", "description"]
DIGEST_2 = "sha256:" + "c" * 64
#: How this machine provides nextflow, as the build tool records it: the checkout's
#: activate script, and the binary it puts on PATH — or None when it was not there.
ACTIVATE = "/ck/scripts/activate.sh"
NEXTFLOW = "/ck/.conda_runtime/bin/nextflow"
RUNTIME = pr.LocalRuntime(activate=ACTIVATE, nextflow=NEXTFLOW)
RUNTIME_NO_NEXTFLOW = pr.LocalRuntime(activate=ACTIVATE, nextflow=None)
#: The local first step, verbatim: change directory — the directory section said what goes there.
_LOCAL_CD = ("Change into the run directory: the files above, with your <code>samples.csv</code> beside them and "
             "<code>params.yaml</code> edited where your data differs.")
#: The record's placeholders for the fixture, its `{cpus}` variant and the cohort
#: description — words the page must never speak.
PLACEHOLDERS = ["{SAMPLE}", "{READS}", "{GTF}", "{STRANDED}", "{HISAT2_INDEX}", "{CPUS}", "{SAMPLESHEET}",
                "{HTSEQ_COUNT_COUNTS}", "{MERGE_SCRIPT}", "{DESEQ2_SCRIPT}", "{DESIGN}"]
#: A placeholder as the record spells it.
_PLACEHOLDER_RE = re.compile(r"\{[A-Z][A-Z0-9_]*\}")
#: The HISAT2 stage sized by its description.
SIZED = {"hisat2": {"cpus": 8, "mem": "32G", "time": "4:00:00"}}
#: The SVG attributes that ADDRESS a node or an edge for the hover JS. They are keyed by
#: the record's own names (a param's placeholder, an artifact's templated name) and a
#: reader never sees them; TestPageShape pins that they are the ONLY place a placeholder
#: survives.
_MACHINE_KEY_RE = re.compile(r' data-(?:id|name|from|to|artifacts)="[^"]*"')


def _record(**kw) -> pr.PipelineRecord:
    """The fixture's record; `kw` goes to `rnaseq_record` (`sized=`, `threads=`,
    `compute_env=`, `local_runtime=`, …)."""
    return rnaseq_record(name="rnaseq_counts", **kw)


def _one_row() -> pr.PipelineRecord:
    """The same pipeline described over a one-row samplesheet."""
    return rnaseq_record(["SRR1039508"], name="one")


def _cluster(**kw) -> pr.PipelineRecord:
    """The record built with a cluster named: .sif paths and modules."""
    return _record(sif_paths={REQUEST_KEY: SIF}, compute_env="hpc", modules=MODULES, **kw)


def _local() -> pr.PipelineRecord:
    """The record built on a machine whose runtime env was recorded, nextflow in it."""
    return _record(local_runtime=RUNTIME)


def _local_no_nextflow() -> pr.PipelineRecord:
    """The record built on a machine whose runtime env was recorded without nextflow."""
    return _record(local_runtime=RUNTIME_NO_NEXTFLOW)


def _threads(**kw) -> pr.PipelineRecord:
    """The record of the description whose aligner's thread count is written `{cpus}`,
    the stage's CPU request."""
    return _record(threads=True, **kw)


def _de() -> pr.PipelineRecord:
    """The cohort description's record: the per-sample chain, then two stages that run
    once over every sample, two scripts, and design columns a script reads from the
    samplesheet."""
    return de_record()


def _two_images(rec: pr.PipelineRecord | None = None) -> pr.PipelineRecord:
    """The record with its last stage moved onto a second image: two digests in the
    header, an Image column in the stages table, one cluster note per image."""
    rec = rec or _record()
    stages = [s.model_copy(update={"image": "other_img:2", "image_digest": DIGEST_2}) if s.name == "HTSEQ_COUNT"
              else s for s in rec.stages]
    return rec.model_copy(update={"stages": stages, "env_digests": [DIGEST, DIGEST_2]})


def _staged_but_one() -> pr.PipelineRecord:
    """Two images on a named cluster, the .sif staged for the first only."""
    two = _two_images()
    return two.model_copy(update={
        "stages": [s.model_copy(update={"sif_path": SIF}) if s.name != "HTSEQ_COUNT" else s for s in two.stages],
        "compute_env": "hpc", "modules": ["apptainer/1.3.2"]})


def _page(rec: pr.PipelineRecord | None = None) -> str:
    return render_pipeline_page(rec or _record())


def _svg(html: str, sid: str = "pipeline-picture") -> str:
    """The page's one picture."""
    start = html.index(f'<svg id="{sid}"')
    return html[start: html.index("</svg>", start) + len("</svg>")]


def _section(html: str, sid: str) -> str:
    start = html.index(f'<section class="bx" id="{sid}"')
    return html[start: html.index("</section>", start) + len("</section>")]


def _banner(html: str) -> str:
    start = html.index('<div class="head">')
    return html[start: html.index("</table></div>", start) + len("</table></div>")]


def _banner_keys(html: str) -> list[str]:
    return re.findall(r'<td class="k">([^<]*)</td>', _banner(html))


def _stage_row(html: str, name: str) -> str:
    sec = _section(html, "stages")
    i = sec.index(f"<tr><td><code>{name}</code></td>")
    return sec[i: sec.index("</tr>", i)]


def _steps(sec: str) -> list[str]:
    """The <li> bodies of a section's one ordered list, in order."""
    return re.findall(r"<li>(.*?)</li>", sec, re.S)


def _bullets(sec: str) -> list[str]:
    """The <li> bodies of a section's one unordered list, in order."""
    ul = sec[sec.index("<ul>"): sec.index("</ul>")]
    return re.findall(r"<li>(.*?)</li>", ul, re.S)


def _entries(rec: pr.PipelineRecord) -> dict[str, DirEntry]:
    """The directory box's entries, by name."""
    return {e.name: e for e in directory_tree(rec)}


def _box(sec: str) -> str:
    """The directory box, out of the directory section: from its opening to the legend."""
    start = sec.index('<div class="dir">')
    return sec[start: sec.index('<ul class="legend">', start)]


def _box_items(box: str) -> dict[str, list[tuple[str, str]]]:
    """Per column title, the entries as (name, role), cells verbatim."""
    out: dict[str, list[tuple[str, str]]] = {}
    for title, body in re.findall(r'<div class="col"><div class="col-title">(.*?)</div><ul>(.*?)</ul></div>', box, re.S):
        out[title] = re.findall(r'<li><code>(.*?)</code>(?: <span class="muted">· (.*?)</span>)?</li>', body, re.S)
    return out


def _legend(sec: str) -> str:
    """The legend beside the box: one item per directory a run adds."""
    start = sec.index('<ul class="legend">')
    return sec[start: sec.index('</div><ul class="notes">', start)]


def _legend_items(legend: str) -> list[tuple[str, str, list[tuple[str, str, str]]]]:
    """Per directory, (name, what, [(file, what, written by)]), cells verbatim."""
    body = legend[len('<ul class="legend">'): -len("</ul>")]
    out = []
    for name, what, sub in re.findall(r'<li><code>(.*?)</code> — (.*?)(?:<ul>(.*?)</ul>)?</li>', body, re.S):
        out.append((name, what, re.findall(r'<li><code>(.*?)</code> — (.*?) <span class="muted">· defined in (.*?)</span></li>',
                                           sub, re.S)))
    return out


class _Spoken(HTMLParser):
    """Everything a reader can see or hover: text nodes (the SVG's <title> tooltips
    included) and the human-facing attributes, entities decoded."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ("title", "aria-label") and v:
                self.parts.append(v)


def _spoken(html: str) -> str:
    p = _Spoken()
    p.feed(html)
    p.close()
    return "\n".join(p.parts)


def _with_stage(rec: pr.PipelineRecord, name: str, **fields) -> pr.PipelineRecord:
    """The record with one stage's fields replaced — every other field untouched."""
    return rec.model_copy(update={"stages": [s.model_copy(update=fields) if s.name == name else s
                                             for s in rec.stages]})


def _sample_named() -> pr.PipelineRecord:
    """The fixture described with HISAT2 writing `{sample}.bam` and SAMTOOLS its index
    `{sample}.bam.bai` — a BAM named after the sample is the commonest shape there is —
    so the file flowing between stages carries a placeholder."""
    desc = rnaseq_description(name="rnaseq_counts")
    desc["stages"]["hisat2"]["run"] = desc["stages"]["hisat2"]["run"].replace("aligned.bam", "{sample}.bam")
    desc["stages"]["hisat2"]["out"] = {"bam": "{sample}.bam"}
    desc["stages"]["samtools"]["out"] = {"bai": "{sample}.bam.bai"}
    return record_of(desc)


def _chain() -> pr.PipelineRecord:
    """Three stages, each reading the one before it and nothing else of theirs."""
    return record_of(probe_description({
        "trim": {"run": "cutadapt -o trimmed.fastq.gz {reads}", "out": {"fastq": "trimmed.fastq.gz"}},
        "align": {"run": "bwa mem {index} {trim.fastq} > aligned.sam", "out": {"sam": "aligned.sam"}},
        "sort": {"run": "samtools sort -o sorted.bam {align.sam}", "out": {"bam": "sorted.bam"}},
    }, columns={"reads": "file"}, params={"index": {"prefix": "/data/idx/chr22"}},
        rows=[{"sample": "s1", "reads": "/data/s1.fastq.gz"}], results=["sort.bam"]))


def _proven(rec: pr.PipelineRecord, verdict: str = "passed") -> pr.PipelineRecord:
    """The record with its proof attached, as a build writes it: one task per stage and
    row (one per cohort stage), and on a pass one result per published file and row."""
    rows = rec.samplesheet.rows
    passed = verdict == "passed"
    tasks = [pr.ProofTask(name=f"{s.name} ({r['sample']})" if r else s.name,
                          status="COMPLETED" if passed else "FAILED", exit="0" if passed else "1",
                          realtime=f"{s.index + 1}m 2s", peak_rss=f"{s.index + 1}.5 GB", container=s.image or "")
             for s in rec.stages for r in (rows if s.scope == "per_sample" else [None])]
    results = []
    for s in (rec.stages if passed else []):
        for o in (o for o in s.outputs if o.published):
            for r in (rows if s.scope == "per_sample" else [None]):
                path = (f"{r['sample']}/" + o.artifact.replace("{SAMPLE}", r["sample"])) if r else o.artifact
                results.append(pr.ProofResult(path=path, stage=s.name, output=o.name, size_bytes=2048 + len(path),
                                              sha256=hashlib.sha256(path.encode()).hexdigest()))
    return rec.model_copy(update={"proof": pr.PipelineProof(
        verdict=verdict, reason="every task completed" if passed else "a task failed", stamp="20261028_120000",
        locus="local", job_id=None,
        run_dir="/ws/scratch/pipeline_proofs/rnaseq_counts/20261028_120000", run_record="runs/20261028_120000",
        launch="nextflow run main.nf -profile local -params-file params.yaml", samples=[r["sample"] for r in rows],
        tasks_expected=len(tasks), tasks=tasks, results=results, nextflow_exit=0 if passed else 1, duration_s=93.4)})


def _key_sheet(*samples: str) -> pr.Samplesheet:
    """A samplesheet of the row key alone — what a description with no columns gets:
    one row per sample, nothing but the sample's name in it."""
    return pr.Samplesheet(
        columns=[pr.SamplesheetColumn(name="sample", placeholder="SAMPLE", value_kind="value",
                                      description="the row key: it tags every task and names results/<sample>/",
                                      read_by=[], index_files=[])],
        rows=[{"sample": s} for s in samples])


def _wide_record(n_stages: int = 12, n_params: int = 12) -> pr.PipelineRecord:
    """A record with a fan-out (2 → 3, 4, 5), a fan-in (3, 4, 5 → 6), two long edges
    (4 → 9 and 0 → 11), three shared params per stage and a two-row key-only
    samplesheet, built straight through the models so the page and the layout are
    exercised on the widest shape they promise."""
    P = [f"PARAM_{i:02d}_LONG" for i in range(n_params)]
    S = [f"STAGE_{i:02d}" for i in range(n_stages)]
    preds = {1: [0], 2: [1], 3: [2], 4: [2], 5: [2], 6: [3, 4, 5], 7: [6], 8: [7], 9: [8, 4],
             10: [9], 11: [10, 0]}
    params = {p: pr.PipelineParam(name=p, kind="shared", value_kind="path", default=f"/data/{p.lower()}",
                                  description=None, used_by=[], index_files=[]) for p in P}
    stages = []
    for i, name in enumerate(S):
        uses = sorted({P[i % n_params], P[(i * 5 + 1) % n_params], P[(i * 7 + 3) % n_params]})
        inputs = [pr.StageInput(name=p, origin="param", from_stage=None, artifact=None) for p in uses]
        for p in preds.get(i, []):
            if p < n_stages:
                inputs.append(pr.StageInput(name=f"artifact_{p:02d}.bam", origin="stage", from_stage=S[p],
                                            artifact=f"artifact_{p:02d}.bam"))
        consumers = [S[j] for j, ps in preds.items() if i in ps and j < n_stages]
        outputs = [pr.StageOutput(name="bam", artifact=f"artifact_{i:02d}.bam", consumed_by=consumers, published=True)]
        for p in uses:
            params[p].used_by.append(name)
        stages.append(pr.PipelineStage(
            name=name, index=i, scope="per_sample",
            commands=[f"tool{i} " + " ".join("{" + p + "}" for p in uses) + f" > artifact_{i:02d}.bam"],
            tool=f"tool{i}", image=None, image_digest=None, request_key=None, env_name=None,
            sif_path=None, inputs=inputs, outputs=outputs,
            resources=pr.StageResources(cpus=None, mem=None, time=None, gpus=0, requested_by="default",
                                        threads_slot=None)))
    return pr.PipelineRecord(
        name="wide", version="1", created_at="2026-09-29T00:00:00+00:00", description={"name": "wide"},
        env_digests=["sha256:" + "b" * 64], params=list(params.values()), samplesheet=_key_sheet("S1", "S2"),
        compute_env=None, modules=[], local_runtime=None, stages=stages, scripts=[], inputs=[], defaults=[], notes=[])


def _with_cohort(rec: pr.PipelineRecord, *names: str) -> pr.PipelineRecord:
    return rec.model_copy(update={"stages": [s.model_copy(update={"scope": "cohort"}) if s.name in names else s
                                             for s in rec.stages]})


def _cohort() -> pr.PipelineRecord:
    """Three stages, the middle one run once over the cohort."""
    return _with_cohort(_wide_record(n_stages=3), "STAGE_01")


def _no_shared() -> pr.PipelineRecord:
    """A record whose every input is a samplesheet column: no shared params at all."""
    rec = _wide_record(n_stages=2).model_copy(update={"params": []})
    stages = [s.model_copy(update={"inputs": [i for i in s.inputs if i.origin == "stage"]}) for s in rec.stages]
    return rec.model_copy(update={"stages": stages})


def _no_outputs() -> pr.PipelineRecord:
    """Two stages that publish nothing."""
    rec = _wide_record(n_stages=2)
    return rec.model_copy(update={"stages": [s.model_copy(update={"outputs": []}) for s in rec.stages]})


# ── the header banner ──────────────────────────────────────────────────────────


class TestHeader:
    def test_the_header_names_the_description_the_env_digest_short_and_full_and_the_stages(self):
        html = _page()
        assert ('<td class="k">Built from</td><td>a written description, kept in <code>.pipeline/</code> and shown '
                "at the foot of this page — HISAT2 alignment + htseq-count over the airway samples</td>") in html
        assert f"<b>{DIGEST.split(':')[1][:12]}</b> <code>{DIGEST}</code>" in html   # short form beside the full one
        assert ("3 in execution order: <code>HISAT2</code> → <code>SAMTOOLS</code> → "
                "<code>HTSEQ_COUNT</code>") in html

    def test_the_rows_are_exactly_these_in_this_order_and_cluster_only_when_an_env_was_named(self):
        rows = ["Built from", "Created", "Image", "Stages", "Samples"]
        assert _banner_keys(_page()) == rows
        assert _banner_keys(_page(_one_row())) == rows
        assert _banner_keys(_page(_two_images())) == rows
        assert _banner_keys(_page(_local())) == rows                     # the runtime env is a local step, not a fact
        assert _banner_keys(_page(_cluster())) == rows + ["Cluster"]
        assert _banner_keys(_page(_record(compute_env="hpc", modules=[]))) == rows + ["Cluster"]

    def test_the_pill_counts_the_example_rows_and_the_stages(self):
        assert '<span class="pill na">3 example rows · 3 stages</span>' in _page()
        assert '<span class="pill na">1 example row · 3 stages</span>' in _page(_one_row())
        two = rnaseq_record(name="two", stages=2)
        assert '<span class="pill na">3 example rows · 2 stages</span>' in _page(two)

    def test_the_samples_row_counts_the_example_rows_and_says_they_are_the_rows_the_proof_ran(self):
        assert ('<td class="k">Samples</td><td>3 example rows in <code>samples.csv</code> — the rows the proof '
                "ran; replace them with yours</td>") in _page(_proven(_record()))
        assert ('<td class="k">Samples</td><td>1 example row in <code>samples.csv</code> — the rows the proof '
                "ran; replace them with yours</td>") in _page(_proven(_one_row()))

    def test_a_record_with_no_proof_attached_does_not_say_a_proof_ran_its_rows(self):
        assert ('<td class="k">Samples</td><td>3 example rows in <code>samples.csv</code> — the rows of the '
                "description; replace them with yours</td>") in _page()

    def test_the_image_row_says_every_stage_runs_inside_it_only_when_there_is_one_image(self):
        one = _banner(_page())
        assert (f'<td class="k">Image</td><td><b>aaaa1111aaaa</b> <code>{DIGEST}</code> '
                '<span class="muted">— every stage runs inside it</span></td>') in one
        two = _banner(_page(_two_images()))
        assert (f'<td class="k">Image</td><td><b>aaaa1111aaaa</b> <code>{DIGEST}</code><br>'
                f'<b>cccccccccccc</b> <code>{DIGEST_2}</code></td>') in two
        assert "every stage runs inside it" not in two

    def test_the_created_row_prints_the_record_value(self):
        rec = _record()
        html = _page(rec)
        assert f'<td class="k">Created</td><td>{_created_line(rec.created_at)}</td>' in html
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", _created_line(rec.created_at))

    def test_the_cluster_row_names_the_env_and_its_modules_only_when_a_cluster_was_named(self):
        html = _page(_cluster())
        assert ('<td class="k">Cluster</td><td><b>hpc</b> — module load <code>apptainer/1.3.2</code> '
                '<code>nextflow/24.10.0</code></td>') in html
        assert '<td class="k">Cluster</td><td><b>hpc</b> — no modules to load</td>' in _page(
            _record(compute_env="hpc", modules=[]))
        assert '<td class="k">Cluster</td>' not in _page()

    def test_the_banner_has_no_shape_or_output_directory_rows(self):
        html = _page(_cluster())
        for gone in ('<td class="k">Shape</td>', '<td class="k">Output slots</td>', "per_row", "params only",
                     "{OUTPUT_DIR}", "Forms rendered", "Record version"):
            assert gone not in html, gone


# ── the directory ────────────────────────────────────────────────────────────


_DIR_RECORDS = {"three_rows": _record, "one_row": _one_row, "cluster": _cluster, "two_images": _two_images,
                "staged_but_one": _staged_but_one, "cohort": _cohort, "no_shared": _no_shared, "wide": _wide_record,
                "no_outputs": _no_outputs, "threads": _threads, "de": _de}
_INTRO = ('<p class="note">Copy these files into the directory where you want to run Nextflow, and write your '
          '<code>samples.csv</code> there. Launch from inside it: Nextflow works out of the directory it is started '
          'in.</p>')
_NOTES = ('<ul class="notes"><li><code>runs/&lt;timestamp&gt;/</code> directories are created and populated by two '
          'blocks of code, one in <code>nextflow.config</code> and one in <code>main.nf</code>. Together they document '
          "each run's settings automatically.</li><li><code>pipeline.html</code> (this page) and <code>.pipeline/</code> "
          '(the record it was generated from, holding the description) stay with the template.</li></ul>')
class TestTheDirectory:
    def test_the_section_is_the_copy_note_the_box_with_its_legend_then_what_stays_with_the_template(self):
        sec = _section(_page(_cluster()), "directory")
        assert '<h2>Run directory overview <span class="note">scripting files and run outputs</span></h2>' in sec
        body = sec[sec.index('<div class="bx-body">') + len('<div class="bx-body">'):]
        assert body.startswith("<style>#directory .dirwrap{")
        after_style = body[body.index("</style>") + len("</style>"):]
        assert after_style.startswith(
            _INTRO + '<div class="dirwrap"><div class="dir"><div class="path">path/to/your/project/</div>'
            '<div class="cols"><div class="col"><div class="col-title">you put here</div><ul>')
        assert '</ul></div></div></div><ul class="legend"><li>' in after_style   # the box closes, the legend follows
        assert body.endswith("</li></ul></div>" + _NOTES + "</div></section>")
        assert sec.count('<div class="col">') == 2 and sec.count("<style>") == 1 and sec.count('class="legend"') == 1
        for gone in ("<table", "<pre>", "<svg", "<script", "<h3", "<dl", 'class="what"'):
            assert gone not in sec, gone

    def test_the_box_names_the_five_files_with_their_role_then_what_a_run_adds_and_nothing_more(self):
        items = _box_items(_box(_section(_page(_cluster()), "directory")))
        assert list(items) == ["you put here", "a run adds"]
        assert items["you put here"] == [
            ("main.nf", ""), ("nextflow.config", ""), ("params.yaml", ""), ("samples.csv", ""),
            ("launcher.sh", "hpc / slurm")]
        assert items["a run adds"] == [("results/&lt;sample&gt;/", ""), ("runs/&lt;timestamp&gt;/", ""), ("work/", "")]
        entries = directory_tree(_cluster())
        assert [e.group for e in entries] == ["files"] * 5 + ["written"] * 3
        assert all(e.what == "" and e.files == () for e in entries if e.group == "files")
        assert all(e.role == "" for e in entries if e.group == "written")

    def test_the_legend_is_one_line_per_directory_in_the_records_own_words_with_command_spans_as_code(self):
        for make in (_cluster, _record, _cohort, _threads, _no_outputs):
            rec = make()
            legend = _legend_items(_legend(_section(_page(rec), "directory")))
            written = [e for e in directory_tree(rec) if e.group == "written"]
            assert [n for n, _, _ in legend] == [_e(e.name) for e in written], make.__name__
            for (_, what, files), e in zip(legend, written):
                assert what == _ticks_to_code(e.what), (make.__name__, e.name)
                assert files == [(_e(n), _ticks_to_code(w), _e(by)) for n, w, by in e.files], (make.__name__, e.name)

    def test_what_a_run_adds_is_results_per_sample_the_run_records_and_work(self):
        e = _entries(_record())
        assert e["results/<sample>/"].what == (
            "each sample gets its own directory under `results/`, named by the `sample` column of samples.csv "
            "(one sample per row); `results/` is defined in params.yaml by the `outdir:` parameter")
        assert e["runs/<timestamp>/"].what == "one directory per run, never overwritten"
        assert e["work/"].what == "Nextflow's canonical work directory"
        assert "results/" not in e                                     # no cohort stage: no flat results entry
        assert all(x.files == () for n, x in e.items() if n != "runs/<timestamp>/")

    def test_the_run_records_are_the_generators_own_list_each_file_with_what_writes_it(self):
        files = _entries(_record())["runs/<timestamp>/"].files
        assert files == RUN_RECORDS
        assert [n for n, _, _ in files] == list(RUN_RECORD_FILES) == [
            "params.json", "samples.csv", "trace.txt", "report.html", "timeline.html", "nextflow.log",
            "<pipeline>-<job id>.out", "<pipeline>-<job id>.err"]
        assert [by for _, _, by in files] == ["params.yaml", "params.yaml", "nextflow.config", "nextflow.config",
                                              "nextflow.config", "launcher.sh", "launcher.sh", "launcher.sh"]
        assert files[0][1] == "every param as resolved; re-runs as `-params-file`"
        assert files[1][1] == "a copy of the samplesheet as read"

    def test_a_results_directory_is_listed_only_when_a_stage_publishes_into_it(self):
        assert [x.name for x in directory_tree(_no_outputs()) if x.group == "written"] == ["runs/<timestamp>/", "work/"]
        kept = _record()
        for st in kept.stages:
            for o in st.outputs:
                o.published = False                   # written, but every file stays in work/
        assert [x.name for x in directory_tree(kept) if x.group == "written"] == ["runs/<timestamp>/", "work/"]
        assert [x.name for x in directory_tree(_cohort()) if x.group == "written"] == [
            "results/<sample>/", "results/", "runs/<timestamp>/", "work/"]
        assert _entries(_cohort())["results/"].what == (
            "the cohort stages' results, published flat beside the per-sample directories (the same `outdir:`)")

    def test_the_section_speaks_the_files_words_and_no_placeholder(self):
        for make in _DIR_RECORDS.values():
            spoken = _spoken(_section(_page(make()), "directory"))
            assert not _PLACEHOLDER_RE.search(spoken), (make.__name__, _PLACEHOLDER_RE.findall(spoken))
        spoken = _spoken(_section(_page(_cluster()), "directory"))
        for word in ("main.nf", "nextflow.config", "params.yaml", "samples.csv", "launcher.sh", "outdir:",
                     "params.json", "trace.txt", "report.html", "timeline.html", "results/<sample>/",
                     "runs/<timestamp>/", "work/", "hpc / slurm", "defined in params.yaml", "defined in nextflow.config",
                     "two blocks of code", "stay with the template"):
            assert word in spoken, word
        for gone in ("How it is used", "What it holds", "Our conventions", "Decided by", "nextflow run main.nf",
                     "MANIFEST", "copy this directory", "Copy this directory", "publishDir", "-profile", "module load",
                     "HISAT2", "aligned.bam", ".sif", "nextflow clean", ".nextflow/", "threads", "· copy",
                     "copy, then edit", "write your own", "cluster only", "run.json", "from main.nf",
                     "defined in main.nf"):
            assert gone not in spoken, gone

    @pytest.mark.parametrize("which", sorted(_DIR_RECORDS))
    def test_the_box_is_computed_from_the_record_alone_and_is_the_same_every_time(self, which):
        rec = _DIR_RECORDS[which]()
        assert directory_tree(rec) == directory_tree(rec)
        assert all(isinstance(e, DirEntry) for e in directory_tree(rec))
        assert _section(_page(rec), "directory") == _section(_page(rec), "directory")

    def test_a_one_row_description_lists_the_same_directory_as_the_three_row_one(self):
        assert directory_tree(_one_row()) == directory_tree(_record())

# ── the picture ────────────────────────────────────────────────────────────────


class TestThePicture:
    def test_one_node_per_stage_column_shared_param_and_output(self):
        rec, svg = _record(), _svg(_page())
        assert svg.count('data-node="stage"') == len(rec.stages) == 3
        assert svg.count('data-node="column"') == len(rec.samplesheet.columns) == 2
        # a per-sample param IS its samplesheet column; only the shared params get param nodes
        shared = [p for p in rec.params if p.kind == "shared"]
        assert svg.count('data-node="param"') == len(shared) == 3
        assert svg.count('data-node="column"') + svg.count('data-node="param"') == len(rec.params)
        published = [o for s in rec.stages for o in s.outputs if o.published]   # the BAM and the counts table
        assert svg.count('data-node="output"') == len(published) == 2
        assert not rec.stage("SAMTOOLS").outputs[0].published                  # the index, kept in work/: not drawn
        assert 'data-id="o:SAMTOOLS/aligned.bam.bai"' not in svg
        rec.stage("HISAT2").outputs[0].published = False                      # the BAM, kept in work/ too
        assert _svg(_page(rec)).count('data-node="output"') == 1
        for p in rec.params:
            assert f'data-name="{p.name}"' in svg
        assert 'data-node="file"' not in svg                                # the files boxes are the other picture's

    def test_the_column_titles_and_the_group_headers_are_the_files_names_left_to_right(self):
        layout = picture_layout(_record())
        assert [t for _, t in layout.titles] == ["samples.csv & params.yaml", "stages, in execution order",
                                                 "published to results/"]
        xs = [x for x, _ in layout.titles]
        assert xs == sorted(xs) and len(set(xs)) == 3
        assert [h for _, _, h in layout.headers] == ["samples.csv", "params.yaml"]
        svg = _svg(_page())
        assert '<text class="title" x="16.0" y="16.0">samples.csv &amp; params.yaml</text>' in svg
        assert ">stages, in execution order</text>" in svg and ">published to results/</text>" in svg
        assert svg.index('class="grp" x="16.0" y="44.0">samples.csv</text>') < svg.index(">params.yaml</text>")

    def test_the_row_key_is_drawn_as_the_key_column_and_never_wired_to_a_stage(self):
        """`sample` is what every task is tagged by and every results directory named
        after — not data a stage reads. It gets a node (bold, cyan) and no edge, even
        though HTSEQ_COUNT names `{SAMPLE}` in its command."""
        rec = _record()
        assert any(i.name == "SAMPLE" and i.origin == "column" for i in rec.stage("HTSEQ_COUNT").inputs)
        layout = picture_layout(rec)
        key = next(n for n in layout.nodes if n.id == "c:SAMPLE")
        assert (key.kind, key.classes, key.line1, key.line2) == ("column", "key", "sample", "row key")
        assert key.tooltip == "samples.csv column sample — the row key: it tags every task and names results/<sample>/"
        assert not [e for e in layout.edges if e.src == "c:SAMPLE" or e.dst == "c:SAMPLE"]
        assert not [e for e in layout.edges if e.kind == "input" and e.src == "c:SAMPLE"]
        svg = _svg(_page())
        assert 'class="node column key" data-node="column" data-id="c:SAMPLE" data-name="SAMPLE"' in svg
        assert 'data-from="c:SAMPLE"' not in svg and 'data-to="c:SAMPLE"' not in svg
        assert ">sample</text>" in svg and ">row key</text>" in svg

    def test_the_other_columns_and_the_shared_params_speak_the_files_vocabulary(self):
        layout = picture_layout(_record())
        by = {n.id: n for n in layout.nodes}
        assert (by["c:READS"].kind, by["c:READS"].line1, by["c:READS"].line2) == ("column", "reads", "column · path")
        assert by["c:READS"].tooltip == "samples.csv column reads · path — single-end reads"
        assert (by["p:GTF"].kind, by["p:GTF"].line1, by["p:GTF"].line2) == ("param", "params.gtf", "path")
        assert (by["p:HISAT2_INDEX"].line1, by["p:HISAT2_INDEX"].line2) == ("params.hisat2_index", "prefix")
        assert (by["p:STRANDED"].line1, by["p:STRANDED"].line2) == ("params.stranded", "value")
        assert by["p:GTF"].tooltip == f"params.gtf · a path · example {GTF} — gene annotation"
        assert "p:READS" not in by and "p:SAMPLE" not in by       # per-sample params are not drawn as params
        svg = _svg(_page())
        for shown in ("params.gtf", "params.hisat2_index", "params.stranded", "reads", "column · path"):
            assert f">{shown}</text>" in svg, shown

    def test_stage_nodes_say_the_tool_and_whether_they_run_per_sample_or_over_the_cohort(self):
        by = {n.id: n for n in picture_layout(_record()).nodes}
        assert by["s:HISAT2"].line2 == "hisat2 · per sample"
        assert by["s:HTSEQ_COUNT"].line2 == "htseq-count · per sample"
        assert by["s:HISAT2"].tooltip == ("stage 1 HISAT2 · hisat2 · runs once per sample · image aaaa1111aaaa · "
                                          "unsized (default cluster request)")
        sized = _record(sized=SIZED)
        assert picture_layout(sized).nodes[5].id == "s:HISAT2"
        assert picture_layout(sized).nodes[5].tooltip == (
            "stage 1 HISAT2 · hisat2 · runs once per sample · image aaaa1111aaaa · "
            "cluster request cpus 8 · mem 32G · time 4:00:00 · gpus 0")
        by = {n.id: n for n in picture_layout(_cohort()).nodes}
        assert by["s:STAGE_01"].line2 == "tool1 · cohort" and by["s:STAGE_00"].line2 == "tool0 · per sample"
        assert "runs once over the cohort" in by["s:STAGE_01"].tooltip
        assert ">hisat2 · per sample</text>" in _svg(_page())

    def test_output_nodes_are_named_as_the_files_and_placed_in_their_results_directory(self):
        by = {n.id: n for n in picture_layout(_record()).nodes}
        counts = by["o:HTSEQ_COUNT/{SAMPLE}.counts.tsv"]
        assert (counts.kind, counts.line1, counts.line2) == ("output", "<sample>.counts.tsv", "results/<sample>/")
        assert counts.tooltip == "results/<sample>/<sample>.counts.tsv · published by HTSEQ_COUNT as its output counts"
        assert (by["o:HISAT2/aligned.bam"].line1, by["o:HISAT2/aligned.bam"].line2) == ("aligned.bam", "results/<sample>/")
        assert by["o:HISAT2/aligned.bam"].tooltip == "results/<sample>/aligned.bam · published by HISAT2 as its output bam"
        by = {n.id: n for n in picture_layout(_cohort()).nodes}
        assert by["o:STAGE_01/artifact_01.bam"].line2 == "results/"
        assert by["o:STAGE_00/artifact_00.bam"].line2 == "results/<sample>/"
        assert by["o:STAGE_01/artifact_01.bam"].tooltip == "results/artifact_01.bam · published by STAGE_01 as its output bam"
        svg = _svg(_page())
        assert ">&lt;sample&gt;.counts.tsv</text>" in svg and ">results/&lt;sample&gt;/</text>" in svg
        assert 'data-edge="publish" data-from="s:HTSEQ_COUNT" data-to="o:HTSEQ_COUNT/{SAMPLE}.counts.tsv"' in svg

    def test_stage_to_stage_edges_carry_their_artifact_labels(self):
        svg = _svg(_page())
        edges = re.findall(r'<path class="edge stage" data-edge="stage" data-from="s:(\w+)" data-to="s:(\w+)" '
                           r'data-artifacts="([^"]*)"', svg)
        # HTSEQ_COUNT names only the BAM; the index SAMTOOLS writes beside it feeds no stage
        assert sorted(edges) == [("HISAT2", "HTSEQ_COUNT", "aligned.bam"), ("HISAT2", "SAMTOOLS", "aligned.bam")]
        labels = re.findall(r'<g class="lbl" data-edge="stage-label"[^>]*>.*?<text[^>]*>([^<]*)</text></g>', svg)
        assert sorted(labels) == ["aligned.bam", "aligned.bam"]

    def test_an_artifact_named_after_the_sample_is_labelled_on_its_edges_as_the_files_name_it(self):
        """The vocabulary rule on the cyan edges. HISAT2 writing `{sample}.bam` publishes
        a node that reads `<sample>.bam`; the edges carrying the same file to SAMTOOLS
        and HTSEQ_COUNT must read the same — the picture cannot call one file by two
        names, and the record's placeholder is not a name a reader of the files knows."""
        rec = _sample_named()
        assert rec.stage("SAMTOOLS").commands == ["samtools index {SAMPLE}.bam"]
        layout = picture_layout(rec)
        by = {n.id: n for n in layout.nodes}
        assert by["o:HISAT2/{SAMPLE}.bam"].line1 == "<sample>.bam"
        labels = {(e.src, e.dst): e.label for e in layout.edges if e.kind == "stage"}
        assert labels == {("s:HISAT2", "s:SAMTOOLS"): "<sample>.bam", ("s:HISAT2", "s:HTSEQ_COUNT"): "<sample>.bam"}
        assert [t.text for t in layout.texts if t.role == "label"] == ["<sample>.bam", "<sample>.bam"]
        assert "{SAMPLE}" not in _spoken(_svg(_page(rec)))

    def test_every_column_and_param_a_stage_reads_is_an_edge_into_it_except_the_row_key(self):
        rec, svg = _record(), _svg(_page())
        key = rec.samplesheet.columns[0].placeholder
        cols = {c.placeholder for c in rec.samplesheet.columns}
        expected = 0
        for s in rec.stages:
            for i in s.inputs:
                if i.origin in ("param", "column") and i.name != key:
                    src = f"c:{i.name}" if i.name in cols else f"p:{i.name}"
                    assert f'data-edge="input" data-from="{src}" data-to="s:{s.name}"' in svg
                    expected += 1
        assert svg.count('data-edge="input"') == expected == 4

    def test_the_machine_keys_carry_the_records_own_names_and_nothing_a_reader_sees_does(self):
        """The hover JS matches `data-from`/`data-to` against `data-id`, so the picture
        addresses nodes by the record's own names (a param's placeholder, an artifact's
        templated name); those attributes are never rendered. Strip them and no
        placeholder is left anywhere in the picture."""
        svg = _svg(_page())
        assert 'data-id="o:HTSEQ_COUNT/{SAMPLE}.counts.tsv" data-name="{SAMPLE}.counts.tsv"' in svg
        assert 'data-id="p:HISAT2_INDEX" data-name="HISAT2_INDEX"' in svg
        assert not _PLACEHOLDER_RE.search(_MACHINE_KEY_RE.sub("", svg))
        assert not _PLACEHOLDER_RE.search(_spoken(svg))

    def test_the_legend_says_every_stage_runs_per_row_and_that_sample_is_the_row_key(self):
        sec = _section(_page(), "picture")
        assert ('<h2>Nextflow pipeline overview <span class="note">samples.csv and params.yaml → stages in execution order → '
                "published outputs</span></h2>") in sec
        assert ('<p class="note">Every stage runs once per row of <code>samples.csv</code>; <code>sample</code> '
                "is the row key — it tags each task and names <code>results/&lt;sample&gt;/</code>. Thin grey "
                "lines: a column or <code>params.*</code> value a stage reads.") in sec
        assert "A dashed stage box is <b>unsized</b> (default request)." in sec
        assert "Hover or focus a node to trace it.</p>" in sec

    def test_a_record_with_no_shared_params_says_none_under_params_yaml(self):
        layout = picture_layout(_no_shared())
        assert [h for _, _, h in layout.headers] == ["samples.csv", "params.yaml", "(none)"]
        assert [n.id for n in layout.nodes if n.kind in ("column", "param")] == ["c:SAMPLE"]

    def test_the_svg_carries_a_viewbox_and_scales_down_to_its_container(self):
        svg = _svg(_page())
        m = re.search(r'viewBox="0 0 (\d+) (\d+)"', svg)
        assert m and int(m.group(1)) > 0 and int(m.group(2)) > 0
        assert 'width="100%"' in svg and f"max-width:{m.group(1)}px" in svg

    def test_a_chain_is_one_stage_per_row_in_execution_order(self):
        assert picture_layout(_chain()).rows == [["TRIM"], ["ALIGN"], ["SORT"]]
        # the fixture fans out of HISAT2: SAMTOOLS and HTSEQ_COUNT each read only its BAM
        assert picture_layout(_record()).rows == [["HISAT2"], ["SAMTOOLS", "HTSEQ_COUNT"]]

    def test_a_one_row_description_draws_the_same_picture_as_the_three_row_one(self):
        """The example rows are data for the samplesheet table, not for the picture: a
        one-row description builds the same columns, params, stages and outputs."""
        assert picture_layout(_one_row()) == picture_layout(_record())

    def test_stages_of_one_rank_sit_side_by_side_on_a_wide_record(self):
        layout = picture_layout(_wide_record())
        assert ["STAGE_03", "STAGE_04", "STAGE_05"] in layout.rows
        row = [n for n in layout.nodes if n.name in ("STAGE_03", "STAGE_04", "STAGE_05")]
        assert len({n.y for n in row}) == 1
        xs = sorted((n.x, n.x + n.w) for n in row)
        assert all(a[1] < b[0] for a, b in zip(xs, xs[1:]))

    def test_no_text_overlaps_and_nothing_leaves_the_viewbox_on_a_wide_record(self):
        """Twelve stages, twelve params, the key column, a three-wide rank, two long
        edges: every label the picture draws must clear every other label and every
        node box."""
        layout = picture_layout(_wide_record())
        texts = layout.texts
        assert len(texts) > 60
        for i, a in enumerate(texts):
            for b in texts[i + 1:]:
                clear = (a.x + a.w <= b.x or b.x + b.w <= a.x or a.y + a.h <= b.y or b.y + b.h <= a.y)
                assert clear, f"{a.role} {a.text!r} overlaps {b.role} {b.text!r}"
        for lbl in (t for t in texts if t.role == "label"):
            for n in layout.nodes:
                clear = (lbl.x + lbl.w <= n.x or n.x + n.w <= lbl.x or lbl.y + lbl.h <= n.y or n.y + n.h <= lbl.y)
                assert clear, f"label {lbl.text!r} overlaps node {n.id}"
        for n in layout.nodes:
            assert 0 <= n.x and n.x + n.w <= layout.width and 0 <= n.y and n.y + n.h <= layout.height
        for t in texts:
            assert 0 <= t.x and t.x + t.w <= layout.width and 0 <= t.y and t.y + t.h <= layout.height
        html = render_pipeline_page(_wide_record())
        assert _svg(html).count('data-node="stage"') == 12
        assert _svg(html).count('data-edge="stage"') == 15
        assert _svg(html).count('data-node="column"') == 1 and 'data-from="c:SAMPLE"' not in _svg(html)

    def test_the_layout_is_computed_from_the_record_alone_and_is_the_same_every_time(self):
        rec = _record()
        assert picture_layout(rec) == picture_layout(rec)
        assert picture_layout(_record()) == picture_layout(_record())     # two builds, no clock in the geometry
        assert picture_layout(_wide_record()) == picture_layout(_wide_record())

    def test_the_unsized_stage_is_drawn_dashed_and_the_sized_one_is_not(self):
        assert 'class="node stage unsized" data-node="stage" data-id="s:HISAT2"' in _svg(_page())
        sized = _record(sized=SIZED)
        assert 'class="node stage" data-node="stage" data-id="s:HISAT2"' in _svg(_page(sized))

    def test_hovering_is_a_class_toggle_and_the_page_needs_nothing_from_the_network(self):
        html = _page(_cluster())
        assert "<script src=" not in html and "<link " not in html
        assert "@import" not in html and "url(http" not in html and "url(//" not in html
        assert "http://" not in html and "https://" not in html
        assert html.count('getElementById("pipeline-') == 1 and 'getElementById("pipeline-picture")' in html
        assert 'classList.add("hl")' in html
        assert "fetch(" not in html and "XMLHttpRequest" not in html


    def test_the_cpus_placeholder_is_not_drawn_as_a_params_yaml_value_nor_wired(self):
        rec = _threads()
        svg = _svg(_page(rec))
        assert rec.param("CPUS").kind == "cpus" and "CPUS" not in svg
        assert re.findall(r'data-node="param" data-id="([^"]+)"', svg) == ["p:HISAT2_INDEX", "p:STRANDED", "p:GTF"]
        assert not [e for e in picture_layout(rec).edges if "CPUS" in e.src]
        # nothing sized the stage, so it is drawn as unsized; the description's sizing is what it shows
        assert 'class="node stage unsized" data-node="stage" data-id="s:HISAT2"' in svg
        sized = _svg(_page(_threads(sized=SIZED)))
        assert 'class="node stage" data-node="stage" data-id="s:HISAT2"' in sized
        assert "cluster request cpus 8 · mem 32G · time 4:00:00 · gpus 0" in sized


# ── the example samplesheet ──────────────────────────────────────────────────


class TestExampleSamplesheet:
    def test_the_section_is_one_pre_with_the_header_and_the_first_example_row_then_the_columns_in_words(self):
        sec = _section(_page(), "samplesheet")
        assert ('<h2>Example samples.csv <span class="note">one sample: the header and the first row the proof '
                "ran</span></h2>") in sec
        assert sec.count("<pre>") == 1
        assert "<pre>sample,reads\nSRR1039508,/data/reads/SRR1039508_10K_R1.fastq.gz</pre>" in sec
        assert sec.endswith(
            '<p class="note"><code>sample</code> — the row key: it tags every task and names results/&lt;sample&gt;/; '
            "<code>reads</code> — single-end reads. One row per sample, paths absolute.</p></div></section>")
        assert "SRR1039509" not in sec and "SRR1039512" not in sec                 # one sample, not the sheet
        assert "<table" not in sec and "<ul>" not in sec

    def test_the_example_is_the_samplesheets_own_first_row_whatever_the_record(self):
        for make in (_record, _one_row, _cluster, _cohort, _no_shared, _threads, _de):
            rec = make()
            cols = [c.name for c in rec.samplesheet.columns]
            first = ",".join(str(rec.samplesheet.rows[0].get(c, "")) for c in cols)
            assert f"<pre>{_e(','.join(cols))}\n{_e(first)}</pre>" in _section(_page(rec), "samplesheet"), make.__name__
        assert "<pre>sample\nS1</pre>" in _section(_page(_no_shared()), "samplesheet")

    def test_a_column_without_a_description_is_still_named_by_its_kind(self):
        rec = _record()
        cols = [c.model_copy(update={"description": None}) if c.name == "reads" else c
                for c in rec.samplesheet.columns]
        bare = rec.model_copy(update={"samplesheet": rec.samplesheet.model_copy(update={"columns": cols})})
        assert "<code>reads</code> — a path. One row per sample, paths absolute." in _section(_page(bare), "samplesheet")

    def test_a_record_with_no_example_rows_shows_the_header_alone(self):
        rec = _record()
        empty = rec.model_copy(update={"samplesheet": rec.samplesheet.model_copy(update={"rows": []})})
        assert "<pre>sample,reads</pre>" in _section(_page(empty), "samplesheet")

# ── run it locally ─────────────────────────────────────────────────────────────


class TestRunLocally:
    def test_it_is_three_steps_change_directory_make_nextflow_available_run_with_the_one_run_line(self):
        html = _page()
        sec = _section(html, "run-local")
        assert ('<h2>Run it locally <span class="note">every row of samples.csv, with Nextflow through '
                "docker</span></h2>") in sec
        assert sec.count("<ol>") == 1 and sec.count("<li>") == 3
        cd, make, run = _steps(sec)
        assert cd == _LOCAL_CD + "<pre>cd /path/to/rnaseq_counts</pre>"
        assert "launcher.sh" not in cd                                  # the launcher is the cluster's
        assert make.startswith("Make <code>nextflow</code> available")
        assert run == ("Run. Nextflow starts every stage inside the frozen image through docker; <code>-resume</code> "
                       "re-runs only the stages whose inputs or parameters changed. A value after the line — "
                       "<code>--stranded &lt;value&gt;</code> — wins over <code>params.yaml</code> for that one run "
                       "only; to change what the directory runs, edit <code>params.yaml</code>. "
                       "Nextflow's own log stays at <code>.nextflow.log</code> here; to "
                       "file it with the run records as the launcher does, start with <code>nextflow -log "
                       "runs/&lt;stamp&gt;/nextflow.log run … --run_stamp &lt;stamp&gt;</code>."
                       f"<pre>{RUN_LOCAL}</pre>")
        assert RUN_LOCAL == "nextflow run main.nf -profile local -params-file params.yaml -resume"
        # one spelling on the whole page, in this step alone
        assert set(re.findall(r"nextflow run main\.nf[^<]*", html)) == {RUN_LOCAL}
        assert html.count(f"<pre>{RUN_LOCAL}</pre>") == 1
        assert sec.endswith("</ol></div></section>")                     # the steps are the whole section

    def test_with_the_runtime_env_recorded_step_two_is_source_its_activate_script(self):
        html = _page(_local())
        sec = _section(html, "run-local")
        _, make, _ = _steps(sec)
        assert make == ("Make <code>nextflow</code> available. This checkout's runtime env carries it with its own "
                        "Java; sourcing the line below puts both on your PATH for this shell. Docker must be running "
                        f"with <code>bioinf_rnaseq_cli:latest</code> present.<pre>source {ACTIVATE}</pre>")
        assert 'class="warn"' not in sec and sec.count("<pre>") == 3
        assert html.count(f"source {ACTIVATE}") == 1 and NEXTFLOW not in html   # the binary's path is not a step
        assert "was not recorded" not in sec

    def test_when_nextflow_was_missing_from_the_runtime_env_the_step_warns_and_still_sources(self):
        sec = _section(_page(_local_no_nextflow()), "run-local")
        _, make, _ = _steps(sec)
        assert make.startswith("Make <code>nextflow</code> available. This checkout's runtime env carries it with its "
                               "own Java; sourcing the line below puts both on your PATH for this shell. Docker must "
                               "be running with <code>bioinf_rnaseq_cli:latest</code> present.")
        assert make.endswith(' <span class="warn">nextflow was not in the runtime env when this page was rendered: '
                             f'run <code>./scripts/setup.sh</code> first.</span><pre>source {ACTIVATE}</pre>')
        assert sec.count('class="warn"') == 1

    def test_with_no_runtime_env_recorded_the_step_says_so_and_types_nothing(self):
        sec = _section(_page(), "run-local")
        _, make, _ = _steps(sec)
        assert make == ("Make <code>nextflow</code> available on your PATH — this machine's runtime env was not "
                        "recorded when the page was rendered. Docker must be running with "
                        "<code>bioinf_rnaseq_cli:latest</code> present.")
        assert "<pre>" not in make and "source " not in sec and "activate" not in sec
        assert sec.count("<pre>") == 2 and 'class="warn"' not in sec

    def test_the_image_that_must_be_present_is_named_from_the_record_or_its_absence_stated_in_step_two(self):
        for rec in (_two_images(), _two_images(_local())):
            _, make, _ = _steps(_section(_page(rec), "run-local"))
            assert make.split("<pre>")[0].endswith("Docker must be running with every frozen image present "
                                                   "(<code>nextflow.config</code> names them).")
        rec = _record()
        untagged = rec.model_copy(update={"stages": [s.model_copy(update={"image": None}) for s in rec.stages]})
        sec = _section(_page(untagged), "run-local")
        cd, make, run = _steps(sec)
        assert make.endswith("Docker must be running with the frozen image present.")
        assert "bioinf_rnaseq_cli" not in sec
        assert "Docker" not in cd and "Docker" not in run                 # the requirement lives in step two only

    def test_the_first_step_points_at_the_files_above_whatever_the_record(self):
        for rec in (_record(), _local(), _cluster(), _one_row(), _cohort(), _threads()):
            sec = _section(_page(rec), "run-local")
            assert _steps(sec)[0] == _LOCAL_CD + f"<pre>cd /path/to/{rec.name}</pre>"
            assert sec.endswith("</ol></div></section>")
            assert "Results land in" not in sec and "What ran" not in sec   # the directory section says both

    def test_there_is_no_by_hand_item_and_no_docker_line_anywhere_on_the_page(self):
        for make in (_record, _one_row, _cluster, _two_images, _wide_record, _local, _local_no_nextflow):
            html = _page(make())
            for gone in ("docker run", "commands.sh", "One sample by hand", "B. Every sample", "B. The one row",
                         "enter the image", "Enter the image", "Nothing to enter", "apptainer shell",
                         "add a <code>-v</code>", "<h3"):
                assert gone not in html, (make.__name__, gone)
            assert not re.search(r"\s-v\s", html), make.__name__
            assert _section(html, "run-local").count("<ol>") == 1

    def test_the_local_section_never_mentions_the_cluster_and_the_cluster_section_never_the_laptop(self):
        """The cluster section's one laptop-side word is the docker image the agent is
        asked to convert; the steps themselves never mention docker, nor sourcing anything."""
        for rec in (_cluster(), _cluster(local_runtime=RUNTIME)):
            html = _page(rec)
            local, hpc = _section(html, "run-local"), _section(html, "run-hpc")
            assert "sbatch" not in local and "apptainer" not in local and "module load" not in local
            assert "source " not in hpc and ACTIVATE not in hpc and "<details" not in hpc and "<pre>python" not in hpc
            assert "docker" not in hpc[hpc.index("<ol>"):]


# ── run it on the cluster ──────────────────────────────────────────────────────


#: The cluster's first step, verbatim: change directory, every path a cluster path, and what lives there.
_HPC_CD = ("Change into the run directory on the cluster: the files above, with your <code>samples.csv</code> beside "
           "them, every path in it and in <code>params.yaml</code> a cluster path. SLURM starts the manager job here; "
           "the launcher keeps Nextflow's own files under <code>.nextflow_home</code> inside it.")
#: The sentence every submit step ends with: extra flags reach Nextflow, and win.
_PASSTHROUGH = (" Flags after <code>launcher.sh</code> go through to Nextflow: <code>--stranded &lt;value&gt;</code> "
                "overrides <code>params.yaml</code> for this run.")


class TestRunOnTheCluster:
    def test_with_a_cluster_named_the_note_says_where_the_sif_is_and_the_launcher_loads_the_modules(self):
        html = _page(_cluster())
        sec = _section(html, "run-hpc")
        assert ('<h2>Run it on the cluster <span class="note">the same files, through the .sif and SLURM'
                "</span></h2>") in sec
        assert (f'<p class="note">The <code>slurm</code> profile in <code>nextflow.config</code> runs the '
                f"<code>.sif</code> at <code>{SIF}</code>.</p>") in sec
        assert sec.count('class="note">The <code>slurm</code>') == 1
        assert sec.index("</p>") < sec.index("<ol>")                    # the note comes first
        assert ("Submit. <code>launcher.sh</code> loads <code>apptainer/1.3.2</code> <code>nextflow/24.10.0</code> "
                "and runs Nextflow as a small manager job; every stage of every sample is its own SLURM job. "
                "Nothing to activate by hand." + _PASSTHROUGH + f"<pre>{RUN_HPC}</pre>") in sec
        assert "stage_apptainer_image(" not in sec                      # the agent is the way; no call to paste
        assert "module load" not in sec                                 # the launcher does the loading
        assert _banner(html).count("module load") == 1 and html.count("module load") == 1   # the banner, once

    def test_a_predicted_sif_path_is_a_warning_that_names_the_staging_call_not_a_claim_it_was_staged(self):
        """`build_pipeline(compute_env=…)` computes the .sif path from the env block and
        the local cache; nothing on the cluster was looked at. The page says whether it
        is staged is not recorded, and how to put the file there — never "where
        stage_apptainer_image put it", and never that it is absent, which nothing observed."""
        sec = _section(_page(_cluster(local_runtime=RUNTIME)), "run-hpc")
        assert (f'<p class="note">The <code>slurm</code> profile in <code>nextflow.config</code> runs the '
                f"<code>.sif</code> at <code>{SIF}</code>.</p>"
                '<p class="warn-note">Whether it is staged there is not recorded here; if it is not on the cluster '
                "yet, ask the agent to convert the docker image <code>bioinf_rnaseq_cli:latest</code> to a "
                "<code>.sif</code> and ship it to <b>hpc</b>.</p>") in sec
        assert "put it on" not in sec and "sha256" not in sec and "writes on" not in sec and "Staged there" not in sec
        assert sec.count('class="warn-note"') == 1 and sec.count('class="note">The <code>slurm</code>') == 1
        assert "stage_apptainer_image" not in sec                          # the agent is the way; no call to paste

    def test_without_a_cluster_named_a_warning_says_the_container_is_empty_and_how_to_set_it(self):
        html = _page()
        sec = _section(html, "run-hpc")
        assert (
            '<p class="warn-note">The <code>slurm</code> profile\'s <code>container</code> in '
            "<code>nextflow.config</code> is empty; the workflow refuses to start until it is set. Build the "
            "pipeline again with <code>compute_env=</code> naming the cluster, or ask the agent to convert the docker "
            "image <code>bioinf_rnaseq_cli:latest</code> to a <code>.sif</code> and ship it to <b>the cluster</b>. "
            "Then set <code>container</code> to the <code>.sif</code> it reports.</p>") in sec
        assert sec.index('class="warn-note"') < sec.index("<ol>")
        assert 'class="note">The <code>slurm</code>' not in sec
        assert SIF not in html and "module load" not in html
        assert ("Submit. <code>launcher.sh</code> runs Nextflow as a small manager job — make apptainer and "
                "nextflow available first, it was built without a cluster named and loads no modules; every "
                "stage of every sample is its own SLURM job." + _PASSTHROUGH + f"<pre>{RUN_HPC}</pre>") in sec
        assert "Nothing to activate by hand." not in sec

    def test_an_env_named_without_a_sif_names_that_env_in_the_call_and_loads_no_modules(self):
        sec = _section(_page(_record(compute_env="hpc", modules=[])), "run-hpc")
        assert 'class="warn-note"' in sec and "ship it to <b>hpc</b>." in sec
        assert ("Submit. <code>launcher.sh</code> runs Nextflow as a small manager job — make apptainer and "
                "nextflow available first; every stage of every sample is its own SLURM job." + _PASSTHROUGH
                + f"<pre>{RUN_HPC}</pre>") in sec
        assert "built without a cluster named" not in sec and "module load" not in sec
        assert "Nothing to activate by hand." not in sec

    def test_one_note_per_image_each_naming_its_image_when_there_are_several(self):
        sec = _section(_page(_staged_but_one()), "run-hpc")
        assert (f'<p class="note">The <code>slurm</code> profile in <code>nextflow.config</code> runs the '
                f"<code>.sif</code> for image <code>aaaa1111aaaa</code> at <code>{SIF}</code>.</p>"
                '<p class="warn-note">Whether it is staged there is not recorded here') in sec
        assert ('<p class="warn-note">The <code>slurm</code> profile\'s <code>container</code> in '
                "<code>nextflow.config</code> is empty for image <code>cccccccccccc</code>; the workflow refuses") in sec
        assert sec.count('class="warn-note"') == 2 and sec.count('class="note">The <code>slurm</code>') == 1
        assert sec.index("for image <code>aaaa1111aaaa</code>") < sec.index("for image <code>cccccccccccc</code>")
        assert "Submit. <code>launcher.sh</code> loads <code>apptainer/1.3.2</code> and runs Nextflow" in sec
        bare = _section(_page(_two_images()), "run-hpc")
        assert bare.count('class="warn-note"') == 2 and 'class="note">The <code>slurm</code>' not in bare

    def test_it_is_three_steps_copy_submit_watch_with_the_one_spelling_of_the_submit_line(self):
        for make in (_record, _cluster, _two_images, _local):
            html = _page(make())
            sec = _section(html, "run-hpc")
            assert sec.count("<ol>") == 1 and sec.count("<li>") == 3, make.__name__
            cd, submit, watch = _steps(sec)
            assert cd == _HPC_CD + "<pre>cd /path/in/your/project/rnaseq_counts</pre>", make.__name__
            assert submit.startswith("Submit. <code>launcher.sh</code> ")
            assert submit.endswith(_PASSTHROUGH + f"<pre>{RUN_HPC}</pre>")
            assert RUN_HPC == "sbatch launcher.sh"
            assert watch == "Watch it; <code>sacct -j &lt;jobid&gt;</code> once it has ended.<pre>squeue -u $USER</pre>"
            # one spelling, said once: this step (the directory box names launcher.sh and no more)
            assert html.count(f"<pre>{RUN_HPC}</pre>") == 1 and html.count(RUN_HPC) == 1
            assert "apptainer shell" not in html

    def test_the_first_step_says_every_path_is_a_cluster_path_and_where_the_launcher_keeps_nextflows_files(self):
        cd = _steps(_section(_page(_cluster()), "run-hpc"))[0]
        assert cd.startswith("Change into the run directory on the cluster: the files above")
        assert ("every path in it and in <code>params.yaml</code> a cluster path. SLURM starts the manager job here; "
                "the launcher keeps Nextflow's own files under <code>.nextflow_home</code> inside it."
                "<pre>cd /path/in/your/project/rnaseq_counts</pre>") in cd

    def test_the_steps_are_the_whole_section_and_neither_run_section_repeats_the_directory(self):
        html = _page(_cluster())
        for sid in ("run-hpc", "run-local"):
            sec = _section(html, sid)
            assert sec.endswith("</ol></div></section>")
            assert "Results land in" not in sec and "What ran" not in sec and "runs/&lt;timestamp&gt;" not in sec


# ── stages ─────────────────────────────────────────────────────────────────────


class TestStages:
    def test_one_row_per_stage_in_execution_order_with_the_tool_and_the_command_main_nf_runs(self):
        rec, html = _record(), _page()
        sec = _section(html, "stages")
        assert ("<tr><th>Stage</th><th>Tool</th><th>Command, as main.nf runs it</th><th>Cluster request</th>"
                "<th>In the proof run</th></tr>") in sec
        assert sec.count("<tr><td><code>") == len(rec.stages) == 3
        names = ("HISAT2", "SAMTOOLS", "HTSEQ_COUNT")
        assert [sec.index(f"<tr><td><code>{s}</code></td>") for s in names] == sorted(
            sec.index(f"<tr><td><code>{s}</code></td>") for s in names)
        for st in rec.stages:
            bound = "\n".join(bound_commands(rec, st))
            assert f"<tr><td><code>{st.name}</code></td><td>{st.tool}</td><td><pre>{_e(bound)}</pre></td>" in sec
        assert ("<pre>hisat2 -p 4 -x ${file(params.hisat2_index).name} -U ${reads} | samtools sort -o "
                "aligned.bam</pre>") in sec
        assert "<pre>samtools index aligned.bam</pre>" in sec
        assert "<pre>htseq-count -s ${params.stranded} -f bam aligned.bam ${gtf} &gt; ${meta.sample}.counts.tsv</pre>" in sec
        # never the record's command nor the description's run line, placeholders intact
        written = [st["run"] for st in rec.description["stages"].values()]
        held = [c for st in rec.stages for c in st.commands]
        assert len([c for c in written + held if "{" in c]) == 5    # `samtools index aligned.bam` holds none
        for c in (c for c in written + held if "{" in c):
            assert _e(c) not in sec, c
        assert "How-to command" not in sec and "<td>1</td>" not in sec

    def test_a_command_the_generator_cannot_bind_is_a_warning_in_the_cell_not_a_paraphrase(self):
        rec = _with_stage(_record(), "SAMTOOLS", commands=["tool {UNDECLARED} > x"])
        row = _stage_row(_page(rec), "SAMTOOLS")
        assert ('<td><span class="warn">cannot be bound: stage SAMTOOLS: placeholder {UNDECLARED} is not a '
                "parameter of the record</span></td>") in row
        assert "<pre>" not in row

    def test_with_one_image_the_note_names_it_once_and_there_is_no_image_column(self):
        sec = _section(_page(), "stages")
        assert (f'<p class="note">Every stage runs inside <code>bioinf_rnaseq_cli:latest</code> '
                f'<span class="muted" title="{DIGEST}">aaaa1111aaaa</span>.</p><div class="tbl-wrap">') in sec
        assert "<th>Image</th>" not in sec and sec.count("bioinf_rnaseq_cli:latest") == 1

    def test_with_several_images_the_image_column_returns_between_command_and_request(self):
        html = _page(_two_images())
        sec = _section(html, "stages")
        assert ("<tr><th>Stage</th><th>Tool</th><th>Command, as main.nf runs it</th><th>Image</th><th>Cluster request</th>"
                "<th>In the proof run</th></tr>") in sec
        assert "Every stage runs inside" not in sec
        assert (f'</pre></td><td><code>bioinf_rnaseq_cli:latest</code> <span class="muted" title="{DIGEST}">'
                'aaaa1111aaaa</span></td><td><span class="warn">unsized</span>') in _stage_row(html, "HISAT2")
        assert (f'</pre></td><td><code>other_img:2</code> <span class="muted" title="{DIGEST_2}">cccccccccccc'
                '</span></td><td><span class="warn">unsized</span>') in _stage_row(html, "HTSEQ_COUNT")

    def test_an_unrecorded_image_is_stated_not_blank(self):
        assert ('<p class="note">Every stage runs inside <span class="muted">unrecorded</span>.</p>'
                in _section(_page(_wide_record(n_stages=2)), "stages"))
        html = _page(_with_stage(_two_images(), "HTSEQ_COUNT", image=None, image_digest=None))
        assert '</pre></td><td><span class="muted">unrecorded</span></td>' in _stage_row(html, "HTSEQ_COUNT")
        html = _page(_with_stage(_two_images(), "HTSEQ_COUNT", image=None))
        assert (f'</pre></td><td><span class="muted">tag unrecorded</span> <span class="muted" title="{DIGEST_2}">'
                "cccccccccccc</span></td>") in _stage_row(html, "HTSEQ_COUNT")

    def test_a_default_request_is_unsized_and_names_the_default_it_will_run_with(self):
        row = _stage_row(_page(), "HISAT2")
        assert '<span class="warn">unsized</span>' in row
        assert "(DEFAULT 4:00:00 · 8G · 1 cpu)" in row
        assert "cpus 8" not in row

    def test_a_caller_request_replaces_unsized_on_that_stage_only(self):
        html = _page(_record(sized=SIZED))
        assert "cpus 8 · mem 32G · time 4:00:00 · gpus 0" in _stage_row(html, "HISAT2")
        assert "unsized" not in _stage_row(html, "HISAT2")
        assert "unsized" in _stage_row(html, "SAMTOOLS")

    def test_a_partial_caller_request_states_what_was_not_requested(self):
        html = _page(_record(sized={"hisat2": {"cpus": 4}}))
        assert "cpus 4 · mem not requested · time not requested · gpus 0" in _stage_row(html, "HISAT2")

    def test_the_cpus_placeholder_is_task_cpus_and_a_sized_request_says_it_is_the_commands_thread_count(self):
        row = _stage_row(_page(_threads()), "HISAT2")
        assert ("<pre>hisat2 -p ${task.cpus} -x ${file(params.hisat2_index).name} -U ${reads} | samtools sort -o "
                "aligned.bam</pre>") in row
        # unsized, the stage runs on the default request and the cell says so
        assert '<td><span class="warn">unsized</span> <span class="muted">(DEFAULT 4:00:00 · 8G · 1 cpu)</span></td>' in row
        assert "unsized" in _stage_row(_page(_threads()), "SAMTOOLS")
        sized = _page(_threads(sized=SIZED))
        assert "<td>cpus 8 (the command&#x27;s thread count) · mem 32G · time 4:00:00 · gpus 0</td>" in _stage_row(sized, "HISAT2")
        assert "thread count" not in _stage_row(_page(_record(sized=SIZED)), "HISAT2")   # a literal `-p 4` is not one

    def test_the_proof_run_column_shows_each_tasks_time_and_peak_memory_or_says_no_task_is_on_record(self):
        html = _page(_proven(_record()))
        assert _stage_row(html, "HISAT2").endswith("<td>1m 2s · 1.5 GB; 1m 2s · 1.5 GB; 1m 2s · 1.5 GB</td>")
        assert _stage_row(html, "HTSEQ_COUNT").endswith("<td>3m 2s · 3.5 GB; 3m 2s · 3.5 GB; 3m 2s · 3.5 GB</td>")
        cohort = _page(_proven(_de()))
        assert _stage_row(cohort, "DESEQ2").endswith("<td>5m 2s · 5.5 GB</td>")            # one task, over the cohort
        five = _page(_proven(rnaseq_record(["S1", "S2", "S3", "S4", "S5", "S6"], name="six")))
        assert _stage_row(five, "SAMTOOLS").endswith(
            "<td>2m 2s · 2.5 GB; 2m 2s · 2.5 GB; 2m 2s · 2.5 GB; 2m 2s · 2.5 GB · and 2 more</td>")
        assert _stage_row(_page(), "HISAT2").endswith('<td><span class="muted">no task on record</span></td>')
        assert ('<p class="note">The last column is each task\'s time and peak memory in the proof run: this '
                "machine, the example rows, and under emulation when the image is built for another architecture. "
                "It is not a basis for sizing a cluster request on real data.</p>") in _section(html, "stages")

    def test_there_are_no_per_stage_cards_or_sub_tables(self):
        html = _page()
        assert 'class="run-card"' not in html and 'id="stage-HISAT2"' not in html
        assert "<h3" not in _section(html, "stages")
        assert _section(html, "stages").count("<table>") == 1

    def test_a_record_with_no_stages_says_so(self):
        rec = _wide_record(n_stages=2).model_copy(update={"stages": []})
        assert '<p class="empty">the record holds no stages</p>' in _section(_page(rec), "stages")


# ── the proof run and the description ──────────────────────────────────────────


class TestTheProofAndTheDescription:
    def test_a_passed_proof_lists_every_published_result_with_its_size_and_sha256_and_others_list_none(self):
        rec = _proven(_record())
        sec = _section(_page(rec), "proof")
        assert ('<h2>Proven <span class="note">this pipeline, run once over its example rows</span></h2>') in sec
        assert (f'<p><span class="pill ok">✓ ran over the 3 example rows</span> on {_created_line(rec.created_at)}: '
                "9 of 9 task(s) completed, in 93 s, with the files in this directory as written") in sec
        assert ('<p class="note">What the run published, as it was then. Run the same rows again and '
                "<code>sha256sum</code> says whether a result is byte-for-byte the same; many tools write a date or "
                "an unordered table, so a difference is a question, not a verdict.</p>") in sec
        assert "<tr><th>published result</th><th>from</th><th>size</th><th>sha256</th></tr>" in sec
        rows = re.findall(r"<tr><td><code>(results/[^<]*)</code></td><td><code>(\w+)</code> · (\w+)</td>"
                          r"<td>([^<]*)</td><td><span title=\"(\w+)\">(\w+)…</span></td></tr>", sec)
        assert [(p, st, o) for p, st, o, *_ in rows] == [
            ("results/SRR1039508/aligned.bam", "HISAT2", "bam"), ("results/SRR1039509/aligned.bam", "HISAT2", "bam"),
            ("results/SRR1039512/aligned.bam", "HISAT2", "bam"),
            ("results/SRR1039508/SRR1039508.counts.tsv", "HTSEQ_COUNT", "counts"),
            ("results/SRR1039509/SRR1039509.counts.tsv", "HTSEQ_COUNT", "counts"),
            ("results/SRR1039512/SRR1039512.counts.tsv", "HTSEQ_COUNT", "counts")]
        for (path, _, _, size, full, short), r in zip(rows, rec.proof.results):
            assert size == f"{r.size_bytes / 1024:.1f} kB" and full == r.sha256 and short == r.sha256[:16], path
        unhashed = rec.model_copy(update={"proof": rec.proof.model_copy(update={"results": [
            rec.proof.results[0].model_copy(update={"sha256": None, "size_bytes": 512})]})})
        assert ('<td>512 B</td><td><span class="muted">a directory, or above the hash cap</span></td>'
                in _section(_page(unhashed), "proof"))
        failed = _section(_page(_proven(_record(), "failed")), "proof")
        assert '<span class="pill bad">✗ failed</span>' in failed and "0 of 9 task(s) completed" in failed
        assert "published result" not in failed and "What the run published" not in failed
        assert _section(_page(), "proof") == (
            '<section class="bx" id="proof"><h2>Proven</h2><div class="bx-body"><span class="pill na">no proof on '
            "this page</span> it was written before the pipeline's proof run and does not say how that run ended; the "
            "directory a build keeps carries the run here</div></section>")

    def test_the_description_section_shows_the_description_as_written_after_the_stages(self):
        rec = _record()
        sec = _section(_page(rec), "description")
        assert sec.startswith(
            '<section class="bx" id="description"><h2>The description <span class="note">the pipeline as it was '
            'written</span></h2><div class="bx-body"><p class="note">Everything above was generated from this text '
            "and nothing else. To change the pipeline itself (a stage, a command, what is published), change the "
            "description and build again; to run it on other data, edit <code>samples.csv</code> and "
            "<code>params.yaml</code>.</p><pre>")
        assert sec.count("<pre>") == 1 and sec.endswith("</pre></div></section>")
        text = sec[sec.index("<pre>") + len("<pre>"): sec.index("</pre>")]
        written = rnaseq_description(name="rnaseq_counts")
        shown = unescape(text)
        assert yaml.safe_load(shown) == written == rec.description            # every field, nothing added
        assert re.findall(r"^([a-z_]+):", shown, re.M) == [
            "name", "about", "samples", "params", "stages", "results"]       # in the order it was written
        assert _e("run: htseq-count -s {stranded} -f bam {hisat2.bam} {gtf} > {sample}.counts.tsv") in text
        cohort = unescape(_section(_page(_de()), "description"))
        assert "    per: cohort\n" in cohort and "deseq2_script:\n    script:\n      name: deseq2.R\n" in cohort


# ── the page as a whole ────────────────────────────────────────────────────────


_VOID = {"meta", "br", "path", "rect", "hr", "img", "input", "link"}


class _Balance(HTMLParser):
    """A stack of open tags; every end tag must close the tag on top."""

    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"</{tag}> closes <{self.stack[-1] if self.stack else 'nothing'}> at {self.getpos()}")
            while self.stack and self.stack[-1] != tag:
                self.stack.pop()
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()


def _proven_de() -> pr.PipelineRecord:
    """The cohort description's record with a passed proof: both of the proof section's
    tables, and a task per cohort stage."""
    return _proven(_de())


_RECORDS = {"three_rows": _record, "one_row": _one_row, "wide": _wide_record, "cluster": _cluster,
            "two_images": _two_images, "local": _local, "local_no_nextflow": _local_no_nextflow,
            "cohort": _cohort, "threads": _threads, "de": _de, "proven_de": _proven_de}


class TestPageShape:
    def test_the_footer_sentence_is_verbatim(self):
        assert FOOTER == ("This page shows a pipeline generated from a written description and run once over its "
                          "example rows; it proves the generation is mechanical and that the run completed, never "
                          "that the analysis is biologically right.")
        for make in _RECORDS.values():
            assert f'<p class="gen">{FOOTER}</p>' in _page(make())

    @pytest.mark.parametrize("which", sorted(_RECORDS))
    def test_every_tag_the_page_opens_is_closed_in_order(self, which):
        html = _page(_RECORDS[which]())
        b = _Balance()
        b.feed(html)
        b.close()
        assert not b.errors, b.errors[:5]
        assert not b.stack, b.stack
        for tag in ("table", "svg", "section", "div", "g", "pre", "tr", "td", "ol", "ul", "li", "script"):
            assert html.count(f"<{tag}") == html.count(f"</{tag}>"), tag

    @pytest.mark.parametrize("which", sorted(_RECORDS))
    def test_the_sections_are_exactly_these_in_this_order_then_the_footer(self, which):
        html = _page(_RECORDS[which]())
        assert re.findall(r'<section class="bx" id="([^"]+)"', html) == SECTION_IDS
        assert html.index('id="stages"') < html.index('id="description"') < html.index(f'<p class="gen">{FOOTER}')
        assert html.count("<svg") == 1 and html.index('id="picture"') < html.index('id="directory"')
        assert html.index('id="directory"') < html.index('id="samplesheet"') < html.index('id="run-local"')

    @pytest.mark.parametrize("which", sorted(_RECORDS))
    def test_the_page_speaks_the_files_vocabulary_and_never_the_records_placeholders(self, which):
        """Nothing a reader sees or hovers is a `{PLACEHOLDER}`; in the raw bytes one
        survives only inside the picture's machine keys (data-id and friends), which
        address a node for the hover JS and are never rendered."""
        html = _page(_RECORDS[which]())
        spoken = _spoken(html)
        assert not _PLACEHOLDER_RE.search(spoken), _PLACEHOLDER_RE.findall(spoken)
        for ph in PLACEHOLDERS:
            assert ph not in spoken, ph
        assert not _PLACEHOLDER_RE.search(_MACHINE_KEY_RE.sub("", html)), _PLACEHOLDER_RE.findall(
            _MACHINE_KEY_RE.sub("", html))

    def test_the_fixture_page_says_params_gtf_the_reads_column_and_sample_counts_tsv(self):
        spoken = _spoken(_page())
        for word in ("params.gtf", "params.stranded", "params.hisat2_index", "reads", "<sample>.counts.tsv",
                     "results/<sample>/", "${params.stranded}", "${gtf}", "${reads}", "${meta.sample}.counts.tsv",
                     "outdir:", "runs/<timestamp>/", "params.json"):
            assert word in spoken, word
        for ph in ("HISAT2_INDEX", "STRANDED", "GTF", "READS", "OUTPUT_DIR"):
            assert ph not in spoken, ph
        assert "SAMPLE" not in spoken.replace("SAMPLES", "")

    def test_the_removed_items_are_gone(self):
        html = _page(_cluster())
        for sid in ("files", "params", "stages-cards", "defaults", "provenance", "howto", "notes", "by-hand", "commands"):
            assert f'id="{sid}"' not in html
        for gone in ("Bytes", "sha256sum -c", "run_all.sh", "run_local.sh", "nextflow_local.sh",
                     "--stages", "every derivation the caller did not dictate", "Inputs</h3>", "Outputs</h3>",
                     "A. One sample by hand", "B. Every sample", "B. The one row", "commands.sh", "docker run",
                     "apptainer shell", "Enter the image", "Nothing to enter", "Output slots", "How-to command",
                     "<td>shared</td>", "params only", "implicit row", "{OUTPUT_DIR}",
                     '<p class="note"><code>params.yaml</code> also names', "one row per sample, columns:",
                     "must be on your PATH", "carries no shared parameters", "Copy the whole directory next to the data",
                     "Hover a box to trace what it feeds", 'id="pipeline-files"', "what you copy and edit → the engine",
                     "Copy this directory next to your data", "Copy this directory into your project directory",
                     "How the files fit together", "Our conventions", "Parameters and samples", "Decided by",
                     "What it holds", "How it is used", "Results land in", "What ran:", "MANIFEST",
                     "Make a directory for the run", "<h3", "<dl"):
            assert gone not in html, gone

    def test_the_same_record_renders_the_same_bytes(self):
        for make in _RECORDS.values():
            rec = make()
            assert render_pipeline_page(rec) == render_pipeline_page(rec)

    def test_the_page_renders_from_a_record_that_round_tripped_through_yaml(self, tmp_path):
        for n, rec in enumerate((_cluster(), _local_no_nextflow(), _proven_de())):
            path = tmp_path / str(n) / pr.RECORD_FILENAME
            path.parent.mkdir()
            path.write_text(pr.record_yaml(rec))
            back = pr.load_pipeline_record(path)
            assert render_pipeline_page(back) == render_pipeline_page(rec)

    def test_a_hostile_value_is_escaped_everywhere_including_inside_both_svgs_and_the_command_cell(self):
        rec = _record()
        params = [p.model_copy(update={"description": "<script>alert(1)</script>"}) if p.name == "GTF" else p
                  for p in rec.params]
        rows = [{**rec.samplesheet.rows[0], "sample": "<script>x</script>"}] + rec.samplesheet.rows[1:]
        sheet = rec.samplesheet.model_copy(update={"rows": rows})
        stages = []
        for s in rec.stages:
            if s.name == "SAMTOOLS":
                s = s.model_copy(update={"tool": 'x"><script>y</script>'})
            if s.name == "HISAT2":
                s = s.model_copy(update={"sif_path": "/sif/<script>s.sif", "commands": [
                    "hisat2 -x {HISAT2_INDEX} -U {READS} <script>q</script> > aligned.bam"]})
            stages.append(s)
        html = _page(rec.model_copy(update={
            "name": "<script>z</script>", "params": params, "samplesheet": sheet, "stages": stages,
            "compute_env": "<script>e</script>", "modules": ["<script>m</script>"],
            "description": {**rec.description, "about": "<script>b</script>"},
            "local_runtime": pr.LocalRuntime(activate="/ck/<script>a</script>/activate.sh", nextflow=None),
            "defaults": [pr.PipelineDefault(key="<script>k</script>", value="<script>d</script> `x<y`", source="caller")]}))
        for raw in ("<script>alert(1)</script>", "<script>x</script>", "<script>y</script>", "<script>z</script>",
                    "<script>q</script>", "<script>s.sif", "<script>e</script>", "<script>m</script>",
                    "<script>a</script>", "<script>b</script>", "<script>k</script>", "<script>d</script>", "x<y"):
            assert raw not in html, raw
        assert "shown at the foot of this page — &lt;script&gt;b&lt;/script&gt;</td>" in _banner(html)
        assert "about: &lt;script&gt;b&lt;/script&gt;\n" in _section(html, "description")
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in _svg(html)                    # the param's tooltip
        assert _section(html, "samplesheet").count("&lt;script&gt;x&lt;/script&gt;") == 1  # the example row
        assert "&lt;script&gt;y" in _svg(html) and "&lt;script&gt;y" in _section(html, "stages")
        assert "<pre>cd /path/to/&lt;script&gt;z&lt;/script&gt;</pre>" in html
        assert "<pre>cd /path/in/your/project/&lt;script&gt;z&lt;/script&gt;</pre>" in html
        assert "&lt;script&gt;q&lt;/script&gt; &gt; aligned.bam</pre>" in _section(html, "stages")
        hpc = _section(html, "run-hpc")
        assert "<code>/sif/&lt;script&gt;s.sif</code>" in hpc
        assert "ship it to <b>&lt;script&gt;e&lt;/script&gt;</b>" in hpc and "<script>" not in hpc
        assert "loads <code>&lt;script&gt;m&lt;/script&gt;</code> and runs" in hpc
        assert "<b>&lt;script&gt;e&lt;/script&gt;</b> — module load <code>&lt;script&gt;m&lt;/script&gt;</code>" in _banner(html)
        local = _section(html, "run-local")
        assert "<pre>source /ck/&lt;script&gt;a&lt;/script&gt;/activate.sh</pre>" in local
        assert "<code>/sif/&lt;script&gt;s.sif</code>.</p>" in hpc and (
            "Whether it is staged there is not recorded here; if it is not on the cluster yet, ask the agent") in hpc
        assert "<script>" not in _section(html, "directory") and "script&gt;" not in _section(html, "directory")
        assert "script&gt;k" not in html and "script&gt;d" not in html     # the defaults table is gone, not escaped
        assert html.count("<script>") == _page().count("<script>")          # the shell's and the hover JS only

    def test_a_record_with_no_outputs_still_renders(self):
        html = _page(_no_outputs())
        assert _svg(html).count("(nothing published)") == 1                 # the picture says so, once
        assert "results/" not in _section(html, "directory")                 # and the directory lists no results entry
        assert re.findall(r'<section class="bx" id="([^"]+)"', html) == SECTION_IDS
