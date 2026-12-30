"""
Core data models for the bioinformatics agent.

SCOPE NOTE (read before adding to this file). Four models are unreferenced by any
other model — `Accelerator`, `InstallStep`, `PackageRecord`, `RuntimeEnvironment`
(and `InstallMethod` under PackageRecord). They are NOT dead weight in the
ordinary sense: they are the declared SHAPE of records the runtime really does
produce and gate on (I12 reads accelerator dicts, freeze reads install_method
dicts) — the runtime passes plain dicts, and only the draft's `install_steps` and
`packages` are checked against their class (`typed_nouns`, in shadow). Deleting
them, or wiring them in as real validators, is a deliberate call that needs its
own verification pass — NOT a quiet cleanup.

Single source of truth for:
  - Controlled vocabulary (ReadType, EndType, AssayType, FileType, Database)
  - InstallMethod      (conda | jar | pip | r_install | source | binary | perl |
                        cargo | go | synthesized)
  - RuntimeEnvironment (conda | jar-in-conda | r | docker | native; GPU fields)
  - Install-draft records (PackageRecord, InstallStep; PipelineStep: a command
                        run_in_env ran in a host env)
  - Content anchors    (ContentAnchor, anchor_for_path: what a shared file was at build;
                        FileListing, listing_for_path: what a family or a directory held)
  - Provenance schema  (one pipeline run on one sample; AssemblyInput for scaffolding)
  - SampleMeta schema  (source metadata for a sequencing run)
  - PhenopacketMeta    (GA4GH phenopacket clinical/genomic record)

Used by:
  - scripts/gen_provenance.py   (setup script path)
  - scripts/gen_manifest.py     (manifest rebuilder)
  - agent/skills/resources.py   (list_available_resources reader)
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Controlled vocabulary
# ---------------------------------------------------------------------------

ReadType  = Literal["short_read", "long_read"]
EndType   = Literal["paired_end", "single_end", "mate_pair"]
AssayType = Literal[
    # Short-read
    "exome", "wgs", "rnaseq", "chipseq", "atacseq", "hic", "amplicon", "wgbs",
    # Long-read DNA
    "ont_wgs", "pacbio_hifi",
    # Long-read RNA
    "direct_rna", "isoseq",
    # Long-read epigenomics
    "fiberseq",
    # Array / GWAS
    "gwas_array", "gwas_wgs", "qtl_array", "expression_array", "snp_array",
    # A patient's phenotypes (GA4GH phenopacket JSON) — per-sample input data, not reads
    "phenopacket",
]
Platform  = Literal["illumina", "ont", "pacbio_hifi", "pacbio_isoseq", "pacbio_fiberseq"]
FileType  = Literal[
    # Sequencing / alignment
    "fastq", "fasta", "bam", "sam", "bai", "tbi",
    # Variants
    "vcf", "bcf",
    # Genomic intervals / coverage
    "bed", "bedgraph", "bigwig",
    # Methylation / epigenetic
    "methylation_report", "cpg_report", "cov", "bismark_cov",
    # Feature annotations
    "gtf", "gff", "counts_matrix",
    # Assembly graphs
    "gfa", "gaf",
    # Long-read raw formats
    "pod5", "fast5",
    # Pedigree
    "ped",
    # PLINK binary / LD output
    "bim", "fam", "ld", "frq", "prune",
    # Visualization / plots
    "pdf", "png", "svg", "eps", "tiff", "jpeg",
    # Reports / structured data
    "html", "json", "jsonl", "ndjson", "yaml", "properties",
    # Generic tabular / text / logs
    "tsv", "csv", "txt", "log", "gz",
    # Databases / structured persistence
    "sqlite", "h5", "hdf5", "parquet",
]
Database  = Literal["EBI_SRA", "NCBI_SRA", "ENCODE", "GEO", "local"]

# Map platform → read_type (long_read for ONT and PacBio)
PLATFORM_READ_TYPE: dict[str, ReadType] = {
    "illumina":        "short_read",
    "ont":             "long_read",
    "pacbio_hifi":     "long_read",
    "pacbio_isoseq":   "long_read",
    "pacbio_fiberseq": "long_read",
}

# Map platform → directory family used under long_read/
PLATFORM_FAMILY: dict[str, str] = {
    "ont":             "ont",
    "pacbio_hifi":     "pacbio",
    "pacbio_isoseq":   "pacbio",
    "pacbio_fiberseq": "pacbio",
}

# ---------------------------------------------------------------------------
# Install method
# ---------------------------------------------------------------------------

class InstallMethod(BaseModel):
    """
    How a single package is installed.

    Default is conda.  For Java tools (e.g. Exomiser, Picard, GATK):
      - type = "jar"
      - openjdk is installed via conda in the HOST env (pre-freeze iteration)
      - the JAR is downloaded to {env}/share/{tool}/{tool}.jar
      - a wrapper script is written to {env}/bin/{tool}
      - optional `java_version` = the JRE the tool REQUIRES
    The container-native freeze installs a JVM INTO the ship image, so the shipped
    image is self-contained. WHICH JVM depends on `java_version`: absent ⇒ apt's
    `default-jre-headless` (Java 17 on the bookworm base), set ⇒ conda-forge
    `openjdk={version}`, which is the only route that has 21. See
    install_commands.jar — the two are NOT interchangeable and the ship image
    carries exactly one of them.
    """
    model_config = ConfigDict(extra="allow")

    # Keep this in step with the tier dispatchers that actually RUN — env_freeze
    # `_map_install_spec` / `_replay_assurance` and env_recipe_render. InstallMethod
    # is not pydantic-validated on the live path, so a stale entry here never
    # explodes: the copy that CLAIMS authority can drift while the copies that RUN
    # stay right. Adding a tier here is not optional bookkeeping; it is what keeps
    # this list the authority it claims to be.
    type: Literal["conda", "jar", "pip", "r_install", "source",
                  "binary", "perl", "cargo", "go", "synthesized"] = "conda"
    # conda
    conda_spec: Optional[str] = None   # e.g. "samtools=1.21"
    channel:    Optional[str] = None   # e.g. "bioconda"
    # jar — Java tool, JAR downloaded from GitHub releases or similar
    jar_url:    Optional[str] = None   # download URL for the JAR
    jar_path:   Optional[str] = None   # resolved absolute path after download
    # pip
    pip_spec:   Optional[str] = None   # e.g. "multiqc==1.21"
    # source — git repo vendored as the tool (install_git_repo)
    source:     Optional[str] = None   # repo URL (also reused as a generic source field)
    commit_sha: Optional[str] = None   # resolved HEAD at clone time — the immutable anchor the build checks out
    ref:        Optional[str] = None   # branch / tag / commit requested
    local_path: Optional[str] = None   # absolute path to the clone / binary on disk
    # binary — precompiled release binary (mosdepth/dorado/sylph/cellranger pattern)
    binary_url:   Optional[str] = None  # download URL of the release asset
    sha256:       Optional[str] = None  # sha256 of the EXTRACTED binary at local_path — the runnable file's anchor
    asset_sha256: Optional[str] = None  # sha256 of the downloaded asset (the .tar.gz/.zip); == sha256 for
                                        # single-binary downloads. Provenance anchor checked vs the publisher
                                        # checksum at download. `sha256` anchors the runnable binary, not the archive.


# ---------------------------------------------------------------------------
# Hardware acceleration
# ---------------------------------------------------------------------------

class Accelerator(BaseModel):
    """Hardware-acceleration contract for the env.

    Honest because the runtime distinction is enforced by I12: a spec may not
    CLAIM a kernel ran on a real device (runtime="runtime_verified") without a
    recorded runtime_probe. Default is build_only — the toolchain/image is
    correct, but execution was not verified on hardware (the case when building
    a CUDA image on a machine with no GPU). True runtime verification needs the
    GPU runner.

    MPS (Apple Metal) is dev-only: it does NOT survive containerization to the
    shipped linux/amd64 image, so I12 forces dev_only=true for it — a local MPS
    run can never become a property of the deliverable.
    """
    model_config = ConfigDict(extra="allow")

    type:                Literal["none", "cuda", "rocm", "mps"] = "none"
    toolkit_version:     Optional[str] = None   # CUDA/ROCm toolkit baked into the image, e.g. "12.1"
    min_driver_version:  Optional[str] = None   # host driver floor required for the image to run
    compute_capability:  Optional[str] = None   # e.g. "8.0" (A100), "9.0" (H100)
    runtime:             Literal["build_only", "runtime_verified"] = "build_only"
    runtime_probe:       Optional[str] = None   # captured nvidia-smi/nvcc/device output — the proof
    dev_only:            bool = False            # mps: local-dev accel that does not containerize


# ---------------------------------------------------------------------------
# Runtime environment
# ---------------------------------------------------------------------------

class RuntimeEnvironment(BaseModel):
    """
    How the pipeline is executed at runtime.

    type="conda"   — standard: activate env, call binary directly (default).
    type="jar"     — Java tool: the HOST env contains openjdk (from conda-forge);
                     tool is invoked as `java <java_flags> -jar <jar_path>`.
                     The container-native freeze bakes a JVM into the ship image —
                     apt's default, or conda-forge openjdk when the install record
                     asked for a version (see InstallMethod above).
    type="docker"  — tool is only available via a pre-pulled Docker image;
                     no conda env (use docker_image field).
    type="native"  — tool is a system binary, no special env needed.

    resource hints (min_ram_gb, min_cpu) are informational and written into
    the pipeline spec so HPC job schedulers can pick them up.
    """
    model_config = ConfigDict(extra="allow")

    type: Literal["conda", "jar", "r", "docker", "native"] = "conda"
    # jar: JVM lives in the conda env; these fields describe invocation
    java_flags:     list[str] = []        # e.g. ["-Xmx12g", "-Djava.awt.headless=true"]
    jar_path:       Optional[str] = None  # absolute path to the JAR (in {env}/share/{tool}/)
    wrapper_script: Optional[str] = None  # {env}/bin/{tool} wrapper created during install
    # docker: tool only available as a pulled image
    docker_image:   Optional[str] = None
    # GPU — when True, DockerBuilder uses a CUDA base image
    gpu_required:   bool = False
    cuda_version:   Optional[str] = None  # e.g. "12.1" — selects CUDA base image
    # resource hints
    min_ram_gb:     Optional[float] = None
    min_cpu:        Optional[int] = None


# ---------------------------------------------------------------------------
# Provenance sub-models — input types
# ---------------------------------------------------------------------------

class ReadInput(BaseModel):
    """FASTQ read inputs consumed by an alignment-type pipeline."""
    read_type:  ReadType
    end_type:   EndType
    assay_type: AssayType
    platform:   Platform = "illumina"
    subset:     str          # e.g. "10K", "500", "1M", "full"
    num_reads:  int
    r1:         str          # path relative to the provenance file
    r2:         Optional[str] = None
    sample:     str
    accession:  str
    database:   Database


class GenomeRef(BaseModel):
    """Reference genome used in a pipeline run."""
    genome_build:      str
    chromosome_subset: str
    reference:         str   # path relative to the provenance file
    reference_fai:     str   # path relative to the provenance file


class BamInput(BaseModel):
    """Sorted BAM + index consumed by variant-calling-type pipelines."""
    bam: str   # path relative to the provenance file
    bai: str


class VcfInput(BaseModel):
    """VCF (+ optional tabix index) consumed by annotation/prioritization pipelines."""
    vcf:               str             # path relative to the provenance file
    tbi:               Optional[str] = None
    genome_build:      str
    upstream_pipeline: Optional[str] = None   # which pipeline produced it
    sample_ids:        list[str] = []


class PhenotypeInput(BaseModel):
    """
    Ontology-based phenotype terms used by prioritization tools (Exomiser, Phenomizer, …).
    Terms are the primary clinical input — they drive gene-phenotype scoring.
    """
    ontology: Literal["HPO", "GO", "MP", "DOID"] = "HPO"
    terms:    list[str]    # e.g. ["HP:0001250", "HP:0001263"]
    source:   Optional[str] = None   # "manual" | "phenopacket" | "clinical_record"


class PedigreeInput(BaseModel):
    """PED file for family/trio analysis."""
    ped:     str            # path relative to the provenance file
    proband: Optional[str] = None   # sample ID of the affected individual


class AssemblyInput(BaseModel):
    """
    A draft or primary assembly FASTA consumed by scaffolding or polishing pipelines.

    Distinct from GenomeRef: GenomeRef is the well-known reference genome (e.g. hg38 chr22).
    AssemblyInput is a draft contig FASTA that was produced by a prior pipeline step (e.g.
    hifiasm → contigs → 3D-DNA + Hi-C → scaffolded chromosomes).

    Use this when the tool's 'reference' is a draft assembly, not the canonical genome.
    Set PipelineSpec.reference_free=False and include assembly_input in Provenance.
    """
    assembly:          str             # path relative to the provenance file
    upstream_pipeline: Optional[str] = None  # pipeline that produced this assembly


class QuantitativeTraitInput(BaseModel):
    """
    Quantitative phenotype measurements for GWAS/QTL/regression tools.

    Distinct from PhenotypeInput (ontology-coded disease terms): traits here are
    continuous measurements stored in a tabular file, not HPO/GO term IDs.
    Examples: ear height, BMI, grain yield, blood pressure.
    """
    traits:           list[str]          # trait column names in the phenotype file
    file:             str                # path relative to the provenance file
    n_samples:        Optional[int] = None
    measurement_type: Literal["continuous", "binary", "ordinal"] = "continuous"


class GenotypeArrayInput(BaseModel):
    """
    Population-level genotype matrix consumed by GWAS/QTL tools.

    Distinct from VcfInput (per-sample variant calls): this is a population-wide
    genotype table (HapMap, PLINK BED triplet, dosage matrix, BGEN).
    """
    file:              str               # primary genotype file (hapmap txt, .bed, .bgen, …)
    format:            Literal["hapmap", "plink_bed", "vcf", "dosage", "bgen"]
    bim:               Optional[str] = None   # PLINK .bim (relative path)
    fam:               Optional[str] = None   # PLINK .fam (relative path)
    n_samples:         Optional[int] = None
    n_snps:            Optional[int] = None
    genome_build:      Optional[str] = None
    upstream_pipeline: Optional[str] = None   # pipeline that produced this genotype file


class OutputFile(BaseModel):
    """One output file produced by the pipeline."""
    file:    str       # filename only — no directory component
    type:    FileType
    indexed: bool = False


# ---------------------------------------------------------------------------
# Provenance — one pipeline run on one sample
# ---------------------------------------------------------------------------


class Provenance(BaseModel):
    """
    Complete, validated provenance for a single pipeline run.

    Relative paths (reference, reads, bam_input, vcf_input, pedigree, pipeline_spec)
    are always expressed relative to the directory that will contain this provenance
    file.  Use Provenance.resolve_paths(provenance_dir) to get absolute Path objects.

    At least one input type must be present:
      reads, bam_input, vcf_input, phenotype, pedigree, or assembly_input.

    genome is Optional because:
      - reference-free assemblers (hifiasm, Flye) need no reference at all
      - phenotype scorers / prioritizers don't use a FASTA
    assembly_input captures the case where the 'reference' is a draft assembly from a
    prior pipeline step (Hi-C scaffolding, polishing) rather than the canonical genome.
    """
    pipeline:           str
    pipeline_spec:      str                  # relative path to config/pipelines/*.yaml
    conda_env:          str                  # env directory basename
    created_at:         str                  # ISO date YYYY-MM-DD
    tool_versions:      dict[str, str]
    genome:              Optional[GenomeRef] = None    # None for reference-free tools
    reads:               Optional[list[ReadInput]] = None
    bam_input:           Optional[BamInput] = None
    vcf_input:           Optional[VcfInput] = None
    assembly_input:      Optional[AssemblyInput] = None   # draft contig FASTA as primary input
    phenotype:           Optional[PhenotypeInput] = None
    pedigree:            Optional[PedigreeInput] = None
    genotype_array:      Optional[GenotypeArrayInput] = None   # HapMap/PLINK/BGEN for GWAS
    quantitative_traits: Optional[QuantitativeTraitInput] = None  # continuous trait measurements
    upstream_pipelines:  list[str] = []
    parameters:          Optional[dict[str, Any]] = None
    outputs:             list[OutputFile]

    @model_validator(mode="after")
    def _require_input(self) -> "Provenance":
        has_input = any([
            self.reads, self.bam_input, self.vcf_input,
            self.assembly_input, self.phenotype, self.pedigree,
            self.genotype_array, self.quantitative_traits,
        ])
        if not has_input:
            raise ValueError(
                "Provenance must specify at least one input: "
                "reads, bam_input, vcf_input, assembly_input, phenotype, pedigree, "
                "genotype_array, or quantitative_traits"
            )
        return self

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        return yaml.dump(data, default_flow_style=False, sort_keys=False)

    def write(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.to_yaml())
        return out

    @classmethod
    def from_yaml(cls, path: str | Path) -> "Provenance":
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        return cls(**data)

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def resolve_paths(self, provenance_dir: Path) -> dict[str, Path]:
        """Return absolute Paths for all file references in this provenance."""
        base = Path(provenance_dir)
        paths: dict[str, Path] = {
            "pipeline_spec": (base / self.pipeline_spec).resolve(),
        }
        if self.genome:
            paths["reference"]     = (base / self.genome.reference).resolve()
            paths["reference_fai"] = (base / self.genome.reference_fai).resolve()
        if self.reads:
            for i, r in enumerate(self.reads):
                paths[f"reads[{i}].r1"] = (base / r.r1).resolve()
                if r.r2:
                    paths[f"reads[{i}].r2"] = (base / r.r2).resolve()
        if self.bam_input:
            paths["bam"] = (base / self.bam_input.bam).resolve()
            paths["bai"] = (base / self.bam_input.bai).resolve()
        if self.vcf_input:
            paths["vcf"] = (base / self.vcf_input.vcf).resolve()
            if self.vcf_input.tbi:
                paths["tbi"] = (base / self.vcf_input.tbi).resolve()
        if self.assembly_input:
            paths["assembly"] = (base / self.assembly_input.assembly).resolve()
        if self.pedigree:
            paths["ped"] = (base / self.pedigree.ped).resolve()
        if self.genotype_array:
            paths["genotype"] = (base / self.genotype_array.file).resolve()
            if self.genotype_array.bim:
                paths["genotype_bim"] = (base / self.genotype_array.bim).resolve()
            if self.genotype_array.fam:
                paths["genotype_fam"] = (base / self.genotype_array.fam).resolve()
        if self.quantitative_traits:
            paths["traits_file"] = (base / self.quantitative_traits.file).resolve()
        return paths


# ---------------------------------------------------------------------------
# Sample metadata — source metadata for a sequencing run
# ---------------------------------------------------------------------------


class SubsetInfo(BaseModel):
    """One subset (downsampled) version of a sequencing run."""
    r1:        str
    r2:        Optional[str] = None
    num_reads: int
    available: bool = False


class SampleMeta(BaseModel):
    """
    Source metadata for one sequencing run.
    Written alongside FASTQ subsets so gen_manifest.py can rebuild the manifest.
    """
    sample:      str
    accession:   str
    read_type:   ReadType
    end_type:    EndType
    assay_type:  AssayType
    platform:    Platform = "illumina"
    sex:         Optional[str] = None
    database:    Database
    protocol:    Optional[str] = None
    capture:     Optional[str] = None
    read_length: Optional[int] = None
    source_urls: Optional[dict[str, str]] = None
    subsets:     dict[str, SubsetInfo]
    # Pod5 / nanopore raw-signal metadata. All optional — populated by
    # add_core_pod5_data; absent on FASTQ entries. Recorded so downstream
    # basecaller pipelines (dorado, bonito, remora) know which model to use
    # without re-probing the binary. Methylation/base-mod models (5mC, 6mA,
    # etc.) are derived from `chemistry` + the basecaller's paired modbase
    # model registry at run time — not pre-declared here.
    file_format:     Optional[str] = None    # e.g. "pod5", "fast5"; omitted for fastq
    chemistry:       Optional[str] = None    # e.g. "dna_r10.4.1_e8.2_400bps_5khz"
    flowcell:        Optional[str] = None    # e.g. "FLO-PRO114M"
    kit:             Optional[str] = None    # e.g. "SQK-LSK114"
    suggested_model: Optional[str] = None    # e.g. "dna_r10.4.1_e8.2_400bps_hac@v5.0.0"

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        return yaml.dump(data, default_flow_style=False, sort_keys=False)

    def write(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.to_yaml())
        return out

    @classmethod
    def from_yaml(cls, path: str | Path) -> "SampleMeta":
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        return cls(**data)


# ---------------------------------------------------------------------------
# Phenopacket metadata — GA4GH phenopacket clinical/genomic record
# ---------------------------------------------------------------------------


class PhenopacketMeta(BaseModel):
    """
    Parsed metadata for a GA4GH Phenopacket v2.x JSON.

    Populated exclusively from the phenopacket dict via from_phenopacket() —
    nothing is filled in manually.  Written as a YAML sidecar alongside the
    downloaded JSON so gen_manifest.py can rebuild the manifest without
    re-parsing the JSON.
    """
    phenopacket_id:     str
    subject_id:         str
    sex:                Optional[str] = None
    diseases:           list[dict[str, Any]] = []  # [{id, label, onset?}]
    genes:              list[str] = []              # HGNC symbols, in order of appearance
    hpo_terms:          list[str] = []              # present HP: IDs
    hpo_terms_excluded: list[str] = []              # excluded HP: IDs
    variants:           list[dict[str, Any]] = []   # one entry per genomicInterpretation
    genome_assembly:    str = ""
    schema_version:     str = ""
    source_url:         str
    file:               str                         # path relative to core_test_data dir

    @classmethod
    def from_phenopacket(
        cls,
        data: dict[str, Any],
        source_url: str,
        rel_file: str,
    ) -> "PhenopacketMeta":
        """Parse a raw GA4GH phenopacket dict — the only place field extraction lives."""
        subject  = data.get("subject", {})
        meta_raw = data.get("metaData", {})

        # Phenotypic features → present / excluded HPO term lists
        hpo_present: list[str] = []
        hpo_excluded: list[str] = []
        for pf in data.get("phenotypicFeatures", []):
            term_id = pf.get("type", {}).get("id", "")
            if not term_id:
                continue
            (hpo_excluded if pf.get("excluded", False) else hpo_present).append(term_id)

        # Diseases
        diseases: list[dict[str, Any]] = []
        for d in data.get("diseases", []):
            entry: dict[str, Any] = {
                "id":    d.get("term", {}).get("id", ""),
                "label": d.get("term", {}).get("label", ""),
            }
            onset = d.get("onset", {}).get("age", {}).get("iso8601duration")
            if onset:
                entry["onset"] = onset
            diseases.append(entry)

        # Genes + variants from interpretations
        genes: list[str] = []
        variants: list[dict[str, Any]] = []
        genome_assembly = ""

        for interp in data.get("interpretations", []):
            for gi in interp.get("diagnosis", {}).get("genomicInterpretations", []):
                vi = gi.get("variantInterpretation", {})
                vd = vi.get("variationDescriptor", {})

                gene = vd.get("geneContext", {}).get("symbol", "")
                if gene and gene not in genes:
                    genes.append(gene)

                hgvs = {e["syntax"]: e["value"] for e in vd.get("expressions", [])}

                vcf_rec = vd.get("vcfRecord", {})
                if vcf_rec.get("genomeAssembly"):
                    genome_assembly = vcf_rec["genomeAssembly"]

                variant: dict[str, Any] = {"gene": gene} if gene else {}
                for syntax_key, field in [("hgvs.c", "hgvs_c"), ("hgvs.g", "hgvs_g"), ("hgvs.p", "hgvs_p")]:
                    if syntax_key in hgvs:
                        variant[field] = hgvs[syntax_key]
                if vcf_rec:
                    variant["chrom"] = vcf_rec.get("chrom", "")
                    variant["pos"]   = vcf_rec.get("pos")
                    variant["ref"]   = vcf_rec.get("ref", "")
                    variant["alt"]   = vcf_rec.get("alt", "")
                allelic_state = vd.get("allelicState", {}).get("label")
                if allelic_state:
                    variant["allelic_state"] = allelic_state
                acmg = vi.get("acmgPathogenicityClassification")
                if acmg and acmg != "NOT_PROVIDED":
                    variant["acmg_classification"] = acmg
                if variant:
                    variants.append(variant)

        return cls(
            phenopacket_id=data.get("id", ""),
            subject_id=subject.get("id", ""),
            sex=subject.get("sex"),
            diseases=diseases,
            genes=genes,
            hpo_terms=hpo_present,
            hpo_terms_excluded=hpo_excluded,
            variants=variants,
            genome_assembly=genome_assembly,
            schema_version=meta_raw.get("phenopacketSchemaVersion", ""),
            source_url=source_url,
            file=rel_file,
        )

    def to_yaml(self) -> str:
        data = self.model_dump(exclude_none=True)
        return yaml.dump(data, default_flow_style=False, sort_keys=False)

    def write(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.to_yaml())
        return out

    @classmethod
    def from_yaml(cls, path: str | Path) -> "PhenopacketMeta":
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        return cls(**data)


# ---------------------------------------------------------------------------
# Install records — the draft's packages and steps, the frozen env's tools
# ---------------------------------------------------------------------------


class PackageRecord(BaseModel):
    """
    One package installed as part of a pipeline.

    install_method describes HOW it was installed (conda, jar download, pip, …).
    If absent, conda is assumed.
    """
    model_config = ConfigDict(extra="allow")

    name:              str
    requested_version: str = "latest"
    resolved_version:  Optional[str] = None   # conda recipe / install version
    runtime_version:   Optional[str] = None   # what packageVersion('X') / pip show returns at library() time — only set when it differs from resolved_version
    install_method:    Optional[InstallMethod] = None   # None → conda (default)
    # also populated from install_method for conda packages
    conda_spec:        Optional[str] = None
    channel:           Optional[str] = None
    description:       Optional[str] = None
    homepage:          Optional[str] = None
    verify_command:    Optional[str] = None
    verify_output:     Optional[str] = None
    platform_note:     Optional[str] = None
    input_types:       list[str] = []
    output_types:      list[str] = []


class ShippedBinary(BaseModel):
    """One tool baked into the shipped image OUTSIDE the package-manager closure —
    a source build, a release binary, a jar, a synthesized script. The SBOM cannot
    see these (a hand-compiled C binary carries no metadata in any packaging system,
    ever), so this record is the only place their identity exists.

    THIS MODEL IS A GATE, NOT DOCUMENTATION. It is validated at the Layer-1 disk
    seam (`EnvCache.register`). Read it through `freeze.shipped_binaries(record)` — never `.get()` a key
    off the raw dict, which is how the drift below happened.

    Two design rules, both bought with a real defect:

    1. `extra="forbid"`. Three producers wrote three key-dialects, and a renderer read
       keys no producer had ever written, printing `None` as a value. Forbidding
       extras turns a producer's private dialect into a write-time error.

    2. NO FABRICATING DEFAULTS — every field is REQUIRED, and `None` is a legal value
       a producer must state explicitly. A default like `outputs: list[str] = []`
       stamps an empty list into every record while the truth lives elsewhere. A
       permissive model with defaults does not catch
       drift, it AUTHORS it. "I did not capture this" is a fact; it must be written
       down, not defaulted into existence.

    `tool` vs `install_command` are SEPARATE fields because one shared key cannot
    carry both meanings: `freeze_tools` records the literal shell line
    ("git clone https://…"), `freeze_from_image` records the binary name ("bcftools").
    One key with opposite semantics would have the ENV report render a binary
    labelled "tool" with `bcftools` inside a <pre> shell block.
    """
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1)
    """The command as it exists on PATH in the shipped image — `bcftools`, `seqtk`.
    The one thing a user types. Never a shell line, never prose.

    NON-EMPTY, enforced: a shipped binary nobody can name is not a record of anything,
    and `tool=""` would sail through a bare `str` and land in a report as a blank cell.
    Every install_commands generator emits this; if it arrives empty, a producer
    dropped it and that must be loud here rather than rendered as nothing."""

    version: Optional[str]
    """Semantic version or commit sha, as the tool itself reports it. `None` means
    NOT CAPTURED — and readers MUST render that as absence ("unrecorded"), never as a
    value. Absence of data must never render as data. Do NOT scrape this from a
    multi-line banner: `bcftools --version` prints "bcftools 9cef4057\\nUsing htslib
    1.23.1", and a regex over that returns HTSLIB's version for bcftools — the exact
    lie that motivated this model. The producer captures; the reader must not guess."""

    provenance: Optional[str]
    """Prose: where these bytes came from ("populationgenomics/bcftools csq fork,
    compiled from source (htslib 1.23.1)"). For a long-tail step the baked command IS
    the provenance, so this may be None when `install_command` carries it."""

    install_command: Optional[str]
    """The literal shell line baked into the image, verbatim, when this binary came
    from a long-tail build step. `None` for a binary adopted from an authors' image —
    we did not build it, so there is no command to show."""

    tier: Optional[str]
    """Which install tier produced it (binary/source/jar/synthesized/…)."""

    verified: Optional[bool]
    """Whether the tier's install→ship integrity chain was verified."""

    assurance: Optional[str]
    """The C5 ship-assurance key (`authenticated`, `commit_pinned`, `unpinned`, …) —
    HOW this tool is anchored. Rendered as a pill by `_assurance_badge`. `None` = the
    tier disclosed nothing, which is itself a disclosure."""


def shipped_binaries(record: dict) -> list[ShippedBinary]:
    """THE reader for `record["shipped_binaries"]`. Every consumer goes through here.

    Rule 4 ("one truth, one definition, read at every use") in its mechanical form.
    Readers that `.get()` keys straight off the raw dicts each invent their own
    dialect — `name or purpose`, `platform`, `sha256` — and each degrades silently
    and differently against the same record. Attribute access on a validated model
    turns every one of those into an error at the seam instead of a `None` in a
    shipped deliverable.

    STRICT BY DESIGN: raises `pydantic.ValidationError` on any record whose shape does
    not conform. That is Rule 3 (fail closed on an unrecognized shape) — a record we
    cannot read is not a record we may render. `EnvCache.register` validates on the way
    in, so anything freeze just wrote parses here; a record on disk that does NOT parse
    predates the schema and is surfaced by `env_honesty.check_build`'s WELL_FORMED
    clause as `contract_ok: false` — re-freeze it, do not backfill it.
    """
    return [ShippedBinary.model_validate(b) for b in (record.get("shipped_binaries") or [])]


class ToolIdentity(BaseModel):
    """What a requested tool says it IS — its OWN self-description, captured at freeze
    from the registry that ships it. This is the audit's finding #8 ("identity never
    reaches disk"): the Layer-1 contract proves a tool WORKS (VALIDATED_IN_IMAGE) but
    never that it is the tool you MEANT. A human reading ENV.html could not tell
    `cellranger`-the-Cell-Ranger from CRAN's `cellranger`, "Translate Spreadsheet Cell
    Ranges". Persisting the resolved package's own words is what lets them.

    AGENT-ASSERTED, NEVER runtime-verified. `self_description` is the registry's words,
    fetched at freeze — a claim to READ, not a validated capability. It is the same
    category as `notes`/`description`: honestly labelled, explicitly OUTSIDE the verified
    surface. It gates nothing (a bad description never fails a freeze); it discloses.

    Tied to the INSTALL, not a bare-name guess. `source` is the registry the shipped
    package actually came from (learned from the in-image SBOM), so a correctly-installed
    ONT `dorado` binary is NOT mislabelled with astronomy-PyPI's summary — a tool with no
    registry package in the image gets `self_description: None` and honest silence, never
    a borrowed identity.

    Identity by NAME is not identity. When the record knows the tool's own repository
    (the authors' Dockerfile source, or the image's source label), a same-named registry
    package whose homepage / project URLs / source repo point somewhere ELSE is a name
    collision: its description is withheld (`self_description: None`) and the collision
    is stated in `collision`, so a reader is told "a same-named package exists elsewhere"
    rather than handed the other project's words.

    Same seam discipline as `ShippedBinary`: `extra="forbid"` + NO fabricating defaults —
    every disclosure field REQUIRED, `None` a value the producer must STATE. `collision`
    and `note` default to `None` only so records written before they existed still parse;
    `capture()` states both on every record it writes. Validated at BOTH ends
    (`EnvCache.register` on write, `check_build` WELL_FORMED on serve)."""
    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1)
    """The REQUESTED tool name, as the user asked for it. Non-empty: an identity record
    for a tool nobody can name discloses nothing."""

    self_description: Optional[str]
    """The package's OWN one-line words, verbatim from the registry (conda `about.summary`,
    PyPI `Summary`). `None` = NOT CAPTURED — either the tool ships from a non-registry tier
    (binary/source/jar: there is no registry blurb) or the published entry carried none, or
    the freeze-time probe failed, or the registry hit was a name collision (see
    `collision`). Absence is a fact; readers render it as "(no self-description)", never
    as an empty capability claim."""

    source: Optional[str]
    """Which registry the description was read from and which the shipped package came from:
    `conda` | `pypi` | `None`. `None` pairs with `self_description=None` — no registry
    package was matched in the image, so there is nothing to attribute and nothing is."""

    package: Optional[str]
    """The exact installed package name the description belongs to (`r-seurat`,
    `pysam`) — may differ from `tool`. `None` when no registry package matched."""

    version: Optional[str]
    """The installed version of `package`, from the in-image SBOM. `None` when unmatched."""

    collision: Optional["IdentityCollision"] = None
    """Set when a same-named registry package points at a DIFFERENT project than the
    repository the record knows for this tool. `None` = no collision was detected (either
    the registry entry anchors to the known repository, or no repository was known to
    check against)."""

    note: Optional[str] = None
    """One plain sentence a reader needs beside the fields above — today, that a same-
    named package exists elsewhere, or that the registry entry could not be tied to the
    known repository. `None` when nothing needs saying."""


