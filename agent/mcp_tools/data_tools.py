"""data_tools — test data + reference data + the autonomous install brief.

What gets ACQUIRED (test_data, reference databases, phenopackets, raw pod5),
what's AVAILABLE (list_available_resources), and what to feed an autonomous
installer (install_pipeline_brief).

phenopacket_to_vcf lives here too — it materializes a VCF from registered
phenopacket metadata, the synthetic-test-data shortcut for VEP / Exomiser
pipelines.
"""
from __future__ import annotations

import json
import shlex
import time
from pathlib import Path

# IMPORT-BINDING: see workflow_tools.py — singletons go through `_ms.X`
# so test monkeypatching on mcp_server reaches us.
from agent import mcp_server as _ms
from agent.mcp_server import mcp  # FastMCP app, never monkeypatched
from agent.skills import tool_surface as _tool_surface
from agent.skills import workspace as _workspace
from agent.skills.outcomes import proven, refused
#: Beside a downloaded reference: `{name, version, url, description}` as the download was asked for.
SOURCE_RECORD_SUFFIX = ".source.json"

# The archives download_reference_database unpacks when `extract` is set.
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")


@mcp.tool()
def download_reference_database(
    name: str,
    url: str,
    local_path: str = "",
    version: str = "",
    description: str = "",
    extract: bool = True,
    compute_env: str = "",
    remote_dir: str = "",
    slurm: dict = {},
) -> dict:
    """Download a reference database (a genome, an annotation, a public database).

    DEFAULT (compute_env=""): download to THIS machine, at `local_path` when given,
    else into the local common-data zone, `<workspace>/common_data/<name>/`. The
    download runs as a background job: the call returns a `job_id` at once and
    `check_job(job_id)` says when it is done. The sha256 of the bytes the URL
    served is written beside the file as `<local_path>.source.sha256`, and
    `<local_path>.source.json` records the name, version and URL, so a pipeline
    built on the file can say where it came from.

    DIRECTED TO CLUSTER (compute_env set): render a SIMPLE resumable SLURM script
    and `sbatch` it on that env, so the COMPUTE node pulls the bytes (the head
    node stays clean — never scp/curl a huge DB through it). Lands in the env's
    common_data zone by default (`<common_data>/<name>/`); `remote_dir` overrides
    (must stay under common_data). `slurm` is the per-job resource request
    ({time,mem,cpus,...}; defaults to a generous 1-day walltime). Submit-and-
    document: returns the job_id immediately (a gnomAD/VEP-cache download runs for
    hours) + writes a findable manifest. Poll with cluster_job_status.
    `local_path` is ignored in this mode.

    extract=True: if `url` ends in .zip / .tar.gz / .tar, unpack in place.
    extract=False: just download the file.

    A reference you BUILD here (an aligner index, an annotation cut to one
    chromosome) is made with `run_command(out_dir=<a directory under common_data>)`
    and named by its path in the pipeline description; nothing is registered.
    """
    if not (name or "").strip():
        return refused("data.download_db_missing_args", success=False,
                       error="`name` is empty: every reference database is recorded by name")
    if not (url or "").strip():
        return refused("data.download_db_missing_args", success=False,
                       error="`url` is empty: pass the address to download from")

    # Directed to the cluster → the resumable-SLURM-download path.
    if (compute_env or "").strip():
        from agent.skills import acquire_data
        return acquire_data.acquire_to_cluster(
            name=name, url=url, compute_env=compute_env,
            remote_dir=remote_dir, slurm=(slurm or None),
            version=version, description=description,
            extract=extract)

    # A local download lands in the local common-data zone unless the caller says
    # where — the same place a cluster download lands on its env. An archive that is
    # unpacked is recorded by the directory it unpacks into, named after the archive
    # without its suffix; the archive itself is downloaded beside that directory.
    if not (local_path or "").strip():
        filename = url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0] or name
        stem = filename
        for suffix in _ARCHIVE_SUFFIXES:
            if extract and url.endswith(suffix):
                stem = filename[: -len(suffix)] or name
                break
        local_path = str(_workspace.common_data_dir() / name / stem)

    target = Path(local_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    # sha256 anchor: hash the ARTIFACT THE URL SERVED (the archive, or the file
    # itself when not extracting) into a sidecar next to local_path, BEFORE the
    # archive is removed. This is the reproducibility anchor — a bundle named
    # "vep_cache_111_hg38" is not self-verifying; the URL can serve different
    # bytes over time. The portable hasher works on both Linux (sha256sum) and
    # macOS (shasum -a256). The provenance record beside it is written last, so
    # it exists only for a download that finished.
    # `--fail`: an HTTP error page is not the artifact — a 404 ends the chain with
    # curl's own error and leaves no file to hash, unpack or resume onto.
    q = shlex.quote
    sidecar = f"{target}.source.sha256"
    def _hash_into_sidecar(artifact: str) -> str:
        return (f"( sha256sum {q(artifact)} 2>/dev/null || shasum -a 256 {q(artifact)} ) "
                f"| awk '{{print $1}}' > {q(sidecar)}")

    if extract and url.endswith(".zip"):
        # Download to a sibling .zip, unpack into local_path, remove the zip.
        zip_path = target.parent / Path(url).name
        cmd = (
            f"curl -L --fail --progress-bar -C - -o {q(str(zip_path))} {q(url)} "
            f"&& {_hash_into_sidecar(str(zip_path))} "
            f"&& mkdir -p {q(str(target))} "
            f"&& unzip -o {q(str(zip_path))} -d {q(str(target.parent))} "
            f"&& rm {q(str(zip_path))}"
        )
    elif extract and (url.endswith(".tar.gz") or url.endswith(".tgz")):
        tar_path = target.parent / Path(url).name
        cmd = (
            f"curl -L --fail --progress-bar -C - -o {q(str(tar_path))} {q(url)} "
            f"&& {_hash_into_sidecar(str(tar_path))} "
            f"&& mkdir -p {q(str(target))} "
            f"&& tar -xzf {q(str(tar_path))} -C {q(str(target))} "
            f"&& rm {q(str(tar_path))}"
        )
    elif extract and url.endswith(".tar"):
        tar_path = target.parent / Path(url).name
        cmd = (
            f"curl -L --fail --progress-bar -C - -o {q(str(tar_path))} {q(url)} "
            f"&& {_hash_into_sidecar(str(tar_path))} "
            f"&& mkdir -p {q(str(target))} "
            f"&& tar -xf {q(str(tar_path))} -C {q(str(target))} "
            f"&& rm {q(str(tar_path))}"
        )
    else:
        cmd = (
            f"curl -L --fail --progress-bar -C - -o {q(str(target))} {q(url)} "
            f"&& {_hash_into_sidecar(str(target))}"
        )

    source = json.dumps({"name": name, "version": version or "unknown", "url": url,
                         "description": description or None}, sort_keys=True)
    cmd += f" && printf '%s\\n' {q(source)} > {q(str(target) + SOURCE_RECORD_SUFFIX)}"

    job = _ms._job_manager.start(cmd, job_id=f"refdb_{name}_{int(time.time())}",
                                 tool="download_reference_database")
    return proven(
        "data.refdb_download_started",
        job_id=job.get("job_id"),
        status_path=job.get("status_path"),
        log_path=job.get("log_path"),
        local_path=str(target),
        name=name,
        url=url,
        command=cmd,
        note="Use check_job(job_id) to monitor; the file is whole once the job has finished.",
    )


@mcp.tool()
def acquire_reference_via_recipe(
    name: str,
    compute_env: str,
    recipe_path: str = "",
    freeze_request_key: str = "",
    command: str = "",
    versions: list = [],
    bundle_version: str = "",
    description: str = "",
    remote_dir: str = "",
    slurm: dict = {},
    mask_tools: list = ["tmux"],
) -> dict:
    """Run a TOOL'S OWN reference-data acquisition recipe on a compute node.

    When a tool ships its own data-gathering script (a `large_files/gather_files.sh`,
    a `download_reference_data.sh`, …) — USE IT, don't re-implement its URL list.
    A real gather script also does decompression, chr-renames, and format
    conversion (echtvar/tabix/faidx) that a transcribed list silently drops,
    drifting from the tool's recommended pipeline. This primitive uploads the
    tool's recipe verbatim, wraps it in a resumable SLURM runner that (a) runs it
    head-node-safe on a COMPUTE node into the env's common_data zone, (b) forces
    the recipe's NON-INTERACTIVE path by masking interactive-only tools
    (`mask_tools`, default tmux — a download-manager recipe re-execs into a
    detached tmux server SLURM would kill), and (c) hashes every produced file for
    provenance. Submit-and-document: returns the job_id immediately (a full bundle
    is tens of GB / hours) + a findable manifest. Poll cluster_job_status.

    `recipe_path` = the tool's script on the agent machine (e.g. from its cloned
    repo). `versions` = the agent-read per-file version manifest,
    [{filename, url, version, note?}] with the FINAL produced filenames — recorded
    in the manifest (the reproducibility + citation record; every reference must
    carry its version). Lands in `<common_data>/<name>/` by default (`remote_dir`
    overrides, must stay under common_data).

    A step that runs INSIDE a frozen image takes `freeze_request_key` + `command`
    instead of `recipe_path`: a tool's own setup script in its container, or a
    reference BUILT from a file already on the cluster (an aligner index:
    `command="bwa index -p chr22 <common_data>/chr22_hg38/chr22.fa.gz"`). The
    recipe is then `command` run in that frozen env's staged .sif
    (stage_apptainer_image first), in the bundle directory. Of the cluster's
    files the image sees the bundle directory, which it writes, and the env's
    common-data zone, read-only: a file the command reads is named by its path
    in that zone, fetched there (`download_reference_database(…, compute_env=…)`)
    or uploaded there first. A command naming a path under the scratch,
    container or pipelines zone or a project directory is refused
    (`acquire.command_names_unseen_path`): the image cannot see it. Every
    produced file is hashed, at any depth.
    """
    if not (name or "").strip() or not (compute_env or "").strip():
        return refused("data.recipe_missing_args", success=False,
                       error="name and compute_env are required")
    from agent.skills import acquire_data
    return acquire_data.acquire_via_recipe(
        name=name, recipe_local_path=recipe_path, compute_env=compute_env,
        freeze_request_key=freeze_request_key, command=command,
        versions=list(versions or []), remote_dir=remote_dir,
        slurm=(slurm or None), mask_tools=tuple(mask_tools or ()),
        bundle_version=bundle_version, description=description)


@mcp.tool()
def list_available_resources(resource_type: str = "both") -> dict:
    """List genomes and/or test datasets on disk.
    resource_type: 'genomes' | 'test_data' | 'both'"""
    return _ms._list_resources({"resource_type": resource_type}, _ms.config)


@mcp.tool()
def add_core_test_data(
    accession: str,
    assay_type: str,
    end_type: str = "paired_end",
    genome_build: str = "hg38",
    sample: str = "",
    subset: str = "10K",
    platform: str = "illumina",
    source_url: str = "",
    source_url_r2: str = "",
) -> dict:
    """Stream-download and register a new sequencing dataset.
    assay_type:   exome | wgs | rnaseq | chipseq | atacseq | hic | amplicon | wgbs | ont_wgs | pacbio_hifi | direct_rna | isoseq | fiberseq
    platform:     illumina (default) | ont | pacbio_hifi | pacbio_isoseq | pacbio_fiberseq
    subset:       500 | 1K | 10K (default) | 50K | 100K | 500K | 1M  — use 500 for long-read platforms
    source_url:   override EBI URL builder (e.g. NCBI FTP, S3). For paired-end also supply source_url_r2."""
    return _ms._add_core_test_data(
        _ms.config, accession, assay_type,
        end_type=end_type, genome_build=genome_build,
        sample=sample, subset=subset, platform=platform,
        source_url=source_url, source_url_r2=source_url_r2,
    )


@mcp.tool()
def add_core_pod5_data(
    accession: str,
    sample: str,
    source_url: str,
    assay_type: str = "ont_wgs",
    platform: str = "ont",
    chemistry: str = "",
    flowcell: str = "",
    kit: str = "",
    suggested_model: str = "",
    expected_sha256: str = "",
    expected_size: int = 0,
    genome_build: str = "hg38",
) -> dict:
    """Download a raw nanopore pod5 file into core_test_data and register it.

    Pod5 files are binary Apache Arrow (not subsettable like gzipped FASTQ) —
    the whole file is fetched, sha256-anchored against `expected_sha256`
    when supplied, and recorded with nanopore-specific metadata
    (chemistry, flowcell, kit, suggested_model) on the SampleMeta sidecar
    so downstream basecaller pipelines (dorado, bonito, remora) pick the
    right base + modbase models without re-probing.

    Idempotent: skips download if the file is present and (sha256 OR size)
    matches the declared anchor. Methylation/base-mod model selection
    (5mC / 6mA / etc.) is derived from `chemistry` + the basecaller's
    paired-model registry at pipeline-build time — no pre-declared list."""
    return _ms._add_core_pod5_data(
        _ms.config,
        accession=accession,
        sample=sample,
        source_url=source_url,
        assay_type=assay_type,
        platform=platform,
        chemistry=chemistry,
        flowcell=flowcell,
        kit=kit,
        suggested_model=suggested_model,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        genome_build=genome_build,
    )


@mcp.tool()
def add_phenopacket(
    source_url: str,
    genome_build: str = "hg38",
) -> dict:
    """Download and register a GA4GH phenopacket JSON into core_test_data.

    The phenopacket ID, subject, HPO terms, diseases, genes, and variants are
    all extracted from the JSON itself via PhenopacketMeta.from_phenopacket() —
    nothing is supplied manually.  Idempotent: re-running refreshes the sidecar.

    source_url:   direct URL to a phenopacket JSON file (GitHub raw, HTTP, etc.)
    genome_build: target core_test_data directory, e.g. hg38 (default)"""
    return _ms._add_phenopacket(_ms.config, source_url=source_url, genome_build=genome_build)


@mcp.tool()
def phenopacket_to_vcf(
    phenopacket_id: str,
    output_vcf: str,
    genome_build: str = "hg38",
) -> dict:
    """Materialise a single-sample VCF from a registered phenopacket's variant block.

    Use this in Exomiser / variant-annotator pipelines where the test VCF should
    contain the exact variant(s) recorded in the phenopacket — no hand-written
    VCF synthesis required. Reads {data_dir}/core_test_data_{genome_build}/
    phenopackets/{phenopacket_id}_meta.yaml; writes a VCFv4.2 file to output_vcf.

    Inputs:
      phenopacket_id: as registered by add_phenopacket (PMID_30315159_Patient_N, …)
      output_vcf:     absolute path to write the VCF
      genome_build:   defaults to hg38

    Output keys: success, phenopacket_id, sample_id, output_vcf, num_variants,
                 contigs, genome_assembly.
    On failure: {success: false, error}. Phenotype-only phenopackets (no variant
    block) cannot be materialised — this is surfaced as a clear error rather than
    silently producing an empty VCF. The VCF sample name is the phenopacket's
    subject id VERBATIM (tools like Exomiser cross-check the two); a
    `sample_id_note` in the result means the id carried characters the VCF sample
    column cannot hold and was rewritten.
    """
    return _ms._phenopacket_to_vcf(
        _ms.config, phenopacket_id=phenopacket_id,
        output_vcf=output_vcf, genome_build=genome_build,
    )


#: PRACTICAL notes for the brief's primitive list — the operational detail the routing
#: table deliberately does not carry (which flag to pass, which trap it avoids). Keyed by
#: tool name; MEMBERSHIP comes from `tool_surface.REGISTRY`, so a primitive with no note
#: still appears, and `tests/test_invariants.py` asserts every key here is a registered
#: primitive so a note cannot outlive its tool.
_PRIMITIVE_NOTES = {
    "resolve_tool": "START HERE when unsure which tier — ranks the install tiers for one "
                    "tool and returns the concrete install_call. Query-only",
    "install_conda_packages": "bioconda / conda-forge / defaults. Prefer this — a clean "
                              "conda package ships as a BioContainer freeze ADOPTS by digest",
    "install_r_package": "source=cran|bioconductor|github:owner/repo. Handles library "
                         "isolation + load-or-die; pass functional_check so validated "
                         "means RAN, not merely imported",
    "install_pip_package": "handles import verification",
    "install_jar_tool": "java_version=… — JAR download + `java -jar` wrapper. Pass "
                        "java_version when the tool needs a specific JRE (Exomiser 14+ "
                        "wants 21); the shipped image otherwise gets apt's default, Java 17",
    "install_git_repo": "clone-and-run repos that aren't packages. Clones into "
                        "{env}/share/{tool}, pins the commit SHA, optional build + smoke "
                        "verify; sets install_method.type=source. PIN `ref` — a bare "
                        "default branch drifts",
    "install_release_binary": "precompiled static binaries; a sha256 mismatch is a hard fail",
    "freeze_from_image": "the authors' OWN published image — route here from resolve_tool's "
                         "author_image tier rather than reconstructing what they already ship",
    "build_env_from_authors_recipe": "clone at a pinned ref, docker build their Dockerfile, "
                                     "freeze that. Route here from the authors_recipe tier",
    "download_reference_database": "a background download with the sha256 of what the URL "
                                   "served beside it. Set compute_env to make a compute "
                                   "node pull it straight onto the cluster",
    "acquire_reference_via_recipe": "run the tool's OWN gather script on a compute node; "
                                    "sha256-sidecars everything it produces",
    "run_command": "one command line inside a frozen env's image, on real files — how each "
                   "stage's command is worked out and how a reference is built",
    "build_pipeline": "the written description → a Nextflow directory, run once over the "
                      "description's example rows before it is kept",
    "phenopacket_to_vcf": "materialize a VCF from a registered phenopacket",
    "list_installed_pipelines": "what is ALREADY built here — ask BEFORE solving a tool again",
    "list_available_resources": "what data is already on disk — the only enumerator of "
                                "reference-genome paths and phenopacket ids",
    "verify_env_recipe": "does the recipe actually rebuild? What it can prove depends on "
                         "the build_method, and it says which rather than pretending",
}


@mcp.tool()
def install_pipeline_brief(name: str, version: str = "", hints: dict = {}) -> dict:
    """Return the install brief for `name` — the structured prompt a downstream
    autonomous agent should follow to install this tool end-to-end.

    This is the substrate for fully-autonomous installs. You (the interactive
    Claude) call this to get the canonical instructions; a subagent or batch
    runner can also pull this brief and execute it without human supervision.
    The brief enumerates the guarantees the frozen environment must meet and
    the primitives the agent should compose to meet them. No per-tool prose
    — the brief is short and the same shape for every tool.

    Returns: {pipeline_name, version, hints, invariants, primitives, protocol}.
    """
    from agent.skills import env_honesty as _honesty
    # DERIVED from the guarantee list: a hand-written roster inside a brief handed to
    # an autonomous subagent drifts, and the agent then plans against guarantees that
    # do not exist.
    invariants = [f"{name}: {statement}" for name, statement in _honesty.LAYER1_GUARANTEES]
    # Membership comes from the registry so a new primitive appears here the day it is
    # positioned; _PRIMITIVE_NOTES adds only the practical hint the routing table does
    # not carry.
    primitives = [
        f"{t}: {_PRIMITIVE_NOTES[t]}" if t in _PRIMITIVE_NOTES else t
        for t in _tool_surface.positioned(_tool_surface.PRIMITIVE)
    ]
    protocol = [
        "1. resolve_tool(tool, github_repo=…) — which route installs it; pin a release, tag or commit.",
        "2. A clean conda package: freeze(env_name, tools=[…], evidence={tool: command}) alone. Anything else: start_pipeline(pipeline_name) for a pipeline_id, the install_* primitives with that pipeline_id, then freeze(env_name, tools, pipeline_id=…). The authors' image or Dockerfile: freeze_from_image / build_env_from_authors_recipe. Evidence must RUN the tool.",
        "3. run_command(env, command, values={…}) — run the tool's real command on real files inside the frozen image until it does what is wanted; build any reference it needs the same way, with out_dir under the common-data zone.",
        "4. build_pipeline(description) — the stages' command lines, the example rows and what is published, written down once; the server generates the Nextflow directory and runs it over the example rows before keeping it.",
    ]
    return {
        "pipeline_name": name,
        "version":       version or "latest",
        "hints":         hints,
        "invariants":    invariants,
        "primitives":    primitives,
        "protocol":      protocol,
        "note": (
            "This brief is the whole protocol — no per-tool prose. freeze() machine-verifies "
            "the environment IN the shipped image and build_pipeline() machine-verifies the "
            "pipeline by running it — neither writes a fake-able artifact."
        ),
    }
