"""Ponto de entrada da UI CLI-only."""

import json
import os
import signal
import sys
import webbrowser
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from neuralmeter import startup_log
from neuralmeter.antigravity import (
    AntigravitySnapshot,
    antigravity_endpoint_identity,
    read_antigravity_quota,
)
from neuralmeter.claude_cli import CliSnapshot, QuotaPoller, credential_identity, read_usage
from neuralmeter.codex_cli import CodexSnapshot, codex_auth_metadata_identity, read_codex_quota
from neuralmeter.config import get_data_dir
from neuralmeter.db import connect_db
from neuralmeter.ui.collector_lifecycle import CollectorLifecycle
from neuralmeter.ui.connections_dialog import ConnectionsDialog
from neuralmeter.ui.hud import HudWindow, UpdateBridge
from neuralmeter.ui.icons import load_app_icon
from neuralmeter.ui.identity_probe import (
    IDENTITY_UNSEEN,
    IdentityProbeGate,
    IdentityProbeManager,
    identity_changed,
)
from neuralmeter.ui.quota_delivery import QuotaDeliveryGate
from neuralmeter.ui.settings import (
    clamp_opacity,
    load_settings,
    migrate_cli_quota_visibility,
    parse_quota_visibility,
    save_settings,
    update_settings,
)
from neuralmeter.ui.tray import build_tray


def _parse_snapshot_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _daily_tokens(series: object) -> list[int | None]:
    """Last seven local days from the sanitized series; a day without counters stays None."""
    if not isinstance(series, dict) or not isinstance(series.get("days"), list):
        return []
    values: list[int | None] = []
    for day in series["days"][-7:]:
        total: int | None = None
        for model in day.get("models", []) if isinstance(day, dict) else []:
            if not isinstance(model, dict):
                continue
            for field in _TOKEN_FIELDS:
                value = model.get(field)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    total = (total or 0) + value
        values.append(total)
    return values


def _history_hud_payload(source: dict) -> dict:
    totals = source.get("totals") if isinstance(source.get("totals"), dict) else {}
    return {
        "status": source.get("status", "unknown"),
        "consent": source.get("consent") is True,
        "totals": {
            "input_tokens": totals.get("input_tokens"),
            "output_tokens": totals.get("output_tokens"),
        },
        "coverage_partial": bool(source.get("coverage_partial")),
        "daily_tokens": _daily_tokens(source.get("series")),
    }