class IdentityCollision(BaseModel):
    """A same-named package in a registry that is NOT the tool the record knows. Carried
    on `ToolIdentity.collision` so the ENV report can say what it is, instead of showing
    that other project's description under this tool's name."""
    model_config = ConfigDict(extra="forbid")

    registry: str = Field(min_length=1)
    """The registry that holds the same-named package: `conda` | `pypi`."""

    points_at: str = Field(min_length=1)
    """Where that registry entry's own metadata points — its homepage, source repository
    or project page. This is the other project, named so a reader can see it is not the
    one the record was built from."""

    known_repo: str = Field(min_length=1)
    """The repository the record knows for this tool, as it was known (a URL or
    `owner/repo`) — what the registry entry failed to point at."""


ToolIdentity.model_rebuild()


def tool_identities(record: dict) -> list[ToolIdentity]:
    """THE reader for `record["tool_identities"]` — the ToolIdentity analog of
    `shipped_binaries`. Every consumer (ENV.html, attestation, recipe) goes through here,
    so the disclosure has ONE definition read at every use (Rule 4). STRICT: raises
    `pydantic.ValidationError` on a record whose shape does not conform, so a record we
    cannot read is never rendered. Absent key ⇒ `[]` (records frozen before identity-to-
    disk existed are grandfathered, not backfilled — [[feedback-existing-installs-not-precious]])."""
    return [ToolIdentity.model_validate(t) for t in (record.get("tool_identities") or [])]


