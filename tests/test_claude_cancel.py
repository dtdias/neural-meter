"""Claude auth-status subprocess is cancellable: fake sleeping CLI, no orphan, prompt return."""

from __future__ import annotations

import subprocess
import sys
import threading
import time

from neuralmeter import claude_cli


def test_run_cli_metadata_cancel_stops_own_child_under_one_second(monkeypatch):
    spawned: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def tracking_popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        spawned.append(process)
        return process

    monkeypatch.setattr(claude_cli.subprocess, "Popen", tracking_popen)
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        raw = claude_cli._run_cli_metadata(
            sys.executable,
            ["-c", "import time; time.sleep(30)"],
            10,
            cancel_event=cancel,
        )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert raw is None
    assert elapsed < 1.0, elapsed
    assert len(spawned) == 1
    assert spawned[0].poll() is not None  # own child is gone: no orphan process


def test_run_cli_metadata_timeout_still_bounded_without_cancel(monkeypatch):
    started = time.monotonic()
    raw = claude_cli._run_cli_metadata(sys.executable, ["-c", "import time; time.sleep(30)"], 0.5)
    assert raw is None
    assert time.monotonic() - started < 3.0


def test_read_usage_returns_quickly_when_cancelled_during_auth_status(monkeypatch, tmp_path):
    cancel = threading.Event()
    monkeypatch.setattr(claude_cli, "discover_claude", lambda: "C:/trusted/claude.exe")
    entered = threading.Event()

    def blocking_run(executable, arguments, timeout, cancel_event=None):
        entered.set()
        cancel_event.wait(10)
        return None

    monkeypatch.setattr(claude_cli, "_run_cli_metadata", blocking_run)
    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            claude_cli.read_usage(path=tmp_path / "missing", cancel_event=cancel)
        )
    )
    worker.start()
    assert entered.wait(2)
    started = time.monotonic()
    cancel.set()
    worker.join(2)
    assert not worker.is_alive()
    assert time.monotonic() - started < 1.0
    assert results[0].status == "not_connected"
