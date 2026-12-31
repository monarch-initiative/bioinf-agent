"""The core genome reference as `list_resources` reports it from the core manifest.

The manifest's `genome:` block is the one source: an entry is available only when it
names a FASTA that is on disk, and it carries the manifest's `fai` path, or None when
the manifest names none — never a path derived from the FASTA's name.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from agent.skills import resources as res


_MANIFEST = {
    "genome_build": "hg38", "species": "homo_sapiens", "chromosome_subset": "chr22",
    "genome": {
        "fasta": "genome/chr22.fa",
        "fai": "genome/chr22.fa.fai",
        "chromosome": "chr22",
        "indexes": {"bwa": ["genome/chr22.fa.amb", "genome/chr22.fa.bwt"]},
    },
    "sequencing_data": {"short_read": {"paired_end": {"wgs": [{
        "sample": "S", "accession": "SRR1", "read_type": "short_read",
        "end_type": "paired_end", "assay_type": "wgs", "platform": "illumina",
        "subsets": {"10K": {"r1": "short_read/paired_end/wgs/S_R1.fastq.gz",
                            "r2": "short_read/paired_end/wgs/S_R2.fastq.gz",
                            "num_reads": 10000, "available": True}}}]}}},
}


def _core_tree(tmp_path: Path, manifest: dict = None) -> tuple[dict, Path]:
    """A miniature core tree in the resources zone the resolver reports (redirected
    at this test's tmp_path by the root conftest), where list_resources reads it."""
    from agent.skills import workspace
    core = workspace.resources_root() / "core_test_data_hg38"
    reads = core / "short_read" / "paired_end" / "wgs"
    reads.mkdir(parents=True)
    (reads / "S_R1.fastq.gz").write_text("@a\nACGT\n+\nIIII\n")
    (reads / "S_R2.fastq.gz").write_text("@a\nTGCA\n+\nIIII\n")
    genome = core / "genome"
    genome.mkdir()
    (genome / "chr22.fa").write_text(">chr22\nACGTACGTACGT\n")
    (genome / "chr22.fa.fai").write_text("chr22\t12\t7\t12\t13\n")
    for idx in ("chr22.fa.amb", "chr22.fa.bwt"):
        (genome / idx).write_text("index-bytes\n")
    (core / "manifest.yaml").write_text(
        yaml.safe_dump(_MANIFEST if manifest is None else manifest))
    return {}, core


def test_a_genome_block_with_no_fasta_is_not_an_available_genome(tmp_path):
    """`core_dir / ""` is the core dir, which exists — so a `genome:` block with no
    `fasta:` must not yield a genome entry reporting `available: True` for a reference
    that is not there. list_resources is where a reader learns what is on disk."""
    manifest = dict(_MANIFEST)
    manifest["genome"] = {"chromosome": "chr22"}
    config, _ = _core_tree(tmp_path, manifest=manifest)
    assert res.list_resources({"resource_type": "genomes"}, config)["genomes"] == []


def test_the_genome_entry_carries_the_fai_the_producer_needs(tmp_path):
    """`list_resources` is the only reader of the manifest's genome block: the entry
    carries the `fai` path beside the FASTA, never only the FASTA and the index family
    names, so a caller sees the whole reference."""
    config, _ = _core_tree(tmp_path)
    got = res.list_resources({"resource_type": "genomes"}, config)["genomes"]
    assert len(got) == 1
    assert got[0]["fai"].endswith("genome/chr22.fa.fai")
    assert got[0]["available"] is True


def test_the_reader_is_told_when_the_manifest_declares_no_fai(tmp_path):
    """Absent from the manifest ⇒ None, never a path derived by appending '.fai' to the
    FASTA. A fabricated path that happens to exist would read as if the manifest had
    named it."""
    manifest = dict(_MANIFEST)
    manifest["genome"] = {"fasta": "genome/chr22.fa", "chromosome": "chr22"}
    config, _ = _core_tree(tmp_path, manifest=manifest)
    got = res.list_resources({"resource_type": "genomes"}, config)["genomes"]
    assert got[0]["fai"] is None
