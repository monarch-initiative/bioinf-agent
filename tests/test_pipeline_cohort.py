"""Cohort stages: stages written `per: cohort` in a description, which run ONCE over every
sample, after the per-sample stages they collect from.

Pinned here, through the public functions on the fixture descriptions (`de_description`:
the align + count chain per sample, then `merge_counts` and `deseq2` over the cohort):
a cohort stage that names a per-sample output (`{htseq_count.counts}`) receives every
sample's copy in one staged directory (`HTSEQ_COUNT_COUNTS`), wired to the stage that
writes it, and the description is refused when the collected file is not named after the
sample, is not one file, or its directory's name is taken; `{samplesheet}` is the
pipeline's own samples.csv, and the value columns no command names are read through it;
a script is carried verbatim into `bin/` and its param points there. The Nextflow files
put the fan-in as `.collect()` with every row's copy staged into one directory, give a
cohort process no meta and a flat publish, and still pass the directory writer's lint;
the page draws the fan-in dashed and says which stages run once; the MCP primitive
builds the whole description and answers a description it cannot build with every
problem. The last class previews the built directory under the real nextflow binary.
"""
from __future__ import annotations

import hashlib
import json
import re
import stat
from html.parser import HTMLParser
from pathlib import Path

import pytest
from pipeline_fixtures import (DESEQ2_TEXT, DESIGN, DIGEST, DIGEST_DE, ENV_NAME, MERGE_TEXT, REQUEST_KEY,
                               REQUEST_KEY_DE, de_description, de_record, description_on_disk, frozen_envs,
                               problems_of, record_of, rnaseq_description)

from agent.skills import pipeline_record as pr
from agent.skills.pipeline_page_html import directory_tree, picture_layout, render_pipeline_page
from agent.skills.pipeline_render import PipelineRenderError, parse_manifest, render_pipeline_dir, render_pipeline_files
from agent.skills.pipeline_render_nextflow import bound_commands, render_nextflow
from _nextflow import needs_nextflow, run_nextflow as _nextflow


@pytest.fixture(autouse=True)
def _proof_is_faked(monkeypatch):
    """A build ends with a proof run (docker + nextflow); these tests pin the record and
    the generated files, so the proof is stood in for."""
    from pipeline_fixtures import fake_proof
    fake_proof(monkeypatch)


SAMPLES = list(DESIGN)
_PLACEHOLDER_RE = re.compile(r"\{[A-Z][A-Z0-9_]*\}")


# ── the record ────────────────────────────────────────────────────────────────


