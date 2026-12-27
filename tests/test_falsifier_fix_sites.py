"""
Fix sites for three ways a result can misstate what was observed, pinned.

A registry probe that errored is not a registry miss; a library load followed by a
call is a run while a bare load only finds the tool; and a phenopacket's subject id
reaches the VCF sample column verbatim, with any forced rewrite disclosed.
"""
from __future__ import annotations

from pathlib import Path

import pytest


# ─────────────────────────── FD1 — an error is not a negative observation ──────────

class TestPullableImageThreeStates:
    """resolve_tool's pullable_image said `found: false` for bioconductor-deseq2=1.50.2
    while freeze's identical probe, minutes later, adopted the image by digest. The
    swallowed exception arm returned the same shape as a genuine registry miss."""

    AVAIL = {"conda": {"available": True, "latest": "1.50.2",
                       "bioc_spec": "bioconductor-deseq2"}}

    def test_probe_error_is_unchecked_not_absent(self, monkeypatch):
        from agent.skills import resolver
        def boom(*a, **k):
            raise TimeoutError("quay.io timed out")
        monkeypatch.setattr(resolver, "_resolve_biocontainer", boom)
        r = resolver.pullable_image(self.AVAIL, "deseq2", version="1.50.2", chosen="conda")
        assert r["found"] is False
        assert r["checked"] is False, "a failed probe must not present as a registry answer"
        assert "TimeoutError" in r["probe_error"]
        assert "NOT evidence" in r["reason"]

    def test_genuine_miss_is_checked(self, monkeypatch):
        from agent.skills import resolver
        monkeypatch.setattr(resolver, "_resolve_biocontainer",
                            lambda *a, **k: {"found": False, "reason": "no such repo"})
        r = resolver.pullable_image(self.AVAIL, "deseq2", version="1.50.2", chosen="conda")
        assert r["found"] is False and r["checked"] is True
        assert r["reason"] == "no such repo"

    def test_non_conda_pick_is_not_probed_and_says_so(self):
        from agent.skills import resolver
        r = resolver.pullable_image({}, "sometool", chosen="binary")
        assert r["found"] is False and r["checked"] is False
        assert "not probed" in r["reason"]

    def test_hit_shape_unchanged(self, monkeypatch):
        from agent.skills import resolver
        monkeypatch.setattr(
            resolver, "_resolve_biocontainer",
            lambda *a, **k: {"found": True, "image": "quay.io/biocontainers/x:1",
                            "image_by_digest": "quay.io/biocontainers/x@sha256:ab",
                            "digest": "sha256:ab"})
        r = resolver.pullable_image(self.AVAIL, "deseq2", chosen="conda")
        assert r["found"] is True and r["source"] == "biocontainer"


# ─────────────────────────── FD2 — a load followed by self-checking work ────────────

class TestEvidenceKindLoadThenWork:
    """`Rscript -e 'library(DESeq2); …; DESeq(dds); stopifnot(…)'` was disclosed as a
    load-only probe on a real freeze while the command ran the tool's main entrypoint.
    A load followed by a call is a run; a load alone, or a load followed by printing or
    session utilities, only finds the tool."""

    FD2_COMMAND = ("Rscript -e 'suppressMessages(library(DESeq2)); set.seed(1); "
                   "m <- matrix(rnbinom(240, mu=50, size=10), nrow=40); "
                   "dds <- DESeqDataSetFromMatrix(m, cd, ~condition); "
                   "dds <- DESeq(dds, quiet=TRUE); r <- results(dds); "
                   "stopifnot(nrow(r)==40); cat(\"ok\")'")

    def test_the_fd2_command_ran(self):
        from agent.skills.env_honesty import EVIDENCE_RAN, evidence_kind
        assert evidence_kind(self.FD2_COMMAND, "bioconductor-deseq2") == EVIDENCE_RAN

    @pytest.mark.parametrize("cmd", [
        "Rscript -e 'library(DESeq2)'",
        "python -c 'import numpy'",
        "python3 -m talos",
        # a load followed by a session utility runs nothing of the tool
        "Rscript -e 'library(DESeq2); sessionInfo()'",
    ])
    def test_load_only_and_session_utilities_only_find_the_tool(self, cmd):
        from agent.skills.env_honesty import EVIDENCE_FOUND, evidence_kind
        assert evidence_kind(cmd, "bioconductor-deseq2") == EVIDENCE_FOUND

    def test_a_load_followed_by_a_call_ran(self):
        from agent.skills.env_honesty import EVIDENCE_RAN, evidence_kind
        assert evidence_kind("Rscript -e 'library(DESeq2); dds <- DESeq(dds)'", "bioconductor-deseq2") == EVIDENCE_RAN


# ─────────────────────────── FD4 — the sample name is the subject id ────────────────

def _write_ppkt_meta(tmp_path: Path, subject_id: str) -> dict:
    from agent.skills import workspace
    core = workspace.resources_root() / "core_test_data_hg38" / "phenopackets"
    core.mkdir(parents=True)
    import yaml
    (core / "PPK_1_meta.yaml").write_text(yaml.safe_dump({
        "phenopacket_id": "PPK_1", "subject_id": subject_id,
        "variants": [{"chrom": "chr7", "pos": 5527786, "ref": "C", "alt": "T",
                      "gene": "ACTB", "allelic_state": "heterozygous"}],
        "genome_assembly": "hg38", "source_url": "http://x", "file": "PPK_1.json",
    }))
    # config paths.data_dir is read relative to the PROJECT root, so hand the skill an
    # absolute path via a config rooted at tmp_path
    return {}


class TestVcfSampleNameVerbatim:
    def test_space_in_subject_id_is_preserved(self, tmp_path, monkeypatch):
        from agent.skills import core_test_data
        cfg = _write_ppkt_meta(tmp_path, "Patient N")
        monkeypatch.setattr(core_test_data.Path, "resolve",
                            core_test_data.Path.resolve, raising=False)
        # point the module's project-root derivation at tmp_path by patching the
        # function's data-dir resolution: easiest honest route is a config whose
        # data_dir is absolute — the skill joins project_root/config-path, so make
        # the joined path exist by symlinking. Simpler: call with a data_dir that
        # resolves inside tmp via monkeypatched project root.
        monkeypatch.setattr(core_test_data, "__file__",
                            str(tmp_path / "agent" / "skills" / "core_test_data.py"))
        out = tmp_path / "out.vcf"
        r = core_test_data.phenopacket_to_vcf(cfg, "PPK_1", str(out))
        assert r["success"], r
        assert r["sample_id"] == "Patient N", (
            "Exomiser cross-checks the phenopacket subject id against the VCF sample "
            "name; flattening the space made it refuse the pair (FD4, job 1128831)")
        header = [l for l in out.read_text().splitlines() if l.startswith("#CHROM")][0]
        assert header.split("\t")[-1] == "Patient N"
        assert "sample_id_note" not in r

    def test_tab_is_rewritten_and_disclosed(self, tmp_path, monkeypatch):
        from agent.skills import core_test_data
        cfg = _write_ppkt_meta(tmp_path, "bad\tid")
        monkeypatch.setattr(core_test_data, "__file__",
                            str(tmp_path / "agent" / "skills" / "core_test_data.py"))
        out = tmp_path / "out.vcf"
        r = core_test_data.phenopacket_to_vcf(cfg, "PPK_1", str(out))
        assert r["success"], r
        assert r["sample_id"] == "bad_id"
        assert "sample_id_note" in r, "a forced rewrite must be disclosed, never silent"
