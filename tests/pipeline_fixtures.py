"""Pipeline fixtures: descriptions as an author writes them, and the records
`pipeline_description.build_record` makes of them. Everything is built THROUGH the public
functions, so a fixture can never hold a shape no description produces (the
env_records.py rule).

`rnaseq_description()` is the alignment + counts scenario: one CLI environment, N sample
rows (the airway study), three per-sample stages (align, index, count), a prefix param
(the aligner index), a file param (the annotation) and a value param (strandedness).
`de_description()` adds the cohort half: two R scripts carried in the description, the
design columns a script reads from the samplesheet, and two stages that run once over
every sample. `probe_description()` is a small description for pinning one edge without
the chain around it. Every path is absolute and nothing is read from disk, except in
`description_on_disk`.
"""
from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any, Mapping, Optional

IMAGE = "bioinf_rnaseq_cli:latest"
DIGEST = "sha256:aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
REQUEST_KEY = "fr_rnaseq_cli_0001"
ENV_NAME = "rnaseq_cli"
SAMPLES = ["SRR1039508", "SRR1039509", "SRR1039512"]
INDEX = "/data/idx/chr22"
GTF = "/data/annotation/chr22.gtf"
GENOME = "/data/genome/chr22.fa"

#: The per-sample chain, each stage's command as its author writes it.
RUN = {
    "hisat2": "hisat2 -p 4 -x {hisat2_index} -U {reads} | samtools sort -o aligned.bam",
    "samtools": "samtools index {hisat2.bam}",
    "htseq_count": "htseq-count -s {stranded} -f bam {hisat2.bam} {gtf} > {sample}.counts.tsv",
}
#: The same chain with the aligner's thread count written as `{cpus}`, the stage's CPU request.
RUN_THREADS = {**RUN, "hisat2": RUN["hisat2"].replace("-p 4", "-p {cpus}")}
#: What each stage writes, by the name other stages and `results` use.
OUT = {
    "hisat2": {"bam": "aligned.bam"},
    "samtools": {"bai": "aligned.bam.bai"},
    "htseq_count": {"counts": "{sample}.counts.tsv"},
}

IMAGE_DE = "bioinf_rnaseq_de:latest"
DIGEST_DE = "sha256:dddd4444dddd4444dddd4444dddd4444dddd4444dddd4444dddd4444dddd4444"
REQUEST_KEY_DE = "fr_rnaseq_de_0001"
ENV_NAME_DE = "rnaseq_de"

#: The frozen environments a fixture's stages name, as `build_record` takes them.
ENVS: dict[str, dict[str, str]] = {
    ENV_NAME: {"name": ENV_NAME, "image": IMAGE, "image_digest": DIGEST, "request_key": REQUEST_KEY},
    ENV_NAME_DE: {"name": ENV_NAME_DE, "image": IMAGE_DE, "image_digest": DIGEST_DE, "request_key": REQUEST_KEY_DE},
}


def reads(sample: str) -> str:
    return f"/data/reads/{sample}_10K_R1.fastq.gz"


def rnaseq_description(samples: Optional[list[str]] = None, *, name: str = "rnaseq_counts",
                       stranded: str = "reverse", threads: bool = False, stages: int = 3,
                       sized: Optional[Mapping[str, Mapping[str, Any]]] = None) -> dict:
    """The align + count chain over `samples`, as a description. `stages` keeps the first
    one, two or three stages (with the params they use); `threads=True` writes the
    aligner's thread count as `{cpus}`; `sized` gives a stage its request
    (`{"hisat2": {"cpus": 8, "mem": "32G", "time": "4:00:00"}}`)."""
    samples = list(SAMPLES if samples is None else samples)
    run = RUN_THREADS if threads else RUN
    kept = list(RUN)[:stages]
    params = {"hisat2_index": {"prefix": INDEX, "about": "HISAT2 index prefix"}}
    if "htseq_count" in kept:
        params["stranded"] = {"value": stranded, "about": "htseq-count -s: yes | no | reverse"}
        params["gtf"] = {"file": GTF, "about": "gene annotation"}
    desc = {
        "name": name,
        "about": "HISAT2 alignment + htseq-count over the airway samples",
        "samples": {"columns": {"reads": {"kind": "file", "about": "single-end reads"}},
                    "rows": [{"sample": s, "reads": reads(s)} for s in samples]},
        "params": params,
        "stages": {k: {"env": ENV_NAME, "run": run[k], "out": dict(OUT[k]), **dict((sized or {}).get(k, {}))}
                   for k in kept},
        "results": ["hisat2.bam"] + (["htseq_count.counts"] if "htseq_count" in kept else []),
    }
    return desc


