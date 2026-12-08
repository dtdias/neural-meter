"""Local startup diagnostics: failures leave a sanitized record; normal runs leave no file."""

from __future__ import annotations

import faulthandler
import sys
from pathlib import Path

import pytest

from neuralmeter import __main__ as entry
from neuralmeter import startup_log


@pytest.fixture(autouse=True)
def restore_global_state():
    original_hook = sys.excepthook
    original_fault = faulthandler.is_enabled()
    startup_log._fault_stream[0] = None
    startup_log._installed_path[0] = None
    yield
    startup_log.shutdown()
    sys.excepthook = original_hook
    if original_fault:
        faulthandler.enable()
    startup_log._installed_path[0] = None


def test_record_failure_writes_phase_and_sanitized_traceback(tmp_path: Path):
    startup_log.set_phase("hud_build")
    try:
        raise RuntimeError("boom at " + str(Path.home()))
    except RuntimeError as exc:
        path = startup_log.record_failure(tmp_path, exc)
    assert path == tmp_path / startup_log.LOG_NAME
    text = path.read_text(encoding="utf-8")
    assert "phase=hud_build" in text
    assert "exc=RuntimeError" in text
    assert str(Path.home()) not in text
    assert "%USERPROFILE%" in text


def test_main_records_uncaught_failure_and_returns_one(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NEURALMETER_DATA_DIR", str(tmp_path))

    def failing_main(argv):
        startup_log.set_phase("qt_app")
        raise ValueError("simulated startup failure")

    monkeypatch.setattr(entry, "_main", failing_main)
    assert entry.main([]) == 1
    text = (tmp_path / startup_log.LOG_NAME).read_text(encoding="utf-8")
    assert "phase=qt_app" in text
    assert "simulated startup failure" in text


def test_log_is_truncated_when_over_limit(tmp_path: Path):
    log = tmp_path / startup_log.LOG_NAME
    log.write_text("x" * (startup_log.MAX_LOG_BYTES + 1), encoding="utf-8")
    try:
        raise OSError("late")
    except OSError as exc:
        startup_log.record_failure(tmp_path, exc)
    text = log.read_text(encoding="utf-8")
    assert len(text) < startup_log.MAX_LOG_BYTES
    assert "exc=OSError" in text


@pytest.mark.parametrize("name", ["data_dir", "qt_app"])
def test_set_phase_is_visible_to_recorder(name: str):
    startup_log.set_phase(name)
    assert startup_log.current_phase() == name


def test_normal_start_and_shutdown_leaves_no_file(tmp_path: Path):
    startup_log.install(tmp_path)
    assert (tmp_path / startup_log.LOG_NAME).is_file()  # open for native faults while running
    startup_log.shutdown()
    assert not (tmp_path / startup_log.LOG_NAME).exists()
    assert startup_log._fault_stream[0] is None
    assert not faulthandler.is_enabled()


def test_python_failure_keeps_traceback_after_shutdown(tmp_path: Path):
    startup_log.install(tmp_path)
    try:
        raise RuntimeError("qt slot failed")
    except RuntimeError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    startup_log.shutdown()
    log = tmp_path / startup_log.LOG_NAME
    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert "qt slot failed" in text
    assert "exc=RuntimeError" in text


def test_stream_is_closed_by_shutdown(tmp_path: Path):
    startup_log.install(tmp_path)
    stream = startup_log._fault_stream[0]
    assert stream is not None and not stream.closed
    startup_log.shutdown()
    assert stream.closed


def test_previous_failure_is_moved_not_truncated_by_normal_start(tmp_path: Path):
    old = tmp_path / startup_log.LOG_NAME
    old.write_text("[old] phase=hud_build exc=RuntimeError\nboom\n", encoding="utf-8")
    startup_log.install(tmp_path)
    startup_log.shutdown()
    prev = tmp_path / startup_log.PREV_NAME
    assert prev.read_text(encoding="utf-8").startswith("[old] phase=hud_build")
    assert not old.exists()


def test_empty_leftover_log_is_dropped_on_start(tmp_path: Path):
    (tmp_path / startup_log.LOG_NAME).write_text("", encoding="utf-8")
    startup_log.install(tmp_path)
    startup_log.shutdown()
    assert not (tmp_path / startup_log.LOG_NAME).exists()
    assert not (tmp_path / startup_log.PREV_NAME).exists()


def _deep_error(depth: int) -> None:
    if depth == 0:
        # Python collapses repeated recursion frames, so a long message is what forces truncation.
        raise RuntimeError("x" * 2500 + " final-boom-line-must-survive")
    _deep_error(depth - 1)


def test_deep_traceback_keeps_head_and_exception_line(tmp_path: Path):
    try:
        _deep_error(120)
    except RuntimeError as exc:
        path = startup_log.record_failure(tmp_path, exc)
    text = path.read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in text  # head: where the traceback starts
    assert "final-boom-line-must-survive" in text  # tail: the exception line itself
    assert "caracteres omitidos" in text  # truncation is marked, not silent
    body = text.split("\n", 1)[1]
    assert len(body) <= startup_log.MAX_MESSAGE_CHARS + 200


def test_service_oserror_is_recorded_and_exit_code_kept(tmp_path: Path, monkeypatch, capsys):
    from neuralmeter import __main__ as entry
    from neuralmeter import web

    monkeypatch.setenv("NEURALMETER_DATA_DIR", str(tmp_path))

    def denied(*_args, **_kwargs):
        raise PermissionError(13, "denied by test")

    monkeypatch.setattr(web, "LocalSourceService", denied)
    assert entry.main(["--no-browser"]) == 2
    text = (tmp_path / startup_log.LOG_NAME).read_text(encoding="utf-8")
    assert "phase=source_service" in text
    assert "exc=PermissionError" in text
    assert "denied by test" in text
    assert "Serviço local indisponível" in capsys.readouterr().out


def test_startup_failure_falls_back_to_temp_when_data_dir_fails(tmp_path: Path, monkeypatch):
    from neuralmeter import __main__ as entry
    from neuralmeter import config

    def broken_data_dir():
        raise OSError("data dir unavailable")

    monkeypatch.setattr(config, "get_data_dir", broken_data_dir)
    monkeypatch.setenv("TEMP", str(tmp_path))
    try:
        raise OSError("service failed")
    except OSError as exc:
        entry._record_startup_failure(exc)
    fallback = tmp_path / "neuralmeter-startup" / startup_log.LOG_NAME
    assert fallback.is_file()
    assert "exc=OSError" in fallback.read_text(encoding="utf-8")