def record_is_gated(record: dict) -> bool:
    """THE reader for "is this EnvCache record a license-gated artifact?" (I13).

    Reads the canonical `license_gated`, falling back to the legacy `gated` key that
    older records carry on disk. Every consumer of "is this gated" goes through here
    so the two names can never drift apart — drifting apart is exactly how I13 stops
    firing on the authors'-image path.

    LIVES HERE, beside the other record readers, and not in `freeze` — because the
    consumer that matters most is the CONTRACT (`env_honesty._clause_license`), and
    `env_honesty` cannot import `freeze` (freeze imports it). A canonical reader
    parked behind that cycle leaves the contract with its own one-key copy, and a
    record carrying only the legacy `gated` key then passes I13 by default. A shared
    fact belongs in a leaf, or it is not actually shared."""
    if "license_gated" in record:
        return bool(record.get("license_gated"))
    return bool(record.get("gated", False))


#: Licence text that POSITIVELY ASSERTS a restriction. Deliberately short: every entry is a
#: phrase a packager wrote to warn you, not a guess about one they didn't. Calibrated
#: against real bioconda licence strings — these match exactly `novoalign`
#: ("Commercial (requires license for use)") and `sentieon` ("…; redistribution allowed"),
#: and nothing else.
_LICENSE_RESTRICTED = (
    r"commercial", r"proprietary", r"non-?free", r"non-?commercial", r"academic",
    r"all rights reserved", r"evaluation only", r"internal use only",
)

