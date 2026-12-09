"""Preferencias da UI em settings.json (escrita atomica, sem Qt)."""

import json
import math
import os
import re
import secrets
import string
import threading
from datetime import timedelta
from pathlib import Path

from neuralmeter.config import get_data_dir
from neuralmeter.engine import DEFAULT_WEIGHT_PARAMS, ModelLimit, WeightParams
from neuralmeter.privacy import PrivacySettings, clamp_retention_days

DEFAULTS: dict = {"hud_pos": None, "opacity": 100, "compact": False, "click_through": False}

QUOTA_VISIBILITY_DEFAULTS = {
    "claude_cli_5h": True,
    "claude_cli_weekly": True,
    "codex_cli_primary": True,
    "codex_cli_secondary": True,
    "antigravity": True,
}
DISPLAYED_SOURCE_IDS = ("claude", "codex", "antigravity")


def parse_displayed_sources(raw) -> dict[str, bool]:
    """Visual preference only: which provider cards to show. Missing/invalid -> shown.

    Hiding a source never revokes consent, stops collection or clears data.
    """
    raw = raw if isinstance(raw, dict) else {}
    return {
        source: raw[source] if isinstance(raw.get(source), bool) else True
        for source in DISPLAYED_SOURCE_IDS
    }


MAX_QUOTA_OVERRIDES = 256
MAX_SETTINGS_BYTES = 64 * 1024
QUOTA_DYNAMIC_KEY_PATTERN = re.compile(r"(?:codex_cli|antigravity)_[a-z0-9_-]{1,128}")
_SETTINGS_LOCK = threading.RLock()


class SettingsFileError(OSError):
    """Existing settings cannot be safely merged or persisted."""


def normalize_hud_position(value) -> list[int] | None:
    """Validate persisted coordinates against Qt's signed integer point domain."""
    if value is None:
        return None
    if type(value) not in (list, tuple) or len(value) != 2:
        raise SettingsFileError("settings hud_pos is invalid")
    normalized = []
    for coordinate in value:
        if type(coordinate) not in (int, float):
            raise SettingsFileError("settings hud_pos is invalid")
        if isinstance(coordinate, float) and not math.isfinite(coordinate):
            raise SettingsFileError("settings hud_pos is invalid")
        if coordinate < -(2**31) or coordinate > 2**31 - 1:
            raise SettingsFileError("settings hud_pos is invalid")
        normalized.append(int(coordinate))
    return normalized


def parse_quota_visibility(raw) -> dict[str, bool]:
    """Whitelist stable quota display IDs; invalid/missing values use safe defaults."""
    raw = raw if isinstance(raw, dict) else {}
    values = {
        key: raw[key] if isinstance(raw.get(key), bool) else default
        for key, default in QUOTA_VISIBILITY_DEFAULTS.items()
    }
    dynamic_count = 0
    for key, value in raw.items():
        if (
            key not in values
            and isinstance(key, str)
            and QUOTA_DYNAMIC_KEY_PATTERN.fullmatch(key)
            and isinstance(value, bool)
        ):
            if dynamic_count < MAX_QUOTA_OVERRIDES:
                values[key] = value
                dynamic_count += 1
    return values


def migrate_cli_quota_visibility(settings: dict) -> bool:
    """Record CLI-only UI migration; never infer intent from a legacy Web selection."""
    if settings.get("cli_only_visibility_migrated") is True:
        return False
    settings["cli_only_visibility_migrated"] = True
    return True


OPACITY_PRESETS = (20, 40, 60, 80, 100)


def clamp_opacity(v) -> int:
    """Opacidade em % inteiro no intervalo [20, 100]; invalido -> 100."""
    if isinstance(v, bool) or v is None:
        return 100
    try:
        n = round(float(v))
    except (TypeError, ValueError, OverflowError):
        return 100
    return max(20, min(100, n))


def parse_model_limits(raw) -> dict[str, ModelLimit]:
    """settings['chatgpt_model_limits'] -> {modelo_minusculo: ModelLimit}; invalidos ignorados."""
    out: dict[str, ModelLimit] = {}
    if not isinstance(raw, dict):
        return out
    for key, val in raw.items():
        if not isinstance(key, str) or not key.strip() or not isinstance(val, dict):
            continue
        hours = val.get("window_hours")
        units = val.get("max_units")
        if isinstance(hours, bool) or hours not in (3, 5):
            continue
        if isinstance(units, bool) or not isinstance(units, int | float):
            continue
        if not (0 < units < float("inf")):
            continue
        out[key.strip().lower()] = ModelLimit(timedelta(hours=int(hours)), float(units))
    return out


def _num(v, default, *, lo: float, hi: float, lo_open: bool = False):
    if isinstance(v, bool) or not isinstance(v, int | float):
        return default
    if v != v or v > hi or v < lo or (lo_open and v == lo):
        return default
    return v


def parse_weight_params(raw) -> WeightParams:
    """settings['claude_weight'] -> WeightParams; campo invalido -> default daquele campo.

    PREMISSA peso Claude (progress.md Decisoes, 2026-11-10)."""
    d = DEFAULT_WEIGHT_PARAMS
    if not isinstance(raw, dict):
        return d
    return WeightParams(
        base_chars=_num(raw.get("base_chars"), d.base_chars, lo=0, hi=10_000_000),
        step_chars=_num(raw.get("step_chars"), d.step_chars, lo=0, hi=10_000_000, lo_open=True),
        max_weight=_num(raw.get("max_weight"), d.max_weight, lo=1, hi=1000),
    )


def parse_privacy_settings(settings) -> PrivacySettings:
    """settings['privacy'] + settings['privacy_salt'] -> PrivacySettings; invalido -> default."""
    raw = settings.get("privacy") if isinstance(settings, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    flag = raw.get("hash_conversation_ids")
    salt = settings.get("privacy_salt") if isinstance(settings, dict) else None
    return PrivacySettings(
        hash_conversation_ids=flag if isinstance(flag, bool) else True,
        retention_days=clamp_retention_days(raw.get("retention_days")),
        salt=salt if isinstance(salt, str) else "",
    )


def ensure_privacy_salt(settings: dict) -> bool:
    """Garante settings['privacy_salt'] (hex de 32 chars). True se mudou (chamador salva)."""
    salt = settings.get("privacy_salt")
    if isinstance(salt, str) and len(salt) == 32 and all(c in string.hexdigits for c in salt):
        return False
    settings["privacy_salt"] = secrets.token_hex(16)
    return True


def settings_path() -> Path:
    return get_data_dir() / "settings.json"


def load_settings(path: Path | None = None) -> dict:
    path = path or settings_path()
    with _SETTINGS_LOCK:
        data = dict(DEFAULTS)
        try:
            with path.open("rb") as stream:
                payload = stream.read(MAX_SETTINGS_BYTES + 1)
            if len(payload) > MAX_SETTINGS_BYTES:
                return data
            raw = json.loads(payload.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            return data
        if isinstance(raw, dict):
            data.update(raw)
        return data


def _serialize_settings(data: dict) -> str:
    try:
        out = dict(data)
        if "hud_pos" in out:
            out["hud_pos"] = normalize_hud_position(out["hud_pos"])
        return json.dumps(out, indent=2, ensure_ascii=False)
    except SettingsFileError:
        raise
    except (TypeError, ValueError, IndexError, OverflowError, RecursionError) as exc:
        raise SettingsFileError("settings cannot be serialized") from exc


def save_settings(data: dict, path: Path | None = None) -> None:
    path = path or settings_path()
    with _SETTINGS_LOCK:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_serialize_settings(data), encoding="utf-8")
        os.replace(tmp, path)


def _load_settings_for_update(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            payload = stream.read(MAX_SETTINGS_BYTES + 1)
    except FileNotFoundError:
        return dict(DEFAULTS)
    except OSError as exc:
        raise SettingsFileError("settings file cannot be read") from exc
    if len(payload) > MAX_SETTINGS_BYTES:
        raise SettingsFileError("settings file exceeds size limit")
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SettingsFileError("settings file is invalid") from exc
    if not isinstance(raw, dict):
        raise SettingsFileError("settings file must contain an object")
    data = dict(DEFAULTS)
    data.update(raw)
    return data


def update_settings(updates: dict, path: Path | None = None) -> dict:
    """Atomically merge shared preferences without dropping concurrent or unknown keys."""
    if not isinstance(updates, dict):
        raise ValueError("settings updates must be a dict")
    path = path or settings_path()
    with _SETTINGS_LOCK:
        data = _load_settings_for_update(path)
        data.update(updates)
        if len(_serialize_settings(data).encode("utf-8")) > MAX_SETTINGS_BYTES:
            raise SettingsFileError("updated settings exceed size limit")
        save_settings(data, path)
        return data