def _hud_payloads_from_snapshot(snapshot: dict) -> dict[str, dict]:
    sources = snapshot.get("sources") if isinstance(snapshot, dict) else None
    sources = sources if isinstance(sources, dict) else {}
    claude = sources.get("claude") if isinstance(sources.get("claude"), dict) else {}
    codex = sources.get("codex") if isinstance(sources.get("codex"), dict) else {}
    antigravity = sources.get("antigravity") if isinstance(sources.get("antigravity"), dict) else {}
    antigravity_cli = (
        sources.get("antigravity_cli") if isinstance(sources.get("antigravity_cli"), dict) else {}
    )
    claude_history = (
        sources.get("claude_history") if isinstance(sources.get("claude_history"), dict) else {}
    )
    codex_history = (
        sources.get("codex_history") if isinstance(sources.get("codex_history"), dict) else {}
    )
    claude_quotas = {
        item.get("label"): item
        for item in claude.get("quotas", [])
        if isinstance(item, dict) and isinstance(item.get("label"), str)
    }
    auth_labels = {
        "Sessão autenticada": "authenticated",
        "Sessão não autenticada": "not_authenticated",
        "Método de autenticação não suportado": "unsupported_auth",
        "Autenticação necessária": "auth_required",
    }
    codex_windows = []
    for item in codex.get("quotas", [])[:256]:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        scope = (
            "primary" if label == "Principal" else "secondary" if label == "Secundária" else None
        )
        if scope is None:
            continue
        codex_windows.append(
            {
                "scope": scope,
                "limit_id": "codex",
                "limit_name": label,
                "percent": item.get("percent"),
                "reset_at": _parse_snapshot_datetime(item.get("reset_at")),
                "window_minutes": item.get("window_minutes"),
                "reset_state": item.get("reset_state", "unknown"),
            }
        )
    buckets = []
    for item in antigravity.get("buckets", [])[:256]:
        if not isinstance(item, dict):
            continue
        buckets.append(
            {
                "bucket_id": item.get("bucket_id"),
                "model": item.get("model"),
                "window": item.get("window"),
                "used_percent": item.get("used_percent"),
                "reset_at": _parse_snapshot_datetime(item.get("reset_at")),
                "window_minutes": item.get("window_minutes"),
                "reset_state": item.get("reset_state", "unknown"),
            }
        )
    return {
        "claude": {
            "status": claude.get("status", "unknown"),
            "auth_status": auth_labels.get(claude.get("auth_status"), "unknown"),
            "observed_at": _parse_snapshot_datetime(claude.get("observed_at")),
            "history": _history_hud_payload(claude_history),
            "five_hour": {
                "percent": (claude_quotas.get("5 horas") or {}).get("percent"),
                "reset_at": _parse_snapshot_datetime(
                    (claude_quotas.get("5 horas") or {}).get("reset_at")
                ),
                "reset_state": (claude_quotas.get("5 horas") or {}).get("reset_state", "unknown"),
            },
            "seven_day": {
                "percent": (claude_quotas.get("7 dias") or {}).get("percent"),
                "reset_at": _parse_snapshot_datetime(
                    (claude_quotas.get("7 dias") or {}).get("reset_at")
                ),
                "reset_state": (claude_quotas.get("7 dias") or {}).get("reset_state", "unknown"),
            },
        },
        "codex": {
            "status": codex.get("status", "unknown"),
            "observed_at": _parse_snapshot_datetime(codex.get("observed_at")),
            "coverage_partial": bool(codex.get("coverage_partial")),
            "history": _history_hud_payload(codex_history),
            "windows": codex_windows,
        },
        "antigravity": {
            "status": antigravity.get("status", "unknown"),
            "observed_at": _parse_snapshot_datetime(antigravity.get("observed_at")),
            "coverage_partial": bool(antigravity.get("coverage_partial")),
            "identity_known": antigravity.get("identity_known") is True,
            "buckets": buckets,
        },
        "antigravity_cli": {
            "status": antigravity_cli.get("discovery_status", "unknown"),
            "version": antigravity_cli.get("version"),
            "history_status": antigravity_cli.get("status", "unknown"),
            "consent": antigravity_cli.get("consent") is True,
            "totals": antigravity_cli.get("totals"),
            "observed_at": _parse_snapshot_datetime(antigravity_cli.get("observed_at")),
        },
    }