class TestRecord:
    def test_the_cohort_stages_follow_the_per_sample_ones_and_run_over_the_cohort(self):
        rec = de_record()
        assert [(s.name, s.index, s.scope) for s in rec.stages] == [
            ("HISAT2", 0, "per_sample"), ("SAMTOOLS", 1, "per_sample"), ("HTSEQ_COUNT", 2, "per_sample"),
            ("MERGE_COUNTS", 3, "cohort"), ("DESEQ2", 4, "cohort")]
        # the stage is named by its author; the tool says what runs it, and which script
        assert rec.stage("MERGE_COUNTS").tool == "Rscript merge_counts.R"
        assert rec.stage("DESEQ2").tool == "Rscript deseq2.R"
        assert rec.stage("MERGE_COUNTS").image_digest == DIGEST_DE and rec.stage("HISAT2").image_digest == DIGEST
        assert rec.env_digests == sorted([DIGEST, DIGEST_DE])

    def test_the_fan_in_is_the_named_output_wired_to_the_per_sample_stage_that_writes_it(self):
        rec = de_record()
        merge = rec.stage("MERGE_COUNTS")
        collect = [i for i in merge.inputs if i.origin == "collect"]
        assert [(i.name, i.from_stage, i.artifact) for i in collect] == [
            ("HTSEQ_COUNT_COUNTS", "HTSEQ_COUNT", "{SAMPLE}.counts.tsv")]
        assert merge.commands == ["Rscript {MERGE_SCRIPT} {HTSEQ_COUNT_COUNTS} counts_matrix.tsv"]
        counts = next(o for o in rec.stage("HTSEQ_COUNT").outputs if o.artifact == "{SAMPLE}.counts.tsv")
        assert counts.consumed_by == ["MERGE_COUNTS"]
        assert "HTSEQ_COUNT_COUNTS" not in [p.name for p in rec.params]   # wiring, never a params.yaml key

    def test_a_cohort_artifact_flows_between_cohort_stages_by_name(self):
        rec = de_record()
        de = rec.stage("DESEQ2")
        assert [(i.name, i.origin, i.from_stage) for i in de.inputs if i.origin == "stage"] == [
            ("counts_matrix.tsv", "stage", "MERGE_COUNTS")]
        assert next(o for o in rec.stage("MERGE_COUNTS").outputs).consumed_by == ["DESEQ2"]
        assert [o.artifact for o in de.outputs] == ["deseq2_results.tsv", "normalized_counts.tsv", "ma_plot.png",
                                                    "pca.png", "deseq2_session.txt"]

    def test_the_samplesheet_placeholder_reads_the_design_columns_no_command_names(self):
        rec = de_record()
        assert [(c.name, c.read_by) for c in rec.samplesheet.columns] == [
            ("sample", []), ("reads", []), ("donor", ["DESEQ2"]), ("condition", ["DESEQ2"])]
        assert [(r["sample"], r["donor"], r["condition"]) for r in rec.samplesheet.rows] == [
            (s, d, c) for s, (d, c) in DESIGN.items()]
        sheet = rec.param("SAMPLESHEET")
        assert (sheet.kind, sheet.value_kind, sheet.default) == ("samplesheet", "path", None)
        assert [i.origin for i in rec.stage("DESEQ2").inputs if i.name == "SAMPLESHEET"] == ["samplesheet"]
        assert "column condition: no command names it; DESEQ2 read(s) it from the samplesheet" in rec.notes
        assert rec.param("DESIGN").kind == "shared" and rec.param("DESIGN").default == "condition"

    def test_scripts_are_carried_verbatim_and_their_params_point_into_bin(self):
        rec = de_record()
        assert [(sc.param, sc.name, sc.read_from, sc.content) for sc in rec.scripts] == [
            ("MERGE_SCRIPT", "merge_counts.R", None, MERGE_TEXT),
            ("DESEQ2_SCRIPT", "deseq2.R", None, DESEQ2_TEXT)]
        assert rec.scripts[0].sha256 == hashlib.sha256(MERGE_TEXT.encode()).hexdigest()
        p = rec.param("MERGE_SCRIPT")
        assert p.kind == "shared" and p.value_kind == "path"
        assert p.default == "bin/merge_counts.R"
        assert p.used_by == ["MERGE_COUNTS"]

    def test_the_defaults_say_a_cohort_stage_publishes_flat(self):
        rec = de_record()
        assert {d.key: d.value for d in rec.defaults}["publish"] == (
            "the description's results, into the row's directory (a cohort stage's flat under results/), "
            "by copy (publish_dir_mode)")

    def test_the_record_round_trips_through_yaml(self, tmp_path):
        rec = de_record()
        path = tmp_path / pr.RECORD_FILENAME
        path.write_text(pr.record_yaml(rec))
        assert pr.load_pipeline_record(path) == rec

    def test_a_one_sample_description_has_cohort_stages_too(self):
        rec = de_record(SAMPLES[:1])
        assert len(rec.samplesheet.rows) == 1 and rec.samplesheet.rows[0]["condition"] == "untrt"
        assert [s.scope for s in rec.stages] == ["per_sample"] * 3 + ["cohort"] * 2

    def test_a_stage_naming_no_per_sample_value_still_runs_per_sample(self):
        """`per` defaults to sample: a stage runs once per row unless it says otherwise."""
        desc = rnaseq_description()
        desc["stages"]["multiqc"] = {"env": ENV_NAME, "run": "multiqc .", "out": {"report": "multiqc_report.html"}}
        desc["results"].append("multiqc.report")
        assert [s.scope for s in record_of(desc).stages] == ["per_sample"] * 4


