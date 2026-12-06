import math
from datetime import UTC, datetime, timedelta

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QGuiApplication, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QProgressBar, QPushButton, QScrollArea

from neuralmeter.ui.hud import HudWindow, UpdateBridge


def test_flags(qapp):
    hud = HudWindow()
    f = hud.windowFlags()
    assert f & Qt.WindowType.FramelessWindowHint
    assert f & Qt.WindowType.WindowStaysOnTopHint
    assert f & Qt.WindowType.Tool


def test_claude_cli_source_is_displayed_and_disconnect_clears_status(qapp):
    hud = HudWindow()
    hud.set_quota_visibility({key: key == "claude_cli_5h" for key in hud._quota_visibility})
    bridge = UpdateBridge()
    bridge.updated.connect(hud.on_update)
    bridge.updated.emit(
        "cli",
        {
            "status": "available",
            "five_hour": {"percent": 62, "reset_at": datetime.now(UTC) + timedelta(hours=1)},
        },
    )
    assert hud._quota_rows["claude"][0].value.text() == "62% usado"
    bridge.updated.emit("cli", {"status": "disconnected"})
    assert "desconectado" in hud.cli_status.text().lower()
    assert not hasattr(hud, "rows")


def test_codex_cli_quota_uses_visible_codex_source(qapp):
    hud = HudWindow()
    hud.set_quota_visibility({key: key == "codex_cli_primary" for key in hud._quota_visibility})
    hud.on_update(
        "codex",
        {
            "status": "available",
            "windows": [
                {
                    "scope": "primary",
                    "percent": 38,
                    "reset_at": datetime.now(UTC) + timedelta(hours=1),
                }
            ],
        },
    )
    assert hud.codex_status.text() == "Conectado"
    assert hud._quota_rows["codex"][0].value.text() == "38% usado"
    assert len(hud._quota_rows["codex"]) == 2
    assert not hasattr(hud, "rows")


def test_fresh_explicit_zero_without_reset_renders_in_both_hud_modes(qapp):
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility(
        {
            **{key: False for key in hud._quota_visibility},
            "claude_cli_5h": True,
            "codex_cli_primary": True,
            "antigravity": True,
            "antigravity_zero_5h": True,
        }
    )
    hud.set_cli_status(
        {
            "status": "available",
            "observed_at": now,
            "five_hour": {
                "percent": 0,
                "reset_at": None,
                "reset_state": "absent",
            },
        }
    )
    hud.set_codex_status(
        {
            "status": "available",
            "observed_at": now,
            "windows": [
                {
                    "scope": "primary",
                    "limit_id": "codex",
                    "percent": 0,
                    "reset_at": None,
                    "reset_state": "absent",
                }
            ],
        }
    )
    hud.set_antigravity_status(
        {
            "status": "available",
            "observed_at": now,
            "buckets": [
                {
                    "bucket_id": "zero",
                    "model": "gemini-2.5-pro",
                    "window": "5h",
                    "used_percent": 0,
                    "reset_at": None,
                    "reset_state": "absent",
                }
            ],
        }
    )

    hud.show()
    qapp.processEvents()
    for source in ("claude", "codex", "antigravity"):
        row = hud._quota_rows[source][0]
        assert row.value.text() == "0% usado"
        assert row.progress.isVisible()
        assert row.progress.value() == 0
        assert row.reset.text() == "Reset desconhecido"

    hud.set_compact(True)
    qapp.processEvents()
    for source in ("claude", "codex", "antigravity"):
        row = hud.compact_meters[source][0]
        assert row.value.text() == "0%"
        assert row.progress.isVisible()
        assert row.progress.value() == 0
        assert row.reset.text() == "Reset desconhecido"
    hud.close()


