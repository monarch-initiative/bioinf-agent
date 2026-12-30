"""A built pipeline carries what its description writes, for shapes the rnaseq chain
does not have. Each test builds a record from a small description of one shape
(`probe_description`) and pins either what main.nf / samples.csv carry or the refusal
that names why they cannot.

Pinned here:
- an output written as a pattern (FastQC's `*_fastqc.html`) is one glob across rows,
  with one row or many, and a later stage stages it as a variable under its own name;
- a pattern whose name every process already binds (`*.meta`) is staged under another;
- two inputs one stage would stage under one name refuse at generation, naming them;
- an output file two stages write is refused, naming both;
- a second per-sample identifier gets its own samples.csv column, and a new sample's
  name is never a value left unproven while its other value columns are compared;
- a value pasted into a command holding a backslash, a cell samples.csv cannot carry
  unquoted, and a column name Groovy cannot spell each refuse, naming the remedy;
- a samplesheet column only a script reads stays out of the channel's meta.
"""
from __future__ import annotations

import pytest
from pipeline_fixtures import de_description, probe_description, problems_of, record_of

from agent.skills import pipeline_record as pr
from agent.skills.pipeline_render import PipelineRenderError, render_pipeline_files

_ROWS = [{"sample": "s1", "reads": "/data/s1_R1.fastq.gz"}, {"sample": "s2", "reads": "/data/s2_R1.fastq.gz"}]


def _main(rec) -> list[str]:
    return [line.strip() for line in render_pipeline_files(rec)["main.nf"].splitlines()]


def _refused_with(description: dict) -> list[str]:
    """The problems `build_record` refuses `description` with."""
    with pytest.raises(pr.PipelineRefusal) as e:
        record_of(description)
    assert e.value.code == "pipeline.description_invalid", str(e.value)
    return e.value.problems


# ── outputs written as a pattern ──────────────────────────────────────────


def _qc(rows: list[dict], *, zip_artifact: str = "*_fastqc.zip") -> dict:
    return probe_description(
        {"fastqc": {"run": "fastqc -o . {reads}", "out": {"html": "*_fastqc.html", "zip": zip_artifact}},
         "multiqc": {"run": "multiqc -o . {fastqc.html} {fastqc.zip}", "out": {"report": "multiqc_report.html"}}},
        columns={"reads": "file"}, rows=rows, results=["fastqc.html", "multiqc.report"])


@pytest.mark.parametrize("rows", [_ROWS[:1], _ROWS], ids=["one_row", "two_rows"])
def test_an_output_written_as_a_pattern_is_one_artifact_across_rows(rows):
    rec = record_of(_qc(rows))
    fastqc, multiqc = rec.stages
    assert [(o.artifact, o.published) for o in fastqc.outputs] == [("*_fastqc.html", True), ("*_fastqc.zip", False)]
    assert [(i.name, i.origin, i.from_stage) for i in multiqc.inputs] == [
        ("*_fastqc.html", "stage", fastqc.name), ("*_fastqc.zip", "stage", fastqc.name)]
    main = _main(rec)
    assert "tuple val(meta), path('*_fastqc.html'), emit: fastqc_html" in main
    # a pattern input renames what it stages (`*_fastqc.html` -> `1_fastqc.html`); a
    # variable stages every file under its own name, as the stage's command names them
    assert "tuple val(meta), path(fastqc_html), path(fastqc_zip)" in main


def test_a_glob_named_like_a_name_every_process_binds_is_staged_under_another():
    """`*.meta` slugs to `meta`, which every per-sample process already declares."""
    desc = probe_description(
        {"describe": {"run": "describe -o . {reads}", "out": {"described": "*.meta"}},
         "report": {"run": "report -o report.txt {describe.described}", "out": {"report": "report.txt"}}},
        columns={"reads": "file"}, rows=_ROWS, results=["report.report"])
    main = _main(record_of(desc))
    assert "tuple val(meta), path(meta_files)" in main and "path(meta))" not in main


def test_two_inputs_staged_under_one_name_refuse_at_generation():
    """`*_fastqc.html` and `*_fastqc-html` both stage as `fastqc_html`: Nextflow would
    refuse two inputs of one name, so the generator does, naming them."""
    rec = record_of(_qc(_ROWS, zip_artifact="*_fastqc-html"))
    with pytest.raises(PipelineRenderError, match=r"two inputs would be staged as \['fastqc_html'\]") as e:
        render_pipeline_files(rec)
    assert e.value.code == "pipeline.form_refused"


def test_an_output_file_two_stages_write_is_refused_naming_both():
    desc = probe_description(
        {"count": {"run": "htseq-count {bam} {gtf} > {sample}.counts.tsv", "out": {"counts": "{sample}.counts.tsv"}},
         "sort": {"run": "sort -o {sample}.counts.tsv {count.counts}", "out": {"counts": "{sample}.counts.tsv"}}},
        columns={"bam": "file"}, rows=[{"sample": "s1", "bam": "/data/s1.bam"}],
        params={"gtf": {"file": "/data/g.gtf"}}, results=["sort.counts"])
    assert _refused_with(desc) == ["stage sort output counts: '{sample}.counts.tsv' is also written by count.counts; "
                                   "every output file has its own name"]


# ── identifiers ───────────────────────────────────────────────────────────