# ── the cohort half: counts tables → one matrix → DESeq2 ─────────────────────

MERGE_TEXT = "#!/usr/bin/env Rscript\n# merge every *.counts.tsv in a directory into one matrix\nargs <- commandArgs(TRUE)\n"
DESEQ2_TEXT = "#!/usr/bin/env Rscript\n# DESeq2 over a counts matrix, design from the samplesheet\nargs <- commandArgs(TRUE)\n"
#: sample -> (donor, condition): the columns the DESeq2 script reads from the samplesheet.
DESIGN = {"SRR1039508": ("N61311", "untrt"), "SRR1039509": ("N61311", "dex"), "SRR1039512": ("N052611", "untrt"),
          "SRR1039513": ("N052611", "dex")}
RUN_DE = {
    "merge_counts": "Rscript {merge_script} {htseq_count.counts} counts_matrix.tsv",
    "deseq2": "Rscript {deseq2_script} {merge_counts.matrix} {samplesheet} --design {design} .",
}
#: deseq2's outputs, by output name.
DE_OUT = {"table": "deseq2_results.tsv", "normalized": "normalized_counts.tsv", "ma_plot": "ma_plot.png",
          "pca": "pca.png", "session": "deseq2_session.txt"}


def de_description(samples: Optional[list[str]] = None, *, name: str = "rnaseq_counts_de",
                   design: str = "condition", scripts_by_path: bool = False) -> dict:
    """The per-sample chain plus the cohort half: `merge_counts` collects every sample's
    counts table into one matrix, `deseq2` reads the matrix and the samplesheet. The two R
    scripts are carried as text; with `scripts_by_path` they are named by path instead
    (`/data/de/scripts/…`) and the caller hands their text to `record_of(scripts=)`."""
    samples = list(DESIGN if samples is None else samples)
    desc = rnaseq_description(samples, name=name)
    desc["about"] = "HISAT2 + htseq-count per sample, then DESeq2 over the cohort"
    desc["samples"]["columns"].update({"donor": "value", "condition": "value"})
    for row in desc["samples"]["rows"]:
        row["donor"], row["condition"] = DESIGN[row["sample"]]
    if scripts_by_path:
        merge: Any = "/data/de/scripts/merge_counts.R"
        deseq2: Any = "/data/de/scripts/deseq2.R"
    else:
        merge = {"name": "merge_counts.R", "text": MERGE_TEXT}
        deseq2 = {"name": "deseq2.R", "text": DESEQ2_TEXT}
    desc["params"].update({
        "merge_script": {"script": merge},
        "deseq2_script": {"script": deseq2},
        "design": {"value": design, "about": "the design's terms: condition, or donor+condition"},
    })
    desc["stages"].update({
        "merge_counts": {"env": ENV_NAME_DE, "per": "cohort", "run": RUN_DE["merge_counts"],
                         "out": {"matrix": "counts_matrix.tsv"}},
        "deseq2": {"env": ENV_NAME_DE, "per": "cohort", "run": RUN_DE["deseq2"], "out": dict(DE_OUT)},
    })
    desc["results"] += ["merge_counts.matrix"] + [f"deseq2.{o}" for o in DE_OUT]
    return desc