@pytest.mark.parametrize(
    ("reset_state", "observed_at", "expected"),
    [
        ("invalid", datetime(2026, 12, 5, 12, tzinfo=UTC), "Indisponível"),
        ("absent", datetime(2026, 12, 5, 11, 57, 59, tzinfo=UTC), "Indisponível"),
        ("absent", datetime(2026, 12, 5, 12, 0, 1, tzinfo=UTC), "Indisponível"),
    ],
)
def test_zero_without_reset_requires_fresh_explicit_absence(
    qapp, reset_state, observed_at, expected
):
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility({key: key == "claude_cli_5h" for key in hud._quota_visibility})
    hud.set_cli_status(
        {
            "status": "available",
            "observed_at": observed_at,
            "five_hour": {
                "percent": 0,
                "reset_at": None,
                "reset_state": reset_state,
            },
        }
    )

    assert hud._quota_rows["claude"][0].value.text() == expected


def test_antigravity_history_status_never_leaks_into_primary_card_or_tooltip(qapp):
    hud = HudWindow()
    before = hud.antigravity_status.text()
    hud.on_update(
        "antigravity_cli",
        {
            "status": "quota_unsupported",
            "version": "1.5.9",
            "history_status": "not_connected",
            "consent": False,
        },
    )
    assert hud.antigravity_status.text() == before
    assert all(token not in hud.antigravity_status.text() for token in ("CLI", "IDE", "versão"))
    assert all(token not in hud.antigravity_status.toolTip() for token in ("CLI", "IDE", "versão"))
    assert hud._payloads["antigravity_cli"]["version"] == "1.5.9"
    assert hud._payloads["antigravity"]["status"] == "not_connected"


def test_antigravity_cli_discovery_failure_is_not_reported_as_absent(qapp):
    hud = HudWindow()
    before = hud.antigravity_status.text()
    hud.on_update("antigravity_cli", {"status": "discovery_unavailable"})
    assert hud.antigravity_status.text() == before
    assert "descoberta" not in hud.antigravity_status.toolTip().lower()


def test_hidden_quota_selection_keeps_source_connection_state_visible(qapp):
    hud = HudWindow()
    hud.set_quota_visibility({key: False for key in hud._quota_visibility})
    hud.set_cli_status(
        {
            "status": "available",
            "auth_status": "authenticated",
            "five_hour": {"percent": 25, "reset_at": datetime.now(UTC) + timedelta(hours=1)},
        }
    )
    assert "conectado" in hud.cli_status.text().lower()
    assert "25%" not in hud.cli_status.text()
    assert not hud.cli_status.isHidden()
    assert not hud.codex_status.isHidden()
    assert not hud.antigravity_status.isHidden()
    assert hud.empty_quota_label.text() == "Nenhuma quota selecionada"
    assert not hud.empty_quota_label.isHidden()
    assert hud.empty_quota_action.text() == "Escolher quotas"
    assert not hud.empty_quota_action.isHidden()
    assert not hud.manage_button.isHidden()
    assert hud.height() >= hud.expanded_page.minimumSizeHint().height()
    requests = []
    hud.request_quota_visibility.connect(lambda: requests.append(True))
    hud.empty_quota_action.click()
    assert requests == [True]
    assert all(value is False for value in hud._quota_visibility.values())
    assert hud._payloads["claude"]["status"] == "available"
    hud.set_compact(True)
    assert hud.empty_quota_compact_action.text() == "Mostrar quotas"
    assert not hud.empty_quota_compact_action.isHidden()
    assert hud.height() >= hud.compact_page.minimumSizeHint().height()


def test_cli_expired_window_percent_is_not_shown_as_current(qapp):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility({key: key == "claude_cli_5h" for key in hud._quota_visibility})
    hud.set_cli_status(
        {
            "status": "available",
            "five_hour": {"percent": 81, "reset_at": now - timedelta(seconds=1)},
        }
    )
    assert "reset vencido" in hud.cli_status.toolTip().lower()
    assert "81%" not in hud._quota_rows["claude"][0].value.text()


def test_codex_snapshot_ttl_clears_old_percent(qapp):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility({key: key == "codex_cli_primary" for key in hud._quota_visibility})
    hud.set_codex_status(
        {
            "status": "available",
            "observed_at": now - timedelta(seconds=121),
            "windows": [{"scope": "primary", "percent": 46, "reset_at": None}],
        }
    )
    hud.tick()
    assert "46%" not in hud.codex_status.toolTip()
    assert "Indisponível" in hud._quota_rows["codex"][0].value.text()


