"""
env_report_helpers — the small, pure helper functions the HTML env report
renderer reads from. The .html renderer is the canonical Layer-1 deliverable.

The contract these uphold:
  - PURE over the freeze record (no I/O, no clock, no environment reads)
  - DETERMINISTIC — same record in, same string out
  - HONESTY-ORDERED for version resolution: conda/pip metadata > self-printed
    banner > evidence-output token > install anchor. The first three are
    runtime-captured (non-fakeable); the last is the build-time anchor.

If you need to read a value from the record into the env report, prefer one of
the helpers below over a fresh fork — keeping the honesty-ordering centralized
is what makes the report's claims reproducible across renderers.
"""

from __future__ import annotations

import re
from typing import Optional

from agent.skills.freeze import IMAGE_KEY

# a conservative version token (2.13.0, 1.4-r122, v1.21, 0.8.1.1) for pulling a
# long-tail tool's version out of its own in-image evidence output (honest — it's
# what the tool printed, captured in the shipped image).
_VER_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)*(?:[-_]?r?\d+)?)\b")


def _first_line(text: str) -> str:
    """A tool's `--version` prints ITS OWN version on the first line; every later
    line is about something else — its dependencies, its copyright, its usage.

    Scraping the whole blob is what made the ENV report cite `bcftools 1.23.1`, a
    version bcftools does not have: the real banner is

        bcftools 9cef4057            <- the populationgenomics csq fork's commit
        Using htslib 1.23.1          <- a DIFFERENT PROJECT's version

    and `9cef4057` is not version-shaped, so a whole-text regex skipped line 1 and
    confidently returned HTSLIB's version under bcftools' name. Restricting to line 1
    is deliberately NARROWER, not smarter: when the tool's own version isn't a
    version-shaped token we now return '' (absence — rendered as "unrecorded") rather
    than wander down the output and find a number that belongs to someone else.
    Making the regex cleverer cannot fix this; only the producer capturing the version
    can, and until it does, absence beats a confident lie."""
    return (text or "").strip().split("\n", 1)[0]


def _extract_version(text: str) -> str:
    m = _VER_RE.search(_first_line(text))
    return m.group(1) if m else ""


def _tier_from_purpose(purpose: str) -> str:
    """The install tier behind a long-tail tool, read from its recorded purpose
    string emitted by `install_commands` generators (e.g. 'seqkit (release binary)',
    'htslib (source @ sha)', 'picard (java jar)', 'tool (synthesized @ sha)')."""
    p = purpose.lower()
    if "script repo" in p or "run-by-path" in p:
        return "source (run-by-path)"
    if "synthesized" in p:
        return "source (synthesized)"
    for tier in ("binary", "source", "jar", "perl", "cargo", "go"):
        if tier in p:
            return tier
    return "long-tail (baked)"


def _version_from_purpose(purpose: str) -> str:
    """Pull the version anchor (commit / release / version) from a long-tail
    purpose string. `install_commands` generators emit `name (<tier> @ <ref>)`
    for source / synthesized / script-repo tiers — the ref IS the pinned
    install identity captured by the build. Returns '' if no anchor present."""
    if not purpose:
        return ""
    m = re.search(r"@\s*([A-Za-z0-9._-]{4,})", purpose)
    return m.group(1) if m else ""


# Strict version shape — must start with a digit and look like a real version
# token (1.4, 1.4-r122, 0.7.17-r1188, 3.1.2, 1.21). The leading-digit constraint
# means a banner like "Usage: seqtk <command>" can't be mistaken for a version.
_VER_TOKEN = re.compile(r"\b[Vv]?(\d+\.\d+(?:\.\d+)?(?:[._-][A-Za-z]?\d+)?)\b")


