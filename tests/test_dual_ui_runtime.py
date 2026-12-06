from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest

from neuralmeter import web
from neuralmeter.ui.app import _hud_payloads_from_snapshot, run_app
from neuralmeter.ui.connections_dialog import ConnectionsDialog
from neuralmeter.ui.hud import HudWindow
from neuralmeter.ui.settings import DEFAULTS, load_settings, save_settings


def _instrument_service(monkeypatch, data_dir):
    calls = {source: 0 for source in web.SOURCES}
    identity_calls = {source: 0 for source in web.SOURCES}
    entered = {source: threading.Event() for source in web.SOURCES}
    release = {source: threading.Event() for source in web.SOURCES}
    now = datetime.now(UTC)

    def read_claude(_cancel):
        return SimpleNamespace(
            status="available",
            auth_status="authenticated",
            observed_at=now,
            five_hour=SimpleNamespace(percent=42, reset_at=now + timedelta(hours=1)),
            seven_day=SimpleNamespace(percent=63, reset_at=now + timedelta(days=2)),
        )

    def read_codex(_cancel):
        return SimpleNamespace(
            status="available",
            observed_at=now,
            coverage_partial=False,
            windows=(
                SimpleNamespace(
                    scope="primary",
                    percent=61,
                    reset_at=now + timedelta(minutes=45),
                    limit_name="Work",
                    limit_id="codex",
                    window_minutes=60,
                ),
            ),
        )

    def read_antigravity_cli(_cancel):
        return {
            "status": "available",
            "models": [],
            "periods": {},
            "coverage_partial": False,
        }

    def read_antigravity(_cancel):
        return SimpleNamespace(
            status="available",
            buckets=(),
            observed_at=now,
            identity=None,
            coverage_partial=False,
        )

    def read_antigravity_cli_quota(_cancel):
        return SimpleNamespace(status="request_failed", buckets=(), observed_at=None)

    def read_history(_cancel):
        return {
            "status": "available",
            "models": [],
            "periods": {},
            "totals": {"input_tokens": 0, "output_tokens": 0},
            "coverage_partial": False,
            "observed_at": now.isoformat(),
        }

    readers = {
        "claude": read_claude,
        "codex": read_codex,
        "antigravity_cli": read_antigravity_cli,
        "antigravity_cli_quota": read_antigravity_cli_quota,
        "claude_history": read_history,
        "codex_history": read_history,
        "antigravity": read_antigravity,
    }

    def wrap(source, reader):
        def read(cancel):
            calls[source] += 1
            entered[source].set()
            if not release[source].wait(timeout=3):
                return {"status": "timeout"}
            return reader(cancel)

        return read

    readers = {source: wrap(source, reader) for source, reader in readers.items()}

    def identity_reader(source):
        def read():
            identity_calls[source] += 1
            return "a" * 64

        return read

    monkeypatch.setattr(web._SourceService, "_readers", staticmethod(lambda: readers))
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(
            lambda: {
                source: identity_reader(source) for source in ("claude", "codex", "antigravity")
            }
        ),
    )
    service = web.LocalSourceService(data_dir)
    return service, calls, identity_calls, entered, release


def _client(dashboard):
    with urlopen(dashboard.url + "api/bootstrap", timeout=3) as response:
        csrf = json.loads(response.read())["csrf"]
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    return csrf, cookie


def _post(dashboard, csrf, cookie, route, payload):
    body = json.dumps(payload).encode("utf-8")
    request = Request(
        dashboard.url + route,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": dashboard.url.rstrip("/"),
            "X-NeuralMeter-CSRF": csrf,
        },
    )
    with urlopen(request, timeout=3) as response:
        return json.loads(response.read())


def _snapshot(dashboard):
    with urlopen(dashboard.url + "api/snapshot", timeout=3) as response:
        return json.loads(response.read())


def _deep_hud_pos_settings():
    return b'{"hud_pos":[0,' + b"[" * 10_000 + b"0" + b"]" * 10_000 + b"]}"