def test_antigravity_dynamic_bucket_selection_filters_without_zeroes(qapp):
    hud = HudWindow()
    hud.set_quota_visibility(
        {**{key: False for key in hud._quota_visibility}, "antigravity_flash_weekly": True}
    )
    hud.set_antigravity_status(
        {
            "status": "available",
            "buckets": [
                {
                    "bucket_id": "flash",
                    "model": "Gemini Flash",
                    "window": "weekly",
                    "used_percent": 25,
                    "reset_at": datetime.now(UTC) + timedelta(days=7),
                },
                {
                    "bucket_id": "pro",
                    "model": "Gemini Pro",
                    "window": "weekly",
                    "used_percent": None,
                    "reset_at": None,
                },
            ],
        }
    )
    assert "Gemini Flash" in hud._quota_rows["antigravity"][0].title.text()
    assert hud._quota_rows["antigravity"][0].value.text() == "25% usado"
    assert "identidade de conta não exposta" in hud.antigravity_status.toolTip().lower()
    assert all("Gemini Pro" not in row.title.text() for row in hud._quota_rows["antigravity"])
    assert not hasattr(hud, "rows")


def test_cli_reset_expiry_invalidates_only_affected_bucket_on_tick(qapp):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility(
        {
            **{key: False for key in hud._quota_visibility},
            "codex_cli_primary": True,
            "codex_cli_secondary": True,
        }
    )
    hud.set_codex_status(
        {
            "status": "available",
            "observed_at": now,
            "windows": [
                {"limit_id": "codex", "scope": "primary", "percent": 51, "reset_at": now},
                {
                    "limit_id": "codex",
                    "scope": "secondary",
                    "percent": 75,
                    "reset_at": now + timedelta(hours=1),
                },
            ],
        }
    )
    hud.tick()
    assert "51%" not in hud.codex_status.toolTip()
    assert "75%" in hud.codex_status.toolTip()


def test_antigravity_reset_expiry_drops_only_expired_bucket_percent(qapp):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_quota_visibility({"antigravity": True})
    hud.set_antigravity_status(
        {
            "status": "available",
            "observed_at": now,
            "buckets": [
                {"bucket_id": "flash", "window": "5h", "used_percent": 20, "reset_at": now},
                {
                    "bucket_id": "pro",
                    "window": "weekly",
                    "used_percent": 70,
                    "reset_at": now + timedelta(hours=1),
                },
            ],
        }
    )
    hud.tick()
    assert "20%" not in hud._quota_rows["antigravity"][0].value.text()
    assert "70%" in hud._quota_rows["antigravity"][1].value.text()


def test_cached_codex_snapshot_reapplies_new_visibility_without_refreshing_age(qapp):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    observed = now - timedelta(seconds=25)
    payload = {
        "status": "available",
        "observed_at": observed,
        "windows": [
            {
                "limit_id": "codex",
                "scope": "primary",
                "percent": 15,
                "reset_at": now + timedelta(hours=5),
                "window_minutes": 300,
            },
            {
                "limit_id": "codex",
                "scope": "secondary",
                "percent": 63,
                "reset_at": now + timedelta(days=7),
                "window_minutes": 10080,
            },
        ],
    }
    hud.set_codex_status(payload)
    hud.set_quota_visibility(
        {
            **{key: False for key in hud._quota_visibility},
            "codex_cli_secondary": True,
        }
    )
    assert "15" not in hud.codex_status.toolTip()
    assert "63" in hud.codex_status.toolTip()
    assert hud.compact_meters["codex"][0].title.text() == "7d"
    assert hud._codex_observed_at == observed
    hud.set_quota_visibility({key: False for key in hud._quota_visibility})
    assert "63" not in hud.codex_status.toolTip()