def _version_from_banner(banner: str) -> str:
    """Pull a version-shaped token from a tool's self-reported banner. The banner
    is runtime-captured stdout from `<tool> --version` / bare `<tool>` in the
    shipped image — structurally non-fakeable by the agent (the probe command is
    synthesized from a sanitized tool token inside container_build, no agent text
    reaches the shell). Looks for explicit 'Version: X.Y.Z' first (the high-
    confidence shape), then a bare version-shaped token. Returns '' if nothing
    matches the strict shape — agent can't smuggle arbitrary text into this cell.

    FIRST LINE ONLY — see `_first_line`. A version-shaped token further down the
    banner belongs to a dependency, not to this tool."""
    if not banner:
        return ""
    head = _first_line(banner)
    m = re.search(r"[Vv]ersion[: ]+[Vv]?(\d+\.\d+[A-Za-z0-9._-]*)", head)
    if m:
        return m.group(1)
    m = _VER_TOKEN.search(head)
    return m.group(1) if m else ""


def _install_anchor(tool: str, shipped: Optional[list]) -> str:
    """This tool's recorded version, else the pinned commit/ref/tag from its long-tail
    provenance (the install identity for source / synthesized / script-repo tiers).
    Empty for conda / pip / binary tiers (their provenance carries no `@ <ref>`).

    `shipped` holds `ShippedBinary`-shaped dicts. Matching is on the `tool` field —
    the exact PATH command the generator recorded — NOT a substring scan of prose,
    and never a key some producer does not write: a rung keyed on an unwritten field
    silently never fires, and the banner scraper below wins by default."""
    low = (tool or "").lower()
    if not low:
        return ""
    for s in shipped or []:
        if not isinstance(s, dict) or (s.get("tool") or "").lower() != low:
            continue
        # The producer's captured version outranks any anchor we could parse: it is
        # recorded, not inferred. None means NOT CAPTURED — fall through to the ref.
        if s.get("version"):
            return str(s["version"])
        return _version_from_purpose(s.get("provenance") or "")
    return ""


def _is_sha(s: str) -> bool:
    """Looks like a git commit SHA (≥7 hex chars). Used to decide whether to
    label an anchor as 'commit <hex>' (vs a tag like 'v1.4' that we'd suppress
    when a banner version is already showing)."""
    return bool(s) and len(s) >= 7 and bool(re.fullmatch(r"[0-9a-fA-F]+", s))


def _resolved_version(tool: str, pkg: Optional[dict], v: Optional[dict],
                      shipped: Optional[list]) -> str:
    """THE single definition of a tool's installed-version cell — used by every
    renderer, so the views can't disagree. (A forked copy that reads only rung 1
    reports `bcftools: null` while the ENV report says `1.23.1` — two readings of
    one fact, disagreeing. Add a consumer? Call THIS. Don't fork it.)

    Ordered RECORDED-BEFORE-SCRAPED, which is the honesty ordering:

      1. conda/pip metadata version   — RECORDED by the package manager
      2. shipped_binaries[].version   — RECORDED by the long-tail producer
      3. banner version, first line    — SCRAPED from what the binary printed
      4. evidence `out`, first line    — SCRAPED; the evidence command is agent-supplied
      5. install anchor (`@ <ref>`)    — the build-time pin from the provenance string

    1-2 are facts someone wrote down. 3-4 are inferences from prose, and an inference
    is exactly what cites htslib's version under bcftools' name — so anything recorded
    must outrank them: ranking the banner ahead of a recorded version lets a scraped
    guess beat a captured fact whenever both exist.

    Returns '' when nothing resolves — and '' means UNRECORDED. Render it as absence.
    Never let a caller substitute a plausible number for it (Rule 2)."""
    cv = (pkg or {}).get("version", "")
    if cv:
        return cv
    rv = _recorded_version(tool, shipped)
    if rv:
        return rv
    bv = _version_from_banner((v or {}).get("banner", ""))
    if bv:
        return bv
    ev = _extract_version((v or {}).get("out", ""))
    if ev:
        return ev
    return _install_anchor(tool, shipped)


def _recorded_version(tool: str, shipped: Optional[list]) -> str:
    """This tool's version as CAPTURED by its long-tail producer — a fact, not a
    parse. '' when the producer did not capture one (which several tiers currently do
    not; that is a known gap, and stating it beats guessing)."""
    low = (tool or "").lower()
    if not low:
        return ""
    for s in shipped or []:
        if isinstance(s, dict) and (s.get("tool") or "").lower() == low and s.get("version"):
            return str(s["version"])
    return ""