def test_deep_settings_startup_uses_memory_defaults_and_rejects_http_consent(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    original = _deep_hud_pos_settings()
    assert len(original) == 20_017
    assert len(original) < 64 * 1024
    settings_path.write_bytes(original)

    service, calls, identity_calls, _entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    try:
        assert service.settings == DEFAULTS
        assert settings_path.read_bytes() == original
        assert service.generations == dict.fromkeys(web.SOURCES, 0)
        assert all(not worker.enabled for worker in service.workers.values())
        assert calls == dict.fromkeys(web.SOURCES, 0)
        assert identity_calls == dict.fromkeys(web.SOURCES, 0)

        initial = _snapshot(dashboard)
        assert all(not source["consent"] for source in initial["sources"].values())
        csrf, cookie = _client(dashboard)
        with pytest.raises(HTTPError) as error:
            _post(
                dashboard,
                csrf,
                cookie,
                "/api/consent",
                {"source": "claude", "enabled": True},
            )

        response = error.value
        try:
            assert response.code == 500
            assert response.read() == b"operation failed"
        finally:
            response.close()

        assert settings_path.read_bytes() == original
        assert service.settings == DEFAULTS
        assert service.generations == dict.fromkeys(web.SOURCES, 0)
        assert all(not worker.enabled for worker in service.workers.values())
        assert all(not source["consent"] for source in _snapshot(dashboard)["sources"].values())
        assert calls == dict.fromkeys(web.SOURCES, 0)
        assert identity_calls == dict.fromkeys(web.SOURCES, 0)
    finally:
        for event in release.values():
            event.set()
        dashboard.close()
        service.close()

    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def _wait_for_source(service, source, expected):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        value = service.get_snapshot()["sources"][source]
        if value["status"] == expected:
            return value
        time.sleep(0.01)
    raise AssertionError(f"{source} did not reach {expected}")


def test_dashboard_consent_and_hud_disconnect_share_one_service(qapp, tmp_path, monkeypatch):
    save_settings({"future_setting": {"kept": True}}, tmp_path / "settings.json")
    service, calls, identity_calls, entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    hud = HudWindow()
    dialog = None
    try:
        csrf, cookie = _client(dashboard)
        initial = _snapshot(dashboard)
        hud.set_cli_status(_hud_payloads_from_snapshot(initial)["claude"])
        assert calls == dict.fromkeys(web.SOURCES, 0)
        assert identity_calls == dict.fromkeys(web.SOURCES, 0)
        assert dashboard.service is service
        assert len(service.workers) == len(web.SOURCES)

        _post(
            dashboard,
            csrf,
            cookie,
            "/api/consent",
            {"source": "claude", "enabled": True},
        )
        assert entered["claude"].wait(timeout=2)
        assert calls["claude"] == 1
        assert service.refresh("claude") is False
        service.update_settings({"opacity": 80})
        assert service.get_snapshot()["sources"]["claude"]["consent"] is True
        release["claude"].set()

        source = _wait_for_source(service, "claude", "available")
        assert _snapshot(dashboard)["sources"]["claude"] == source
        hud.set_cli_status(_hud_payloads_from_snapshot(service.get_snapshot())["claude"])
        assert hud._quota_rows["claude"][0].value.text() == "42% usado"

        dialog = ConnectionsDialog(
            {"claude": True, "codex": False, "antigravity": False, "antigravity_cli": False},
            lambda source_name, enabled: service.set_consent(source_name, enabled),
            hud,
        )
        dialog._toggle("claude")
        cleared = _snapshot(dashboard)["sources"]["claude"]
        hud.set_cli_status(_hud_payloads_from_snapshot(_snapshot(dashboard))["claude"])
        assert cleared["consent"] is False
        assert cleared["quotas"] == []
        assert all("42% usado" not in row.value.text() for row in hud._quota_rows["claude"])
        assert calls["claude"] == 1
        assert service.settings["opacity"] == 80
        persisted = load_settings(tmp_path / "settings.json")
        assert persisted["future_setting"] == {"kept": True}
        assert persisted["claude_cli_enabled"] is False
        assert persisted["opacity"] == 80
    finally:
        for event in release.values():
            event.set()
        if dialog is not None:
            dialog.shutdown()
        dashboard.close()
        service.close()
        hud.close()
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def test_hud_consent_and_dashboard_disconnect_share_one_service(qapp, tmp_path, monkeypatch):
    service, calls, _identity_calls, entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    hud = HudWindow()
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity": False, "antigravity_cli": False},
        lambda source_name, enabled: service.set_consent(source_name, enabled),
        hud,
    )
    try:
        csrf, cookie = _client(dashboard)
        dialog._toggle("codex")
        assert entered["codex"].wait(timeout=2)
        assert calls["codex"] == 1
        release["codex"].set()

        source = _wait_for_source(service, "codex", "available")
        assert _snapshot(dashboard)["sources"]["codex"] == source
        hud.set_codex_status(_hud_payloads_from_snapshot(service.get_snapshot())["codex"])
        assert hud._quota_rows["codex"][0].value.text() == "61% usado"

        _post(
            dashboard,
            csrf,
            cookie,
            "/api/consent",
            {"source": "codex", "enabled": False},
        )
        cleared = _snapshot(dashboard)["sources"]["codex"]
        hud.set_codex_status(_hud_payloads_from_snapshot(_snapshot(dashboard))["codex"])
        assert cleared["consent"] is False
        assert cleared["quotas"] == []
        assert all("61% usado" not in row.value.text() for row in hud._quota_rows["codex"])
        assert calls["codex"] == 1
    finally:
        for event in release.values():
            event.set()
        dialog.shutdown()
        dashboard.close()
        service.close()
        hud.close()
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def test_dashboard_consent_updates_shared_hud_dialog_and_tray(qapp, tmp_path, monkeypatch):
    from neuralmeter.ui import app as app_module

    service, calls, _identity_calls, entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    csrf, cookie = _client(dashboard)
    captured = {}
    outcomes = []
    failures = []
    original_dialog = app_module.ConnectionsDialog
    original_build_tray = app_module.build_tray

    def capture_dialog(*args, **kwargs):
        captured["dialog"] = original_dialog(*args, **kwargs)
        return captured["dialog"]

    def stop_runtime_on_failure():
        tray = captured.get("tray")
        if tray is not None:
            tray.act_quit.trigger()

    def disable_from_dashboard():
        try:
            _post(
                dashboard,
                csrf,
                cookie,
                "/api/consent",
                {"source": "claude", "enabled": False},
            )
            QTimer.singleShot(350, check_disabled)
        except Exception as error:
            failures.append(repr(error))
            stop_runtime_on_failure()

    def check_disabled():
        try:
            dialog = captured["dialog"]
            tray = captured["tray"]
            snapshot = _snapshot(dashboard)["sources"]["claude"]
            outcomes.append(
                (
                    snapshot["consent"],
                    dialog._enabled["claude"],
                    "Não autorizada" in dialog._rows["claude"]["consent"].text(),
                    captured["hud"].isVisible(),
                    dashboard.thread.is_alive(),
                    tray.act_cli.isChecked(),
                    tray.act_cli.text(),
                    snapshot["quotas"],
                )
            )
        except Exception as error:
            failures.append(repr(error))
        finally:
            stop_runtime_on_failure()

    def check_enabled():
        try:
            dialog = captured["dialog"]
            tray = captured["tray"]
            snapshot = _snapshot(dashboard)["sources"]["claude"]
            outcomes.append(
                (
                    snapshot["consent"],
                    dialog._enabled["claude"],
                    "Autorizada (opt-in salvo)" in dialog._rows["claude"]["consent"].text(),
                    captured["hud"].isVisible(),
                    dashboard.thread.is_alive(),
                    tray.act_cli.isChecked(),
                    tray.act_cli.text(),
                )
            )
            disable_from_dashboard()
        except Exception as error:
            failures.append(repr(error))
            stop_runtime_on_failure()

    def enable_from_dashboard():
        try:
            _post(
                dashboard,
                csrf,
                cookie,
                "/api/consent",
                {"source": "claude", "enabled": True},
            )
            assert entered["claude"].wait(timeout=2)
            assert calls["claude"] == 1
            QTimer.singleShot(350, check_enabled)
        except Exception as error:
            failures.append(repr(error))
            stop_runtime_on_failure()

    def build_tray_and_schedule(*args, **kwargs):
        captured["hud"] = args[0]
        captured["tray"] = original_build_tray(*args, **kwargs)
        QTimer.singleShot(20, enable_from_dashboard)
        return captured["tray"]

    monkeypatch.setattr(app_module, "ConnectionsDialog", capture_dialog)
    monkeypatch.setattr(app_module, "build_tray", build_tray_and_schedule)
    try:
        assert run_app([], source_service=service, dashboard=dashboard) == 0
    finally:
        for event in release.values():
            event.set()
        dashboard.close()
        service.close()

    assert failures == []
    assert outcomes == [
        (True, True, True, True, True, True, "Desconectar Claude CLI"),
        (False, False, True, True, True, False, "Conectar Claude CLI", []),
    ]
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def test_production_dashboard_open_actions_share_existing_url_and_runtime(
    qapp, tmp_path, monkeypatch
):
    from neuralmeter.ui import app as app_module

    service, calls, identity_calls, _entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    opened = []
    captured = {}
    failures = []
    original_dialog = app_module.ConnectionsDialog
    original_build_tray = app_module.build_tray
    monkeypatch.setattr(app_module.webbrowser, "open", lambda url: opened.append(url) or True)

    def capture_dialog(*args, **kwargs):
        captured["dialog"] = original_dialog(*args, **kwargs)
        return captured["dialog"]

    def click_production_actions():
        try:
            hud = captured["hud"]
            dialog = captured["dialog"]
            tray = captured["tray"]
            expected_url = dashboard.url

            hud.dashboard_button.click()
            assert opened == [expected_url]

            hud.manage_button.click()
            qapp.processEvents()
            assert dialog.isVisible()
            dialog.open_dashboard_button.click()
            assert opened == [expected_url, expected_url]

            tray.act_dashboard.trigger()
            assert opened == [expected_url, expected_url, expected_url]
            assert dashboard.thread.is_alive()
            assert dashboard.service is service
            assert dashboard.url.startswith("http://127.0.0.1:")
            worker_ids = [id(worker) for worker in service.workers.values()]
            assert len(set(worker_ids)) == len(worker_ids) - 1
            assert service.workers["antigravity"] is service.workers["antigravity_cli"]
            assert calls == dict.fromkeys(web.SOURCES, 0)
            assert identity_calls == dict.fromkeys(web.SOURCES, 0)
            snapshot = service.get_snapshot()
            assert all(source["consent"] is False for source in snapshot["sources"].values())
            tray.act_quit.trigger()
        except Exception as error:
            failures.append(repr(error))
            tray = captured.get("tray")
            if tray is not None:
                tray.act_quit.trigger()

    def capture_tray_and_schedule(hud, *args, **kwargs):
        captured["hud"] = hud
        captured["tray"] = original_build_tray(hud, *args, **kwargs)
        QTimer.singleShot(30, click_production_actions)
        return captured["tray"]

    monkeypatch.setattr(app_module, "ConnectionsDialog", capture_dialog)
    monkeypatch.setattr(app_module, "build_tray", capture_tray_and_schedule)
    try:
        assert run_app([], source_service=service, dashboard=dashboard) == 0
    finally:
        for event in release.values():
            event.set()
        dialog = captured.get("dialog")
        if dialog is not None:
            dialog.shutdown()
            dialog.close()
        dashboard.close()
        service.close()

    assert failures == []
    assert opened == [dashboard.url] * 3
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in set(service.workers.values()))
    assert not service.identity_thread.is_alive()


