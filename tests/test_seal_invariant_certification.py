"""Adversarial certification of a gate that refuses at its seam: `freeze` refuses a
GATED build with no recorded licence before any docker work (I13, the licence
firewall).

The test crafts the attack and names the code the gate answers with, so the gate is
proven to fire on exactly that attack.
"""
from __future__ import annotations


def test_i13_early_gate_refuses_gated_without_license(monkeypatch):
    """I13.gated_license_recorded: freeze must refuse a GATED build with an empty
    licenses[] BEFORE any docker work (the early gate) — republishing a gated
    artifact with no recorded license is the license-firewall's core attack."""
    from agent.mcp_tools import freeze_tools
    from agent import mcp_server as _ms
    monkeypatch.setattr(_ms, "_check_disk_failsafe", lambda: None)
    monkeypatch.setattr(_ms, "_check_docker_available", lambda: None)
    res = freeze_tools.freeze(env_name="bioinf_gated_zzz", tools=["cellranger"],
                              gated=True, licenses=[])
    assert res.get("outcome") == "refused", res
    assert res.get("code") == "freeze.gated_no_license", res
    assert any(v.get("invariant") == "I13.gated_license_recorded"
               for v in res.get("honesty_violations", [])), res
