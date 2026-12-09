"""Automatic IDE cycles must not demote the Antigravity "installed" fact from the file check.

Regression: a consented automatic read reports ``ide_not_found`` (the IDE is absent) with
``installed: False``. That says nothing about the agy CLI, so with ``agy.exe`` present the footer
must keep "Fonte local detectada" across cycles. No agy process is ever started here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import neuralmeter.antigravity_cli as agy_cli
import neuralmeter.web as web


def _ide_absent_dto() -> dict:
    return {
        "status": "ide_not_found",
        "status_label": web._status_label("ide_not_found"),
        "consent": True,
        "installed": False,
        "auth_status": "unknown",
        "observed_at": None,
        "quotas": [],
        "buckets": [],
        "coverage_partial": False,
        "identity_known": False,
    }


def _run_ide_cycles(service: web._SourceService, cycles: int) -> None:
    worker = service.workers["antigravity"]
    generation = service.generations["antigravity"]
    with worker.condition:
        worker.enabled = True
        worker.generation = generation
    for _ in range(cycles):
        service._publish("antigravity", {"quota": _ide_absent_dto()}, generation)


def _no_process(monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("automatic cycles must not execute agy")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)


def test_ide_absence_keeps_installed_true_when_agy_exe_is_present(tmp_path, monkeypatch):
    _no_process(monkeypatch)
    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"x")
    monkeypatch.setattr(agy_cli, "_explicit_path_executable", lambda: Path(exe))
    service = web._SourceService(tmp_path)
    try:
        assert service.get_snapshot()["sources"]["antigravity"]["installed"] is True
        _run_ide_cycles(service, cycles=3)
        agy = service.get_snapshot()["sources"]["antigravity"]
        assert agy["installed"] is True, agy["status"]
    finally:
        service.close()


def test_ide_cycle_reevaluates_file_and_reports_missing_agy(tmp_path, monkeypatch):
    _no_process(monkeypatch)
    exe = tmp_path / "agy.exe"
    exe.write_bytes(b"x")
    present = {"value": Path(exe)}
    monkeypatch.setattr(agy_cli, "_explicit_path_executable", lambda: present["value"])
    service = web._SourceService(tmp_path)
    try:
        _run_ide_cycles(service, cycles=1)
        assert service.get_snapshot()["sources"]["antigravity"]["installed"] is True
        present["value"] = None  # the user removed agy.exe between cycles
        _run_ide_cycles(service, cycles=1)
        assert service.get_snapshot()["sources"]["antigravity"]["installed"] is False
    finally:
        service.close()