def run_app(
    argv: list[str] | None = None,
    *,
    source_service=None,
    dashboard=None,
) -> int:
    if source_service is not None:
        return _run_shared_app(argv, source_service, dashboard)
    app = QApplication(sys.argv if argv is None else ["neuralmeter", *argv])
    app.setQuitOnLastWindowClosed(False)
    app_icon = load_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)
    settings = load_settings()
    if migrate_cli_quota_visibility(settings):
        save_settings(settings)
    db = connect_db()
    bridge = UpdateBridge()
    cli_enabled = bool(settings.get("claude_cli_enabled", False))
    codex_enabled = bool(settings.get("codex_cli_enabled", False))
    antigravity_enabled = (
        settings.get("antigravity_auto_enabled") is True
        if "antigravity_auto_enabled" in settings
        else settings.get("antigravity_enabled") is True
    )
    quota_visibility = parse_quota_visibility(settings.get("quota_visibility"))
    collectors = CollectorLifecycle()
    source_local_identity: dict[str, str | None] = {}
    connections_dialog = None
    tray = None

    def sync_connector(source: str, enabled: bool) -> None:
        if connections_dialog is not None:
            connections_dialog.set_enabled(source, enabled)
        if tray is None:
            return
        action = {
            "claude": tray.act_cli,
            "codex": tray.act_codex,
            "antigravity_auto": tray.act_antigravity,
        }[source]
        action.blockSignals(True)
        action.setChecked(enabled)
        labels = {
            "claude": "Claude CLI",
            "codex": "Codex CLI",
            "antigravity_auto": "Antigravity",
        }
        action.setText(f"Desconectar {labels[source]}" if enabled else f"Conectar {labels[source]}")
        action.blockSignals(False)

    def route_snapshot(source, snapshot) -> None:
        if source == "claude":
            publish_cli(snapshot)
        elif source == "codex":
            publish_codex(snapshot)
        elif source == "antigravity":
            publish_antigravity(snapshot)

    delivery = QuotaDeliveryGate(route_snapshot)

    def start_collector(source: str, factory) -> int:
        delivery_generation = delivery.enable(source)
        callback = delivery.callback(source, delivery_generation)
        generation = collectors.start(source, factory, callback)
        identity_probes.cancel(source, generation=generation)
        return generation

    def stop_collector(source: str) -> None:
        delivery.invalidate(source)
        generation = collectors.stop(source)
        identity_probes.cancel(source, generation=generation)

    def start_claude_poller() -> None:
        start_collector("claude", lambda callback: QuotaPoller(callback, fetch=read_usage))

    def start_codex_poller() -> None:
        start_collector(
            "codex",
            lambda callback: QuotaPoller(callback, fetch=read_codex_quota, pass_cancel_event=True),
        )

    def start_antigravity_poller() -> None:
        start_collector(
            "antigravity",
            lambda callback: QuotaPoller(
                callback, fetch=read_antigravity_quota, pass_cancel_event=True
            ),
        )

    def publish_cli(snapshot: CliSnapshot) -> None:
        bridge.updated.emit(
            "cli",
            {
                "status": snapshot.status,
                "auth_status": snapshot.auth_status,
                "observed_at": snapshot.observed_at,
                "five_hour": {
                    "percent": snapshot.five_hour.percent,
                    "reset_at": snapshot.five_hour.reset_at,
                },
                "seven_day": {
                    "percent": snapshot.seven_day.percent,
                    "reset_at": snapshot.seven_day.reset_at,
                },
            },
        )
        if connections_dialog is not None:
            connections_dialog.update_status("claude", snapshot.status, snapshot.auth_status)

    def set_cli_enabled(value: bool) -> None:
        nonlocal cli_enabled
        cli_enabled = bool(value)
        settings["claude_cli_enabled"] = cli_enabled
        save_settings(settings)
        sync_connector("claude", cli_enabled)
        if cli_enabled:
            hud.set_cli_status({"status": "unknown"})
            start_claude_poller()
        else:
            stop_collector("claude")
            publish_cli(CliSnapshot("disconnected"))

    def publish_codex(snapshot: CodexSnapshot) -> None:
        bridge.updated.emit(
            "codex",
            {
                "status": snapshot.status,
                "windows": [
                    {
                        "scope": window.scope,
                        "limit_id": window.limit_id,
                        "limit_name": window.limit_name,
                        "percent": window.percent,
                        "reset_at": window.reset_at,
                        "window_minutes": window.window_minutes,
                    }
                    for window in snapshot.windows
                ],
                "observed_at": snapshot.observed_at,
                "coverage_partial": snapshot.coverage_partial,
            },
        )
        if connections_dialog is not None:
            auth_status = (
                "authenticated"
                if snapshot.status == "available"
                else snapshot.status
                if snapshot.status in {"not_authenticated", "auth_required", "unsupported_auth"}
                else "unknown"
            )
            connections_dialog.update_status("codex", snapshot.status, auth_status)

    def set_codex_enabled(value: bool) -> None:
        nonlocal codex_enabled
        codex_enabled = bool(value)
        settings["codex_cli_enabled"] = codex_enabled
        save_settings(settings)
        sync_connector("codex", codex_enabled)
        if codex_enabled:
            hud.set_codex_status({"status": "unknown"})
            start_codex_poller()
        else:
            stop_collector("codex")
            publish_codex(CodexSnapshot("not_connected"))

    def publish_antigravity(snapshot: AntigravitySnapshot) -> None:
        bridge.updated.emit(
            "antigravity",
            {
                "status": snapshot.status,
                "observed_at": snapshot.observed_at,
                "coverage_partial": snapshot.coverage_partial,
                "identity_known": snapshot.identity is not None,
                "buckets": [
                    {
                        "bucket_id": bucket.bucket_id,
                        "model": bucket.model,
                        "window": bucket.window,
                        "used_percent": bucket.used_percent,
                        "reset_at": bucket.reset_at,
                    }
                    for bucket in snapshot.buckets
                ],
            },
        )
        if connections_dialog is not None:
            connections_dialog.update_status("antigravity_auto", snapshot.status, "unknown")

    def set_antigravity_enabled(value: bool) -> None:
        nonlocal antigravity_enabled
        antigravity_enabled = bool(value)
        settings.update(
            update_settings(
                {
                    "antigravity_auto_enabled": antigravity_enabled,
                    "antigravity_enabled": antigravity_enabled,
                }
            )
        )
        sync_connector("antigravity_auto", antigravity_enabled)
        if antigravity_enabled:
            hud.set_antigravity_status({"status": "unknown"})
            start_antigravity_poller()
        else:
            stop_collector("antigravity")
            publish_antigravity(AntigravitySnapshot("not_connected"))

    def on_moved(x: int, y: int) -> None:
        settings["hud_pos"] = [x, y]
        save_settings(settings)

    def on_compact_changed(value: bool) -> None:
        settings["compact"] = value
        save_settings(settings)

    def on_opacity_changed(value: int) -> None:
        settings["opacity"] = value
        save_settings(settings)

    def on_click_through_changed(value: bool) -> None:
        settings["click_through"] = value
        save_settings(settings)

    identity_probes = IdentityProbeManager(
        {
            "claude": credential_identity,
            "codex": codex_auth_metadata_identity,
            "antigravity": antigravity_endpoint_identity,
        }
    )

    def on_identity_probe(source: str, epoch: int, generation: int, current: str | None) -> None:
        if not collectors.is_current(source, generation):
            return
        if not identity_probes.is_current(source, epoch, generation):
            return
        previous = source_local_identity.get(source, IDENTITY_UNSEEN)
        source_local_identity[source] = current
        if not identity_changed(previous, current):
            return
        if source == "claude":
            hud.set_cli_status({"status": "identity_changed"})
            start_claude_poller()
        elif source == "codex":
            hud.set_codex_status({"status": "identity_changed"})
            start_codex_poller()
        else:
            hud.set_antigravity_status({"status": "identity_changed"})
            start_antigravity_poller()

    identity_probe_gate = IdentityProbeGate(
        identity_probes, collectors.generation, on_identity_probe
    )
    identity_probes.result.connect(identity_probe_gate.consume)

    def schedule_identity_probes() -> None:
        for source, enabled in (
            ("claude", cli_enabled),
            ("codex", codex_enabled),
            ("antigravity", antigravity_enabled),
        ):
            if enabled and collectors.is_current(source, collectors.generation(source)):
                identity_probes.schedule(source, collectors.generation(source))

    # Sem tray, click-through prenderia o usuario: forca desligado.
    tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
    hud = HudWindow(
        on_moved=on_moved,
        compact=bool(settings.get("compact")),
        on_compact_changed=on_compact_changed,
        opacity=clamp_opacity(settings.get("opacity")),
        click_through=bool(settings.get("click_through")) and tray_ok,
    )
    bridge.updated.connect(hud.on_update)
    hud.set_quota_visibility(quota_visibility, resize=False)

    def toggle_source(source: str, enabled: bool) -> None:
        {
            "claude": set_cli_enabled,
            "codex": set_codex_enabled,
            "antigravity_auto": set_antigravity_enabled,
        }[source](enabled)

    def refresh_collectors(sources: tuple[str, ...]) -> None:
        for source in sources:
            collectors.refresh(source)

    connections_dialog = ConnectionsDialog(
        {
            "claude": cli_enabled,
            "codex": codex_enabled,
            "antigravity_auto": antigravity_enabled,
            "antigravity_cli": settings.get("antigravity_cli_usage_enabled") is True,
        },
        toggle_source,
        hud,
        on_refresh=refresh_collectors,
        on_discovered=lambda source, data: (
            hud.set_antigravity_cli_status(data) if source == "antigravity_cli" else None
        ),
    )
    hud.set_connections_callback(connections_dialog.show)
    hud.set_cli_status({"status": "unknown" if cli_enabled else "not_connected"})
    if cli_enabled:
        start_claude_poller()
    if codex_enabled:
        hud.set_codex_status({"status": "unknown"})
        start_codex_poller()
    if antigravity_enabled:
        hud.set_antigravity_status({"status": "unknown"})
        start_antigravity_poller()
    hud.opacity_changed.connect(on_opacity_changed)
    hud.click_through_changed.connect(on_click_through_changed)
    hud.refresh()
    hud.apply_saved_position(settings.get("hud_pos"))

    signal.signal(signal.SIGINT, lambda *_: app.quit())
    keepalive = QTimer()
    keepalive.timeout.connect(lambda: None)
    keepalive.start(500)

    identity_timer = QTimer()
    identity_timer.timeout.connect(schedule_identity_probes)
    identity_timer.start(2500)
    schedule_identity_probes()

    def on_privacy_changed(value: bool) -> None:
        raw = settings.get("privacy")
        settings["privacy"] = {
            **(raw if isinstance(raw, dict) else {}),
            "hash_conversation_ids": value,
        }
        save_settings(settings)

    def quit_app() -> None:
        identity_timer.stop()
        identity_probes.stop()
        collectors.shutdown()
        app.quit()

    def on_notify_changed(value: bool) -> None:
        settings["notify_renewal"] = value
        save_settings(settings)

    def on_quota_visibility_changed(value: dict[str, bool]) -> None:
        nonlocal quota_visibility
        quota_visibility = parse_quota_visibility(value)
        settings["quota_visibility"] = quota_visibility
        save_settings(settings)
        hud.set_quota_visibility(quota_visibility, resize=True)

    tray = build_tray(
        hud,
        quit_app,
        conn=db,
        notify_renewal=bool(settings.get("notify_renewal", True)),
        on_notify_changed=on_notify_changed,
        privacy_hash=bool(
            (settings.get("privacy") or {}).get("hash_conversation_ids", True)
            if isinstance(settings.get("privacy"), dict)
            else True
        ),
        on_privacy_changed=on_privacy_changed,
        cli_enabled=cli_enabled,
        on_cli_changed=set_cli_enabled,
        codex_enabled=codex_enabled,
        on_codex_changed=set_codex_enabled,
        antigravity_enabled=antigravity_enabled,
        on_antigravity_changed=set_antigravity_enabled,
        quota_visibility=quota_visibility,
        on_quota_visibility_changed=on_quota_visibility_changed,
    )
    if tray_ok:
        tray.show()
    hud.show()

    def signal_perf_ready() -> None:
        ready_file = os.environ.get("NEURALMETER_PERF_READY_FILE")
        nonce = os.environ.get("NEURALMETER_PERF_NONCE")
        if not ready_file or not nonce:
            return
        target = Path(ready_file).resolve()
        if target.name != ".neuralmeter-perf-ready.json":
            return
        if target.parent != get_data_dir().resolve():
            return
        temporary = target.with_name(".neuralmeter-perf-ready.tmp")
        temporary.write_text(json.dumps({"pid": os.getpid(), "nonce": nonce}), encoding="utf-8")
        temporary.replace(target)

    if os.environ.get("NEURALMETER_PERF_READY_FILE"):
        QTimer.singleShot(0, signal_perf_ready)
    try:
        return app.exec()
    finally:
        identity_timer.stop()
        identity_probes.stop()
        identity_probes.join(timeout=5)
        collectors.shutdown()
        collectors.join_all(timeout=5)


