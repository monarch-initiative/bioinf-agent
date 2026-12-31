# Roadmap — what is deliberately NOT in v1

This file is the canonical log of features **decided and deferred** to a later version.
Each entry records the ruling and, where one exists, the design already agreed — so a
future version starts from the decision, not from a re-derivation. v1 scope itself is
defined by the end-to-end claim: *name a tool → frozen validated image → a pipeline
written as a description and proven by running it → staged to the cluster → runs there →
its results checked where they were written → the run's own records* — judged on the
three artifacts a human reads (the ENV report, the build recipe, the pipeline's page).

An item here is **out of v1 by decision, not by accident**. Do not build one "helpfully";
re-scope it first.

---

## Deferred features (user rulings)

### nf-core / Snakemake pipeline EXECUTION
Ruled out of v1 2026-08-06: *"out of scope for v1 … i don't actually ever use these.
will want later though."* **Detection stays in v1** — `artifact_is_a_workflow` refuses to
synthesize an install from a workflow repo, and the refusal names the pipeline and why we
will not stamp a false green on the launcher.

**The "manifest of N envs" design is REJECTED (2026-10-11), not deferred.** A pipeline
will not be one upstream image per process, adopted and validated one by one. The agent
or the user packages tools into however many frozen environments make sense, and ONE
built pipeline may run several of them, one of our frozen images per stage (every stage
of a `build_pipeline` description names its own). An upstream pipeline's own per-process
images are never adopted. Do **not** wire up an engine-freeze route as a shortcut either —
freezing the Nextflow engine and building on it would record a passed proof while every
process ran in images this system never saw.

### Long-read base-modification (5mC/m6A) methylation routing
A real user ask, parked. The pod5 test data shipped 2026-06-04; the methylation routing
follow-up was never built.

### Batch / parallel installs as a product promise
Dropped as a v1 promise 2026-07; the **foundation stays** (background detachment, store
locking — the locking was bought by detachment, not parallelism). Do not rip out the
foundation; do not re-promise parallelism without a new ruling.

### Publication / methods-section renderer
Explicitly not v1 — but the **information** must all be in the artifacts (a missing
captured version is a v1 defect; a missing methods-paragraph renderer is not). A later
`.py` script over the records (an env's recipe and attestation, a pipeline's
`.pipeline/pipeline.yaml`) is expected to be trivial if v1 captures everything.

### LLM-in-the-loop identity eval
The intent corpus carries rows deferred on an identity judgment no harness can grade
mechanically (is this package the tool the user *meant*?). They close when an
LLM-in-the-loop eval exists to grade the ride's judgment, or they stay declared. Not by
enumeration, and never by a tool-name table.

### New meters / new MCP tools
Standing exclusion for v1 ("ship, don't scaffold"). The intent grid is maintained as-is, not
extended. The outcomes dashboard and its coverage overlay were removed in 2026-10; the
outcome-tag ratchet in the test suite is the only meter the vocabulary keeps. A bioconda
"fast lane" tool was declined 2026-10-11: a draft-less `freeze(env_name, tools=[...])`
already adopts the BioContainer by digest and validates in it, and
`agent/operator_instructions.md` says so.

---

## Post-v1 structural programs (from the 2026-08 architecture review)

Adopted 2026-08-31 as standing input; each item gets resolved, scheduled post-v1, or
consciously waived — scope calls are the user's.

1. **Type records at construction, seam by seam.** Runtime constructs typed observations
   (`extra="forbid"`, no defaults — the `ShippedBinary` discipline); retire checking
   clauses as types absorb them. Typed so far: `ShippedBinary` and `ToolIdentity` at the
   EnvCache write and the serve (WELL_FORMED), and the whole pipeline side: a description
   parses into typed models and the record generated from it is a `PipelineRecord`,
   constructed and never merged. The install draft itself is still a dict, held in shape
   by compensating controls (PATCHABLE_KEYS, core_data leaves, one-reading lint). Parked
   until re-scoped.
2. **Make observation-vs-claim structural.** Append-only observation log (runtime-only
   writer) + agent-writable claims overlay; a record is a fold of the two. Kills the
   anchor-laundering defect class by construction rather than by fill-only rules.
3. **Schema-driven rendering.** Annotate model fields with display semantics; render
   generically. "The page shows what the record holds" becomes structural instead of
   being policed by parity tests over hand-per-field renderers.
4. **Scheduled real-bytes canary.** A nightly/weekly job running the docker-tier tests
   plus one end-to-end freeze→build on a canary tool (+ apptainer smoke where available),
   so ecosystem drift (bioconda metadata, registries, apptainer versions) surfaces
   without a human driving a sea trial. CI infrastructure, not a meter.
5. **Shrink the served tool-surface *schemas* — never the menu.** The always-resident
   schema/docstring mass of the LOW_LEVEL tools can be served deferred/on-demand. Every
   tool stays POSITIONED and discoverable (`tool_surface.py` + its build-failing lint) —
   the 24-unmentioned-tools gap caused a real freeze bypass and must not be reopened.

---

## Known-open items that ride along (not features, recorded so they aren't lost)

- The perl tier cannot build an **XS module** in-image (conda-forge perl records a
  relative `cc` path; MakeMaker ignores sysroot overrides). Pure-Perl works.
- `freeze_from_image` refuses a **multi-arch index digest** (correct) but nothing
  resolves the per-arch child digest yet, so an authors' multi-arch image is unusable.
- `REFUSAL_REASONS` still lacks a *"a human must fetch this"* value for
  registration-gated tools (the resolver has world-describing vocabulary for workflows
  only). **Waived for v1, 2026-09-16, after re-measuring rather than re-reading.** The
  case this was filed under — a same-name squatter winning silently — no longer happens:
  `resolve('cellranger')` and `resolve('dorado')` both emit a `SAME NAME, DIFFERENT
  PROJECTS` block naming `10XGenomics/cellranger` / `nanoporetech/dorado` with the
  `github_repo=` to re-run with, and the `install_call` carries it as comments. The
  resolver states the fact and the ride decides, which is the designed behaviour. A
  dedicated refusal state would add a second, name-shaped answer to a question already
  answered by disclosure.
- **Over scp, one upload is at most 5 GiB**, a file or a directory's total
  (`transfer._MAX_TRANSFER_BYTES`): nothing heavier goes through a head node, a `.sif`
  included (`stage_apptainer_image` sends it through `upload`). Over Globus size is no
  limit, and a heavier upload is a background call's. A cluster with no Globus endpoint
  therefore has one route for larger data, a compute node pulling it from a URL; a larger
  file that exists only on this machine has none there.
- **Globus moves data between this machine's endpoint and the cluster's, nothing else.**
  Data that sits on a third endpoint (a sequencing core's collection, a collaborator's)
  cannot be pulled onto the cluster through the agent: it is moved there by hand, or
  fetched by URL where the collection offers one.
- **A download is not weighed on any wire**: its size is not known before it starts, so
  results pulled back over scp go through the head node whatever they weigh.
- The accelerator probe's reach: loader-reachable `libcud*.so` layouts (or a
  *bundled-runtime* state for `accelerator`) — the docker-gated half of
  `tests/test_accelerator_probe_reach.py` fails loudly the moment the probe is widened.
