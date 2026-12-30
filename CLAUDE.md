# Bioinformatics Install Agent

A bioinformatics assistant that does the heavy lifting on rails. It installs tools into isolated environments, proves each one by running it inside the image that ships, builds pipelines from them out of a description the agent writes, proves each pipeline by running it, and records every step in artifacts a machine verified and a human can read: the ENV report, the build recipe, the pipeline directory with its page and the records of its proof run. Solving an environment once, so it is never fought again, is the means; the end is scaling bioinformatics work up quickly, reliably and auditably, for any researcher, company or hospital, with a custom script a first-class artifact beside a published tool.

```bash
./scripts/setup.sh          # one-time, one mode: private miniforge + runtime env (./.conda_runtime) + editable install + core_tools env + the full test-data corpus (chr22, 8 read datasets, ACTB phenopacket)
./scripts/setup.sh --check  # systems check (scripts/doctor.py) — every FAIL names its fix
source scripts/activate.sh  # this shell: the runtime env's nextflow (+ its own Java) on PATH, to run a built pipeline by hand
```

Then drive via Claude Code MCP, or any agent that speaks our tool surface.

---

## The honesty contract

Two machine-verified layers — nothing is taken on faith from the agent.

**The invariant roster is DATA, not prose.** `agent/skills/invariants.py` declares every invariant — id, layer, statement, status, and the function that enforces it — and `tests/test_invariant_registry.py` fails the build when a clause emits an unregistered id, when the registry advertises a gate nothing runs, or when this file diverges from it. Look an invariant up in the registry, not here.

### Layer 1 — the env image (`freeze` → `env_honesty.check_build`)

An env is **built and validated INSIDE the image it ships**, so install==ship is ONE event. The guarantees are declared as data in `env_honesty.LAYER1_GUARANTEES`; `freeze` refuses to register an env on any violation.

