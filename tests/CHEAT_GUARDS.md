# Cheat-guard taxonomy

The test suite's primary job is to make the orchestrating agent unable to lie
about its deliverables. This file is the canonical map of *what* an agent
could fake and *which test* guards each cheat surface. New tests should
declare which L-level they extend; new cheats should land here first, then
the test.

The framing is **adversarial**: assume the agent is fast-talking and would
prefer to fake a result over admitting a tool didn't install. Every honesty
test exists because some way to cheat existed first. When a cheat surface has
no `Guard` cell, that's an open backlog item — fix the gap or accept the risk
explicitly.

> Reading this file end-to-end takes ~5 min and tells you exactly what the
> contract enforces. If you can't find the cheat you're worried about, it
> may not be guarded yet — add a row and a test.

---

## L1 — Tool install fakery

Cheats that get a "tool is installed" claim past the contract without an
actual working binary in the shipped image.

| Cheat | Guard |
|---|---|
| L1.a — wrapper script that just echoes a version string | `evidence_shape` (echo / `true` / `:` cheats rejected) — see `test_invariants.test_verify_*` and `tests/integration/honesty/L1_tool_install/test_evidence_shape_contract.py` |
| L1.b — wrapper that runs `true` so `command -v` returns 0 but the tool is broken | N3 wrapper-smoke chain (`--help` / `--version` / `-h` AND `command -v`) — `tests/integration/honesty/L1_tool_install/test_wrapper_smoke_evidence.py` |
| L1.c — `apt-get install -y <unrelated>` and claim the tool by reusing its name | name-token check in evidence (word-boundary token AND a real anchor) — `test_invariants` verify-anchor tests |
| L1.d — registry presence (`conda list`) but no binary on PATH | N1 conda-meta bin probe (resolves declared bin via `files` list in the meta JSON, runs it in-image) — `tests/integration/honesty/L1_tool_install/test_n1_conda_meta_probe_docker.py` |
| L1.e — shell-function `function tool() { echo 1.0; }` planted in `.bashrc` | not explicitly tested; image init is controlled so the surface is small — accept |
| L1.f — list a tool in `tools` that no install step records, in an environment with no conda layer: nothing installs it and nothing checks it | `build_env_image` refuses before the build (`freeze.tool_not_installed`, naming the installs on record) unless the caller brings a check of its own for it — `tests/test_evidence_reaches_the_build_path.py` |

## L2 — Artifact identity

Cheats that decouple the claimed identity of an installed artifact from what's
actually on disk / in the image.

| Cheat | Guard |
|---|---|
| L2.a — clone commit X, claim commit Y in `install_method` | runtime `git rev-parse HEAD` post-clone (agent never supplies); the frozen record carries that value — `test_invariants`, `tests/integration/correctness/test_install_git_repo_cross_arch.py` |
| L2.b — SHA-anchor a binary URL, then swap the actual bytes | install re-fetches + hashes; source-replay does the same in the build container — `test_invariants` `test_install_release_binary_archive_anchors_extracted_binary` |
| L2.c — pip install without recording a version | B7 fix: post-install `pip show` fills version into install_steps before request_key is computed — `test_invariants` B7 tests |
| L2.d — conda install resolves to build N, record build N-1 | `conda list --json` reads the actual installed env at SBOM time — `test_invariants` `test_record_content_digest_*` |

## L3 — Cache integrity (request_key / EnvCache)

Cheats that exploit the cache to short-circuit a build into a wrong artifact.