def test_invalid_settings_roll_back_real_dialog_and_tray_clicks(qapp, tmp_path, monkeypatch):
    from neuralmeter.ui import app as app_module

    settings_path = tmp_path / "settings.json"
    settings_path.write_bytes(b'{"claude_cli_enabled":false}')
    service, calls, identity_calls, _entered, release = _instrument_service(monkeypatch, tmp_path)
    expected_service_settings = dict(service.settings)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    captured = {}
    failures = []
    original_dialog = app_module.ConnectionsDialog
    original_build_tray = app_module.build_tray

    def capture_dialog(*args, **kwargs):
        captured["dialog"] = original_dialog(*args, **kwargs)
        return captured["dialog"]

    def exercise_failed_consents():
        try:
            settings_path.write_bytes(
                b'{"claude_cli_enabled":false,"hud_pos":"not-a-coordinate-pair"}'
            )
            dialog = captured["dialog"]
            tray = captured["tray"]
            dialog._locations["claude"] = "synthetic-fixture"
            dialog._render_action("claude")
            dialog.show()
            qapp.processEvents()
            QTest.mouseClick(dialog._rows["claude"]["action"], Qt.MouseButton.LeftButton)
            captured["dialog_rollback"] = dialog._enabled["claude"] is False
            captured["dialog_button_text"] = dialog._rows["claude"]["action"].text()
            captured["dialog_warning"] = dialog._settings_warning.text()
            captured["dialog_warning_visible"] = dialog._settings_warning.isVisible()
            captured["dialog_tray_rollback"] = tray.act_cli.isChecked() is False

            tray.act_cli.trigger()
            captured["tray_rollback"] = tray.act_cli.isChecked() is False
            captured["dialog_after_tray"] = dialog._enabled["claude"] is False
            captured["tray_label"] = tray.act_cli.text()
            captured["tray_tooltip"] = tray.toolTip()
            captured["warning"] = captured["hud"].toolTip()
            captured["snapshot_consent"] = service.get_snapshot()["sources"]["claude"]["consent"]
            captured["generations"] = {
                source: worker.current_generation() for source, worker in service.workers.items()
            }
            captured["worker_enabled"] = {
                source: worker.is_enabled() for source, worker in service.workers.items()
            }
            captured["reader_counts"] = dict(calls)
            captured["identity_counts"] = dict(identity_calls)
            captured["settings_bytes"] = settings_path.read_bytes()
            captured["service_settings"] = dict(service.settings)
        except Exception as error:
            failures.append(repr(error))
        finally:
            qapp.quit()

    def capture_tray_and_schedule(*args, **kwargs):
        captured["hud"] = args[0]
        captured["tray"] = original_build_tray(*args, **kwargs)
        QTimer.singleShot(0, exercise_failed_consents)
        return captured["tray"]

    monkeypatch.setattr(app_module, "ConnectionsDialog", capture_dialog)
    monkeypatch.setattr(app_module, "build_tray", capture_tray_and_schedule)
    try:
        assert run_app([], source_service=service, dashboard=dashboard) == 0
    finally:
        for event in release.values():
            event.set()
        dashboard.close()
        service.close()

    assert failures == []
    assert captured["dialog_rollback"] is True
    assert captured["dialog_button_text"] == "Conectar"
    assert captured["dialog_warning_visible"] is True
    assert captured["dialog_warning"] == (
        "Configurações não salvas; arquivo existente inválido ou inacessível."
    )
    assert captured["dialog_tray_rollback"] is True
    assert captured["tray_rollback"] is True
    assert captured["dialog_after_tray"] is True
    assert captured["tray_label"] == "Conectar Claude CLI"
    assert captured["tray_tooltip"] == (
        "Configurações não salvas; arquivo existente inválido ou inacessível."
    )
    assert "Configurações não salvas" in captured["warning"]
    assert captured["snapshot_consent"] is False
    assert captured["generations"] == dict.fromkeys(web.SOURCES, 0)
    assert captured["worker_enabled"] == dict.fromkeys(web.SOURCES, False)
    assert captured["reader_counts"] == dict.fromkeys(web.SOURCES, 0)
    assert captured["identity_counts"] == dict.fromkeys(identity_calls, 0)
    assert captured["settings_bytes"] == (
        b'{"claude_cli_enabled":false,"hud_pos":"not-a-coordinate-pair"}'
    )
    assert captured["service_settings"] == expected_service_settings
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


