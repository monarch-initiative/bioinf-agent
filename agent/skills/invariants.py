"""
invariants — the ONE declaration of what each numbered invariant is and where it lives.

WHY THIS EXISTS. A hand-written invariant roster is an un-generated, un-linted second
copy of itself, and it drifts in every copy at once: the enforcing code, CLAUDE.md's
tables, CLAUDE.md's prose and the enforcer's own module docstring can each carry a
different id set while the suite stays green.

CLAUDE.md IS THE AGENT'S PROMPT. A stale roster there is not a documentation defect,
it is a runtime one: the agent plans against invariants that do not exist, omits
fields for invariants it was told were retired, and is then refused by a gate it had
no reason to expect. This costs a real turn every session it happens.

So the roster is DATA, in one place, and `tests/test_invariant_registry.py` fails the
build when:
  * a clause emits an id this registry does not declare (a new invariant appeared and
    was never written down), or
  * this registry declares an ACTIVE id nothing emits (an invariant was removed and
    the roster kept advertising it), or
  * CLAUDE.md mentions an id the registry does not know, or its invariant table does
    not match the registry exactly.

The point is NOT to be a second description of the checks. Each `statement` is one
line, the clause bodies stay authoritative about their own logic, and `enforced_by`
names the function that actually refuses — so a reader who wants the truth is one
grep from it rather than one paragraph from a paraphrase of it.
"""
from __future__ import annotations

from dataclasses import dataclass

ACTIVE = "active"
RETIRED = "retired"

#: Layer 1 = the env image (`env_honesty.check_build`). Layer 2 = the pipeline: every
#: numbered invariant of that layer is retired, and what a pipeline is held to is the
#: description's check and the proof run (`pipeline_description.check`, `pipeline_proof`).
LAYER_ENV = 1
LAYER_WORKFLOW = 2


@dataclass(frozen=True)
class Invariant:
    id: str
    """`I3`, `I12`, … The prefix every violation this invariant raises begins with."""
    layer: int
    """LAYER_ENV or LAYER_WORKFLOW. RETIRED entries keep the layer they were retired FROM."""
    status: str
    """ACTIVE or RETIRED."""
    statement: str
    """ONE line: what must be true. Not a description of the implementation."""
    enforced_by: str
    """Dotted path of the function that REFUSES on it — the authority, so a reader who
    doubts this line can go read the code instead of a longer version of this line."""
    note: str = ""
    """For RETIRED: what absorbed it, and why that is not a loss of coverage."""


def _inv(**kw) -> Invariant:
    return Invariant(**kw)