#: Licence identifiers we RECOGNISE as free/open. Word-boundary matched — a bare `mit`
#: substring lives inside "permitted", and `pd` inside dozens of words.
#:
#: Two entries carry an affix because the separator-less spellings are what registries
#: ACTUALLY publish, and a `\b` between letters and digits does not exist: the GPL family
#: is spelled five ways across bioconda's `bwa` (GPL3), `star` (GPLv3), `clustalo` and
#: `cd-hit` (GPLv2); `bsd` appears as `0BSD`. Both were measured landing in `unrecognized`
#: on a real 43-package prefix, which is harmless to the refusal but corrodes the coverage
#: line — an "unknown" bucket full of obviously-free licences is one readers learn to skip.
#: The self-named tail (`TCL`, `blessing`, `curl`, `bzip2-1.0.6`) came from that same
#: prefix. This list is not, and will not be, all of SPDX; what it does not know it says
#: it does not know.
_LICENSE_PERMISSIVE = (
    r"[0-9]*bsd", r"mit", r"apache", r"[ALG]?GPL[v]?[0-9.]*", r"mpl", r"mozilla", r"isc",
    r"zlib", r"artistic", r"unlicen[cs]e", r"public[- ]domain", r"ncbi-?pd", r"cc0",
    r"boost", r"epl", r"eclipse", r"open software licen[cs]e", r"osl", r"psf",
    r"python-2", r"cecill", r"wtfpl", r"sil ofl", r"postgres",
    r"tcl", r"blessing", r"curl", r"bzip2", r"libpng", r"openssl", r"ncurses", r"x11",
)

