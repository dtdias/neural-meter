"""Expanded HUD sizing: columns = visible sources, no empty column, titles inside the viewport.

Each case runs the real HUD (show()) in a subprocess so the DPI scale is applied at QApplication
creation (QT_SCALE_FACTOR), like the user's 125-150% displays. The work area is forced to a fixed
size (NM_PROBE_AREA_HEIGHT / width 2048) so the assertions do not depend on the runner's screen.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="real Windows platform layout")

PROBE = Path(__file__).resolve().parent / "hud_layout_probe.py"
# Fixed work area for layout cases: tall enough that the cards fit (no scroll expected).
FIXED_AREA_HEIGHT = 600
# Work area short enough that the cards must scroll.
SCROLL_AREA_HEIGHT = 280
SEQUENCES = {
    # 3 -> 2 -> 1 -> 3 transitions while shown
    "transitions": "initial:,hide:antigravity,hide:codex,show:antigravity,show:codex",
    # the user's case: Antigravity hidden from the start, then hover-expanded from compact
    "two_sources_hover": "initial:antigravity,hover,leave",
    # the user's case as a runtime change: all shown, then Antigravity hidden
    "user_case": "initial:,hide:antigravity",
}
# 2 -> 3 -> 2 -> 3 -> 2 widths with the HUD parked against the right edge.
RIGHT_ANCHOR_SEQUENCE = "initial:antigravity,show:antigravity,hide:codex,show:codex,hide:claude"
TOLERANCE_PX = 4


def _probe(
    scale: str,
    sequence: str,
    mode: str,
    area_height: int | None = None,
    anchor: str | None = None,
) -> dict:
    env = dict(os.environ)
    env.pop("QT_SCALE_FACTOR", None)
    env.pop("NM_PROBE_AREA_HEIGHT", None)
    env.pop("NM_PROBE_ANCHOR", None)
    # The suite defaults to offscreen; the user's layout bug is on the real Windows platform.
    env["QT_QPA_PLATFORM"] = "windows"
    if area_height is not None:
        env["NM_PROBE_AREA_HEIGHT"] = str(area_height)
    if anchor is not None:
        env["NM_PROBE_ANCHOR"] = anchor
    completed = subprocess.run(
        [sys.executable, str(PROBE), scale, sequence, mode],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("scale", ["1", "1.25", "1.5"])
@pytest.mark.parametrize("mode", ["data", "nodata"])
@pytest.mark.parametrize("name", sorted(SEQUENCES))
def test_expanded_hud_fits_visible_sources_without_clipping(scale, mode, name):
    report = _probe(scale, SEQUENCES[name], mode, area_height=FIXED_AREA_HEIGHT)
    assert float(report["scale"]) == pytest.approx(float(scale))
    for result in report["results"]:
        label = f"{name}/{scale}/{mode}/{result['label']}"
        visible = result["visible"]
        assert visible, label
        for key in visible:
            card = result["cards"][key]
            assert card["title_in_viewport"], (label, key, card)
        # No empty column: the space right of the last card is only the window margin (+/- 4 px).
        assert result["right_gap"] <= result["right_margin"] + TOLERANCE_PX, (label, result)
        # Fixed work area holds the content: no scrollbar, and the window is inside the area.
        assert not result["vbar_visible"], (label, result["vbar_range"])
        assert result["inside_screen"], label


@pytest.mark.parametrize("scale", ["1", "1.25", "1.5"])
def test_right_anchored_hud_keeps_right_edge_across_width_changes(scale):
    """2 -> 3 -> 2 sources with the HUD on the right: the right border must stay put."""
    report = _probe(
        scale, RIGHT_ANCHOR_SEQUENCE, "data", area_height=FIXED_AREA_HEIGHT, anchor="right"
    )
    results = report["results"]
    counts = [len(result["visible"]) for result in results]
    assert counts == [2, 3, 2, 3, 2], counts
    right_edges = [result["frame_right"] for result in results]
    assert max(right_edges) - min(right_edges) <= 1, right_edges
    for result in results:
        label = f"anchor/{scale}/{result['label']}"
        assert result["right_gap"] <= result["right_margin"] + TOLERANCE_PX, (label, result)
        assert not result["vbar_visible"], (label, result["vbar_range"])
        assert result["inside_screen"], label


@pytest.mark.parametrize("scale", ["1", "1.25", "1.5"])
def test_scroll_offset_returns_to_top_when_a_source_is_hidden(scale):
    """Scrolled cards (short work area) + hiding a source: the offset must not stay mid-list."""
    report = _probe(
        scale,
        "initial:,scroll:bottom,hide:antigravity",
        "data",
        area_height=SCROLL_AREA_HEIGHT,
    )
    before, after = report["results"][1], report["results"][2]
    assert before["vbar_range"][1] > 0, "forced short area must make the cards scroll"
    assert before["vbar_range"][2] == before["vbar_range"][1], before["vbar_range"]
    assert after["vbar_range"][2] == 0, ("offset survived the re-layout", after["vbar_range"])
    for key in after["visible"]:
        assert after["cards"][key]["title_in_viewport"], (scale, key, after["cards"][key])
    assert after["inside_screen"]
