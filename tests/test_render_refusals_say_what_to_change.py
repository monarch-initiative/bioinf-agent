"""A sizing refusal names every field to change, in one answer.

A stage sizing the Nextflow files cannot carry is reported for every bad field at once,
not one per build: by the description's check before a record exists, and again by the
generator for a record that holds one anyway.
"""
from __future__ import annotations

import pytest
from pipeline_fixtures import problems_of, rnaseq_description, rnaseq_record

from agent.skills import pipeline_record as pr
from agent.skills import pipeline_render_nextflow as nf
from agent.skills.pipeline_render import PipelineRenderError, render_pipeline_files

BAD = {"hisat2": {"mem": "8 GB", "time": "2h"}}
PROBLEMS = ["stage hisat2: mem '8 GB' must look like 8G or 12000M",
            "stage hisat2: time '2h' must look like HH:MM:SS or D-HH:MM:SS"]


def test_every_bad_sizing_field_is_reported_at_once():
    assert problems_of(rnaseq_description(sized=BAD)) == PROBLEMS
    with pytest.raises(pr.PipelineRefusal) as e:
        rnaseq_record(sized=BAD)
    assert e.value.code == "pipeline.description_invalid" and e.value.problems == PROBLEMS


def test_the_generator_reports_every_bad_sizing_field_of_a_record_at_once():
    rec = rnaseq_record()
    rec.stage("HISAT2").resources.mem = "8 GB"
    rec.stage("HISAT2").resources.time = "2h"
    problems = nf.form_problems(rec)
    assert len(problems) == 2
    assert problems[0].startswith("stage HISAT2: mem='8 GB'") and "time='2h'" in problems[1]
    with pytest.raises(PipelineRenderError) as e:
        render_pipeline_files(rec)
    assert e.value.code == "pipeline.form_refused"
    assert "mem='8 GB'" in e.value.error and "time='2h'" in e.value.error


def test_a_well_sized_record_has_no_form_problems():
    rec = rnaseq_record(sized={"hisat2": {"mem": "8G", "time": "02:00:00"}})
    assert nf.form_problems(rec) == []
