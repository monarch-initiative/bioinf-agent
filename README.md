# bioinf-agent

An AI-driven bioinformatics assistant primarily designed to perform the following:

- install bioinformatics tools
- build containerized environments
- bridge data and environments between local and external compute (HPC for now)
- validate the containers / installs worked by running test (or real) data through them
- creates installation reports, environment build recipes, and for every pipeline a page saying what it does, how to run it and what its test run produced
- create data processing pipelines that leverage the previously installed and validated environments
- intended to scale up bioinformatics workflows reliably via on rails agentic capabilities
- work on your local machine should perform without issue, however only certain HPC features are supported. See below
  - Globus Connect for file transfers, or scp over the login node when Globus is not configured
  - SLURM
  - Lmod (Lua-based environment module system)
    - apptainer module
    - nextflow module (will run nextflow through a slurm script, as nextflow itself is a management process)

This repo acts as an MCP server for agentic orchestration of bioinformatics on your local and HPC systems. We've tried to 
limit the agent's capacity to perform unintended behavior by leveraging a `projects_access.yaml` file that declares where and how the agent is allowed to do its work, editable in a gui based menu system. Full agent contract found in [CLAUDE.md](CLAUDE.md). The idea is you create an ssh profile and login to the system yourself (if connecting to an HPC). Then the agent can piggy back, run jobs on your behalf using the declared settings / locations from the projects_access.yaml, after proving a pipeline on your own machine with test data first, before launching larger scale production level jobs (or simply just generating those jobs scripts for you for review). Once you close the connection the agent no longer has access. Installation and setup of environments directly on the HPC can be cumbersome or impossible without the appropriate permissions. Our system by default builds and runs every environment locally as a docker image, and ships to external compute resources as an apptainer `.sif` file to get around these install limitations. 

---

## Quick setup

### Initial local setup

Apart from the code within this repo, you will need Docker (the daemon) running and an MCP client (we specifically developed and tested with Claude Code). Other agents in theory could also drive this system, but we have not tested this. The idea is to clone the repo, run the `setup.sh` and `config.sh` steps to provide the agent with the necessary toolset, context, and locations where it may do work. By default, it will use your home directory to place a bioinf_workspace directory where it can perform its work and will only write there if no other locations are provided.


```bash
git clone https://github.com/monarch-initiative/bioinf-agent
cd bioinf-agent
./scripts/setup.sh          # the system builds itself — allow time for multi-GB downloads
./scripts/setup.sh --check  # systems check only — PASS/FAIL per requirement, every FAIL names its fix
./scripts/config.sh --web   # the settings menu, in your browser (recommended, run without --web option for terminal based menu)
```

## Step 1 — build the system: `setup.sh`

The clone itself is small — git tracks only code. `setup.sh` downloads and builds
everything else **into the repo directory**, untracked. This produces a core set of bioinformatics tools and test files intended to aid in the agent's installation and validation efforts for any given request. This allows the agent to test out any pipelines it creates with available test data, or generate its own given its set of tools. This setup.sh process happens in 5 steps:

- installs a private conda miniforge at `./.miniforge` (never touches any conda your
  machine already has)
- creates the runtime env at `./.conda_runtime` and installs the agent into it along
  with the Globus CLI for file transfers (if applicable)
- pulls the core toolkit env into `./envs/`
- pulls the test-data corpus into `./resources/` — chr22 reference plus real sequencing
  datasets for validating tools (the multi-GB part)
- runs the systems check — every FAIL names its fix

Re-runs will skip what already exists and never delete anything that already exists.

What the agent **produces** — environments with their reports and recipes,
built pipelines — lands *outside* the repo, in `~/bioinf_workspace` by default.

## Step 2 — declare your compute: `config.sh`

Step 1 gave you a complete local system. This step tells the agent **what it is
allowed to touch beyond it** — which machines it may compute on, and which of
your directories it may reach. It is technically optional: installing,
validating and freezing tools on this machine needs no configuration at all and will default to a directory in your home called `~/bioinf_workspace`. Declaring external compute and projects is how you use the system at
scale to leverage an HPC cluster running real experiments over your data, with the
agent doing the shipping, submitting and fetching.