def test_cached_codex_weekly_only_filter_survives_settings_reload(qapp, tmp_path):
    from neuralmeter.ui.settings import load_settings, parse_quota_visibility, save_settings

    path = tmp_path / "settings.json"
    saved = {
        **HudWindow()._quota_visibility,
        "codex_cli_primary": False,
        "codex_cli_secondary": True,
    }
    save_settings({"quota_visibility": saved}, path)
    loaded = parse_quota_visibility(load_settings(path)["quota_visibility"])
    hud = HudWindow()
    hud.set_codex_status(
        {
            "status": "available",
            "windows": [
                {
                    "scope": "primary",
                    "percent": 31,
                    "reset_at": datetime.now(UTC) + timedelta(hours=5),
                    "window_minutes": 300,
                },
                {
                    "scope": "secondary",
                    "percent": 77,
                    "reset_at": datetime.now(UTC) + timedelta(days=7),
                    "window_minutes": 10080,
                },
            ],
        }
    )
    hud.set_quota_visibility(loaded)
    assert "31" not in hud.codex_status.toolTip()
    assert "77" in hud.codex_status.toolTip()


def test_default_expanded_size(qapp):
    hud = HudWindow()
    assert hud.width() >= 720
    assert hud.height() >= hud.expanded_page.sizeHint().height()
    assert hud.stack.currentWidget() is hud.expanded_page


def test_compact_initial(qapp):
    hud = HudWindow(compact=True)
    assert hud.width() >= 460
    assert hud.height() >= hud.compact_page.sizeHint().height()
    assert hud.stack.currentWidget() is hud.compact_page


def test_set_compact_callback_once(qapp):
    calls = []
    hud = HudWindow(on_compact_changed=calls.append)
    hud.set_compact(True)
    hud.set_compact(True)
    assert calls == [True]
    assert hud.stack.currentWidget() is hud.compact_page


def test_double_click_toggles(qapp):
    calls = []
    hud = HudWindow(on_compact_changed=calls.append)
    QTest.mouseDClick(hud, Qt.MouseButton.LeftButton)
    assert hud.compact is True
    QTest.mouseDClick(hud, Qt.MouseButton.LeftButton)
    assert hud.compact is False
    assert calls == [True, False]


def test_hover_expands_then_returns(qapp):
    calls = []
    hud = HudWindow(compact=True, on_compact_changed=calls.append)
    qapp.sendEvent(hud, QEvent(QEvent.Type.Enter))
    assert hud.stack.currentWidget() is hud.expanded_page
    qapp.sendEvent(hud, QEvent(QEvent.Type.Leave))
    assert hud._leave_timer.isActive()
    hud._leave_timer.timeout.emit()
    assert hud.stack.currentWidget() is hud.compact_page
    assert hud.compact is True
    assert calls == []


def test_hover_ignored_while_dragging(qapp):
    hud = HudWindow(compact=True)
    hud._drag_offset = QPoint(1, 1)
    qapp.sendEvent(hud, QEvent(QEvent.Type.Enter))
    assert hud.stack.currentWidget() is hud.compact_page


