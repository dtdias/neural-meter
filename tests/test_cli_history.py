from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from neuralmeter import web
from neuralmeter.antigravity_usage import read_antigravity_usage
from neuralmeter.cli_history import (
    MAX_FILE_BYTES,
    MAX_RECORDS,
    MAX_SCAN_SECONDS,
    UNKNOWN_MODEL,
    read_claude_history,
    read_codex_history,
)
from neuralmeter.ui.app import _hud_payloads_from_snapshot
from neuralmeter.ui.hud import HudWindow

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


class _Pacific2026(tzinfo):
    def utcoffset(self, value):
        if value is None:
            return timedelta(hours=-8)
        daylight_start = (value.month, value.day, value.hour) >= (3, 8, 3)
        daylight_end = (value.month, value.day, value.hour) >= (11, 1, 1)
        return timedelta(hours=-7 if daylight_start and not daylight_end else -8)

    def dst(self, value):
        return self.utcoffset(value) - timedelta(hours=-8)

    def tzname(self, value):
        return "PDT" if self.dst(value) else "PST"

    def fromutc(self, value):
        start = datetime(2026, 3, 8, 10, tzinfo=self)
        end = datetime(2026, 11, 1, 9, tzinfo=self)
        offset = timedelta(hours=-7) if start <= value < end else timedelta(hours=-8)
        return (value + offset).replace(tzinfo=self)


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


def _model(result: dict, name: str, period: str = "history") -> dict:
    rows = result["models"] if period == "history" else result["periods"][period]["models"]
    return next(row for row in rows if row["model"] == name)


def _claude_usage_row(index: int, *, input_tokens: int = 12, output_tokens: int = 4) -> dict:
    row = _claude_row(
        f"request-{index}",
        output_tokens,
        NOW.isoformat(),
        uuid=f"uuid-{index}",
        input=input_tokens,
    )
    return row


def _create_directory_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        if os.name != "nt":
            pytest.skip("directory symlinks unavailable")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        timeout=5,
        check=False,
    )
    if result.returncode != 0 or not link.is_junction():
        pytest.skip("directory symlinks and junctions unavailable")


def _claude_row(request_id, output, timestamp, *, uuid, model="claude-sonnet-4-5", input=12):
    return {
        "type": "assistant",
        "uuid": uuid,
        "requestId": request_id,
        "timestamp": timestamp,
        "message": {
            "id": f"message-{uuid}",
            "model": model,
            "usage": {
                "input_tokens": input,
                "output_tokens": output,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 2,
            },
            "content": [{"type": "text", "text": "PRIVATE_PROMPT_SENTINEL"}],
        },
        "toolUseResult": {"text": "PRIVATE_TOOL_SENTINEL"},
    }


def test_claude_deduplicates_request_snapshots_replays_and_subagents(tmp_path):
    root = tmp_path / "projects"
    first = _claude_row("request-1", 4, (NOW - timedelta(hours=2)).isoformat(), uuid="row-1")
    latest = _claude_row("request-1", 9, (NOW - timedelta(hours=1)).isoformat(), uuid="row-2")
    replay = _claude_row("request-1", 99, (NOW - timedelta(minutes=30)).isoformat(), uuid="row-1")
    zero = _claude_row("request-2", 0, (NOW - timedelta(days=1)).isoformat(), uuid="row-3", input=0)
    subagent = _claude_row(
        "request-3", 6, (NOW - timedelta(minutes=10)).isoformat(), uuid="row-4", input=5
    )
    _write_rows(root / "project-a" / "session-a.jsonl", [first, latest, replay, zero])
    _write_rows(root / "project-a" / "session-a" / "subagents" / "agent-a.jsonl", [subagent])

    result = read_claude_history(
        consent_granted=True,
        roots=(root,),
        now=NOW,
        timezone=UTC,
    )

    model = _model(result, "claude-sonnet-4-5")
    assert result["status"] == "available"
    assert result["semantics"] == "claude-request-usage-v1"
    assert result["layout_version"] == "claude-projects-jsonl-v1"
    assert model["input_tokens"] == 17
    assert model["output_tokens"] == 15
    assert model["cache_read_tokens"] == 9
    assert model["cache_write_tokens"] == 6
    assert _model(result, "claude-sonnet-4-5", "today")["output_tokens"] == 15
    assert _model(result, "claude-sonnet-4-5", "last_7_days")["input_tokens"] == 17
    assert "PRIVATE_PROMPT_SENTINEL" not in json.dumps(result)
    assert "PRIVATE_TOOL_SENTINEL" not in json.dumps(result)
    assert str(root) not in json.dumps(result)
    assert "request-1" not in json.dumps(result)
    assert "session-a" not in json.dumps(result)


def test_claude_unknown_model_timestamp_and_malformed_line_are_partial(tmp_path):
    root = tmp_path / "projects"
    row = _claude_row(
        "request-unknown",
        7,
        "not-a-timestamp",
        uuid="row-unknown",
        model="PRIVATE_MODEL_SENTINEL",
    )
    path = root / "project" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(row) + "\n{malformed\n", encoding="utf-8")

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    model = _model(result, "Modelo não identificado")
    assert model["output_tokens"] == 7
    assert model["unknown_timestamp_rows"] == 1
    assert result["periods"]["today"]["models"] == []
    assert "PRIVATE_MODEL_SENTINEL" not in json.dumps(result)
    assert "malformed" not in json.dumps(result)


