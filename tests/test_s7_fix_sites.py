"""
Apptainer delivery advice never targets the head node.

The archive-mode advice builds the .sif LOCALLY and ships it (what
stage_apptainer_image does); the pull-mode advice names a compute node. A head-node
build is what the standing cluster rule forbids, so the advice must never say
"then on the HPC: apptainer build …".
"""
from __future__ import annotations


# ───────────────────────── F21 — delivery advice never targets the head node ─

def test_archive_delivery_advice_builds_locally_never_on_the_hpc():
    from agent.skills.freeze import apptainer_delivery
    hpc = apptainer_delivery(mode="build", sif_name="x.sif", tarball="x.tar")
    assert "then on the HPC" not in hpc["get_image"]
    assert "LOCALLY" in hpc["get_image"]
    # the runnable command itself survives — advice changed, mechanism did not
    assert "apptainer build x.sif docker-archive://x.tar" in hpc["get_image"]


def test_pull_delivery_advice_names_a_compute_node_not_the_head_node():
    from agent.skills.freeze import apptainer_delivery
    hpc = apptainer_delivery(mode="adopt", sif_name="x.sif",
                             image_by_digest="quay.io/x@sha256:" + "ab" * 32)
    assert "never on the head node" in hpc["get_image"]