def test_both_modes_render_two_window_meters_per_provider(qapp, monkeypatch):
    from neuralmeter.ui import hud as hud_module

    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 800, 600)])
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    hud = HudWindow(clock=lambda: now)
    hud.set_cli_status(
        {
            "status": "available",
            "five_hour": {"percent": 0, "reset_at": now + timedelta(hours=5)},
            "seven_day": {"percent": 33, "reset_at": now + timedelta(days=7)},
        }
    )
    hud.set_codex_status(
        {
            "status": "available",
            "windows": [
                {
                    "scope": "primary",
                    "percent": 6,
                    "window_minutes": 300,
                    "reset_at": now + timedelta(minutes=300),
                },
                {
                    "scope": "secondary",
                    "percent": 7,
                    "window_minutes": 10080,
                    "reset_at": now + timedelta(minutes=10080),
                },
            ],
        }
    )
    hud.set_antigravity_status(
        {
            "status": "available",
            "buckets": [
                {
                    "bucket_id": "flash",
                    "model": "Gemini Flash",
                    "window": "weekly",
                    "window_minutes": 10080,
                    "used_percent": 18,
                    "reset_at": now + timedelta(days=7),
                }
            ],
        }
    )
    hud.show()
    qapp.processEvents()

    for compact in (False, True):
        hud.set_compact(compact)
        hud._hover_expanded = False
        hud._apply_mode()
        qapp.processEvents()
        if compact:
            for source in ("claude", "codex", "antigravity"):
                rows = hud.compact_meters[source]
                assert len(rows) == 2
                assert all(not row.isHidden() for row in rows)
            assert [row.title.text() for row in hud.compact_meters["claude"]] == ["5h", "7d"]
            assert [row.value.text() for row in hud.compact_meters["claude"]] == ["0%", "33%"]
            assert [row.title.text() for row in hud.compact_meters["codex"]] == ["5h", "7d"]
            assert [row.value.text() for row in hud.compact_meters["codex"]] == ["6%", "7%"]
            assert "7d" in hud.compact_meters["antigravity"][0].title.text().lower()
            assert hud.compact_meters["antigravity"][0].value.text() == "18%"
            assert "janela?" in hud.compact_meters["antigravity"][1].title.text().lower()
            assert not hud.compact_meters["antigravity"][1].track.isHidden()
            assert hud.compact_meters["antigravity"][1].progress.isHidden()
        else:
            assert hud.isVisible()
            assert len(hud._quota_rows["claude"]) == 2
            assert len(hud._quota_rows["codex"]) == 2
            assert len(hud._quota_rows["antigravity"]) == 2
    hud.close()


def test_unknown_compact_windows_use_neutral_track_not_zero(qapp):
    hud = HudWindow()
    hud.set_cli_status({"status": "unknown"})
    hud.set_codex_status({"status": "unknown", "windows": []})
    hud.set_antigravity_status({"status": "quota_unavailable", "buckets": []})
    hud.set_compact(True)
    for rows in hud.compact_meters.values():
        assert len(rows) == 2
        for row in rows:
            assert not row.track.isHidden()
            assert row.progress.isHidden()
            assert row.value.text() == "Indisponível"
            assert "0%" not in row.value.text()


def _qtext_height(label: QLabel) -> int:
    document = QTextDocument()
    document.setDocumentMargin(0)
    document.setDefaultFont(label.font())
    document.setPlainText(label.text())
    document.setTextWidth(max(1, label.contentsRect().width()))
    return math.ceil(document.size().height())


def _widget_visible_rect(widget):
    full = widget.rect()
    full.moveTopLeft(widget.mapToGlobal(QPoint(0, 0)))
    visible = full
    ancestors = []
    parent = widget.parentWidget()
    while parent is not None:
        parent_rect = parent.rect()
        parent_rect.moveTopLeft(parent.mapToGlobal(QPoint(0, 0)))
        visible = visible.intersected(parent_rect)
        if isinstance(parent, QScrollArea):
            viewport_rect = parent.viewport().rect()
            viewport_rect.moveTopLeft(parent.viewport().mapToGlobal(QPoint(0, 0)))
            visible = visible.intersected(viewport_rect)
            ancestors.append(parent)
        parent = parent.parentWidget()
    return full, visible, ancestors


def _ensure_scroll_ancestors_visible(widget, scrolls, qapp):
    for scroll in scrolls:
        scroll.ensureWidgetVisible(widget, 2, 2)
        qapp.processEvents()