| Guarantee | Means | Source of truth |
|-----------|-------|-----------------|
| **BUILT** | the env image + `image_digest`, recorded as the local Docker daemon reported them at freeze, and the image is the architecture the record claims. `platform` is the request; `image_arch` is read off the shipped image, and the two must agree. A digest that names no architecture (a manifest list) is refused; a record with no `image_arch` is UNOBSERVED, never a pass | `docker image inspect` at freeze + `locus.image_arch` / `locus.target_arch` |
| **VALIDATED_IN_IMAGE** | every tool's evidence command re-runs green INSIDE the shipped image and discriminates: it names the tool as a word-boundary token (or a command the package ships, read off the image) and is not a constant-true short-circuit, a comment-hidden token, or rc-laundered (`… \|\| true`). Agent-authored evidence (`freeze_from_image`, or `freeze` with `evidence=`) is also run in a digest-pinned control image that LACKS the tool and must FAIL there | `run_in_container` + `env_honesty.evidence_shape_violation` + the control-image run |
| **POLICY_CLEAN** | I12 accelerator honesty + I13 license firewall (gated ⇒ `redistributable: false` AND `licenses[]`). I12: `cuda`/`rocm` need `toolkit_version`, `mps` must be `dev_only`, and the toolkit read off the shipped image (`image_accelerator`) must match the claim; `runtime: runtime_verified` needs a captured probe (`{command, returncode, locus}`) plus `min_driver_version`. Absent observation is UNOBSERVED. Under-claiming is reported, over-claiming is refused | `env_honesty._clause_accelerator` / `_clause_accelerator_observed` / `_clause_license` + `locus.image_accelerator` |
| **PROVENANCE_CLEAN** | a synthesized install (the synthesis tier) carries its audit trail into the recipe: every sub-command tagged `extracted` (lifted verbatim from a named repo file, anchored by that file's sha256) or `agent_authored`. `NOT_APPLICABLE` when nothing was synthesized | `env_honesty._clause_provenance` |
| **WELL_FORMED** | every sub-record with a declared model parses: `shipped_binaries[]` → `ShippedBinary`, `tool_identities[]` → `ToolIdentity`. Asserted at both the write (`EnvCache.register`) and the serve (`check_build`); a list the record never wrote is UNOBSERVED, an empty one NOT_APPLICABLE | `core_data.shipped_binaries` / `core_data.tool_identities` |

**Typed records at the disk seam:** `extra="forbid"` and no fabricated defaults — every field required, `None` a value a producer must state. The producer captures narrowly; a reader never scrapes a version out of a blob (absence, rendered "unrecorded", beats a confident lie).

### Layer 2 — the pipeline (`build_pipeline` → `pipeline_description.check` + `pipeline_proof.run_proof`)

A pipeline is WRITTEN, generated and proven; nothing about it is inferred from a run. The agent writes a **description**: the samples' columns with the rows to prove it on, the shared params, the stages in order with ONE command line each and the files each writes, and the results to publish. The server checks it, generates the Nextflow directory from one fixed template, and runs that directory once over the description's rows: on this machine, or on the cluster it was built for. The directory is kept only when that run passes.

| Guard | Means | Source of truth |
|-------|-------|-----------------|
| **The description is checked whole** | every problem comes back in ONE refusal (`pipeline.description_invalid`), each naming where it is and what to write instead: an unknown key, a placeholder nothing declares, a stage that reads a later stage or its own output, an output two stages write, a column or param nothing uses, a path that is not absolute or not there, a command that is not one line or holds a `$`, a backslash or `"""`, a path on this machine written into a command, a command that installs into or writes into the image | `pipeline_description.parse` (the shape, `extra="forbid"`) + `pipeline_description.check` |
| **Stages run in frozen images** | every stage names a frozen environment; the record pins its image by digest and the generated config runs that image (docker on a laptop, the staged `.sif` on a cluster). An environment that is not frozen, is ambiguous, or no longer meets Layer 1 is refused | `pipeline_tools._frozen_env` → `EnvCache.lookup_verified` |
| **The generated command is the written one** | the directory writer refuses any generated command that is not its stage's command with only the placeholders bound, and any samplesheet that is not the record's own | `pipeline_render.check_rendered_commands` |
| **The proof** | the directory as written is run ONCE over the description's rows. On this machine: `nextflow run main.nf -profile local`, docker, the stages' own images. With `prove_on_cluster=True`, on the compute env it was built for: launched as a production run is into the project's part of the agent's scratch there (`sbatch launcher.sh`, each stage in its staged `.sif`), the manager job waited for and cancelled at the time limit, the run's records pulled back. It passes when Nextflow ended clean (exit 0 here, the manager job COMPLETED there), every expected task completed, and every output listed under `results` is there for every row and non-empty; each result's size is kept in the record, and its sha256 when the proof ran here. A failed proof leaves no pipeline directory: the run stays where it ran, the answer carries every task that failed with the end of its own log (and Nextflow's own error when the failure is the workflow's), and a production launch refuses a directory whose record carries no passed proof (`run_production.pipeline_not_proven`) | `pipeline_proof.run_proof` · `pipeline_proof.run_cluster_proof` |
| **What it was built with** | every shared file a param names is anchored at build under the one anchor rule (`core_data.anchor_for_path`: sha256 up to 2 GiB, size above that; `core_data.listing_for_path`: a directory or a prefix's family of files by every file's name and size, up to 2000 files; a pipeline proven on a cluster anchors the files there the same way, a file by the sha256 a download left beside it and its size), and a production launch compares what it binds against those anchors: one that changed or could not be compared launches `degraded`, and one that agrees by size alone is said to be unchanged by size, never matched | `PipelineRecord.inputs` → `data_pins.check_bound_inputs` |

**What the proof does not say.** A result is checked for existence and size, not for content: read `proof.results_dir` and report the numbers. A reference prepared before the build is not part of the pipeline's record; what built it is beside it (`.run_command.jsonl` in the directory a `run_command` wrote into, `<file>.source.json` beside a download). A proof runs in ONE place. One that ran on this machine says nothing about the cluster: the first run there is then the production run. One that ran on the cluster hashes no result (nothing is hashed on a login node). No proof is resumed, here or there: each gets a fresh directory, so building again re-runs every stage. Each task's time and peak memory are recorded as Nextflow's trace states them and printed on the page; nothing refuses when a value is absent, and no request is sized from them.

The registry also holds RETIRED invariants, ids a reader may meet in older records; each one's note names the guard above that carries it and says what is not carried.

**patch_pipeline** edits an install draft's agent-authored keys only: `description`, `notes`, `final_summary`, `conda_env`, `created_at`, `python_version`, `runtime_environment`, `accelerator`, `license_gated`, `licenses`, `redistributable`. Patches to runtime-captured fields (`pipeline_steps`, `install_steps`, `packages`, `verifications`, `search_cache`, `docker`, `env_status`, `docker_status`, `lock_sha256`, `frozen_as`) are **rejected** — those flow through their own tool, so the runtime is the sole producer.

---

## Primitives — the only tools the agent needs

Compose these. The agent picks the right primitive; the primitive enforces its category's invariants internally. **The full contract of each primitive is its MCP tool description**, which you already have in context — signature, arguments, refusal modes, return shape. This table is a ROUTING INDEX: which primitive the job belongs to.

| Primitive | When |
|-----------|------|
| `agent_status` | **Where am I?** — the first call of a resumed session. Install drafts in flight, frozen envs, built pipelines, available data, which compute envs are reachable, which background jobs are alive. Query-only |
| `resolve_tool` | **Start here when unsure which tier.** Ranks the install tiers for one tool and returns the concrete `install_call` + rationale. Query-only |
| `list_installed_pipelines` | **What is ALREADY built here — ask BEFORE solving a tool again.** Frozen envs + built pipelines with their proof verdicts. Compact by default; `detail=True` for digests. Query-only |
| `list_available_resources` | The same question for DATA — which genomes and test datasets are already on disk. Ask before downloading. Query-only |
| `show_pipeline_draft` | What an open install draft holds right now: the install steps, packages and verifications `freeze(…, pipeline_id=…)` will read. Query-only |
| `interpret_request` | Turn a free-text ask into a typed `RequestIntent` and find out what is still MISSING before you start installing. Query-only |
| `install_conda_packages` | Anything on bioconda / conda-forge / defaults. **Prefer this** — a clean conda package ships as a pre-built BioContainer that freeze ADOPTS by digest |
| `install_r_package` | CRAN / Bioconductor / `github:owner/repo`. Pass `functional_check` so validated means RAN, not merely imported |
| `install_pip_package` | pip / PyPI |
| `install_jar_tool` | Java tools — Exomiser, Picard, GATK, snpEff |
| `install_git_repo` | Clone-and-run repos and C/C++ tools built with make. **Pin `ref`** — a bare default branch drifts |
| `install_release_binary` | Precompiled static binaries on GitHub releases / vendor URLs. sha256 mismatch is a hard fail |
| `install_perl_package` | cpanm-only Perl modules. Prefer conda when the module is on bioconda |
| `install_cargo_tool` / `install_go_tool` | Rust / Go tools not on bioconda. Prefer conda when available |
| `synth_fetch` / `synth_build` | **The residual path — a tool with no packaged home at all.** Fetch the repo at an immutable anchor, READ its own build files, then record commands tagged `extracted` or `agent_authored`. Both refuse a repo whose manifest says it is a Nextflow/Snakemake **pipeline** — that is run by an engine, not installed |
| `freeze` | **Layer 1.** Build (or adopt by digest) the content-addressed, HPC-shippable env image; install and validate INSIDE the image that ships. A clean conda tool needs no draft: `freeze(env_name, tools=[...])` alone adopts its BioContainer. `evidence={tool: command}` replaces the default presence probe on the build path and the adopt path alike, and must fail in a control image. Refuses on any honesty-contract violation. Writes the ENV report (whose headline says whether a tool was exercised in the shipped image or only found present), attestation and build recipe |
| `freeze_from_image` | The authors' OWN published image — same honesty contract. Route here from `resolve_tool`'s `author_image` tier. Adopts the image as it is: a registry image is pinned by digest; a local tag is recorded as a build this record did not observe. Takes no build method or Dockerfile source — provenance is observed, never claimed |
| `build_env_from_authors_recipe` | Clone a repo at a pinned ref, `docker build` its Dockerfile, then freeze that. Route here from the `authors_recipe` tier. **A Dockerfile that needs a fix gets `patches=[{file, find, replace, reason}]`** — the fix is recorded with the build; never patch by hand and freeze the result |
| `inspect_image` | **Look inside an image before writing evidence for it.** One read-only command in any image (the authors' published one, or one a build here produced): where the binary is, which console scripts exist, what `--help` prints and how long it takes. Returns the output, records nothing. Query-only |
| `verify_env_recipe` | **Does the build recipe actually rebuild?** Reads `{name}.recipe.yaml` and re-derives the image from it alone. Says what it can prove for this build method; refuses rather than pretending |
| `run_command` | **Try ONE command line inside a frozen image**, on real files, and see what it wrote. How a stage's command is worked out before it goes into a description, and how a reference a pipeline needs (an aligner index, a cut-down annotation) is built: name `out_dir` under `common_data` to keep it. Each run leaves one line in `.run_command.jsonl` beside what it wrote. Records nothing else |
| `build_pipeline` | **Layer 2 — the pipeline.** Takes the whole pipeline as a written description (sample columns with example rows, shared params, each stage as one command line with its frozen environment and the files it writes, `per: cohort` for a stage that runs once over every sample, the results to publish), generates the directory under `<workspace>/pipelines/<name>/` and PROVES it by running it over those rows. Every problem in a description comes back in one refusal; a failed proof leaves no directory. The directory runs ONE way: Nextflow over `samples.csv`, `-profile local` on a laptop, `sbatch launcher.sh` on a cluster, every run self-documenting under `runs/<stamp>/`. `background=True` for a long proof. `prove_on_cluster=True` (with `compute_env=`, `project_name=`, `background=True`) runs the proof on the cluster instead: for a pipeline a laptop cannot run, or to test it where it will run |
| `download_reference_database` | Large external data (>100 MB), fetched into `common_data`. Set `compute_env` to make a compute node pull it straight onto the cluster. What was fetched, from where and at which version is written beside it (`<file>.source.json`, and a sha256 sidecar) |
| `acquire_reference_via_recipe` | **Use the authors' OWN gather script** — or, for a data step that ships inside the tool's image, `freeze_request_key` + `command`, run in its staged `.sif`. Runs it on a compute node and sha256-sidecars every file it produces (at any depth); the submission manifest names the source and version |
| `start_service` / `stop_service` | A service a tool needs while it runs (Redis, Postgres, Spark): start it, and stop it when done |
| `add_core_test_data` / `add_core_pod5_data` | Pull a NEW sequencing dataset into the core manifest when nothing on disk fits — short-read/assay by accession, or nanopore pod5 signal. Both register what they fetched, so `list_available_resources` shows it |
| `add_phenopacket` | Register a GA4GH phenopacket from a URL. Every field is read out of the JSON — nothing is supplied by hand. Feeds `phenopacket_to_vcf` |
| `phenopacket_to_vcf` | Materialize a single-sample VCF from a phenopacket |
| `snapshot_project` | **HPC bridge.** Read-only listing of a project's authorized dirs — a one-level overview, or (with `path=`) a RECURSIVE capped listing under any granted dir or env zone (what `upload`/`download` may write, this may see), `name_glob`-filterable, truncation stated with its remedy |
| `cluster_module_avail` | **HPC bridge.** Discover loadable Lmod modules so you pick a real `module load` line |
| `cluster_partitions` | **HPC bridge.** Discover SLURM partitions, which carry GPUs (with the card type) and which QoS each accepts, so `slurm.gpu: {partition, qos}` is READ off the cluster rather than typed. Returns `gpu_convention_candidates` (candidates, not a pick). A chosen pair goes into the env's `slurm.gpu` block, which a pipeline's GPU stages then carry (or into the `slurm={partition, qos}` argument of the two data tools that submit a job); naming one is optional |
| `upload` / `download` | **HPC bridge — the transfer surface.** A file or a whole directory, auto-routed by where the remote path falls (scratch / common_data / container_upload / pipelines / project_path). Blocks until the bytes are verified |
| `globus_task_status` | Resolve a Globus task's real end state. Reach for it after `transfer.globus_sync_wait_exceeded` or `transfer.globus_task_unobserved` — those mean WE stopped watching, not that Globus stopped |
| `cluster_job_status` | **HPC bridge.** SLURM state query. Read `verdict`, not the exit code — a scheduler-killed job reports rc=0. Pass `run_dir=` for a pipeline run: the answer gains the run's tasks, finished or still pending/running, counted per status and per stage (a run of more than 50 lists 50, the failed first), and the manager job is never reported as the work; `wait_s=` blocks until something changes |
| `stage_apptainer_image` | **HPC bridge.** Deliver a frozen env to the cluster as a `.sif`, with its record (ENV report, attestation, recipe) beside it. Idempotent. Never builds on the head node. `background=True` for a multi-GB image: it is built here and then sent |
| `run_production_pipeline` | **Run a BUILT pipeline in production — ONE verb, swap the env.** Copies the pipeline directory into `run_dir` on the env named (a directory holding nothing the launch writes is filled, its other files untouched; one holding an earlier build of the same pipeline is refreshed in place so `-resume` keeps its cache; one holding another pipeline, part of one, or a file the launch would write is refused), uses your samplesheet, checks the images and every bound path at the locus and the shared files against what the pipeline was built with, then `sbatch launcher.sh` (ssh) or a background `nextflow run … -profile local` (local). Submit-and-document: a manifest, no polling |

`install_pipeline_brief(name)` returns a written brief for installing a tool that has no packaged home.

Below the primitives there are still lower-level tools — use them when a primitive doesn't fit, prefer the primitive when it does. **Every low-level tool SAYS SO in its own description**, naming the primitive that supersedes it. Those notes are generated from `agent/skills/tool_surface.py`, which positions every registered tool; `tests/test_tool_surface.py` fails the build on a tool without a position or a primitive missing from the table above.

### Two layers — environment vs. pipeline

Two lifecycles. **Layer 1 — the environment** is solved *once*, frozen, and content-addressed: build it with the install primitives, then `freeze()` produces a digest-addressed, HPC-shippable artifact registered in the EnvCache (an identical later request returns it by hash). **Layer 2 — the pipeline** *consumes* frozen envs by digest: `build_pipeline()` checks a written description, generates the directory, runs it, and keeps it with the records of that run. The env is the reusable solved component; pipelines are the run-many artifacts on top of it.

**RECORDS are replaced only by their own key; VIEWS are re-rendered.** The EnvCache entry is keyed by request key and `{name}.recipe.yaml` / `{name}.attestation.json` by env name: re-freezing the same request replaces its own record with a fresh one, and a built pipeline depends on the image, pinned by digest, which no re-freeze can alter. A pipeline directory is keyed by the pipeline's name: building the same name again replaces what the earlier build wrote, and refuses when the directory holds hand edits or files this system did not write unless `overwrite=True`. `{name}.ENV.html` and `{name}.recipe.md` are VIEWS rendered from a record: when a renderer is corrected, run `scripts/rerender_env_reports.py` (`--check` to report only). Re-freezing is not the substitute: a rebuild is a new image with a new digest.

---

## Protocol and async pattern

The operating protocol — the order of calls from the first status read to `build_pipeline`, the route order (the authors' image, then a clean conda package, then their Dockerfile, then the other packaged installs, then source: `resolver.TIER_ORDER`), how to read an outcome, and the `background=True` / `check_job` pattern for anything that may run silently past the client's watchdog — ships with the server as its MCP instructions, read from [`agent/operator_instructions.md`](agent/operator_instructions.md) at startup. Every client that attaches the server receives it with the tool list; the headless experiments (`scripts/experiments.py`) run on it and the tool descriptions alone, with no CLAUDE.md in reach. Edit the protocol there, not here; `tests/test_operator_instructions.py` pins what it must name.

---

## Data on disk

**THE SYSTEM AND ITS ARTIFACTS LIVE APART.** The CHECKOUT is the system, self-contained: code plus everything setup rebuilds into it untracked (`.miniforge/`, `.conda_runtime/`, the host tool envs `envs/`, the core test-data corpus `resources/`); `./scripts/setup.sh` on a fresh clone builds it back. What the agent PRODUCES lives in a WORKSPACE outside: `~/bioinf_workspace` by default, `$BIOINF_WORKSPACE` overrides. Every path is resolved by `agent/skills/workspace.py` and nothing else; never derive one from `__file__`. `agent_status` reports every resolved zone and `./scripts/setup.sh --check` prints them. `projects_access.yaml` lives in neither: its home is `~/.bioinf_agent/` (see the HPC bridge section).

| zone | where | accessor | holds | may I delete it? |
|------|-------|----------|-------|------------------|
| `envs/` | checkout | `conda_envs_dir()` | host conda tool envs (pre-freeze iteration) | yes — rebuild from the recipe |
| `resources/` | checkout | `resources_root()` | reference genomes + test datasets; relocatable via `$BIOINF_RESOURCES` (shared mount) | yes, reluctantly — setup refetches, but it is multi-GB |
| `environments/` | workspace | `environments_dir()`, `env_dir(name)`, `env_cache_path()` | **one directory per frozen env** — `{name}.tar` (the `docker save` tarball freeze writes for an image built here; an adopted image has none) beside **the record**: `{name}.ENV.html`, `{name}.attestation.json` and both recipe forms; the EnvCache (`_env_cache.json`) at the top | the tarball yes (rebuild from the recipe); the rest **never** — it IS the deliverable |
| `pipelines/` | workspace | `pipelines_dir()` | **built, proven pipeline templates** — one directory per pipeline (`build_pipeline`): main.nf, nextflow.config, params.yaml, samples.csv, launcher.sh, pipeline.html, `bin/` for the scripts its stages call, the `.pipeline/` record (the description as written, and what was generated from it) and `runs/<stamp>/` from the build's own proof run; copy the files into the directory where the data is to run | yes — build it again from the description in `.pipeline/pipeline.yaml` |
| `scratch/` | workspace | `scratch_dir(…)` | job state, install drafts, the proof runs' work and results, the directories `run_command` runs in by default, install logs, the bridge's transfer receipts and submission manifests | freely |
| `common_data/` | workspace | `common_data_dir()` | reference data for a LOCAL run — what `download_reference_database` fetches and what a `run_command` builds there (an index, a cut-down annotation); the same folder the config menu offers as the local compute env's common-data zone, so a local download lands where a cluster download lands on its env | yes — refetch or rebuild from what the record beside each file names (`<file>.source.json`, `.run_command.jsonl`); a pipeline built on it anchors the files it reads by content, not by location (sha256 up to 2 GiB, size above that; an index or a directory by its files' names and sizes) |
| `experiments/` | workspace | `experiments_dir()` | headless runs of the agent (`scripts/experiments.py`): per run, the transcript plus the isolated workspace it produced, and the metrics report | freely |

Core test data lives at `<resources>/core_test_data_hg38/` (8 read datasets + ACTB phenopacket + chr22 reference); read `manifest.yaml` to enumerate. Every dataset's licence and credit is in [docs/data_sources.md](docs/data_sources.md) and on its entry in `config/core_datasets.yaml` (`license` / `citation`, lint-enforced).

Generated artifacts:
- `<checkout>/envs/bioinf_{name}/` — the host conda env (pre-freeze iteration)
- **Layer 1 (`freeze`)** — the env image in the local Docker daemon + its EnvCache record; the Apptainer delivery (for an image built here, the `docker save` tarball at `<workspace>/environments/{name}/{name}.tar` → `apptainer build docker-archive`; for an adopted image, the image itself, pulled by its digest; or a registry push); and, beside it, `{name}.ENV.html`, `{name}.attestation.json` (in-toto/SLSA provenance), `{name}.recipe.yaml` (self-contained build recipe) and `{name}.recipe.md` (the runnable rebuild commands), written for every install path
- **Layer 2 (`build_pipeline`)** — `<workspace>/pipelines/{name}/`: the Nextflow files, `pipeline.html` (what the pipeline does, how to run it on a laptop and on a cluster, every stage with its command, image and request, and the proof: the rows it ran, the tasks, every result with its size and sha256) and `.pipeline/pipeline.yaml` (the description exactly as written, the record generated from it, and the proof). The page must SHOW what the build PROVED, in the record's own words: a row of the description is not called a row the proof ran unless a proof is attached

---

## Writing a pipeline description

**THE GATE IS THE GUIDE** — knowledge about satisfying a check lives AT the check, so you pay for it only when you trip it. The format of a description is `build_pipeline`'s own tool description, with a worked example; every mistake in one names its own remedy. What's here is only what a gate cannot teach in time:

- **Work the command out first, on real files.** `run_command(env, "bwa mem -t {cpus} {index} {r1} {r2} > {sample}.sam", values={…})` runs one line the way a stage runs it and lists what it wrote. A stage's `run:` line is then that line unchanged: placeholders in `{lower_case}`, outputs written by bare name into the stage's own working directory, a result redirected to a file (what a command prints to the screen is not an output).
- **A stage is ONE command line.** Join commands with `&&` or a pipe; it runs under `bash -euo pipefail`, so a command that fails on either side of a pipe fails the stage, and so does a writer whose reader ends early (`| head`, exit 141). Logic that needs a `$`, a backslash or more than one line goes in a script, passed as a param (`{script: {name, text}}` or `{script: /abs/path}`) and called by a one-line command. The script travels with the pipeline in `bin/`.
- **Name a per-sample file after `{sample}`.** A cohort stage (`per: cohort`) that names a per-sample output gets a directory holding every sample's file; identical names would collide there. `{samplesheet}` is the pipeline's own `samples.csv`, for a script that reads more columns.
- **A thread count is `{cpus}`, not a number.** It is the stage's CPU request (`cpus:` under the stage), so the command and the SLURM request cannot disagree; a literal `-p 4` runs 4 threads on a 1-cpu request.
- **What is built once is built before, and passed as a param.** An index or a cut-down annotation is a `run_command` with `out_dir` under `common_data`, then `{prefix: …}` or `{file: …}` under `params`. A path written into a command is refused: the file is declared and named by its placeholder.
- **Names map one way.** A stage `align` is the Nextflow process `ALIGN`; a placeholder in the record and the generated files is the upper case of the name it names (`{gtf}` → `{GTF}`). The record's placeholder grammar has one spelling (`core_data.SLOT_RE`, `slots_in`), and the written grammar one (`pipeline_description.REF_RE`); `tests/test_usage_slot_grammar.py` fails the build on a second.
- **One reading per field.** A new consumer MUST use the `core_data` leaves rather than re-spell the logic (`tests/test_one_reading_per_field.py` enforces it): `record_is_gated()` for the licence gate, `license_disposition()` for a licence's class, `anchor_for_path()` for a content anchor, `frozen_image_ref()` for the image a frozen env runs as, `shipped_binaries()` / `tool_identities()` for an env record's typed lists. Two readings of one field is how drift starts.

---

## Configuration

`config/agent_config.yaml` — conda channels, default Python, the prefix of a host env's name, the core-tools env's name, an optional registry built images are pushed to, the install timeout. **NOT paths** (resolved by `agent/skills/workspace.py`, not configured) and **NOT the Docker base image** (`BASE_IMAGE` in `agent/skills/container_build.py`, pinned by digest and deliberately not configurable — it is an input to the content digest). Every key in the file has a reader.
`config/core_datasets.yaml` — the bootstrapped test-data corpus (read datasets + phenopackets + the pod5 seed), each entry with `license`/`citation`.
`.mcp.json` — MCP server registration. The launcher runs the server on `./.conda_runtime/bin/python`. Set `BIOINF_MCP_AUTO_RELOAD=1` (default in this repo) so the server hot-reloads on code changes.

---

## HPC bridge — Phase 2

Layer 1 produces an HPC-shippable container; the bridge drives real jobs on a real cluster — push inputs, stage the container, sbatch a Nextflow workflow, poll, pull outputs back. Every primitive is gated by `projects_access.yaml`, every transfer is sha256-round-tripped, every shell line passes a safe-token validator BEFORE any ssh.

### Two walls

- **Scratch — the agent's sandbox.** `<env.agent_scratch_target.path>/<project>/…`. Env-implicit grant, project-prefix isolation: what the agent stages for itself on a cluster lives here.
- **`directories[]` — the user's territory.** Production runs live here, under explicit per-directory grants. Production jobs run hours-to-days, so `run_production_pipeline` is **submit-and-document**: it returns the `job_id`, writes a manifest to `<scratch>/job_submissions/<project>/<pipeline>_<job_id>.submission.json`, and the user (or a future agent invocation) follows up via `cluster_job_status` + `download`.

Each wall owns its auth surface — scratch via `check_env_target_capability`, project_path via `check_permission` against `directories[]`. The walls don't get crossed inside one primitive.

### The command-and-control file: `projects_access.yaml`

A single user-authored YAML at the FIXED machine-level home **`~/.bioinf_agent/projects_access.yaml`** — it describes a compute world that belongs to the MACHINE, not to any clone, and it holds real hostnames and usernames. `compute_access.default_access_path()` is the one answer to where it lives (`$BIOINF_PROJECTS_ACCESS` overrides — the test seam); the config menu writes there and every reader looks there. Two top-level sections:

- **`compute_envs[]`** — one block per environment. Each has `type: ssh|local`, ssh `host`/`user`, optional `email` (the job header's notify address) and `job_manager` (`slurm`, the only value and the default), and optional target blocks: `agent_scratch_target`, `agent_common_data_target`, `container_upload_target`, `agent_pipelines_target`, plus `slurm`, `data_transfer`, and — for ssh+apptainer envs — `apptainer_module` / `nextflow_module` (the Lmod names a cluster production run loads). A **local** env is at zone-parity with the cluster: it declares the same zones with local paths, which is what lets a production run be the same kind of thing on either locus.
  - The `slurm` block (closed-key) is the cluster's SCHEDULER POLICY, merged into every job header: `account`, `partition` (the CPU default), and `gpu: {partition, qos}` (the standing GPU convention — **fillable, never required**: the job's own `slurm` wins each slot, the env fills what is left, and what resolved is one of four states — `not_applicable` · `declared` · `partially_declared` · `undeclared` — and a GPU stage whose placement is not fully declared says so in the generated `nextflow.config`. `env.slurm.partition` is the CPU default and never fills a GPU job's slot). Per-job SIZING — `time`/`mem`/`cpus`/`gpus` — is a stage's own request in the description (or the `slurm` argument of a data tool that submits a job), not policy.
  - The `data_transfer` block (closed-key) picks the wire protocol: `scp_head_node` (default) or `globus` (the nested `globus` block carries all four of `local_endpoint_id`, `local_endpoint_name`, `remote_endpoint_id`, `remote_endpoint_name`).
- **`projects[]`** — one block per logical project, FLAT schema: `compute_envs: [names]` (which envs this project may use — this also carries the implicit scratch/common_data grant) + `directories: [{env, path, permissions, description}]` (the explicit user-territory grants; permission tokens `file_name_only`, `upload`, `download`, `exec`).

Auth is **discrete**, not a lattice: `upload` ≠ `download` ≠ `exec`. A dir declared `[upload]` does NOT implicitly grant `download`. Mismatches raise `PermissionDenied` BEFORE any ssh.

### Five transfer zones, routed by path

TWO primitives — `upload` / `download` — and the ZONE is decided by where `remote_abs_path` falls on that env (`transfer._classify_zone_and_authorize`). Every path is ABSOLUTE. The four env-implicit zones are granted by the env block itself; only `project_path` consults the project's `directories[]`.

| Zone | Under | Auth chain |
|------|-------|------------|
| **scratch** | `env.agent_scratch_target.path` | env-implicit; **path must be under `<scratch>/<project_name>/`** — the one zone with project isolation |
| **common_data** | `env.agent_common_data_target.path` | env-implicit; no project prefix. **Reference data only** |
| **container_upload** | `env.container_upload_target.path` | env-implicit; no project prefix (a `.sif` name is content-addressed by image digest, so collisions are impossible). Deliberately NOT common_data |
| **pipelines** | `env.agent_pipelines_target.path` | env-implicit; no project prefix (a pipeline directory is named for the pipeline). Where a built pipeline is copied to run on the env and where its run records are read back from. `upload`+`download`+`exec` |
| **project_path** | anywhere else | explicit: `directories[]` longest-prefix-match contains the path AND carries the right permission token |

A path matching no zone is refused with `PermissionDenied` — and because `_ad_hoc` carries an empty `directories[]`, that is exactly what bounds it to the env-implicit zones. `tests/integration/honesty/L14_compute_env_safety/test_transfer_surface.py` pins each zone.

### Wire protocol — scp_head_node vs globus

- **`scp_head_node`** (default) — scp + ssh sha256sum round-trip. Fine for small files; rude to the head node for GB-scale .sif images, so an upload over 5 GiB (`transfer._MAX_TRANSFER_BYTES`, a directory's total) is refused on this wire.
- **`globus`** — every `upload` / `download` + `stage_apptainer_image`'s `.sif` transfer goes through the Globus CLI. Off-head-node, checksum-verified by Globus itself, and size is no limit: an upload over 5 GiB is sent by a `background=True` call (a call that waits refuses it and says so, before a byte is read). Requires `globus login` + Globus Connect Personal locally; both endpoint UUIDs in the env's `data_transfer.globus` block. Hard-errors on Globus failure — never silent fallback to scp; when the user's own login is what stopped a command (a session too old for the endpoint, no login, a missing consent), the error begins with the command that renews it. Nothing is submitted while this machine's endpoint is not connected (Globus Connect Personal closed or paused): Globus would accept the task and let it wait, so the call says to start it. First-time setup: `globus endpoint search "<display name>"` → `globus gcs collection show <UUID>` (errors name the exact `globus login --gcs <GCS_UUID>` to run) → add local folders in Globus Connect Personal's Access tab. A successful read-only `globus ls` does NOT prove transfers will work (no `data_access` consent needed for ls); verify with a small test transfer.

**The sync-wait ceiling.** Transfers BLOCK until verified, but the wait is capped at `_SYNC_WAIT_S_DEFAULT = 540s` — just under the stream-watchdog, so the call returns a record instead of being killed. At ~9.4 MB/s measured against a real cluster that is roughly **5 GB**. Past it you get `transfer.globus_sync_wait_exceeded` **with the task_id**. That is not a failure — *we* stopped watching, not Globus. Resolve with `globus_task_status(project, env, task_id)` (SUCCEEDED → proven once the transfer is in place under its name, broke when its bytes were not put there · FAILED → broke · ACTIVE → poll again; while another process holds the transfer (the call that started it, still waiting), the status call changes nothing and says so, `transfer.task_call_waiting`). A transfer lands under a hidden `.<name>.partial` sibling of its destination and is renamed into place only once verified, on every wire and in both directions, so a file under its final name is always whole; past the cap (or when the task's end could not be seen, `transfer.globus_task_unobserved`, or a verified upload's rename did not answer, `transfer.globus_rename_unanswered`), `globus_task_status` makes that rename when it sees the task succeed (a download's bytes are read first) and clears a download that did not. **Do not re-run the transfer blind** — a second copy of the same bytes races the first, so on a Globus env a transfer to a path whose earlier transfer is not yet in place (its task's end not seen, or a verified transfer's rename not made) sends nothing and returns `transfer.in_flight` with the call that resolves it; a rename that cannot be made says why (the tool's description has each case). A transfer that may run this long (a large directory) is one to start with `background=True`: the detached job has no watchdog over it, so it waits the task out and checks what arrived.

### From a laptop proof to a cluster run

A pipeline is proven where its build is told to. By default that is this machine, under docker; on a cluster the same directory then runs under apptainer, each stage in the `.sif` built from the image its record pins, and the first run there is the production run, so `run_production_pipeline` checks everything it can before submitting.

**Or the proof itself runs on the cluster**, and installing, fetching the data and testing there is one session:

1. **`freeze(…)`** each environment, then **`stage_apptainer_image(project, env, freeze_request_key)`** for each.
2. **The data, on the cluster**: `upload(…)`, or `download_reference_database(…, compute_env=<the cluster>)`. A reference that must be built there (an index): `acquire_reference_via_recipe(name, compute_env, freeze_request_key=…, command=…)` runs one command in the env's staged `.sif` on a compute node, into the env's common-data zone.
3. **`build_pipeline(description, compute_env=<the cluster>, project_name=<project>, prove_on_cluster=True, background=True)`**, the description's rows and params naming CLUSTER paths (scripts are still read here). The directory is copied into `<scratch>/<project>/pipeline_proofs/<name>/<stamp>/` and launched as step 4 below launches a production run, so a `.sif` that is not staged or a path that is not there is that launch's refusal, handed back, and nothing is built. Then `check_job(job_id, wait_s=300)` until it has exited: its log tail shows the SLURM job id and each change of state.
4. What comes back is the same `<workspace>/pipelines/<name>/`, its record and page saying where the proof ran, with the run's records pulled back under `runs/<stamp>/`. The directory that ran on the cluster is given that record and page, so a copy taken there is the proven pipeline too. Production is `run_production_pipeline(project, env, <name>, run_dir, samplesheet=<your csv>)`; by hand, copy the pipeline's files next to the data, write `samples.csv`, `sbatch launcher.sh`.

The wait is this machine's: it must stay awake with the ssh session open, the proof's time limit (`proof_timeout_s`, queue time included) cancels the manager job, and a build that is interrupted leaves the job running on the cluster (`scancel <job id>`, from the log).

**The front door is `run_production_pipeline(project, env, pipeline, run_dir, samplesheet=…)`** — one verb that runs a BUILT pipeline on WHICHEVER env you name, dispatching on `env.type`. On a **local** env it copies the pipeline into `run_dir` and starts `nextflow run … -profile local` as a background job (poll `check_job`). On the cluster:

1. **`build_pipeline(description, compute_env=<the cluster>)`** — the launcher carries that env's SLURM policy and modules, and `nextflow.config` the `.sif` path each stage's image will be staged at.
2. **`stage_apptainer_image(project, env, freeze_request_key)`** — idempotent .sif delivery, once per env the pipeline's stages run in (`run_production_pipeline` refuses with the exact calls otherwise).
3. **`upload(project, env, local_path, remote_abs_path)`** (×N) — push the data the samplesheet names, or point the samplesheet and `params.yaml` at data already on the cluster. Paths in the sheet are absolute AT THE CLUSTER.
4. **`run_production_pipeline(project, env, pipeline, run_dir, samplesheet=<local csv>, params={…})`** — copies the built directory into `run_dir` (fills one holding nothing the launch writes; refreshes an earlier build of the same pipeline in place; refuses one holding another pipeline, part of one, or a file the launch would write), checks images and paths at the locus and the shared files against what the pipeline was built with, `sbatch launcher.sh`, returns `job_id`, writes the manifest. No polling. The same `run_dir` again re-launches with `-resume`; given `samplesheet=` again, the corrected sheet (a failed sample's row fixed or left out, rows added) replaces the run's `samples.csv` and only the rows that changed run, with what reads them. `launch_params={…}` rides the launcher's command line for that one launch and is never written into params.yaml.
5. **`cluster_job_status(project, env, job_id, run_dir=…, wait_s=300)`** — the manager's SLURM row plus the run's tasks (finished, from `runs/<stamp>/trace.txt`; in flight, from Nextflow's log and sacct), counted per status and per stage and listed up to 50, the failed first; read `pipeline.verdict`. A task that fails stops only its own sample, so the verdict is `failed` once the run is over and `task_summary` counts the failed ones until then; each failed task (the first few) carries `log_end`, the end of its own `.command.log`: what it printed, and what the scheduler said of it. `pipeline.nextflow_error` is Nextflow's own report when an error stopped the run.
6. **`download(project, env, remote_abs_path, local_path)`** — pull `results/` back; sha256 round-trip (or Globus end-to-end).

Pre-submission exploration: `snapshot_project` (read-only recursive capped listings, `name_glob`-filterable) and `cluster_module_avail` (pick a real `module load X/Y.Z` line).

### What the generated files promise

Every pipeline directory `pipeline_render_nextflow` writes is **human-readable + re-runnable without the agent**:

- Everything a person changes is in `params.yaml` and `samples.csv`; `main.nf`, `nextflow.config` and `launcher.sh` say so in their first line and carry a comment for every choice they make.
- Each process's `script:` block holds the stage's command as written, with only its placeholders bound. A human reads main.nf and recognises the line.
- WHERE a stage runs is `nextflow.config`'s business: `-profile local` runs each stage in its image by digest under docker; `-profile slurm` runs it in the staged `.sif` under apptainer (`--cleanenv`: the image's own environment, never the login node's), one SLURM job per task. A stage with no staged `.sif` path carries `container = ''` and a `SET ME` comment naming the image digest.
- launcher.sh is the manager job: it sets `NXF_HOME=$PWD/.nextflow_home` (HOME is not writable from compute nodes), takes the run's stamp, and launches with `-resume`; the scheduler never starts it again by itself (`--no-requeue`: after a node failure the job is over, and the same launch resumes the run); each run leaves its own `runs/<stamp>/` (params.json, the samplesheet as read, trace.txt, report.html, timeline.html, nextflow.log, the job's .out and .err), never overwritten.
- **A sample that fails stops only itself.** `errorStrategy = 'ignore'` sets the failed task aside: that sample's later stages are not run, every other sample runs to the end, and the run then ends as a failed one (`workflow.failOnIgnore`). A cohort stage takes every row's files or none (`every_row` in main.nf), so it never runs over the samples that got through: put the sample right and launch again (its tasks and the cohort stages run, nothing else), or launch with a samplesheet that leaves it out. Nothing is retried and no request grows after a failure: a retry is one pipeline's own add-on, never the template's default.
- **An input file is never written over by a stage's output.** Nextflow links a task's inputs into the directory it runs in, under their own names, and a stage writes its outputs there by name: an input named like an output would be written over through the link, where the file lives. A process that reads a file with a name of its own (a samplesheet column's file, a param's file or family of files, a script, the samplesheet) checks those names against the files it writes before its command runs (`keep_inputs` in main.nf), and the run stops there when one matches. An output given as a pattern is not checked, and a command that names its input as the file to write still writes it.
- **A samplesheet saved by a spreadsheet is read as plain lines.** A byte-order mark, Windows or old-Mac line endings and a missing last newline are no part of any value. Nextflow's own reader drops them; a script that reads `samples.csv` itself does not. So a launch through `run_production_pipeline` writes the run's `samples.csv` from the sheet as it read it, and a pipeline with a stage that reads the samplesheet rewrites a hand-written one where it is, before anything reads it (`plain_sheet` in main.nf; bytes only, a sheet that is plain already is not touched).
- **A relaunch runs again only what changed.** `-resume` reuses a task whose command, image and inputs are the same. The slurm profile knows an input file by its path and size (`cache = 'lenient'`: a shared filesystem does not keep one date for a file on every node), so the files a person edits in place, `samples.csv` and the scripts in `bin/`, also reach the stages that read them as a checksum of what they hold (`checksum_of` in main.nf): an edit that keeps the file's size still runs those stages again. A data file replaced in place by one of the same size is not noticed; the config says so beside the setting.
- **A stage that asks for GPUs** gets, in the slurm profile, `clusterOptions = '--gres=gpu:N …'` and `containerOptions = '--nv'`; a CPU stage carries neither. `--nv` binds the driver userspace in (without it the tool sees the device but cannot load the driver), and on a node with no NVIDIA driver it is an error, hence the gate on the request.
- **A partition (`queue`) and `--qos` are emitted on PRESENCE** — a GPU job may legitimately have neither (the scheduler places gres requests itself on some clusters). When placement is `undeclared` or `partially_declared` the stage's block carries a one-line `// GPU placement:` note, because the config is the artifact a human re-runs.

### ssh ControlMaster pattern (no password prompts)

The user opens `ssh hpc-agent` in a separate terminal and leaves it open. Every bridge primitive uses ssh BatchMode and piggybacks on the ControlMaster socket. The agent never sees a password or key.

---

## Tests

`pytest tests/` — covers both layers: `env_honesty.check_build` for the env; the description checker, the generator, the directory writer and the proof for the pipeline (roster: `agent/skills/invariants.py`). Sanity tests verify the gates themselves catch a result that is missing or empty, a relative path, an undeclared placeholder, and a generated command that is not the written one. The suite runs on `./.conda_runtime/bin/python`.

### The intent grid

The suite tells you the code does what it says. The intent grid tells you whether what a user can MEAN reaches the right outcome: `docs/intent_corpus.json` is live-probed against the real registries and rendered to `docs/intent_grid.html`. A terminal can be green with the wrong tool in it (a name collision resolving to the wrong project); the resolver's duty there is disclosure — `SAME NAME, DIFFERENT PROJECTS` blocks with the `github_repo=` to re-run with — and judging the entry's own words remains the reader's call.

    pytest -m live && python scripts/build_intent_corpus.py && python scripts/render_intent_grid.py

**The intent corpus** (`tests/live/test_intent_corpus.py`) is a **ratchet, not a green suite**: each row is one real user intent with the outcome it deserves; a change detector fires on behaviour drift, and a correctness ratchet (`xfail(strict=True)`) fails-on-XPASS so a fix must be PROMOTED. Its rules:

- **Live, never mocked, and opt-in** (`-m live`) — a mocked corpus asserts only that our fixtures agree with our fixtures. Its pure integrity tests DO run on every push.
- **Assert on the DECISION, never on volatile registry state** — a corpus that goes red because a maintainer cut a release is one people learn to ignore.
- **Judgement vs observation** — `expect` is reviewed and never auto-written; only `actual_today` is re-probed.

It declares its own blind spots (`known_gaps`, rendered above the table, and tested). **FOUR row states, only two of them verdicts**: `ok`, `measured wrong`, `deferred`, and `the harness cannot check` (`expect.assertable: false`). The last two carry `is_correct_today: null` and count in NEITHER the numerator nor the denominator — `False` is a claim, `null` is the truth that nobody measured, and a meter that cannot tell them apart is not trustworthy about the rows it can grade.

### Measuring the agent

`scripts/experiments.py run experiments/<name>.yaml` puts one prompt to the agent in a fresh headless session (`claude -p` with the server attached, an empty workspace per run, the Docker images the run added removed after it) and writes one row per run — cost, tokens, tool calls, MCP outcomes by class, the artifact ladder — plus a report with pass@1, pass^k and cost-of-pass, and the same experiment across code revisions. The definitions in `experiments/` are a scenario corpus, one probe model, varied by scenario and by code revision: a run is judged by a rule (`completed` · `frozen` · `pipeline`: the server built it and its own run passed · `refused` with expected codes · `declined` · `asked`), plus an `expect` block over what the records say the tool did (whether the evidence ran the tool, accessions, a cohort stage) and any `required_codes` naming a capability the scenario exists to exercise; the criteria are artifact-level, never the route, the tool's name or a placeholder's spelling, and the report's catalogue of what tripped the agent is the deliverable. A definition may declare a compute world inside the run (`projects_access: access/local_run.yaml`). The runs land in the `experiments/` zone and are never tracked.