class TestRefusals:
    def test_a_collect_naming_an_output_the_stage_lacks_lists_its_outputs(self):
        desc = de_description()
        desc["stages"]["merge_counts"]["run"] = "Rscript {merge_script} {htseq_count.table} counts_matrix.tsv"
        assert "stage merge_counts: stage htseq_count has no output 'table'; it writes ['counts']" in problems_of(desc)

    def test_a_collect_of_a_file_not_named_after_the_sample_is_refused(self):
        desc = de_description()
        desc["stages"]["merge_counts"]["run"] = "Rscript {merge_script} {hisat2.bam} counts_matrix.tsv"
        assert ("stage merge_counts: {hisat2.bam} is 'aligned.bam' for every sample, so the collected copies would "
                "overwrite each other; put {sample} in that file's name in stage hisat2") in problems_of(desc)

    def test_a_staged_directory_whose_name_a_param_holds_is_refused(self):
        """The collected directory is named `<stage>_<output>`; a param of that name would
        be a second thing under one name."""
        desc = de_description()
        desc["params"]["htseq_count_counts"] = {"value": "x"}
        desc["stages"]["deseq2"]["run"] += " {htseq_count_counts}"
        assert ("stage merge_counts: {htseq_count.counts} is staged as the directory htseq_count_counts, and a "
                "column or param has that name; rename one") in problems_of(desc)

    def test_a_cohort_stage_naming_a_column_is_refused_naming_the_samplesheet(self):
        desc = de_description()
        desc["stages"]["deseq2"]["run"] += " {donor}"
        assert ("stage deseq2: {donor} is per sample, but a cohort stage runs once; it reads {samplesheet} or "
                "another stage's output") in problems_of(desc)

    def test_a_script_named_by_path_whose_text_was_not_read_is_refused(self):
        with pytest.raises(pr.PipelineRefusal) as e:
            de_record(scripts_by_path=True, scripts={"merge_script": MERGE_TEXT})
        assert e.value.code == "pipeline.script_unread"
        assert e.value.error == "param deseq2_script: the text of /data/de/scripts/deseq2.R was not read"


# ── the Nextflow files ────────────────────────────────────────────────────────