_LICENSE_RESTRICTED_RE = re.compile("|".join(_LICENSE_RESTRICTED), re.I)
_LICENSE_PERMISSIVE_RE = re.compile(
    r"\b(?:" + "|".join(_LICENSE_PERMISSIVE) + r")\b", re.I)


def license_disposition(license_text: str) -> str:
    """THE reader for "what does this licence string let us do?" — `restricted` |
    `permissive` | `unrecognized`. Pure; the one definition both the resolver (a
    registry's published licence) and the contract (a licence observed in the shipped
    image) read, so a tool cannot be commercial at freeze and free at resolve.

    THREE states, not two, and the third is the point. Rounding `unrecognized` up to
    `permissive` is how a gated artifact ships; rounding it down to `restricted` blocks
    every tool with a bespoke-but-fine licence. bioconda's `medaka` is the measured case:
    "Oxford Nanopore Technologies PLC. Public License Version 1.0" asserts no restriction
    and matches no OSI identifier, and the honest answer is that we do not know. Same
    shape as `data_pins`' `unverified` — a state that is STATED, never rounded.

    RESTRICTED WINS a tie: "GPL-3.0 with a commercial exception" names both, and the one
    that should reach a human is the restriction. An empty string is `unrecognized` —
    absence of a licence is missing evidence, never a grant."""
    text = (license_text or "").strip()
    if not text:
        return "unrecognized"
    if _LICENSE_RESTRICTED_RE.search(text):
        return "restricted"
    if _LICENSE_PERMISSIVE_RE.search(text):
        return "permissive"
    return "unrecognized"


