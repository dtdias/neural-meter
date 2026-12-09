"""Client aborts while the dashboard writes a response: the client's choice, no server traceback."""

from __future__ import annotations

import neuralmeter.web as web


class _AbortedWriter:
    def write(self, _body: bytes) -> None:
        raise ConnectionAbortedError(10053, "client closed the connection")


class _Recorder:
    def __init__(self):
        self.headers = []

    def send_response(self, status):
        self.headers.append(("status", status))

    def send_header(self, key, value):
        self.headers.append((key, value))

    def end_headers(self):
        self.headers.append(("end", True))


def _handler(writer):
    handler = object.__new__(web._Handler)
    recorder = _Recorder()
    handler.send_response = recorder.send_response
    handler.send_header = recorder.send_header
    handler.end_headers = recorder.end_headers
    handler.server = type("S", (), {"csrf": "x"})()
    handler.wfile = writer
    handler.close_connection = False
    return handler


def test_client_abort_during_body_write_is_silent_and_closes_connection():
    handler = _handler(_AbortedWriter())
    handler._send(200, "application/json", b"{}")  # must not raise
    assert handler.close_connection is True


def test_normal_response_is_still_written_and_keeps_connection_policy():
    class Sink:
        def __init__(self):
            self.data = b""

        def write(self, body):
            self.data += body

    sink = Sink()
    handler = _handler(sink)
    handler._send(200, "application/json", b'{"ok":true}')
    assert sink.data == b'{"ok":true}'
    assert handler.close_connection is False


def test_agy_quota_ttl_is_thirty_minutes():
    assert web.AGY_CLI_QUOTA_TTL_SECONDS == 30 * 60