def test_future_timestamp_is_partial_and_dst_day_uses_local_midnight(tmp_path):
    root = tmp_path / "projects"
    now = datetime(2026, 3, 8, 10, tzinfo=UTC)
    rows = [
        _claude_row("before-local-day", 1, "2026-03-08T07:30:00Z", uuid="before"),
        _claude_row("after-local-midnight", 2, "2026-03-08T08:30:00Z", uuid="today"),
        _claude_row("future-row", 3, "2026-03-08T10:30:00Z", uuid="future"),
    ]
    _write_rows(root / "project" / "session.jsonl", rows)

    result = read_claude_history(
        consent_granted=True,
        roots=(root,),
        now=now,
        timezone=_Pacific2026(),
    )

    model = _model(result, "claude-sonnet-4-5")
    today = _model(result, "claude-sonnet-4-5", "today")
    last_7_days = _model(result, "claude-sonnet-4-5", "last_7_days")
    assert result["status"] == "partial"
    assert model["output_tokens"] == 6
    assert model["unknown_timestamp_rows"] == 1
    assert today["output_tokens"] == 2
    assert last_7_days["output_tokens"] == 3
    assert result["periods"]["today"]["boundary_start_local"] == "2026-03-08 PST"


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_history_symlink_escape_is_not_read(tmp_path, source):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    if source == "claude":
        _write_rows(
            outside / "session.jsonl",
            [_claude_row("outside-request", 99, NOW.isoformat(), uuid="outside-row")],
        )
        root = tmp_path / "projects"
        root.mkdir()
        link = root / "project"
        reader = read_claude_history
    else:
        outside_file = _write_rows(
            outside / "rollout-outside.jsonl",
            [
                _codex_row("session_meta", {"id": "outside-session"}, NOW.isoformat()),
                _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
                _codex_row(
                    "event_msg",
                    {"type": "token_count", "info": {"total_token_usage": _total(99, 0, 99, 0)}},
                    NOW.isoformat(),
                ),
            ],
        )
        root = tmp_path / "sessions"
        link = root / "2026" / "12" / "03"
        link.parent.mkdir(parents=True)
        reader = read_codex_history
        assert outside_file.is_file()
    _create_directory_link(link, outside)

    result = reader(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert "outside-session" not in json.dumps(result)
    assert "outside-request" not in json.dumps(result)


def test_cancel_during_read_discards_partial_snapshot(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    _write_rows(
        root / "project" / "session.jsonl",
        [
            _claude_row("request-1", 4, NOW.isoformat(), uuid="row-1"),
            _claude_row("request-2", 6, NOW.isoformat(), uuid="row-2"),
        ],
    )
    cancel = threading.Event()
    parse = cli_history._metadata_json
    calls = 0

    def cancel_after_first_row(raw, source):
        nonlocal calls
        result = parse(raw, source)
        calls += 1
        if calls == 1:
            cancel.set()
        return result

    monkeypatch.setattr(cli_history, "_metadata_json", cancel_after_first_row)

    result = read_claude_history(
        consent_granted=True,
        roots=(root,),
        cancel_event=cancel,
        now=NOW,
        timezone=UTC,
    )

    assert calls == 1
    assert result["status"] == "cancelled"
    assert result["models"] == []


def test_metadata_parser_never_decodes_prompt_or_tool_content(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    _write_rows(
        root / "project" / "session.jsonl",
        [_claude_row("request-safe", 1, NOW.isoformat(), uuid="safe-row")],
    )
    original_loads = cli_history.json.loads
    decoded: list[bytes | str] = []

    def tracked_loads(value, *args, **kwargs):
        decoded.append(value)
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(cli_history.json, "loads", tracked_loads)

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "available"
    assert all(
        b"PRIVATE_PROMPT_SENTINEL" not in value
        if isinstance(value, bytes)
        else "PRIVATE_PROMPT_SENTINEL" not in value
        for value in decoded
    )
    assert all(
        b"PRIVATE_TOOL_SENTINEL" not in value
        if isinstance(value, bytes)
        else "PRIVATE_TOOL_SENTINEL" not in value
        for value in decoded
    )


def test_oversized_jsonl_record_read_stays_within_per_file_byte_cap(tmp_path):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    path = root / "project" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"X" * MAX_FILE_BYTES)
    consumed = []

    bytes_read, records_read, partial = cli_history._read_rows(
        root,
        path,
        "claude",
        threading.Event(),
        time.monotonic() + MAX_SCAN_SECONDS,
        MAX_FILE_BYTES,
        MAX_RECORDS,
        consumed.append,
    )[:3]

    assert bytes_read == MAX_FILE_BYTES
    assert records_read == 1
    assert partial is True
    assert consumed == []


def _codex_row(kind, payload, timestamp):
    return {"type": kind, "payload": payload, "timestamp": timestamp}


def _total(input_tokens, cached, output, reasoning):
    return {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output,
    }


def _write_codex_session_copy(path, session_id, snapshots, *, ignored_text=None, incomplete=False):
    rows = [
        _codex_row(
            "session_meta",
            {"id": session_id, "conversation_text": ignored_text or ""},
            NOW.isoformat(),
        )
    ]
    for model, timestamp, usage in snapshots:
        rows.extend(
            (
                _codex_row(
                    "turn_context",
                    {"model": model, "conversation_text": ignored_text or ""},
                    timestamp,
                ),
                _codex_row(
                    "event_msg",
                    {"type": "token_count", "info": {"total_token_usage": usage}},
                    timestamp,
                ),
            )
        )
    if ignored_text:
        rows.append(
            _codex_row(
                "response_item",
                {"text": ignored_text, "private_fixture": ignored_text},
                NOW.isoformat(),
            )
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )
    if incomplete:
        with path.open("ab") as stream:
            stream.write(b'{"type":"event_msg"')
    return path


def test_codex_cumulative_snapshots_become_model_deltas_without_subset_double_count(tmp_path):
    root = tmp_path / "sessions"
    timestamp = (NOW - timedelta(hours=2)).isoformat()
    rows = [
        _codex_row("session_meta", {"id": "PRIVATE_SESSION_ID"}, timestamp),
        _codex_row("turn_context", {"model": "gpt-6.1-sol", "cwd": "PRIVATE_PATH"}, timestamp),
        _codex_row(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": _total(100, 30, 40, 10),
                    "last_token_usage": _total(900, 900, 900, 900),
                },
            },
            timestamp,
        ),
        _codex_row(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": _total(100, 30, 40, 10),
                    "last_token_usage": _total(900, 900, 900, 900),
                },
            },
            (NOW - timedelta(hours=1)).isoformat(),
        ),
        _codex_row(
            "turn_context", {"model": "gpt-6.1-terra"}, (NOW - timedelta(minutes=40)).isoformat()
        ),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(150, 35, 65, 15)}},
            (NOW - timedelta(minutes=30)).isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-a.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    first = _model(result, "gpt-6.1-sol")
    second = _model(result, UNKNOWN_MODEL)
    assert result["status"] == "partial"
    assert result["semantics"] == "codex-cumulative-delta-v1"
    assert result["layout_version"] == "codex-rollout-jsonl-v1"
    assert (first["input_tokens"], first["output_tokens"], first["cache_read_tokens"]) == (
        100,
        40,
        30,
    )
    assert (second["input_tokens"], second["output_tokens"], second["cache_read_tokens"]) == (
        50,
        25,
        5,
    )
    assert all(row["model"] != "gpt-6.1-terra" for row in result["models"])
    assert result["totals"]["input_tokens"] == 150
    assert result["totals"]["output_tokens"] == 65
    assert all(row["cache_write_tokens"] is None for row in result["models"])
    assert "PRIVATE_SESSION_ID" not in json.dumps(result)
    assert "PRIVATE_PATH" not in json.dumps(result)
    assert "900" not in json.dumps(result)


