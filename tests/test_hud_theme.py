"""HUD theme contract: quota levels, ring gauge state, sparkline gaps, consent-gated trend."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from neuralmeter.ui import hud_theme
from neuralmeter.ui.hud import HudWindow
from neuralmeter.ui.hud_theme import TOKENS, RingGauge, Sparkline, icon, level, level_color

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_quota_levels_map_to_tokens_and_unknown_never_green():
    assert level(10) == "ok" and level_color(10) == TOKENS["ok"]
    assert level(70) == "alerta" and level_color(89.9) == TOKENS["alerta"]
    assert level(90) == "critico" and level_color(100) == TOKENS["critico"]
    assert level(None) == "unknown" and level_color(None) == TOKENS["unknown"]
    assert level(True) == "unknown"
    assert level(float("nan")) == "unknown"


def test_ring_gauge_clamps_and_marks_unknown(qapp):
    ring = RingGauge(44)
    ring.setValue(150)
    assert ring.value() == 100 and ring.known()
    ring.setValue(None)
    assert ring.value() == 0 and not ring.known()
    ring.setValue(12.4)
    assert ring.value() == 12


def test_sparkline_keeps_gaps_and_ignores_invalid_values(qapp):
    spark = Sparkline()
    spark.setValues([100, None, -5, True, 300, 7])
    assert spark.values() == [100, None, None, None, 300, 7]


def test_icons_are_local_recoloured_svg_assets(qapp):
    for name in ("gauge", "claude", "codex", "antigravity", "history"):
        assert not icon(name, "#123456", 18).isNull(), name
    assert icon("missing-asset").isNull()
    assert icon("../etc/passwd").isNull()
    # Assets keep #ffffff as the recolour placeholder; runtime replaces it with the theme colour.
    svgs = list(hud_theme.ICON_DIR.glob("*.svg"))
    assert len(svgs) == 5
    assert all("#ffffff" in path.read_text(encoding="utf-8") for path in svgs)
    assert all("<script" not in path.read_text(encoding="utf-8") for path in svgs)


def _history(consent: bool, values):
    return {
        "status": "available",
        "consent": consent,
        "totals": {"input_tokens": 1, "output_tokens": 1},
        "coverage_partial": False,
        "daily_tokens": values,
    }


def test_sparkline_visible_only_with_consent_and_evidence(qapp):
    hud = HudWindow(clock=lambda: NOW)
    hud.set_cli_status(
        {"status": "available", "history": _history(True, [1, None, 5, 9, None, 2, 3])}
    )
    assert not hud._sparklines["claude"].isHidden()
    assert hud._sparklines["claude"].values()[:3] == [1, None, 5]
    hud.set_cli_status({"status": "available", "history": _history(False, [1, 2, 3])})
    assert hud._sparklines["claude"].isHidden()
    hud.set_codex_status({"status": "available", "history": _history(True, [None] * 7)})
    assert hud._sparklines["codex"].isHidden()
    hud.close()


def test_expanded_card_floor_keeps_rings_and_reset_text_readable(qapp):
    from neuralmeter.ui.hud import CARD_MIN_WIDTH

    hud = HudWindow(clock=lambda: NOW)
    assert hud._minimum_expanded_card_width() >= CARD_MIN_WIDTH
    hud.set_cli_status(
        {
            "status": "available",
            "five_hour": {"percent": 62, "reset_at": NOW + timedelta(hours=2)},
            "observed_at": NOW,
        }
    )
    row = hud._quota_rows["claude"][0]
    assert row.progress.value() == 62
    assert not row.progress.isHidden()
    hud.close()


def test_single_known_day_is_not_a_trend_and_hides_sparkline(qapp):
    from neuralmeter.ui.hud_theme import has_history_trend

    assert not has_history_trend([None, 5, None, None, None, None, None])
    assert has_history_trend([None, 5, None, 7, None, None, None])
    hud = HudWindow(clock=lambda: NOW)
    hud.set_codex_status(
        {"status": "available", "history": _history(True, [None, 4, None, None, None, None, None])}
    )
    assert hud._sparklines["codex"].isHidden()
    hud.close()
