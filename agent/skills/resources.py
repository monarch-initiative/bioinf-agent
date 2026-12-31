"""
Resource listing utilities — manifests and what is built.

Read the on-disk genome / test-data manifests, and the two layers of built
artifacts (frozen envs from the EnvCache + the pipelines built on them), into
structured dicts for the MCP tools list_available_resources and
list_installed_pipelines.
"""

from agent.models.core_data import record_is_gated as _record_is_gated
from agent.skills.env_honesty import ASSURANCE as _ASSURANCE
from agent.skills.pipeline_record import RECORD_FILENAME, load_pipeline_record

import yaml
from agent.skills import workspace


def list_resources(inputs: dict, config: dict) -> dict:
    """
    Read core_test_data manifests and return structured resource info.

    inputs["resource_type"]: "genomes" | "test_data" | "both"
    Reads the resources zone (`workspace.resources_root()`); `config` carries
    no artifact locations.
    """
    resource_type = inputs["resource_type"]
    result: dict = {}
    data_dir = workspace.resources_root()

    genomes = []
    test_data = []

    for core_dir in sorted(data_dir.glob("core_test_data_*")):
        manifest_path = core_dir / "manifest.yaml"
        if not manifest_path.exists():
            continue
        with open(manifest_path) as f:
            m = yaml.safe_load(f) or {}

        build = m.get("genome_build", core_dir.name.replace("core_test_data_", ""))
        chrom = m.get("chromosome_subset", "")

        if resource_type in ("genomes", "both"):
            ginfo = m.get("genome") or {}
            # A `genome:` block with no `fasta:` declares nothing — and `core_dir / ""`
            # is the core dir itself, which exists, so an entry built from it would
            # report `available: True` for a genome that is not there.
            if ginfo.get("fasta"):
                fasta = core_dir / ginfo["fasta"]
                fai = core_dir / ginfo["fai"] if ginfo.get("fai") else None
                genomes.append({
                    "id": f"{build}_{chrom}" if chrom else build,
                    "build": build,
                    "chromosome_subset": chrom,
                    "fasta": str(fasta),
                    # The FASTA's own index. Absent from the manifest ⇒ None, never a
                    # path we made up.
                    "fai": str(fai) if fai else None,
                    "available": fasta.exists(),
                    "indexes": list(ginfo.get("indexes", {}).keys()),
                    "core_dir": str(core_dir),
                })

        if resource_type in ("test_data", "both"):
            # Sequencing data. The directory tree (short_read/{end_or_platform}/{assay_type}/)
            # is just for organization — the authoritative read_type/end_type/assay_type/
            # platform values live on each per-sample record.  Long-read entries use the
            # platform name (pacbio/ont) in the directory slot where short-read uses
            # end_type, so reading from the per-sample record is the only correct path.
            for _read_type_key, level2 in m.get("sequencing_data", {}).items():
                if not isinstance(level2, dict):
                    continue
                for _level2_key, level3 in level2.items():
                    if not isinstance(level3, dict):
                        continue
                    for _level3_key, samples in level3.items():
                        if not isinstance(samples, list):
                            continue
                        for smp in samples:
                            for subset, sinfo in smp.get("subsets", {}).items():
                                if not isinstance(sinfo, dict):
                                    continue
                                r1 = core_dir / sinfo["r1"] if sinfo.get("r1") else None
                                test_data.append({
                                    "id": f"{build}_{smp.get('assay_type','')}_{smp.get('accession', '')}_{subset}",
                                    "genome_build": build,
                                    "read_type": smp.get("read_type", ""),
                                    "end_type":  smp.get("end_type", ""),
                                    "assay_type": smp.get("assay_type", ""),
                                    "platform":  smp.get("platform", ""),
                                    "sample": smp.get("sample", ""),
                                    "accession": smp.get("accession", ""),
                                    "subset": subset,
                                    "num_reads": sinfo.get("num_reads"),
                                    "available": sinfo.get("available", False) and (r1.exists() if r1 else False),
                                    "r1": str(core_dir / sinfo["r1"]) if sinfo.get("r1") else None,
                                    "r2": str(core_dir / sinfo["r2"]) if sinfo.get("r2") else None,
                                    # Pod5 / nanopore raw-signal metadata (defaults to "fastq" /
                                    # None on conventional entries). Surfaced so
                                    # basecaller pipelines can route by file_format
                                    # / chemistry / suggested_model.
                                    "file_format":     smp.get("file_format", "fastq"),
                                    # Pod5 / nanopore fields ride only when the manifest states them.
                                    **{k: smp[k] for k in ("chemistry", "flowcell", "kit", "suggested_model")
                                       if smp.get(k) is not None},
                                    "core_dir": str(core_dir),
                                })

            # Phenopackets
            for pk in m.get("phenopackets", []):
                if not isinstance(pk, dict):
                    continue
                test_data.append({
                    "id":              f"{build}_phenopacket_{pk.get('phenopacket_id', '')}",
                    "genome_build":    build,
                    "type":            "phenopacket",
                    "phenopacket_id":  pk.get("phenopacket_id", ""),
                    "subject_id":      pk.get("subject_id", ""),
                    "sex":             pk.get("sex"),
                    "genes":           pk.get("genes", []),
                    "diseases":        pk.get("diseases", []),
                    "hpo_terms":       pk.get("hpo_terms", []),
                    "variants":        pk.get("variants", []),
                    "genome_assembly": pk.get("genome_assembly", ""),
                    "available":       pk.get("available", False),
                    "file":            str(core_dir / pk["file"]) if pk.get("file") else None,
                    "source_url":      pk.get("source_url", ""),
                    "core_dir":        str(core_dir),
                })

            # Pipeline outputs
            for pipeline_name, pout in m.get("pipeline_outputs", {}).items():
                if not isinstance(pout, dict):
                    continue
                for sample_key, sout in pout.get("samples", {}).items():
                    if not isinstance(sout, dict):
                        continue
                    files = [
                        {
                            "path": str(core_dir / f["path"]),
                            "type": f.get("type"),
                            "exists": (core_dir / f["path"]).exists(),
                        }
                        for f in sout.get("files", [])
                    ]
                    test_data.append({
                        "id": f"{build}_pipeline_output_{pipeline_name}_{sample_key}",
                        "genome_build": build,
                        "type": "pipeline_output",
                        "pipeline": pipeline_name,
                        "sample": sample_key,
                        "upstream_pipelines": pout.get("upstream_pipelines", []),
                        "available": pout.get("available", False),
                        "files": files,
                        "provenance": str(core_dir / sout["provenance"]) if sout.get("provenance") else None,
                        "core_dir": str(core_dir),
                    })

    if resource_type in ("genomes", "both"):
        result["genomes"] = genomes
    if resource_type in ("test_data", "both"):
        result["test_data"] = test_data

    return result