class TestNextflow:
    def test_the_file_set_gains_one_bin_file_per_script_verbatim(self):
        files = render_nextflow(de_record())
        assert set(files) == {"main.nf", "nextflow.config", "params.yaml", "samples.csv", "launcher.sh",
                              "bin/merge_counts.R", "bin/deseq2.R"}
        assert files["bin/merge_counts.R"] == MERGE_TEXT and files["bin/deseq2.R"] == DESEQ2_TEXT

    def test_a_cohort_process_collects_its_fan_in_into_one_directory_has_no_meta_and_publishes_flat(self):
        main = render_nextflow(de_record())["main.nf"]
        i = main.index("process MERGE_COUNTS {")
        block = main[main.rindex("// stage 4 of 5", 0, i): main.index("}\n", i) + 2]
        assert ("// A cohort stage: runs ONCE, over every row, after HTSEQ_COUNT has finished for every sample; "
                "not at all when a sample failed on the way (every_row).\n") in block
        # a cohort stage fed by another cohort stage gathers nothing itself
        assert "// A cohort stage: runs ONCE, over every row.\nprocess DESEQ2 {" in main
        assert "tag {" not in block
        assert '    publishDir { "${params.outdir}" }, mode: params.publish_dir_mode, overwrite: true\n' in block
        assert ("    path 'htseq_count_counts/*' // every row's <sample>.counts.tsv, from HTSEQ_COUNT, "
                "in one directory\n") in block
        assert ("    path merge_script\n"
                "    val content_checksum        // what merge_script holds: -resume runs this stage again after an edit\n"
                "\n    output:\n") in block
        assert "    path('counts_matrix.tsv'), emit: counts_matrix_tsv\n" in block
        assert "    Rscript ${merge_script} htseq_count_counts counts_matrix.tsv\n" in block
        assert "val(meta)" not in block

    def test_the_second_cohort_process_takes_the_first_ones_artifact_the_sheet_and_its_script(self):
        main = render_nextflow(de_record())["main.nf"]
        i = main.index("process DESEQ2 {")
        block = main[i: main.index("}\n", i) + 2]
        assert ("    input:\n    path 'counts_matrix.tsv'\n    path samplesheet"
                "            // the samplesheet itself, as this run read it\n    path deseq2_script\n"
                "    val content_checksum        // what samplesheet and deseq2_script hold: -resume runs this stage "
                "again after an edit\n\n    output:\n") in block
        assert "    Rscript ${deseq2_script} counts_matrix.tsv ${samplesheet} --design ${params.design} .\n" in block
        assert "    path('pca.png'), emit: pca_png\n" in block

    def test_the_workflow_block_wires_collect_the_sheet_and_the_scripts(self):
        main = render_nextflow(de_record())["main.nf"]
        assert ("    MERGE_COUNTS(every_row(HTSEQ_COUNT.out.counts_tsv), file(params.merge_script), "
                "checksum_of([params.merge_script]))"
                "   // runs once, after every row's <sample>.counts.tsv from HTSEQ_COUNT\n") in main
        assert ".collect()" not in main, "a plain collect would hand a cohort stage the samples that got through"

    def test_a_cohort_stage_takes_every_rows_files_or_none(self):
        """A failed task is set aside and the other samples run on: the helper a cohort stage
        gathers through hands it every row's files, counted against the samplesheet as `rows`
        reads it, or nothing."""
        main = render_nextflow(de_record())["main.nf"]
        assert ("def every_row(files) {\n"
                "    def n_rows = file(params.samplesheet, checkIfExists: true).splitCsv(header: true).size()\n"
                "    files.map { meta, f -> f }.collect(flat: false).filter { it.size() == n_rows }.map { it.flatten() }\n"
                "}\n") in main
        assert main.count("every_row(") == 3, "the comment that says what it is, the helper, and MERGE_COUNTS' one use of it"
        assert main.index("def every_row(") < main.index("\nprocess ") and "        .splitCsv(header: true)\n" in main
        assert ("    DESEQ2(MERGE_COUNTS.out.counts_matrix_tsv, file(params.samplesheet, checkIfExists: true), "
                "file(params.deseq2_script), checksum_of([params.samplesheet, params.deseq2_script]))\n") in main
        # donor and condition reach DESeq2 through the sheet file; no command binds them
        assert ".map { r -> tuple([sample: r.sample], " in main and "r.condition" not in main
        assert "3 per-sample stage(s) run once per samples.csv row and 2 cohort stage(s) run once over every row" in main

    def test_a_stage_takes_a_checksum_of_the_sheet_and_scripts_it_reads_and_no_other_stage_does(self):
        """Nextflow knows a file input by path and size (the slurm profile leaves the date
        out): the files a person edits in place reach the stages that read them by what
        they hold too. A stage that reads neither takes no such input; a data file is
        never read to be compared."""
        files = render_nextflow(de_record())
        main = files["main.nf"]
        assert main.count("def checksum_of(List files) {\n"
                          "    files.collect { f -> file(f, checkIfExists: true).bytes.sha256() }.join(' ')\n}\n") == 1
        assert main.index("def checksum_of(") < main.index("process HISAT2 {")
        takes = [name for name in ("HISAT2", "SAMTOOLS", "HTSEQ_COUNT", "MERGE_COUNTS", "DESEQ2")
                 if "val content_checksum" in main[main.index(f"process {name} {{"):].split("\n}\n", 1)[0]]
        assert takes == ["MERGE_COUNTS", "DESEQ2"]
        assert main.count("checksum_of([") == 2 and "params.gtf]" not in main and "params.hisat2_index]" not in main
        assert ("            // The samplesheet and the scripts are known by what they hold (main.nf, checksum_of).\n"
                "            cache = 'lenient'\n") in files["nextflow.config"]

    def test_params_yaml_and_main_nf_carry_the_cohort_params_and_point_at_bin(self):
        files = render_nextflow(de_record())
        assert "merge_script: bin/merge_counts.R\n" in files["params.yaml"]
        assert "deseq2_script: bin/deseq2.R\n" in files["params.yaml"]
        assert "design: condition\n" in files["params.yaml"]
        assert "# The samplesheet: one row per sample, columns sample, reads, donor, condition.\n" in files["params.yaml"]
        assert "params.merge_script = 'bin/merge_counts.R'\n" in files["main.nf"]
        assert ("// merge_script — a path; a script, bin/merge_counts.R beside this file — edit it there; "
                "used by MERGE_COUNTS.\n"
                "// The default is the script the pipeline was proven with, copied beside this file.\n") in files["main.nf"]
        assert "a cohort stage publishes flat into it." in files["main.nf"]
        assert files["params.yaml"].count("\nsamplesheet: ") == 1       # the placeholder is never its own key
        assert "htseq_count_counts" not in files["params.yaml"]

    def test_the_config_names_each_stages_image_and_the_guard_names_every_stage(self):
        files = render_nextflow(de_record())
        for st, img in (("HISAT2", DIGEST), ("MERGE_COUNTS", DIGEST_DE), ("DESEQ2", DIGEST_DE)):
            assert f"withName: '{st}' {{\n                container = '{img}'" in files["nextflow.config"]
        assert "['HISAT2', 'SAMTOOLS', 'HTSEQ_COUNT', 'MERGE_COUNTS', 'DESEQ2'].every" in files["main.nf"]

    def test_the_samplesheet_is_the_records_rendering_with_the_design_columns(self):
        csv = render_nextflow(de_record())["samples.csv"]
        assert csv.splitlines()[0] == "sample,reads,donor,condition"
        assert csv.splitlines()[2] == "SRR1039509,/data/reads/SRR1039509_10K_R1.fastq.gz,N61311,dex"

    def test_no_placeholder_survives_in_any_generated_file(self):
        for name, text in render_nextflow(de_record()).items():
            assert not _PLACEHOLDER_RE.search(text), (name, _PLACEHOLDER_RE.findall(text))

    def test_bound_commands_are_the_cohort_script_lines(self):
        rec = de_record()
        assert bound_commands(rec, rec.stage("MERGE_COUNTS")) == [
            "Rscript ${merge_script} htseq_count_counts counts_matrix.tsv"]
        assert bound_commands(rec, rec.stage("DESEQ2")) == [
            "Rscript ${deseq2_script} counts_matrix.tsv ${samplesheet} --design ${params.design} ."]

    def test_a_script_whose_name_is_not_a_bare_filename_is_refused(self):
        rec = de_record()
        rec.scripts[0].name = "../x.R"
        with pytest.raises(ValueError) as e:
            render_nextflow(rec)
        assert "not a bare filename" in str(e.value)

    def test_the_cluster_files_name_each_images_sif(self):
        rec = de_record(sif_paths={REQUEST_KEY: "/c/rnaseq_cli_1.sif", REQUEST_KEY_DE: "/c/rnaseq_de_2.sif"},
                        compute_env="hpc", modules=["apptainer/1.5.0", "nextflow/25.04.7"])
        cfg = render_nextflow(rec, env={"name": "hpc", "type": "ssh", "host": "h", "user": "u",
                                        "apptainer_module": "apptainer/1.5.0",
                                        "nextflow_module": "nextflow/25.04.7"})["nextflow.config"]
        assert "withName: 'DESEQ2' {\n                // the .sif built from image " + DIGEST_DE in cfg
        assert "container = '/c/rnaseq_de_2.sif'" in cfg and "container = '/c/rnaseq_cli_1.sif'" in cfg


