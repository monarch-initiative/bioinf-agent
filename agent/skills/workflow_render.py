"""
workflow_render — the SLURM header and the token checks a cluster job is written with.

Shared by the two writers of a cluster job — the Nextflow generator
(`pipeline_render_nextflow`: a pipeline's launcher.sh and config) and the
reference-data download job (`acquire_data`) — and by `submit_workflow`, which
reads the GPU placement vocabulary:

  _check_safe_token / _check_module   a value bare-interpolated into a shell line is
                                      a safe token or an Lmod module name, or refused
  _check_slurm                        the per-job SLURM request, by its controlled
                                      vocabulary (`_TIME_RE`, `_MEM_RE`, …)
  gpu_placement_state                 which GPU placement a job's partition/qos
                                      resolved to; `_GPU_PLACEMENT_HEADER_NOTE` is the
                                      launcher's note for the incomplete cases
  _check_email / _render_sbatch_header  the `#SBATCH` block itself
  _nf_quote                           a string as a Groovy single-quoted literal

Pure: strings in, strings out. Filesystem writes, ssh and sbatch live in
`submit_workflow` (sbatch_via_ssh) and its callers.
"""
from __future__ import annotations

import re
from typing import Mapping


# Bare-bones safe-token check — alphanumeric, underscores, dashes,
# dots. No path separators, no shell metacharacters. Used for any
# value that ends up in a shell line via simple string interpolation.
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
# A Lmod module string — alnum + `_+./-` (e.g. "apptainer/1.4.1",
# "GNU-parallel/20231022", "nextflow/25.04.7").
_MODULE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_+./-]+$")
def _check_safe_token(name: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    if not _SAFE_TOKEN_RE.fullmatch(value):
        raise ValueError(
            f"{name}={value!r} must be alnum + `_.-` (no path separators "
            f"or shell metacharacters)")


def _check_module(name: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    if not _MODULE_TOKEN_RE.fullmatch(value):
        raise ValueError(
            f"{name}={value!r} must be alnum + `_+./-` (Lmod module token)")


# The per-job resource request — a CONTROLLED vocabulary: the same key names and
# the same value formats every job, so a header is reproducible and reviewable.
#   time (req)     HH:MM:SS | D-HH:MM:SS | D-   → --time
#   mem  (req)     6G | 45g | 12000M            → --mem
#   cpus (def 1)   int 1..256                   → --cpus-per-task
#   ntasks (def 1) int 1..256                   → --ntasks
#   gpus (def 0)   int 0..16                    → --gres=gpu:N
#   partition (opt) safe token                  → --partition (OMITTED ⇒ scheduler
#                                                  default, e.g. many HPC CPU jobs)
#   qos (opt)       safe token                  → --qos (GPU access on many HPCs)
#   account (opt)   safe token                  → --account (OMITTED when unset)
# partition/qos/account may be MERGED IN from the env's slurm policy by the caller
# (submit_workflow._resolve_slurm_and_email) — the agent's per-job dict carries
# time/mem/cpus/ntasks/gpus. Every one of the three is OPTIONAL at every source:
# a job may set them, the env may supply them, or neither may. See
# gpu_placement_state for what a GPU job with neither means.
_SLURM_REQUIRED = ("time", "mem")
_SLURM_OPTIONAL = ("cpus", "ntasks", "gpus", "partition", "qos", "account")
_SLURM_ALL = _SLURM_REQUIRED + _SLURM_OPTIONAL

_TIME_RE = re.compile(r"^(\d+-)?\d{1,2}:\d{2}:\d{2}$|^\d+-$")
_MEM_RE = re.compile(r"^\d+[KMGTkmgt]$")
# A partition value: one or more comma-separated safe tokens (some sites permit
# targeting several GPU partitions, e.g. "a100-gpu,l40-gpu").
_PARTITION_RE = re.compile(r"^[A-Za-z0-9_.\-]+(,[A-Za-z0-9_.\-]+)*$")


def _check_slurm(slurm: Mapping) -> dict:
    """Closed-key check + value typing for the per-job resource request. Typos
    raise instead of silently being ignored. Defaults are applied for the
    convenience keys (cpus/ntasks=1, gpus=0) so the header is consistent even
    from a minimal `{time, mem}` request."""
    if not isinstance(slurm, Mapping):
        raise ValueError(f"slurm must be a mapping, got {type(slurm).__name__}")
    unknown = set(slurm.keys()) - set(_SLURM_ALL)
    if unknown:
        raise ValueError(
            f"slurm has unknown keys {sorted(unknown)} (allowed: {list(_SLURM_ALL)})")
    missing = set(_SLURM_REQUIRED) - set(slurm.keys())
    if missing:
        raise ValueError(
            f"slurm missing required keys {sorted(missing)} (required: {list(_SLURM_REQUIRED)})")
    out: dict = {}
    # time: HH:MM:SS | D-HH:MM:SS | D-
    t = slurm["time"]
    if not isinstance(t, str) or not _TIME_RE.fullmatch(t):
        raise ValueError(f"slurm.time={t!r} must look like HH:MM:SS, D-HH:MM:SS, or D-")
    out["time"] = t
    # mem: like "6G" / "45g" / "12000M"
    m = slurm["mem"]
    if not isinstance(m, str) or not _MEM_RE.fullmatch(m):
        raise ValueError(f"slurm.mem={m!r} must look like 6G / 45g / 12000M")
    out["mem"] = m
    # cpus / ntasks: bounded positive ints with defaults
    for key, default, hi in (("cpus", 1, 256), ("ntasks", 1, 256)):
        v = slurm.get(key, default)
        if not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > hi:
            raise ValueError(f"slurm.{key}={v!r} must be an int in [1, {hi}]")
        out[key] = v
    # gpus: bounded non-negative int, default 0 (0 ⇒ a CPU job)
    g = slurm.get("gpus", 0)
    if not isinstance(g, int) or isinstance(g, bool) or g < 0 or g > 16:
        raise ValueError(f"slurm.gpus={g!r} must be an int in [0, 16]")
    out["gpus"] = g
    # partition: optional; may be comma-separated (e.g. "a100-gpu,l40-gpu" —
    # some sites let a GPU job target several partitions). Omitted ⇒ no line.
    if slurm.get("partition"):
        p = slurm["partition"]
        if not isinstance(p, str) or not _PARTITION_RE.fullmatch(p):
            raise ValueError(
                f"slurm.partition={p!r} must be one or more comma-separated safe "
                f"tokens (alnum + `_.-`)")
        out["partition"] = p
    # qos / account: optional single safe tokens (omitted lines when unset)
    for key in ("qos", "account"):
        if slurm.get(key):
            _check_safe_token(f"slurm.{key}", slurm[key])
            out[key] = slurm[key]
    return out


# ── GPU placement — a STATE, not a gate ────────────────────────────────────
# Refusing a GPU job unless both a partition and a qos resolve reasons that a bare
# `--gres=gpu:N` can land on a CPU partition and never see a device. That reasoning
# is true on SOME clusters and false on others: a site whose scheduler routes gres
# requests on its own is slowed down by being handed a partition, so naming one is
# the wrong default there. A cluster-shaped judgement cannot be a hard requirement
# in the renderer.
#
# So the requirement is an OBSERVATION, in the same posture every other unfilled
# field in this codebase takes: say which of the states you are in, and never
# round absence up to a pass. `cluster_partitions` is how a caller DISCOVERS a
# real partition/qos pair when it wants one; nothing forces it to.
_GPU_PLACEMENT_STATES = ("not_applicable", "declared", "partially_declared",
                         "undeclared")


def gpu_placement_state(gpus: int, partition: object, qos: object) -> str:
    """Classify a job header's GPU placement into one of _GPU_PLACEMENT_STATES.

    THE one reading of this question — the sbatch header comment and the stated
    record `submit_workflow.resolve_gpu_placement` builds both call it, so the
    launcher a human reads and the manifest a machine reads cannot disagree.

      not_applicable      gpus == 0 — there is no GPU placement to make
      declared            both a partition and a qos resolved
      partially_declared  exactly one of them resolved
      undeclared          a GPU job with neither; the scheduler's default decides
    """
    try:
        g = int(gpus or 0)
    except (TypeError, ValueError):
        g = 0
    if g <= 0:
        return "not_applicable"
    have = bool(partition) + bool(qos)
    return ("declared" if have == 2
            else "partially_declared" if have == 1
            else "undeclared")


# Emitted into the #SBATCH block so the consequence is legible in the artifact a
# human re-runs, not only in the manifest. Silent for `declared` (nothing to say)
# and `not_applicable` (no GPU).
_GPU_PLACEMENT_HEADER_NOTE = {
    "partially_declared": (
        "# GPU placement: only one of --partition/--qos is set; the cluster's "
        "default supplies the other."),
    "undeclared": (
        "# GPU placement: --gres only, no --partition/--qos — the scheduler "
        "chooses. Where GPU nodes sit in a dedicated partition this job can land "
        "without a device; `cluster_partitions` lists this cluster's."),
}


# A scheduler may put a batch job back in its queue after a node failure or a
# preemption. It would then start over under the same job id, after its first end
# was read as final (`cluster_jobs.TERMINAL_STATES`), and nothing here is run twice
# unless someone asks.
_NO_REQUEUE = ("# The scheduler never starts this job again by itself: after a node failure it is over.\n"
               "#SBATCH --no-requeue\n")


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _check_email(email: str) -> str:
    """A plausible email, safe to drop into `#SBATCH --mail-user=`. Empty ⇒ no
    mail lines. Rejects anything with shell metacharacters or whitespace."""
    if not email:
        return ""
    if not isinstance(email, str) or not _EMAIL_RE.fullmatch(email):
        raise ValueError(f"email={email!r} is not a valid email address")
    return email


def _render_sbatch_header(workflow_name: str, slurm_v: dict, email: str) -> str:
    """The #SBATCH block — one controlled convention, using SLURM's own filename
    directives (%x=job-name, %j=job-id) so logs self-name with the real job ID and
    never collide. Optional lines (partition/qos/gres/account/mail) are emitted
    ONLY when their value is present, so a typical CPU job renders no --partition
    and no --account.

    `--qos` is emitted on PRESENCE, not on `gpus > 0`. It was gated on the latter,
    which was safe only because a GPU job with no qos was refused upstream: the
    moment that became a state rather than a gate, the same line would have
    rendered the literal `--qos=None`. The presence gate also stops silently
    discarding a qos on a CPU job, which plenty of sites do use."""
    def line(cond: object, text: str) -> str:
        return f"{text}\n" if cond else ""
    sv = slurm_v
    placement = gpu_placement_state(sv["gpus"], sv.get("partition"), sv.get("qos"))
    return (
        f"#SBATCH --job-name={workflow_name}\n"
        f"#SBATCH --time={sv['time']}\n"
        f"#SBATCH --mem={sv['mem']}\n"
        f"#SBATCH --nodes=1\n"
        f"#SBATCH --ntasks={sv['ntasks']}\n"
        f"#SBATCH --cpus-per-task={sv['cpus']}\n"
        + line(sv.get("partition"), f"#SBATCH --partition={sv.get('partition')}")
        + line(sv.get("qos"), f"#SBATCH --qos={sv.get('qos')}")
        + line(sv["gpus"] > 0, f"#SBATCH --gres=gpu:{sv['gpus']}")
        + line(placement in _GPU_PLACEMENT_HEADER_NOTE,
               _GPU_PLACEMENT_HEADER_NOTE.get(placement, ""))
        + line(sv.get("account"), f"#SBATCH --account={sv.get('account')}")
        + f"#SBATCH --output=%x-%j.out\n"
        + f"#SBATCH --error=%x-%j.err\n"
        + _NO_REQUEUE
        + line(email, "#SBATCH --mail-type=END")
        + line(email, f"#SBATCH --mail-user={email}")
    )


def _nf_quote(s: str) -> str:
    """Quote a string as a Groovy single-quoted literal that reads back as `s`.
    Single quotes do not interpolate `$` but do process backslash escapes
    (`'\\t'` is a tab), so each backslash is doubled; a single quote or a
    newline refuses."""
    if "'" in s or "\n" in s:
        raise ValueError(
            f"value {s!r} contains characters that cannot be safely "
            f"quoted into a Nextflow params block (single quote or newline)")
    return "'" + s.replace("\\", "\\\\") + "'"