def _semantic_versions(record: dict) -> list[dict]:
    """The REQUESTED tools with human-readable semantic versions — the string a user
    cites in a paper. Never image/build hashes.

    Each entry: `{tool, requested, installed, version, diverges}`.
      - `installed` is OBSERVED (via `_resolved_version` — the shared definition the
        ENV report also uses), or None = unrecorded.
      - `requested` is what the user asked for (or None if unpinned).
      - `version` == `installed`, duplicated for readers that key on `version`.
      - `diverges` flags requested ≠ installed (the shared divergence check).

    Never fork `_resolved_version` or read only its first rung (the SBOM): the SBOM
    cannot see a tool installed outside the package manager (a source-compiled binary
    carries no metadata anywhere), so a SBOM-only read is structurally blind on exactly
    the long-tail tiers this project prefers — one fact, two readings, disagreeing.
    Rule 4: one definition, read at every use.

    `installed` must NEVER fall back to the requested/pinned version: a
    `resolved or pinned or None` chain prints the REQUESTED version under the key a
    reader treats as installed. When nothing observed the real thing, `installed` is
    None; absence is a fact about our record, not a version to fabricate. The
    requested value lives in its OWN key.
    """
    from agent.skills.env_report_helpers import (
        _pkg_index, _resolved_version, _verif_index, requested_versions,
        versions_diverge)

    pidx = _pkg_index(record.get("resolved_packages") or [])
    vidx = _verif_index(record.get("verifications") or [])
    shipped = record.get("shipped_binaries") or []
    req = requested_versions(record)
    out = []
    for spec in (record.get("requested_tools") or []):
        name = str(spec).split("=")[0].strip()
        if not name:
            continue
        requested = (req.get(name) or req.get(str(spec).strip())
                     or (str(spec).split("=", 1)[1].strip() if "=" in str(spec) else ""))
        installed = _resolved_version(name, pidx.get(name.lower()),
                                      vidx.get(name.lower()), shipped) or None
        out.append({
            "tool": name,
            "requested": requested or None,
            "installed": installed,
            "version": installed,          # back-compat alias for `installed`
            "diverges": versions_diverge(requested, installed or ""),
        })
    return out