# ── the directory and its lint ────────────────────────────────────────────────


class TestDirectory:
    def test_the_lint_accepts_the_cohort_bindings_and_the_manifest_lists_bin(self):
        files = render_pipeline_files(de_record())
        assert {"bin/merge_counts.R", "bin/deseq2.R"} <= set(files)
        assert {"bin/merge_counts.R", "bin/deseq2.R"} <= set(parse_manifest(files[".pipeline/MANIFEST.sha256"]))

    def test_scripts_are_written_executable(self, tmp_path):
        out = render_pipeline_dir(de_record(), tmp_path / "p")
        assert "bin/merge_counts.R" in out["files"]
        mode = (tmp_path / "p" / "bin" / "merge_counts.R").stat().st_mode
        assert mode & stat.S_IXUSR and (tmp_path / "p" / "bin" / "deseq2.R").read_text() == DESEQ2_TEXT

    def test_a_cohort_command_edited_in_main_nf_is_refused_by_the_lint(self, monkeypatch):
        from agent.skills import pipeline_render as mod
        real = mod.render_nextflow

        def tampered(record, **kw):
            files = real(record, **kw)
            files["main.nf"] = files["main.nf"].replace("Rscript ${merge_script}", "Rscript --vanilla ${merge_script}")
            return files
        monkeypatch.setattr(mod, "render_nextflow", tampered)
        with pytest.raises(PipelineRenderError) as e:
            render_pipeline_files(de_record())
        assert e.value.code == "pipeline.render_drift" and "MERGE_COUNTS" in e.value.error


# ── the page ──────────────────────────────────────────────────────────────────


def _section(html: str, sid: str) -> str:
    start = html.index(f'<section class="bx" id="{sid}"')
    return html[start: html.index("</section>", start) + len("</section>")]


#: The SVG attributes that address a node or an edge for the hover JS — keyed by the
#: record's own names, never shown to a reader.
_MACHINE_KEY_RE = re.compile(r' data-(?:id|name|from|to|artifacts)="[^"]*"')


class _Spoken(HTMLParser):
    """Everything a reader can see or hover: text nodes and the human-facing attributes."""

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