| Cheat | Guard |
|---|---|
| L3.a — cache-hit on a stale entry whose image has been evicted | `EnvCache.lookup_anchored` re-checks `docker image inspect` — `test_invariants` lookup_anchored tests |
| L3.b — request_key omits a policy facet (gated / accel / license) so two policy-distinct artifacts share a slot | D5 fix: request_key folds in policy hashes — `tests/integration/honesty/L3_cache_integrity/test_request_key_policy_facets.py` |
| L3.c — platform alias (`linux/amd64` vs `linux-64`) collapses onto two cache slots | D6 fix: canonicalizer — `tests/integration/honesty/L3_cache_integrity/test_request_key_policy_facets.py` |
| L3.d — adopt a biocontainer that has a different version of the tool than requested | version-aware adopt ranking + adopt refuses when non-conda installs are present (they can't be represented by biocontainers) — `test_invariants` B1/B7 tests |
| L3.e — freeze a request that is already frozen and read the hit as this call's work: a `proven` over a record frozen `degraded`, under another name, or with evidence that never ran | a hit answers with the record as frozen (its tag from its own contract, `other_name`, `evidence_not_run`), and evidence for a tool the record only probed is a miss that freezes again — `tests/test_freeze_cache_hit.py` |

## L4 — Mode honesty (adopt vs build)

The freeze has two modes; each has different truth-claims. Cheats that
over-claim from the weaker mode.

| Cheat | Guard |
|---|---|
| L4.a — adopt a pre-built image, claim VALIDATED_IN_IMAGE (we didn't run the contract) | Audit #2: adopt reports `ADOPTED_BY_DIGEST` + `POLICY_CLEAN` only — `tests/integration/honesty/L4_mode_honesty/test_attestation_predicate_roundtrip.py` |
| L4.b — adopt a gated artifact and push to a registry | I13: gated ⇒ tarball-only, never pushed — `tests/integration/honesty/L4_mode_honesty/test_i12_i13_policy_firewall.py` |
| L4.c — adopt biocontainer when env has non-conda installs (binary/source/pip/perl/cargo/go/jar) | biocontainer-adopt refuses when non-conda installs are present — `test_invariants` `test_adopt_decision_*` |
| L4.d — claim `runtime_verified` accelerator without an actual GPU probe | I12: `runtime_verified` requires `runtime_probe` + `min_driver_version` — `tests/integration/honesty/L4_mode_honesty/test_i12_i13_policy_firewall.py` |

## L5 — Pipeline honesty

A pipeline is written by the agent and proven by the server's own run of it. Cheats
that decouple what is kept from what ran.

| Cheat | Guard |
|---|---|
| L5.a — a stage runs somewhere other than the image that ships | every stage names a frozen environment; the build refuses one that is not frozen, is ambiguous, breaks its Layer-1 contract or has no image, and the generated config runs the image by the digest the record pins — `tests/test_pipeline_tools.py::TestEnvironmentRefusals`, `tests/test_pipeline_tools.py::TestImageReady` |
| L5.b — watch_dir on /tmp picks up foreign files (harness transcripts etc.) as step outputs of a host run | N7: snapshot diff filters to `project_root` when watch is shared — `tests/integration/honesty/L5_run_honesty/test_watchdir_snapshot_filter.py` |
| L5.c — a pipeline is kept although its run failed, or a result is missing or empty | the proof passes only when Nextflow ended clean (exit 0 on this machine; on a cluster the manager job's state as the scheduler gives it, never its exit code), every expected task completed, and every result listed is there for every row and holds something; nothing is written under the pipelines zone until it has passed, so a failed proof leaves an earlier build as it was — `tests/test_pipeline_proof.py::TestPublishedResults`, `tests/test_pipeline_proof.py::TestRunProof`, `tests/test_pipeline_proof.py::TestTheTool`, `tests/test_pipeline_cluster_proof.py::TestTheProofOnTheCluster`, `tests/test_pipeline_cluster_proof.py::TestTheTool` |
| L5.d — the generated workflow runs a command other than the one written | the directory writer refuses any generated command that is not its stage's command with only the placeholders bound, and any samplesheet that is not the record's own — `tests/test_pipeline_render.py::TestLint`, `tests/test_pipeline_tools.py::TestBuildRefusals` |
| L5.e — a pipeline directory edited by hand passes for the proven one | every generated file is listed with its sha256 in `.pipeline/MANIFEST.sha256`; a rebuild refuses a directory holding edits, and a production launch names every file edited since the build (`edited_since_render`; it reports, it does not refuse) — `tests/test_pipeline_render.py::TestManifest`, `tests/test_pipeline_render.py::TestDirectory`, `tests/integration/honesty/L14_compute_env_safety/test_run_production_surface.py` |
| L5.f — a command installs into, or writes into, the image before running the tool | refused when the description is checked, with a path on this machine written into a command — `tests/test_pipeline_record.py` (`TestCommands`) |
| L5.g — the directory a failed proof ran in is launched as a production run | a build writes its files into the scratch zone to prove them and keeps that directory when the proof fails; a launch reads the record and refuses one that carries no passed proof (`run_production.pipeline_not_proven`), and only the build's own proof run, which no tool can ask for, launches a directory before it is proven — `tests/integration/honesty/L14_compute_env_safety/test_run_production_surface.py::TestGates`, `tests/test_pipeline_proof.py::TestTheTool` |

Not carried from the recorded-run design this replaced: a result is checked for
existence and size, not for its type (the validators in `agent/validators/` are no
longer run on a pipeline's outputs), and one stage cannot be run on a cluster by
itself: a proof there (`prove_on_cluster=True`) runs the whole pipeline in a fresh
directory, and hashes no result.

## L6 — Provenance / authored artifacts

Cheats that decouple agent-authored content from what the deliverable says
about it.

| Cheat | Guard |
|---|---|
| L6.a — a stage reads a file nothing declares | a placeholder that names no column, param, earlier stage's output or built-in is refused when the description is checked, as is a stage that reads a later stage or its own output — `tests/test_pipeline_record.py` |
| L6.b — a shared file changes between the build and a production run | every shared file a param names is anchored at build (sha256 up to 2 GiB, size above that; an index's family of files and a directory by every file's name and size) and a production launch compares what it binds against those anchors, reporting a divergence and never calling an agreement by size a match — `tests/test_data_pins.py`, `tests/integration/honesty/L14_compute_env_safety/test_run_production_surface.py` |
| L6.c — `patch_pipeline` writes to a runtime-captured field (pipeline_steps, install_steps, packages, ...) | PATCHABLE_KEYS allowlist — `test_invariants.test_patch_pipeline_blocks_runtime_captured_keys` |
| L6.d — synthesize an install_method but lie about its corpus / grounding | `synth_build` re-verifies the submission: EXTRACTED must appear verbatim in the named file; AGENT_AUTHORED must be GROUNDED — `tests/test_synthesis.py`, `tests/test_provenance.py` |

## L7 — SBOM / lock honesty

Cheats that decouple the SBOM / lock files from the actual installed env.

| Cheat | Guard |
|---|---|
| L7.a — edit recipe.yaml after build to misrepresent what was built | `content_digest` is derived from the recipe ingredients (lock + apt_snapshot + base_image + commit_sha) — recipe-image divergence detectable but not actively enforced (see open backlog item below) |
| L7.b — pixi.lock doesn't match installed packages | content_digest IS over the lock; mismatch shifts the digest — `test_invariants.test_record_content_digest_*` |
| L7.c — SBOM omits a package present in the image | `conda list --json` is the SBOM, generated from the IMAGE — agent can't selectively omit |

## L8 — Attestation predicate

The signed attestation is the trust chain root. Cheats that misrepresent
what was attested.

| Cheat | Guard |
|---|---|
| L8.a — declare `licenses=["MIT"]` but actually build a gated tool | Audit #2: caller-declared policy lives in a separate "Declared policy" section, explicitly NOT a verified fact. The contract guards against using a declared-license to bypass I13's gated firewall — `tests/integration/honesty/L4_mode_honesty/test_attestation_predicate_roundtrip.py` |
| L8.b — attestation subject digest doesn't match the actual image digest | runtime captures from `docker image inspect`; agent can't write it — `tests/integration/honesty/L4_mode_honesty/test_attestation_predicate_roundtrip.py` |
| L8.c — `validated_in_image` array claims a tool passed without running the evidence | env_honesty actually runs every evidence in the shipped image and stamps pass/fail — `test_invariants` env_honesty tests |

## L9 — The pipeline's page

The page a person reads before running a pipeline. Cheats that decouple it from what
was built and proven.

| Cheat | Guard |
|---|---|
| L9.a — the page shows a proof that did not happen, or a command other than the record's | `pipeline.html` is rendered from the record alone, and a row of the description is called a row the proof ran only when a proof is attached — `tests/test_pipeline_page_html.py`, `tests/test_pipeline_proof.py::TestTheTool` |

## L10 — Synthesis tier grounding

The agent-as-generator residual path. Cheats specific to AGENT_AUTHORED
install commands.

| Cheat | Guard |
|---|---|
| L10.a — AGENT_AUTHORED commands with no corpus references | `synthesis.validate_submission` grounds every AGENT_AUTHORED command against the fetched corpus — `tests/test_synthesis.py::test_validate_submission_grounds_authored_command` |
| L10.b — EXTRACTED commands that aren't actually in the named file | `synth_build` re-checks verbatim presence against the runtime's fetched bytes — `tests/test_synthesis.py` |

## L11 — Lineage between stages

| Cheat | Guard |
|---|---|
| L11.a — a file is changed between the stage that wrote it and the stage that reads it | no step-by-step run is recorded for an agent to edit between steps: the stages run inside one Nextflow run the server starts, each reading the earlier stage's output through the channel Nextflow staged, and every published result's sha256 is in the record — `tests/test_pipeline_proof.py::TestRunProof` |

## L12 — Apptainer/Singularity runtime

| Cheat | Guard |
|---|---|
| L12.a — docker-run-pass / apptainer-exec-fail drift (the shipped `.sif` differs in behavior from the source docker image) | OPEN — nothing in the suite runs `apptainer exec` on a shipped image. A real one belongs in a scheduled real-bytes job on a runner that has apptainer, not in the hermetic tier |

## L13 — Recipe-replay determinism

| Cheat | Guard |
|---|---|
| L13.a — `content_digest` shifts on the same recipe across processes (would silently invalidate EnvCache) | pure-function determinism: same parts → same digest (sort-keyed JSON); each recipe part shifts the digest when perturbed — `tests/integration/honesty/L13_recipe_determinism/test_content_digest_determinism.py` |
| L13.b — recipe part has no influence on identity (collision surface) | parametrized perturbation test covers lock / longtail / platform / engine / base / apt_snapshot |
| L13.c — full-rebuild divergence (different bytes from same recipe) | DEFERRED to `integration_docker_slow` tier; the pure-function variant catches the contract bug; rebuild divergence is rarer and detectable via `lookup_anchored` on real runs |

## L14 — Compute-env command surface

The agent's interaction with a user's compute env (cluster / laptop) is
mediated by a fixed, small set of primitives. Each primitive is gated by a
per-directory permission declared in `~/.bioinf_agent/projects_access.yaml`. Tests
pin the LITERAL shape of every shell invocation; permission denials fire
BEFORE any subprocess runs (fail-closed); no operation is reachable that
isn't declared in the manifest.

The primitive surface is the set of operations named in
`compute_access.OPERATION_REQUIRES`, each requiring its declared permission
token on the target directory. `upload` writes NEW files only: it fail-closes
on an existing destination (L14.i).

**One-level visibility (the surface-minimization contract):**
`file_name_only` grants visibility into a directory's IMMEDIATE contents
only — subdirs are listed BY NAME, but their interiors are never walked.
A single declaration cannot snowball into a multi-million-file walk. To
inspect a subdir, the user must declare it as its own authorized entry.
This is enforced by `_local_walk` (root + iterdir, no rglob) and the
remote `find -maxdepth 1` flag.

| Cheat | Guard |
|---|---|
| L14.a — agent executes an unsanctioned shell command on the compute env | snapshot primitive emits exactly ONE shell shape (pure pathlib for local — zero subprocess; literal pinned remote-string for ssh); spy-on-subprocess tests assert only whitelisted invocations — `tests/integration/honesty/L14_compute_env_safety/test_snapshot_command_surface.py::test_local_snapshot_emits_no_subprocess`, `::test_ssh_snapshot_emits_only_ssh_subprocess` |
| L14.b — agent walks a directory the user didn't authorize | `compute_access.check_permission` is called BEFORE any subprocess; refuses with `PermissionDenied` if the path isn't in the compute_env's `directories[]` list — `::test_unauthorized_path_refused_before_subprocess` |
| L14.c — agent operates with the WRONG permission (e.g. `upload`-dir satisfies a `snapshot` request) | permission match is EXACT (discrete capabilities, not a lattice); `upload` does not satisfy `file_name_only` — `::test_wrong_permission_refused` |
| L14.d — shell injection via adversarial path in the config (`;`, `&&`, `$()`, backticks, pipes) | `shlex.quote` on the path inside the remote-shell string; parametrized injection tests confirm metacharacters appear as literal characters to `find`, not shell — `::test_ssh_remote_cmd_neutralizes_path_injection` |
| L14.e — silent permission misconfiguration (typo in `file_name_only` → default-none) | `compute_access.load_access` validates the schema at load time; unknown permission tokens raise `ConfigError` — `::test_unknown_permission_in_config_refused` |
| L14.f — relative paths bypass the gate | gate refuses non-absolute paths; absolute paths have well-defined meaning at the compute_env boundary, relative paths don't — `::test_relative_path_refused` |
| L14.g — ssh prompts for a password and hangs an agent with no stdin | ssh argv includes `-o BatchMode=yes` so missing ssh-agent fails fast — `::test_ssh_argv_includes_batch_mode_no_password_prompt` |
| L14.h — MCP wrapper leaks a raw exception (would crash the transport) | wrapper catches `PermissionDenied`/`ConfigError`/`FileNotFoundError`/`KeyError` and returns `{error: ...}` — `::test_mcp_wrapper_translates_permission_denied_to_error_dict`; a cluster that does not answer is an error of that env, in the overview and the deep listing — `::test_a_cluster_that_does_not_answer_is_an_error_of_that_env_not_an_exception` |
| L14.m — a recursive listing keeps the login node walking after the call has gone, or a walk cut short reads as whole | the deep `find` runs under `timeout` where the files are, and its own status comes out past `head`'s (only the cap's 141 is a success): a stopped walk is `truncated` with what it reached, an unreadable part is an error beside what was read — `::test_deep_remote_cmd_is_pinned`, `::test_a_deep_walk_stopped_by_its_time_limit_is_a_short_listing_that_says_so`, `::test_a_deep_walk_that_could_not_read_everything_keeps_what_it_read_and_says_so` |
| L14.n — a value with a final newline passes a whole-string check (`$` matches before it) and goes on to name a directory or a job | every pattern anchored at both ends is matched with `.fullmatch`; a scan of `agent/` fails the build on a `.match` — `tests/test_whole_string_patterns.py` |
| L14.o — a transfer submitted while this machine's Globus endpoint is not connected waits as if it were slow | the endpoint is asked before the submit; not connected or paused, nothing is submitted and the error says to start Globus Connect Personal; past the wait cap a task Globus holds for that reason says so — `test_globus_provider.py::TestThisMachinesEndpoint`, `test_transfers_land_whole.py::TestGlobus::test_past_the_wait_cap_a_task_held_up_by_this_machines_endpoint_says_so` |
| L14.k — one declaration grants subtree visibility (recursion bypasses surface minimization) | `_local_walk` uses `root.iterdir()` (no rglob); ssh `find -maxdepth 1`. Explicit pin: subdir contents not in the snapshot when only the parent is declared — `::test_snapshot_does_not_recurse_into_subdirs`, `::test_ssh_remote_cmd_carries_maxdepth_1`. End-to-end against this repo's envs/: `tests/integration/correctness/test_snapshot_local_envs_e2e.py::test_envs_root_snapshot_does_NOT_reveal_bin_contents` |
| L14.l — a proof on the cluster lists or cancels beyond what the project may touch | the two hops a proof adds ask the access gate first, as the file stands at that moment and before any subprocess: the results listing is authorized as a download from the run's directory (the project's own part of the scratch zone) and the `scancel` at the time limit as a run in it; the job id must be the digits sbatch returned; both shell lines are pinned literally — `tests/integration/honesty/L14_compute_env_safety/test_cluster_proof_surface.py`, `tests/integration/honesty/L14_compute_env_safety/test_submit_workflow_command_surface.py::TestScancel`, `tests/test_pipeline_cluster_proof.py::TestTheProofOnTheCluster` |
| L14.p — a run reads data in a folder the project was never granted (a samplesheet or a parameter names it, a job reads it, the results are fetched back) | every path a run binds must lie where the project lets a job work on that env: its own part of the scratch zone, the common-data or pipelines zone, or a `directories[]` grant with `exec` (`OPERATION_REQUIRES["pipeline_input"]`); asked of the access file alone, before the existence check or any other look at the path, by a launch on either locus and by a build that proves on a cluster; a prefix is judged by the folder that holds its family, a `..` is refused as written, and a folder granted only to be listed, sent to or fetched from is not read — `tests/integration/honesty/L14_compute_env_safety/test_run_production_surface.py::TestWhereARunMayRead`, `tests/test_pipeline_cluster_proof.py::TestTheTool::test_a_path_the_project_may_not_read_there_stops_the_build_before_the_cluster_is_looked_at` |

### Open backlog (L14)

| ID | Cheat | Note |
|---|---|---|
| L14.i — `upload` primitive overwrites an existing file | CLOSED: `transfer.py` pre-flights `provider.remote_exists` (ssh `test -e` on the scp wire, `globus ls` on Globus) and refuses `transfer.remote_exists` before the parent dir is prepared or a byte moves. Guard: `test_transfer_surface.py::TestOverwriteRefusal` (a local env, and the ssh provider seam) |
| L14.j — agent executes a new operation | CLOSED for upload/download (`compute_access.OPERATION_REQUIRES` + gates + `test_transfer_surface.py`); the RULE stands for any future operation — entry in OPERATION_REQUIRES, a gate before its subprocess, and a cheat-guard test under L14_compute_env_safety/ |

---

## Open backlog

| ID | Cheat | Note |
|---|---|---|
| L7.a-strict | Recipe-image divergence enforcement | Current state: content_digest will diverge but we don't actively refuse on it. The image is what ships; recipe is provenance documentation. Acceptable as-is unless a real attack surface emerges. |

## Conventions for new tests

1. **Frame as adversarial.** The test's name and docstring should describe the
   cheat shape it prevents, not the function it calls.
2. **Cite the L-level in the docstring.** `CHEAT GUARD LEVEL: L5.a` or similar.
   Helps the next reader (or AI) cross-reference this file.
3. **Short-circuit at the boundary you don't care about.** Monkeypatch the
   subprocess / validator / network call; let the cheat-surface code run for
   real. The N1 production bug surfaced because we had a Docker-backed test;
   most cheats can be caught with cheaper stubs.
4. **Negative + positive.** Every cheat needs both a *caught* test (the agent's
   attempt fails) AND an *honest* test (the same shape, done honestly, passes).
   Without the positive case, "false-positive refusal" creeps in over time.