def _compact_tools(tools: list[dict]) -> list:
    """The tools of one env, as short as honesty allows.

    `{tool, requested, installed, version, diverges}` per tool is 117 tokens for a
    5-tool env, and `version` is a pure back-compat alias of `installed`. In the common
    case (nothing diverged, or nothing observed) the whole row collapses to one string.

    The DIVERGENCE never collapses. When requested and installed disagree, the full
    record is emitted — that flag is the whole point of the row, and shrinking a payload
    by dropping the one field that carries a warning would be the exact substitution
    (a request presented as an observation) the report-honesty work exists to prevent.
    """
    out: list = []
    for t in tools:
        if t.get("diverges"):
            out.append(t)                                  # a warning is never compacted
        elif t.get("installed"):
            out.append(f"{t['tool']} {t['installed']}")
        else:
            # absence is a FACT about our record, stated — never a fabricated version
            out.append(f"{t['tool']} (version unrecorded)")
    return out


def built_pipelines(detail: bool = False) -> list[dict]:
    """One row per pipeline directory in the pipelines zone, read from its record.

    The compact row says what a caller needs to pick one up: the name, the directory,
    each stage with the environment it runs in, and the verdict of the build's own run
    with where that run was (this machine, or the compute env it was built for).
    A directory whose record this version cannot read is listed with the reason."""
    rows: list[dict] = []
    root = workspace.pipelines_dir()
    for record_file in sorted(root.glob(f"*/.pipeline/{RECORD_FILENAME}")):
        directory = record_file.parent.parent
        try:
            record = load_pipeline_record(record_file)
        except Exception as e:      # a malformed record is reported, never swallowed
            rows.append({"dir": str(directory), "error": f"record not readable: {str(e)[:300]}"})
            continue
        proof = record.proof
        row = {
            "name":   record.name,
            "dir":    str(directory),
            "stages": [{"stage": st.name, "env": st.env_name, "per": st.scope} for st in record.stages],
            "proof":  proof.verdict if proof else "not_run",
        }
        if proof:
            row["proof_on"] = record.compute_env if proof.locus == "cluster" else "this machine"
        if proof and proof.verdict != "passed":
            row["proof_reason"] = proof.reason
        if detail:
            row.update({
                "about":       record.description.get("about"),
                "created_at":  record.created_at,
                "page":        str(directory / "pipeline.html"),
                "record":      str(record_file),
                "compute_env": record.compute_env,
                "proof_samples": list(proof.samples) if proof else [],
                "results":     [r.path for r in proof.results] if proof else [],
            })
        rows.append(row)
    return rows