class TestPage:
    def test_the_header_names_the_description_the_scripts_and_marks_the_cohort_stages(self):
        html = render_pipeline_page(de_record())
        head = html[html.index('<div class="head">'): html.index("</table></div>")]
        assert ('<td class="k">Built from</td><td>a written description, kept in <code>.pipeline/</code> and shown '
                'at the foot of this page — HISAT2 + htseq-count per sample, then DESeq2 over the cohort</td>') in head
        assert ("<code>bin/merge_counts.R</code>, <code>bin/deseq2.R</code> — the scripts the stages run, carried "
                "verbatim; edit them there") in head
        assert '<code>MERGE_COUNTS</code> <span class="muted">(cohort)</span>' in head
        assert "every stage runs inside it" not in head                 # two images

    def test_the_picture_draws_the_fan_in_dashed_and_labelled_every_samples_file(self):
        rec = de_record()
        layout = picture_layout(rec)
        collect = [e for e in layout.edges if e.kind == "collect"]
        assert [(e.src, e.dst, e.label) for e in collect] == [
            ("s:HTSEQ_COUNT", "s:MERGE_COUNTS", "every sample's <sample>.counts.tsv")]
        assert [e.label for e in layout.edges if e.kind == "stage" and e.dst == "s:DESEQ2"] == ["counts_matrix.tsv"]
        # SAMTOOLS and HTSEQ_COUNT both read HISAT2's BAM and nothing of each other's: one rank
        assert layout.rows == [["HISAT2"], ["SAMTOOLS", "HTSEQ_COUNT"], ["MERGE_COUNTS"], ["DESEQ2"]]
        svg = render_pipeline_page(rec)
        svg = svg[svg.index('<svg id="pipeline-picture"'): svg.index("</svg>")]
        assert 'class="edge collect" data-edge="collect" data-from="s:HTSEQ_COUNT" data-to="s:MERGE_COUNTS"' in svg
        assert 'class="node stage unsized cohort"' in svg
        assert "Rscript merge_counts.R · cohort" in svg

    def test_the_design_columns_are_wired_to_the_stage_that_reads_the_sheet(self):
        layout = picture_layout(de_record())
        into_de = sorted(e.src for e in layout.edges if e.kind == "input" and e.dst == "s:DESEQ2")
        assert into_de == ["c:condition", "c:donor", "p:DESEQ2_SCRIPT", "p:DESIGN"]
        assert not any(e.src == "c:SAMPLE" for e in layout.edges)        # the row key is never wired
        node = next(n for n in layout.nodes if n.id == "c:condition")
        assert "read by DESEQ2 through the samplesheet" in node.tooltip

    def test_the_legend_says_what_a_cohort_stage_is(self):
        sec = _section(render_pipeline_page(de_record()), "picture")
        assert "a <b>cohort</b> stage (thick border) runs once, over every row, after the stage it collects from" in sec
        assert "A dashed cyan line: every sample's copy of a file, collected into one cohort stage." in sec
        assert "Every stage runs once per row" not in sec

    def test_the_directory_lists_the_scripts_and_the_flat_results(self):
        rec = de_record()
        entries = {e.name: e for e in directory_tree(rec)}
        assert entries["bin/merge_counts.R"].group == "files" and entries["bin/merge_counts.R"].role == "script"
        assert "results/" in entries and "published flat beside the per-sample directories" in entries["results/"].what
        sec = _section(render_pipeline_page(rec), "directory")
        assert "Copy these files (<code>bin/</code> with them) into the directory" in sec

    def test_the_example_samplesheet_carries_the_design_columns_and_says_who_reads_them(self):
        sec = _section(render_pipeline_page(de_record()), "samplesheet")
        assert "<pre>sample,reads,donor,condition\nSRR1039508,/data/reads/SRR1039508_10K_R1.fastq.gz,N61311,untrt</pre>" in sec
        assert "<code>condition</code> — a value · read by DESEQ2 through the samplesheet" in sec

    def test_the_stages_table_says_which_run_once_and_after_what(self):
        sec = _section(render_pipeline_page(de_record()), "stages")
        assert "<th>Runs</th>" in sec
        assert "<td>once per sample</td>" in sec
        assert "<td>once over the cohort, after HTSEQ_COUNT</td>" in sec
        assert "<td>once over the cohort</td>" in sec
        assert "Rscript ${deseq2_script} counts_matrix.tsv ${samplesheet} --design ${params.design} ." in sec

    def test_no_placeholder_reaches_the_reader(self):
        html = render_pipeline_page(de_record())
        assert not _PLACEHOLDER_RE.search(_spoken(_MACHINE_KEY_RE.sub("", html)))


# ── the MCP primitive ─────────────────────────────────────────────────────────


def _de_on_disk(tmp_path) -> dict:
    """`de_description` with the per-sample chain's data on disk (`description_on_disk`):
    what `build_pipeline` reads before it builds."""
    desc = de_description(SAMPLES, name="composed")
    on_disk = description_on_disk(tmp_path, SAMPLES)
    desc["params"]["hisat2_index"]["prefix"] = on_disk["params"]["hisat2_index"]["prefix"]
    desc["params"]["gtf"]["file"] = on_disk["params"]["gtf"]["file"]
    for row, there in zip(desc["samples"]["rows"], on_disk["samples"]["rows"]):
        row["reads"] = there["reads"]
    return desc


