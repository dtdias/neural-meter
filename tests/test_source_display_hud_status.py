"""HUD header summary counts only displayed sources (hidden ones are not summarized)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from neuralmeter.ui.hud import HudWindow

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
CONNECTED = {"status": "available", "auth_status": "authenticated"}


def _connect(hud: HudWindow, claude: bool, codex: bool, antigravity: bool) -> None:
    if claude:
        hud.set_cli_status(dict(CONNECTED))
    if codex:
        hud.set_codex_status({"status": "available", "windows": []})
    if antigravity:
        hud.set_antigravity_status({"status": "available", "buckets": []})


@pytest.fixture
def wide_hud(qapp, monkeypatch):
    from neuralmeter.ui import hud as hud_module

    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 1920, 1080)])
    hud = HudWindow(clock=lambda: NOW)
    yield hud
    hud.close()


def test_wide_summary_counts_all_when_nothing_hidden(wide_hud):
    _connect(wide_hud, claude=True, codex=True, antigravity=False)
    wide_hud.set_displayed_sources({"claude": True, "codex": True, "antigravity": True})
    assert wide_hud.status_label.text() == "2 de 3 IAs exibidas conectadas"


def test_hidden_source_excluded_from_total_and_count(wide_hud):
    _connect(wide_hud, claude=True, codex=True, antigravity=False)
    # Codex connected but hidden: total 2 (claude, antigravity), connected 1 (claude).
    wide_hud.set_displayed_sources({"claude": True, "codex": False, "antigravity": True})
    assert wide_hud.status_label.text() == "1 de 2 IAs exibidas conectadas"
    assert "1 de 2" in wide_hud.status_label.toolTip()


def test_hidden_connected_source_does_not_inflate_count(wide_hud):
    _connect(wide_hud, claude=False, codex=True, antigravity=True)
    wide_hud.set_displayed_sources({"claude": True, "codex": False, "antigravity": True})
    # Only antigravity counts as displayed and connected; claude displayed but not connected.
    assert wide_hud.status_label.text() == "1 de 2 IAs exibidas conectadas"


def test_all_hidden_summary_is_empty_state_text(wide_hud):
    _connect(wide_hud, claude=True, codex=True, antigravity=True)
    wide_hud.set_displayed_sources({"claude": False, "codex": False, "antigravity": False})
    assert wide_hud.status_label.text() == "Nenhuma IA exibida"


def test_narrow_header_uses_relative_compact_count(qapp, monkeypatch):
    from neuralmeter.ui import hud as hud_module

    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 400, 320)])
    hud = HudWindow(clock=lambda: NOW)
    try:
        _connect(hud, claude=True, codex=True, antigravity=True)
        hud.set_displayed_sources({"claude": True, "codex": False, "antigravity": True})
        hud.show()
        qapp.processEvents()
        assert hud._narrow_header_active is True
        assert hud.status_label.text() == "2/2"
        assert hud.status_label.toolTip() == "2 de 2 IAs exibidas conectadas"
    finally:
        hud.close()


def test_showing_source_again_restores_full_count(wide_hud):
    _connect(wide_hud, claude=True, codex=True, antigravity=False)
    wide_hud.set_displayed_sources({"claude": True, "codex": False, "antigravity": True})
    wide_hud.set_displayed_sources({"claude": True, "codex": True, "antigravity": True})
    assert wide_hud.status_label.text() == "2 de 3 IAs exibidas conectadas"