def restricted_packages(record: dict) -> list[dict]:
    """Every package in an EnvCache record's SBOM whose OBSERVED licence asserts a
    restriction — [{name, version, license}], sorted. THE reader, so the contract, the
    ENV report and the attestation cannot each walk `resolved_packages` differently.

    Reads the licence the SBOM scan captured from the shipped image's own
    `conda-meta/*.json`, so this is an OBSERVATION of what was built, not a claim about
    what was asked for. Records frozen before the SBOM captured licences carry no
    `license` key at all and yield [] — grandfathered, which is why the contract reports
    coverage rather than treating an empty list as proof of freedom."""
    return _packages_where(record, "restricted")


def unrecognized_packages(record: dict) -> list[dict]:
    """The other half of the same walk: packages whose licence this codebase could not
    place. Kept BESIDE `restricted_packages` and not derived at the call site, because
    the contract states both in one breath — what it refused on, and what it could not
    speak for — and a coverage number computed somewhere else is how "nothing restricted"
    quietly becomes "everything is fine"."""
    return _packages_where(record, "unrecognized")


def _packages_where(record: dict, disposition: str) -> list[dict]:
    out = [{"name": p.get("name", ""), "version": p.get("version", ""),
            "license": str(p.get("license") or "")}
           for p in (record.get("resolved_packages") or [])
           if isinstance(p, dict)
           and license_disposition(str(p.get("license") or "")) == disposition]
    return sorted(out, key=lambda p: p["name"].lower())


class ContentAnchor(BaseModel):
    """What a shared file's bytes WERE when the pipeline was built.

    `build_pipeline` anchors every shared file a description names, and a production
    launch compares what it binds against those anchors (`data_pins`). An ANCHOR, not
    an observation: a claim about the past, written once and thereafter only ever
    compared against. Nothing refreshes it — a refresh would overwrite the pin moments
    before the check reads it and manufacture perfect agreement with itself.

    `extra="forbid"` and NO defaults, per the typed-record-seam rule: every field is
    required and `None` is a value the producer has to STATE. A directory has no single
    content hash, so it states `sha256=None` rather than inheriting an empty string that
    a reader could mistake for "hashed, and it was empty"."""
    model_config = ConfigDict(extra="forbid")

    kind:       Literal["file", "directory"]
    #: None when there is no single hash to take: a directory, or a file above
    #: ANCHOR_HASH_CAP_BYTES that we declined to read. Both are stated, not implied.
    sha256:     Optional[str]
    size_bytes: Optional[int]        # None iff kind == "directory"


#: Above this we record size + existence instead of reading the whole file. The one cap:
#: `data_pins.HASH_CAP_BYTES` is this value, so an artifact size-anchored at the build is
#: size-anchored at the launch, and two checks never disagree merely because one gave up
#: sooner.
ANCHOR_HASH_CAP_BYTES = 2 * 1024 ** 3

def frozen_image_ref(image: str, image_digest: str) -> str:
    """The handle a frozen image is run, inspected and saved by: a ref already pinned by
    digest (`repo@sha256:…`) as it is; otherwise the image id the record pins, which no
    later `docker tag`, rebuild or cleanup of a tag can move, as a tag can."""
    return image if "@sha256:" in (image or "") else (image_digest or image)


def sha256_file(path: Any) -> str:
    """THE streaming file hash — 1 MiB chunks, raises on an unreadable path.

    The ONE implementation — never a per-module copy of the loop: copies come
    to differ only in whether an OSError raises or becomes None, which is
    caller POLICY, not hashing. Cap policy stays with the CALLER (see ANCHOR_HASH_CAP_BYTES
    above — a cap inside the hasher would let two checks disagree merely
    because one gave up sooner)."""
    import hashlib
    h = hashlib.sha256()
    with Path(str(path)).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    """THE one hash of a text — utf-8, surrogates escaped so a captured stream hashes
    whatever it held."""
    import hashlib
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def short_digest(digest: Any, *, missing: str = "") -> str:
    """The first 12 hex characters of an `algo:hex` digest, for a label or a filename.
    Anything that is not an `algo:hex` digest is `missing`."""
    if not isinstance(digest, str) or ":" not in digest:
        return missing
    return digest.split(":", 1)[1][:12]