def _verif_index(verifications: list[dict]) -> dict[str, dict]:
    """name → its in-image verification record (match on tool token or label)."""
    idx: dict[str, dict] = {}
    for v in verifications or []:
        if not isinstance(v, dict):
            continue
        for key in (v.get("tool"), v.get("label")):
            if key:
                idx.setdefault(str(key).lower(), v)
    return idx


def _pkg_index(resolved: list[dict]) -> dict[str, dict]:
    return {p["name"].lower(): p for p in (resolved or []) if isinstance(p, dict) and p.get("name")}


_SPEC_RE = re.compile(r"^(?P<name>[^<>=!~ \[]+)\s*(?P<op>==|=|<=|>=|!=|~=|<|>)?\s*(?P<ver>.*)$")


def split_spec(tok: str) -> tuple[str, str]:
    """`samtools=1.21` → ('samtools', '1.21'); `notebook<7` → ('notebook', '<7');
    `fastqc` → ('fastqc', ''). An equality operator is dropped (a pin is a pin); any
    other operator stays on the version, because `<7` and `7` are different asks."""
    m = _SPEC_RE.fullmatch((tok or "").strip())
    if not m or not m.group("name"):
        return (tok or "").strip(), ""
    op, ver = m.group("op") or "", m.group("ver").strip()
    if not ver:
        return m.group("name"), ""
    return m.group("name"), (ver if op in ("", "=", "==") else f"{op}{ver}")


def requested_versions(record: dict) -> dict[str, str]:
    """tool → user-asked version (empty string if unpinned): a pin as `1.21`, a
    constraint as the operator it was asked with, `<7` / `>=1.2` / `!=3`. Sourced
    from the request_key (the canonical 'what was asked' tuple, present on every
    record build OR adopt), then conda_specs: the specs are the literal install
    asks, so a constraint one carries outranks the request_key's pin for that tool —
    the pin there is the version the install record resolved, not the ask.

    The .html renderer needs this for the requested-version cell in adopt mode
    (the biocontainer's digest binds the artifact to exactly that version, so
    'installed == requested' is honest with no in-locus probe).

    An image frozen as it is has the image for its key, which names no tool: the
    version asked for is the record's own `version`, and it is the first requested
    tool's, the one the image is for. No version asked, no entry.
    """
    out: dict[str, str] = {}
    rk = (record or {}).get("request_key", "") or ""
    if rk.startswith(IMAGE_KEY):
        tools = [str(t).strip() for t in (record.get("requested_tools") or [])]
        asked = str(record.get("version") or "").strip()
        if tools and tools[0] and asked:
            out[tools[0]] = asked
    elif "|" in rk:
        for tok in rk.split("|", 1)[0].split(","):
            n, v = split_spec(tok)
            if n:
                out[n] = v
    for s in (record or {}).get("conda_specs", []) or []:
        if isinstance(s, str):
            n, v = split_spec(s)
            if n and (n not in out or (v and v[0] in "<>!~")):
                out[n] = v
    return out


_CONSTRAINT_RE = re.compile(r"^(<=|>=|!=|~=|<|>)\s*(\S+)$")


