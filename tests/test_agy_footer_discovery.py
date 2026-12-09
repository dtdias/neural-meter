"""Antigravity footer after reopening: installation comes from file discovery, not quota memory.

At startup only the official agy.exe path is checked (no process is started, no quota is read or
persisted). `agy usage` stays an explicit action and is not exercised here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import neuralmeter.antigravity_cli as agy_cli
import neuralmeter.web as web


def _no_process(monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("startup must not execute agy")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)


def test_installed_follows_executable_presence_at_startup(tmp_path, monkeypatch):
    _no_process(monkeypatch)
    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"x")
    monkeypatch.setattr(agy_cli, "_explicit_path_executable", lambda: Path(exe))
    service = web._SourceService(tmp_path)
    try:
        agy = service.get_snapshot()["sources"]["antigravity"]
        assert agy["installed"] is True
        assert agy["status"] == "unknown"
        assert agy.get("cli_quota_last_observed_at") is None
        assert agy["quotas"] == []
    finally:
        service.close()


def test_installed_false_when_executable_missing(tmp_path, monkeypatch):
    _no_process(monkeypatch)
    monkeypatch.setattr(agy_cli, "_explicit_path_executable", lambda: None)
    service = web._SourceService(tmp_path)
    try:
        assert service.get_snapshot()["sources"]["antigravity"]["installed"] is False
    finally:
        service.close()


@pytest.mark.parametrize("error", [OSError("denied"), ValueError("bad path")])
def test_discovery_error_reports_not_detected(tmp_path, monkeypatch, error):
    _no_process(monkeypatch)

    def broken():
        raise error

    monkeypatch.setattr(agy_cli, "_explicit_path_executable", broken)
    assert web._antigravity_executable_present() is False


def test_startup_persists_no_quota_or_identity(tmp_path, monkeypatch):
    _no_process(monkeypatch)
    monkeypatch.setattr(agy_cli, "_explicit_path_executable", lambda: None)
    before = {p.name for p in tmp_path.iterdir()}
    service = web._SourceService(tmp_path)
    service.close()
    created = {p.name for p in tmp_path.iterdir()} - before
    # Only the settings file may appear; no quota, identity or observation file is written.
    assert not any("quota" in name.lower() or "identity" in name.lower() for name in created)