class TestTool:
    def test_a_description_with_cohort_stages_is_built_and_reported(self, tmp_path, monkeypatch):
        from agent.mcp_tools import pipeline_tools as PT
        frozen_envs(monkeypatch)
        desc = _de_on_disk(tmp_path)
        out = PT.build_pipeline(description=desc)
        assert out["outcome"] == "proven", out
        d = Path(out["dir"])
        assert (d / "bin" / "merge_counts.R").is_file() and "bin/deseq2.R" in out["files"]
        assert out["scripts"] == ["bin/merge_counts.R", "bin/deseq2.R"]
        assert [s["name"] for s in out["stages"] if s["scope"] == "cohort"] == ["MERGE_COUNTS", "DESEQ2"]
        assert out["samplesheet_columns"] == ["sample", "reads", "donor", "condition"]
        assert [s["scope"] for s in out["stages"]] == ["per_sample"] * 3 + ["cohort"] * 2
        rec = pr.load_pipeline_record(Path(out["record"]))
        assert rec.description == desc
        assert [(i.name, i.from_stage) for i in rec.stage("MERGE_COUNTS").inputs if i.origin == "collect"] == [
            ("HTSEQ_COUNT_COUNTS", "HTSEQ_COUNT")]

    def test_a_malformed_cohort_stage_and_an_environment_not_frozen_are_refused(self, tmp_path, monkeypatch):
        from agent.mcp_tools import pipeline_tools as PT
        frozen_envs(monkeypatch)
        desc = _de_on_disk(tmp_path)
        desc["stages"]["merge_counts"]["per"] = "cohrt"
        out = PT.build_pipeline(description=desc)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.description_invalid"
        assert out["problems"] == ["stages.merge_counts.per: Input should be 'sample' or 'cohort'"]
        desc = _de_on_disk(tmp_path / "again")
        desc["stages"]["merge_counts"]["env"] = "rnaseq_r"
        out = PT.build_pipeline(description=desc)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.env_not_frozen"
        assert "rnaseq_de" in out["frozen_envs"]

    def test_a_description_problem_reaches_the_caller_with_its_code(self, monkeypatch):
        from agent.mcp_tools import pipeline_tools as PT
        frozen_envs(monkeypatch)
        desc = de_description()
        desc["stages"]["merge_counts"]["run"] = "Rscript {merge_script} {hisat2.bam} counts_matrix.tsv"
        out = PT.build_pipeline(description=desc)
        assert out["outcome"] == "refused" and out["code"] == "pipeline.description_invalid"
        assert ("stage merge_counts: {hisat2.bam} is 'aligned.bam' for every sample, so the collected copies would "
                "overwrite each other; put {sample} in that file's name in stage hisat2") in out["problems"]


# ── the real thing ────────────────────────────────────────────────────────────


def _point_at_real_files(rec: pr.PipelineRecord, data: Path) -> pr.PipelineRecord:
    """The fixtures' paths are absolute and nowhere; give every path param and every
    samplesheet row a file that exists, so the channels can be built."""
    data.mkdir(parents=True, exist_ok=True)
    (data / "chr22.gtf").write_text("x\n")
    for i in range(1, 9):
        (data / f"chr22.{i}.ht2").write_text("x")
    rec.param("GTF").default = str(data / "chr22.gtf")
    rec.param("HISAT2_INDEX").default = str(data / "chr22")
    for row in rec.samplesheet.rows:
        reads = data / f"{row['sample']}.fastq.gz"
        reads.write_text("x")
        row["reads"] = str(reads)
    return rec


def _write(files: dict, d: Path) -> Path:
    """Every generated file under `d`, `bin/` created for the scripts."""
    for name, text in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
    return d


