"""`PipelineStep.remote_outputs` — where an off-host step's outputs live at the locus
that produced them — is a path channel of the record, so the absoluteness rule holds
it to the same standard as `inputs` and `detected_outputs`: a relative remote output
never becomes a record (`PipelineStep._paths_are_absolute`).
"""
from __future__ import annotations

import pytest


def test_remote_outputs_is_held_to_the_same_absoluteness_rule():
    from pydantic import ValidationError
    from agent.models.core_data import PipelineStep
    step = {"step": 1, "tool": "t1", "command": "c1", "returncode": 0,
            "inputs": [], "detected_outputs": ["/local/a.tsv"],
            "validation": {"/local/a.tsv": {"passed": True}},
            "validation_locus": "cluster",
            "resource_usage": {"wall_seconds": 1.0, "peak_rss_mb": 1.0, "max_cpu_percent": 1.0},
            "remote_outputs": ["relative/a.tsv"]}
    with pytest.raises(ValidationError, match="remote_outputs.*relative/a.tsv"):
        PipelineStep.model_validate(step)