def probe_description(stages: Mapping[str, Mapping[str, Any]], *, columns: Optional[Mapping[str, Any]] = None,
                      rows: Optional[list[dict]] = None, params: Optional[Mapping[str, Any]] = None,
                      results: Optional[list[str]] = None, name: str = "probe") -> dict:
    """A small description for one shape. A stage without `env` runs in the fixture's CLI
    environment; `rows` defaults to two bare samples; `results` to every stage's first
    output."""
    st = {k: {"env": ENV_NAME, **copy.deepcopy(dict(v))} for k, v in stages.items()}
    return {
        "name": name,
        "samples": {"columns": copy.deepcopy(dict(columns or {})),
                    "rows": copy.deepcopy(rows) if rows is not None else [{"sample": "s1"}, {"sample": "s2"}]},
        "params": copy.deepcopy(dict(params or {})),
        "stages": st,
        "results": list(results) if results is not None else [f"{k}.{next(iter(v['out']))}" for k, v in st.items()],
    }


def record_of(description: Mapping[str, Any], *, envs: Optional[Mapping[str, Mapping[str, Any]]] = None, **kw):
    """The `PipelineRecord` of a description, through the public functions: `parse`, then
    `build_record` (which checks). `kw` passes on `scripts`, `inputs`, `sif_paths`,
    `compute_env`, `modules`, `local_runtime`. Raises `PipelineRefusal` as they do."""
    from agent.skills import pipeline_description as pd
    return pd.build_record(pd.parse(description), written=description, envs=ENVS if envs is None else envs, **kw)


def rnaseq_record(samples: Optional[list[str]] = None, *, envs=None, scripts=None, inputs=None, sif_paths=None,
                  compute_env=None, modules=None, local_runtime=None, **description_kw):
    """`record_of(rnaseq_description(samples, **description_kw))`."""
    return record_of(rnaseq_description(samples, **description_kw), envs=envs, scripts=scripts, inputs=inputs,
                     sif_paths=sif_paths, compute_env=compute_env, modules=modules, local_runtime=local_runtime)


def de_record(samples: Optional[list[str]] = None, *, envs=None, scripts=None, inputs=None, sif_paths=None,
              compute_env=None, modules=None, local_runtime=None, **description_kw):
    """`record_of(de_description(samples, **description_kw))`; with `scripts_by_path` the
    two scripts' text is handed in as the tool would read it off disk."""
    if description_kw.get("scripts_by_path") and scripts is None:
        scripts = {"merge_script": MERGE_TEXT, "deseq2_script": DESEQ2_TEXT}
    return record_of(de_description(samples, **description_kw), envs=envs, scripts=scripts, inputs=inputs,
                     sif_paths=sif_paths, compute_env=compute_env, modules=modules, local_runtime=local_runtime)


def problems_of(description: Mapping[str, Any]) -> list[str]:
    """Every problem `check` finds in a description that parses."""
    from agent.skills import pipeline_description as pd
    return pd.check(pd.parse(description))


# ── on disk, and the proof stood in for ──────────────────────────────────────

def description_on_disk(tmp_path, samples: Optional[list[str]] = None, **kw) -> dict:
    """`rnaseq_description` with its data under `tmp_path` and ON DISK: the reads, the
    annotation, the genome, and the HISAT2 index as the family `chr22.1.ht2 … chr22.8.ht2`
    with nothing at the prefix itself. For the readers that look at the disk: the tools'
    path checks, the anchors, the proof's preconditions."""
    root = Path(tmp_path) / "data"
    samples = list(SAMPLES if samples is None else samples)
    desc = rnaseq_description(samples, **kw)
    desc["params"]["hisat2_index"]["prefix"] = str(root / "idx" / "chr22")
    if "gtf" in desc["params"]:
        desc["params"]["gtf"]["file"] = str(root / "annotation" / "chr22.gtf")
    for row in desc["samples"]["rows"]:
        row["reads"] = str(root / "reads" / Path(row["reads"]).name)
    (root / "idx").mkdir(parents=True)
    for i in range(1, 9):
        (root / "idx" / f"chr22.{i}.ht2").write_text("x")
    (root / "annotation").mkdir()
    (root / "annotation" / "chr22.gtf").write_text("chr22\tx\tgene\t1\t2\t.\t+\t.\tgene_id \"g\";\n")
    (root / "reads").mkdir()
    for s in samples:
        (root / "reads" / f"{s}_10K_R1.fastq.gz").write_bytes(b"\x1f\x8b")
    (root / "genome").mkdir()
    (root / "genome" / "chr22.fa").write_text(">chr22\nACGT\n")
    return desc


