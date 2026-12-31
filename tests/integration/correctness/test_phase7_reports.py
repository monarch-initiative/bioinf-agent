"""The ENV report's theme: ONE stylesheet, TWO palettes, an in-page toggle.

The report carries a cyber default plus a professional/light theme switched by an
in-page toggle. The tidy discipline that makes the toggle WORK is testable: no raw hex
may live below the :root palette blocks, because a stray literal is a colour that
silently won't switch.
"""
from __future__ import annotations

import re

import pytest

from env_records import env_record

from agent.skills.env_report_html import _CSS, render_env_report_html


@pytest.mark.integration
def test_the_report_carries_the_toggle_and_two_palettes():
    html = render_env_report_html(env_record())
    assert ':root[data-theme="cyber"]' in html   # cyber (default)
    assert ':root[data-theme="light"]' in html   # professional
    assert 'class="theme-toggle"' in html         # the control
    assert "__toggleTheme" in html                # the flip
    assert "bioinf-theme" in html                 # persisted choice
    assert _CSS in html                           # the one stylesheet, whole


@pytest.mark.integration
def test_no_raw_hex_below_the_palette_blocks():
    """Every colour flows through a variable, so NO raw hex may appear below the two
    :root palette blocks. A stray literal is a colour that won't switch themes."""
    rest = re.sub(r":root[^{]*\{[^}]*\}", "", _CSS)   # drop the palette blocks
    assert re.findall(r"#[0-9a-fA-F]{3,6}\b", rest) == []


@pytest.mark.integration
def test_the_report_renders_deterministically():
    assert render_env_report_html(env_record()) == render_env_report_html(env_record())
