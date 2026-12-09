"""Secure, loopback-only dashboard and owned read-only CLI source workers."""

from __future__ import annotations

import hmac
import json
import math
import re
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from neuralmeter.cli_history import HistoryCache
from neuralmeter.config import get_data_dir
from neuralmeter.ui.settings import DISPLAYED_SOURCE_IDS, load_settings, parse_displayed_sources

_DATETIME_TYPE = datetime
CLI_SOURCES = ("claude", "codex", "antigravity_cli")
HISTORY_SOURCES = ("claude_history", "codex_history")
SOURCES = (*CLI_SOURCES, *HISTORY_SOURCES, "antigravity")
_WORKER_SOURCES = tuple(source for source in SOURCES if source != "antigravity_cli")
CONSENT_KEYS = {
    "claude": "claude_cli_enabled",
    "codex": "codex_cli_enabled",
    "antigravity_cli": "antigravity_cli_usage_enabled",
    "antigravity_auto": "antigravity_auto_enabled",
    "claude_history": "claude_cli_usage_enabled",
    "codex_history": "codex_cli_usage_enabled",
    "antigravity": "antigravity_enabled",
}
_KNOWN_MODELS = {"Modelo não identificado"}
_HISTORY_CONSENT_SOURCES = {
    "claude_cli_usage_enabled": "claude",
    "codex_cli_usage_enabled": "codex",
}
_STATUS_LABELS = {
    "available": "Dados disponíveis",
    "partial": "Cobertura parcial",
    "no_local_data": "Nenhum histórico local",
    "unavailable": "Fonte indisponível",
    "consent_required": "Autorização necessária",
    "cli_not_installed": "CLI não detectada",
    "not_authenticated": "Sessão não autenticada",
    "unsupported_auth": "Sessão incompatível",
    "quota_unavailable": "Quota indisponível",
    "session_expired": "Sessão expirada; abra o Claude Code para renovar",
    "request_failed": "Falha de consulta",
    "rate_limited": "Consulta limitada; aguardando nova tentativa",
    "timeout": "Consulta expirou",
    "not_connected": "Desconectado",
    "cancelled": "Leitura cancelada",
    "unknown": "Desconhecido",
    "authenticated": "Sessão autenticada",
    "not_checked": "Não verificada",
    "ide_not_found": "Serviço local não detectado",
    "server_not_found": "Serviço local não detectado",
    "quota_unsupported": "Quota ainda não suportada",
    "quota_supported": "Consulta explícita disponível",
    "discovery_unavailable": "Descoberta indisponível",
}
_ALLOWED_STATUSES = frozenset(_STATUS_LABELS) | {
    "authenticated",
    "identity_changed",
    "ide_not_found",
    "server_not_found",
    "not_connected",
}
SOURCE_SNAPSHOT_TTL_SECONDS = 120.0
# Planner decision: explicit agy quota lives 30 min, then public fields are cleared.
AGY_CLI_QUOTA_TTL_SECONDS = 30 * 60.0
AGY_CLI_QUOTA_GONE_LABEL = "Quota expirada"
SOURCE_POLL_INTERVAL_SECONDS = 60.0
RATE_LIMIT_MAX_SECONDS = 3600.0
_SOURCE_DATA_FIELDS = frozenset(
    {
        "quotas",
        "buckets",
        "models",
        "periods",
        "totals",
        "coverage_partial",
        "observed_at",
        "identity_known",
    }
)
_SOURCE_METADATA_FIELDS = frozenset(
    {"status", "status_label", "consent", "installed", "auth_status"}
)
_SOURCE_TOTAL_FIELDS = (
    "input_tokens",
    "output_tokens",
    "calculated_input_tokens",
    "calculated_output_tokens",
)

_WEB_ASSET_DIR = Path(__file__).parent / "web_assets"
_STATIC_ASSETS = {
    "/": (_WEB_ASSET_DIR / "index.html", "text/html; charset=utf-8", 64 * 1024),
    "/style.css": (_WEB_ASSET_DIR / "style.css", "text/css; charset=utf-8", 64 * 1024),
    "/app.js": (_WEB_ASSET_DIR / "app.js", "text/javascript; charset=utf-8", 64 * 1024),
    "/charts.js": (_WEB_ASSET_DIR / "charts.js", "text/javascript; charset=utf-8", 64 * 1024),
}
_STATIC_BYTES = {}
for _route, (_asset, _mime, _limit) in _STATIC_ASSETS.items():
    _content = _asset.read_bytes()
    if len(_content) > _limit:
        raise RuntimeError("Bundled dashboard asset exceeds size limit")
    _STATIC_BYTES[_route] = (_content, _mime)
_ICON_FILES = {
    name: _WEB_ASSET_DIR / "icons" / filename
    for name, filename in {
        "mark": "mark.svg",
        "dashboard": "dashboard.svg",
        "usage": "usage.svg",
        "refresh": "refresh.svg",
    }.items()
}
_ICONS = {}
for _icon_name, _icon_path in _ICON_FILES.items():
    _icon = _icon_path.read_bytes()
    if len(_icon) > 16 * 1024 or any(
        bad in _icon.lower()
        for bad in (b"<script", b"javascript:", b"<foreignobject", b"onload=", b'href="http')
    ):
        raise RuntimeError("Bundled SVG failed static safety validation")
    _ICONS[_icon_name] = _icon


def _status_label(status: object) -> str:
    if not isinstance(status, str):
        return "Desconhecido"
    return _STATUS_LABELS.get(status, "Desconhecido")


def _status_code(status: object) -> str:
    return status if isinstance(status, str) and status in _ALLOWED_STATUSES else "unknown"


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, _DATETIME_TYPE) and value.tzinfo else None