```bash
./scripts/config.sh --web        # the settings menu, in your browser (recommended)
./scripts/config.sh --show       # print the current configuration
./scripts/config.sh --validate   # rc 0 when the agent's loader accepts it
./scripts/config.sh              # the same menu, but in the terminal
```

The menu edits one file — `~/.bioinf_agent/projects_access.yaml`. If it isn't declared here, 
the agent isn't meant to touch it. You declare two things: compute environments, and projects, 
along with the permissions allowed for each. 

Hand-editing the file is also fine, but a menu save rewrites it (dropping hand-written
comments) — the previous version is kept with an extra extension of `.bak`.


### Defining compute environments

- **Compute environments** — the machines the agent may use: `local` (this
  machine) and/or `ssh` (an HPC cluster / external compute resource). Each env
  also names the agent's own working zones on that machine — scratch space,
  shared reference data, environments (staged images, each with its record beside it), and pipelines (built pipelines copied there to run). All four directories are required for each compute env, with defaults provided. This system was developed around apptainer and nextflow for scaling up bioinformatic workflows. If your system uses an Lmod system for module management, we recommend setting the apptainer and nextflow modules within the configuration menu. These are the module paths you would normally load with a `module load your/module/path/here` command, so the agent knows to use them to run your data.

#### How to leverage an HPC (recommended)
If you want to leverage an HPC to run your bioinformatic workflows, we recommend setting up an ssh profile. To do so, paste the following template into your home `~/.ssh/config` file and change the `HostName` and `User` fields to match your HPC information instead.
```

# ─── hpc-agent ─────────────────────────────────────────────────────────────
# The agent's connection to external compute. Reuses an interactive ssh session
# YOU open via `ssh hpc-agent` so the agent never sees your password.
#
# Daily flow:
#   1. Open a terminal:   ssh hpc-agent     ← prompts for password, opens session
#   2. Leave that terminal sitting.
#   3. Agent's `snapshot_project()` calls piggyback on this open session.
#   4. Close the terminal when done → master connection ends immediately.
#
# ControlPersist=no means the process dies the instant the interactive terminal exits.
Host hpc-agent
    HostName your.cluster.edu
    User yourUserName
    ControlMaster auto
    ControlPath ~/.ssh/cm-%r@%h:%p
    ControlPersist no
```

Then in the `./scripts/config.sh --web` menu set an ssh compute env with `hpc-agent` under the `SSH HOST/ ALIAS` option. If your system uses SLURM and Lmod for software modules, you should set these options accordingly. Before, or during your agent session, you will need to login via `ssh hpc-agent` (and `globus login`, if you configured Globus) in separate terminals. 

### Defining projects

- **Projects** — named pieces of work. A project will define which compute envs it
  may use, and which of **your** directories on those machines the agent may
  see (e.g. your lab's data directory, your run's output directory). These are different directories than the compute envs.


### Permissions for compute envs and projects

- **Directory permissions** — a separate grant per directory, and they don't
  imply each other: `file_name_only` (list what's there), `upload` (put new
  files in), `download` (fetch files out), `exec` (run jobs there). Anything
  not granted is denied, and there is no delete/overwrite grant at all.
- **Where a pipeline run reads** — only the project's own part of the agent's
  scratch, the common-data and pipelines zones, and the directories the project
  grants with `exec`. A samplesheet or a parameter that names a file anywhere
  else is refused before the launch, on a cluster and on this machine alike: to
  run on data in another folder, add that folder to the project.

**Before work can be done on your HPC system:** open `ssh hpc-agent` in a separate terminal and login to your external compute resource and leave
it open. Every bridge call uses that ControlMaster socket in BatchMode. To confirm a
live session exists run `ssh -O check hpc-agent` or simply ask the agent if running in an interactive mode. 