def _two_ids() -> dict:
    return probe_description(
        {"tool": {"run": "tool --name {sample} --accession {sample_id} {reads} > {sample}.txt",
                  "out": {"txt": "{sample}.txt"}}},
        columns={"sample_id": "value", "reads": "file"},
        rows=[{"sample": "patientA", "sample_id": "SRR001", "reads": "/data/a.fq"},
              {"sample": "patientB", "sample_id": "SRR002", "reads": "/data/b.fq"}])


def test_a_second_identifier_gets_its_own_column():
    files = render_pipeline_files(record_of(_two_ids()))
    assert files["samples.csv"].splitlines() == ["sample,sample_id,reads", "patientA,SRR001,/data/a.fq",
                                                 "patientB,SRR002,/data/b.fq"]
    assert "tool --name ${meta.sample} --accession ${meta.sample_id} ${reads} > ${meta.sample}.txt" in \
        [line.strip() for line in files["main.nf"].splitlines()]


def test_a_new_samples_name_is_never_a_new_value_and_its_value_columns_are_listed_apart():
    """The sample's name is the row's identity. Every other value column is what a
    samplesheet is for (an accession, a seed, a condition): a value the build's rows
    did not hold is listed for the reader, apart from the shared values a launch is
    marked for, and never among them."""
    from agent.skills import run_production
    out = run_production._value_check(record_of(_two_ids()), {},
                                      [{"sample": "patientZ", "sample_id": "SRR777", "reads": "/d/z.fq"}])
    assert out == {"status": "checked", "unproven": [],
                   "new_samplesheet_values": [{"param": "sample_id", "values": ["SRR777"],
                                               "proven": ["SRR001", "SRR002"]}]}
    built = run_production._value_check(record_of(_two_ids()), {},
                                        [{"sample": "patientZ", "sample_id": "SRR001", "reads": "/d/z.fq"}])
    assert built == {"status": "checked", "unproven": [], "new_samplesheet_values": []}


def test_a_column_whose_every_row_is_its_own_value_lists_the_first_and_counts_them_all():
    """A sweep's seed, a public accession: a long sheet holds as many values as rows. The
    answer names the first of them and says how many there are; a short list is whole
    and carries no count."""
    from agent.skills import run_production
    rec = record_of(_two_ids())
    cap = run_production._LISTED
    sheet = [{"sample": f"p{i:04d}", "sample_id": f"SRR9{i:04d}", "reads": f"/d/{i}.fq"} for i in range(cap + 250)]
    (entry,) = run_production._value_check(rec, {}, sheet)["new_samplesheet_values"]
    assert entry == {"param": "sample_id", "values": [f"SRR9{i:04d}" for i in range(cap)],
                     "values_count": cap + 250, "proven": ["SRR001", "SRR002"]}
    (whole,) = run_production._value_check(rec, {}, sheet[:cap])["new_samplesheet_values"]
    assert len(whole["values"]) == cap and "values_count" not in whole


# ── values a command or samples.csv cannot carry ──────────────────────────


def test_a_backslash_in_a_value_pasted_into_a_command_is_refused():
    desc = probe_description({"tool": {"run": "tool --sep '{sep}' {reads} > {sample}.txt", "out": {"txt": "{sample}.txt"}}},
                             columns={"reads": "file"}, rows=_ROWS, params={"sep": {"value": "\\t"}})
    assert problems_of(desc) == ["param sep: '\\\\t' is pasted into a command; use letters, digits and `_./+:,=@%-` "
                                 "only (longer text belongs in a file the command reads)"]


@pytest.mark.parametrize("label", ["{x},b", '"{x}"', " {x}", "{x} "])
def test_a_value_samples_csv_cannot_carry_unquoted_refuses(label):
    desc = probe_description(
        {"tool": {"run": "tool --label {label} {reads} > {sample}.txt", "out": {"txt": "{sample}.txt"}}},
        columns={"label": "value", "reads": "file"},
        rows=[{"sample": x, "label": label.format(x=x), "reads": f"/d/{x}.fq"} for x in ("s1", "s2")])
    assert _refused_with(desc) == [
        f"samples.rows[{i}].label: {label.format(x=x)!r} holds a comma, quote, line break or outer space, "
        f"which samples.csv cannot carry" for i, x in ((1, "s1"), (2, "s2"))]


def test_a_column_name_groovy_cannot_spell_is_refused():
    desc = de_description(["SRR1039508", "SRR1039509"])
    desc["samples"]["columns"]["treatment-arm"] = "value"
    for row in desc["samples"]["rows"]:
        row["treatment-arm"] = "a"
    assert _refused_with(desc) == ["column 'treatment-arm': names are lower case, start with a letter and use only "
                                   "letters, digits and `_`"]


def test_a_column_only_a_script_reads_stays_out_of_meta():
    """`donor` and `condition` reach DESeq2 through the samplesheet file, never through a
    command: samples.csv carries them, and main.nf never names them."""
    files = render_pipeline_files(record_of(de_description(["SRR1039508", "SRR1039509"])))
    assert files["samples.csv"].splitlines()[0] == "sample,reads,donor,condition"
    for name in ("donor", "condition"):
        assert f"r.{name}" not in files["main.nf"] and f"meta.{name}" not in files["main.nf"], name