def _version_tuple(s: str) -> Optional[tuple[int, ...]]:
    m = re.match(r"^v?(\d+(?:\.\d+)*)", (s or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def constraint_holds(requested: str, installed: str) -> Optional[bool]:
    """Whether `installed` satisfies a requested CONSTRAINT (`<7`, `>=1.2`, `!=3`,
    `~=1.4`). None when `requested` is not a constraint, or either side carries no
    numeric version to compare — a verdict is never read off a value that could not
    be parsed."""
    m = _CONSTRAINT_RE.fullmatch((requested or "").strip())
    if not m:
        return None
    op, want = m.group(1), _version_tuple(m.group(2))
    have = _version_tuple(_version_core(installed) or installed)
    if want is None or have is None:
        return None
    n = max(len(want), len(have))
    w, h = want + (0,) * (n - len(want)), have + (0,) * (n - len(have))
    if op == "<":
        return h < w
    if op == "<=":
        return h <= w
    if op == ">":
        return h > w
    if op == ">=":
        return h >= w
    if op == "!=":
        return h != w
    return have[:len(want) - 1] == want[:-1] and h >= w          # ~= (compatible release)


def _version_core(s: str) -> str:
    """The comparable version CORE of a version string — the leading vN.N(.N…)
    token, stripping a `=`/`v` prefix and any trailing build suffix (a biocontainer
    tag `1.21--h50ea8bc_0` → `1.21`; a conda build `1.9-hd...` → `1.9`). '' when no
    version-shaped token leads the string (a mulled hash, a commit sha) — which the
    divergence check reads as 'cannot compare', never as a mismatch."""
    return _extract_version(s or "")


def versions_diverge(requested: str, installed: str) -> bool:
    """True ONLY when both sides carry a clear, DIFFERING version core.

    Deliberately CONSERVATIVE: a report crying a false mismatch is itself a lie, so
    anything we cannot confidently compare returns False — either side absent /
    unpinned / unparseable, or one core a dotted-prefix of the other (requested
    `1.21` vs installed `1.21.0`, or a biocontainer core). A False here is NOT a
    claim of agreement; the two raw values are always shown side by side so a human
    still sees them. It only suppresses the ⚠, which must fire on real divergence
    alone.

    A requested CONSTRAINT is checked as one: `<7` against an installed `7.6.2` is a
    divergence (the ask was not met), `>=1.2` against `1.21` is not."""
    held = constraint_holds(requested, installed)
    if held is not None:
        return not held
    rq, inst = _version_core(requested), _version_core(installed)
    if not rq or not inst or rq == inst:
        return False
    if inst.startswith(rq + ".") or rq.startswith(inst + "."):
        return False
    return True


def version_divergences(record: dict) -> list[dict]:
    """[{tool, requested, installed}] for every REQUESTED tool whose OBSERVED
    installed version diverges from what was requested. THE single divergence
    computation (Rule 4): the ENV report, the attestation, and list_installed all
    read THIS, so a mismatch flagged on one surface is flagged on all.

    `installed` is `_resolved_version` — an observation of the shipped image (SBOM /
    recorded binary / the version the tool PRINTED), never the request. Empty when
    nothing diverges or nothing can be confidently compared."""
    req = requested_versions(record)
    pidx = _pkg_index(record.get("resolved_packages") or [])
    vidx = _verif_index(record.get("verifications") or [])
    shipped = record.get("shipped_binaries") or []
    out: list[dict] = []
    for tool in (record.get("requested_tools") or []):
        name = str(tool).split("=")[0].strip()
        if not name:
            continue
        rq = req.get(name) or req.get(str(tool).strip()) or ""
        inst = _resolved_version(name, pidx.get(name.lower()), vidx.get(name.lower()), shipped)
        if versions_diverge(rq, inst):
            out.append({"tool": name, "requested": rq, "installed": inst})
    return out


def _install_method(name: str, pkg: Optional[dict], shipped: list[dict]) -> str:
    """How this tool got into the image. Matches on the recorded `tool` field, not a
    substring scan of prose — `low in purpose` also matched any tool whose name was a
    substring of another's provenance line."""
    if pkg:
        return "pip (PyPI)" if pkg.get("kind") == "pypi" else "conda"
    low = name.lower()
    for s in shipped or []:
        if not isinstance(s, dict) or (s.get("tool") or "").lower() != low:
            continue
        if s.get("tier"):                    # the tier disclosed itself — believe it
            return str(s["tier"])
        return _tier_from_purpose((s.get("provenance") or "").lower())
    return "—"


def _locus_line(locus: str) -> str:
    """Where the validation ran, for the ENV report's "Validated on" row. Plain
    words: the reader of this row is a human deciding how far to trust the
    resource figures, not the I7 gate."""
    return {
        "native":   "this machine, natively. Run-time and memory figures are representative.",
        "emulated": ("this machine, under CPU emulation. Pass/fail results are exact; "
                     "run-time and memory figures are not representative."),
        "adopted":  "not run here. The image is trusted by its published digest.",
    }.get(locus or "", f"{locus or 'unknown'}")