## Running the system

This repo is an **MCP server**: a local program that holds the agent's tools (install, freeze, try a command, build a pipeline, …),
and waits to be asked to run them. It has no chat interface and no AI of its own, it simply waits for requests from a client. 
The AI lives in an **MCP client**, which hosts the conversation, decides which tool each request needs, and calls it. We developed against [Claude Code](https://claude.com/claude-code), but the tool surface is plain MCP, meaning any MCP client could drive it in theory.

The general idea: **launch your agentic client from this repo's root, on the machine where
you ran setup**. From there the client reads [.mcp.json](.mcp.json), starts the
server automatically as a subprocess, and uses its tools to orchestrate the work —
and that machine is where everything the tools need lives: the Docker daemon, the
built system, your artifact store, and your open ssh session to the HPC.

Three ways to use the system (all use the same engine under the hood):

- **A terminal** — `cd bioinf-agent && claude`, then simply ask/tell the agent about your 
  bioinformatics needs. Approve the `bioinf` server the first time it prompts.
- **The VS Code extension** (recommended) — open the `bioinf-agent` folder and start a
  Claude Code session there. Identical to the terminal underneath; the IDE is just a
  window onto it.
- **Headless, for scripting** — `claude -p "install samtools 1.21 in a container I can take to our cluster"
  --allowedTools "mcp__bioinf__*"` runs one request with no interactive session; the
  tool grant flag is required or every call is denied. `scripts/experiments.py` runs such
  sessions from cold, in bulk, and measures them (see its docstring and `experiments/`).
- To give the agent access to your HPC, you will need to login with the ssh profile you setup `ssh hpc-agent`
- To give the agent access to globus connect for file transfers, you will need to login to globus via a `globus login` command

What does **not** work: Claude in the browser at claude.ai. A web session runs on
Anthropic's servers, not your machine — it cannot see your Docker daemon, your built
system, your artifact store, or your ssh session. The
client has to run where the system lives.


## How it works

One agent, three territories: The code repository (the **system** itself), your local machine workspace, optional external compute workspace. The repo is the **system** (rebuildable, disposable);
what it produces lands in your **artifact store** (version-independent, saved outside of the repo);
and everything beyond your machine is reachable only through the **projects_access file**:

```mermaid
flowchart TB
    you(["You + an MCP client (Claude Code)"])
    access[/"THE ACCESS FILE · ~/.bioinf_agent/projects_access.yaml<br/>which machines + directories the agent may touch"/]

    subgraph system[" THE SYSTEM · this repo, self-built by setup.sh "]
        agent("bioinf agent<br/>MCP server")
        core[("core tools + test data<br/>./envs · ./resources")]
        agent --- core
    end

    subgraph store[" YOUR ARTIFACTS · ~/bioinf_workspace "]
        reports("environments/&lt;env&gt;/<br/>the record of each frozen environment:<br/>env report · build recipe (the image itself is in Docker)")
        containers("pipelines/&lt;name&gt;/<br/>built and proven pipelines, ready to copy next to the data")
    end

    subgraph hpc[" EXTERNAL COMPUTE · your HPC cluster "]
        jobs("SLURM jobs over your real data")
    end

    you -->|plain-language requests| agent
    access -. gates every remote call .-> agent
    agent -->|install · validate · freeze| reports
    agent -->|build from a description · prove by running it| containers
    reports -->|staged up as .sif| jobs
    agent -->|submit · status · fetch| jobs

    classDef sys fill:#6366f120,stroke:#6366f1,stroke-width:1.5px
    classDef art fill:#10b98120,stroke:#10b981,stroke-width:1.5px
    classDef ext fill:#f59e0b20,stroke:#f59e0b,stroke-width:1.5px
    classDef gate fill:#ef444415,stroke:#ef4444,stroke-width:1.5px
    classDef person fill:#8b5cf620,stroke:#8b5cf6,stroke-width:1.5px
    class agent,core sys
    class reports,containers art
    class jobs ext
    class access gate
    class you person
    style system fill:none,stroke:#6366f180,stroke-width:1px
    style store fill:none,stroke:#10b98180,stroke-width:1px
    style hpc fill:none,stroke:#f59e0b80,stroke-width:1px
```

---


## Examples

### What it will decide for you — the defaults

You drive the system in plain English, and it fills in whatever you leave unsaid.
Everything below is a default, not a rule — say otherwise in the request and it should do
otherwise. (The last six rows need an external compute env defined in the config step during setup)

| Request | Default behaviour |
|---|---|
| *"Install samtools."* | Installs the latest version. The authors' own published image is tried first, then conda; when the community already publishes a pre-built container for a conda package, that image is used as-is (pinned by its digest) instead of building a new one. |
| *"Install samtools 1.21."* | Installs exactly 1.21. The report shows the version you asked for next to the version that actually went in, so a substitution can never slip by. |
| *"Install samtools 1.21."* — when this machine solved that last month | Nothing is re-installed: the environment built last time is returned as-is, matched by its digest. You can also just ask *"what's already installed here?"* |
| *"Install somalier 0.9.99."* — a version that was never released | Refused, and the refusal says where it looked. The system never swaps in a different version just to make the request succeed. |
| *"Install cellranger."* — a name that several unrelated tools share | The name alone can't say which one you mean, and the system says so: its suggestion arrives flagged with every project that owns the name (10X Genomics' single-cell pipeline; an R spreadsheet utility) and with how to pin the right one — the wrong tool can never go in silently. |
| *"Install fastp, HISAT2, samtools, and htseq-count."* | All four go into one conda environment — they come from the same packaging world, so they can be installed and run together. Each tool is still validated individually. |
| *"Install HISAT2, htseq-count, and DESeq2."* | HISAT2 and htseq-count share one environment; DESeq2, an R package, gets its own. Each packaging world gets its own environment — mixing a full R stack into a command-line environment makes installs fragile — and a pipeline's page states which stage runs in which. |
| *"Install this tool from GitHub — it isn't packaged anywhere."* | Built from the authors' own repository, pinned to an exact commit — and every build command is recorded as either lifted verbatim from a named file of theirs or authored by the agent, so the recipe carries its own audit trail. |
| *"Download the human reference genome"* | There is only so much the agent can infer, but will likely result in the latest release of the human genome (hg38.fa) from UCSC or Ensembl being downloaded to the common resources directory with a verifiable URL and traceable provenance. Alt contigs may or may not be included. More specific user supplied context and specification will allow the agent to make the proper decisions for your needs. | 
| *"Install STAR and check that it actually works."* | The latest version will be installed and test read data run through it, inside the image that ships: a matching test dataset is picked from the bundled corpus. "Works" means the command exited cleanly and wrote its files; what is in them is for the agent to read and report, the system checks that they exist and are not empty. |
| *"Download the human reference genome onto the cluster."* | The agent keeps the download off the login node: it runs as a job submitted to the scheduler (SLURM), so a compute node pulls the data straight onto the cluster and records its checksum. |
| *"Upload these fastq files to the cluster."* | Copied up, then checksum-verified on the far side before the transfer is called done. Plain scp by default, which carries at most 5 GiB in one upload (a file or a whole directory) so the cluster's shared login node is not loaded. If you configured Globus, every transfer uses it instead and size is no limit: a large upload runs in the background and is checked when it lands, and a transfer that outlasts one wait (about nine minutes) hands back a task id to check on later. Data that has a URL can also be fetched straight onto the cluster by a compute node. This is a generic request, but the more context here the better so the agent knows exactly what you need. |
| *"Make sure this pipeline works on the cluster."* | The pipeline's own test run happens on the cluster: the images are staged, the generated directory is launched there over a few example samples exactly as a real run is (`sbatch launcher.sh`), the job is waited for, and the pipeline is kept only if every stage finished and every result is there. Its page then says where it was tested, with each task's time and peak memory as measured on the cluster. Your own run is the same directory with your `samples.csv`. |
| *"Run the pipeline over the data in my project directory."* | The built pipeline (a readable workflow plus a SLURM launcher) is copied into the run directory with your samplesheet, the images and every input path are checked on the cluster, the job is submitted, a record of the submission is saved, and it gets out of the way. Ask later *"how's the job doing?"* for status, and *"grab the results"* to fetch the outputs back, verified. |
| *"Submit the job."* — with no account, partition, or memory given | The account and partition you declared for the cluster fill in what you left out. A pipeline stage with no stated size gets a small default request (1 CPU, 8 GB, 4 hours), marked in the generated config as not sized for your data. It can also read the available partitions and QoS off the live cluster for you. |
| *"Write the outputs to my colleague's directory."* — one you never granted | Refused, before anything touches the cluster. And there is no delete permission to grant at all, while uploads only ever write *new* files — the transfer surface cannot overwrite anything, anywhere. |