@pytest.mark.parametrize(
    "original",
    [
        pytest.param(
            b'{"claude_cli_enabled":false,"hud_pos":"not-a-coordinate-pair"}',
            id="invalid-hud-position",
        ),
        pytest.param(_deep_hud_pos_settings(), id="deep-json-under-limit"),
    ],
)
def test_invalid_saved_position_keeps_startup_alive_without_rewriting_settings(
    qapp, tmp_path, monkeypatch, original
):
    from neuralmeter.ui import app as app_module
    from neuralmeter.ui import hud as hud_module
    from neuralmeter.ui.snap import clamp_to_screens

    settings_path = tmp_path / "settings.json"
    settings_path.write_bytes(original)
    service, calls, identity_calls, _entered, release = _instrument_service(monkeypatch, tmp_path)
    expected_service_settings = dict(service.settings)
    areas = [(0, 0, 1280, 720)]
    monkeypatch.setattr(hud_module, "_areas", lambda: areas)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    dashboard.start(open_browser=False)
    captured = {}
    original_build_tray = app_module.build_tray

    def build_tray_and_quit(*args, **kwargs):
        captured["hud"] = args[0]
        tray = original_build_tray(*args, **kwargs)
        QTimer.singleShot(0, qapp.quit)
        return tray

    monkeypatch.setattr(app_module, "build_tray", build_tray_and_quit)
    try:
        assert run_app([], source_service=service, dashboard=dashboard) == 0
        captured["position"] = (captured["hud"].x(), captured["hud"].y())
        captured["size"] = (captured["hud"].width(), captured["hud"].height())
        captured["settings_bytes"] = settings_path.read_bytes()
        captured["settings"] = dict(service.settings)
    finally:
        for event in release.values():
            event.set()
        dashboard.close()
        service.close()

    expected_position = clamp_to_screens(None, captured["size"], areas)
    assert captured["position"] == expected_position
    assert captured["settings_bytes"] == original
    assert captured["settings"] == expected_service_settings
    assert calls == dict.fromkeys(web.SOURCES, 0)
    assert identity_calls == dict.fromkeys(identity_calls, 0)
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


