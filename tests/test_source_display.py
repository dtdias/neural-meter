"""Source display preference: visual only.

Hiding never revokes consent, stops reads or clears data.
"""

from __future__ import annotations

import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

import neuralmeter.web as web
from neuralmeter.ui.settings import (
    DISPLAYED_SOURCE_IDS,
    load_settings,
    parse_displayed_sources,
    update_settings,
)

# ---------- settings parsing and preservation ----------


def test_missing_or_invalid_display_preference_defaults_to_all_shown():
    assert parse_displayed_sources(None) == {"claude": True, "codex": True, "antigravity": True}
    assert parse_displayed_sources("oops") == {"claude": True, "codex": True, "antigravity": True}
    assert parse_displayed_sources({"claude": "no", "codex": 0}) == {
        "claude": True,
        "codex": True,
        "antigravity": True,
    }


def test_unknown_display_keys_are_dropped_and_booleans_kept():
    parsed = parse_displayed_sources({"codex": False, "gemini": False, "claude": True})
    assert parsed == {"claude": True, "codex": False, "antigravity": True}
    assert set(parsed) == set(DISPLAYED_SOURCE_IDS)


def test_display_update_preserves_other_settings(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"opacity": 70, "theme_pref": "light", "claude_cli_enabled": True}),
        encoding="utf-8",
    )
    update_settings(
        {"displayed_sources": {"claude": False, "codex": True, "antigravity": True}}, path
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["opacity"] == 70
    assert saved["theme_pref"] == "light"
    assert saved["claude_cli_enabled"] is True
    assert saved["displayed_sources"]["claude"] is False
    assert load_settings(path)["opacity"] == 70


# ---------- service: one source of truth ----------


def _count_readers(monkeypatch):
    calls = []

    def reader(name):
        def run(_cancel):
            calls.append(name)
            return None

        return run

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: (
                {source: reader(source) for source in web.SOURCES}
                | {"antigravity_cli_quota": reader("agy_quota")}
            )
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    return calls


def test_service_hides_without_touching_consent_or_readers(tmp_path, monkeypatch):
    _count_readers(monkeypatch)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("claude", True)
        before = service.get_snapshot()["sources"]["claude"]["consent"]
        generation_before = service.workers["claude"].current_generation()
        result = service.set_displayed_sources({"claude": False})
        assert result == {"claude": False, "codex": True, "antigravity": True}
        snapshot = service.get_snapshot()
        assert snapshot["displayed_sources"]["claude"] is False
        assert snapshot["sources"]["claude"]["consent"] is before is True
        assert load_settings(tmp_path / "settings.json")["claude_cli_enabled"] is True
        # Hiding reconfigures no worker: same generation, still enabled, no new reader run.
        assert service.workers["claude"].current_generation() == generation_before
        assert service.workers["claude"].enabled is True
    finally:
        service.close()


def test_service_persists_display_across_restart(tmp_path, monkeypatch):
    _count_readers(monkeypatch)
    service = web._SourceService(tmp_path)
    try:
        service.set_displayed_sources({"codex": False})
    finally:
        service.close()
    again = web._SourceService(tmp_path)
    try:
        assert again.get_snapshot()["displayed_sources"]["codex"] is False
    finally:
        again.close()


def test_default_snapshot_shows_all_sources(tmp_path, monkeypatch):
    _count_readers(monkeypatch)
    service = web._SourceService(tmp_path)
    try:
        assert service.get_snapshot()["displayed_sources"] == {
            "claude": True,
            "codex": True,
            "antigravity": True,
        }
    finally:
        service.close()


# ---------- endpoint: loopback + CSRF + validation ----------


def _post_preferences(dashboard, payload, *, csrf=None, cookie=None, bootstrap=None):
    if bootstrap is None:
        with urlopen(dashboard.url + "api/bootstrap") as response:
            bootstrap = json.loads(response.read())
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    headers = {
        "Content-Type": "application/json",
        "Cookie": cookie,
        "Origin": dashboard.url.rstrip("/"),
        "Sec-Fetch-Site": "same-origin",
        "X-NeuralMeter-CSRF": csrf if csrf is not None else bootstrap["csrf"],
    }
    request = Request(
        dashboard.url + "api/preferences",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    return urlopen(request)


@pytest.fixture
def dashboard_for_display(tmp_path, monkeypatch):
    _count_readers(monkeypatch)
    instance = web.LocalDashboard(port=0, data_dir=tmp_path)
    instance.start(open_browser=False)
    try:
        yield instance
    finally:
        instance.close()


def test_preferences_endpoint_persists_display_and_keeps_consent(dashboard_for_display):
    dashboard = dashboard_for_display
    dashboard.service.set_consent("codex", True)
    with _post_preferences(dashboard, {"displayed_sources": {"codex": False}}) as response:
        body = json.loads(response.read())
    assert body == {"displayed_sources": {"claude": True, "codex": False, "antigravity": True}}
    assert dashboard.service.get_snapshot()["sources"]["codex"]["consent"] is True
    assert (
        load_settings(dashboard.service.data_dir / "settings.json")["displayed_sources"]["codex"]
        is False
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"displayed_sources": {"gemini": False}},
        {"displayed_sources": {"claude": "no"}},
        {"displayed_sources": {}},
        {"displayed_sources": "all"},
        {"displayed_sources": {"claude": False}, "extra": True},
        {"source": "claude"},
    ],
)
def test_preferences_endpoint_rejects_invalid_payloads(dashboard_for_display, payload):
    with pytest.raises(HTTPError) as error:
        _post_preferences(dashboard_for_display, payload)
    assert error.value.code == 400