### Simple example — install a single tool

> *"Install samtools 1.21"*

What the system does:

- picks the best install route from a ranked ladder, the authors' own image first, then conda — and for a clean
  conda tool like samtools it doesn't build anything: the community's pre-built
  container image is adopted, pinned by its digest
- validates samtools **inside that exact image** — the check runs in the bytes that
  will ship, not against whatever happens to be on your machine's PATH
- registers the image by its content digest — ask for samtools 1.21 again next month
  and you get the same solved artifact back by hash, no re-install

What you end up with: the environment itself is a **container image in your local
Docker daemon**, registered by digest. Its paper trail lands in `~/bioinf_workspace/environments/{name}/`:

| Artifact reports | Description |
|----------|-----------|
| `{name}.ENV.html` | the env report — requested vs installed, evidence, validation locus |
| `{name}.recipe.md` / `.recipe.yaml` | the build recipe — rebuild the image with no agent involved |
| `{name}.attestation.json` | in-toto/SLSA provenance |

| Artifact environments | Description |
|----------|-----------|
| the env image — in your local Docker daemon | for a clean conda tool like samtools, this is the community's pre-built BioContainer, adopted and pinned by content digest (`docker image ls` shows it) — the thing that actually runs; no image file is written anywhere |
| its registry entry — `~/bioinf_workspace/environments/_env_cache.json` | maps your request to that digest, with the full package list and where validation ran — this entry is how the same ask next month comes back by hash instead of re-installing |
| `environments/{name}/{name}.tar` — only for an image built here | a registry-free `docker save` of the image, written beside its record when the environment is frozen. An adopted image like this one has none: it is pulled again by its digest |
| the `.sif` — only once it ships | the Apptainer conversion happens **on your machine** (apptainer running inside a pinned Linux container, so it works even on a Mac) and the finished `.sif` is what is uploaded, with the environment's report and recipe beside it; until you ship somewhere, it does not exist |