def frozen_envs(monkeypatch, envs: Optional[Mapping[str, Mapping[str, Any]]] = None) -> dict:
    """Stand the fixture's environments in for the EnvCache the tools read: each is found
    by its name, verifies clean, and its image is taken as present in the local daemon."""
    from agent import mcp_server as _ms
    from agent.mcp_tools import pipeline_tools as PT
    table = {str(v["request_key"]): dict(v) for v in (ENVS if envs is None else envs).values()}

    class _Cache:
        def named(self, name):
            return [(k, v) for k, v in table.items() if name in (v["name"], k)]

        def all(self):
            return dict(table)

        def lookup_verified(self, key):
            return (dict(table[key]), []) if key in table else (None, ["absent"])

    monkeypatch.setattr(_ms, "_env_cache", _Cache())
    monkeypatch.setattr(PT, "_image_ready", lambda rec, code: (str(rec.get("image")), None))
    return table


def proof_of(record, verdict: str = "passed", *, stamp: str = "20260101_000000", run_dir: str = "/proofs/run"):
    """A proof of `record` as a run on this machine reports one: a task per per-sample
    stage and row (one per cohort stage) and, on a pass, a result per published file."""
    from agent.skills.pipeline_record import PipelineProof, ProofResult, ProofTask
    rows = record.samplesheet.rows
    passed = verdict == "passed"
    tasks = [ProofTask(name=f"{s.name} ({r.get('sample', '')})" if s.scope == "per_sample" else s.name,
                       status="COMPLETED" if passed else "FAILED", exit="0" if passed else "1",
                       realtime="1s", peak_rss="10 MB", container=s.image or "")
             for s in record.stages for r in (rows if s.scope == "per_sample" else [{}])]
    results = []
    if passed:
        for s in record.stages:
            for o in (o for o in s.outputs if o.published):
                for r in (rows if s.scope == "per_sample" else [None]):
                    fname = o.artifact.replace("{SAMPLE}", r["sample"]) if r else o.artifact
                    path = f"{r['sample']}/{fname}" if r else fname
                    results.append(ProofResult(path=path, stage=s.name, output=o.name, size_bytes=10,
                                               sha256=hashlib.sha256(path.encode()).hexdigest()))
    return PipelineProof(verdict=verdict, reason="faked", stamp=stamp, locus="local", job_id=None,
                         run_dir=run_dir, run_record=f"runs/{stamp}",
                         launch="nextflow run main.nf -profile local",
                         samples=[r.get("sample", "") for r in rows], tasks_expected=len(tasks), tasks=tasks,
                         results=results, nextflow_exit=0 if passed else 1, duration_s=1.0)


def proven(record):
    """`record` as a build keeps it: with its passed proof attached."""
    record.proof = proof_of(record)
    return record


def fake_proof(monkeypatch, verdict: str = "passed"):
    """Stand in for the build's proof run: the preconditions pass and `run_proof` reports
    `verdict` with one task per per-sample stage and row (one per cohort stage) and, on a
    pass, one result per published file, writing the run's record directory where the real
    proof leaves it (`runs/<stamp>/` in the directory it ran in). Returns the list of calls
    made, each with the proof directory as it stood when the proof was asked to run."""
    from agent import mcp_server as _ms
    from agent.skills import pipeline_proof as PP
    calls: list[dict] = []
    monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
    monkeypatch.setattr(PP, "check_preconditions", lambda record: None)

    def _run(record, proof_dir, stamp, *, timeout_s=PP.PROOF_TIMEOUT_S_DEFAULT):
        proof_dir = Path(proof_dir)
        calls.append({"record": record, "proof_dir": proof_dir, "stamp": stamp, "timeout_s": timeout_s,
                      "files": sorted(f.relative_to(proof_dir).as_posix() for f in proof_dir.rglob("*") if f.is_file())})
        (proof_dir / "runs" / stamp).mkdir(parents=True, exist_ok=True)
        (proof_dir / "runs" / stamp / "trace.txt").write_text("task_id\tname\tstatus\texit\n")
        return proof_of(record, verdict, stamp=stamp, run_dir=str(proof_dir))
    monkeypatch.setattr(PP, "run_proof", _run)
    return calls