def list_pipelines(config: dict, env_cache=None, detail: bool = False) -> dict:
    """Inventory of what has ALREADY been built, in both layers.

    COMPACT BY DEFAULT (`detail=False`). This is the tool the protocol tells an agent to
    call FIRST, and it was ~811 tokens per env+workflow pair — 5,622 today, and a linear
    40,000 at 50 envs, for the question "do I already have this?". It was also called 9
    times in one real session: 31,142 tokens of the same inventory.

    The compact row carries what answers that question — identity, tools, and whether
    the record would still be SERVED today. `detail=True` adds the digests, timestamps,
    platform, per-clause contract coverage and paths.

    What compaction must never do is hide a problem, so three things ignore the flag and
    appear whenever they are true: `contract_violations` (a record that would be
    refused), a diverging tool version, and the reason a pipeline's proof did not
    pass. Omitting what is ABSENT or DEFAULT is compression; omitting a
    warning is a different thing wearing the same clothes.

    Layer 1 — `envs`: the frozen, content-addressed envs in the EnvCache. These
    are the reusable "solved components": ask for one of these tools again and
    freeze serves it by digest instead of re-solving, while its image is still in
    the local Docker daemon (otherwise it rebuilds). `contract_ok` judges the
    record; the daemon is asked when the image is used.
    Layer 2 — `pipelines`: the pipelines built here (`built_pipelines`).

    HONESTY: every env is re-anchored against the full contract before it is
    listed (`EnvCache.contract_violations`, the same check every serving path
    asks), so `contract_ok: False` means "on disk but would NOT be served today".
    Listing a record as though it were usable when the serving paths would refuse
    it is exactly the false green this listing must not show.
    """

    # --- Layer 1: frozen envs ------------------------------------------------
    envs: list[dict] = []
    if env_cache is None:
        from agent.skills.freeze import EnvCache
        env_cache = EnvCache(workspace.env_cache_path())
    for key, rec in sorted((env_cache.all() or {}).items()):
        if not isinstance(rec, dict):
            continue
        contract = env_cache.contract_report(rec)
        violations = contract.violations
        tools = _semantic_versions(rec)
        if not detail:
            row = {
                "request_key":   key,
                "name":          rec.get("name"),
                "tools":         _compact_tools(tools),
                "build_method":  rec.get("build_method") or rec.get("mode"),
                "contract_ok":   not violations,
            }
            # Shown ONLY when true — and never suppressed. `contract_ok: false` without
            # the failing clause would send the reader back to a second call to find out
            # what is wrong with an artifact we just told them not to trust.
            if violations:
                row["contract_violations"] = violations
            # A GREEN THAT PROVED LESS IS NOT THE SAME GREEN, and this is the row where
            # that matters most.
            #
            # `contract_ok` is a two-state answer to a three-state question. A clause can
            # PASS, FAIL, or have had nothing to look at — and only the first two reach a
            # boolean. The detail=True branch below has carried this since it was written,
            # with a comment saying an inventory that hid it "would be making exactly the
            # claim this field exists to qualify". The compact branch is the DEFAULT, so
            # the disclosure lived on the path almost nobody takes: the same
            # one-fact-two-readings drift as `usage_verified`, where six call sites had
            # both clauses and the seventh — the one facing the user — kept one.
            #
            # Measured on `repeatmasker_ancient` (G3 phase 5): freeze itself returned
            # `outcome: degraded`, `VALIDATED_IN_IMAGE … 0 of them RUN the tool (the rest
            # are presence/version/help probes) [presence]`, and `discriminates:
            # unobserved`. Its inventory row was `contract_ok: true`, byte-identical in
            # shape to `samtools_cluster_rung3` — whose tool was really run at a cluster
            # locus and whose evidence really discriminated. An agent asking "what is
            # already solved here" could not tell them apart.
            #
            # ASSURANCE clauses only. `WELL_FORMED.shipped_binaries` is unobserved on
            # every record written before that field existed, so surfacing disclosure
            # shortfalls here would put a constant on most older rows —
            # and a field that is always present carries no signal and trains the reader to
            # skip it. The full list stays on detail=True, which is the full-disclosure view.
            unproven = [c.clause for c in contract.unobserved
                        if c.establishes == _ASSURANCE]
            if unproven:
                row["assurance_unproven"] = unproven
            if _record_is_gated(rec):
                row["license_gated"] = True
            envs.append(row)
            continue
        envs.append({
            "request_key":      key,
            "name":             rec.get("name"),
            "tools":            tools,
            "image":            rec.get("image"),
            "image_digest":     rec.get("image_digest"),
            "content_digest":   rec.get("content_digest"),
            # `build_method` is the real field ("adopt-image" / "authors-dockerfile" /
            # container-native); `mode` is the coarse two-valued sibling ("adopt" /
            # "build") that predates it. Reading `mode` here reported the authors'-
            # Dockerfile env as a generic "build" — erasing, in the inventory, the one
            # fact that distinguishes the authors'-own-machinery path this project
            # prefers. Fall back to `mode` only for records frozen before build_method.
            "build_method":     rec.get("build_method") or rec.get("mode"),
            "platform":         rec.get("platform"),
            "validation_locus": rec.get("validation_locus"),
            "created_at":       rec.get("created_at"),
            # via record_is_gated, not a bare .get: records on disk carry the legacy
            # `gated` key, and a one-key read reported a gated artifact as ungated in
            # the inventory — the same drift that once disabled I13 itself.
            "license_gated":    _record_is_gated(rec),
            # The green is EARNED here, not remembered from freeze time.
            "contract_ok":          not violations,
            "contract_violations":  violations,
            # ...and the green says how much it rests on. `contract_ok: true` with an
            # UNOBSERVED clause is a real state, and an inventory that hid it would be
            # making exactly the claim this field exists to qualify.
            "contract_coverage":    contract.summary(),
            "contract_unobserved":  [c.clause for c in contract.unobserved],
        })

    pipelines = built_pipelines(detail=detail)
    return {
        "envs": envs,
        "pipelines": pipelines,
        "counts": {
            "envs": len(envs),
            "envs_contract_ok": sum(1 for e in envs if e.get("contract_ok")),
            "pipelines": len(pipelines),
        },
    }
