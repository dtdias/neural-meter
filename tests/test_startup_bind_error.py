"""A busy Dashboard port is recorded in startup-error.log with an explicit local message."""

from __future__ import annotations

import socket

import neuralmeter.config as config
from neuralmeter import __main__ as entry
from neuralmeter import startup_log


def test_busy_port_writes_dashboard_bind_record_and_keeps_exit_code(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    # install() hooks sys.excepthook and faulthandler; the test only needs the failure record.
    monkeypatch.setattr(startup_log, "install", lambda data_dir: None)
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        code = entry.main(["--no-browser", "--port", str(port)])
    finally:
        busy.close()

    assert code == 2
    record = (tmp_path / startup_log.LOG_NAME).read_text(encoding="utf-8")
    assert "phase=dashboard_bind" in record
    assert f"Porta local {port} indisponível para o Dashboard" in record
    assert f"Porta local indisponível ({port})" in capsys.readouterr().out