# ── the cluster, stood in for ────────────────────────────────────────────────

#: A cluster as projects_access.yaml declares one: reached over ssh, with the agent's
#: scratch (every permission) and a container zone.
CLUSTER = {"name": "hpc", "type": "ssh", "host": "h.example.edu", "user": "u",
           "apptainer_module": "apptainer/1.5.0", "nextflow_module": "nextflow/25.04.7",
           "slurm": {"account": "acct_demo"},
           "agent_scratch_target": {"path": "/scratch/agent",
                                    "permissions": ["file_name_only", "upload", "download", "exec"]},
           "container_upload_target": {"path": "/work/containers", "permissions": ["upload"]}}


def write_cluster_access(*, demo_may_use: tuple = ("hpc", "laptop"), scratch_grants: Optional[list] = None) -> None:
    """Write the (sandboxed) access file: `CLUSTER`, a local env, a project `demo` that
    may use both (`demo_may_use` to withdraw one) and a project `elsewhere` that may use
    only the local one. `demo` is granted `/data` on the cluster for a job to read: the
    folder the fixture descriptions' reads and references are under. `scratch_grants`
    replaces what the cluster's scratch zone grants: the schema requires upload, download
    and exec there, so dropping one makes a file that no longer loads."""
    import yaml

    from agent.skills import workspace
    cluster = copy.deepcopy(CLUSTER)
    if scratch_grants is not None:
        cluster["agent_scratch_target"]["permissions"] = list(scratch_grants)
    path = workspace.projects_access_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({
        "compute_envs": [cluster, {"name": "laptop", "type": "local", "container_upload_target": None}],
        "projects": [{"name": "demo", "compute_envs": list(demo_may_use),
                      "directories": [{"env": "hpc", "path": "/data", "permissions": ["exec"],
                                       "description": "the data a run reads"}] if "hpc" in demo_may_use else []},
                     {"name": "elsewhere", "compute_envs": ["laptop"], "directories": []}]}))


