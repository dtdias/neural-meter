"""Discovery, cached resolution and daily/hourly series for local CLI history (synthetic only)."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from neuralmeter import claude_cli, codex_cli
from neuralmeter.cli_history import SERIES_TOP_MODELS, read_claude_history

NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _isolated_discovery(monkeypatch, tmp_path):
    """No real npm/pnpm/home layouts leak into discovery tests."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty-appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    monkeypatch.setattr(subprocess, "Popen", _forbidden("Popen"))
    monkeypatch.setattr(subprocess, "run", _forbidden("run"))
    codex_cli.clear_discovery_cache()
    claude_cli.clear_discovery_cache()
    yield
    codex_cli.clear_discovery_cache()
    claude_cli.clear_discovery_cache()


def _forbidden(name):
    def _raise(*_args, **_kwargs):
        raise AssertionError(f"discovery must not execute processes ({name})")

    return _raise


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def _npm_prefix(tmp_path: Path) -> Path:
    prefix = tmp_path / "nvm" / "v22"
    prefix.mkdir(parents=True)
    return prefix


# --- Codex discovery -------------------------------------------------------------------


def test_codex_shim_prefix_resolves_hoisted_x64_vendor(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.cmd")
    vendor = _touch(
        prefix
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    assert codex_cli.discover_codex() == (str(vendor.resolve()), None)


def test_codex_arm64_nested_vendor_when_machine_is_arm64(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.ps1")
    vendor = _touch(
        prefix
        / "node_modules"
        / "@openai"
        / "codex"
        / "node_modules"
        / "@openai"
        / "codex-win32-arm64"
        / "vendor"
        / "aarch64-pc-windows-msvc"
        / "codex"
        / "codex.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64")
    assert codex_cli.discover_codex() == (str(vendor.resolve()), None)


def test_codex_x64_machine_ignores_arm64_only_vendor(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.cmd")
    _touch(
        prefix
        / "node_modules"
        / "@openai"
        / "codex-win32-arm64"
        / "vendor"
        / "aarch64-pc-windows-msvc"
        / "bin"
        / "codex.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    assert codex_cli.discover_codex() is None


def test_codex_custom_prefix_without_node_on_path_uses_native_only(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.cmd")
    script = _touch(prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
    monkeypatch.setenv("PATH", str(prefix))
    # Only the JS entry exists and no node.exe is reachable: honest "not found".
    assert codex_cli.discover_codex() is None
    node = _touch(prefix / "node.exe")
    # Negative results are cached for a short TTL; an explicit clear models a fresh process.
    codex_cli.clear_discovery_cache()
    assert codex_cli.discover_codex() == (str(node.resolve()), str(script.resolve()))


def test_codex_volta_and_pnpm_prefixes_are_checked(monkeypatch, tmp_path):
    local = tmp_path / "local"
    vendor = _touch(
        local
        / "pnpm"
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe"
    )
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert codex_cli.discover_codex() == (str(vendor.resolve()), None)


def test_codex_shim_files_are_never_executed(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.cmd")
    _touch(prefix / "codex.ps1")
    _touch(prefix / "codex")
    script = _touch(prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
    node = _touch(prefix / "node.exe")
    monkeypatch.setenv("PATH", str(prefix))
    # Popen/run are forbidden by the fixture; resolution reads paths only.
    assert codex_cli.discover_codex() == (str(node.resolve()), str(script.resolve()))


def test_codex_cwd_shim_is_not_trusted(monkeypatch, tmp_path):
    cwd = tmp_path / "project"
    _touch(cwd / "codex.cmd")
    _touch(cwd / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", f"{os.pathsep}.{os.pathsep}")
    assert codex_cli.discover_codex() is None


def test_codex_discovery_cache_revalidates_positive_hits(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "codex.cmd")
    vendor = _touch(
        prefix
        / "node_modules"
        / "@openai"
        / "codex-win32-x64"
        / "vendor"
        / "x86_64-pc-windows-msvc"
        / "bin"
        / "codex.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    first = codex_cli.discover_codex()
    assert first == (str(vendor.resolve()), None)
    calls = []
    real = codex_cli._discover_uncached

    def counting(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(codex_cli, "_discover_uncached", counting)
    assert codex_cli.discover_codex() == first
    assert calls == []  # cached: no directory walk on each poll
    vendor.unlink()
    assert codex_cli.discover_codex() is None  # positive hit revalidated and dropped
    assert len(calls) == 1


def test_codex_negative_cache_expires_only_after_ttl(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    monkeypatch.setenv("PATH", str(prefix))
    assert codex_cli.discover_codex() is None
    _touch(prefix / "codex.exe")
    assert codex_cli.discover_codex() is None  # negative result still cached
    clock = [codex_cli.time.monotonic() + codex_cli._DISCOVERY_NEGATIVE_TTL + 1]
    monkeypatch.setattr(codex_cli.time, "monotonic", lambda: clock[0])
    assert codex_cli.discover_codex() == (str((prefix / "codex.exe").resolve()), None)


def test_codex_client_version_comes_from_package_metadata():
    assert codex_cli._client_version() != "0.2.1"


# --- Claude discovery ------------------------------------------------------------------


def test_claude_shim_derives_native_binary_without_executing_shim(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "claude.cmd")
    native = _touch(
        prefix / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    assert claude_cli.discover_claude() == str(native.resolve())


def test_claude_arm64_platform_package(monkeypatch, tmp_path):
    prefix = _npm_prefix(tmp_path)
    _touch(prefix / "claude.ps1")
    native = _touch(
        prefix / "node_modules" / "@anthropic-ai" / "claude-code-win32-arm64" / "claude.exe"
    )
    monkeypatch.setenv("PATH", str(prefix))
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64")
    assert claude_cli.discover_claude() == str(native.resolve())


def test_claude_cwd_executable_is_not_trusted(monkeypatch, tmp_path):
    cwd = tmp_path / "project"
    _touch(cwd / "claude.exe")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("PATH", f"{os.pathsep}.")
    assert claude_cli.discover_claude() is None


def test_claude_known_user_install_is_found(monkeypatch, tmp_path):
    home = Path(os.environ["USERPROFILE"])
    native = _touch(home / ".local" / "bin" / "claude.exe")
    assert claude_cli.discover_claude() == str(native.resolve())


def test_claude_auth_status_gets_cold_start_budget(monkeypatch):
    seen = []

    def fake_run(executable, arguments, timeout, cancel_event=None):
        seen.append((tuple(arguments), timeout))
        return b'{"loggedIn": true, "apiProvider": "firstParty", "authMethod": "claude.ai"}'

    monkeypatch.setattr(claude_cli, "_run_cli_metadata", fake_run)
    assert claude_cli.cli_auth_status("C:/trusted/claude.exe") == "authenticated"
    assert seen == [(("auth", "status", "--json"), claude_cli.AUTH_STATUS_TIMEOUT)]
    assert claude_cli.AUTH_STATUS_TIMEOUT == 10.0


def test_claude_expired_session_is_distinct_state(monkeypatch, tmp_path):
    credential = tmp_path / "creds.json"
    credential.write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "token-marker",
                    "expiresAt": 1,
                    "scopes": ["user:profile"],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_cli, "discover_claude", lambda: "C:/trusted/claude.exe")
    monkeypatch.setattr(claude_cli, "cli_auth_status", lambda *_a, **_k: "authenticated")
    snapshot = claude_cli.read_usage(path=credential)
    assert snapshot.status == "session_expired"
    assert "token-marker" not in repr(snapshot)


# --- Daily and hourly series -----------------------------------------------------------


def _claude_row(index: int, model: str, when: datetime, *, input_tokens=10, cache_read=None):
    usage = {"input_tokens": input_tokens, "output_tokens": 2}
    if cache_read is not None:
        usage["cache_read_input_tokens"] = cache_read
    return {
        "type": "assistant",
        "uuid": f"uuid-{index}",
        "requestId": f"request-{index}",
        "timestamp": when.isoformat(),
        "message": {"id": f"msg-{index}", "model": model, "usage": usage},
    }


def _write(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_series_daily_by_model_hourly_and_unknown_cache_is_none(tmp_path):
    root = tmp_path / "projects"
    rows = [
        _claude_row(1, "claude-sonnet-4-5", datetime(2026, 12, 3, 9, tzinfo=UTC), cache_read=5),
        _claude_row(2, "claude-opus-4-1", datetime(2026, 12, 3, 12, tzinfo=UTC)),
        _claude_row(3, "claude-sonnet-4-5", datetime(2026, 11, 28, 8, tzinfo=UTC), cache_read=7),
    ]
    _write(root / "project" / "a.jsonl", rows)
    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)
    series = result["series"]
    assert series["window_days"] == 30
    assert len(series["days"]) == 30
    assert series["date_today"] == "2026-12-03"
    by_date = {day["date"]: day for day in series["days"]}
    sonnet = next(m for m in by_date["2026-12-03"]["models"] if m["model"] == "claude-sonnet-4-5")
    assert sonnet["input_tokens"] == 10 and sonnet["cache_read_tokens"] == 5
    opus = next(m for m in by_date["2026-12-03"]["models"] if m["model"] == "claude-opus-4-1")
    assert opus["cache_read_tokens"] is None  # absent evidence stays unknown, never zero
    assert by_date["2026-11-28"]["models"][0]["cache_read_tokens"] == 7
    assert by_date["2026-12-01"]["models"] == []
    hours = series["hourly_today"]
    assert len(hours) == 24
    assert hours[9]["input_tokens"] == 10 and hours[12]["input_tokens"] == 10
    assert hours[0]["input_tokens"] is None


def test_series_collapses_tail_models_into_outros(tmp_path):
    root = tmp_path / "projects"
    catalog_ids = [
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-opus-5-5",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-opus-4-6",
        "claude-opus-4-5",
        "claude-opus-4-1",
        "claude-opus-4",
    ]
    rows = [
        _claude_row(index, model, datetime(2026, 12, 3, 1, tzinfo=UTC), input_tokens=1000 - index)
        for index, model in enumerate(catalog_ids)
    ]
    _write(root / "project" / "many.jsonl", rows)
    result = read_claude_history(consent_granted=True, roots=(root,), now=NOW, timezone=UTC)
    series = result["series"]
    assert len(series["top_models"]) == SERIES_TOP_MODELS
    assert series["other_model"] == "Outros"
    day = next(d for d in series["days"] if d["date"] == "2026-12-03")
    names = [m["model"] for m in day["models"]]
    assert "Outros" in names
    assert len(names) == SERIES_TOP_MODELS + 1
    outros = next(m for m in day["models"] if m["model"] == "Outros")
    expected = sum(1000 - index for index in range(SERIES_TOP_MODELS, len(catalog_ids)))
    assert outros["input_tokens"] == expected


def test_series_dto_keeps_counts_and_drops_text(monkeypatch):
    from neuralmeter import web

    value = {
        "series": {
            "days": [
                {
                    "date": "2026-12-03",
                    "models": [
                        {"model": "claude-sonnet-4-5", "input_tokens": 3, "output_tokens": None},
                        {"model": "/secret/path/prompt text", "input_tokens": 9},
                        {"model": "Outros", "input_tokens": 4},
                    ],
                },
                {"date": "../../etc", "models": {}},
            ],
            "top_models": ["claude-sonnet-4-5", "C:\\Users\\x\\prompt"],
            "other_model": "Outros",
            "hourly_today": [{"input_tokens": 1}] * 30,
        }
    }
    dto = web._series_dto(value["series"])
    assert [day["date"] for day in dto["days"]] == ["2026-12-03"]
    models = {row["model"] for row in dto["days"][0]["models"]}
    assert models == {"claude-sonnet-4-5", "Modelo não identificado", "Outros"}
    assert dto["days"][0]["models"][0]["output_tokens"] is None
    assert len(dto["hourly_today"]) == 24
    serialized = json.dumps(dto)
    assert "secret" not in serialized and "prompt" not in serialized and "C:" not in serialized
    assert web._series_dto(None) is None