def human_size(n: Any) -> Optional[str]:
    """Bytes → a compact human string (`68.9 MB`). None passes through; a value that
    is not a number is returned as recorded."""
    if n is None:
        return None
    try:
        val = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024
    return str(n)


def anchor_for_path(path: Any) -> Optional[ContentAnchor]:
    """Observe `path` NOW and describe it as a ContentAnchor, or None if it is not there.

    The producer's half of the anchor contract. The comparer (`data_pins`) calls this too
    and diffs the result against what was recorded — so both sides see the same artifact
    through the same eyes, including the hash cap. Two implementations of "what are these
    bytes" is how a check ends up comparing a capped observation with an uncapped pin."""
    p = Path(str(path)).expanduser()
    try:
        if p.is_dir():
            return ContentAnchor(kind="directory", sha256=None, size_bytes=None)
        if not p.is_file():
            return None
        size = p.stat().st_size
        if size > ANCHOR_HASH_CAP_BYTES:
            return ContentAnchor(kind="file", sha256=None, size_bytes=size)
        return ContentAnchor(kind="file", sha256=sha256_file(p), size_bytes=size)
    except OSError:
        return None


#: The most files a family or a directory is listed for. A directory holding more is not
#: walked to its end (on a cluster the walk runs on a login node): it keeps no listing, and
#: a launch says it could not be compared.
LISTING_MAX_FILES = 2000


class FileListing(BaseModel):
    """What a family of files (a prefix) or a directory HELD, without reading a byte: how
    many files, their total size, and one checksum over every file's name and size. A
    file that was cut short, renamed, added or removed changes it; a file replaced by
    another of the same name and size does not, and nothing here claims otherwise."""
    model_config = ConfigDict(extra="forbid")

    files:       int
    total_bytes: int
    sha256:      str                 # of the lines `<name>\t<size>`, sorted by name


def listing_of(entries: Any) -> FileListing:
    """THE one listing checksum, over (name, size) pairs however they were observed (a
    walk on this machine, a `find` on a cluster), so two loci cannot spell it two ways."""
    rows = sorted(((str(n), int(s)) for n, s in entries), key=lambda e: e[0].encode("utf-8", "surrogateescape"))
    return FileListing(files=len(rows), total_bytes=sum(s for _, s in rows),
                       sha256=sha256_text("".join(f"{n}\t{s}\n" for n, s in rows)))


def listing_for_path(path: Any, *, family: bool = False) -> Optional[FileListing]:
    """List what is at `path` on this machine NOW. A `family` is every file named
    `<path>*` beside it (what a prefix parameter stages); otherwise `path` is a directory
    and the listing holds every file under it, named by its path inside it. A symbolic
    link is read through, as the tool that opens it reads through it: a link to a file
    is listed with that file's size and a link to a directory is entered (never one that
    leads back to a directory it is inside); a link to nothing is listed as itself.
    None when there are more than LISTING_MAX_FILES files or the path cannot be read;
    nothing there is an empty listing."""
    import glob
    import os
    p = str(Path(str(path)).expanduser())
    entries: list[tuple[str, int]] = []

    def add(name: str, full: str) -> None:
        if os.path.isfile(full):
            entries.append((name, os.stat(full).st_size))
        elif os.path.islink(full) and not os.path.exists(full):
            entries.append((name, os.lstat(full).st_size))

    def walk(top: str, inside: str, above: frozenset) -> bool:
        """False once there are more files than are listed."""
        real = os.path.realpath(top)
        if real in above:
            return True
        with os.scandir(top) as found:
            for entry in found:
                name = os.path.join(inside, entry.name)
                if entry.is_dir():
                    if not walk(entry.path, name, above | {real}):
                        return False
                else:
                    add(name, entry.path)
                if len(entries) > LISTING_MAX_FILES:
                    return False
        return True

    try:
        if family:
            for hit in glob.glob(glob.escape(p) + "*"):
                add(os.path.basename(hit), hit)
        elif os.path.isdir(p) and not walk(p, "", frozenset()):
            return None
    except OSError:
        return None
    return listing_of(entries) if len(entries) <= LISTING_MAX_FILES else None


class InstallStep(BaseModel):
    """One environment-install command in the pipeline build journey.

    Distinct from PipelineStep: install_steps record HOW the environment was
    built (conda create, conda install, BiocManager::install, remotes::install_github,
    apt-get install, downloading reference databases, etc.). Install success is
    captured by returncode==0 in `status`, and the functional check that the
    installed package actually works is captured separately in each
    PackageRecord's verify_command / verify_output.

    installed_packages records which package(s) this command installed, so the
    HTML report can show "command → packages installed" side-by-side."""
    model_config = ConfigDict(extra="allow")

    step:               int                   # 1-based; sequential within install_steps
    tool:               str                   # e.g. "conda", "R", "pip", "apt"
    subcommand:         Optional[str] = None  # e.g. "create", "install", "BiocManager::install"
    purpose:            Optional[str] = None
    command:            str
    installed_packages: list[dict[str, Any]] = []  # [{name, version, channel?}, ...]
    status:             Literal["installed", "failed", "skipped"] = "installed"
    returncode:         Optional[int] = None
    runtime_seconds:    Optional[float] = None

    @model_validator(mode="after")
    def _derive_status_from_returncode(self) -> "InstallStep":
        if self.returncode is not None:
            self.status = "installed" if self.returncode == 0 else "failed"
        return self


class ResourceUsage(BaseModel):
    """Observed resource consumption of one command `run_in_env` ran.

    The producer is env_manager._run_monitored, which samples the process with
    psutil while it runs. An observation of a real execution: the agent cannot
    supply one without bypassing the run primitive. A step that exited 0 must
    carry one (PipelineStep._rc0_has_resource_usage).
    """
    model_config = ConfigDict(extra="forbid")

    wall_seconds:    float
    peak_rss_mb:     float
    max_cpu_percent: float
    # How many polls fed the peaks; 0 means monitoring failed.
    sample_count:    Optional[int] = None
    peak_gpu_mb:     Optional[float] = None   # declared; no producer writes it


class StepInput(BaseModel):
    """One input file to a pipeline step.

    `references` captures files the input *opens at runtime*. A bare R / Python /
    bash script appears as a `path`, and the data files it reads (via system.file,
    open(), source(), etc.) go in `references`. Same shape works for a tool config
    that points at reference FASTAs, a workflow YAML that names other inputs, etc.

    `run_in_env` takes either a string (treated as path-only) or a dict; the
    PipelineStep validator coerces strings to StepInput(path=s).
    """
    model_config = ConfigDict(extra="forbid")

    path:       str
    references: list[str] = []


def is_path_like(s: Any) -> bool:
    """Is this string a filesystem path (vs a placeholder or a bare token)?

    The predicate the absolute-paths rule is scoped by: `{INPUT_VCF}` / `$HOME` /
    `<stdin>` are slots, `samtools` is a token, `out/x.bam` is a path. ONE
    reading — PipelineStep enforces absoluteness through this at construction."""
    if not isinstance(s, str) or not s:
        return False
    if s.startswith(("{", "$", "<")):
        return False   # placeholder
    if "/" not in s:
        return False   # bare token, not a path
    return True


def violates_absolute_rule(p: Any) -> bool:
    """True when a path-like string is RELATIVE — the one reading of the
    absoluteness rule. PipelineStep._paths_are_absolute enforces it at
    construction; `run_in_env` calls it PRE-FLIGHT on caller-supplied inputs,
    so a bad path refuses before the command executes instead of crashing
    record construction after the work is already done."""
    return is_path_like(p) and not p.startswith("/")