@pytest.mark.parametrize("shutdown_source", ["dashboard", "tray"])
def test_shared_runtime_shutdown_joins_single_owner(qapp, tmp_path, monkeypatch, shutdown_source):
    from neuralmeter import __main__ as main_module
    from neuralmeter import config
    from neuralmeter.ui import app as app_module

    service, calls, identity_calls, _entered, release = _instrument_service(monkeypatch, tmp_path)
    dashboard = web.LocalDashboard(port=0, service=service, owns_service=False)
    original_build_tray = app_module.build_tray

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(web, "LocalSourceService", lambda _data_dir: service)
    monkeypatch.setattr(web, "LocalDashboard", lambda **_kwargs: dashboard)

    def build_tray_and_quit(*args, **kwargs):
        tray = original_build_tray(*args, **kwargs)

        def request_shutdown():
            if shutdown_source == "dashboard":
                csrf, cookie = _client(dashboard)
                _post(dashboard, csrf, cookie, "/api/shutdown", {})
            else:
                tray.act_quit.trigger()

        QTimer.singleShot(20, request_shutdown)
        return tray

    monkeypatch.setattr(app_module, "build_tray", build_tray_and_quit)
    closed_by_main = False
    try:
        assert main_module.main(["--port", "0", "--no-browser"]) == 0
        closed_by_main = service.closed and dashboard._closed
        assert dashboard.server.shutdown_requested.is_set()
        assert calls == dict.fromkeys(web.SOURCES, 0)
        assert identity_calls == dict.fromkeys(web.SOURCES, 0)
    finally:
        for event in release.values():
            event.set()
        if not dashboard._closed:
            dashboard.close()
        if not service.closed:
            service.close()
    assert closed_by_main
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()