def test_preferences_endpoint_requires_csrf(dashboard_for_display):
    with urlopen(dashboard_for_display.url + "api/bootstrap") as response:
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    with pytest.raises(HTTPError) as error:
        _post_preferences(
            dashboard_for_display,
            {"displayed_sources": {"claude": False}},
            csrf="wrong",
            cookie=cookie,
            bootstrap={"csrf": "x"},
        )
    assert error.value.code == 403


def test_corrupt_settings_fail_closed_without_changing_file(dashboard_for_display):
    dashboard = dashboard_for_display
    path = dashboard.service.data_dir / "settings.json"
    original = b'{"foreign_setting":'
    path.write_bytes(original)
    with pytest.raises(HTTPError) as error:
        _post_preferences(dashboard, {"displayed_sources": {"claude": False}})
    assert error.value.code == 500
    assert path.read_bytes() == original


# ---------- HUD ----------


def test_hud_hides_cards_and_compact_groups_and_reshows(qapp):
    from neuralmeter.ui.hud import HudWindow

    hud = HudWindow()
    try:
        hud.set_displayed_sources({"codex": False})
        assert hud.provider_cards["codex"].isHidden()
        assert not hud.provider_cards["claude"].isHidden()
        assert hud._compact_groups["codex"].isHidden()
        assert hud._expanded_columns == 2
        hud.set_displayed_sources({"codex": True})
        assert not hud.provider_cards["codex"].isHidden()
        assert hud._expanded_columns == 3
    finally:
        hud.close()


def test_hud_all_hidden_shows_empty_state_with_action(qapp):
    from neuralmeter.ui.hud import HudWindow

    hud = HudWindow()
    emitted = []
    hud.request_quota_visibility.connect(lambda: emitted.append(True))
    try:
        hud.set_displayed_sources({"claude": False, "codex": False, "antigravity": False})
        assert hud.empty_source_label.isVisibleTo(hud)
        assert hud.empty_source_action.isVisibleTo(hud)
        assert hud.empty_source_compact_action is not None
        hud.empty_source_action.click()
        assert emitted == [True]
        assert not hud._expanded_cards_scroll.isVisibleTo(hud)
    finally:
        hud.close()


# ---------- Connections dialog ----------


def test_connections_display_toggle_is_separate_from_consent(qapp):
    from neuralmeter.ui.connections_dialog import ConnectionsDialog

    consent_calls = []
    display_calls = []
    dialog = ConnectionsDialog(
        {"claude": False},
        lambda source, enabled: consent_calls.append((source, enabled)),
        on_display_toggle=lambda provider, value: display_calls.append((provider, value)),
        displayed={"claude": True, "codex": True, "antigravity": True},
    )
    try:
        box = dialog._display_boxes["claude"]
        assert box.isChecked() is True
        box.setChecked(False)
        assert display_calls == [("claude", False)]
        assert consent_calls == []
        dialog.set_displayed("codex", False)
        assert dialog._display_boxes["codex"].isChecked() is False
        assert display_calls == [("claude", False)]  # mirroring never echoes back
    finally:
        dialog.close()


# ---------- quota dialog section ----------


def test_quota_dialog_exposes_display_selection_separately(qapp):
    from neuralmeter.ui.quota_visibility_dialog import QuotaVisibilityDialog

    dialog = QuotaVisibilityDialog(None, None, displayed={"claude": False})
    try:
        assert dialog.displayed_selection() == {"claude": False, "codex": True, "antigravity": True}
        assert "claude_cli_5h" in dialog.selection()
        assert "claude" not in dialog.selection()
    finally:
        dialog.close()