def _finite_percent(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not 0 <= value <= 100:
        return None
    return value


def _valid_quota_reset(reset_at: object, now: datetime) -> tuple[datetime | None, bool]:
    if isinstance(reset_at, str):
        try:
            reset_at = _DATETIME_TYPE.fromisoformat(reset_at.replace("Z", "+00:00"))
        except ValueError:
            return None, False
    if not isinstance(reset_at, _DATETIME_TYPE) or not isinstance(now, _DATETIME_TYPE):
        return None, False
    try:
        if reset_at.utcoffset() is None or now.utcoffset() is None:
            return None, False
        reset = reset_at.astimezone(UTC)
        current = now.astimezone(UTC)
        if reset <= current:
            return None, True
        if reset > current + timedelta(days=366):
            return None, False
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None, False
    return reset, False


def _fresh_observation(observed_at: object, now: datetime) -> bool:
    if isinstance(observed_at, str):
        try:
            observed_at = _DATETIME_TYPE.fromisoformat(observed_at.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(observed_at, _DATETIME_TYPE):
        return False
    try:
        if observed_at.utcoffset() is None or now.utcoffset() is None:
            return False
        age = now.astimezone(UTC) - observed_at.astimezone(UTC)
        return timedelta(0) <= age <= timedelta(seconds=SOURCE_SNAPSHOT_TTL_SECONDS)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return False


def _quota_window(
    percent: object,
    reset_at: object,
    now: datetime,
    *,
    reset_state: str = "unknown",
    observed_at: object = None,
) -> dict:
    reset, expired = _valid_quota_reset(reset_at, now)
    safe_percent = _finite_percent(percent)
    state = (
        "valid"
        if reset is not None
        else "expired"
        if expired
        else reset_state
        if reset_state in {"absent", "invalid"}
        else "unknown"
    )
    zero_without_reset = (
        reset is None
        and not expired
        and state == "absent"
        and safe_percent == 0
        and _fresh_observation(observed_at, now)
    )
    return {
        "percent": safe_percent if reset is not None or zero_without_reset else None,
        "reset_at": _iso(reset),
        "expired": expired,
        "reset_state": state,
    }


def _sanitize_quota_metrics(source: dict, now: datetime) -> bool:
    invalidated = False
    for collection, percent_field in (
        ("quotas", "percent"),
        ("buckets", "used_percent"),
    ):
        items = source.get(collection, [])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            reset, expired = _valid_quota_reset(item.get("reset_at"), now)
            reset_state = item.get("reset_state")
            if reset_state not in {"valid", "absent", "invalid", "expired", "unknown"}:
                reset_state = "unknown"
            percent = _finite_percent(item.get(percent_field))
            if reset is not None:
                item[percent_field] = percent
                item["reset_at"] = _iso(reset)
                item["reset_state"] = "valid"
                continue
            if (
                not expired
                and percent == 0
                and reset_state == "absent"
                and _fresh_observation(source.get("observed_at"), now)
            ):
                item[percent_field] = 0
                item["reset_at"] = None
                item["reset_state"] = "absent"
                if collection == "quotas":
                    item["expired"] = False
                continue
            item["reset_state"] = "expired" if expired else reset_state
            if item.get(percent_field) is not None or item.get("reset_at") is not None:
                item[percent_field] = None
                item["reset_at"] = None
                if collection == "quotas":
                    item["expired"] = expired
                invalidated = True
    return invalidated


def _count(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10**15
        else None
    )


def _safe_model(value: object) -> str:
    from neuralmeter.model_catalog import canonical_public_model_id

    return canonical_public_model_id(value) or "Modelo não identificado"


def _empty_usage() -> dict:
    return {
        "status": "unknown",
        "models": [],
        "periods": {},
        "coverage_partial": False,
        "observed_at": None,
        "consent": False,
    }


def _empty_source_payload() -> dict:
    return {
        "quotas": [],
        "buckets": [],
        "models": [],
        "periods": {},
        "totals": dict.fromkeys(_SOURCE_TOTAL_FIELDS),
        "coverage_partial": False,
        "observed_at": None,
        "identity_known": False,
        "series": None,
    }


def _clear_source_payload(source: dict) -> None:
    """Reset source state to known fields, preserving only connection metadata."""
    metadata = {
        "status": "unknown",
        "status_label": _status_label("unknown"),
        "consent": source.get("consent") is True,
        "installed": source.get("installed")
        if source.get("installed") is None or isinstance(source.get("installed"), bool)
        else None,
        "auth_status": "unknown",
        "discovery_status": source.get("discovery_status", "unknown"),
        "version": source.get("version") if isinstance(source.get("version"), str) else None,
    }
    source.clear()
    source.update(metadata)
    source.update(_empty_source_payload())


def _bounded_retry_delay(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(RATE_LIMIT_MAX_SECONDS, seconds)


def _antigravity_executable_present() -> bool:
    """File-existence check of the official per-user or absolute PATH agy.exe; never executes it."""
    from neuralmeter.antigravity_cli import _explicit_path_executable

    try:
        return _explicit_path_executable() is not None
    except (OSError, ValueError):
        return False


def _new_snapshot() -> dict:
    return {
        "sources": {
            source: {
                "status": "unknown",
                "status_label": "Desconhecido",
                "consent": False,
                "installed": None,
                "auth_status": "unknown",
                "discovery_status": "unknown",
                "version": None,
                "observed_at": None,
                "quotas": [],
                "buckets": [],
                "models": [],
                "periods": {},
                "totals": dict.fromkeys(_SOURCE_TOTAL_FIELDS),
                "coverage_partial": False,
                "identity_known": False,
            }
            for source in SOURCES
        }
    }


def _claude_dto(value) -> dict:
    now = datetime.now(UTC)
    windows = []
    for title, window in (("5 horas", value.five_hour), ("7 dias", value.seven_day)):
        windows.append(
            {
                "label": title,
                **_quota_window(
                    window.percent,
                    window.reset_at,
                    now,
                    reset_state=getattr(window, "reset_state", "unknown"),
                    observed_at=value.observed_at,
                ),
            }
        )
    return {
        "status": _status_code(value.status),
        "status_label": _status_label(_status_code(value.status)),
        "consent": True,
        "installed": value.status != "cli_not_installed",
        "auth_status": _status_label(value.auth_status),
        "observed_at": _iso(value.observed_at),
        "quotas": windows,
    }


def _codex_dto(value) -> dict:
    now = datetime.now(UTC)
    windows = []
    for item in value.windows[:256]:
        scope = item.scope if item.scope in {"primary", "secondary"} else None
        if scope is None:
            continue
        window_minutes = getattr(item, "window_minutes", None)
        if (
            isinstance(window_minutes, bool)
            or not isinstance(window_minutes, int)
            or not 1 <= window_minutes <= 525600
        ):
            window_minutes = None
        windows.append(
            {
                "label": "Principal" if scope == "primary" else "Secundária",
                "window_minutes": window_minutes,
                **_quota_window(
                    item.percent,
                    item.reset_at,
                    now,
                    reset_state=getattr(item, "reset_state", "unknown"),
                    observed_at=value.observed_at,
                ),
            }
        )
    return {
        "status": _status_code(value.status),
        "status_label": _status_label(_status_code(value.status)),
        "consent": True,
        "installed": value.status != "cli_not_installed",
        "auth_status": "Sessão identificada"
        if value.status == "available"
        else _status_label(value.status),
        "observed_at": _iso(value.observed_at),
        "quotas": windows,
        "coverage_partial": bool(value.coverage_partial),
    }


def _antigravity_dto(value) -> dict:
    status = _status_code(getattr(value, "status", None))
    buckets = []
    quotas = []
    now = datetime.now(UTC)
    for item in getattr(value, "buckets", ())[:256]:
        bucket_id = re.sub(r"[^a-z0-9_-]", "", str(item.bucket_id).casefold())[:48]
        window = re.sub(r"[^a-z0-9_-]", "", str(item.window).casefold())[:24]
        quota = _quota_window(
            item.used_percent,
            item.reset_at,
            now,
            reset_state=getattr(item, "reset_state", "unknown"),
            observed_at=getattr(value, "observed_at", None),
        )
        window_minutes = {"5h": 300, "weekly": 10080}.get(window)
        buckets.append(
            {
                "bucket_id": bucket_id or "unknown",
                "model": _safe_model(item.model),
                "window": window or "unknown",
                "used_percent": quota["percent"],
                "reset_at": quota["reset_at"],
                "reset_state": quota["reset_state"],
                "window_minutes": window_minutes,
            }
        )
        quotas.append(
            {
                "label": f"{buckets[-1]['model']} · {buckets[-1]['window']}",
                "percent": quota["percent"],
                "reset_at": quota["reset_at"],
                "expired": quota["expired"],
                "reset_state": quota["reset_state"],
            }
        )
    observed_at = _iso(getattr(value, "observed_at", None))
    return {
        "status": status,
        "status_label": _status_label(status),
        "consent": True,
        "installed": status != "ide_not_found",
        "auth_status": _status_label(status),
        "observed_at": observed_at,
        "quotas": quotas,
        "buckets": buckets,
        "coverage_partial": bool(getattr(value, "coverage_partial", False)),
        "identity_known": getattr(value, "identity", None) is not None,
    }


@dataclass(frozen=True)
class _SourceRead:
    value: object
    local_identity_before: str | None = None
    local_identity_after: str | None = None
    account_identity: str | None = None
    identity_epoch: int = 0
    snapshot_epoch: int | None = None
    related_snapshot_epoch: int | None = None
    quota_source: str | None = None


@dataclass(frozen=True)
class _AntigravityRead:
    quota: object
    history: dict
    quota_source: str | None = None
    publish_quota: bool = True
    publish_history: bool = True

    @property
    def status(self):
        if self.quota is None:
            return "unknown"
        return (
            self.quota.get("status", "unknown")
            if isinstance(self.quota, dict)
            else getattr(self.quota, "status", "unknown")
        )

    @property
    def retry_after(self):
        if self.quota is None:
            return None
        return (
            self.quota.get("retry_after")
            if isinstance(self.quota, dict)
            else getattr(self.quota, "retry_after", None)
        )

    @property
    def identity(self):
        return getattr(self.quota, "identity", None) if self.quota is not None else None


def _private_fingerprint(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 64:
        return None
    if any(char not in "0123456789abcdef" for char in value.casefold()):
        return None
    return value.casefold()


def _agy_dto(value: dict) -> dict:
    result = _empty_usage()
    status = _status_code(value.get("status"))
    result.update(
        {
            "status": status,
            "status_label": _status_label(status),
            "consent": True,
            "coverage_partial": bool(value.get("coverage_partial")),
            "observed_at": None,
        }
    )

    def model_rows(rows: object) -> list[dict]:
        if not isinstance(rows, list):
            return []
        safe = []
        for row in rows[:256]:
            if not isinstance(row, dict):
                continue
            safe.append(
                {
                    "model": _safe_model(row.get("model")),
                    "input_tokens": _count(row.get("input_tokens")),
                    "output_tokens": _count(row.get("output_tokens")),
                    "cache_read_tokens": _count(row.get("cache_read_tokens")),
                    "cache_write_tokens": _count(row.get("cache_write_tokens")),
                    "calculated_input_tokens": _count(row.get("calculated_input_tokens")) or 0,
                    "calculated_output_tokens": _count(row.get("calculated_output_tokens")) or 0,
                    "calculated_input_rows": _count(row.get("calculated_input_rows")) or 0,
                    "calculated_output_rows": _count(row.get("calculated_output_rows")) or 0,
                    "coverage_partial": bool(row.get("coverage_partial")),
                    "unknown_timestamp_rows": _count(row.get("unknown_timestamp_rows")) or 0,
                }
            )
        return safe

    result["models"] = model_rows(value.get("models"))
    periods = value.get("periods")
    if isinstance(periods, dict):
        for name in ("today", "last_7_days", "history"):
            period = periods.get(name)
            if isinstance(period, dict):
                result["periods"][name] = {
                    "models": model_rows(period.get("models")),
                    "partial": bool(period.get("partial")),
                    "coverage_partial": bool(period.get("coverage_partial")),
                    "boundary_start_local": period.get("boundary_start_local")
                    if isinstance(period.get("boundary_start_local"), str)
                    else None,
                    "boundary_end_local": period.get("boundary_end_local")
                    if isinstance(period.get("boundary_end_local"), str)
                    else None,
                    "observed_start": period.get("observed_start")
                    if isinstance(period.get("observed_start"), str)
                    else None,
                    "observed_end": period.get("observed_end")
                    if isinstance(period.get("observed_end"), str)
                    else None,
                    "range_is_complete": False,
                }
    result["totals"] = {
        "input_tokens": sum(row["input_tokens"] or 0 for row in result["models"])
        if result["models"] and all(row["input_tokens"] is not None for row in result["models"])
        else None,
        "output_tokens": sum(row["output_tokens"] or 0 for row in result["models"])
        if result["models"] and all(row["output_tokens"] is not None for row in result["models"])
        else None,
        "calculated_input_tokens": sum(row["calculated_input_tokens"] for row in result["models"]),
        "calculated_output_tokens": sum(
            row["calculated_output_tokens"] for row in result["models"]
        ),
    }
    return result


_SERIES_METRICS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def _series_metrics_dto(value: object) -> dict:
    source = value if isinstance(value, dict) else {}
    return {field: _count(source.get(field)) for field in _SERIES_METRICS}


def _series_dto(value: object) -> dict | None:
    """Sanitized daily/hourly token series: counts and canonical model ids only."""
    if not isinstance(value, dict):
        return None
    days = []
    raw_days = value.get("days") if isinstance(value.get("days"), list) else []
    for item in raw_days[:31]:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str):
            continue
        try:
            day = datetime.fromisoformat(item["date"]).date().isoformat()
        except ValueError:
            continue
        rows = item.get("models") if isinstance(item.get("models"), list) else []
        days.append(
            {
                "date": day,
                "models": [
                    {
                        "model": row["model"]
                        if row["model"] == "Outros"
                        else _safe_model(row["model"]),
                        **_series_metrics_dto(row),
                    }
                    for row in rows[:16]
                    if isinstance(row, dict) and isinstance(row.get("model"), str)
                ],
            }
        )
    hourly_raw = value.get("hourly_today") if isinstance(value.get("hourly_today"), list) else []
    hourly = [
        {"hour": index, **_series_metrics_dto(item)}
        for index, item in enumerate(hourly_raw[:24])
        if isinstance(item, dict)
    ]
    top = value.get("top_models") if isinstance(value.get("top_models"), list) else []
    return {
        "days": days,
        "top_models": [_safe_model(name) for name in top[:8]],
        "other_model": "Outros" if value.get("other_model") else None,
        "hourly_today": hourly,
        "window_days": 30,
    }


def _history_dto(value: dict) -> dict:
    result = _agy_dto(value)
    totals = value.get("totals")
    if isinstance(totals, dict):
        for field in ("input_tokens", "output_tokens"):
            if field in totals:
                result["totals"][field] = _count(totals[field])
    result["series"] = _series_dto(value.get("series"))
    observed = value.get("observed_at")
    if isinstance(observed, str) and len(observed) <= 64:
        try:
            parsed = datetime.fromisoformat(observed.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None and parsed <= datetime.now(UTC):
            result["observed_at"] = parsed.astimezone(UTC).isoformat()
    return result


class _OwnedSource:
    """One generation-fenced worker per source; never more than one active reader."""

    def __init__(
        self,
        source: str,
        reader,
        publish,
        interval: float = 60,
        identity_reader=None,
        observe_identity=None,
        monotonic=None,
        snapshot_epoch_reader=None,
        related_snapshot_epoch_reader=None,
        pass_explicit_refresh: bool = False,
    ):
        self.source = source
        self.reader = reader
        self.publish = publish
        self.identity_reader = identity_reader
        self.observe_identity = observe_identity
        self.interval = interval
        self.monotonic = monotonic or time.monotonic
        self.snapshot_epoch_reader = snapshot_epoch_reader
        self.related_snapshot_epoch_reader = related_snapshot_epoch_reader
        self.pass_explicit_refresh = pass_explicit_refresh
        self.condition = threading.Condition()
        self.enabled = False
        self.generation = 0
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()
        self.refresh_requested = False
        self.refresh_request_pending = False
        self.explicit_refresh_requested = False
        self.explicit_quota_refresh_requested = False
        self.refresh_scope: str | None = None
        self.rate_limited_until = 0.0
        self.next_read_at = 0.0
        self.read_inflight = False
        self.thread = threading.Thread(target=self._run, name=f"neuralmeter-{source}", daemon=False)

    def start(self) -> None:
        self.thread.start()

    def set_enabled(self, enabled: bool) -> int:
        return self.reconfigure(enabled)

    def reconfigure(
        self,
        enabled: bool,
        *,
        force: bool = False,
        explicit_refresh: bool = True,
        explicit_quota_refresh: bool = False,
        refresh_scope: str | None = None,
        preserve_pending_scopes: frozenset[str] | None = None,
        merge_scope: str | None = None,
    ) -> int:
        with self.condition:
            if self.enabled == enabled and not force:
                return self.generation
            pending_scopes = set()
            pending_explicit = False
            pending_explicit_quota = False
            if (
                enabled
                and preserve_pending_scopes is not None
                and self.refresh_requested
                and self.refresh_request_pending
            ):
                pending_scopes = self._scope_parts(self.refresh_scope).intersection(
                    preserve_pending_scopes
                )
                pending_explicit = self.explicit_refresh_requested
                pending_explicit_quota = (
                    self.explicit_quota_refresh_requested and "quota" in pending_scopes
                )
            self.generation += 1
            self.enabled = enabled
            self.cancel_event.set()
            if enabled:
                # New generation owns new event; old in-flight reader keeps cancelled event.
                self.cancel_event = threading.Event()
                self.refresh_requested = True
                if pending_scopes:
                    merged_scopes = pending_scopes | self._scope_parts(merge_scope)
                    self.refresh_request_pending = True
                    self.explicit_refresh_requested = pending_explicit or (
                        explicit_refresh and bool(self._scope_parts(merge_scope))
                    )
                    self.explicit_quota_refresh_requested = pending_explicit_quota or (
                        explicit_quota_refresh and "quota" in self._scope_parts(merge_scope)
                    )
                    self.refresh_scope = self._scope_name(merged_scopes)
                else:
                    self.refresh_request_pending = False
                    self.explicit_refresh_requested = explicit_refresh
                    self.explicit_quota_refresh_requested = (
                        explicit_quota_refresh and "quota" in self._scope_parts(refresh_scope)
                    )
                    self.refresh_scope = refresh_scope
            else:
                self.cancel_event.set()
                self.refresh_requested = False
                self.refresh_request_pending = False
                self.explicit_refresh_requested = False
                self.explicit_quota_refresh_requested = False
                self.refresh_scope = None
            generation = self.generation
            self.condition.notify_all()
        return generation

    def refresh(self) -> bool:
        return self.request_refresh() == "queued"

    def request_refresh(self, *, scope: str | None = None) -> str:
        with self.condition:
            if not self.enabled:
                return "not_authorized"
            if self.read_inflight or self.refresh_request_pending:
                return "in_progress"
            if self.monotonic() < max(self.rate_limited_until, self.next_read_at):
                return "cooldown"
            self.refresh_requested = True
            self.refresh_request_pending = True
            self.explicit_refresh_requested = True
            self.explicit_quota_refresh_requested = "quota" in self._scope_parts(scope)
            self.refresh_scope = scope
            self.condition.notify_all()
            return "queued"

    def current_generation(self) -> int:
        with self.condition:
            return self.generation

    def is_enabled(self) -> bool:
        with self.condition:
            return self.enabled

    def close(self) -> None:
        with self.condition:
            self.generation += 1
            self.enabled = False
            self.stop_event.set()
            self.cancel_event.set()
            self.refresh_requested = False
            self.refresh_request_pending = False
            self.explicit_refresh_requested = False
            self.explicit_quota_refresh_requested = False
            self.refresh_scope = None
            self.condition.notify_all()

    @staticmethod
    def _scope_parts(scope: str | None) -> set[str]:
        if scope == "both":
            return {"quota", "history"}
        if scope in {"quota", "history"}:
            return {scope}
        return set()

    @staticmethod
    def _scope_name(scopes: set[str]) -> str | None:
        if scopes == {"quota", "history"}:
            return "both"
        if scopes:
            return next(iter(scopes))
        return None

    def _run(self) -> None:
        while True:
            with self.condition:
                while True:
                    if self.stop_event.is_set():
                        return
                    if not self.enabled or not self.refresh_requested or self.read_inflight:
                        self.condition.wait()
                        continue
                    deadline = max(self.rate_limited_until, self.next_read_at)
                    remaining = deadline - self.monotonic()
                    if remaining > 0:
                        self.condition.wait(timeout=remaining)
                        continue
                    break
                generation = self.generation
                read_cancel_event = self.cancel_event
                self.refresh_requested = False
                explicit_refresh = self.explicit_refresh_requested
                self.explicit_refresh_requested = False
                explicit_quota_refresh = self.explicit_quota_refresh_requested
                self.explicit_quota_refresh_requested = False
                self.refresh_request_pending = False
                refresh_scope = self.refresh_scope
                self.refresh_scope = None
                self.read_inflight = True
                self.next_read_at = max(self.next_read_at, self.monotonic()) + self.interval
            identity_before: str | None = None
            identity_after: str | None = None
            identity_epoch = 0
            snapshot_epoch = None
            related_snapshot_epoch = None
            try:
                if self.snapshot_epoch_reader is not None:
                    snapshot_epoch = self.snapshot_epoch_reader()
                if self.related_snapshot_epoch_reader is not None:
                    related_snapshot_epoch = self.related_snapshot_epoch_reader()
                if self.identity_reader is not None:
                    identity_before = _private_fingerprint(self.identity_reader())
                    identity_epoch = self.observe_identity(self.source, identity_before, generation)
                    if identity_epoch is None:
                        continue
                result = (
                    self.reader(
                        read_cancel_event,
                        explicit_refresh=explicit_refresh,
                        explicit_quota_refresh=explicit_quota_refresh,
                        refresh_scope=refresh_scope,
                    )
                    if self.pass_explicit_refresh
                    else self.reader(read_cancel_event)
                )
                result_status = (
                    result.get("status")
                    if isinstance(result, dict)
                    else getattr(result, "status", None)
                )
                if result_status == "rate_limited":
                    delay = _bounded_retry_delay(getattr(result, "retry_after", None))
                    if delay is not None:
                        with self.condition:
                            self.rate_limited_until = max(
                                self.rate_limited_until, self.monotonic() + delay
                            )
                            self.condition.notify_all()
                dto = result
                if self.source == "claude":
                    dto = _claude_dto(result)
                elif self.source == "codex":
                    dto = _codex_dto(result)
                elif self.source == "antigravity":
                    if isinstance(result, _AntigravityRead):
                        dto = {}
                        if result.publish_quota and result.quota is not None:
                            dto["quota"] = _antigravity_dto(result.quota)
                        if result.publish_history:
                            dto["history"] = _history_dto(result.history)
                    else:
                        dto = _antigravity_dto(result)
                elif self.source in HISTORY_SOURCES:
                    dto = _history_dto(result)
                else:
                    dto = _agy_dto(result)
                with self.condition:
                    current = (
                        not self.stop_event.is_set()
                        and self.enabled
                        and self.generation == generation
                        and not read_cancel_event.is_set()
                    )
                if not current:
                    continue
                identity_after = identity_before
                if self.identity_reader is not None:
                    identity_after = _private_fingerprint(self.identity_reader())
                    after_epoch = self.observe_identity(self.source, identity_after, generation)
                    if after_epoch is None:
                        continue
                    if after_epoch != identity_epoch or identity_after != identity_before:
                        continue
                with self.condition:
                    current = (
                        not self.stop_event.is_set()
                        and self.enabled
                        and self.generation == generation
                        and not read_cancel_event.is_set()
                    )
                if current:
                    self.publish(
                        self.source,
                        _SourceRead(
                            dto,
                            identity_before,
                            identity_after,
                            _private_fingerprint(getattr(result, "identity", None)),
                            identity_epoch,
                            snapshot_epoch,
                            related_snapshot_epoch,
                            getattr(result, "quota_source", None),
                        ),
                        generation,
                    )
            except Exception:
                with self.condition:
                    should_report = (
                        not self.stop_event.is_set()
                        and self.enabled
                        and self.generation == generation
                        and not read_cancel_event.is_set()
                    )
                if should_report:
                    self.publish(
                        self.source,
                        _SourceRead(
                            {"status": "request_failed", "status_label": "Falha de consulta"},
                            identity_epoch=identity_epoch,
                            snapshot_epoch=snapshot_epoch,
                        ),
                        generation,
                    )
            finally:
                with self.condition:
                    self.read_inflight = False
                    if (
                        self.enabled
                        and self.generation == generation
                        and not self.stop_event.is_set()
                    ):
                        self.refresh_requested = True
                    self.condition.notify_all()


class _SourceService:
    def __init__(self, data_dir: Path, *, monotonic=None):
        self.data_dir = data_dir
        self.monotonic = monotonic or time.monotonic
        self.settings_lock = threading.RLock()
        self.snapshot_lock = threading.RLock()
        self.settings = load_settings(data_dir / "settings.json")
        self.displayed_sources = parse_displayed_sources(self.settings.get("displayed_sources"))
        self.snapshot = _new_snapshot()
        # Local discovery at startup is a file check only: is the official agy executable present?
        # agy is never run here (version and usage probes stay explicit user actions).
        self.snapshot["sources"]["antigravity"]["installed"] = _antigravity_executable_present()
        self.generations = {source: 0 for source in SOURCES}
        self.snapshot_epochs = {source: 0 for source in SOURCES}
        self.snapshot_observed_mono: dict[str, float | None] = {source: None for source in SOURCES}
        self.identity_epochs = {source: 0 for source in SOURCES}
        self.identity_baselines: dict[str, str | None] = {source: None for source in SOURCES}
        self.identity_initialized = {source: False for source in SOURCES}
        self.account_identities: dict[str, str | None] = {source: None for source in SOURCES}
        self.antigravity_quota_source: str | None = None
        self._agy_cli_quota_failure_blocked = False
        # Last explicit agy quota, in memory only; cleared on TTL, revoke or identity change.
        self.agy_cli_quota_expired = False
        self.agy_cli_last_observed_at: str | None = None
        self.identity_readers = self._identity_readers()
        antigravity_identity = self.identity_readers.get("antigravity")
        if antigravity_identity is not None:
            self.identity_readers["antigravity"] = lambda: (
                antigravity_identity() if self._agy_quota_authorized() else None
            )
        self.identity_stop = threading.Event()
        self.workers: dict[str, _OwnedSource] = {}
        self.closed = False
        self.identity_thread: threading.Thread | None = None
        readers = self._readers()
        # In-memory incremental history cursors owned by this service (never on disk).
        history_reader = readers.get("claude_history")
        self.history_cache = getattr(history_reader, "cache", None)
        if self.history_cache is None:
            self.history_cache = HistoryCache()
        for source in _WORKER_SOURCES:
            worker = _OwnedSource(
                source,
                self._antigravity_reader(readers) if source == "antigravity" else readers[source],
                self._publish,
                interval=SOURCE_POLL_INTERVAL_SECONDS,
                identity_reader=self.identity_readers.get(source),
                observe_identity=self._observe_identity,
                monotonic=self.monotonic,
                snapshot_epoch_reader=lambda name=source: self._read_snapshot_epoch(name),
                related_snapshot_epoch_reader=(
                    (lambda: self._read_snapshot_epoch("antigravity_cli"))
                    if source == "antigravity"
                    else None
                ),
                pass_explicit_refresh=source == "antigravity",
            )
            self.workers[source] = worker
        self.workers["antigravity_cli"] = self.workers["antigravity"]
        try:
            for worker in dict.fromkeys(self.workers.values()):
                worker.start()
            # Restore literal persisted opt-ins once, without rewriting settings.
            for source in CONSENT_KEYS:
                if source in {"antigravity", "antigravity_auto", "antigravity_cli"}:
                    continue
                if self._consent_enabled(source):
                    self.set_consent(source, True, persist=False)
            if self._agy_worker_authorized():
                with self.snapshot_lock:
                    for source in ("antigravity", "antigravity_cli"):
                        if not self._consent_enabled(source):
                            continue
                        current = self.snapshot["sources"][source]
                        current["consent"] = True
                        _clear_source_payload(current)
                        current.update(
                            {
                                "consent": True,
                                "status": "unknown",
                                "status_label": "Consultando fonte",
                                "auth_status": "unknown",
                            }
                        )
                generation = self.workers["antigravity"].reconfigure(
                    True, force=True, explicit_refresh=False
                )
                self.generations["antigravity"] = generation
                self.generations["antigravity_cli"] = generation
            self.identity_thread = threading.Thread(
                target=self._identity_monitor, name="neuralmeter-identity", daemon=False
            )
            self.identity_thread.start()
        except BaseException:
            self.closed = True
            self.identity_stop.set()
            for worker in dict.fromkeys(self.workers.values()):
                worker.close()
            for worker in dict.fromkeys(self.workers.values()):
                if worker.thread.ident is not None:
                    worker.thread.join()
            if self.identity_thread is not None and self.identity_thread.ident is not None:
                self.identity_thread.join()
            raise

    @staticmethod
    def _readers() -> dict[str, object]:
        from neuralmeter.antigravity import read_antigravity_quota
        from neuralmeter.antigravity_cli import read_antigravity_cli_quota
        from neuralmeter.antigravity_usage import read_antigravity_usage
        from neuralmeter.claude_cli import read_usage
        from neuralmeter.cli_history import HistoryCache, read_claude_history, read_codex_history
        from neuralmeter.codex_cli import read_codex_quota

        # One cache per service instance (_readers runs once per service); exposed on the
        # history readers so the service can discard it on revoke or shutdown.
        cache = HistoryCache()

        def claude(cancel):
            return read_usage(timeout=5, cancel_event=cancel)

        def codex(cancel):
            return read_codex_quota(cancel_event=cancel)

        def agy(cancel):
            return read_antigravity_usage(
                consent_granted=True,
                cancel_event=cancel,
            )

        def agy_quota(cancel):
            return read_antigravity_cli_quota(cancel_event=cancel)

        def antigravity(cancel):
            return read_antigravity_quota(cancel_event=cancel)

        def claude_history(cancel):
            return read_claude_history(consent_granted=True, cancel_event=cancel, cache=cache)

        def codex_history(cancel):
            return read_codex_history(consent_granted=True, cancel_event=cancel, cache=cache)

        claude_history.cache = cache
        codex_history.cache = cache

        return {
            "claude": claude,
            "codex": codex,
            "antigravity_cli": agy,
            "antigravity_cli_quota": agy_quota,
            "claude_history": claude_history,
            "codex_history": codex_history,
            "antigravity": antigravity,
        }

    def _agy_quota_authorized(self) -> bool:
        if "antigravity_auto_enabled" in self.settings:
            return self.settings.get("antigravity_auto_enabled") is True
        return self.settings.get("antigravity_enabled") is True

    def _agy_cli_quota_authorized(self) -> bool:
        return self.settings.get("antigravity_auto_enabled") is True

    def _agy_history_authorized(self) -> bool:
        return self.settings.get("antigravity_cli_usage_enabled") is True

    def _agy_worker_authorized(self) -> bool:
        return self._agy_quota_authorized() or self._agy_history_authorized()

    def _consent_enabled(self, source: str) -> bool:
        if source == "antigravity_auto":
            return self.settings.get("antigravity_auto_enabled") is True
        if source == "antigravity":
            return self._agy_quota_authorized()
        if source == "antigravity_cli":
            return self._agy_history_authorized()
        return self.settings.get(CONSENT_KEYS[source]) is True

    def _antigravity_reader(self, readers: dict[str, object]):
        def read(
            cancel_event,
            *,
            explicit_refresh: bool = False,
            explicit_quota_refresh: bool = False,
            refresh_scope: str | None = None,
        ):
            quota = None
            quota_source = None
            publish_quota = refresh_scope != "history"
            cli_cache_fresh = False
            explicit_cli_quota_retry = (
                refresh_scope != "history"
                and explicit_quota_refresh
                and self._agy_quota_authorized()
                and self._agy_cli_quota_authorized()
            )
            if explicit_cli_quota_retry:
                with self.snapshot_lock:
                    self._agy_cli_quota_failure_blocked = False
            quota_failure_blocked = False
            if refresh_scope != "history":
                with self.snapshot_lock:
                    cli_cache_fresh = (
                        self.antigravity_quota_source == "agy_cli"
                        and self.snapshot_observed_mono["antigravity"] is not None
                        and self.monotonic() - self.snapshot_observed_mono["antigravity"]
                        <= AGY_CLI_QUOTA_TTL_SECONDS
                    )
                    quota_failure_blocked = self._agy_cli_quota_failure_blocked
            try:
                if refresh_scope == "history":
                    pass
                elif not self._agy_quota_authorized():
                    quota = {"status": "consent_required"}
                elif quota_failure_blocked and not explicit_cli_quota_retry:
                    publish_quota = False
                elif explicit_quota_refresh:
                    if not self._agy_cli_quota_authorized():
                        quota = readers["antigravity"](cancel_event)
                        quota_source = "ide"
                    else:
                        try:
                            cli_quota = readers["antigravity_cli_quota"](cancel_event)
                        except Exception:
                            if not cancel_event.is_set():
                                with self.snapshot_lock:
                                    self._agy_cli_quota_failure_blocked = True
                            quota = {"status": "request_failed"}
                            quota_source = "agy_cli"
                        else:
                            cli_status = getattr(cli_quota, "status", "unknown")
                            usage_attempted = getattr(cli_quota, "usage_attempted", None)
                            safe_preusage_fallback = (
                                cli_status in {"cli_not_installed", "quota_unsupported"}
                                and usage_attempted is False
                                and not cancel_event.is_set()
                            )
                            if (
                                cli_status not in {"available", "cancelled"}
                                and not safe_preusage_fallback
                                and not cancel_event.is_set()
                            ):
                                with self.snapshot_lock:
                                    self._agy_cli_quota_failure_blocked = True
                            if cli_status == "available":
                                quota = cli_quota
                                quota_source = "agy_cli"
                            elif safe_preusage_fallback:
                                quota = readers["antigravity"](cancel_event)
                                quota_source = "ide"
                            else:
                                quota = cli_quota
                                quota_source = "agy_cli"
                elif cli_cache_fresh:
                    publish_quota = False
                else:
                    quota = readers["antigravity"](cancel_event)
                    quota_source = "ide"
            except Exception:
                quota = {"status": "request_failed"}
            read_history = refresh_scope != "quota"
            if read_history and self._agy_history_authorized() and not cancel_event.is_set():
                try:
                    history = readers["antigravity_cli"](cancel_event)
                except Exception:
                    history = {"status": "request_failed", "models": [], "periods": {}}
            elif read_history:
                history = {"status": "not_connected", "models": [], "periods": {}}
            else:
                history = {}
            return _AntigravityRead(
                quota,
                history,
                quota_source,
                publish_quota,
                read_history,
            )

        return read

    @staticmethod
    def _identity_readers() -> dict[str, object]:
        from neuralmeter.antigravity import antigravity_endpoint_identity
        from neuralmeter.claude_cli import credential_identity
        from neuralmeter.codex_cli import codex_auth_metadata_identity

        return {
            "claude": credential_identity,
            "codex": codex_auth_metadata_identity,
            "antigravity": antigravity_endpoint_identity,
        }

    def set_displayed_sources(self, updates: dict) -> dict:
        """Persist display preferences only. Consent, workers, readers and caches are untouched."""
        if not isinstance(updates, dict):
            raise ValueError("invalid displayed sources")
        with self.settings_lock:
            if self.closed:
                raise RuntimeError("service closed")
            from neuralmeter.ui.settings import update_settings as persist

            merged = {**self.displayed_sources, **updates}
            settings = persist(
                {"displayed_sources": parse_displayed_sources(merged)},
                self.data_dir / "settings.json",
            )
            self.settings = settings
            self.displayed_sources = parse_displayed_sources(settings.get("displayed_sources"))
            return dict(self.displayed_sources)

    def update_settings(self, updates: dict) -> dict:
        if not isinstance(updates, dict):
            raise ValueError("invalid settings update")
        with self.settings_lock:
            if self.closed:
                raise RuntimeError("service closed")
            from neuralmeter.ui.settings import update_settings

            previous = dict(self.settings)
            self.settings = update_settings(updates, self.data_dir / "settings.json")
            # Revoking one source's history consent discards only that source's cursors.
            # Unrelated settings (theme, position, other sources) never clear anything.
            for key, source in _HISTORY_CONSENT_SOURCES.items():
                if previous.get(key) is True and self.settings.get(key) is not True:
                    self.history_cache.clear(source)
            return dict(self.settings)

    def set_discovery_state(self, source: str, status: str, version: str | None = None) -> None:
        if source != "antigravity_cli" or status not in {
            "unknown",
            "cli_not_installed",
            "quota_unsupported",
            "quota_supported",
            "discovery_unavailable",
        }:
            raise ValueError("invalid discovery state")
        safe_version = (
            version
            if isinstance(version, str)
            and len(version) <= 64
            and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version)
            else None
        )
        with self.snapshot_lock:
            if self.closed:
                raise RuntimeError("service closed")
            installed = (
                status in {"quota_supported", "quota_unsupported"}
                if status in {"cli_not_installed", "quota_supported", "quota_unsupported"}
                else None
            )
            for source_id in (source, "antigravity"):
                current = self.snapshot["sources"][source_id]
                current["discovery_status"] = status
                current["version"] = safe_version
                current["installed"] = installed

    def _read_snapshot_epoch(self, source: str) -> int:
        with self.snapshot_lock:
            return self.snapshot_epochs[source]

    def _source_ttl(self, source: str) -> float:
        """Explicit agy quota has its own TTL; every other source keeps the default."""
        if source == "antigravity" and self.antigravity_quota_source == "agy_cli":
            return AGY_CLI_QUOTA_TTL_SECONDS
        return SOURCE_SNAPSHOT_TTL_SECONDS

    def _drop_passed_agy_resets(self, now: datetime) -> bool:
        """Remove agy windows whose reset_time already passed. True when nothing usable remains."""
        current = self.snapshot["sources"]["antigravity"]
        changed = False
        for collection in ("quotas", "buckets"):
            items = current.get(collection)
            if not isinstance(items, list):
                continue
            kept = [
                item
                for item in items
                if not (
                    isinstance(item, dict)
                    and (
                        item.get("reset_state") == "expired"
                        or _valid_quota_reset(item.get("reset_at"), now)[1]
                    )
                )
            ]
            if len(kept) != len(items):
                current[collection] = kept
                changed = True
        if not changed:
            return False
        if not current.get("quotas") and not current.get("buckets"):
            self._clear_expired_source("antigravity")
            return True
        self.snapshot_epochs["antigravity"] += 1
        return False

    def _forget_agy_cli_quota(self) -> None:
        """Revocation or identity change: drop the explicit agy quota memory entirely."""
        self.agy_cli_quota_expired = False
        self.agy_cli_last_observed_at = None

    def _clear_expired_source(self, source: str) -> None:
        current = self.snapshot["sources"][source]
        if source == "antigravity" and self.antigravity_quota_source == "agy_cli":
            # TTL ended an explicit agy quota: keep the card honest ("expired, refresh"), not blank.
            self.agy_cli_quota_expired = True
        _clear_source_payload(current)
        current.update(
            {
                "status": "unknown",
                "status_label": _status_label("unknown"),
                "auth_status": "unknown",
            }
        )
        self.snapshot_observed_mono[source] = None
        self.snapshot_epochs[source] += 1
        if source == "antigravity":
            self.antigravity_quota_source = None
            if self.agy_cli_quota_expired:
                current["status_label"] = AGY_CLI_QUOTA_GONE_LABEL
            current["cli_quota_last_observed_at"] = self.agy_cli_last_observed_at
            current["refresh_available"] = True

    def _observe_identity(self, source: str, identity: str | None, generation: int) -> int | None:
        worker = self.workers[source]
        with worker.condition:
            if not worker.enabled or worker.generation != generation:
                return None
        with self.snapshot_lock:
            if self.closed or self.generations[source] != generation:
                return None
            changed = self.identity_initialized[source] and (
                self.identity_baselines[source] != identity
            )
            if not self.identity_initialized[source]:
                self.identity_initialized[source] = True
            if changed:
                self.identity_epochs[source] += 1
                self.identity_baselines[source] = identity
                self.account_identities[source] = None
                current = self.snapshot["sources"][source]
                preserve_cli_quota = (
                    source == "antigravity" and self.antigravity_quota_source == "agy_cli"
                )
                if not preserve_cli_quota:
                    if source == "antigravity":
                        self._forget_agy_cli_quota()
                    _clear_source_payload(current)
                    current.update(
                        {
                            "status": "unknown",
                            "status_label": "Identidade da sessão alterada",
                            "auth_status": "unknown",
                        }
                    )
                    self.snapshot_observed_mono[source] = None
                    self.snapshot_epochs[source] += 1
                if source == "antigravity":
                    generation = worker.reconfigure(
                        True,
                        force=True,
                        explicit_refresh=False,
                        refresh_scope=None,
                    )
                    self.generations["antigravity"] = generation
                    self.generations["antigravity_cli"] = generation
                    return None
            else:
                self.identity_baselines[source] = identity
            return self.identity_epochs[source]

    def _identity_monitor(self) -> None:
        while not self.identity_stop.wait(2.5):
            for source, getter in self.identity_readers.items():
                worker = self.workers[source]
                with worker.condition:
                    enabled, generation = worker.enabled, worker.generation
                if not enabled:
                    continue
                try:
                    identity = _private_fingerprint(getter())
                except Exception:
                    identity = None
                self._observe_identity(source, identity, generation)

    def _publish(self, source: str, result: object, generation: int) -> None:
        read = result if isinstance(result, _SourceRead) else _SourceRead(result)
        dto = read.value
        if not isinstance(dto, dict):
            return
        history_dto = None
        if source == "antigravity":
            history_dto = dto.get("history")
            if "quota" in dto:
                dto = dict(dto["quota"])
                dto["consent"] = self._agy_quota_authorized()
            else:
                dto = None
                if not isinstance(history_dto, dict):
                    return
        worker = self.workers[source]
        with worker.condition:
            current_worker = worker.enabled and worker.generation == generation
        if not current_worker:
            return
        with self.snapshot_lock:
            if (
                source == "antigravity"
                and read.related_snapshot_epoch is not None
                and read.related_snapshot_epoch != self.snapshot_epochs["antigravity_cli"]
            ):
                history_dto = None
            if (
                self.closed
                or self.generations[source] != generation
                or read.identity_epoch != self.identity_epochs[source]
                or (
                    read.snapshot_epoch is not None
                    and read.snapshot_epoch != self.snapshot_epochs[source]
                )
            ):
                return
            if dto is not None:
                if read.account_identity is not None:
                    previous_identity = self.account_identities[source]
                    if previous_identity is not None and previous_identity != read.account_identity:
                        preserve_cli_quota = (
                            source == "antigravity" and self.antigravity_quota_source == "agy_cli"
                        )
                        if not preserve_cli_quota:
                            current = self.snapshot["sources"][source]
                            if source == "antigravity":
                                self._forget_agy_cli_quota()
                            _clear_source_payload(current)
                            current.update(
                                {
                                    "status": "unknown",
                                    "status_label": _status_label("unknown"),
                                    "auth_status": "unknown",
                                }
                            )
                            if source == "antigravity":
                                self.antigravity_quota_source = None
                    self.account_identities[source] = read.account_identity
                if dto.get("status") == "identity_changed":
                    _clear_source_payload(self.snapshot["sources"][source])
                    if source == "antigravity":
                        self.antigravity_quota_source = None
                    dto = {
                        **dto,
                        **_empty_source_payload(),
                        "auth_status": "unknown",
                    }
                    self.snapshot_observed_mono[source] = None
                if _sanitize_quota_metrics(dto, datetime.now(UTC)):
                    self.snapshot_epochs[source] += 1
                data_status = dto.get("status") in (
                    {"available", "partial"}
                    if source == "antigravity_cli" or source in HISTORY_SOURCES
                    else {"available"}
                )
                observed_text = dto.get("observed_at")
                if source != "antigravity_cli":
                    try:
                        observed_dt = datetime.fromisoformat(observed_text.replace("Z", "+00:00"))
                        data_status = data_status and observed_dt.tzinfo is not None
                    except (AttributeError, ValueError):
                        data_status = False
                if not data_status:
                    if source == "antigravity" and self.antigravity_quota_source == "agy_cli":
                        # The automatic (IDE) cycle runs only once the explicit agy quota is stale
                        # or failed: remember that, so the card says so instead of going blank.
                        self.agy_cli_quota_expired = True
                    _clear_source_payload(self.snapshot["sources"][source])
                    dto = {
                        **dto,
                        **_empty_source_payload(),
                    }
                    if not isinstance(dto.get("auth_status"), str):
                        dto["auth_status"] = "unknown"
                    if source != "antigravity_cli" and dto.get("status") == "available":
                        dto["status"] = "unknown"
                        dto["status_label"] = _status_label("unknown")
                    self.snapshot_observed_mono[source] = None
                    if source == "antigravity":
                        self.antigravity_quota_source = None
                elif dto.get("status") not in {"unknown", "identity_changed"}:
                    self.snapshot_observed_mono[source] = self.monotonic()
                    if source == "antigravity":
                        self.antigravity_quota_source = read.quota_source or "ide"
                if source == "antigravity" and dto.get("installed") is False:
                    # IDE absence says nothing about the agy CLI: re-check the official file on
                    # each cycle (a cheap existence check; agy is never executed here).
                    dto = {**dto, "installed": _antigravity_executable_present()}
                self.snapshot["sources"][source].update(dto)
                if source == "antigravity":
                    current = self.snapshot["sources"][source]
                    cli_available = (
                        read.quota_source == "agy_cli" and current.get("status") == "available"
                    )
                    if cli_available:
                        # Explicit agy success: remember it until TTL/revoke/identity change.
                        self.agy_cli_quota_expired = False
                        self.agy_cli_last_observed_at = current.get("observed_at")
                    elif self.agy_cli_quota_expired and current.get("status") != "available":
                        # IDE/automatic cycles must not erase the explicit agy state silently.
                        current["status_label"] = AGY_CLI_QUOTA_GONE_LABEL
                    current["cli_quota_last_observed_at"] = self.agy_cli_last_observed_at
                    current["refresh_available"] = not cli_available
            if isinstance(history_dto, dict):
                history_source = "antigravity_cli"
                history_source_dto = dict(history_dto)
                history_source_dto["consent"] = self._agy_history_authorized()
                history_data = history_source_dto.get("status") in {"available", "partial"}
                observed_text = history_source_dto.get("observed_at")
                if observed_text is not None:
                    try:
                        observed_dt = datetime.fromisoformat(observed_text.replace("Z", "+00:00"))
                        history_data = (
                            history_data
                            and observed_dt.tzinfo is not None
                            and observed_dt <= datetime.now(UTC)
                        )
                    except (AttributeError, ValueError):
                        history_data = False
                if not history_data:
                    _clear_source_payload(self.snapshot["sources"][history_source])
                    history_source_dto = {
                        **history_source_dto,
                        **_empty_source_payload(),
                    }
                    if not isinstance(history_source_dto.get("auth_status"), str):
                        history_source_dto["auth_status"] = "unknown"
                    self.snapshot_observed_mono[history_source] = None
                else:
                    self.snapshot_observed_mono[history_source] = self.monotonic()
                self.snapshot["sources"][history_source].update(history_source_dto)

    def set_consent(self, source: str, enabled: bool, persist: bool = True) -> None:
        if source not in CONSENT_KEYS or type(enabled) is not bool:
            raise ValueError("invalid consent")
        with self.settings_lock:
            if self.closed:
                raise RuntimeError("service closed")
            if source in {"antigravity", "antigravity_cli", "antigravity_auto"}:
                if source == "antigravity" and "antigravity_auto_enabled" in self.settings:
                    raise RuntimeError("Antigravity legacy consent replaced")
                updates = (
                    {
                        "antigravity_auto_enabled": enabled,
                        "antigravity_enabled": enabled,
                    }
                    if source == "antigravity_auto"
                    else {CONSENT_KEYS[source]: enabled}
                )
                currently_enabled = self._consent_enabled(source)
                settings_changed = any(
                    self.settings.get(key) is not value for key, value in updates.items()
                )
                if persist and settings_changed:
                    from neuralmeter.ui.settings import update_settings

                    self.settings = update_settings(updates, self.data_dir / "settings.json")
                worker = self.workers["antigravity"]
                if (
                    currently_enabled == enabled
                    and worker.is_enabled() == self._agy_worker_authorized()
                    and not settings_changed
                ):
                    return
                worker_enabled = self._agy_worker_authorized()
                with self.snapshot_lock:
                    if source == "antigravity_auto":
                        targets = ("antigravity",)
                    else:
                        targets = (source,)
                    for target in targets:
                        consent = self._consent_enabled(target)
                        current = self.snapshot["sources"][target]
                        current["consent"] = consent
                        if not consent:
                            clear = _new_snapshot()["sources"][target]
                            clear.update(
                                {
                                    "consent": False,
                                    "status": "not_connected",
                                    "status_label": _status_label("not_connected"),
                                }
                            )
                            self.snapshot["sources"][target] = clear
                            self.snapshot_observed_mono[target] = None
                            if target == "antigravity":
                                self.antigravity_quota_source = None
                                self._forget_agy_cli_quota()
                        else:
                            _clear_source_payload(current)
                            current.update(
                                {
                                    "consent": True,
                                    "status": "unknown",
                                    "status_label": "Consultando fonte",
                                    "auth_status": "unknown",
                                }
                            )
                    generation = worker.reconfigure(
                        worker_enabled,
                        force=True,
                        explicit_refresh=(
                            source in {"antigravity", "antigravity_auto"} and enabled and persist
                        ),
                        explicit_quota_refresh=(
                            source in {"antigravity", "antigravity_auto"} and enabled and persist
                        ),
                        refresh_scope=(
                            "history"
                            if source == "antigravity_cli"
                            or (
                                source == "antigravity_auto"
                                and not enabled
                                and self._agy_history_authorized()
                            )
                            else "quota"
                        ),
                        preserve_pending_scopes=frozenset(
                            ({"quota"} if self._agy_quota_authorized() else set())
                            | ({"history"} if self._agy_history_authorized() else set())
                        ),
                        merge_scope=(
                            "quota"
                            if source in {"antigravity", "antigravity_auto"} and enabled and persist
                            else "history"
                            if source == "antigravity_cli" and enabled
                            else None
                        ),
                    )
                    self.generations["antigravity"] = generation
                    self.generations["antigravity_cli"] = generation
                return
            worker = self.workers[source]
            currently_enabled = self._consent_enabled(source)
            with worker.condition:
                runtime_enabled = worker.enabled
            if currently_enabled == enabled and runtime_enabled == enabled:
                return
            if persist and currently_enabled != enabled:
                from neuralmeter.ui.settings import update_settings

                self.settings = update_settings(
                    {CONSENT_KEYS[source]: enabled}, self.data_dir / "settings.json"
                )
            worker_generation = worker.current_generation()
            changing_runtime = runtime_enabled != enabled
            generation = worker_generation + 1 if changing_runtime else worker_generation
            with self.snapshot_lock:
                self.generations[source] = generation
                if enabled:
                    current = self.snapshot["sources"][source]
                    current["consent"] = True
                    if changing_runtime:
                        _clear_source_payload(current)
                        current.update(
                            {
                                "status": "unknown",
                                "status_label": "Consultando fonte",
                                "auth_status": "unknown",
                            }
                        )
                else:
                    clear = _new_snapshot()["sources"][source]
                    clear.update(
                        {
                            "consent": False,
                            "status": "not_connected",
                            "status_label": "Opt-in desativado",
                        }
                    )
                    self.snapshot["sources"][source] = clear
                    self.snapshot_observed_mono[source] = None
            worker_generation = (
                worker.set_enabled(enabled) if changing_runtime else worker_generation
            )
            if worker_generation != generation:
                raise RuntimeError("collector generation changed unexpectedly")

    def refresh(self, source: str) -> bool:
        if source == "all":
            outcomes = self.request_refresh_many(SOURCES)
        else:
            outcomes = {source: self.request_refresh(source)}
        return any(outcome == "queued" for outcome in outcomes.values())

    def request_refresh(self, source: str) -> str:
        return self.request_refresh_many((source,)).get(source, "not_authorized")

    def request_refresh_many(self, sources) -> dict[str, str]:
        requested = (sources,) if isinstance(sources, str) else tuple(dict.fromkeys(sources))
        outcomes = {source: "not_authorized" for source in requested}
        grouped: dict[_OwnedSource, list[str]] = {}
        with self.settings_lock:
            for source in requested:
                if source not in SOURCES or not self._consent_enabled(source):
                    continue
                grouped.setdefault(self.workers[source], []).append(source)
            for worker, authorized_sources in grouped.items():
                if worker is self.workers["antigravity"]:
                    scopes = {
                        "quota" if source == "antigravity" else "history"
                        for source in authorized_sources
                    }
                    scope = "both" if len(scopes) > 1 else next(iter(scopes))
                else:
                    scope = None
                outcome = worker.request_refresh(scope=scope)
                outcomes.update({source: outcome for source in authorized_sources})
        return outcomes

    def get_snapshot(self) -> dict:
        with self.settings_lock:
            with self.snapshot_lock:
                now = self.monotonic()
                wall_now = datetime.now(UTC)
                for source in SOURCES:
                    if source == "antigravity" and self.antigravity_quota_source == "agy_cli":
                        if self._drop_passed_agy_resets(wall_now):
                            continue
                    observed = self.snapshot_observed_mono[source]
                    if observed is not None and now - observed > self._source_ttl(source):
                        self._clear_expired_source(source)
                        continue
                    current = self.snapshot["sources"][source]
                    if _sanitize_quota_metrics(current, wall_now):
                        self.snapshot_epochs[source] += 1
                result = json.loads(json.dumps(self.snapshot, ensure_ascii=False))
                result["displayed_sources"] = dict(self.displayed_sources)
            for source in SOURCES:
                consent = self._consent_enabled(source)
                result["sources"][source]["consent"] = consent
            return result

    def close(self) -> None:
        with self.settings_lock:
            if self.closed:
                return
            self.closed = True
            self.identity_stop.set()
            for worker in dict.fromkeys(self.workers.values()):
                worker.close()
        for worker in dict.fromkeys(self.workers.values()):
            worker.thread.join()
        if self.identity_thread is not None and self.identity_thread.ident is not None:
            self.identity_thread.join()
        self.history_cache.clear()


LocalSourceService = _SourceService


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, port: int, service: _SourceService):
        self.service = service
        self.csrf = secrets.token_urlsafe(32)
        self.shutdown_requested = threading.Event()
        self._request_slots = threading.BoundedSemaphore(16)
        super().__init__(("127.0.0.1", port), _Handler)
        self.timeout = 1

    def process_request(self, request, client_address) -> None:
        if not self._request_slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _send(self, status: int, content_type: str, body: bytes, cookie: bool = False) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
            )
            if cookie:
                cookie_value = (
                    f"nm_session={self.server.csrf}; HttpOnly; SameSite=Strict; "
                    "Path=/; Max-Age=43200"
                )
                self.send_header("Set-Cookie", cookie_value)
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # The client closed the socket before the response was delivered (navigation or a
            # cancelled fetch). That is the client's choice, not a server fault: stay silent.
            self.close_connection = True

    def _trusted(self, *, mutation: bool = False) -> bool:
        expected_host = f"127.0.0.1:{self.server.server_port}"
        expected_origin = f"http://{expected_host}"
        if self.headers.get("Host", "") != expected_host:
            return False
        origin = self.headers.get("Origin")
        if mutation:
            if origin != expected_origin:
                return False
        elif origin is not None and origin != expected_origin:
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site", "same-origin")
        if mutation and fetch_site != "same-origin":
            return False
        if fetch_site == "cross-site":
            return False
        return fetch_site != "none" or (not mutation and origin is None)

    def _session(self) -> bool:
        cookie = self.headers.get("Cookie", "")
        return any(part.strip() == f"nm_session={self.server.csrf}" for part in cookie.split(";"))

    def _json(self, status: int, payload: dict, cookie: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, "application/json; charset=utf-8", body, cookie)

    def do_GET(self) -> None:
        lengths = self.headers.get_all("Content-Length", [])
        transfer_encodings = self.headers.get_all("Transfer-Encoding", [])
        if lengths or transfer_encodings:
            self.close_connection = True
            return self._send(400, "text/plain; charset=utf-8", b"invalid framing")
        if not self._trusted():
            return self._send(403, "text/plain; charset=utf-8", b"forbidden")
        if not self.path.startswith("/") or self.path.startswith("//"):
            return self._send(400, "text/plain; charset=utf-8", b"bad request")
        path = urlsplit(self.path).path
        if path in _STATIC_BYTES:
            body, kind = _STATIC_BYTES[path]
            return self._send(200, kind, body)
        if path.startswith("/assets/icons/"):
            name = path.removeprefix("/assets/icons/").removesuffix(".svg")
            if name in _ICONS and path == f"/assets/icons/{name}.svg":
                return self._send(200, "image/svg+xml; charset=utf-8", _ICONS[name])
        if path == "/api/bootstrap":
            return self._json(200, {"csrf": self.server.csrf}, cookie=True)
        if path == "/api/snapshot":
            return self._json(200, self.server.service.get_snapshot())
        return self._send(404, "text/plain; charset=utf-8", b"not found")

    def do_POST(self) -> None:
        lengths = self.headers.get_all("Content-Length", [])
        transfer_encodings = self.headers.get_all("Transfer-Encoding", [])
        if transfer_encodings or len(lengths) != 1:
            self.close_connection = True
            return self._send(400, "text/plain; charset=utf-8", b"invalid framing")
        raw_length = lengths[0]
        if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 5:
            self.close_connection = True
            return self._send(400, "text/plain; charset=utf-8", b"invalid framing")
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1:
            return self._send(415, "text/plain; charset=utf-8", b"unsupported")
        content_type_parts = [part.strip().lower() for part in content_types[0].split(";")]
        if (
            content_type_parts[0] != "application/json"
            or len(content_type_parts) > 2
            or any(
                part not in {"charset=utf-8", 'charset="utf-8"'} for part in content_type_parts[1:]
            )
        ):
            return self._send(415, "text/plain; charset=utf-8", b"unsupported")
        length = int(raw_length)
        if length < 0 or length > 8192:
            self.close_connection = True
            return self._send(413, "text/plain; charset=utf-8", b"invalid body")
        if not self._trusted(mutation=True) or not self._session():
            self.close_connection = True
            return self._send(403, "text/plain; charset=utf-8", b"forbidden")
        if not hmac.compare_digest(self.headers.get("X-NeuralMeter-CSRF", ""), self.server.csrf):
            self.close_connection = True
            return self._send(403, "text/plain; charset=utf-8", b"forbidden")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                return self._send(400, "text/plain; charset=utf-8", b"invalid body")
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, OSError, UnicodeDecodeError, RecursionError):
            return self._send(400, "text/plain; charset=utf-8", b"invalid body")
        if not isinstance(payload, dict) or len(payload) > 4:
            return self._send(400, "text/plain; charset=utf-8", b"invalid body")
        path = urlsplit(self.path).path
        if path == "/api/consent":
            source, enabled = payload.get("source"), payload.get("enabled")
            if (
                not isinstance(source, str)
                or source not in CONSENT_KEYS
                or type(enabled) is not bool
                or set(payload) != {"source", "enabled"}
            ):
                return self._send(400, "text/plain; charset=utf-8", b"invalid consent")
            try:
                self.server.service.set_consent(source, enabled)
            except (OSError, RuntimeError):
                return self._send(500, "text/plain; charset=utf-8", b"operation failed")
            return self._json(200, {"ok": True})
        if path == "/api/preferences":
            displayed = payload.get("displayed_sources")
            if (
                set(payload) != {"displayed_sources"}
                or not isinstance(displayed, dict)
                or not displayed
                or any(
                    key not in DISPLAYED_SOURCE_IDS or type(value) is not bool
                    for key, value in displayed.items()
                )
            ):
                return self._send(400, "text/plain; charset=utf-8", b"invalid preferences")
            try:
                saved = self.server.service.set_displayed_sources(displayed)
            except (OSError, RuntimeError, ValueError):
                return self._send(500, "text/plain; charset=utf-8", b"operation failed")
            return self._json(200, {"displayed_sources": saved})
        if path == "/api/refresh":
            source = payload.get("source")
            if source not in (*SOURCES, "all") or set(payload) != {"source"}:
                return self._send(400, "text/plain; charset=utf-8", b"invalid source")
            outcomes = (
                self.server.service.request_refresh_many(SOURCES)
                if source == "all"
                else {source: self.server.service.request_refresh(source)}
            )
            accepted = any(outcome == "queued" for outcome in outcomes.values())
            if accepted:
                return self._json(200, {"accepted": True})
            reason = (
                "cooldown"
                if any(outcome in {"cooldown", "in_progress"} for outcome in outcomes.values())
                else "not_opted_in"
            )
            return self._json(200, {"accepted": False, "reason": reason})
        if path == "/api/shutdown":
            if payload or self.path != "/api/shutdown":
                return self._send(400, "text/plain; charset=utf-8", b"invalid request")
            self.server.shutdown_requested.set()
            return self._json(200, {"ok": True})
        return self._send(404, "text/plain; charset=utf-8", b"not found")

    def do_OPTIONS(self) -> None:
        if self.headers.get_all("Content-Length", []) or self.headers.get_all(
            "Transfer-Encoding", []
        ):
            self.close_connection = True
            return self._send(400, "text/plain; charset=utf-8", b"invalid framing")
        if not self._trusted(mutation=True) or not self._session():
            return self._send(403, "text/plain; charset=utf-8", b"forbidden")
        if not hmac.compare_digest(self.headers.get("X-NeuralMeter-CSRF", ""), self.server.csrf):
            return self._send(403, "text/plain; charset=utf-8", b"forbidden")
        self.send_response(405)
        self.send_header("Allow", "GET, POST")
        self.send_header("Content-Length", "0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.end_headers()


class LocalDashboard:
    """Owns loopback server; owns shared source service only when created internally."""

    def __init__(
        self,
        port: int = 8766,
        data_dir: Path | None = None,
        service: _SourceService | None = None,
        owns_service: bool | None = None,
    ):
        self.data_dir = data_dir or (service.data_dir if service is not None else get_data_dir())
        self.service = service or _SourceService(self.data_dir)
        self._owns_service = service is None if owns_service is None else bool(owns_service)
        self._close_lock = threading.Lock()
        self._closed = False
        try:
            self.server = _Server(port, self.service)
        except OSError:
            if self._owns_service:
                self.service.close()
            raise
        self.thread = threading.Thread(
            target=self.server.serve_forever, name="neuralmeter-web", daemon=False
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/"

    def start(self, open_browser: bool = True) -> None:
        self.thread.start()
        if open_browser:
            webbrowser.open(self.url)

    def wait_for_shutdown(self) -> None:
        self.server.shutdown_requested.wait()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        if self.thread.is_alive():
            self.server.shutdown()
            self.thread.join()
        self.server.server_close()
        if self._owns_service:
            self.service.close()
