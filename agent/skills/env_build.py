"""
EnvBuild — the core orchestrator (library, interface-agnostic).

Turns a set of tool requests into a content-addressed, machine-verified env IMAGE.
This is THE product; MCP / CLI / skill are faces on top (not here). It sequences:

    declare (conda/pip, one co-solve via the engine)
      + install (each long-tail tool via an install_commands generator)
      → freeze (emit Dockerfile + buildx for the ship platform)
      → VERIFY: re-run every tool's evidence INSIDE the shipped image.

The honesty gate in the container-native model is "validated == shipped": a build
is accepted only if every declared tool's evidence passes in the exact image we
ship. That anchors the re-hash / clone-check / verify invariants on the image
itself — the bytes the user runs ARE the bytes verified.
Emits a BuildResult (image + image_digest + content_digest + per-tool evidence).

Pure helpers (content_digest, the build plan) are unit-testable; build()/verify()
drive a real container and are exercised by live verification.
"""

from __future__ import annotations

from typing import Any, Optional

from agent.skills import env_honesty as _honesty
from agent.skills import freeze as _freeze
from agent.skills import locus as _locus
from agent.skills.container_build import BASE_IMAGE, ContainerBuild, EnvEngine
from agent.skills.outcomes import proven, broke


class EnvBuild:
    def __init__(self, name: str, version: str = "", *, platform: str = "linux/amd64",
                 base: str = BASE_IMAGE, engine: Optional[EnvEngine] = None,
                 channels: Optional[list[str]] = None,
                 accelerator: Optional[dict] = None, license_gated: bool = False,
                 licenses: Optional[list[str]] = None, redistributable: bool = True,
                 prebaked_lock_files: Optional[dict[str, str]] = None,
                 apt_snapshot: str = ""):
        self.name = name
        self.version = version
        self.platform = platform
        # apt_snapshot pins both the live build container's apt AND the emitted
        # Dockerfile's apt to snapshot.debian.org/<timestamp>. Threaded through
        # to ContainerBuild so it's used end-to-end.
        self.apt_snapshot = apt_snapshot
        self.cb = ContainerBuild(base=base, platform=platform, engine=engine,
                                 channels=channels, apt_snapshot=apt_snapshot)
        self.conda_specs: list[str] = []
        self.pip_specs: list[str] = []        # PyPI specs (engine --pypi, into the lock)
        self.tools: list[dict] = []           # long-tail generator specs
        self.verifications: list[dict] = []   # [{label, tool, check, engine_coupled}]
        self.lock_text = ""
        self.lock_files: dict[str, str] = {}  # engine lock artifacts {name: content}
        # tool → the version the artifact reported when asked in the shipped image
        # (filled by verify_in_image's per-tier probes). Empty until then, and a tool
        # missing from it stays `version: None` — "not captured", stated not guessed.
        self.captured_versions: dict[str, str] = {}
        # If set, REPLAY from these instead of solving — the recipe-replay path.
        # The lock files (pixi.toml + pixi.lock for pixi; environment-lock.txt for
        # micromamba) were captured at a prior freeze and carried verbatim in the
        # recipe. Same lock → same env, byte-for-byte, across time and machines.
        self.prebaked_lock_files = prebaked_lock_files
        # POLICY_CLEAN inputs (I12/I13) — env-level claims the contract guards.
        self.accelerator = accelerator
        self.license_gated = license_gated
        self.licenses = licenses or []
        self.redistributable = redistributable

    # -- DECLARE the request (no container work yet) -----------------------
    def add_conda(self, specs: list[str], verify: list[tuple[str, str]]) -> "EnvBuild":
        """Add conda/pip specs (co-solved together) + how to verify each in the
        image: verify = [(label, tool_command)], run via the engine. The label is
        the tool token the contract's shape rule anchors on."""
        self.conda_specs += specs
        for label, cmd in verify:
            self.verifications.append({"label": label, "tool": label, "check": cmd,
                                       "engine_coupled": True})
        return self

    def add_pip(self, specs: list[str], verify: list[tuple[str, str]]) -> "EnvBuild":
        """Add PyPI specs (engine --pypi → into the lock, materializes with the conda
        layer) + how to verify each in the image. Verifications are engine-coupled
        (pip CLIs / `python -c import` run in the engine env, not the base PATH)."""
        self.pip_specs += specs
        for label, cmd in verify:
            self.verifications.append({"label": label, "tool": label, "check": cmd,
                                       "engine_coupled": True})
        return self

    def add_tool(self, spec: dict) -> "EnvBuild":
        """Add a long-tail tool from an install_commands generator. Its `evidence`
        (with the right engine coupling) becomes the in-image verification; its
        `tool` token anchors the anti-echo-cheat shape rule."""
        self.tools.append(spec)
        self.verifications.append({"label": spec.get("purpose", "tool"),
                                   "tool": spec.get("tool", ""),
                                   "check": spec["evidence"],
                                   # F10: where this evidence must RUN, when its
                                   # generator says the cwd is part of the invocation.
                                   # Never folded into `check` — see the note in
                                   # install_commands.script_repo for why that would
                                   # launder the anti-echo-cheat rule.
                                   "workdir": spec.get("evidence_workdir", ""),
                                   # the other names that count as invoking this tool
                                   # (a run-by-path repo's entrypoint), from the install
                                   # arguments, so the token rule reads structure.
                                   "tool_aliases": list(spec.get("tool_aliases") or []),
                                   "engine_coupled": spec.get("engine_coupled", False)})
        return self

    def add_check(self, tool: str, command: str) -> "EnvBuild":
        """Add the caller's own check for a tool no install step is named for: a second
        command another step's install ships. Held to the shape rule and the control
        image like every verification."""
        self.verifications.append({"label": tool, "tool": tool, "check": command, "engine_coupled": False})
        return self

    # -- BUILD in the container -------------------------------------------
    def build(self) -> dict[str, Any]:
        # The shape rule reads a string and costs nothing; the build costs minutes. A
        # cheat shape is refused here with check_build's own words, before a container
        # starts — check_build still runs it on the shipped image, so nothing is lost
        # by asking early.
        for v in self.verifications:
            shape = _honesty.evidence_shape_violation(v.get("check", ""), v.get("tool", ""),
                                                      v.get("tool_aliases") or ())
            if shape and _honesty.evidence_shape_violation(
                    v.get("check", ""), v.get("tool", ""), v.get("tool_aliases") or (),
                    require_tool_token=False) is None:
                # Only the token clause failed: the evidence invokes a command, or imports
                # a module, that is not the package's name. The built image says which
                # commands and modules the package ships; verify_in_image reads them and
                # applies the clause then.
                v["tool_aliases_pending"] = True
                continue
            if shape:
                return broke("env_build.evidence_shape", success=False, stage="evidence_preflight",
                             tool=v.get("tool", ""), label=v.get("label", ""),
                             evidence=v.get("check", ""), error=shape)
        s = self.cb.start()
        if not s.get("success"):
            return broke("env_build.start_failed", **{**s, "success": False, "stage": "start"})
        # ENV LAYER — two paths:
        #   PREBAKED (recipe replay): write the captured lock files + materialize
        #     via `pixi install --locked` — NO solve. Identical env across time/
        #     machines; rebuild months later doesn't drift on newer bioconda builds.
        #   FRESH (first freeze): co-solve all conda + pip specs in one pass, then
        #     read the lock files back out for the recipe and the content digest.
        if self.prebaked_lock_files:
            d = self.cb.declare_locked(self.prebaked_lock_files)
            if not d.get("success"):
                return broke("env_build.declare_locked_failed", **{**d, "success": False, "stage": "declare_locked"})
        else:
            if self.conda_specs:
                d = self.cb.declare(self.conda_specs)
                if not d.get("success"):
                    return broke("env_build.declare_failed", **{**d, "success": False, "stage": "declare"})
            if self.pip_specs:
                dp = self.cb.declare_pypi(self.pip_specs)
                if not dp.get("success"):
                    return broke("env_build.declare_pypi_failed", **{**dp, "success": False, "stage": "declare_pypi"})
        if self.conda_specs or self.pip_specs or self.prebaked_lock_files:
            # capture lock per-file AFTER both layers — `lock_files` carries the
            # files individually so the recipe can ship them; `lock_text` is the
            # concatenation order-defined by engine.lock_artifacts() for the
            # content digest (unchanged from the pre-prebaked behavior).
            for art in self.cb.engine.lock_artifacts():
                cat = self.cb.exec(f"cat {self.cb.workdir}/{art} 2>/dev/null")
                content = cat.get("stdout", "")
                self.lock_files[art] = content
                self.lock_text += content
        for spec in self.tools:
            r = self.cb.install(spec)
            if not r.get("success"):
                return broke("env_build.install_failed", **{**r, "success": False, "stage": "install", "tool": spec.get("purpose")})
        return proven("env_build.built", success=True)

    # -- FREEZE + the honesty gate ---------------------------------------
    def freeze(self) -> dict[str, Any]:
        return self.cb.freeze(self.name, self.version)

    def verify_in_image(self, image: str) -> dict[str, Any]:
        """Re-run EVERY tool's evidence in the shipped image and return one rich
        record per verification (label, tool, RAW check, engine_coupled, rc,
        passed, out). The contract (env_honesty.check_build) reads these to assert
        VALIDATED_IN_IMAGE — both the shape (on the RAW check) and the pass.

        `check` is the command that decided the row. For a check that ends by falling
        back to a PATH lookup that is the part before the lookup, or the lookup alone
        when only it passed; the row then carries `not_run`, the part that was tried
        and how it ended, and reads as found, not run."""
        # Run each tool's evidence the way the shipped image is RUN on HPC: PLAIN
        # exec in the self-activating image (env baked onto PATH), NOT via `pixi run`
        # / `micromamba run`. This makes validated==shipped literal — a tool that
        # passes only under engine-run activation but is unreachable via `apptainer
        # exec image <tool>` is now correctly caught (the GAB python-on-PATH gap).
        # The token clause deferred at build(): the package's own commands, read off the
        # image, are the names that satisfy it, and the record carries them.
        for v in self.verifications:
            if not v.pop("tool_aliases_pending", False):
                continue
            names = self.cb.package_commands(image, v.get("tool", ""))
            v["tool_aliases"] = names
            shape = _honesty.evidence_shape_violation(v.get("check", ""), v.get("tool", ""), names)
            if shape:
                return broke("env_build.evidence_shape", success=False, stage="evidence",
                             tool=v.get("tool", ""), label=v.get("label", ""),
                             evidence=v.get("check", ""),
                             error=shape + (f"; the commands and Python modules the package "
                                            f"ships in the image are {', '.join(names)}" if names else
                                            "; the package ships no command and no Python module "
                                            "in the image"))
        # A check that ends by falling back to a PATH lookup is run without that ending;
        # the lookup is asked only when the tool started and knew none of the flags tried
        # (`env_honesty.lookup_ending`), and the row records the check that passed.
        endings = [_honesty.lookup_ending(v["check"]) for v in self.verifications]
        finals = [(v, before or v["check"]) for v, (before, _) in zip(self.verifications, endings)]
        # Banner probes — per-tool self-reported version capture from the shipped
        # binary. Tokens come from the structural `tool` field set by the install
        # primitive (not freeform purpose), and container_build sanitises each one
        # before synthesizing a probe command — non-fakeable by the agent.
        tools = list(dict.fromkeys(v.get("tool", "") for v in self.verifications
                                   if v.get("tool")))
        res = self.cb.validate_in_image(
            image, [c for _, c in finals], probe_tools=tools,
            workdirs={check: v["workdir"] for v, check in finals if v.get("workdir")})
        banners = res.get("banners", {}) or {}
        # Per-tier VERSION PROBES — the tiers whose artifact is not a PATH command
        # (an R package, a perl module) have a version but no banner, so the generic
        # `<tool> --version` above can only ever return a shell error for them. Their
        # generator carries the right question instead (`packageVersion()`,
        # `$Module::VERSION`); ask it here, in the shipped image, and the answer is
        # RECORDED on shipped_binaries[].version rather than left for a reader to
        # scrape out of whatever the evidence command happened to print.
        self.captured_versions = self.cb.probe_versions(
            image, {s.get("tool", ""): s.get("version_probe", "")
                    for s in self.cb.longtail if s.get("version_probe")})
        # The control experiment, on this path too: imported, not reimplemented, so
        # there is one copy of the check.
        from agent.skills.freeze_from_image import _evidence_discriminates

        records, vacuous = [], []
        for (v, run_cmd), (_, lookup) in zip(finals, endings):
            r = res["checks"].get(run_cmd, {})
            tool = v.get("tool", "")
            not_run = None
            if lookup and _honesty.lookup_may_answer(r.get("rc"), r.get("out", "")):
                found = self.cb.validate_in_image(image, [lookup])["checks"].get(lookup, {})
                if found.get("rc") == 0:
                    not_run = {"check": run_cmd, "rc": r.get("rc"), "out": r.get("out", "")}
                    run_cmd, r = lookup, found
            passed = r.get("rc") == 0
            # Only interrogate evidence that PASSED — a failing check is already
            # refusing, and the control run costs a container.
            # self.cb.platform, not self.platform: the control must run on the SAME
            # platform the image was validated on, and that is the container build's.
            control, note = (_evidence_discriminates(self.cb.platform, run_cmd)
                             if passed else ("not_applicable", "evidence did not pass"))
            if control == "vacuous":
                vacuous.append(f"{tool or v['label']}: {v['check']!r} — {note}")
            records.append({"label": v["label"], "tool": tool,
                            "check": run_cmd, "engine_coupled": v["engine_coupled"],
                            "tool_aliases": list(v.get("tool_aliases") or []),
                            "evidence": _honesty.evidence_kind(run_cmd, tool, v.get("tool_aliases") or ()),
                            "rc": r.get("rc"), "passed": passed,
                            "out": r.get("out", ""),
                            "banner": banners.get(tool, ""),
                            "control": control, "control_note": note})
            if not_run:
                # the tool was found, not run: what was tried on it, and how that ended
                records[-1]["not_run"] = not_run
        if vacuous:
            # REFUSE, never degrade: we RAN the experiment and it came back negative.
            # `unchecked` (no docker, no network) is the state that degrades; this is
            # the state where the evidence is proven not to be evidence.
            return broke("env_build.vacuous_evidence", success=False,
                         verifications=records,
                         error="evidence that passes with or without the tool installed, "
                               "so it cannot prove the image carries what you asked for: "
                               + "; ".join(vacuous))
        if all(row["passed"] for row in records):
            return proven("env_build.verified_in_image", success=True, verifications=records)
        return broke("env_build.verification_in_image_failed", success=False, verifications=records)

    # -- the content address ---------------------------------------------
    def content_digest(self) -> str:
        """sha256 over what was actually GOT: the engine lock + the long-tail
        commands + platform + engine + the digest-pinned BASE IMAGE. Identical
        requests → identical digest.

        `base` is the runtime FROM (BASE_IMAGE, pinned by @sha256) — the OS
        foundation of the artifact. Including it binds the base layer to the anchor
        (two builds on different bases do not collide). NOT included: the apt
        runtime libs (system_packages) — `apt-get update` pulls fresh lists from the
        Debian mirror, so those versions can drift even from a pinned base and would
        make the digest non-reproducible (verify-by-rebuild would spuriously fail).
        They are captured in the SBOM (system_packages) as informational, and the
        report states plainly they are not version-pinned.

        UNLESS an apt_snapshot is pinned — then the apt layer IS reproducible (the
        snapshot URL serves byte-identical bytes), so the snapshot timestamp folds
        into the digest. When apt_snapshot is empty the digest is unchanged from
        the pre-Phase-2 computation (existing recipes still verify)."""
        parts = {
            "lock": self.lock_text,
            "longtail": sorted(s["command"] for s in self.cb.longtail),
            "platform": self.platform,
            "engine": self.cb.engine.name if (self.conda_specs or self.pip_specs) else "none",
            "base": self.cb.base,
        }
        if self.apt_snapshot:
            parts["apt_snapshot"] = self.apt_snapshot
        return _freeze.compute_content_digest(parts)

    # -- EnvCache bridge: "solve once, pull by digest" --------------------
    def request_key(self) -> str:
        """The cache LOOKUP handle — what was ASKED for (tools+platform+policy),
        order-independent. content_digest (what was GOT) is the real identity;
        this is just the handle freeze.request_key produces for the host path too,
        so the same env asked for either way collides in one cache.

        Includes all POLICY facets (gated, accelerator-policy hash, licenses
        hash) so a policy-distinct artifact doesn't share a slot with one that
        was built under different policy — the dorado-stress D5 finding."""
        tools: list[tuple[str, str]] = []
        from agent.skills.env_report_helpers import split_spec
        for s in self.conda_specs + self.pip_specs:
            tools.append(split_spec(s))
        for spec in self.tools:
            tools.append((spec.get("tool", "") or spec.get("purpose", ""), ""))
        accel = (self.accelerator or {}).get("type", "none") if self.accelerator else "none"
        return _freeze.request_key(
            tools, self.platform, accel,
            gated=self.license_gated, accel_policy=self.accelerator,
            licenses=self.licenses,
        )

    # DELIBERATELY no EnvCache record builder or solve-once entry point here: a second
    # record builder can mint a shape that skips the contract (e.g. one that omits
    # `verifications`), and a second `mode` vocabulary alongside freeze_record's
    # "adopt"|"build" is a landmine for every consumer that branches on it.
    # The live path is freeze() → env_freeze.build_env_image → EnvBuild.run(), which
    # assembles its record in freeze_tools and gates it on check_build there.

    # -- run it all -------------------------------------------------------
    def run(self) -> dict[str, Any]:
        """Full core flow → a BuildResult. The honesty gate is env_honesty.check_build:
        the build is accepted (success=True) only if it satisfies the container-native
        Layer-1 contract — BUILT, VALIDATED_IN_IMAGE, POLICY_CLEAN."""
        try:
            b = self.build()
            if not b.get("success"):
                return b
            fr = self.freeze()
            if not fr.get("success"):
                return broke("env_build.freeze_failed", **{**fr, "success": False, "stage": "freeze"})
            digest = self.cb.image_digest(fr["image"])
            v = self.verify_in_image(fr["image"])
            if "verifications" not in v:
                # A check refused for its shape once the image could be read: nothing was
                # run, so there is no verification to record. The refusal is the answer.
                return {**v, "image": fr["image"]}
            # WHERE this build + its in-image validation ran. The VALIDATED_IN_IMAGE
            # pass/fail above is sound regardless (emulators are faithful), but I7
            # timings are authoritative only when native — so we stamp it, never
            # overclaiming. Cheap (one `docker version`); the emulator probe (a
            # container run) is left to a diagnostic/face, not the build hot path.
            locus = _locus.detect_locus(self.platform)
            result = {
                "name": self.name, "version": self.version, "platform": self.platform,
                "engine": self.cb.engine.name if (self.conda_specs or self.pip_specs) else "none",
                "image": fr["image"], "image_digest": digest,
                "content_digest": self.content_digest(),
                "conda_specs": list(self.conda_specs),
                "longtail_steps": [{"command": s["command"], "purpose": s["purpose"],
                                    "tool": s.get("tool", ""),
                                    # what the artifact answered when asked in the
                                    # shipped image, or "" for "not captured".
                                    "captured_version": self.captured_versions.get(
                                        s.get("tool", ""), ""),
                                    "runtime_packages": list(s.get("runtime_packages") or []),
                                    **({"provenance": s["provenance"]} if s.get("provenance") else {})}
                                   for s in self.cb.longtail],
                "verifications": v["verifications"],
                "validated_in_shipped_image": v["success"],
                "validation_locus": locus["locus"],
                "i7_authoritative": locus["i7_authoritative"],
                "locus_advisory": locus["advisory"],
                # the full resolved closure (for the env report's "along for the
                # ride" split) — read from the built env, captured while the build
                # container is still alive (close() is in the finally below).
                "resolved_packages": self.cb.resolved_packages(),
                # the OS/apt layer of the SBOM, read from the SHIPPED image — makes
                # the artifact fully self-describing (conda + pip + apt, versioned).
                "system_packages": self.cb.system_packages(fr["image"]),
                # PER-FILE lock artifacts (pixi.toml + pixi.lock for pixi). The
                # recipe carries these so a replay months later does NO solve —
                # identical env across time and machines. `lock` (above) is the
                # concatenation used for the content digest; `lock_files` is the
                # structured form the recipe + replay path consume.
                "lock_files": dict(self.lock_files),
                # The snapshot.debian.org timestamp pinning the apt layer. Empty
                # for pre-Phase-2 builds (apt floats). When set, the recipe carries
                # it forward so every replay resolves apt to the same bytes.
                "apt_snapshot": self.apt_snapshot,
                # POLICY_CLEAN inputs
                "accelerator": self.accelerator,
                "license_gated": self.license_gated,
                "licenses": self.licenses,
                "redistributable": self.redistributable,
            }
            violations = _honesty.check_build(result)
            result["honesty_violations"] = violations
            result["success"] = not violations
            return result
        finally:
            self.cb.close()