def test_long_provider_statuses_fit_content_and_small_viewport(qapp, monkeypatch):
    from neuralmeter.ui import hud as hud_module

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 420, 250)])
    hud = HudWindow(clock=lambda: now)
    hud.set_cli_status(
        {
            "status": "available",
            "auth_status": "authenticated",
            "five_hour": {"percent": 0, "reset_at": now + timedelta(hours=5)},
            "seven_day": {"percent": 33, "reset_at": now + timedelta(days=7)},
            "history": {
                "consent": True,
                "status": "partial",
                "coverage_partial": True,
                "totals": {"input_tokens": 123456, "output_tokens": 654321},
            },
        }
    )
    hud.set_codex_status(
        {
            "status": "available",
            "coverage_partial": True,
            "windows": [
                {
                    "scope": "primary",
                    "limit_name": "Long model window with details",
                    "percent": 6,
                    "window_minutes": 300,
                    "reset_at": now + timedelta(minutes=300),
                },
                {
                    "scope": "secondary",
                    "limit_name": "Long weekly model window with details",
                    "percent": 7,
                    "window_minutes": 10080,
                    "reset_at": now + timedelta(minutes=10080),
                },
            ],
        }
    )
    hud.set_antigravity_status(
        {
            "status": "available",
            "identity_known": False,
            "buckets": [
                {
                    "bucket_id": "flash",
                    "model": "Gemini Flash with long diagnostic detail",
                    "window": "weekly",
                    "window_minutes": 10080,
                    "used_percent": 18,
                    "reset_at": now + timedelta(days=7),
                }
            ],
        }
    )
    hud.set_compact(False)
    hud.show()
    qapp.processEvents()

    assert hud.isVisible()
    assert hud.width() <= 420
    assert hud.height() <= 250
    assert hud.status_label.text() == "3/3"
    assert hud.dashboard_button.text() == "Dashboard"
    assert hud.manage_button.text() == "Conexões"
    for label in (hud.cli_status, hud.codex_status, hud.antigravity_status):
        hud._expanded_cards_scroll.ensureWidgetVisible(label, 2, 2)
        qapp.processEvents()
    assert all(
        "transparent" in scroll.viewport().styleSheet() for scroll in hud._quota_scrolls.values()
    )
    for label in (hud.cli_status, hud.codex_status, hud.antigravity_status):
        assert label.isVisible()
        assert label.height() >= _qtext_height(label)
    assert "reset" in hud.cli_status.toolTip().lower()
    assert "300m" in hud.codex_status.toolTip()
    assert "7d" in hud._quota_rows["antigravity"][0].title.text().lower()
    assert all(word not in hud.antigravity_status.text() for word in ("CLI", "IDE"))

    hud.set_compact(True)
    qapp.processEvents()
    assert hud.isVisible()
    assert hud.width() <= 420
    assert hud.height() <= 250
    assert hud.dashboard_compact_button.text() == "Dashboard"
    assert hud.manage_compact_button.text() == "Conexões"
    assert all(len(rows) == 2 for rows in hud.compact_meters.values())
    hud.close()


def test_expanded_cards_reflow_and_scroll_without_clipping(qapp, monkeypatch):
    from neuralmeter.ui import hud as hud_module

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 420, 250)])
    hud = HudWindow(clock=lambda: now)
    hud.set_cli_status(
        {
            "status": "available",
            "five_hour": {"percent": 0, "reset_at": now + timedelta(hours=5)},
            "seven_day": {"percent": 33, "reset_at": now + timedelta(days=7)},
        }
    )
    hud.set_codex_status(
        {
            "status": "partial",
            "coverage_partial": True,
            "windows": [
                {
                    "scope": "primary",
                    "percent": 6,
                    "window_minutes": 300,
                    "reset_at": now + timedelta(minutes=300),
                },
                {
                    "scope": "secondary",
                    "percent": 7,
                    "window_minutes": 10080,
                    "reset_at": now + timedelta(minutes=10080),
                },
            ],
        }
    )
    hud.set_antigravity_status({"status": "quota_unavailable", "buckets": []})
    hud.set_quota_visibility({key: True for key in hud._quota_visibility})
    hud.set_compact(False)
    hud.show()
    qapp.processEvents()

    assert hud.width() <= 420
    assert hud.height() <= 250
    assert hud._expanded_columns == 1
    assert hud._expanded_cards_scroll.horizontalScrollBar().maximum() == 0
    assert all(
        scroll.horizontalScrollBar().maximum() == 0 for scroll in hud._quota_scrolls.values()
    )
    assert hud._expanded_cards_scroll.verticalScrollBar().maximum() > 0
    assert hud._quota_rows["claude"][0].value.text() == "0% usado"
    assert hud._quota_rows["antigravity"][0].value.text() == "Indisponível"

    widgets = hud.expanded_page.findChildren(QLabel) + hud.expanded_page.findChildren(QPushButton)
    widgets += hud.expanded_page.findChildren(QProgressBar)
    for widget in widgets:
        if widget.isHidden() or (isinstance(widget, QLabel) and not widget.text().strip()):
            continue
        _, _, scrolls = _widget_visible_rect(widget)
        _ensure_scroll_ancestors_visible(widget, scrolls, qapp)
        full, visible, _ = _widget_visible_rect(widget)
        text = widget.text() if isinstance(widget, QLabel) else ""
        assert visible == full, (widget.objectName(), text)

    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, 800, 600)])
    hud._apply_mode()
    qapp.processEvents()
    assert hud._expanded_columns == 3, (
        hud._expanded_columns,
        hud._minimum_expanded_card_width(),
        hud.width(),
        hud.stack.width(),
        hud.expanded_page.width(),
    )
    assert hud.width() <= 800
    assert hud.height() <= 600
    assert hud._expanded_cards_scroll.horizontalScrollBar().maximum() == 0
    hud.close()


