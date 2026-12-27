"""A tool finds an input's index beside it by name (`x.vcf.gz.tbi`, `x.bam.bai`,
`ref.fa.fai`, `ref.dict`); a Nextflow task sees only what is staged into its work
directory. A description names those files with `with:` on the column or the param
(`".fai"` appended to the file's name, `{".fa": ".dict"}` replacing its ending).

Pinned here: the index files a description names are recorded on the param or column
and staged with it — a row's index rides in the row's tuple, a shared input's as an
extra staged input — while a description that names none stages nothing extra; an index
the description binds as a column of its own is staged once, through that column; a
launch checks every index file at the locus before it submits; and the generated main.nf
builds its channels under the real binary.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pipeline_fixtures import probe_description, record_of

from agent.skills.pipeline_render import render_pipeline_files
from _nextflow import needs_nextflow, run_nextflow

_STAGES = {
    "subset": {"run": "bcftools view -r chr22 {vcf} > {sample}.vcf", "out": {"calls": "{sample}.vcf"}},
    "haplotypecaller": {"run": "gatk HaplotypeCaller -R {ref} -I {bam} -O {sample}.g.vcf",
                        "out": {"gvcf": "{sample}.g.vcf"}},
}


def _description(data: str, samples=("p1", "p2"), *, indexes: bool = True) -> dict:
    """Two per-sample stages over a VCF and a BAM per row and one shared reference, with
    each file's index files named beside it (`indexes=False`: `with: []` everywhere)."""
    def with_(*entries):
        return list(entries) if indexes else []
    return probe_description(
        _STAGES,
        columns={"vcf": {"kind": "file", "with": with_(".tbi")}, "bam": {"kind": "file", "with": with_(".bai")}},
        rows=[{"sample": x, "vcf": f"{data}/{x}.vcf.gz", "bam": f"{data}/{x}.bam"} for x in samples],
        params={"ref": {"file": f"{data}/chr22.fa", "with": with_(".fai", {".fa": ".dict"})}},
        name="vc")


def _data(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in ("p1.vcf.gz", "p1.vcf.gz.tbi", "p2.vcf.gz", "p2.vcf.gz.tbi", "p1.bam", "p2.bam",
                 "chr22.fa", "chr22.fa.fai", "chr22.dict", "p1.bam.bai", "p2.bam.bai"):
        (root / name).write_text("x")
    return root


def test_indexes_named_beside_every_file_are_staged_with_it():
    rec = record_of(_description("/data"))
    assert [(i.strip, i.add) for i in rec.param("REF").index_files] == [("", ".fai"), (".fa", ".dict")]
    cols = {c.name: c for c in rec.samplesheet.columns}
    assert [i.add for i in cols["vcf"].index_files] == [".tbi"] and [i.add for i in cols["bam"].index_files] == [".bai"]
    main = render_pipeline_files(rec)["main.nf"]
    assert "[file(r.vcf + '.tbi', checkIfExists: true)]" in main
    assert "tuple val(meta), path(vcf), path(vcf_index)" in main
    assert "file(params.ref.replaceFirst(/\\.fa$/, '.dict'), checkIfExists: true)" in main
    assert "path ref_index" in main
    assert "gatk HaplotypeCaller -R ${ref} -I ${bam}" in main, "the commands still name the file itself"


def test_a_description_that_names_no_index_files_stages_none():
    unnamed = _description("/data", indexes=False)
    for spec in (*unnamed["samples"]["columns"].values(), *unnamed["params"].values()):
        del spec["with"]
    main = render_pipeline_files(record_of(unnamed))["main.nf"]
    assert main == render_pipeline_files(record_of(_description("/data", indexes=False)))["main.nf"]
    assert "_index" not in main and "checkIfExists: true)]" not in main


def test_an_index_the_description_binds_as_a_column_of_its_own_is_staged_once():
    """nf-core style: the BAM's index is a column of its own, {bai}. It is staged through
    that column, never a second time beside the BAM (Nextflow refuses two inputs of one
    name)."""
    desc = probe_description(
        {"view": {"run": "samtools view {bam} -X {bai} > {sample}.sam", "out": {"sam": "{sample}.sam"}}},
        columns={"bam": "file", "bai": "file"},
        rows=[{"sample": x, "bam": f"/data/{x}.bam", "bai": f"/data/{x}.bam.bai"} for x in ("p1", "p2")], name="sv")
    rec = record_of(desc)
    assert {c.name: c for c in rec.samplesheet.columns}["bam"].index_files == []
    assert "tuple val(meta), path(bam), path(bai)" in render_pipeline_files(rec)["main.nf"]


def test_a_launch_checks_the_index_files_before_it_submits():
    from agent.skills import run_production
    rec = record_of(_description("/data"))
    rows = [{"sample": "p9", "vcf": "/n/p9.vcf.gz", "bam": "/n/p9.bam"}]
    _, _, files = run_production._bound_paths(rec, {"ref": "/n/ref.fa"}, rows)
    assert {"/n/p9.vcf.gz.tbi", "/n/p9.bam.bai", "/n/ref.fa.fai", "/n/ref.dict"} <= set(files)
    with pytest.raises(run_production._Refusal) as e:
        run_production._bound_paths(rec, {"ref": "/n/ref.fasta"}, rows)
    assert e.value.result["code"] == "run_production.index_not_beside" and ".fa" in e.value.result["error"]


@needs_nextflow
def test_the_generated_channels_build_under_the_real_binary(tmp_path):
    data = _data(tmp_path / "d")
    rec = record_of(_description(str(data)))
    pipe = tmp_path / "pipe"
    for name, text in render_pipeline_files(rec).items():
        (pipe / name).parent.mkdir(parents=True, exist_ok=True)
        (pipe / name).write_text(text)
    run = run_nextflow(pipe, "run", "main.nf", "-profile", "local", "-params-file", "params.yaml", "-preview")
    assert run.returncode == 0, run.stdout + run.stderr