<!-- example:mapped_reads:begin · generated by scripts/readme_example.py from examples/mapped_reads/ · edit the script or the description, never this section -->
### A worked example, captured from a real run

> *"Map my paired-end reads to chr22 and count the confidently mapped reads per sample, as one table for the batch. I will re-run it on more samples later, on my laptop or on our cluster."*

This section is written by [scripts/readme_example.py](scripts/readme_example.py), not by hand: the script makes the calls an agent makes for this request, in an empty workspace, on the test data `setup.sh` fetched, and pastes in what the server answered, the directory it left and the table it produced (`<resources>` is the checkout's `resources/`, `<workspace>` is `~/bioinf_workspace`; the one-line notes beside the directory's entries are the script's own). Run the script again and the section is rewritten; a test fails when the two disagree.

**The agent writes the pipeline down.** This is the whole of it ([examples/mapped_reads/description.yaml](examples/mapped_reads/description.yaml)): the samples to prove it on, the shared inputs, each stage as one command line in a named environment, and the results to publish.

```yaml
# The pipeline description the README's example builds. <resources> stands for the
# checkout's resources/ directory (scripts/readme_example.py fills it in).
name: mapped_reads
about: Map paired reads to chr22 and count the confidently mapped ones, per sample and as one table.
samples:
  columns: {r1: file, r2: file, assay: value}
  rows:
    - sample: HG00096
      r1: <resources>/core_test_data_hg38/short_read/paired_end/exome/HG00096_SRR1517830_10K_R1.fastq.gz
      r2: <resources>/core_test_data_hg38/short_read/paired_end/exome/HG00096_SRR1517830_10K_R2.fastq.gz
      assay: exome
    - sample: NA12878
      r1: <resources>/core_test_data_hg38/short_read/paired_end/wgs/NA12878_ERR001268_10K_R1.fastq.gz
      r2: <resources>/core_test_data_hg38/short_read/paired_end/wgs/NA12878_ERR001268_10K_R2.fastq.gz
      assay: wgs
params:
  index: {prefix: <resources>/core_test_data_hg38/genome/chr22.fa}
  min_mapq: {value: "10"}
  combine_script:
    script:
      name: combine.sh
      text: |
        #!/usr/bin/env bash
        # combine.sh <directory holding every sample's .mapped.txt> <samples.csv>
        set -euo pipefail
        printf 'sample\tassay\tmapped_reads\n'
        tail -n +2 "$2" | while IFS=, read -r sample r1 r2 assay; do
          printf '%s\t%s\t%s\n' "$sample" "$assay" "$(cat "$1/$sample.mapped.txt")"
        done
stages:
  align:
    env: bwa
    cpus: 2
    run: bwa mem -t {cpus} {index} {r1} {r2} > {sample}.sam
    out: {sam: "{sample}.sam"}
  sort:
    env: samtools
    run: samtools sort -o {sample}.bam {align.sam} && samtools index {sample}.bam
    out: {bam: ["{sample}.bam", "{sample}.bam.bai"]}
  count:
    env: samtools
    run: samtools view -c -q {min_mapq} {sort.bam} > {sample}.mapped.txt
    out: {mapped: "{sample}.mapped.txt"}
  table:
    per: cohort
    env: samtools
    run: bash {combine_script} {count.mapped} {samplesheet} > mapped_reads.tsv
    out: {table: mapped_reads.tsv}
results: [sort.bam, count.mapped, table.table]
```

**The calls, and what the server answered.** Each tool is frozen into an image and proven to run there; one stage's command is tried on real reads; then the description is checked, the pipeline directory generated from it, and that directory run over the description's rows. It is kept only because that run passed.

```text
freeze(
    env_name="bwa",
    tools=["bwa=0.7.18"],
    evidence={"bwa": "bwa > /tmp/bwa.txt 2>&1; rc=$?; test $rc -eq 1 && grep -q 'Version: 0.7.18' /tmp/bwa.txt"})
  -> proven · freeze.built
     image    quay.io/biocontainers/bwa@sha256:c5d0c7ca366aa58f479e01f50cc99c35b6707c7e6d87fb919e7cd03a21ff4e89
     report   <workspace>/environments/bwa/bwa.ENV.html

freeze(
    env_name="samtools",
    tools=["samtools=1.21"],
    evidence={"samtools": "samtools --version"})
  -> proven · freeze.built
     image    quay.io/biocontainers/samtools@sha256:d1585753f42f3b89a3c64bcb4bf8f5553befd15c1b388d954a8b995e21ecf9a1
     report   <workspace>/environments/samtools/samtools.ENV.html

run_command(
    env="bwa",
    command="bwa mem -t {cpus} {index} {r1} {r2} > {sample}.sam",
    values={
        "cpus": 2,
        "index": "<resources>/core_test_data_hg38/genome/chr22.fa",
        "r1": "<resources>/core_test_data_hg38/short_read/paired_end/exome/HG00096_SRR1517830_10K_R1.fastq.gz",
        "r2": "<resources>/core_test_data_hg38/short_read/paired_end/exome/HG00096_SRR1517830_10K_R2.fastq.gz",
        "sample": "HG00096"})
  -> proven · command.ran
     wrote    HG00096.sam

build_pipeline(
    description=<the description, examples/mapped_reads/description.yaml>)
  -> proven · pipeline.built
     dir      <workspace>/pipelines/mapped_reads
     proof    passed: every one of the 7 task(s) completed with exit 0, and each of the 7 published result(s) is there and holds something
     results  HG00096/HG00096.bam          1041338 bytes  sha256 bc82c42d1c98…
              NA12878/NA12878.bam           887909 bytes  sha256 23e5cde14157…
              HG00096/HG00096.bam.bai        29336 bytes  sha256 2e42e9a4fe43…
              NA12878/NA12878.bam.bai        44536 bytes  sha256 aa6f614d2eb5…
              HG00096/HG00096.mapped.txt         4 bytes  sha256 0f3d5add13e3…
              NA12878/NA12878.mapped.txt         4 bytes  sha256 1ec71794be7b…
              mapped_reads.tsv                  60 bytes  sha256 ebfb6f8b8d07…
     run      laptop: cd <a copy of <workspace>/pipelines/mapped_reads> && source <checkout>/scripts/activate.sh && nextflow run main.nf -profile local -params-file params.yaml -resume
              cluster: cd <a copy of it on the cluster> && sbatch launcher.sh
              with_the_agent: run_production_pipeline(project, env, pipeline, run_dir, samplesheet=<your csv>)
```

**What is on disk** under `<workspace>/pipelines/mapped_reads/`, readable and runnable without the agent (the generated workflow: [examples/mapped_reads/captured/main.nf](examples/mapped_reads/captured/main.nf)):

```text
main.nf          the workflow: every stage's command as the description states it
nextflow.config  where each stage runs: its image by digest under docker, the staged .sif on a cluster
params.yaml      everything a person changes, each value the one the pipeline was proven with
samples.csv      one row per sample: the rows it was proven on, to be replaced by yours
launcher.sh      the cluster launch, `sbatch launcher.sh`
pipeline.html    the page: what it does, how to run it, every stage, the proof
bin/             the script a stage calls, carried with the pipeline (combine.sh)
.pipeline/       the description as written, the record generated from it, the proof, a checksum of every file (MANIFEST.sha256, pipeline.yaml)
runs/<stamp>/    the proof run's own records (nextflow.log, params.json, proof.stderr, proof.stdout, report.html, samples.csv, timeline.html, trace.txt)
```

**The result the proof run published**, `mapped_reads.tsv`:

```text
sample	assay	mapped_reads
HG00096	exome	299
NA12878	wgs	916
```
<!-- example:mapped_reads:end -->

**Then the cluster.** Ask for it to run on your cluster and the same directory goes there:
each stage's image is converted to a `.sif` on your machine and uploaded, the pipeline is
built once more with the cluster's settings (`launcher.sh` carries your SLURM account and
modules, `nextflow.config` the `.sif` paths), your samplesheet's paths are checked on the
cluster, and one job is submitted that starts one SLURM job per task. The cluster run is
the same directory with the same images, by digest. Ask later *"how's the run doing?"*
for scheduler-backed status and *"grab the results"* to fetch the outputs back, verified.