REGISTRY: dict[str, Invariant] = {inv.id: inv for inv in [
    # ---- Layer 1: the env image ----------------------------------------------------
    _inv(id="I12", layer=LAYER_ENV, status=ACTIVE,
         statement="accelerator claims are structurally honest AND the shipped image "
                   "actually carries the toolkit claimed — cuda/rocm need a "
                   "toolkit_version that matches what freeze read off the image, "
                   "runtime_verified needs a CAPTURED probe (command/rc/locus) plus "
                   "min_driver_version, mps must be dev_only",
         enforced_by="agent.skills.env_honesty.check_build",
         note="TWO coverage clauses: POLICY_CLEAN.accelerator (the claim is "
              "well-formed) and POLICY_CLEAN.accelerator_observed (the claim matches "
              "the artifact). Split because both can be true or false independently — "
              "a well-formed block can describe an image that does not exist as "
              "described, which is what a cuda claim over a CPU-only image was. Each "
              "names the EXACT violation ids it owns (_ACCEL_STRUCTURAL_COVERS / "
              "_ACCEL_OBSERVED_COVERS); a shared `I12.` prefix would make every "
              "accelerator violation doubly-owned and the anti-drift lint reads that "
              "as owned by nobody."),
    _inv(id="I13", layer=LAYER_ENV, status=ACTIVE,
         statement="a license-gated artifact is marked non-redistributable and names its "
                   "license(s)",
         enforced_by="agent.skills.env_honesty.check_build",
         note="the POLICY_CLEAN.license coverage clause. Reads gatedness via "
              "core_data.record_is_gated so the legacy `gated` key cannot slip past."),

    # ---- Retired: absorbed by the container-native locus ---------------------------
    # These were env-build invariants in the HOST model, where install and ship were two
    # events that could drift, so every claim had to be re-anchored at finalize. Building
    # and validating INSIDE the shipped image collapsed the two events into one; there is
    # no second event to drift from, so the re-anchoring walks have nothing left to do.
    # They are listed so a reader who meets one of these ids in an older record or
    # report can look it up and find out it is gone, rather than find nothing.
    _inv(id="I1", layer=LAYER_ENV, status=RETIRED,
         statement="every declared package is present in the built env",
         enforced_by="agent.skills.env_honesty.check_build",
         note="absorbed by BUILT + VALIDATED_IN_IMAGE — a clean image cannot resolve a "
              "tool it does not carry."),
    _inv(id="I2", layer=LAYER_ENV, status=RETIRED,
         statement="every tool's verify command passed",
         enforced_by="agent.skills.env_honesty.check_build",
         note="became VALIDATED_IN_IMAGE, in a strictly stronger form: the evidence re-runs "
              "in the SHIPPED image, and its anti-cheat shape rule is what survives of I2."),
    _inv(id="I9", layer=LAYER_ENV, status=RETIRED,
         statement="a source install records the commit sha it was built from",
         enforced_by="agent.skills.env_honesty.check_build",
         note="the `git checkout <ref>` runs inside the RUN that becomes the image; a bad "
              "ref fails the build and there is no image to ship."),
    _inv(id="I11", layer=LAYER_ENV, status=RETIRED,
         statement="an authored file's sha256 matches what was recorded",
         enforced_by="agent.skills.env_honesty.check_build",
         note="the bytes are baked into the image by the same RUN that hashes them."),
    _inv(id="I14", layer=LAYER_ENV, status=RETIRED,
         statement="a release binary's sha256 matches what was recorded",
         enforced_by="agent.skills.env_honesty.check_build",
         note="the download's `sha256sum -c` runs inside the RUN; a mismatch fails the build."),

    # ---- Retired: the recorded-run invariants ---------------------------------------
    # These gated a workflow record assembled from steps the agent ran one at a time.
    # A pipeline is now written as a description, checked as a whole, and proven by
    # running the generated directory; each note says what holds the same line, or that
    # nothing does.
    _inv(id="I0", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every top-level list-of-records holds only dicts (shape sanity)",
         enforced_by="agent.skills.pipeline_description.parse",
         note="the description is a typed model with unknown keys forbidden, so a "
              "malformed one is refused before anything reads it."),
    _inv(id="I3", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every rc=0 pipeline_step has validated detected_outputs and no "
                   "validation record says passed=False",
         enforced_by="agent.skills.pipeline_proof.run_proof",
         note="the proof requires every published result of every row to exist and be "
              "non-empty after the pipeline's own run. The type-aware validators are NOT "
              "carried: a non-empty file of the wrong kind passes."),
    _inv(id="I4", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every how-to command is the template a validated step ran, every trial "
                   "the bindings such steps ran with, and the outputs are those steps' validated outputs",
         enforced_by="agent.skills.pipeline_proof.run_proof",
         note="nothing is derived: the commands are the description's, and the proof runs "
              "the generated directory as written over the description's rows."),
    _inv(id="I5", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every declared reference_database still exists, is non-empty, and "
                   "hashes to what was recorded (locus-aware: a cluster DB is checked over ssh)",
         enforced_by="agent.mcp_tools.pipeline_tools.build_pipeline",
         note="the build anchors every shared file the description names (sha256 up to the "
              "cap, size above it, a prefix's family and a directory by every file's name and "
              "size) and a launch compares them at the locus (run_production). How a reference "
              "was made or fetched is NOT in the pipeline's record."),
    _inv(id="I6", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every input/output path is absolute and every {PLACEHOLDER} in "
                   "usage.command_template is declared",
         enforced_by="agent.skills.pipeline_description.check",
         note="the check refuses a path that is not absolute, a placeholder nothing "
              "declares, and a column or param no stage uses."),
    _inv(id="I7", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every rc=0 pipeline_step records real resource_usage (wall, peak RSS, "
                   "peak CPU) — not absent, not all zeros, not a capture error",
         enforced_by="agent.skills.pipeline_proof.run_proof",
         note="NOT carried as a refusal. The proof records each task's wall time and peak "
              "memory from Nextflow's trace and the page prints them; nothing refuses when "
              "a value is absent."),
    _inv(id="I8", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every pipeline_step input traces to a prior step's output or a declared "
                   "external source, and every traced artifact still hashes to what was recorded",
         enforced_by="agent.skills.pipeline_description.check",
         note="a stage can name only a column, a param or an earlier stage's declared "
              "output, so an input with no source cannot be written; shared files are "
              "anchored at the build and a script's text is carried with its sha256."),
    _inv(id="I10", layer=LAYER_WORKFLOW, status=RETIRED,
         statement="every declared service_dependency has at least one HEALTHY probe in its "
                   "health_check_log",
         enforced_by="agent.mcp_tools.pipeline_tools.build_pipeline",
         note="NOT carried: a description declares no service. The clause examined nothing "
              "on every record it ever ran over."),
]}


def active(layer: int = 0) -> list[Invariant]:
    """Active invariants, optionally for one layer, in numeric id order."""
    out = [i for i in REGISTRY.values()
           if i.status == ACTIVE and (layer == 0 or i.layer == layer)]
    return sorted(out, key=lambda i: int(i.id[1:]))


def enforced_by(fn_path: str) -> set[str]:
    """The ids a given enforcer is responsible for — what the lint compares against the
    ids that function actually emits."""
    return {i.id for i in REGISTRY.values()
            if i.status == ACTIVE and i.enforced_by == fn_path}
