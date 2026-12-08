"""Incremental CLI history scanner: cursors, partial lines, rotation, dedupe, cycles (synthetic)."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

import neuralmeter.cli_history as cli_history
from neuralmeter.cli_history import (
    HistoryCache,
    read_claude_history,
    read_codex_history,
)
from tests.test_cli_history import _codex_row, _model, _total

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


def _claude(index: int, model: str, output: int, *, input_tokens: int, uuid: str | None = None):
    return {
        "type": "assistant",
        "uuid": uuid or f"uuid-{index}",
        "requestId": f"req-{index}",
        "timestamp": NOW.isoformat(),
        "message": {
            "id": f"msg-{index}",
            "model": model,
            "usage": {"input_tokens": input_tokens, "output_tokens": output},
        },
    }


def _line(row: dict) -> bytes:
    return (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")


def _append(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        stream.write(data)


def _bump_mtime(path: Path, seconds: int) -> None:
    stamp = time.time() + seconds
    os.utime(path, (stamp, stamp))


def test_append_reads_only_delta_and_unchanged_file_is_not_opened(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    path = root / "p" / "a.jsonl"
    _append(path, _line(_claude(1, "claude-opus-4-1", 4, input_tokens=10)))
    cache = HistoryCache()
    first = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert _model(first, "claude-opus-4-1", "history")["input_tokens"] == 10

    _append(path, _line(_claude(2, "claude-opus-4-1", 4, input_tokens=5)))
    second = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert _model(second, "claude-opus-4-1", "history")["input_tokens"] == 15
    assert second["status"] == "available"

    opened = []
    monkeypatch.setattr(cli_history, "_open_guarded", lambda *a, **k: opened.append(a) or _none())
    third = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert opened == []  # no size/mtime change: stat only
    assert _model(third, "claude-opus-4-1", "history")["input_tokens"] == 15


class _none:
    def __enter__(self):
        return None

    def __exit__(self, *_args):
        return False


def test_unterminated_last_line_is_retried_not_counted_early(tmp_path):
    root = tmp_path / "projects"
    path = root / "p" / "a.jsonl"
    row = _line(_claude(1, "claude-opus-4-1", 4, input_tokens=7))
    path.parent.mkdir(parents=True)
    path.write_bytes(row[:-1])  # JSON complete but newline not yet written
    cache = HistoryCache()
    early = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert early["status"] == "no_local_data" or early["models"] == []
    assert early["coverage_partial"] is True  # pending bytes stay visible as partial
    _append(path, b"\n")
    late = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert _model(late, "claude-opus-4-1", "history")["input_tokens"] == 7
    assert late["coverage_partial"] is False


def test_truncation_and_same_size_rewrite_restart_the_file(tmp_path):
    root = tmp_path / "projects"
    path = root / "p" / "a.jsonl"
    _append(path, _line(_claude(1, "claude-opus-4-1", 4, input_tokens=100)))
    cache = HistoryCache()
    read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)

    path.write_bytes(_line(_claude(2, "claude-opus-4-1", 4, input_tokens=3)))  # rotated shorter
    _bump_mtime(path, 5)
    after = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert _model(after, "claude-opus-4-1", "history")["input_tokens"] == 3

    old = _line(_claude(3, "claude-opus-4-1", 4, input_tokens=50))
    path.write_bytes(old + _line(_claude(4, "claude-opus-4-1", 4, input_tokens=1)))
    _bump_mtime(path, 10)
    read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)
    # Same-size-prefix rewrite with changed bytes: tail signature mismatch forces a re-read.
    replacement = _line(_claude(9, "claude-opus-4-1", 4, input_tokens=60))
    path.write_bytes(replacement + _line(_claude(10, "claude-opus-4-1", 4, input_tokens=2)))
    _bump_mtime(path, 20)
    final = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert _model(final, "claude-opus-4-1", "history")["input_tokens"] == 62


def test_claude_dedupe_across_files_keeps_maximum_and_counts_once(tmp_path):
    root = tmp_path / "projects"
    first = root / "p1" / "a.jsonl"
    second = root / "p2" / "b.jsonl"
    # Same message/request id in two transcripts (streamed partial updates): merge by maximum.
    # A repeated row uuid is a replay and is counted once (covered by the existing suite).
    _append(first, _line(_claude(1, "claude-opus-4-1", 4, input_tokens=10, uuid="row-a")))
    _append(second, _line(_claude(1, "claude-opus-4-1", 9, input_tokens=12, uuid="row-b")))
    cache = HistoryCache()
    result = read_claude_history(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    row = _model(result, "claude-opus-4-1", "history")
    assert row["input_tokens"] == 12 and row["output_tokens"] == 9


def test_codex_prefers_last_token_usage_and_ignores_repeated_snapshot(tmp_path):
    root = tmp_path / "sessions" / "2026" / "12" / "03"
    path = root / "rollout-2026-12-03-x.jsonl"
    total_1 = _total(10, 0, 4, 0)
    rows = [
        _codex_row("session_meta", {"id": "sess-1"}, NOW.isoformat()),
        _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
        _codex_row(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": total_1,
                    "last_token_usage": {"input_tokens": 10, "output_tokens": 4},
                },
            },
            NOW.isoformat(),
        ),
        # Repeated cumulative snapshot: must not add usage again.
        _codex_row(
            "event_msg",
            {"type": "token_count", "info": {"total_token_usage": total_1}},
            NOW.isoformat(),
        ),
        _codex_row(
            "event_msg",
            {
                "type": "token_count",
                "info": {
                    "total_token_usage": _total(30, 0, 9, 0),
                    "last_token_usage": {"input_tokens": 20, "output_tokens": 5},
                },
            },
            NOW.isoformat(),
        ),
    ]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(_line(row) for row in rows))
    result = read_codex_history(
        consent_granted=True,
        roots=(tmp_path / "sessions",),
        now=NOW,
        timezone=UTC,
        cache=HistoryCache(),
    )
    row = _model(result, "gpt-6.1-sol", "history")
    assert row["input_tokens"] == 30 and row["output_tokens"] == 9


def test_codex_repeated_snapshot_across_cycles_is_not_double_counted(tmp_path):
    root = tmp_path / "sessions" / "2026" / "12" / "03"
    path = root / "rollout-2026-12-03-y.jsonl"
    total = _total(8, 0, 2, 0)
    path.parent.mkdir(parents=True)
    path.write_bytes(
        b"".join(
            _line(row)
            for row in [
                _codex_row("session_meta", {"id": "sess-2"}, NOW.isoformat()),
                _codex_row("turn_context", {"model": "gpt-6.1-sol"}, NOW.isoformat()),
                _codex_row(
                    "event_msg",
                    {"type": "token_count", "info": {"total_token_usage": total}},
                    NOW.isoformat(),
                ),
            ]
        )
    )
    cache = HistoryCache()
    kwargs = dict(
        consent_granted=True, roots=(tmp_path / "sessions",), now=NOW, timezone=UTC, cache=cache
    )
    first = read_codex_history(**kwargs)
    _append(
        path,
        _line(
            _codex_row(
                "event_msg",
                {"type": "token_count", "info": {"total_token_usage": total}},
                NOW.isoformat(),
            )
        ),
    )
    second = read_codex_history(**kwargs)
    assert _model(first, "gpt-6.1-sol", "history")["input_tokens"] == 8
    assert _model(second, "gpt-6.1-sol", "history")["input_tokens"] == 8


def test_newest_first_budget_then_later_cycles_cover_all_history(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    paths = []
    for index in range(6):
        path = root / f"p{index}" / "s.jsonl"
        _append(path, _line(_claude(index, "claude-opus-4-1", 1, input_tokens=index + 1)))
        _bump_mtime(path, index * 10)  # higher index = newer
        paths.append(path)
    monkeypatch.setattr(cli_history, "MAX_FILES", 4)
    cache = HistoryCache()
    kwargs = dict(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)
    first = read_claude_history(**kwargs)
    assert first["coverage_partial"] is True
    assert (
        _model(first, "claude-opus-4-1", "history")["input_tokens"] == 3 + 4 + 5 + 6
    )  # newest four
    second = read_claude_history(**kwargs)
    assert second["coverage_partial"] is False
    assert _model(second, "claude-opus-4-1", "history")["input_tokens"] == 21


def test_revoke_and_root_change_discard_cache(tmp_path):
    root = tmp_path / "projects"
    _append(root / "p" / "a.jsonl", _line(_claude(1, "claude-opus-4-1", 1, input_tokens=4)))
    cache = HistoryCache()
    read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)
    assert cache.file_count("claude") == 1
    cache.clear()
    assert cache.file_count("claude") == 0
    read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)
    other = tmp_path / "other" / "projects"
    _append(other / "p" / "b.jsonl", _line(_claude(2, "claude-opus-4-1", 1, input_tokens=1)))
    result = read_claude_history(
        consent_granted=True, roots=(other,), now=NOW, timezone=UTC, cache=cache
    )
    assert cache.file_count("claude") == 1
    assert _model(result, "claude-opus-4-1", "history")["input_tokens"] == 1


def test_oversized_line_is_discarded_across_cycles_without_stalling(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    path = root / "p" / "a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"Y" * 5000)  # unterminated oversized line, larger than the cycle budget
    monkeypatch.setattr(cli_history, "MAX_LINE_BYTES", 1000)
    monkeypatch.setattr(cli_history, "MAX_TOTAL_BYTES", 2000)
    cache = HistoryCache()
    kwargs = dict(consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache)
    first = read_claude_history(**kwargs)
    assert first["coverage_partial"] is True
    monkeypatch.setattr(cli_history, "MAX_TOTAL_BYTES", 32 * 1024 * 1024)
    _append(path, b"\n" + _line(_claude(1, "claude-opus-4-1", 4, input_tokens=7)))
    second = read_claude_history(**kwargs)
    assert _model(second, "claude-opus-4-1", "history")["input_tokens"] == 7


def test_consent_off_reads_nothing_and_keeps_no_disk_state(tmp_path):
    root = tmp_path / "projects"
    _append(root / "p" / "a.jsonl", _line(_claude(1, "claude-opus-4-1", 1, input_tokens=4)))
    cache = HistoryCache()
    result = read_claude_history(
        consent_granted=False, roots=(root,), now=NOW, timezone=UTC, cache=cache
    )
    assert result["status"] == "consent_required"
    assert cache.file_count("claude") == 0
    assert not any(p.name.endswith(".cache") for p in tmp_path.rglob("*"))


@pytest.mark.perf
def test_scanner_second_cycle_without_changes_much_cheaper_than_first(tmp_path):
    root = tmp_path / "projects"
    for index in range(500):
        path = root / f"p{index % 25}" / f"s{index}.jsonl"
        rows = b"".join(
            _line(_claude(index * 20 + k, "claude-opus-4-1", 2, input_tokens=5)) for k in range(20)
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rows)
    cache = HistoryCache()
    kwargs = dict(
        consent_granted=True, roots=(root,), now=NOW, timezone=UTC, cache=cache, max_seconds=30
    )
    started = time.perf_counter()
    first = read_claude_history(**kwargs)
    first_seconds = time.perf_counter() - started
    while first.get("coverage_partial"):
        first = read_claude_history(**kwargs)
    started = time.perf_counter()
    again = read_claude_history(**kwargs)
    second_seconds = time.perf_counter() - started
    assert again["coverage_partial"] is False
    assert _model(again, "claude-opus-4-1", "history")["input_tokens"] == 500 * 20 * 5
    assert second_seconds < first_seconds * 0.5, (first_seconds, second_seconds)