def test_apply_saved_position_none_inside_screen(qapp):
    hud = HudWindow()
    hud.apply_saved_position(None)
    g = QGuiApplication.screens()[0].availableGeometry()
    assert g.contains(hud.x(), hud.y())
    assert hud.x() + hud.width() <= g.x() + g.width()


def test_set_opacity_clamps_and_signals(qapp):
    hud = HudWindow()
    seen = []
    hud.opacity_changed.connect(seen.append)
    hud.set_opacity(50)
    assert abs(hud.windowOpacity() - 0.5) < 0.02
    hud.set_opacity(50)
    assert seen == [50]
    hud.set_opacity(10)
    assert abs(hud.windowOpacity() - 0.2) < 0.02
    assert seen == [50, 20]


def test_initial_opacity_and_click_through(qapp):
    hud = HudWindow(opacity=40, click_through=True)
    assert abs(hud.windowOpacity() - 0.4) < 0.02
    assert hud.windowFlags() & Qt.WindowType.WindowTransparentForInput


def test_set_click_through_flags_pos_signal(qapp):
    hud = HudWindow()
    hud.show()
    hud.move(123, 77)
    pos = hud.pos()
    seen = []
    hud.click_through_changed.connect(seen.append)
    hud.set_click_through(True)
    keep = (
        Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
    )
    assert hud.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert hud.windowFlags() & keep == keep
    assert hud.pos() == pos
    hud.set_click_through(True)
    hud.set_click_through(False)
    assert not hud.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert hud.pos() == pos
    assert seen == [True, False]
    hud.close()


def test_click_through_cancels_hover(qapp):
    hud = HudWindow(compact=True)
    hud.enterEvent(None)
    assert not hud.effective_compact
    hud.set_click_through(True)
    assert hud.effective_compact


def test_toggle_visible(qapp):
    hud = HudWindow()
    hud.show()
    hud.toggle_visible()
    assert not hud.isVisible()
    hud.toggle_visible()
    assert hud.isVisible()
    hud.close()


@pytest.mark.parametrize(
    "saved_position",
    [
        "not-a-coordinate-pair",
        {"x": 10, "y": 20},
        [10],
        [10, 20, 30],
        [float("inf"), 20],
        [2**31, 20],
    ],
)
def test_invalid_saved_position_uses_visual_fallback(qapp, monkeypatch, saved_position):
    from neuralmeter.ui import hud as hud_module
    from neuralmeter.ui.snap import clamp_to_screens

    areas = [(0, 0, 1280, 720)]
    monkeypatch.setattr(hud_module, "_areas", lambda: areas)
    hud = HudWindow()
    expected = clamp_to_screens(None, (hud.width(), hud.height()), areas)

    hud.apply_saved_position(saved_position)

    assert (hud.x(), hud.y()) == expected
    hud.close()