class FakeCluster:
    """Stands in for the cluster a launch talks to: which paths exist, which sifs are
    staged, what the run directory holds, and what sbatch was asked. `observed` gives a
    shared path what a look at it finds there (`{exists, sha256, is_dir, size_bytes}`);
    a path it does not name is there, with no hash beside it. `listings` gives a prefix's
    family or a directory the files a listing finds (`[(name, size)]`, or None for more
    than are listed); one it does not name holds what this machine holds at that path,
    or one small file when nothing is there."""
    def __init__(self, *, existing=(), sifs=(), run_state=None):
        self.existing = set(existing)
        self.sifs = set(sifs)
        # `missing: None` stands for "every carried file": nothing of the render is there.
        self.run_state = run_state or {"exists": False, "missing": None, "samplesheet": False, "texts": {}}
        self.writes = {}    # files a re-launch rewrote in place: {remote path: text}
        self.uploads = []
        self.sent = {}      # what the uploads carried: {remote path: bytes}
        self.upload_error = ""
        self.upload_outcome = "loop"
        self.moved = None       # (run_dir, names) a first launch into an existing directory moved into place
        self.move_error = ""
        self.modes = None       # (run_dir, {rel: mode}) the scripts a launch gave their permission bits
        self.sbatch = None
        self.observed = {}
        self.listings = {}

    def install(self, monkeypatch):
        from agent.skills import cluster_jobs, run_production, stage_apptainer, submit_workflow, transfer

        def paths_exist(env, paths, *, timeout=120):
            missing = [p for p in paths if p not in self.existing]
            return ({"ok": True, "checked": list(paths)} if not missing
                    else {"outcome": "refused", "code": "cluster.inputs_missing", "error": "x", "missing_paths": missing})
        monkeypatch.setattr(cluster_jobs, "remote_paths_exist", paths_exist)
        monkeypatch.setattr(run_production, "_remote_prefixes_exist",
                            lambda env, prefixes, *, timeout: {"ok": True, "missing": []})
        monkeypatch.setattr(stage_apptainer, "_remote_sif_exists", lambda env, sif, *, timeout=120: sif in self.sifs)
        def run_dir_state(env, run_dir, rels, *, timeout):
            missing = self.run_state["missing"]
            texts = {rel: self.run_state["texts"].get(rel, "") for rel in run_production._RUN_TEXTS}
            return {**self.run_state, "missing": list(rels) if missing is None else list(missing),
                    "texts": texts, "live": self.run_state.get("live", []),
                    "sums": self.run_state.get("sums", {})}
        monkeypatch.setattr(run_production, "_remote_run_dir_state", run_dir_state)
        monkeypatch.setattr(run_production, "_write_remote",
                            lambda env, run_dir, texts, *, timeout, modes=None: self.writes.update(
                                {f"{run_dir}/{rel}": text for rel, text in texts.items()}))
        monkeypatch.setattr(run_production, "_observe_cluster",
                            lambda env, paths, *, timeout: {p: self.observed.get(p, {"exists": True, "sha256": ""})
                                                            for p in paths})

        def listing(path, family):
            from agent.models import core_data
            if path in self.listings:
                return None if self.listings[path] is None else core_data.listing_of(self.listings[path])
            here = core_data.listing_for_path(path, family=family)
            return here if here is not None and here.files else core_data.listing_of([(Path(path).name, 1)])
        monkeypatch.setattr(run_production, "_remote_listings", lambda env, *, families, directories, timeout: {
            "family": {p: listing(p, True) for p in families},
            "directory": {p: listing(p, False) for p in directories}})

        def upload(project_name, compute_env_name, local_path, remote_abs_path, access_path=None, timeout=600):
            self.uploads.append((local_path, remote_abs_path))
            if self.upload_error:
                return {"outcome": self.upload_outcome, "error": self.upload_error,
                        "task_id": "33333333-3333-3333-3333-333333333333"}
            src = Path(local_path)
            files = sorted(f for f in src.rglob("*") if f.is_file()) if src.is_dir() else [src]
            for f in files:
                rel = f.relative_to(src).as_posix() if src.is_dir() else ""
                self.sent[f"{remote_abs_path}/{rel}".rstrip("/")] = f.read_bytes()
            return {"remote_abs_path": remote_abs_path}
        monkeypatch.setattr(transfer, "upload", upload)

        def move(env, run_dir, names, *, timeout):
            if self.move_error:
                raise run_production._Refusal(run_production.broke(
                    "run_production.place_failed", error=self.move_error, moved=[], remedy="x"))
            self.moved = (run_dir, list(names))
        monkeypatch.setattr(run_production, "_move_incoming_remote", move)
        monkeypatch.setattr(run_production, "_set_modes_remote",
                            lambda env, run_dir, modes, *, timeout: setattr(self, "modes", (run_dir, dict(modes))))

        def sbatch(env, workflow_dir, *, timeout=300, sbatch_args=(), launcher_args=()):
            self.sbatch = {"dir": workflow_dir, "sbatch_args": list(sbatch_args), "launcher_args": list(launcher_args)}
            return {"job_id": "4242", "launcher": f"{workflow_dir}/launcher.sh",
                    "sbatch_command": " ".join(["sbatch", "--parsable", *sbatch_args, "launcher.sh", *launcher_args])}
        monkeypatch.setattr(submit_workflow, "sbatch_via_ssh", sbatch)
        return self