class PipelineStep(BaseModel):
    """One command `run_in_env` ran in a host conda env, recorded in an install
    draft's `pipeline_steps`.

    Distinct from InstallStep: an install step records how the environment was
    built; a pipeline step records a command run in it. Freeze reads each step's
    `command` (`freeze.env_mutating_pipeline_steps`) to learn whether one changed
    the env.

    `extra="forbid"`: `run_in_env` constructs through `produce`, and the draft's
    write funnel (`typed_nouns.check_draft`) validates every write against this
    model, so an undeclared key is a write-time error. Three rules hold at
    construction: `status` is derived from `returncode`, a step that exited 0
    carries the runtime monitor's `resource_usage`, and every input path is
    absolute."""
    model_config = ConfigDict(extra="forbid")

    step:            int                    # 1-based; the draft assigns it (see `produce`)
    tool:            str
    subcommand:      Optional[str] = None
    purpose:         Optional[str] = None
    command:         str
    # Derived from returncode by `_derive_status_from_returncode`; a value passed in
    # is overwritten.
    status:          Literal["validated", "failed"] = "validated"
    # Required: env_manager reports an exit code for every run (-1 when the spawn
    # itself failed). An optional rc would fall through to the "validated" default.
    returncode:      int
    inputs:          list[StepInput] = []   # files the caller declared the command consumes
    # The files the run's directory snapshot saw created or modified. None, not
    # `= []`: an empty-list default would state "produced nothing" for a record
    # that observed nothing.
    outputs:         Optional[list[str]] = None
    runtime_seconds: Optional[float] = None
    resource_usage:  Optional[ResourceUsage] = None   # observed wall / peak RSS / peak CPU

    @model_validator(mode="after")
    def _derive_status_from_returncode(self) -> "PipelineStep":
        self.status = "validated" if self.returncode == 0 else "failed"
        return self

    @model_validator(mode="after")
    def _rc0_has_resource_usage(self) -> "PipelineStep":
        """A step that exited 0 must carry the runtime monitor's observation;
        without it the step's cost could be written by anyone."""
        if self.returncode == 0 and self.resource_usage is None:
            raise ValueError(
                "a pipeline_step with returncode=0 must record resource_usage — "
                "run_in_env's runtime monitor observes it on every run")
        return self

    @model_validator(mode="after")
    def _paths_are_absolute(self) -> "PipelineStep":
        """Relative input paths depend on the recorder's CWD and do not reproduce.
        Scoped by is_path_like — placeholders and bare tokens pass through."""
        offenders = [i.path for i in self.inputs if violates_absolute_rule(i.path)]
        if offenders:
            raise ValueError(
                f"pipeline_step paths must be absolute (relative paths depend on "
                f"the recorder's CWD and don't reproduce): inputs: {offenders}")
        return self

    @field_validator("inputs", mode="before")
    @classmethod
    def _coerce_inputs(cls, v: Any) -> Any:
        """Accept either ['foo.R', ...] or [{path, references}, ...] from the wire."""
        if not isinstance(v, list):
            return v
        out: list[Any] = []
        for item in v:
            if isinstance(item, str):
                out.append({"path": item, "references": []})
            else:
                out.append(item)
        return out

    @classmethod
    def produce(cls, **fields) -> dict:
        """A validated draft record, for `run_in_env`. `step` is OMITTED on
        purpose: the funnel owns numbering (PipelineState._add_to_step_list
        assigns and re-numbers on smart-replace), so the producer cannot know it —
        it is validated here with a placeholder, stripped from the dump, and
        re-validated with the real number at the enforced write gate."""
        rec = cls.model_validate({"step": 0, **fields})
        out = rec.model_dump(exclude_none=True)
        out.pop("step")
        return out


#: Shell words that set the stage without naming the work — a step whose command
#: begins `mkdir -p out && samtools flagstat …` is a samtools step, and titling it
#: "mkdir" names the least important token on the line. Shell vocabulary,
#: not tool vocabulary: adding a bioinformatics tool name here would be the
#: tool-specific-code rule violation, and none is needed. Two classes because they
#: skip differently: a WRAPPER's argument IS the real command (`time -v tool run`),
#: a terminal builtin's arguments are not (`mkdir -p out`).
_SHELL_PRELUDE = frozenset({
    "mkdir", "cd", "set", "export", "touch", "true", "echo",
    "ulimit", "umask", "source", ".",
})
_SHELL_WRAPPERS = frozenset({"time", "nice", "env", "ionice", "stdbuf"})
#: Wrapper flags whose VALUE is a separate token (`nice -n 10 samtools …`) — the
#: value must be skipped with its flag or it becomes the "tool" ("10"). Flags not
#: listed take no separate value (`time -v`, `stdbuf -oL`), so only their own
#: token is dropped — which is what keeps `time -v STAR …` landing on STAR.
_WRAPPER_VALUE_FLAGS = {
    "nice": {"-n"}, "ionice": {"-c", "-n"}, "env": {"-u", "-C", "-S"},
    "stdbuf": {"-i", "-o", "-e"}, "time": {"-f", "-o"},
}


def default_step_tool(command: str) -> str:
    """The tool a command runs — THE one reading, for the step `run_in_env` records
    when its caller named no tool, a pipeline stage's title (`pipeline_description`)
    and the evidence check's command word (`env_honesty`).

    The command's bare first token is not the answer: it titles a
    `mkdir -p … && samtools flagstat …` step "mkdir", naming shell plumbing.
    Walk the &&/;/| segments: unwrap wrapper commands (their argument
    is the real command, minus the wrapper's own flags and flag values), skip
    VAR=value assignments, and return the first command word that is not
    stage-setting shell. When a segment never reaches a command word (prelude
    only, or a bare wrapper), fall back to the segment's own first token, which
    at least states the truth of a command that really is only `mkdir`."""
    def _drop_assignments(toks: list) -> None:
        while toks and "=" in toks[0] and not toks[0].startswith(("=", "/")):
            toks.pop(0)

    first = ""
    for seg in re.split(r"[;|&]+", command or ""):
        toks = seg.split()
        _drop_assignments(toks)
        if toks:
            first = first or toks[0]        # the honest fallback, pre-unwrap
        while toks and toks[0].rsplit("/", 1)[-1] in _SHELL_WRAPPERS:
            wrapper = toks.pop(0).rsplit("/", 1)[-1]
            value_flags = _WRAPPER_VALUE_FLAGS.get(wrapper, set())
            while toks and toks[0].startswith("-"):
                flag = toks.pop(0)
                if flag in value_flags and toks:
                    toks.pop(0)                           # the flag's value
            _drop_assignments(toks)                       # env VAR=… cmd
        if not toks:
            continue
        if toks[0].rsplit("/", 1)[-1] not in _SHELL_PRELUDE:
            return toks[0]
    return first


# ---------------------------------------------------------------------------
# A record's placeholders — THE one spelling.
#
# A pipeline record names the variable parts of a command as `{UPPER_SNAKE}`
# placeholders, the upper case of the names its description declares. The record
# builder, the Nextflow generator, the page and the proof import the regex from HERE.
# ---------------------------------------------------------------------------

#: A placeholder: `{NAME}` with NAME in UPPER_SNAKE (`{READS}`, `{GTF}`, `{CPUS}`).
SLOT_RE = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")


def slots_in(text: str) -> list[str]:
    """Every placeholder in `text`, first-occurrence order, no duplicates."""
    seen: list[str] = []
    for m in SLOT_RE.finditer(text or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen
