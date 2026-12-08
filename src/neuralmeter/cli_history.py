"""Bounded, metadata-only readers for local Claude Code and Codex CLI history."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path

from neuralmeter.antigravity_usage import (
    _is_link_or_junction,
    _open_guarded,
    _period_bounds,
    _safe_absolute,
    _safe_transcript,
    _timestamp,
    _valid_counter,
)
from neuralmeter.model_catalog import canonical_public_model_id

MAX_FILES = 256
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_LINE_BYTES = 128 * 1024
MAX_RECORDS = 10_000
MAX_SCAN_SECONDS = 3.0
MAX_DIRECTORY_ENTRIES = 4096
MAX_SCAN_ENTRIES = 20_000
MAX_SCAN_DIRECTORIES = 4096
MAX_JSON_DEPTH = 64
MAX_ID_CHARS = 256
MAX_TOKEN_VALUE = 1_000_000_000_000
UNKNOWN_MODEL = "Modelo não identificado"
LAYOUT_VERSIONS = {
    "claude": "claude-projects-jsonl-v1",
    "codex": "codex-rollout-jsonl-v1",
}
METRIC_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
_CODEX_DATE_PARTS = (
    re.compile(r"\d{4}\Z"),
    re.compile(r"(?:0[1-9]|1[0-2])\Z"),
    re.compile(r"(?:0[1-9]|[12]\d|3[01])\Z"),
)
_JSON_NUMBER_RE = re.compile(rb"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_METADATA_PATHS = {
    "claude": (
        ("type",),
        ("uuid",),
        ("requestId",),
        ("timestamp",),
        ("message", "id"),
        ("message", "model"),
        ("message", "usage", "input_tokens"),
        ("message", "usage", "output_tokens"),
        ("message", "usage", "cache_read_input_tokens"),
        ("message", "usage", "cache_creation_input_tokens"),
    ),
    "codex": (
        ("type",),
        ("timestamp",),
        ("payload", "id"),
        ("payload", "forked_from"),
        ("payload", "forkedFrom"),
        ("payload", "forked_from_id"),
        ("payload", "forked_from_ordinal_exclusive"),
        ("payload", "history_base"),
        ("payload", "parent_session_id"),
        ("payload", "parentSessionId"),
        ("payload", "type"),
        ("payload", "model"),
        ("payload", "info", "model"),
        ("payload", "info", "total_token_usage", "input_tokens"),
        ("payload", "info", "total_token_usage", "cached_input_tokens"),
        ("payload", "info", "total_token_usage", "cache_write_input_tokens"),
        ("payload", "info", "total_token_usage", "output_tokens"),
        ("payload", "info", "total_token_usage", "reasoning_output_tokens"),
        ("payload", "info", "total_token_usage", "total_tokens"),
    ),
}


class _MetadataJSONParser:
    """Parse JSON structure while decoding only allowlisted metadata leaf strings."""

    def __init__(self, raw: bytes, source: str):
        self.raw = raw
        self.position = 0
        self.leaves = frozenset(_METADATA_PATHS[source])
        self.children: dict[tuple[str, ...], dict[bytes, str]] = defaultdict(dict)
        for path in self.leaves:
            for index, name in enumerate(path):
                self.children[path[:index]][b'"' + name.encode("ascii") + b'"'] = name

    def _skip_whitespace(self) -> None:
        while self.position < len(self.raw) and self.raw[self.position] in b" \t\r\n":
            self.position += 1

    def _string_token(self) -> bytes:
        if self.position >= len(self.raw) or self.raw[self.position] != ord('"'):
            raise ValueError("invalid JSON string")
        start = self.position
        self.position += 1
        while self.position < len(self.raw):
            value = self.raw[self.position]
            if value == ord('"'):
                self.position += 1
                return self.raw[start : self.position]
            if value < 0x20:
                raise ValueError("invalid JSON string")
            if value == ord("\\"):
                self.position += 1
                if self.position >= len(self.raw):
                    raise ValueError("invalid JSON escape")
                escape = self.raw[self.position]
                if escape == ord("u"):
                    digits = self.raw[self.position + 1 : self.position + 5]
                    if len(digits) != 4 or any(
                        byte not in b"0123456789abcdefABCDEF" for byte in digits
                    ):
                        raise ValueError("invalid JSON escape")
                    self.position += 5
                    continue
                if escape not in b'"\\/bfnrt':
                    raise ValueError("invalid JSON escape")
            self.position += 1
        raise ValueError("unterminated JSON string")

    def _retained(self, path: tuple[str, ...] | None) -> bool:
        return path is not None and (path in self.leaves or path in self.children)

    def _child_name(self, path: tuple[str, ...] | None, key: bytes) -> str | None:
        children = self.children.get(path, {})
        name = children.get(key)
        if name is not None or b"\\" not in key or not children:
            return name
        decoded = json.loads(key)
        return decoded if decoded in children.values() else None

    def _value(self, path: tuple[str, ...] | None, depth: int = 0):
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON depth exceeded")
        self._skip_whitespace()
        if self.position >= len(self.raw):
            raise ValueError("incomplete JSON value")
        token = self.raw[self.position]
        retain = self._retained(path)
        if token == ord("{"):
            self.position += 1
            result = {} if retain else None
            self._skip_whitespace()
            if self.position < len(self.raw) and self.raw[self.position] == ord("}"):
                self.position += 1
                return result
            seen_relevant: set[str] = set()
            while True:
                self._skip_whitespace()
                key = self._string_token()
                child_name = self._child_name(path, key)
                if child_name is not None:
                    if child_name in seen_relevant:
                        raise ValueError("duplicate metadata key")
                    seen_relevant.add(child_name)
                child_path = path + (child_name,) if path is not None and child_name else None
                self._skip_whitespace()
                if self.position >= len(self.raw) or self.raw[self.position] != ord(":"):
                    raise ValueError("invalid JSON object")
                self.position += 1
                value = self._value(child_path, depth + 1)
                if result is not None and child_name is not None:
                    result[child_name] = value
                self._skip_whitespace()
                if self.position >= len(self.raw):
                    raise ValueError("incomplete JSON object")
                delimiter = self.raw[self.position]
                self.position += 1
                if delimiter == ord("}"):
                    return result
                if delimiter != ord(","):
                    raise ValueError("invalid JSON object delimiter")
        if token == ord("["):
            self.position += 1
            values = [] if retain else None
            self._skip_whitespace()
            if self.position < len(self.raw) and self.raw[self.position] == ord("]"):
                self.position += 1
                return values
            while True:
                item = self._value(None, depth + 1)
                if values is not None:
                    values.append(item)
                self._skip_whitespace()
                if self.position >= len(self.raw):
                    raise ValueError("incomplete JSON array")
                delimiter = self.raw[self.position]
                self.position += 1
                if delimiter == ord("]"):
                    return values
                if delimiter != ord(","):
                    raise ValueError("invalid JSON array delimiter")
        if token == ord('"'):
            string_token = self._string_token()
            if path in self.leaves:
                return json.loads(string_token)
            return None
        if token in b"-0123456789":
            match = _JSON_NUMBER_RE.match(self.raw, self.position)
            if match is None:
                raise ValueError("invalid JSON number")
            number_token = match.group(0)
            self.position = match.end()
            return json.loads(number_token) if path in self.leaves else None
        for literal, value in ((b"true", True), (b"false", False), (b"null", None)):
            if self.raw.startswith(literal, self.position):
                self.position += len(literal)
                return value if path in self.leaves else None
        raise ValueError("invalid JSON value")

    def parse(self):
        result = self._value(())
        self._skip_whitespace()
        if self.position != len(self.raw):
            raise ValueError("trailing JSON data")
        return result


def _metadata_json(raw: bytes, source: str):
    return _MetadataJSONParser(raw, source).parse()


def _safe_identifier(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= MAX_ID_CHARS:
        return value
    return None


def _canonical_model(value: object) -> tuple[str, bool]:
    model = canonical_public_model_id(value)
    return (model, False) if model is not None else (UNKNOWN_MODEL, True)


def _valid_roots(candidates: tuple[Path, ...], allowed_names: frozenset[str]) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates[:8]:
        if not isinstance(candidate, Path) or candidate.name not in allowed_names:
            continue
        root = _safe_absolute(candidate)
        if root is None or root.name not in allowed_names:
            continue
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _claude_roots(roots: tuple[Path, ...] | None) -> list[Path]:
    if roots is not None:
        candidates = roots
    else:
        configured = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(configured).expanduser() if configured else Path.home() / ".claude"
        if not base.is_absolute():
            return []
        candidates = (base / "projects",)
    return _valid_roots(tuple(candidates), frozenset({"projects"}))


def _codex_roots(roots: tuple[Path, ...] | None) -> list[Path]:
    if roots is not None:
        candidates = roots
    else:
        configured = os.environ.get("CODEX_HOME")
        base = Path(configured).expanduser() if configured else Path.home() / ".codex"
        if not base.is_absolute():
            return []
        candidates = (base / "sessions", base / "archived_sessions")
    return _valid_roots(tuple(candidates), frozenset({"sessions", "archived_sessions"}))


def _entry_is_file(entry, path: Path) -> bool:
    try:
        return (
            not entry.is_symlink()
            and not _is_link_or_junction(path)
            and entry.is_file(follow_symlinks=False)
        )
    except OSError:
        return False


def _entry_is_directory(entry, path: Path) -> bool:
    try:
        return (
            not entry.is_symlink()
            and not _is_link_or_junction(path)
            and entry.is_dir(follow_symlinks=False)
        )
    except OSError:
        return False


def _scan_entries(
    directory: Path,
    partial: list[bool],
    budget: list[int],
    deadline: float,
    cancelled: threading.Event,
) -> list:
    entries = []
    try:
        with os.scandir(directory) as iterator:
            for entry in iterator:
                if (
                    cancelled.is_set()
                    or time.monotonic() >= deadline
                    or budget[0] <= 0
                    or len(entries) >= MAX_DIRECTORY_ENTRIES
                ):
                    partial[0] = True
                    break
                entries.append(entry)
                budget[0] -= 1
    except OSError:
        partial[0] = True
        return []
    return sorted(entries, key=lambda entry: entry.name.casefold())


def _bounded_append(
    paths: list[tuple[Path, Path]], root: Path, candidate: Path, *, partial: list[bool]
) -> None:
    if len(paths) >= MAX_TRACKED_FILES:
        partial[0] = True
        return
    if not _safe_transcript(root, candidate):
        partial[0] = True
        return
    try:
        stat = candidate.stat(follow_symlinks=False)
    except OSError:
        partial[0] = True
        return
    if stat.st_size > MAX_FILE_BYTES or stat.st_size < 0:
        partial[0] = True
        return
    paths.append((root, candidate))


def _claude_files(
    roots: list[Path], deadline: float, cancelled: threading.Event
) -> tuple[list[tuple[Path, Path]], bool]:
    paths: list[tuple[Path, Path]] = []
    partial = [False]
    scan_budget = [MAX_SCAN_ENTRIES]
    for root in roots:
        project_entries = _scan_entries(root, partial, scan_budget, deadline, cancelled)
        for project_entry in project_entries:
            if (
                cancelled.is_set()
                or time.monotonic() >= deadline
                or scan_budget[0] <= 0
                or len(paths) >= MAX_TRACKED_FILES
            ):
                return paths, True
            project = root / project_entry.name
            if not _entry_is_directory(project_entry, project):
                if project_entry.is_symlink() or _is_link_or_junction(project):
                    partial[0] = True
                continue
            child_entries = _scan_entries(project, partial, scan_budget, deadline, cancelled)
            session_stems = {
                child.name[:-6]
                for child in child_entries
                if child.name.lower().endswith(".jsonl")
                and _entry_is_file(child, project / child.name)
            }
            for child in child_entries:
                if (
                    cancelled.is_set()
                    or time.monotonic() >= deadline
                    or scan_budget[0] <= 0
                    or len(paths) >= MAX_TRACKED_FILES
                ):
                    return paths, True
                child_path = project / child.name
                if _entry_is_file(child, child_path) and child.name.lower().endswith(".jsonl"):
                    _bounded_append(paths, root, child_path, partial=partial)
                    continue
                if not _entry_is_directory(child, child_path):
                    if child.is_symlink() or _is_link_or_junction(child_path):
                        partial[0] = True
                    continue
                if child.name not in session_stems:
                    continue
                subagents = child_path / "subagents"
                if _is_link_or_junction(subagents):
                    partial[0] = True
                    continue
                if not subagents.exists():
                    continue
                agents = _scan_entries(subagents, partial, scan_budget, deadline, cancelled)
                for agent in agents:
                    if (
                        cancelled.is_set()
                        or time.monotonic() >= deadline
                        or scan_budget[0] <= 0
                        or len(paths) >= MAX_TRACKED_FILES
                    ):
                        return paths, True
                    agent_path = subagents / agent.name
                    if _entry_is_file(agent, agent_path) and agent.name.lower().endswith(".jsonl"):
                        _bounded_append(paths, root, agent_path, partial=partial)
                    elif agent.is_symlink() or _is_link_or_junction(agent_path):
                        partial[0] = True
    return paths, partial[0]


def _codex_files(
    roots: list[Path], deadline: float, cancelled: threading.Event
) -> tuple[list[tuple[Path, Path]], bool]:
    paths: list[tuple[Path, Path]] = []
    partial = [False]
    scan_budget = [MAX_SCAN_ENTRIES]
    directory_budget = [MAX_SCAN_DIRECTORIES]

    def visit(root: Path, directory: Path, depth: int) -> None:
        if cancelled.is_set() or time.monotonic() >= deadline:
            partial[0] = True
            return
        if scan_budget[0] <= 0 or directory_budget[0] <= 0 or len(paths) >= MAX_TRACKED_FILES:
            partial[0] = True
            return
        directory_budget[0] -= 1
        children = _scan_entries(directory, partial, scan_budget, deadline, cancelled)
        plain_rollouts: set[str] = set()
        for entry in children:
            if cancelled.is_set() or time.monotonic() >= deadline:
                partial[0] = True
                return
            name = entry.name.casefold()
            if (
                name.startswith("rollout-")
                and name.endswith(".jsonl")
                and _entry_is_file(entry, directory / entry.name)
            ):
                plain_rollouts.add(name)
        for entry in children:
            if (
                cancelled.is_set()
                or time.monotonic() >= deadline
                or scan_budget[0] <= 0
                or len(paths) >= MAX_TRACKED_FILES
            ):
                partial[0] = True
                return
            path = directory / entry.name
            if _entry_is_file(entry, path):
                name = entry.name.casefold()
                is_rollout = name.startswith("rollout-")
                supported_location = (
                    root.name == "sessions" and depth == len(_CODEX_DATE_PARTS)
                ) or (root.name == "archived_sessions" and directory == root)
                if is_rollout and name.endswith(".jsonl"):
                    if supported_location:
                        _bounded_append(paths, root, path, partial=partial)
                    else:
                        partial[0] = True
                elif is_rollout and name.endswith(".jsonl.zst"):
                    if not supported_location or name[:-4] not in plain_rollouts:
                        partial[0] = True
                continue
            if not _entry_is_directory(entry, path):
                if entry.is_symlink() or _is_link_or_junction(path):
                    partial[0] = True
                continue
            if root.name != "sessions" or depth >= len(_CODEX_DATE_PARTS):
                partial[0] = True
                continue
            if not _CODEX_DATE_PARTS[depth].fullmatch(entry.name):
                partial[0] = True
                continue
            if depth == 2:
                try:
                    date(int(directory.parent.name), int(directory.name), int(entry.name))
                except ValueError:
                    partial[0] = True
                    continue
            visit(root, path, depth + 1)

    for root in roots:
        visit(root, root, 0)
    return paths, partial[0]


def _new_metrics() -> dict:
    return {
        **dict.fromkeys(METRIC_FIELDS),
        "calculated_input_tokens": 0,
        "calculated_output_tokens": 0,
        "calculated_input_rows": 0,
        "calculated_output_rows": 0,
        "coverage_partial": False,
        "unknown_timestamp_rows": 0,
        "_invalid_fields": set(),
        "_scoped_metrics": {},
        "_scoped_invalid_fields": {},
    }


def _add_event(
    targets: dict, event: dict, *, now_utc: datetime, today_start: datetime, seven_start: datetime
) -> None:
    model = event["model"]
    stamp = event["timestamp"]
    destinations = [targets["history"]]
    if stamp is not None and today_start <= stamp <= now_utc:
        destinations.append(targets["today"])
    if stamp is not None and seven_start <= stamp <= now_utc:
        destinations.append(targets["last_7_days"])
    for collection in destinations:
        row = collection.setdefault(model, _new_metrics())
        scope_id = event.get("session_id") or event.get("dedupe_id")
        row["coverage_partial"] |= bool(event["partial"])
        if stamp is None:
            row["unknown_timestamp_rows"] += 1
        if scope_id is not None:
            scoped_metrics = row["_scoped_metrics"].setdefault(
                scope_id, dict.fromkeys(METRIC_FIELDS)
            )
            scoped_invalid_fields = row["_scoped_invalid_fields"].setdefault(scope_id, set())
            for field in METRIC_FIELDS:
                value = event["metrics"].get(field)
                if value is not None:
                    scoped_metrics[field] = (scoped_metrics[field] or 0) + value
            for field in event.get("invalid_fields", ()):
                scoped_invalid_fields.add(field)
                row["_invalid_fields"].add(field)
                row["coverage_partial"] = True
            continue
        for field in METRIC_FIELDS:
            value = event["metrics"].get(field)
            if value is not None:
                row[field] = (row[field] or 0) + value
        for field in event.get("invalid_fields", ()):
            row["_invalid_fields"].add(field)
            row["coverage_partial"] = True


def _finalize_scoped_metrics(targets: dict) -> None:
    for collection in targets.values():
        for row in collection.values():
            for scope_id, metrics in row["_scoped_metrics"].items():
                invalid_fields = row["_scoped_invalid_fields"].get(scope_id, set())
                for field, value in metrics.items():
                    if value is not None and field not in invalid_fields:
                        row[field] = (row[field] or 0) + value


def _model_rows(source: dict[str, dict], global_partial: bool) -> list[dict]:
    return [
        {
            "model": model,
            **{key: value for key, value in values.items() if not key.startswith("_")},
            "coverage_partial": bool(values["coverage_partial"] or global_partial),
        }
        for model, values in sorted(source.items(), key=lambda item: item[0].casefold())
    ]


def _totals(models: list[dict], invalid_fields: set[str] | None = None) -> dict:
    invalid_fields = invalid_fields or set()
    return {
        "input_tokens": sum(row["input_tokens"] or 0 for row in models)
        if "input_tokens" not in invalid_fields
        and models
        and all(row["input_tokens"] is not None for row in models)
        else None,
        "output_tokens": sum(row["output_tokens"] or 0 for row in models)
        if "output_tokens" not in invalid_fields
        and models
        and all(row["output_tokens"] is not None for row in models)
        else None,
        "calculated_input_tokens": 0,
        "calculated_output_tokens": 0,
    }


def _result(
    events: list[dict],
    partial: bool,
    *,
    now_utc: datetime,
    today_start: datetime,
    seven_start: datetime,
    today_label: str,
    seven_label: str,
    now_label: str,
    semantics: str,
    layout_version: str,
    cancelled: bool = False,
    ambiguous_codex_sessions: int = 0,
    zone: tzinfo | None = None,
) -> dict:
    if cancelled:
        return _empty("cancelled", semantics, layout_version)
    targets = {name: {} for name in ("today", "last_7_days", "history")}
    unknown_timestamps = 0
    for event in events:
        _add_event(
            targets,
            event,
            now_utc=now_utc,
            today_start=today_start,
            seven_start=seven_start,
        )
        if event["timestamp"] is None:
            unknown_timestamps += 1
    _finalize_scoped_metrics(targets)
    invalid_fields = {
        field for row in targets["history"].values() for field in row["_invalid_fields"]
    }
    if ambiguous_codex_sessions:
        invalid_fields.update(METRIC_FIELDS)
        for collection in targets.values():
            row = collection.setdefault(UNKNOWN_MODEL, _new_metrics())
            row["coverage_partial"] = True
    models = _model_rows(targets["history"], partial)
    period_payload = {}
    for name, rows in (("today", targets["today"]), ("last_7_days", targets["last_7_days"])):
        period_payload[name] = {
            "models": _model_rows(rows, partial),
            "partial": bool(partial or unknown_timestamps),
            "coverage_partial": bool(partial or unknown_timestamps),
            "unknown_timestamp_rows": unknown_timestamps,
            "boundary_start_local": today_label if name == "today" else seven_label,
            "boundary_end_local": now_label,
        }
    stamps = [event["timestamp"] for event in events if event["timestamp"] is not None]
    period_payload["history"] = {
        "models": models,
        "partial": bool(partial or unknown_timestamps),
        "coverage_partial": bool(partial or unknown_timestamps),
        "unknown_timestamp_rows": unknown_timestamps,
        "observed_start": min(stamps).isoformat()
        if stamps and not ambiguous_codex_sessions
        else None,
        "observed_end": max(stamps).isoformat()
        if stamps and not ambiguous_codex_sessions
        else None,
        "range_is_complete": False,
    }
    status = (
        "partial" if partial or unknown_timestamps else "available" if models else "no_local_data"
    )
    return {
        "status": status,
        "models": models,
        "periods": period_payload,
        "totals": _totals(models, invalid_fields),
        "coverage_partial": bool(partial or unknown_timestamps),
        "observed_at": now_utc.isoformat(),
        "semantics": semantics,
        "layout_version": layout_version,
        "series": _series_payload(events, now_utc=now_utc, zone=zone),
        "temporal_coverage": {
            "partial": bool(partial or unknown_timestamps),
            "coverage_partial": bool(partial or unknown_timestamps),
            "unknown_timestamp_rows": unknown_timestamps,
            "range_is_complete": False,
        },
    }


SERIES_DAYS = 30
SERIES_TOP_MODELS = 8
OTHER_MODEL = "Outros"


def _series_metrics(event: dict) -> dict[str, int | None]:
    """Per-event counters; invalid fields stay None (unavailable), never zero."""
    invalid = event.get("invalid_fields", ())
    return {
        field: None if field in invalid else event.get("metrics", {}).get(field)
        for field in METRIC_FIELDS
    }


def _add_metrics(target: dict[str, int | None], values: dict[str, int | None]) -> None:
    for field in METRIC_FIELDS:
        value = values.get(field)
        if value is None:
            continue
        target[field] = (target[field] or 0) + value


def _series_payload(
    events: list[dict],
    *,
    now_utc: datetime,
    zone: tzinfo | None,
) -> dict:
    """Daily per-model series (top-N plus 'Outros') and 24 hourly buckets for local today."""
    today = (now_utc.astimezone(zone) if zone else now_utc.astimezone()).date()
    days = [today - timedelta(days=offset) for offset in range(SERIES_DAYS - 1, -1, -1)]
    day_keys = [day.isoformat() for day in days]
    window = set(day_keys)
    today_key = day_keys[-1]
    per_day: dict[str, dict[str, dict]] = {key: {} for key in day_keys}
    hourly = [dict.fromkeys(METRIC_FIELDS) for _ in range(24)]
    model_totals: dict[str, int] = defaultdict(int)
    for event in events:
        stamp = event.get("timestamp")
        if stamp is None or stamp > now_utc:
            continue
        local = stamp.astimezone(zone) if zone else stamp.astimezone()
        key = local.date().isoformat()
        if key not in window:
            continue
        values = _series_metrics(event)
        model = event.get("model") or UNKNOWN_MODEL
        _add_metrics(per_day[key].setdefault(model, dict.fromkeys(METRIC_FIELDS)), values)
        model_totals[model] += sum(value or 0 for value in values.values())
        if key == today_key:
            _add_metrics(hourly[local.hour], values)
    top = sorted(model_totals, key=lambda model: (-model_totals[model], model.casefold()))
    kept = set(top[:SERIES_TOP_MODELS])
    daily = []
    for key in day_keys:
        buckets = per_day[key]
        by_model: dict[str, dict] = {}
        other: dict[str, int | None] = dict.fromkeys(METRIC_FIELDS)
        for model, values in sorted(buckets.items(), key=lambda item: item[0].casefold()):
            if model in kept:
                by_model[model] = {**values}
            else:
                _add_metrics(other, values)
                by_model.setdefault(OTHER_MODEL, dict.fromkeys(METRIC_FIELDS))
        if OTHER_MODEL in by_model:
            _add_metrics(by_model[OTHER_MODEL], other)
        daily.append(
            {
                "date": key,
                "models": [{"model": name, **values} for name, values in by_model.items()],
            }
        )
    return {
        "days": daily,
        "top_models": top[:SERIES_TOP_MODELS],
        "other_model": OTHER_MODEL if len(top) > SERIES_TOP_MODELS else None,
        "hourly_today": [{"hour": hour, **values} for hour, values in enumerate(hourly)],
        "date_today": today_key,
        "window_days": SERIES_DAYS,
    }


def _empty(status: str, semantics: str, layout_version: str) -> dict:
    return {
        "status": status,
        "models": [],
        "periods": {},
        "totals": {"input_tokens": None, "output_tokens": None},
        "coverage_partial": status in {"partial", "cancelled"},
        "observed_at": None,
        "semantics": semantics,
        "layout_version": layout_version,
    }


def _codex_usage_fingerprint(events: list[dict], file_partial: bool) -> tuple[bool, int, str]:
    usage_facts = []
    for event in events:
        timestamp = event.get("timestamp")
        usage_facts.append(
            json.dumps(
                {
                    "model": event.get("model"),
                    "timestamp": timestamp.isoformat() if isinstance(timestamp, datetime) else None,
                    "metrics": {
                        field: event.get("metrics", {}).get(field) for field in METRIC_FIELDS
                    },
                    "invalid_fields": sorted(event.get("invalid_fields", ())),
                    "partial": bool(event.get("partial")),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    digest = hashlib.sha256()
    for fact in sorted(usage_facts):
        digest.update(fact.encode("utf-8"))
        digest.update(b"\0")
    digest.update(b"\x01" if file_partial else b"\x00")
    return bool(file_partial), len(usage_facts), digest.hexdigest()


def _codex_read_counters(value: object) -> tuple[dict[str, int], set[str], bool, set[str]]:
    if not isinstance(value, dict):
        return {}, set(METRIC_FIELDS), True, set(METRIC_FIELDS)
    metrics: dict[str, int] = {}
    invalid: set[str] = set()
    present: set[str] = set()
    partial = False
    for source, target in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cached_input_tokens", "cache_read_tokens"),
        ("cache_write_input_tokens", "cache_write_tokens"),
    ):
        if source not in value:
            continue
        present.add(target)
        count = _valid_counter(value[source])
        if count is None or count > MAX_TOKEN_VALUE:
            invalid.add(target)
            partial = True
        else:
            metrics[target] = count
    if "reasoning_output_tokens" in value:
        reasoning = _valid_counter(value["reasoning_output_tokens"])
        if reasoning is None or reasoning > MAX_TOKEN_VALUE:
            partial = True
    if (
        metrics.get("input_tokens") is not None
        and metrics.get("cache_read_tokens", 0) > metrics["input_tokens"]
    ):
        invalid.update({"input_tokens", "cache_read_tokens"})
        partial = True
    if (
        metrics.get("input_tokens") is not None
        and metrics.get("cache_write_tokens", 0) > metrics["input_tokens"]
    ):
        invalid.update({"input_tokens", "cache_write_tokens"})
        partial = True
    return metrics, invalid, partial, present


# --- Incremental scanner (in-memory cursors per service; never persisted) -----------------
MAX_TRACKED_FILES = 4096
TAIL_BYTES = 64
LISTING_TTL_SECONDS = 10.0
_CODEX_FORK_KEYS = (
    "forked_from",
    "forkedFrom",
    "forked_from_id",
    "forked_from_ordinal_exclusive",
    "history_base",
    "parent_session_id",
    "parentSessionId",
)
_CLAUDE_ALIASES = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_input_tokens": "cache_read_tokens",
    "cache_creation_input_tokens": "cache_write_tokens",
}


def _new_claude_state() -> dict:
    return {
        "requests": {},
        "seen_row_ids": set(),
        "request_row_ids": defaultdict(set),
        "partial": False,
    }


def _new_codex_state() -> dict:
    return {
        "session_id": None,
        "forked": False,
        "current_model": UNKNOWN_MODEL,
        "current_model_partial": True,
        "previous_total": {},
        "counter_gaps": set(),
        "total_snapshot_seen": False,
        "total_invalid_fields": set(),
        "total_touched_models": set(),
        "model_context_seen": False,
        "model_transition_pending": False,
        "last_total": None,
        "events": [],
        "partial": False,
    }


class FileCursor:
    """Per-file parser position: identity, consumed offset, tail signature and parser state."""

    def __init__(self, source: str, identity: tuple[int, int]):
        self.source = source
        self.identity = identity
        self.size = 0
        self.mtime_ns = -1
        self.reset()

    def reset(self) -> None:
        self.offset = 0
        self.tail = b""
        self.partial = False
        self.skipping = False
        self.state = _new_claude_state() if self.source == "claude" else _new_codex_state()


class HistoryCache:
    """Incremental cursors kept in memory by one owning service; cleared on revoke/shutdown."""

    def __init__(self):
        self._roots: dict[str, tuple[str, ...]] = {}
        self._cursors: dict[str, dict[str, FileCursor]] = {"claude": {}, "codex": {}}
        self._listings: dict[str, tuple] = {}
        # Epoch per source: bumped by clear(); a worker that started before a clear holds an
        # older epoch and its listing write is discarded (see store_listing).
        self._epochs: dict[str, int] = {"claude": 0, "codex": 0}
        self._lock = threading.Lock()

    def epoch(self, source: str) -> int:
        with self._lock:
            return self._epochs[source]

    def bind(self, source: str, roots) -> tuple[dict[str, FileCursor], int]:
        """Cursor map for these roots plus the epoch the caller must present when storing."""
        key = tuple(os.path.normcase(str(root)) for root in roots)
        with self._lock:
            if self._roots.get(source) != key:
                self._roots[source] = key
                self._cursors[source] = {}
            return self._cursors[source], self._epochs[source]

    def listing_for(self, source: str, roots) -> tuple[list, bool] | None:
        """Recent directory listing for these roots; avoids re-walking the tree every cycle."""
        key = tuple(os.path.normcase(str(root)) for root in roots)
        with self._lock:
            entry = self._listings.get(source)
        if entry is None:
            return None
        stored_at, stored_key, listing, partial = entry
        if stored_key != key or time.monotonic() - stored_at >= LISTING_TTL_SECONDS:
            return None
        return list(listing), partial

    def store_listing(self, source: str, roots, listing, partial: bool, epoch: int) -> bool:
        """Store a listing only if no clear happened since the caller bound; else discard."""
        key = tuple(os.path.normcase(str(root)) for root in roots)
        with self._lock:
            if self._epochs[source] != epoch:
                return False
            self._listings[source] = (time.monotonic(), key, list(listing), partial)
            return True

    def clear(self, source: str | None = None) -> None:
        """Discard cursors and listings for one source (or both when source is None)."""
        sources = ("claude", "codex") if source is None else (source,)
        with self._lock:
            for name in sources:
                self._roots.pop(name, None)
                self._listings.pop(name, None)
                self._cursors[name] = {}
                self._epochs[name] += 1

    def file_count(self, source: str) -> int:
        with self._lock:
            return len(self._cursors[source])


def _read_rows(
    root: Path,
    path: Path,
    source: str,
    cancelled: threading.Event,
    deadline: float,
    byte_budget: int,
    record_budget: int,
    consume,
    start: int = 0,
    expected_tail: bytes | None = None,
    skipping: bool = False,
) -> tuple[int, int, bool, bytes | None, bool, bool]:
    """Consume complete JSON lines after ``start``.

    Returns (bytes_consumed, records, partial, tail_signature, tail_ok, skipping_out).
    An unterminated last line is not consumed and is retried by a later cycle. A line larger
    than MAX_LINE_BYTES is discarded through its newline, even across cycles (``skipping``).
    """
    consumed = 0
    records = 0
    partial = False
    tail: bytes | None = None
    read_limit = min(MAX_FILE_BYTES, byte_budget)
    oversized = False
    try:
        with _open_guarded(root, path, cancelled) as stream:
            if stream is None:
                return 0, 0, True, None, True, skipping
            if start and expected_tail:
                stream.seek(start - len(expected_tail))
                if stream.read(len(expected_tail)) != expected_tail:
                    return 0, 0, False, None, False, False
            if start:
                stream.seek(start)
            recent = bytearray()
            if skipping:
                oversized = True
                while skipping and consumed < read_limit:
                    if cancelled.is_set() or time.monotonic() >= deadline:
                        break
                    chunk = stream.readline(min(MAX_LINE_BYTES + 1, read_limit - consumed))
                    if not chunk:
                        break
                    consumed += len(chunk)
                    skipping = not chunk.endswith(b"\n")
            while not skipping and records < record_budget and consumed < read_limit:
                if cancelled.is_set() or time.monotonic() >= deadline:
                    break
                remaining = read_limit - consumed
                raw = stream.readline(min(MAX_LINE_BYTES + 1, remaining))
                if not raw:
                    break
                if len(raw) > MAX_LINE_BYTES:
                    skipped = len(raw)
                    complete = raw.endswith(b"\n")
                    while not complete and consumed + skipped < read_limit:
                        if cancelled.is_set() or time.monotonic() >= deadline:
                            break
                        more = stream.readline(
                            min(MAX_LINE_BYTES + 1, read_limit - consumed - skipped)
                        )
                        if not more:
                            break
                        skipped += len(more)
                        complete = more.endswith(b"\n")
                    consumed += skipped
                    records += 1
                    partial = True
                    oversized = True
                    recent.clear()
                    if not complete:
                        skipping = True  # line continues past this cycle's budget
                        break
                    continue
                if not raw.endswith(b"\n"):
                    break
                consumed += len(raw)
                records += 1
                recent += raw
                del recent[:-TAIL_BYTES]
                try:
                    row = _metadata_json(raw, source)
                except (ValueError, TypeError, UnicodeDecodeError, RecursionError):
                    partial = True
                    del raw
                    continue
                if not isinstance(row, dict):
                    partial = True
                else:
                    try:
                        if consume(row) is False:
                            partial = True
                    except (ValueError, TypeError, OverflowError, RecursionError):
                        partial = True
                del row, raw
            # Tail signature comes from bytes already consumed; an oversized skip leaves no
            # bytes in memory, so that case re-reads the (already budgeted) tail from disk.
            if consumed and not oversized:
                tail = bytes(recent)
            elif consumed:
                keep = min(TAIL_BYTES, start + consumed)
                stream.seek(start + consumed - keep)
                tail = stream.read(keep)
            else:
                tail = expected_tail
    except (OSError, ValueError, RecursionError):
        partial = True
    return consumed, records, partial, tail, True, skipping


def _consumer(source: str, state: dict, now_utc: datetime):
    if source == "claude":
        return lambda row: _claude_consume(state, row, now_utc)
    return lambda row: _codex_consume(state, row, now_utc)


def _advance_cursor(
    source: str,
    root: Path,
    path: Path,
    cursor: FileCursor,
    cancelled: threading.Event,
    deadline: float,
    byte_budget: int,
    record_budget: int,
    now_utc: datetime,
) -> tuple[int, int]:
    """Read only bytes after cursor.offset; a tail mismatch restarts the file from zero."""
    consumed, records, partial, tail, tail_ok, skipping = _read_rows(
        root,
        path,
        source,
        cancelled,
        deadline,
        byte_budget,
        record_budget,
        _consumer(source, cursor.state, now_utc),
        start=cursor.offset,
        expected_tail=cursor.tail or None,
        skipping=cursor.skipping,
    )
    if not tail_ok:
        cursor.reset()
        consumed, records, partial, tail, _, skipping = _read_rows(
            root,
            path,
            source,
            cancelled,
            deadline,
            byte_budget,
            record_budget,
            _consumer(source, cursor.state, now_utc),
        )
    cursor.offset += consumed
    cursor.skipping = skipping
    if tail is not None:
        cursor.tail = tail
    if partial:
        cursor.partial = True
    return consumed, records


def _claude_consume(st: dict, row: dict, now_utc: datetime) -> bool:
    if row.get("type") != "assistant":
        return True
    message = row.get("message")
    if not isinstance(message, dict):
        st["partial"] = True
        return False
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return True
    request_id = _safe_identifier(row.get("requestId"))
    message_id = _safe_identifier(message.get("id"))
    row_id = _safe_identifier(row.get("uuid"))
    if row_id is not None:
        if row_id in st["seen_row_ids"]:
            return True
        st["seen_row_ids"].add(row_id)
    stable_id = request_id or message_id or row_id
    if stable_id is None:
        st["partial"] = True
        return False
    model, model_partial = _canonical_model(message.get("model"))
    stamp = _timestamp(row, now_utc=now_utc)
    metrics: dict[str, int] = {}
    invalid_fields: set[str] = set()
    for input_field, output_field in _CLAUDE_ALIASES.items():
        if input_field not in usage:
            continue
        value = _valid_counter(usage[input_field])
        if value is None or value > MAX_TOKEN_VALUE:
            invalid_fields.add(output_field)
        else:
            metrics[output_field] = value
    key = request_id or f"message:{message_id or row_id}"
    if row_id is not None:
        st["request_row_ids"][key].add(row_id)
    requests = st["requests"]
    entry = requests.get(key)
    if entry is None:
        entry = {
            "model": model,
            "timestamp": stamp,
            "metrics": {},
            "invalid_fields": set(),
            "partial": model_partial or stamp is None,
        }
        requests[key] = entry
    elif entry["model"] != model:
        entry["model"] = UNKNOWN_MODEL
        entry["partial"] = True
    if stamp is not None:
        if entry["timestamp"] is not None and entry["timestamp"].date() != stamp.date():
            entry["partial"] = True
        if entry["timestamp"] is None or stamp > entry["timestamp"]:
            entry["timestamp"] = stamp
    else:
        entry["partial"] = True
    for field, value in metrics.items():
        entry["metrics"][field] = max(entry["metrics"].get(field, value), value)
    entry["invalid_fields"].update(invalid_fields)
    entry["partial"] |= model_partial or bool(invalid_fields)
    return True


def _claude_events(st: dict) -> tuple[list[dict], set[str], bool]:
    events = []
    for key, entry in st["requests"].items():
        events.append(
            {
                "dedupe_id": key,
                "model": entry["model"],
                "timestamp": entry["timestamp"],
                "metrics": {**dict.fromkeys(METRIC_FIELDS), **entry["metrics"]},
                "invalid_fields": set(entry["invalid_fields"]),
                "partial": entry["partial"],
                "replay_ids": set(st["request_row_ids"].get(key, set())),
            }
        )
    return events, set(st["requests"]), bool(st["partial"])


def _codex_consume(st: dict, row: dict, now_utc: datetime) -> bool:
    kind = row.get("type")
    payload = row.get("payload")
    if kind == "session_meta":
        if not isinstance(payload, dict):
            st["partial"] = True
            return False
        found_id = _safe_identifier(payload.get("id"))
        if st["session_id"] is not None and found_id != st["session_id"]:
            st["partial"] = True
            st["forked"] = True
        st["session_id"] = found_id or st["session_id"]
        st["forked"] = st["forked"] or any(
            key in payload
            and payload.get(key) is not None
            and payload.get(key) is not False
            and payload.get(key) != ""
            for key in _CODEX_FORK_KEYS
        )
        if found_id is None:
            st["partial"] = True
        return found_id is not None
    if kind == "turn_context":
        if isinstance(payload, dict):
            next_model, next_partial = _canonical_model(payload.get("model"))
            if st["model_context_seen"] and next_model != st["current_model"]:
                st["model_transition_pending"] = True
            st["current_model"], st["current_model_partial"] = next_model, next_partial
            st["model_context_seen"] = True
            st["partial"] |= next_partial
        return True
    if kind != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
        return True
    info = payload.get("info")
    if not isinstance(info, dict):
        st["partial"] = True
        return False
    timestamp = _timestamp(row, now_utc=now_utc)
    total = info.get("total_token_usage")
    if not isinstance(total, dict):
        st["partial"] = True
        return False
    if "model" in info:
        next_model, next_partial = _canonical_model(info.get("model"))
        if st["model_context_seen"] and next_model != st["current_model"]:
            st["model_transition_pending"] = True
        st["current_model"], st["current_model_partial"] = next_model, next_partial
        st["model_context_seen"] = True
    model = st["current_model"]
    model_partial = st["current_model_partial"]
    values, invalid, bad_values, present = _codex_read_counters(total)
    st["partial"] |= model_partial or bad_values or timestamp is None
    for field in invalid:
        st["total_invalid_fields"].add(field)
        st["counter_gaps"].add(field)
        st["previous_total"].pop(field, None)
    for field in METRIC_FIELDS:
        if field not in present:
            if field in {"input_tokens", "output_tokens"}:
                st["partial"] = True
            if field in st["previous_total"] or not st["total_snapshot_seen"]:
                st["counter_gaps"].add(field)
            if field in st["previous_total"]:
                st["partial"] = True
    # Repeated cumulative snapshot carries no new usage: ignore it entirely.
    if not invalid and st["last_total"] is not None and values == st["last_total"]:
        return True
    deltas: dict[str, int] = {}
    for field, value in values.items():
        if field in invalid:
            continue
        previous = st["previous_total"].get(field)
        if field in st["counter_gaps"] or (previous is None and st["total_snapshot_seen"]):
            st["counter_gaps"].discard(field)
            st["previous_total"][field] = value
            st["partial"] = True
            continue
        if previous is not None and value < previous:
            st["total_invalid_fields"].add(field)
            st["counter_gaps"].add(field)
            st["partial"] = True
            st["previous_total"][field] = value
            continue
        deltas[field] = value if previous is None else value - previous
        st["previous_total"][field] = value
    st["last_total"] = dict(values) if not invalid else None
    # Preferred source: per-turn last_token_usage when present and well formed.
    last = info.get("last_token_usage")
    if isinstance(last, dict):
        last_values, last_invalid, last_bad, _ = _codex_read_counters(last)
        if last_values or last_invalid:
            deltas = {
                field: value for field, value in last_values.items() if field not in last_invalid
            }
            invalid = set(invalid) | last_invalid
            bad_values = bad_values or last_bad
            if last_bad:
                st["partial"] = True
    attributed_model = UNKNOWN_MODEL if st["model_transition_pending"] else model
    st["total_touched_models"].add(attributed_model)
    if st["model_transition_pending"]:
        st["partial"] = True
    if deltas or invalid:
        st["events"].append(
            {
                "model": attributed_model,
                "timestamp": timestamp,
                "metrics": {**dict.fromkeys(METRIC_FIELDS), **deltas},
                "invalid_fields": set(invalid),
                "partial": (
                    model_partial
                    or bad_values
                    or timestamp is None
                    or st["model_transition_pending"]
                    or bool(st["counter_gaps"])
                ),
            }
        )
    if any(field not in invalid for field in present):
        st["model_transition_pending"] = False
    st["total_snapshot_seen"] = True
    return True


def _codex_events(st: dict) -> tuple[list[dict], set[str], bool]:
    session_id = st["session_id"]
    if session_id is None:
        return [], set(), True
    if st["forked"]:
        return [], {session_id}, True
    events = [
        {
            **event,
            "metrics": dict(event["metrics"]),
            "invalid_fields": set(event["invalid_fields"]),
            "session_id": session_id,
        }
        for event in st["events"]
    ]
    if st["total_invalid_fields"]:
        for model in st["total_touched_models"] or {UNKNOWN_MODEL}:
            events.append(
                {
                    "model": model,
                    "timestamp": None,
                    "metrics": dict.fromkeys(METRIC_FIELDS),
                    "invalid_fields": set(st["total_invalid_fields"]),
                    "partial": True,
                    "session_id": session_id,
                }
            )
    return events, {session_id}, bool(st["partial"])


def _cursor_events(source: str, cursor: FileCursor) -> tuple[list[dict], set[str], bool]:
    events, semantic_ids, partial = (
        _claude_events(cursor.state) if source == "claude" else _codex_events(cursor.state)
    )
    return events, semantic_ids, bool(partial or cursor.partial)


def _read_common(
    source: str,
    *,
    consent_granted: bool,
    roots: tuple[Path, ...] | None,
    cancel_event: threading.Event | None,
    max_seconds: float,
    now: datetime | None,
    timezone: tzinfo | None,
    cache: HistoryCache | None = None,
) -> dict:
    semantics = "claude-request-usage-v1" if source == "claude" else "codex-cumulative-delta-v1"
    layout_version = LAYOUT_VERSIONS[source]
    if consent_granted is not True:
        return _empty("consent_required", semantics, layout_version)
    cancelled = cancel_event or threading.Event()
    if cancelled.is_set():
        return _empty("cancelled", semantics, layout_version)
    deadline = time.monotonic() + min(max(float(max_seconds), 0.01), MAX_SCAN_SECONDS)
    now_utc, today_start, seven_start, today_label, seven_label, now_label = _period_bounds(
        now, timezone
    )
    safe_roots = _claude_roots(roots) if source == "claude" else _codex_roots(roots)
    if not safe_roots:
        return _empty("no_local_data", semantics, layout_version)
    cache = cache if cache is not None else HistoryCache()
    cursors, epoch = cache.bind(source, safe_roots)
    recent = cache.listing_for(source, safe_roots)
    if recent is not None:
        listing, partial = recent
    else:
        listing, partial = (
            _claude_files(safe_roots, deadline, cancelled)
            if source == "claude"
            else _codex_files(safe_roots, deadline, cancelled)
        )
        if cancelled.is_set():
            return _empty("cancelled", semantics, layout_version)
        cache.store_listing(source, safe_roots, listing, partial, epoch)
    if cancelled.is_set():
        return _empty("cancelled", semantics, layout_version)
    entries = []
    seen_identities: set[tuple[int, int]] = set()
    for root, path in listing:
        try:
            stat = path.stat(follow_symlinks=False)
        except OSError:
            partial = True
            continue
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        entries.append((root, path, stat))
    # Newest transcripts first: budgets cut the oldest history, and cursors advance over cycles.
    entries.sort(key=lambda item: item[2].st_mtime_ns, reverse=True)
    live = {str(path) for _, path, _ in entries}
    for key in [key for key in cursors if key not in live]:
        del cursors[key]
    pending = False
    cycle_files = total_bytes = total_records = 0
    for root, path, stat in entries:
        key = str(path)
        identity = (stat.st_dev, stat.st_ino)
        cursor = cursors.get(key)
        if cursor is not None and (cursor.identity != identity or stat.st_size < cursor.offset):
            cursor = None  # rotation or truncation: restart this file from zero
            cursors.pop(key, None)
        if cursor is not None and stat.st_size == cursor.offset:
            if stat.st_mtime_ns == cursor.mtime_ns:
                continue
        has_new_bytes = cursor is None or stat.st_size > cursor.offset
        if cursor is None:
            cursor = FileCursor(source, identity)
            cursors[key] = cursor
        if (
            cycle_files >= MAX_FILES
            or total_bytes >= MAX_TOTAL_BYTES
            or total_records >= MAX_RECORDS
            or cancelled.is_set()
            or time.monotonic() >= deadline
        ):
            pending = pending or has_new_bytes
            continue
        consumed, records = _advance_cursor(
            source,
            root,
            path,
            cursor,
            cancelled,
            deadline,
            MAX_TOTAL_BYTES - total_bytes,
            MAX_RECORDS - total_records,
            now_utc,
        )
        total_bytes += consumed
        total_records += records
        cycle_files += 1
        cursor.size = stat.st_size
        cursor.mtime_ns = stat.st_mtime_ns
    for _, path, stat in entries:
        cursor = cursors.get(str(path))
        if cursor is None or stat.st_size > cursor.offset:
            pending = True
    if cancelled.is_set():
        return _empty("cancelled", semantics, layout_version)
    events: list[dict] = []
    seen_row_ids: set[str] = set()
    seen_semantic_ids: set[str] = set()
    codex_sessions: dict[str, dict] = {}
    index: dict[str, dict] = {}
    for _, path, _ in entries:
        cursor = cursors.get(str(path))
        if cursor is None:
            continue
        file_events, semantic_ids, file_partial = _cursor_events(source, cursor)
        partial |= file_partial
        if source == "codex":
            if len(semantic_ids) == 1:
                session_id = next(iter(semantic_ids))
                fingerprint = _codex_usage_fingerprint(file_events, bool(file_partial))
                existing = codex_sessions.get(session_id)
                if existing is None:
                    codex_sessions[session_id] = {
                        "fingerprint": fingerprint,
                        "events": file_events,
                        "conflict": False,
                    }
                elif fingerprint != existing["fingerprint"]:
                    existing["conflict"] = True
                    existing["events"] = []
                    partial = True
            else:
                events.extend(file_events)
            continue
        for event in file_events:
            dedupe_id = event["dedupe_id"]
            replay_ids = event.pop("replay_ids")
            repeated_rows = replay_ids & seen_row_ids
            seen_row_ids.update(replay_ids)
            if replay_ids and len(repeated_rows) == len(replay_ids):
                continue
            if dedupe_id not in seen_semantic_ids:
                events.append(event)
                index[dedupe_id] = event
                continue
            existing = index.get(dedupe_id)
            if existing is None:
                continue
            existing["timestamp"] = max(
                (
                    stamp
                    for stamp in (existing["timestamp"], event["timestamp"])
                    if stamp is not None
                ),
                default=None,
            )
            if existing["model"] != event["model"]:
                existing["model"] = UNKNOWN_MODEL
                existing["partial"] = True
            for field, value in event["metrics"].items():
                if value is not None:
                    existing["metrics"][field] = max(existing["metrics"].get(field) or 0, value)
            existing["invalid_fields"].update(event["invalid_fields"])
            existing["partial"] |= event["partial"]
        seen_semantic_ids.update(semantic_ids)
    ambiguous_codex_sessions = 0
    if source == "codex":
        for session in codex_sessions.values():
            if session["conflict"]:
                ambiguous_codex_sessions += 1
            else:
                events.extend(session["events"])
        partial |= ambiguous_codex_sessions > 0
    partial |= pending
    return _result(
        events,
        partial,
        now_utc=now_utc,
        today_start=today_start,
        seven_start=seven_start,
        today_label=today_label,
        seven_label=seven_label,
        now_label=now_label,
        semantics=semantics,
        layout_version=layout_version,
        ambiguous_codex_sessions=ambiguous_codex_sessions,
        zone=timezone,
    )


def read_claude_history(
    *,
    consent_granted: bool = False,
    roots: tuple[Path, ...] | None = None,
    cancel_event: threading.Event | None = None,
    max_seconds: float = MAX_SCAN_SECONDS,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
    cache: HistoryCache | None = None,
) -> dict:
    """Read counters from known Claude Code project/session JSONL layouts only."""
    return _read_common(
        "claude",
        consent_granted=consent_granted,
        roots=roots,
        cancel_event=cancel_event,
        max_seconds=max_seconds,
        now=now,
        timezone=timezone,
        cache=cache,
    )


def read_codex_history(
    *,
    consent_granted: bool = False,
    roots: tuple[Path, ...] | None = None,
    cancel_event: threading.Event | None = None,
    max_seconds: float = MAX_SCAN_SECONDS,
    now: datetime | None = None,
    timezone: tzinfo | None = None,
    cache: HistoryCache | None = None,
) -> dict:
    """Read Codex token snapshots from known sessions/archive JSONL layouts."""
    return _read_common(
        "codex",
        consent_granted=consent_granted,
        roots=roots,
        cancel_event=cancel_event,
        max_seconds=max_seconds,
        now=now,
        timezone=timezone,
        cache=cache,
    )