@pytest.mark.parametrize(
    ("fork_field", "fork_value"),
    [
        ("forked_from_id", "parent-session"),
        ("forked_from_ordinal_exclusive", 0),
        ("history_base", {"session_id": "parent-session", "ordinal": 0}),
    ],
)
def test_codex_forked_history_base_never_counts_copied_prefix(tmp_path, fork_field, fork_value):
    root = tmp_path / "sessions"
    rows = [
        _codex_row(
            "session_meta",
            {"id": "child-session", fork_field: fork_value},
            NOW.isoformat(),
        ),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(100, 20, 40, 5)}},
            NOW.isoformat(),
        ),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(110, 22, 45, 6)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-fork.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert result["totals"]["input_tokens"] is None
    assert result["totals"]["output_tokens"] is None
    assert "parent-session" not in json.dumps(result)


@pytest.mark.parametrize(("snapshot_count", "expected_output"), [(2, None), (3, 15)])
def test_codex_missing_counter_is_baseline_not_first_observed_delta(
    tmp_path, snapshot_count, expected_output
):
    root = tmp_path / "sessions"
    snapshots = [
        {"input_tokens": 100, "cached_input_tokens": 10},
        {"input_tokens": 110, "cached_input_tokens": 11, "output_tokens": 40},
        {"input_tokens": 120, "cached_input_tokens": 12, "output_tokens": 55},
    ][:snapshot_count]
    rows = [
        _codex_row("session_meta", {"id": "missing-counter"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
    ]
    rows.extend(
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": snapshot}},
            NOW.isoformat(),
        )
        for snapshot in snapshots
    )
    _write_rows(root / "2026" / "12" / "03" / "rollout-missing-counter.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    model = _model(result, "gpt-6.1-sol")
    assert model["input_tokens"] == snapshots[-1]["input_tokens"]
    assert model["output_tokens"] == expected_output
    assert model["coverage_partial"] is True


def test_codex_model_delta_across_a_b_a_transitions_stays_unknown(tmp_path):
    root = tmp_path / "sessions"
    rows = [
        _codex_row("session_meta", {"id": "model-transition"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(100, 20, 40, 5)}},
            NOW.isoformat(),
        ),
        _codex_row("turn_context", {"model": "gpt-6.1-terra"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(150, 30, 60, 8)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-model-transition.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    known = _model(result, "gpt-6.1-sol")
    ambiguous = _model(result, UNKNOWN_MODEL)
    assert result["status"] == "partial"
    assert (known["input_tokens"], known["output_tokens"]) == (100, 40)
    assert (ambiguous["input_tokens"], ambiguous["output_tokens"]) == (50, 20)
    assert (result["totals"]["input_tokens"], result["totals"]["output_tokens"]) == (150, 60)


@pytest.mark.parametrize("duplicate_location", ["root", "payload", "info", "counter"])
def test_codex_duplicate_relevant_metadata_key_invalidates_line(tmp_path, duplicate_location):
    root = tmp_path / "sessions"
    path = root / "2026" / "12" / "03" / "rollout-duplicate.jsonl"
    path.parent.mkdir(parents=True)
    _write_rows(
        path,
        [
            _codex_row("session_meta", {"id": "duplicate-metadata"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        ],
    )
    total = (
        '{"input_tokens":8,"cached_input_tokens":2,"output_tokens":4,'
        '"reasoning_output_tokens":1,"total_tokens":12}'
    )
    info = '{"total_token_usage":' + total + "}"
    payload = '{"type":"token_count","info":' + info + "}"
    if duplicate_location == "counter":
        total = (
            '{"input_tokens":8,"input_tokens":999,"cached_input_tokens":2,'
            '"output_tokens":4,"reasoning_output_tokens":1,"total_tokens":12}'
        )
        payload = '{"type":"token_count","info":{"total_token_usage":' + total + "}}"
        row = '{"type":"event_msg","payload":' + payload + "}"
    elif duplicate_location == "info":
        row = (
            '{"type":"event_msg","payload":{"type":"token_count","info":'
            + info
            + ',"info":'
            + info
            + "}}"
        )
    elif duplicate_location == "payload":
        row = '{"type":"event_msg","payload":' + payload + ',"payload":' + payload + "}"
    else:
        row = '{"type":"event_msg","type":"event_msg","payload":' + payload + "}"
    row = row[:-1] + ',"ignored":{"text":"PRIVATE_DUPLICATE_CONTENT"}}'
    with path.open("a", encoding="utf-8") as stream:
        stream.write(row + "\n")

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert "PRIVATE_DUPLICATE_CONTENT" not in json.dumps(result)


def test_codex_compressed_only_rollout_is_unsupported_without_opening_placeholder(
    tmp_path, monkeypatch
):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "sessions"
    compressed = root / "2026" / "12" / "03" / "rollout-compressed.jsonl.zst"
    compressed.parent.mkdir(parents=True)
    compressed.write_bytes(b"not a JSONL stream; placeholder only")
    monkeypatch.setattr(
        cli_history,
        "_open_guarded",
        lambda *_args, **_kwargs: pytest.fail("compressed placeholder must not be opened"),
    )

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert result["totals"]["input_tokens"] is None


def test_codex_plain_rollout_wins_over_compressed_sibling_without_partial(tmp_path):
    root = tmp_path / "sessions"
    plain = root / "2026" / "12" / "03" / "rollout-pair.jsonl"
    _write_rows(
        plain,
        [
            _codex_row("session_meta", {"id": "plain-preferred"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
            _codex_row(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": _total(7, 1, 3, 0)}},
                NOW.isoformat(),
            ),
        ],
    )
    plain.with_name("rollout-pair.jsonl.zst").write_bytes(b"ignored compressed sibling")

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "available"
    assert result["coverage_partial"] is False
    assert _model(result, "gpt-6.1-sol")["input_tokens"] == 7


def test_codex_sessions_rejects_flat_rollout_while_archived_flat_is_supported(tmp_path):
    sessions = tmp_path / "sessions"
    archive = tmp_path / "archived_sessions"
    session_rows = [
        _codex_row("session_meta", {"id": "flat-session"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(7, 1, 3, 0)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(sessions / "rollout-outside.jsonl", session_rows)
    _write_rows(archive / "rollout-archived.jsonl", session_rows)

    invalid = read_codex_history(consent_granted=True, roots=(sessions,), now=NOW, timezone=UTC)
    valid = read_codex_history(consent_granted=True, roots=(archive,), now=NOW, timezone=UTC)

    assert invalid["status"] == "partial"
    assert invalid["models"] == []
    assert valid["status"] == "available"
    assert _model(valid, "gpt-6.1-sol")["input_tokens"] == 7


def test_codex_cache_write_read_and_reasoning_remain_subsets(tmp_path):
    root = tmp_path / "sessions"
    total = {
        "input_tokens": 11,
        "cached_input_tokens": 2,
        "cache_write_input_tokens": 5,
        "output_tokens": 10,
        "reasoning_output_tokens": 3,
        "total_tokens": 21,
    }
    rows = [
        _codex_row("session_meta", {"id": "cache-subsets"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": total}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-cache-subsets.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    model = _model(result, "gpt-6.1-sol")
    assert result["status"] == "available"
    assert (model["input_tokens"], model["cache_read_tokens"], model["cache_write_tokens"]) == (
        11,
        2,
        5,
    )
    assert model["output_tokens"] == 10
    assert (result["totals"]["input_tokens"], result["totals"]["output_tokens"]) == (11, 10)


def test_codex_max_total_bytes_stops_before_next_file(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    rows_a = [
        _codex_row("session_meta", {"id": "bytes-a"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(10, 1, 4, 0)}},
            NOW.isoformat(),
        ),
    ]
    rows_b = [
        _codex_row("session_meta", {"id": "bytes-b"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(20, 2, 8, 0)}},
            NOW.isoformat(),
        ),
    ]
    first = _write_rows(root / "rollout-a.jsonl", rows_a)
    second = _write_rows(root / "rollout-b.jsonl", rows_b)
    # Budget reads newest mtime first; make rollout-a.jsonl the newer transcript so it is kept.
    os.utime(second, (1_600_000_000, 1_600_000_000))
    monkeypatch.setattr(
        cli_history, "MAX_TOTAL_BYTES", first.stat().st_size + second.stat().st_size - 1
    )

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert _model(result, "gpt-6.1-sol")["input_tokens"] == 10


def test_codex_max_records_stops_before_next_record(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    rows = [
        _codex_row("session_meta", {"id": "record-limit"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(10, 1, 4, 0)}},
            NOW.isoformat(),
        ),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(20, 2, 8, 0)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "rollout-record-limit.jsonl", rows)
    monkeypatch.setattr(cli_history, "MAX_RECORDS", 3)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert _model(result, "gpt-6.1-sol")["input_tokens"] == 10


def test_record_limit_marks_partial_without_reading_extra_byte(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    path = _write_rows(
        root / "rollout-no-extra-read.jsonl",
        [
            _codex_row("session_meta", {"id": "no-extra-read"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        ],
    )

    class TrackedStream:
        def __init__(self):
            self.stream = path.open("rb")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.stream.close()

        def readline(self, size=-1):
            return self.stream.readline(size)

        def read(self, _size=-1):
            pytest.fail("record limit must not read a byte beyond record budget")

    stream = TrackedStream()
    monkeypatch.setattr(cli_history, "_open_guarded", lambda *_args, **_kwargs: stream)
    consumed = []
    bytes_read, records_read, partial = cli_history._read_rows(
        root,
        path,
        "codex",
        threading.Event(),
        time.monotonic() + MAX_SCAN_SECONDS,
        MAX_FILE_BYTES,
        1,
        lambda row: consumed.append(row) or True,
    )[:3]

    assert bytes_read == len(path.read_bytes().splitlines(keepends=True)[0])
    assert records_read == 1
    # Record budget ends the cycle; the unread remainder is pending, not malformed data.
    assert partial is False
    assert len(consumed) == 1


def test_codex_max_json_depth_rejects_deep_ignored_content(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    rows = [
        _codex_row("session_meta", {"id": "depth-limit"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
    ]
    path = _write_rows(root / "rollout-depth-limit.jsonl", rows)
    payload = {
        "type": "token_count",
        "info": {"total_token_usage": _total(10, 1, 4, 0)},
        "ignored": {"a": {"b": {"c": {"d": "PRIVATE_DEEP_SENTINEL"}}}},
    }
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(_codex_row("event_msg", payload, NOW.isoformat())) + "\n")
    monkeypatch.setattr(cli_history, "MAX_JSON_DEPTH", 4)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert "PRIVATE_DEEP_SENTINEL" not in json.dumps(result)


def test_codex_max_scan_seconds_uses_injected_clock_without_sleep(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    _write_rows(
        root / "rollout-deadline.jsonl",
        [
            _codex_row("session_meta", {"id": "deadline"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
            _codex_row(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": _total(10, 1, 4, 0)}},
                NOW.isoformat(),
            ),
        ],
    )

    class FakeClock:
        calls = 0

        def monotonic(self):
            self.calls += 1
            return 0.0 if self.calls < 4 else 4.0

    clock = FakeClock()
    monkeypatch.setattr(cli_history, "time", SimpleNamespace(monotonic=clock.monotonic))

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    # Exact clock-read count is an implementation detail; the contract is that the injected
    # deadline (4.0 s) is observed and the scan stops partial without sleeping.
    assert clock.calls >= 4
    assert result["status"] == "partial"
    assert result["models"] == []


def test_codex_max_files_isolated_by_fixed_clock(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "archived_sessions"
    for index in range(6):
        _write_rows(
            root / f"rollout-{index}.jsonl",
            [
                _codex_row("session_meta", {"id": f"file-{index}"}, NOW.isoformat()),
                _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
                _codex_row(
                    "event_msg",
                    {
                        "type": "token_count",
                        "info": {"total_token_usage": _total(1, 0, 1, 0)},
                    },
                    NOW.isoformat(),
                ),
            ],
        )
    read_paths = []
    original_reader = cli_history._advance_cursor

    def tracked_reader(*args, **kwargs):
        read_paths.append(args[2])
        return original_reader(*args, **kwargs)

    monkeypatch.setattr(cli_history, "MAX_FILES", 5)
    monkeypatch.setattr(cli_history, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(cli_history, "_advance_cursor", tracked_reader)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert len(read_paths) == 5
    assert result["status"] == "partial"
    assert _model(result, "gpt-6.1-sol")["input_tokens"] == 5


def test_claude_max_total_bytes_stops_before_next_file(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    first = _write_rows(root / "project" / "a.jsonl", [_claude_usage_row(1, input_tokens=12)])
    second = _write_rows(root / "project" / "b.jsonl", [_claude_usage_row(2, input_tokens=99)])
    # Budget reads newest mtime first; make a.jsonl the newer transcript so it is kept.
    os.utime(second, (1_600_000_000, 1_600_000_000))
    monkeypatch.setattr(
        cli_history, "MAX_TOTAL_BYTES", first.stat().st_size + second.stat().st_size - 1
    )

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert _model(result, "claude-sonnet-4-5")["input_tokens"] == 12


def test_claude_max_records_stops_before_next_record(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    _write_rows(
        root / "project" / "session.jsonl",
        [_claude_usage_row(1, input_tokens=12), _claude_usage_row(2, input_tokens=99)],
    )
    monkeypatch.setattr(cli_history, "MAX_RECORDS", 1)

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert _model(result, "claude-sonnet-4-5")["input_tokens"] == 12


def test_claude_max_json_depth_rejects_deep_ignored_content(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    path = _write_rows(root / "project" / "session.jsonl", [])
    row = _claude_usage_row(1)
    row["message"]["content"] = {"a": {"b": {"c": {"d": "PRIVATE_CLAUDE_DEPTH_SENTINEL"}}}}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")
    monkeypatch.setattr(cli_history, "MAX_JSON_DEPTH", 4)

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert "PRIVATE_CLAUDE_DEPTH_SENTINEL" not in json.dumps(result)


def test_claude_max_scan_seconds_uses_injected_clock_without_sleep(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    _write_rows(root / "project" / "session.jsonl", [_claude_usage_row(1)])

    class FakeClock:
        calls = 0

        def monotonic(self):
            self.calls += 1
            return 0.0 if self.calls < 7 else 4.0

    clock = FakeClock()
    monkeypatch.setattr(cli_history, "time", SimpleNamespace(monotonic=clock.monotonic))

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert clock.calls == 7
    assert result["status"] == "partial"
    assert result["models"] == []


def test_claude_max_files_isolated_by_fixed_clock(tmp_path, monkeypatch):
    import neuralmeter.cli_history as cli_history

    root = tmp_path / "projects"
    for index in range(6):
        _write_rows(
            root / "project" / f"session-{index}.jsonl",
            [_claude_usage_row(index, input_tokens=1)],
        )
    monkeypatch.setattr(cli_history, "MAX_FILES", 5)
    monkeypatch.setattr(cli_history, "time", SimpleNamespace(monotonic=lambda: 0.0))

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert _model(result, "claude-sonnet-4-5")["input_tokens"] == 5


def test_codex_counter_reset_invalidates_ambiguous_totals(tmp_path):
    root = tmp_path / "sessions"
    rows = [
        _codex_row("session_meta", {"id": "session-reset"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(20, 2, 10, 1)}},
            NOW.isoformat(),
        ),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(5, 1, 3, 0)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-reset.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    model = _model(result, "gpt-6.1-sol")
    assert model["input_tokens"] is None
    assert model["output_tokens"] is None
    assert model["coverage_partial"] is True


def test_codex_observed_zero_counters_remain_known_zero(tmp_path):
    root = tmp_path / "sessions"
    _write_rows(
        root / "2026" / "12" / "03" / "rollout-zero.jsonl",
        [
            _codex_row("session_meta", {"id": "observed-zero"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
            _codex_row(
                "event_msg",
                {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 0,
                            "cached_input_tokens": 0,
                            "output_tokens": 0,
                            "reasoning_output_tokens": 0,
                            "total_tokens": 0,
                        }
                    },
                },
                NOW.isoformat(),
            ),
        ],
    )

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    model = _model(result, "gpt-6.1-sol")
    assert result["status"] == "available"
    assert (model["input_tokens"], model["output_tokens"]) == (0, 0)


def test_codex_archived_duplicate_session_is_not_counted_twice(tmp_path):
    sessions = tmp_path / "sessions"
    archived = tmp_path / "archived_sessions"
    rows = [
        _codex_row("session_meta", {"id": "same-session"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": _total(8, 2, 4, 1)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(sessions / "2026" / "12" / "03" / "rollout-a.jsonl", rows)
    _write_rows(archived / "rollout-a.jsonl", rows)

    result = read_codex_history(
        consent_granted=True,
        roots=(sessions, archived),
        now=NOW,
        timezone=UTC,
    )

    assert result["status"] == "available"
    assert _model(result, "gpt-6.1-sol")["input_tokens"] == 8


def test_codex_identical_session_usage_copies_deduplicate_ignoring_conversation(
    tmp_path, monkeypatch
):
    base = tmp_path / "codex"
    sessions = base / "sessions"
    archived = base / "archived_sessions"
    monkeypatch.setenv("CODEX_HOME", str(base))
    usage = _total(10, 2, 4, 1)
    stamp = NOW.isoformat()
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-a.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [("gpt-6.1-sol", stamp, usage)],
        ignored_text="SYNTHETIC_CONVERSATION_ALPHA",
    )
    _write_codex_session_copy(
        archived / "rollout-b.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [("gpt-6.1-sol", stamp, usage)],
        ignored_text="SYNTHETIC_CONVERSATION_BETA",
    )

    default_order = read_codex_history(consent_granted=True, now=NOW, timezone=UTC)
    reverse_order = read_codex_history(
        consent_granted=True, roots=(archived, sessions), now=NOW, timezone=UTC
    )

    assert default_order == reverse_order
    assert default_order["status"] == "available"
    assert default_order["totals"]["input_tokens"] == 10
    assert default_order["totals"]["output_tokens"] == 4
    assert _model(default_order, "gpt-6.1-sol")["input_tokens"] == 10
    assert "SYNTHETIC_SHARED_SESSION" not in json.dumps(default_order)
    assert "SYNTHETIC_CONVERSATION" not in json.dumps(default_order)


def test_codex_divergent_duplicate_session_is_unknown_in_both_orders_and_keeps_unique_session(
    tmp_path, monkeypatch
):
    base = tmp_path / "codex"
    sessions = base / "sessions"
    archived = base / "archived_sessions"
    monkeypatch.setenv("CODEX_HOME", str(base))
    stamp = NOW.isoformat()
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-a.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [("gpt-6.1-sol", stamp, _total(10, 0, 4, 0))],
    )
    _write_codex_session_copy(
        archived / "rollout-b.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [("gpt-6.1-sol", stamp, _total(90, 0, 9, 0))],
    )
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-unique.jsonl",
        "SYNTHETIC_UNIQUE_SESSION",
        [("gpt-6.1-sol", stamp, _total(7, 1, 3, 0))],
    )

    default_order = read_codex_history(consent_granted=True, now=NOW, timezone=UTC)
    reverse_order = read_codex_history(
        consent_granted=True, roots=(archived, sessions), now=NOW, timezone=UTC
    )

    assert default_order == reverse_order
    assert default_order["status"] == "partial"
    assert default_order["coverage_partial"] is True
    assert _model(default_order, UNKNOWN_MODEL)["input_tokens"] is None
    assert _model(default_order, UNKNOWN_MODEL)["output_tokens"] is None
    unique = _model(default_order, "gpt-6.1-sol")
    assert (unique["input_tokens"], unique["output_tokens"]) == (7, 3)
    assert default_order["totals"]["input_tokens"] is None
    assert default_order["totals"]["output_tokens"] is None
    for period in ("today", "last_7_days", "history"):
        payload = default_order["periods"][period]
        assert payload["partial"] is True
        assert payload["coverage_partial"] is True
        unknown = next(row for row in payload["models"] if row["model"] == UNKNOWN_MODEL)
        assert unknown["input_tokens"] is None
        assert unknown["output_tokens"] is None


@pytest.mark.parametrize("conflict_field", ["input", "output", "cache"])
@pytest.mark.parametrize("independent_model", ["gpt-6.1-sol", "synthetic-nonpublic-model"])
def test_codex_conflict_preserves_independent_subtotal_without_fabricating_totals(
    tmp_path, monkeypatch, independent_model, conflict_field
):
    base = tmp_path / "codex"
    sessions = base / "sessions"
    archived = base / "archived_sessions"
    monkeypatch.setenv("CODEX_HOME", str(base))
    stamp = NOW.isoformat()
    conflicting = {"input": (10, 2, 4), "output": (10, 2, 4), "cache": (10, 2, 4)}
    divergent = dict(conflicting)
    divergent[conflict_field] = {
        "input": (90, 2, 4),
        "output": (10, 2, 9),
        "cache": (10, 8, 4),
    }[conflict_field]
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-conflict-a.jsonl",
        "SYNTHETIC_CONFLICT_SESSION",
        [("gpt-6.1-sol", stamp, _total(*conflicting[conflict_field], 0))],
    )
    _write_codex_session_copy(
        archived / "rollout-conflict-b.jsonl",
        "SYNTHETIC_CONFLICT_SESSION",
        [("gpt-6.1-sol", stamp, _total(*divergent[conflict_field], 0))],
    )
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-independent.jsonl",
        "SYNTHETIC_INDEPENDENT_SESSION",
        [(independent_model, stamp, _total(7, 0, 3, 0))],
    )

    default_order = read_codex_history(consent_granted=True, now=NOW, timezone=UTC)
    reverse_order = read_codex_history(
        consent_granted=True, roots=(archived, sessions), now=NOW, timezone=UTC
    )

    assert default_order == reverse_order
    assert default_order["status"] == "partial"
    assert default_order["coverage_partial"] is True
    independent_name = (
        UNKNOWN_MODEL if independent_model.startswith("synthetic-") else independent_model
    )
    independent = _model(default_order, independent_name)
    assert (independent["input_tokens"], independent["output_tokens"]) == (7, 3)
    assert independent["coverage_partial"] is True
    assert default_order["totals"]["input_tokens"] is None
    assert default_order["totals"]["output_tokens"] is None
    for period in ("today", "last_7_days", "history"):
        payload = default_order["periods"][period]
        period_row = _model(payload, independent_name)
        assert (period_row["input_tokens"], period_row["output_tokens"]) == (7, 3)
        assert period_row["coverage_partial"] is True
    serialized = json.dumps(default_order, ensure_ascii=False)
    assert "SYNTHETIC_CONFLICT_SESSION" not in serialized
    assert "SYNTHETIC_INDEPENDENT_SESSION" not in serialized
    assert "synthetic-nonpublic-model" not in serialized


def test_codex_invalid_fields_do_not_erase_independent_model_subtotals(tmp_path):
    root = tmp_path / "sessions"
    stamp = NOW.isoformat()
    _write_codex_session_copy(
        root / "2026" / "12" / "03" / "rollout-invalid.jsonl",
        "SYNTHETIC_INVALID_SESSION",
        [("gpt-6.1-sol", stamp, _total(2, 5, 4, 0))],
    )
    _write_codex_session_copy(
        root / "2026" / "12" / "03" / "rollout-independent.jsonl",
        "SYNTHETIC_VALID_SESSION",
        [("gpt-6.1-sol", stamp, _total(7, 0, 3, 0))],
    )

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    model = _model(result, "gpt-6.1-sol")
    assert result["status"] == "partial"
    assert (model["input_tokens"], model["output_tokens"], model["cache_read_tokens"]) == (7, 7, 0)
    assert model["coverage_partial"] is True
    assert result["totals"]["input_tokens"] is None
    assert result["totals"]["output_tokens"] == 7
    assert "SYNTHETIC_INVALID_SESSION" not in json.dumps(result)
    assert "SYNTHETIC_VALID_SESSION" not in json.dumps(result)


@pytest.mark.parametrize("variant", ["prefix", "truncated", "missing_output"])
def test_codex_incomplete_or_prefix_duplicate_never_gets_precedence(tmp_path, variant):
    sessions = tmp_path / "sessions"
    archived = tmp_path / "archived_sessions"
    stamp = NOW.isoformat()
    if variant == "prefix":
        left = [("gpt-6.1-sol", stamp, _total(10, 0, 4, 0))]
        right = [
            ("gpt-6.1-sol", stamp, _total(10, 0, 4, 0)),
            ("gpt-6.1-sol", (NOW + timedelta(minutes=1)).isoformat(), _total(20, 0, 8, 0)),
        ]
        right_incomplete = False
        right_path = archived / "rollout-b.jsonl"
    elif variant == "truncated":
        left = [("gpt-6.1-sol", stamp, _total(10, 0, 4, 0))]
        right = [("gpt-6.1-sol", stamp, _total(90, 0, 9, 0))]
        right_incomplete = True
        right_path = archived / "rollout-b.jsonl"
    else:
        left = [("gpt-6.1-sol", stamp, {"input_tokens": 10, "cached_input_tokens": 0})]
        right = [("gpt-6.1-sol", stamp, _total(10, 0, 4, 0))]
        right_incomplete = False
        right_path = archived / "rollout-b.jsonl"
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-a.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        left,
    )
    _write_codex_session_copy(
        right_path,
        "SYNTHETIC_SHARED_SESSION",
        right,
        incomplete=right_incomplete,
    )

    default_order = read_codex_history(
        consent_granted=True,
        roots=(sessions, archived),
        now=NOW,
        timezone=UTC,
    )
    reverse_order = read_codex_history(
        consent_granted=True,
        roots=(archived, sessions),
        now=NOW,
        timezone=UTC,
    )

    assert default_order == reverse_order
    assert default_order["status"] == "partial"
    assert default_order["coverage_partial"] is True
    unknown = _model(default_order, UNKNOWN_MODEL)
    assert unknown["input_tokens"] is None
    assert unknown["output_tokens"] is None
    assert default_order["totals"]["input_tokens"] is None
    assert default_order["totals"]["output_tokens"] is None


def test_codex_equal_total_with_model_and_period_divergence_stays_unknown(tmp_path):
    sessions = tmp_path / "sessions"
    archived = tmp_path / "archived_sessions"
    _write_codex_session_copy(
        sessions / "2026" / "12" / "03" / "rollout-a.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [("gpt-6.1-sol", NOW.isoformat(), _total(10, 0, 4, 0))],
    )
    _write_codex_session_copy(
        archived / "rollout-b.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        [
            (
                "gpt-5.1",
                (NOW - timedelta(days=8)).isoformat(),
                _total(10, 0, 4, 0),
            )
        ],
    )

    default_order = read_codex_history(
        consent_granted=True,
        roots=(sessions, archived),
        now=NOW,
        timezone=UTC,
    )
    reverse_order = read_codex_history(
        consent_granted=True,
        roots=(archived, sessions),
        now=NOW,
        timezone=UTC,
    )

    assert default_order == reverse_order
    assert default_order["status"] == "partial"
    assert _model(default_order, UNKNOWN_MODEL)["input_tokens"] is None
    assert _model(default_order, UNKNOWN_MODEL)["output_tokens"] is None
    assert default_order["totals"]["input_tokens"] is None
    assert default_order["totals"]["output_tokens"] is None
    assert default_order["periods"]["history"]["observed_start"] is None
    assert default_order["periods"]["history"]["observed_end"] is None
    for period in ("today", "last_7_days", "history"):
        row = next(
            item
            for item in default_order["periods"][period]["models"]
            if item["model"] == UNKNOWN_MODEL
        )
        assert row["input_tokens"] is None
        assert row["output_tokens"] is None


def test_codex_last_usage_only_is_not_proved_billable_consumption(tmp_path):
    root = tmp_path / "sessions"
    rows = [
        _codex_row("session_meta", {"id": "last-only"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"last_token_usage": _total(5, 1, 2, 0)}},
            NOW.isoformat(),
        ),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"last_token_usage": _total(5, 1, 7, 2)}},
            NOW.isoformat(),
        ),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"last_token_usage": _total(3, 0, 4, 1)}},
            NOW.isoformat(),
        ),
    ]
    _write_rows(root / "2026" / "12" / "03" / "rollout-last.jsonl", rows)

    result = read_codex_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert result["totals"]["input_tokens"] is None
    assert result["totals"]["output_tokens"] is None


def test_history_requires_literal_consent_and_pre_cancel_stops(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    _write_rows(root / "project" / "session.jsonl", [])
    monkeypatch.setattr(
        "neuralmeter.cli_history._claude_files",
        lambda *_: pytest.fail("filesystem read without consent"),
    )

    result = read_claude_history(consent_granted=1, roots=(root,))
    assert result["status"] == "consent_required"
    cancel = threading.Event()
    cancel.set()
    assert (
        read_codex_history(
            consent_granted=True, roots=(tmp_path / "sessions",), cancel_event=cancel
        )["status"]
        == "cancelled"
    )


def test_history_file_limit_marks_partial_without_parsing_content(tmp_path):
    root = tmp_path / "projects"
    path = root / "project" / "session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"X" * (MAX_FILE_BYTES + 1))

    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)

    assert result["status"] == "partial"
    assert result["models"] == []
    assert "X" not in json.dumps(result)


@pytest.mark.parametrize("source", ["claude_history", "codex_history"])
def test_legacy_quota_consent_does_not_enable_history_reader(tmp_path, monkeypatch, source):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps({"claude_cli_enabled": True, "codex_cli_enabled": True}),
        encoding="utf-8",
    )
    calls: list[str] = []

    def forbidden_history(_cancel):
        calls.append(source)
        pytest.fail("history must remain opt-out without separate consent")

    readers = {
        "claude": lambda _cancel: SimpleNamespace(
            status="not_authenticated",
            auth_status="not_authenticated",
            observed_at=NOW,
            five_hour=SimpleNamespace(percent=None, reset_at=None),
            seven_day=SimpleNamespace(percent=None, reset_at=None),
        ),
        "codex": lambda _cancel: SimpleNamespace(
            status="not_authenticated", windows=(), observed_at=NOW, coverage_partial=False
        ),
        "antigravity_cli": lambda _cancel: {"status": "no_local_data", "models": [], "periods": {}},
        "antigravity_cli_quota": lambda _cancel: SimpleNamespace(status="not_connected"),
        "antigravity": lambda _cancel: SimpleNamespace(
            status="not_connected", buckets=(), observed_at=NOW, identity=None
        ),
        "claude_history": forbidden_history,
        "codex_history": forbidden_history,
    }
    monkeypatch.setattr(web._SourceService, "_readers", staticmethod(lambda: readers))
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(dict))
    service = web.LocalSourceService(tmp_path)
    try:
        assert service.settings["claude_cli_enabled"] is True
        assert service.settings["codex_cli_enabled"] is True
        assert service.settings.get("claude_cli_usage_enabled") is None
        assert service.settings.get("codex_cli_usage_enabled") is None
        assert not service.workers[source].enabled
        assert service.get_snapshot()["sources"][source]["consent"] is False
        assert calls == []
    finally:
        service.close()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())


def test_service_http_and_hud_share_three_opted_in_history_snapshots(qapp, tmp_path, monkeypatch):
    from neuralmeter.web import LocalDashboard

    claude_root = tmp_path / "claude" / "projects"
    codex_root = tmp_path / "codex" / "sessions"
    agy_root = tmp_path / "agy"
    _write_rows(
        claude_root / "project" / "session.jsonl",
        [_claude_row("request-api", 14, NOW.isoformat(), uuid="api-row", input=10)],
    )
    _write_rows(
        codex_root / "2026" / "12" / "03" / "rollout-api.jsonl",
        [
            _codex_row("session_meta", {"id": "session-api"}, NOW.isoformat()),
            _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
            _codex_row(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": _total(20, 5, 8, 2)}},
                NOW.isoformat(),
            ),
        ],
    )
    _write_rows(
        agy_root / "session-001" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "type": "PLANNER_RESPONSE",
                "model": "gemini-2.5-flash",
                "input_tokens": 6,
                "output_tokens": 7,
                "timestamp": NOW.isoformat(),
            }
        ],
    )
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "claude_cli_usage_enabled": True,
                "codex_cli_usage_enabled": True,
                "antigravity_cli_usage_enabled": True,
                "claude_cli_enabled": False,
                "codex_cli_enabled": False,
            }
        ),
        encoding="utf-8",
    )
    original_settings_bytes = settings_path.read_bytes()
    forbidden_calls = []

    def forbidden_quota(_cancel):
        forbidden_calls.append("quota")
        pytest.fail("history opt-in must not invoke quota readers")

    readers = {
        "claude": forbidden_quota,
        "codex": forbidden_quota,
        "antigravity": forbidden_quota,
        "antigravity_cli_quota": forbidden_quota,
        "claude_history": lambda cancel: read_claude_history(
            consent_granted=True, roots=(claude_root,), cancel_event=cancel, now=NOW, timezone=UTC
        ),
        "codex_history": lambda cancel: read_codex_history(
            consent_granted=True, roots=(codex_root,), cancel_event=cancel, now=NOW, timezone=UTC
        ),
        "antigravity_cli": lambda cancel: read_antigravity_usage(
            consent_granted=True, roots=(agy_root,), cancel_event=cancel, now=NOW, timezone=UTC
        ),
    }
    monkeypatch.setattr(web._SourceService, "_readers", staticmethod(lambda: readers))
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(dict))
    service = web.LocalSourceService(tmp_path)
    dashboard = LocalDashboard(port=0, service=service, owns_service=False)
    hud = HudWindow()
    dashboard.start(open_browser=False)
    try:
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            snapshot = service.get_snapshot()
            statuses = [
                snapshot["sources"][name]["status"]
                for name in ("claude_history", "codex_history", "antigravity_cli")
            ]
            if statuses == ["available", "available", "available"]:
                break
            time.sleep(0.01)
        assert statuses == ["available", "available", "available"]
        assert service.get_snapshot()["sources"]["claude"]["consent"] is False
        assert service.get_snapshot()["sources"]["codex"]["consent"] is False
        with urlopen(dashboard.url + "api/snapshot", timeout=3) as response:
            api = json.loads(response.read())
        payloads = _hud_payloads_from_snapshot(api)
        hud.set_cli_status(payloads["claude"])
        hud.set_codex_status(payloads["codex"])
        hud.set_antigravity_cli_status(payloads["antigravity_cli"])
        assert api["sources"]["claude_history"]["totals"]["input_tokens"] == 10
        assert api["sources"]["codex_history"]["totals"]["input_tokens"] == 20
        assert api["sources"]["antigravity_cli"]["totals"]["input_tokens"] == 6
        assert "entrada 10" in hud.cli_status.toolTip()
        assert "entrada 20" in hud.codex_status.toolTip()
        assert hud._payloads["antigravity_cli"]["totals"]["input_tokens"] == 6
        assert "6 entrada" not in hud.antigravity_status.text()
        assert "6 entrada" not in hud.antigravity_status.toolTip()
        assert forbidden_calls == []
        assert settings_path.read_bytes() == original_settings_bytes
    finally:
        dashboard.close()
        service.close()
        hud.close()
    assert not dashboard.thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
