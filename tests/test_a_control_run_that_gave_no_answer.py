"""A control run that gave no answer is not a control the evidence failed.

Agent-written evidence is run a second time in an image that lacks the tool and must fail
there. A run that was cut off at its time limit, or that docker never started, ended
non-zero too, and was recorded as that failure: the record then said the evidence tells
the two images apart when nothing had been learnt.
"""
from __future__ import annotations

import pytest

from agent.skills import freeze_from_image as ffi


@pytest.mark.parametrize("rc, verdict", [
    (0, "vacuous"),
    (127, "discriminating"), (1, "discriminating"), (2, "discriminating"), (126, "discriminating"),
    (124, "unchecked"),      # the control run timed out
    (125, "unchecked"),      # docker could not start the container
])
def test_a_control_run_answers_only_when_the_command_ran_to_its_end(monkeypatch, rc, verdict):
    monkeypatch.setattr(ffi, "_image_present", lambda image: True)
    monkeypatch.setattr(ffi, "_run_in_image",
                        lambda image, platform, command, timeout=300, maxlen=400: {"rc": rc, "out": "…"})
    got, note = ffi._evidence_discriminates("linux/amd64", "samtools --version")
    assert got == verdict
    if verdict == "unchecked":
        assert f"rc={rc}" in note and "no answer" in note