**Or test it on the cluster first.** Ask for the tools to be installed, the data fetched
and the pipeline tested on your cluster, and the proof itself runs there, in the same
session: the images are staged, the data is downloaded or built on the cluster, and the
generated directory is launched over its example rows the way a real run is, waited for,
and kept only if every stage finished and every result is there. This is also the way for
a pipeline too big for a laptop. What comes back is the same directory, its page saying
the proof ran on the cluster, with each task's time and peak memory as measured there;
your own run is that directory with your `samples.csv`. While it waits, your machine has
to stay awake with the ssh session open.
Every path it touches must fall inside a directory your step-2 config granted, with the
right permission; anything else is refused before a single ssh happens.

**Your own samples, and when one fails.** A real run is the same directory with your
`samples.csv`: one row per sample, with the columns of the one the pipeline was built
with. It leaves `results/` (what the pipeline publishes), `work/` (each task's own
directory) and `runs/<stamp>/` (the samplesheet as read, Nextflow's log, and a trace,
report and timeline with every task's time and peak memory). A sample that fails stops
only itself: every other sample runs to the end, and the run is then reported as failed.
On a cluster, asking how the run is doing lists each failed task, the first few with the
end of what they printed. Fix that sample's row, or leave it out, and launch again into
the same directory: only the failed sample's tasks run, plus any stage that combines
every sample, which waits until all the rows of the sheet are through. Nothing is retried
on its own, and no job's memory or time request grows by itself.

### One environment, three forms

The canonical form of every environment is a **Docker image, addressed by content
digest** — everything builds, validates, and runs locally in that form, and no
Apptainer is involved in local work at all. When an env ships to a cluster it is
repackaged, not rebuilt: converted **on your machine** to a `.sif` (the container
format HPC clusters allow), still named by the same digest, and the `.sif` is what is
uploaded. The third form is a `docker save` tarball, kept beside the record of an image
that was built here (an adopted image is pulled again by its digest instead). Same
bytes, two runtimes — a pipeline proven locally and one running on the cluster execute
the identical environment.

### When the agent asks something of you

- **A first freeze often reports `degraded`, with named reasons.** That is the contract
  talking, not a failure: the env is registered and shippable, and the tag says how much
  was *observed*. Each reason names what would close it — act on it or accept it.
- **License-gated tools** (Novoalign-class) are never fetched by the agent. Download the
  artifact under your own license and hand the local path over; the agent freezes it
  license-gated, so the record carries `redistributable: false` and the image is
  delivered tarball-only.

A client isn't even required — `python -m agent` runs the server directly. And what
it leaves is self-contained: a pipeline directory runs with Nextflow alone, and an
environment rebuilds from its recipe, so another agent or system can use them without
this repo in the loop.

---

## Where it stands

Checked by real runs on a laptop and on one real cluster (SLURM, Lmod, Apptainer,
transfers over Globus): installing and freezing tools, trying a command, building a
pipeline from a description and proving it, a production run, and a rerun after one
sample failed. On the cluster that was the whole path: the images staged, a reference
fetched and indexed by a compute node, the pipeline tested there, a production run with
a failing sample, the corrected rerun, and the results fetched back. What is not yet
shown:

- **Size.** The largest runs are 40 samples on a laptop and 25 on the cluster. A run on
  a cluster keeps at most 500 jobs queued or running at once, a default the generated
  `nextflow.config` says how to change; nothing that large has been run.
- **On a cluster:** a queue that makes a job wait, a node that fails, a GPU stage, an
  upload over 5 GiB, and transfers by scp where Globus is not configured.

The known limits of a run (what a rerun notices, what is recorded but not enforced, what
a description cannot say yet) are listed in [docs/ROADMAP.md](docs/ROADMAP.md), under
"The written pipeline".

## Tests

pytest lives in the runtime env, so run it on that interpreter:

```bash
./.conda_runtime/bin/python -m pytest                                           # the project suite
./.conda_runtime/bin/python -m pytest -m "not live and not integration_docker"  # fast hermetic tier (what CI runs)
./.conda_runtime/bin/python -m pytest -m live                                   # opt-in: hits real package registries
```

## Docs

- [CLAUDE.md](CLAUDE.md) — the full honesty contract, every primitive, and the protocol.
- [docs/](docs/) — the roadmap (what is deferred and why, and the known limits of a pipeline run) and the intent grid.
- [docs/data_sources.md](docs/data_sources.md) — every dataset setup fetches, its licence, and who to credit.
- [examples/mapped_reads/](examples/mapped_reads/) — the worked example above: its description, and what a real run of it printed.

## License

BSD 3-Clause — see [LICENSE](LICENSE).