def _run_shared_app(argv: list[str] | None, service, dashboard) -> int:
    app = QApplication.instance() or QApplication(["neuralmeter"])
    app.setQuitOnLastWindowClosed(False)
    app_icon = load_app_icon()
    if app_icon is not None:
        app.setWindowIcon(app_icon)
    settings = dict(service.settings)
    cli_enabled = settings.get("claude_cli_enabled") is True
    codex_enabled = settings.get("codex_cli_enabled") is True
    antigravity_enabled = (
        settings.get("antigravity_auto_enabled") is True
        if "antigravity_auto_enabled" in settings
        else settings.get("antigravity_enabled") is True
    )
    quota_visibility = parse_quota_visibility(settings.get("quota_visibility"))
    tray_ok = QSystemTrayIcon.isSystemTrayAvailable()
    tray = None
    connections_dialog = None
    settings_error_reported = False

    def report_settings_error() -> None:
        nonlocal settings_error_reported
        if settings_error_reported:
            return
        settings_error_reported = True
        message = "Configurações não salvas; arquivo existente inválido ou inacessível."
        hud.setToolTip(message)
        if connections_dialog is not None:
            connections_dialog.show_settings_error(message)
        if tray is not None:
            tray.setToolTip(message)
            if tray_ok:
                tray.showMessage(
                    "NeuralMeter",
                    message,
                    QSystemTrayIcon.MessageIcon.Warning,
                    5000,
                )

    def update_settings(values: dict) -> bool:
        nonlocal settings_error_reported
        try:
            updated = service.update_settings(values)
        except (OSError, RuntimeError, ValueError):
            report_settings_error()
            return False
        settings_error_reported = False
        settings.update(updated)
        hud.setToolTip("")
        if tray is not None:
            tray.setToolTip("NeuralMeter")
        if connections_dialog is not None:
            connections_dialog.clear_settings_error()
        return True

    def on_moved(x: int, y: int) -> None:
        update_settings({"hud_pos": [x, y]})

    def on_compact_changed(value: bool) -> None:
        update_settings({"compact": bool(value)})

    def on_opacity_changed(value: int) -> None:
        update_settings({"opacity": value})

    def on_click_through_changed(value: bool) -> None:
        update_settings({"click_through": bool(value)})

    startup_log.set_phase("hud_build")
    hud = HudWindow(
        on_moved=on_moved,
        compact=bool(settings.get("compact")),
        on_compact_changed=on_compact_changed,
        opacity=clamp_opacity(settings.get("opacity")),
        click_through=bool(settings.get("click_through")) and tray_ok,
    )
    hud.set_quota_visibility(quota_visibility, resize=False)

    def toggle_source(source: str, enabled: bool) -> None:
        try:
            service.set_consent(source, bool(enabled))
        except (OSError, RuntimeError):
            report_settings_error()
            snapshot_source = "antigravity" if source == "antigravity_auto" else source
            sync_consent_widgets(
                source,
                service.get_snapshot()["sources"][snapshot_source]["consent"] is True,
            )

    def refresh_sources(sources: tuple[str, ...]) -> dict[str, str]:
        return service.request_refresh_many(sources)

    def on_discovered(source: str, data: dict) -> None:
        if source == "antigravity_cli":
            service.set_discovery_state(
                source,
                data.get("status", "unknown"),
                data.get("version"),
            )

    def open_dashboard() -> None:
        if dashboard is not None:
            webbrowser.open(dashboard.url)

    enabled_sources = {
        "claude": cli_enabled,
        "codex": codex_enabled,
        "antigravity_auto": antigravity_enabled,
        "antigravity_cli": settings.get("antigravity_cli_usage_enabled") is True,
        "claude_history": settings.get("claude_cli_usage_enabled") is True,
        "codex_history": settings.get("codex_cli_usage_enabled") is True,
    }

    def set_display_source(provider: str, value: bool) -> None:
        # Visual preference through the shared service: never touches consent or readers.
        try:
            service.set_displayed_sources({provider: bool(value)})
        except (OSError, RuntimeError, ValueError):
            report_settings_error()

    def set_display_source_map(value: dict) -> None:
        # Partial update: the service merges it into its current state (no stale overwrite).
        try:
            service.set_displayed_sources(dict(value))
        except (OSError, RuntimeError, ValueError):
            report_settings_error()

    startup_log.set_phase("dialogs_build")
    connections_dialog = ConnectionsDialog(
        enabled_sources,
        toggle_source,
        hud,
        on_refresh=refresh_sources,
        on_discovered=on_discovered,
        on_open_dashboard=open_dashboard if dashboard is not None else None,
        displayed=dict(service.displayed_sources),
        on_display_toggle=set_display_source,
    )
    hud.set_connections_callback(connections_dialog.show)
    hud.set_agy_refresh_callback(lambda: refresh_sources(("antigravity",)))
    hud.set_dashboard_callback(open_dashboard if dashboard is not None else None)

    def sync_consent_widgets(source: str, enabled: bool) -> None:
        connections_dialog.set_enabled(source, enabled)
        action = {
            "claude": getattr(tray, "act_cli", None),
            "codex": getattr(tray, "act_codex", None),
            "antigravity_auto": getattr(tray, "act_antigravity", None),
        }.get(source)
        if action is None:
            return
        action.blockSignals(True)
        action.setChecked(enabled)
        label = {
            "claude": "Claude CLI",
            "codex": "Codex CLI",
            "antigravity_auto": "Antigravity",
        }[source]
        action.setText(f"Desconectar {label}" if enabled else f"Conectar {label}")
        action.blockSignals(False)

    def snapshot_tick() -> None:
        snapshot = service.get_snapshot()
        if snapshot == snapshot_tick.last_snapshot:
            return
        snapshot_tick.last_snapshot = snapshot
        for source in (
            "claude",
            "codex",
            "antigravity_auto",
            "antigravity_cli",
            "claude_history",
            "codex_history",
        ):
            snapshot_source = "antigravity" if source == "antigravity_auto" else source
            sync_consent_widgets(source, snapshot["sources"][snapshot_source]["consent"] is True)
        auth_labels = {
            "Sessão autenticada": "authenticated",
            "Sessão não autenticada": "not_authenticated",
            "Método de autenticação não suportado": "unsupported_auth",
            "Autenticação necessária": "auth_required",
            "Sessão identificada": "authenticated",
        }
        for source in (
            "claude",
            "codex",
            "antigravity_auto",
            "claude_history",
            "codex_history",
            "antigravity_cli",
        ):
            snapshot_source = "antigravity" if source == "antigravity_auto" else source
            state = snapshot["sources"][snapshot_source]
            connections_dialog.update_status(
                source,
                state["status"],
                auth_labels.get(state.get("auth_status"), "unknown"),
            )
        payloads = _hud_payloads_from_snapshot(snapshot)
        hud.set_cli_status(payloads["claude"])
        hud.set_codex_status(payloads["codex"])
        hud.set_antigravity_status(payloads["antigravity"])
        displayed = snapshot.get("displayed_sources") or {}
        for provider, shown in displayed.items():
            connections_dialog.set_displayed(provider, shown)
        hud.set_displayed_sources(displayed)

    snapshot_tick.last_snapshot = None
    snapshot_timer = QTimer(app)
    snapshot_timer.timeout.connect(snapshot_tick)
    snapshot_timer.start(250)
    snapshot_tick()

    shutdown_timer = QTimer(app)
    if dashboard is not None:
        shutdown_timer.timeout.connect(
            lambda: app.quit() if dashboard.server.shutdown_requested.is_set() else None
        )
        shutdown_timer.start(100)

    def quit_app() -> None:
        if dashboard is not None:
            dashboard.server.shutdown_requested.set()
        app.quit()

    def on_privacy_changed(value: bool) -> None:
        privacy = settings.get("privacy")
        privacy = dict(privacy) if isinstance(privacy, dict) else {}
        privacy["hash_conversation_ids"] = bool(value)
        update_settings({"privacy": privacy})

    def on_notify_changed(value: bool) -> None:
        update_settings({"notify_renewal": bool(value)})

    def on_quota_visibility_changed(value: dict[str, bool]) -> None:
        nonlocal quota_visibility
        updated_visibility = parse_quota_visibility(value)
        if not update_settings({"quota_visibility": updated_visibility}):
            if tray is not None:
                tray.quota_visibility = quota_visibility
            return
        quota_visibility = updated_visibility
        hud.set_quota_visibility(quota_visibility, resize=True)

    tray = build_tray(
        hud,
        quit_app,
        conn=None,
        notify_renewal=bool(settings.get("notify_renewal", True)),
        on_notify_changed=on_notify_changed,
        privacy_hash=bool(
            (settings.get("privacy") or {}).get("hash_conversation_ids", True)
            if isinstance(settings.get("privacy"), dict)
            else True
        ),
        on_privacy_changed=on_privacy_changed,
        cli_enabled=cli_enabled,
        on_cli_changed=lambda value: toggle_source("claude", value),
        codex_enabled=codex_enabled,
        on_codex_changed=lambda value: toggle_source("codex", value),
        antigravity_enabled=antigravity_enabled,
        on_antigravity_changed=lambda value: toggle_source("antigravity_auto", value),
        quota_visibility=quota_visibility,
        on_quota_visibility_changed=on_quota_visibility_changed,
        on_open_dashboard=open_dashboard if dashboard is not None else None,
        displayed_sources=dict(service.displayed_sources),
        on_displayed_sources_changed=lambda value: set_display_source_map(value),
        # Read the service when the dialog opens; the cached copy can be stale.
        get_displayed_sources=lambda: dict(service.displayed_sources),
    )
    startup_log.set_phase("tray_show")
    if tray_ok:
        tray.show()
    hud.opacity_changed.connect(on_opacity_changed)
    hud.click_through_changed.connect(on_click_through_changed)
    hud.apply_saved_position(settings.get("hud_pos"))
    startup_log.set_phase("hud_show")
    hud.show()
    signal.signal(signal.SIGINT, lambda *_: quit_app())

    def signal_perf_ready() -> None:
        ready_file = os.environ.get("NEURALMETER_PERF_READY_FILE")
        nonce = os.environ.get("NEURALMETER_PERF_NONCE")
        if not ready_file or not nonce or dashboard is None or not dashboard.thread.is_alive():
            return
        target = Path(ready_file).resolve()
        if target.name != ".neuralmeter-perf-ready.json":
            return
        if target.parent != get_data_dir().resolve():
            return
        temporary = target.with_name(".neuralmeter-perf-ready.tmp")
        temporary.write_text(
            json.dumps({"pid": os.getpid(), "nonce": nonce, "dashboard_url": dashboard.url}),
            encoding="utf-8",
        )
        temporary.replace(target)

    if os.environ.get("NEURALMETER_PERF_READY_FILE"):
        QTimer.singleShot(0, signal_perf_ready)
    startup_log.set_phase("event_loop")
    try:
        return app.exec()
    finally:
        snapshot_timer.stop()
        shutdown_timer.stop()
        connections_dialog.shutdown()
        tray.hide()
        hud.close()