@needs_nextflow
class TestRealNextflow:
    def test_the_built_pipeline_previews_under_the_real_binary(self, tmp_path):
        """`-preview` builds every channel — the collect, the sheet file, the scripts under
        bin/ — without running a process; the strict parser accepts the cohort processes."""
        rec = _point_at_real_files(de_record(), tmp_path / "data")
        d = _write(render_nextflow(rec), tmp_path / "pipe")
        run = _nextflow(d, "run", "main.nf", "-profile", "local", "-params-file", "params.yaml", "-preview")
        assert run.returncode == 0, run.stdout + run.stderr
        runs = sorted((d / "runs").iterdir())
        params = json.loads((runs[-1] / "params.json").read_text())
        assert params["merge_script"] == "bin/merge_counts.R" and params["design"] == "condition"
        assert (runs[-1] / "samples.csv").read_text().splitlines()[0] == "sample,reads,donor,condition"

    @pytest.mark.parametrize("saved", [
        lambda plain: b"\xef\xbb\xbf" + plain.replace(b"\n", b"\r\n"),
        lambda plain: plain.replace(b"\n", b"\r"),
        lambda plain: plain.rstrip(b"\n"),
    ], ids=["mark_and_windows_lines", "old_mac_lines", "no_last_newline"])
    def test_a_sheet_a_spreadsheet_saved_is_plain_lines_before_anything_reads_it(self, tmp_path, saved):
        """Run by hand, with a samples.csv written in a spreadsheet: the pipeline rewrites
        it where it is before a row or a script reads it, keeps that as the run's record,
        and builds the rows it always built. A value beyond ASCII comes through as its bytes."""
        rec = _point_at_real_files(de_record(), tmp_path / "data")
        d = _write(render_nextflow(rec), tmp_path / "pipe")
        plain = (d / "samples.csv").read_bytes().replace(b"untrt", "untrait\u00e9".encode("utf-8"))
        assert plain.endswith(b"\n") and b"\r" not in plain and "\u00e9".encode("utf-8") in plain
        (d / "samples.csv").write_bytes(saved(plain))
        run = _nextflow(d, "run", "main.nf", "-profile", "local", "-params-file", "params.yaml", "-preview")
        assert run.returncode == 0, run.stdout + run.stderr
        assert (d / "samples.csv").read_bytes() == plain
        assert "samples.csv: rewritten as plain lines" in run.stdout
        (stamp,) = (d / "runs").iterdir()
        assert (stamp / "samples.csv").read_bytes() == plain

    def test_a_plain_sheet_is_not_touched_and_one_no_text_reader_can_read_is_left_alone(self, tmp_path):
        rec = _point_at_real_files(de_record(), tmp_path / "data")
        d = _write(render_nextflow(rec), tmp_path / "pipe")
        sheet = d / "samples.csv"
        before = sheet.stat().st_mtime_ns
        run = _nextflow(d, "run", "main.nf", "-profile", "local", "-params-file", "params.yaml", "-preview")
        assert run.returncode == 0, run.stdout + run.stderr
        assert sheet.stat().st_mtime_ns == before and "rewritten" not in run.stdout
        # UTF-16 (a spreadsheet's "Unicode Text"): every other byte is NUL, and it is not rewritten into
        # something worse; the run then fails on its own reading of the rows
        utf16 = sheet.read_text().replace("\n", "\r\n").encode("utf-16")
        sheet.write_bytes(utf16)
        _nextflow(d, "run", "main.nf", "-profile", "local", "-params-file", "params.yaml", "-preview")
        assert sheet.read_bytes() == utf16


def test_a_launch_names_a_sheet_value_the_proof_never_ran():
    """`condition` reaches DESeq2 through the samplesheet, not a placeholder, so the
    values it ran with are the description's rows: a launch with another names it
    among the samplesheet's new values, where a reader finds it, and is not marked for
    it as it is for a shared value."""
    from agent.skills import run_production
    rec = de_record()
    ran = sorted({r["condition"] for r in rec.samplesheet.rows})
    same = run_production._value_check(rec, {}, [dict(r) for r in rec.samplesheet.rows])
    assert not any(u["param"] == "condition" for u in same["new_samplesheet_values"]), same
    other = run_production._value_check(rec, {}, [{**r, "condition": "knockout"} for r in rec.samplesheet.rows])
    assert {"param": "condition", "values": ["knockout"], "proven": ran} in other["new_samplesheet_values"], other
    assert not any(u["param"] == "condition" for u in other["unproven"]), other


def test_a_column_a_command_names_keeps_the_command_rule_when_a_stage_reads_the_samplesheet():
    """`donor` is pasted into the per-sample command, and DESeq2 reads the samplesheet:
    the cell reaches a shell command, so it follows the rule params= values follow,
    whatever else reads the sheet. A column a command names is a bound input, so the
    record does not list it as read through the samplesheet."""
    from agent.skills import run_production
    desc = de_description()
    desc["stages"]["htseq_count"]["run"] = desc["stages"]["htseq_count"]["run"].replace("-f bam", "-f bam --tag {donor}")
    rec = record_of(desc)
    donor = next(c for c in rec.samplesheet.columns if c.name == "donor")
    assert (donor.placeholder, donor.read_by) == ("DONOR", []), donor
    rows = "\n".join(f"{s},/data/{s}.fastq.gz,N1;touch x,{DESIGN[s][1]}" for s in SAMPLES)
    with pytest.raises(run_production._Refusal) as e:
        run_production._check_samplesheet(f"sample,reads,donor,condition\n{rows}\n", rec, "samples.csv")
    assert e.value.result["code"] == "run_production.samplesheet_unsafe_cell" and "donor" in e.value.result["error"]