- **Whether a check ran a tool is read from the check's text.** The ENV report's `ran` /
  `found` label is a reading of the command, not an observation of the run: a command
  whose first word is another program and whose arguments name the tool reads as a run
  (`java -version samtools`), and a check an agent writes that ends
  `… || command -v tool` is taken apart on the build path only (an image adopted as it
  is runs it whole). The label does not decide whether a record is kept: every
  agent-written check must also fail in an image without the tool.

### The written pipeline: what it gives up, and what is open

Recorded 2026-12-28, the entries on a failed sample rewritten 2026-12-29, the entries on a
task that never started, on where a run reads and on the first runs on a real cluster
added 2026-12-30.
`build_pipeline` (a pipeline written as a description, generated, and proven by running
it) replaced the recorded-run design. These are the things that design did and this one
does not, the limits of a proof run on a cluster, and the limits of a run. Each says
what is true today so a later block starts from it; where one is a ruling it says so.

- **The written pipeline has run on one real cluster, at up to 25 rows.** On 2026-12-30
  the whole path passed there, over the Globus wire: two images staged, a reference
  fetched and indexed on a compute node, reads uploaded, the proof, a production launch
  with a failing row (that sample failed with the aligner's own words and the others ran
  to the end), the corrected relaunch (what had finished was reused), a first launch into
  a directory that already held a file, a stage that runs its script by name, a task the
  scheduler refused (the run ended in order, the scheduler's words in the answer), the
  same failing row among 25 (left out of one relaunch, put back corrected in the next:
  the 72 finished tasks were reused each time), and the results pulled back and
  compared, and a task killed for memory and one stopped at its time limit (each was
  reported failed with nothing saying why; each report now does). Not yet run there:
  more than 25 rows, a queue that makes a job wait, a node failure, a
  GPU stage, an upload over 5 GiB, and the scp wire. The path was rehearsed first on a
  local stand-in (one container with a real SLURM and its accounting, Apptainer,
  Nextflow and Lmod, kept in no repository), which showed the refused task that left a
  run waiting; the cluster showed what a stand-in cannot: a login node that does not
  yet see the files a transfer wrote a moment ago, and a Globus task that tries a path
  that is not there for a day.
- **One stage cannot be run on a cluster by itself.** `run_command` tries one command
  line in a frozen image on this machine only. On a cluster the unit is the whole
  pipeline (`build_pipeline(…, prove_on_cluster=True)`), or one data-preparing command
  on a compute node (`acquire_reference_via_recipe(…, freeze_request_key=…, command=…)`).
- **A proof starts from nothing every time.** Each build proves in a fresh directory,
  on this machine and on a cluster: a build after one stage's command changed, or after
  a proof that failed, runs every stage over the example rows again. A production run
  is different: a relaunch into its directory reuses what finished.
- **A failed sample's own later stages, and every cohort stage, wait for a relaunch.**
  Ruled 2026-12-29: every other sample runs to the end by default (`errorStrategy`
  answers `'ignore'` for a task that began, and the run ends as failed,
  `workflow.failOnIgnore`). A cohort stage takes
  every row's files or none (`every_row`), so a table over the samples that got through
  is never made by accident: launch again into the same directory with the row put
  right, or with a samplesheet that leaves it out.
- **A task that never started stops the whole run, whoever stopped it.** Not a ruling:
  the alternative was measured. A task whose job the scheduler refuses (a stage asking
  for more memory than any node has) and that is set aside like a failed sample leaves
  Nextflow 25.04 waiting for it for ever: the manager job sat until its time limit and
  nothing said why. So a task with no `.command.begin` ends the run in order
  (`errorStrategy` answers `'finish'`), with the scheduler's words in the answer. The
  same rule takes a job cancelled while it waited in the queue: a person who cancels one
  queued task to drop one sample ends the run that way too, some minutes later, and
  launches again with the row left out.
- **A run reads only where the access file lets the project read.** Ruled 2026-12-30:
  projects_access.yaml is the boundary of what a project's work may look at. A launch,
  on a cluster or on this machine, and a build that proves on a cluster refuse a
  samplesheet or parameter path outside the project's part of the agent's scratch, the
  common-data and pipelines zones and the directories the project grants with `exec`
  (`run_production.inputs_not_granted`), from the access file alone and before the path
  is looked for. What that does not bound: the gate reads the path as written, so a link
  inside a granted directory is followed by the job (the filesystem's own permissions
  are the backstop); a script a stage runs opens whatever its image is given to see; and
  a build that proves on this machine names no project, so the paths its description
  names here are not asked about (nor are `run_command`'s). A launch on this machine
  over the bundled test data needs that data copied into the project's part of the
  scratch (`upload`) or its folder granted. Not run on a real cluster: the refusal is
  read off the access file, before any of those paths is looked for there.
- **Nothing is retried, and no request grows after a failure.** Ruled 2026-12-29: not a
  default. A retry, a larger request on a second try, or another failure policy is one
  pipeline's own add-on, and a description has no field for one yet. Today it is a hand
  edit to `nextflow.config` in the run directory: a launch reports the file as edited
  (`edited_since_render`), a later build that would write over it is refused until the
  edit is set aside or carried forward (`run_production.run_dir_edited`), and no proof
  covers it.
- **A stage cannot name its own partition or QoS.** A description sizes a stage (`cpus`,
  `mem`, `time`, `gpus`); where it is placed comes from the compute env's `slurm` block
  (`partition` for every CPU stage, `gpu: {partition, qos}` for a GPU one). A stage that
  needs another partition (a high-memory one) is the same hand edit to `nextflow.config`.
- **Why a task failed is read for the first five that failed, and on a cluster.**
  `cluster_job_status(…, run_dir=…)` carries the end of each one's own log (`log_end`,
  2,000 bytes of `.command.log`); the rest are named with their work directories. The
  scheduler's state for a failed task's job (`scheduler_state`, when it says more than
  the task could: out of memory, cancelled, a node that failed) and what exit 140 means
  (`exit_means`: the time limit) are carried for the first fifty. A failed proof carries
  the same, on this machine the log only. For a production run on this machine
  the trace names each failed task's work directory and nothing reads the log.
- **A task killed for memory is reported failed about seven minutes late.** The
  scheduler kills the whole job, so the task leaves no exit status, and Nextflow waits
  for one (its `exitReadTimeout`, there for a filesystem slow to show a file) before it
  calls the task failed. Measured on a cluster: killed 4 seconds in, reported after
  7 minutes. Meanwhile the status shows the task as SUBMITTED with the scheduler's
  state (`OUT_OF_MEMORY`) beside it. A task stopped at its time limit is reported at
  once. Nothing sizes a request from what a task used, and nothing asks for more after
  a kill: raise the stage's `mem` or `time` and launch again.
- **On a cluster a relaunch does not notice a data file replaced in place by one of the
  same size** (`cache = 'lenient'`: path and size, no date). It does notice an edit to
  the samplesheet or to a script (`checksum_of`).
- **Nothing larger than a few dozen samples has run.** The largest runs are 40 rows on
  this machine (121 tasks) and 25 rows on a cluster (76 tasks). The generated config
  holds a run to 500 jobs queued or running and 100 submissions a minute; neither
  number, nor the manager job's own request, has been measured against a large
  samplesheet. Ruled 2026-12-30: 500 stays the default, a middle value, since what a
  scheduler allows one user is each system's own; a pipeline's `nextflow.config` says
  where to raise or lower it.
- **How a reference was built is not in the pipeline's record.** The record anchors
  every shared file a param names; what made the file is recorded beside it
  (`.run_command.jsonl`, `<file>.source.json`, an acquisition's manifest and sha256
  sidecars), and `pipeline.html` does not show it.
- **Time and memory are recorded, never enforced.** Each task's time, CPU use and peak
  memory are in every run's `runs/<stamp>/trace.txt`, beside Nextflow's `report.html`
  and `timeline.html`. The proof's are in the record, on the page beside each stage's
  request, and in `build_pipeline`'s answer (`stages[].measured`): the cluster's own
  numbers when the proof ran there. Nothing refuses a pipeline whose trace lacks a
  value, no request is sized from them, and the record does not say whether a proof on
  this machine ran under emulation (the page says it may have).
- **A pipeline directory written by an earlier version does not load.**
  `run_production_pipeline` refuses it (`run_production.pipeline_record_invalid`) and
  `list_installed_pipelines` lists it with the reason its record could not be read. The
  remedy is to build it again from its description; nothing converts one.
- **A reference replaced by one of the same size is not always caught at launch.** A
  launch compares a file by its sha256 on this machine (up to 2 GiB), and on a cluster
  by its size and by the sha256 a finished download left beside it
  (`<file>.source.sha256`) when the build recorded one; an index's family of files and a
  directory are compared by every file's name and size, here and there. Nothing is
  hashed on a login node and no file over 2 GiB is hashed anywhere, so bytes changed in
  place under the same name and size are not seen: the answer says such a file is
  unchanged by size and that its bytes were not read. A directory of more than 2000
  files keeps no listing and is reported as not compared, the launch downgraded
  (`run_production.reference_unverified`). A path the pipeline was not built with (one
  built on a laptop and pointed at the cluster's files) is reported as that and compared
  with nothing, and the marker a cluster download writes as its last act
  (`.acquired_<name>`) is read by nothing.
- **A proof on a cluster hashes no result.** Each published result is recorded with its
  size (nothing is hashed on a login node); a proof on this machine records its sha256
  as well.
- **The wait for a proof on a cluster is this machine's.** It must stay awake with the
  ssh session open. The time limit counts queue time; a build that is interrupted
  leaves the job running (`scancel <job id>`, from the job's log); a download of the
  run's records that is still in flight after three tries fails the proof, with the run
  left in its directory on the cluster.
- **The cluster's copy of a proven pipeline can be left without its proof.** The record
  and page that carry the proof are written over ssh into the directory the proof ran
  in, once the proof has passed. A session that dropped by then leaves the ones written
  before the run; the build's answer says so (`proof.cluster_copy`) and names the
  directory on this machine that is the proven one.
- **A result is checked for existence and size, not for its type**, and a description
  has no way to name a service a stage needs while it runs (`start_service` serves the
  session, not a pipeline).
