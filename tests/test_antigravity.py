import http.client
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from neuralmeter.antigravity import (
    AntigravitySnapshot,
    _Endpoint,
    parse_antigravity_quota,
    read_antigravity_quota,
)


def test_parse_antigravity_model_and_dynamic_bucket_quotas_safely():
    status = {
        "userStatus": {
            "email": "private@example.invalid",
            "cascadeModelConfigData": {
                "clientModelConfigs": [
                    {
                        "modelOrAlias": {"model": "MODEL_GEMINI_FLASH"},
                        "quotaInfo": {
                            "remainingFraction": 0.75,
                            "resetTime": "2026-11-14T12:00:00Z",
                        },
                    },
                    {
                        "modelOrAlias": {"model": "MODEL_WITHOUT_QUOTA"},
                        "quotaInfo": {"remainingFraction": float("nan"), "resetTime": "bad"},
                    },
                ]
            },
        }
    }
    summary = {
        "groups": [
            {
                "name": "Gemini family",
                "buckets": [
                    {
                        "bucketId": "gemini-weekly",
                        "window": "weekly",
                        "remainingFraction": 0.4,
                        "resetTime": 1794672000,
                    },
                    {
                        "bucketId": "amount-only",
                        "window": "5h",
                        "remainingAmount": 7,
                    },
                ],
            }
        ]
    }
    rows = parse_antigravity_quota(status, summary)
    flash = next(row for row in rows if row.model == "MODEL_GEMINI_FLASH")
    assert flash.used_percent == 25
    assert flash.reset_at == datetime(2026, 11, 14, 12, tzinfo=UTC)
    amount_only = next(row for row in rows if row.bucket_id == "amount-only")
    assert amount_only.used_percent is None and amount_only.reset_at is None
    bad = next(row for row in rows if row.model == "MODEL_WITHOUT_QUOTA")
    assert bad.used_percent is None and bad.reset_at is None
    assert "private@example.invalid" not in repr(rows)


def test_antigravity_source_runs_only_allowlisted_loopback_rpc_and_sanitizes(monkeypatch):
    from neuralmeter import antigravity

    token = "csrf-private-marker"
    requests = []
    server_ready = threading.Event()
    requests_done = threading.Event()
    transport_errors = []
    server_errors = []
    reply_types = []
    fixed_now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(antigravity, "datetime", FixedDateTime)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                body_length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(body_length)
            except (OSError, ValueError) as error:
                server_errors.append(type(error).__name__)
                return
            if len(body) != body_length:
                server_errors.append("incomplete-request-body")
                return
            requests.append((self.path, self.headers.get("X-Codeium-Csrf-Token")))
            if len(requests) == 3:
                requests_done.set()
            if self.path.endswith("GetUserStatus"):
                payload = {
                    "userStatus": {
                        "email": "account-private",
                        "cascadeModelConfigData": {
                            "clientModelConfigs": [
                                {
                                    "modelOrAlias": {"model": "MODEL_GEMINI_PRO"},
                                    "quotaInfo": {"remainingFraction": 0.6},
                                }
                            ]
                        },
                    }
                }
            else:
                payload = {"groups": []}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError as error:
                server_errors.append(type(error).__name__)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def serve():
        server_ready.set()
        server.serve_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert server_ready.wait(timeout=1)
        install = Path(__file__)
        endpoint = _Endpoint(
            server.server_port,
            token,
            __import__("os").getpid(),
            __import__("psutil").Process().create_time(),
            install,
        )
        monkeypatch.setattr("neuralmeter.antigravity._owned_endpoint", lambda _install: endpoint)
        monkeypatch.setattr("neuralmeter.antigravity._exact_listener_owned", lambda *_args: True)

        def tracked_post(*args):
            try:
                reply = antigravity._post(*args)
            except (OSError, http.client.HTTPException, TimeoutError, ValueError) as error:
                transport_errors.append(type(error).__name__)
                raise
            reply_types.append("object" if isinstance(reply, dict) else "none")
            return reply

        snapshot = read_antigravity_quota(
            install_path=install, endpoint=endpoint, post=tracked_post
        )
    finally:
        server.shutdown()
        thread.join(timeout=1)
        server.server_close()
    assert snapshot.status == "available", {
        "transport_errors": transport_errors,
        "server_errors": server_errors,
        "reply_types": reply_types,
        "request_count": len(requests),
    }
    assert requests_done.is_set()
    assert snapshot.buckets[0].used_percent == 40
    assert snapshot.observed_at == fixed_now
    assert reply_types == ["object", "object", "object"]
    assert transport_errors == []
    assert server_errors == []
    assert [path.rsplit("/", 1)[-1] for path, _csrf in requests] == [
        "GetUserStatus",
        "RetrieveUserQuotaSummary",
        "GetUserStatus",
    ]
    assert all(csrf == token for _path, csrf in requests)
    assert token not in repr(snapshot) and "account-private" not in repr(snapshot)


def test_antigravity_transport_error_maps_to_request_failed_with_fake_barrier(monkeypatch):
    from neuralmeter import antigravity

    fixed_now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    result = []

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.astimezone(tz) if tz else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(antigravity, "datetime", FixedDateTime)
    endpoint = _Endpoint(12345, "synthetic-csrf")

    def fake_post(_endpoint, path, _timeout, _cancel_event):
        calls.append(path)
        if len(calls) == 1:
            return {"userStatus": {}}
        entered.set()
        assert release.wait(timeout=1)
        raise OSError("synthetic transport failure")

    reader = threading.Thread(
        target=lambda: result.append(
            read_antigravity_quota(
                install_path=Path("synthetic"), endpoint=endpoint, post=fake_post
            )
        )
    )
    reader.start()
    assert entered.wait(timeout=1)
    release.set()
    reader.join(timeout=1)

    assert not reader.is_alive()
    assert calls == [
        "/exa.language_server_pb.LanguageServerService/GetUserStatus",
        "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
    ]
    assert len(result) == 1 and result[0].status == "request_failed"
    assert result[0].observed_at is None


def test_antigravity_absent_and_cancelled_states_do_not_touch_transport(monkeypatch):
    cancel = threading.Event()
    cancel.set()
    called = []
    snap = read_antigravity_quota(
        install_path=None, cancel_event=cancel, post=lambda *a: called.append(a)
    )
    assert snap.status == "not_connected" and called == []
    monkeypatch.setattr("neuralmeter.antigravity._antigravity_install", lambda: None)
    missing = read_antigravity_quota(post=lambda *a: called.append(a))
    assert missing.status == "ide_not_found" and called == []


def test_antigravity_missing_quota_is_unknown_never_zero():
    snap = read_antigravity_quota(
        install_path=Path("fake"),
        endpoint=_Endpoint(12345, "secret"),
        post=lambda *_args: {"groups": []},
    )
    assert snap == AntigravitySnapshot("quota_unavailable")


@pytest.mark.parametrize("layout", ["model", "summary"])
@pytest.mark.parametrize(
    ("remaining", "reset_kind", "expected_percent"),
    [
        (0.99999, "absent", 0.001),
        (0.99999, "null", 0.001),
        (0.99999, "future", 0.001),
        (1.0, "absent", 0.0),
        (1.0, "null", 0.0),
        (0.0, "absent", 100.0),
        (True, "absent", None),
        (-0.1, "absent", None),
        (1.1, "absent", None),
        (float("nan"), "absent", None),
        (float("inf"), "absent", None),
        (float("-inf"), "absent", None),
    ],
)
def test_ide_quota_layouts_preserve_precision_and_guard_invalid_fractions(
    layout, remaining, reset_kind, expected_percent
):
    quota = {"remainingFraction": remaining}
    bucket = {"bucketId": "precision-bucket", "window": "5h", **quota}
    if reset_kind == "null":
        quota["resetTime"] = None
        bucket["resetTime"] = None
    elif reset_kind == "future":
        reset = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        quota["resetTime"] = reset
        bucket["resetTime"] = reset
    status = {
        "userStatus": {
            "cascadeModelConfigData": {
                "clientModelConfigs": [
                    {"modelOrAlias": {"model": "MODEL_PRECISION"}, "quotaInfo": quota}
                ]
            }
        }
    }
    summary = {"groups": [{"name": "Precision", "buckets": [bucket]}]}

    rows = parse_antigravity_quota(
        status if layout == "model" else None,
        summary if layout == "summary" else None,
    )
    row = (
        next(item for item in rows if item.model == "MODEL_PRECISION")
        if layout == "model"
        else next(item for item in rows if item.bucket_id == "precision-bucket")
    )

    if expected_percent is None:
        assert row.used_percent is None
    else:
        assert row.used_percent == pytest.approx(expected_percent)
    assert row.reset_state == ("valid" if reset_kind == "future" else "absent")


@pytest.mark.parametrize("layout", ["model", "summary"])
@pytest.mark.parametrize(
    ("literal", "reset", "expected_percent", "expected_reset_state"),
    [
        ("1", "absent", 0.0, "absent"),
        ("1", "null", 0.0, "absent"),
        ("0", "absent", 100.0, "absent"),
        ("0.99999999999999999", "absent", None, "absent"),
        ("0.99999999999999999", "null", None, "absent"),
        ("0.99999999999999999", "future", None, "valid"),
        ("1.00000000000000001", "absent", None, "absent"),
        ("-0.00000000000000001", "absent", None, "absent"),
        ("1e-400", "absent", None, "absent"),
        ("true", "absent", None, "absent"),
        ("NaN", "absent", None, "absent"),
        ("Infinity", "absent", None, "absent"),
        ("-Infinity", "absent", None, "absent"),
    ],
)
def test_ide_raw_json_keeps_exact_fraction_for_both_quota_layouts(
    monkeypatch, layout, literal, reset, expected_percent, expected_reset_state
):
    from neuralmeter import antigravity

    reset_field = {
        "absent": b"",
        "null": b',"resetTime":null',
        "future": b',"resetTime":"2099-01-01T00:00:00Z"',
    }[reset]
    if layout == "model":
        raw_json = (
            b'{"userStatus":{"cascadeModelConfigData":{"clientModelConfigs":[{'
            b'"modelOrAlias":{"model":"MODEL_PRECISION"},"quotaInfo":{'
            b'"remainingFraction":' + literal.encode("ascii") + reset_field + b"}}]}}}"
        )
        path = antigravity._MODELS_PATH
    else:
        raw_json = (
            b'{"groups":[{"name":"Precision","buckets":[{"bucketId":"precision",'
            b'"window":"5h","remainingFraction":' + literal.encode("ascii") + reset_field + b"}]}]}"
        )
        path = antigravity._QUOTA_PATH

    endpoint = _Endpoint(45555, "csrf", 7, 1.0, Path("synthetic"))

    class Response:
        status = 200

        def getheader(self, _name):
            return None

        def read(self, _size):
            return raw_json

        def close(self):
            pass

    class Connection:
        def __init__(self, *_args, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(antigravity, "_owned_endpoint", lambda *_args: endpoint)
    monkeypatch.setattr(antigravity, "_endpoint_identity", lambda _endpoint: "stable")
    monkeypatch.setattr(antigravity, "_exact_listener_owned", lambda *_args: True)
    monkeypatch.setattr(antigravity.http.client, "HTTPConnection", Connection)
    payload = antigravity._post(endpoint, path, 1.0)
    rows = parse_antigravity_quota(
        payload if layout == "model" else None,
        payload if layout == "summary" else None,
    )

    row = rows[0]
    assert row.used_percent == expected_percent
    assert row.reset_state == expected_reset_state
    assert isinstance(row.used_percent, float | type(None))


def test_antigravity_api_bucket_limit_marks_partial_coverage():
    summary = {
        "groups": [
            {
                "name": "Quota group",
                "buckets": [
                    {
                        "bucketId": f"bucket-{index}",
                        "window": "weekly",
                        "remainingFraction": 0.5,
                    }
                    for index in range(257)
                ],
            }
        ]
    }
    replies = iter([{"userStatus": {}}, summary, {"userStatus": {}}])
    snapshot = read_antigravity_quota(
        install_path=Path("fake"),
        endpoint=_Endpoint(40012, "csrf"),
        post=lambda *_args: next(replies),
    )
    assert snapshot.status == "available"
    assert len(snapshot.buckets) == 256
    assert snapshot.coverage_partial


def test_antigravity_discovery_uses_identified_process_owned_listener_only(monkeypatch, tmp_path):
    install = tmp_path / "Antigravity.exe"
    install.touch()
    port = 49321
    csrf = "never-print-this"

    class FakeChild:
        pid = 1456

        def name(self):
            return "language_server_windows_x64.exe"

        def create_time(self):
            return 123.0

        def exe(self):
            return str(install.parent / "language_server_windows_x64.exe")

        def cmdline(self):
            return [
                "language_server_windows_x64.exe",
                "--app_data_dir",
                "antigravity-ide",
                "--hub-port",
                str(port),
                "--csrf_token=" + csrf,
            ]

        def net_connections(self, kind):
            assert kind == "tcp"
            return [
                SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(port=port, ip="127.0.0.1"))
            ]

        def children(self, recursive):
            assert not recursive
            return []

    class FakeRoot:
        info = {"exe": str(install)}

        def name(self):
            return "Antigravity.exe"

        def children(self, recursive):
            assert not recursive
            return [FakeChild()]

    monkeypatch.setattr("neuralmeter.antigravity.psutil.process_iter", lambda _attrs: [FakeRoot()])
    monkeypatch.setattr(
        "neuralmeter.antigravity.psutil.net_connections",
        lambda **_kwargs: [
            SimpleNamespace(
                status="LISTEN", pid=1456, laddr=SimpleNamespace(port=port, ip="127.0.0.1")
            )
        ],
    )
    endpoint = __import__("neuralmeter.antigravity", fromlist=["_owned_endpoint"])._owned_endpoint(
        install.resolve()
    )
    assert endpoint is not None and endpoint.port == port and endpoint.pid == 1456
    assert csrf not in repr(endpoint)


def test_antigravity_rejects_nonliteral_or_conflicting_listener(monkeypatch):
    from neuralmeter.antigravity import _exact_listener_owned

    rows = []
    monkeypatch.setattr("neuralmeter.antigravity.psutil.net_connections", lambda **_kwargs: rows)
    for host, pid in (("::1", 1456), ("127.0.0.2", 1456), ("0.0.0.0", 1456), ("127.0.0.1", 9999)):
        rows[:] = [
            SimpleNamespace(status="LISTEN", pid=pid, laddr=SimpleNamespace(ip=host, port=43000))
        ]
        assert not _exact_listener_owned(1456, 43000)
    rows[:] = [
        SimpleNamespace(
            status="LISTEN", pid=1456, laddr=SimpleNamespace(ip="127.0.0.1", port=43000)
        ),
        SimpleNamespace(
            status="LISTEN", pid=9999, laddr=SimpleNamespace(ip="127.0.0.1", port=43000)
        ),
    ]
    assert not _exact_listener_owned(1456, 43000)


def test_antigravity_post_never_sends_csrf_to_replaced_listener(monkeypatch, tmp_path):
    from neuralmeter.antigravity import _MODELS_PATH, _post

    install = tmp_path / "Antigravity.exe"
    endpoint = _Endpoint(43001, "private-csrf", 1456, 123.0, install)
    monkeypatch.setattr("neuralmeter.antigravity._owned_endpoint", lambda _path: None)

    class NeverConnect:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("connection attempted before ownership validation")

    monkeypatch.setattr("neuralmeter.antigravity.http.client.HTTPConnection", NeverConnect)
    assert _post(endpoint, _MODELS_PATH, 1.0) is None


def test_antigravity_process_endpoint_change_during_rpc_discards_snapshot(monkeypatch, tmp_path):

    install = tmp_path / "Antigravity.exe"
    install.touch()
    old = _Endpoint(43001, "csrf-old", 100, 1000.0)
    new = _Endpoint(43002, "csrf-new", 101, 1100.0)
    monkeypatch.setattr("neuralmeter.antigravity._owned_endpoint", lambda _install: new)
    calls = []

    def post(endpoint, path, *_args):
        calls.append(path)
        assert endpoint is old
        return {"userStatus": {"email": "never-export"}}

    snapshot = read_antigravity_quota(
        install_path=install,
        endpoint=old,
        post=post,
    )
    assert snapshot.status == "identity_changed"
    assert calls == []
    assert "csrf-old" not in repr(snapshot) and "never-export" not in repr(snapshot)


def test_antigravity_endpoint_probe_detects_process_change_between_polls(monkeypatch):
    from neuralmeter.antigravity import antigravity_endpoint_identity

    endpoint = [_Endpoint(40001, "csrf-a", 10, 100.0)]
    monkeypatch.setattr("neuralmeter.antigravity._antigravity_install", lambda: Path("fake"))
    monkeypatch.setattr("neuralmeter.antigravity._owned_endpoint", lambda _install: endpoint[0])
    first = antigravity_endpoint_identity()
    endpoint[0] = _Endpoint(40002, "csrf-b", 11, 101.0)
    second = antigravity_endpoint_identity()
    assert first != second
    assert "csrf" not in repr((first, second))


def test_antigravity_account_identity_change_during_rpc_discards_snapshot(tmp_path):
    calls = 0

    def post(_endpoint, path, *_args):
        nonlocal calls
        calls += 1
        if path.endswith("GetUserStatus"):
            account = "account-one" if calls == 1 else "account-two"
            return {
                "userStatus": {
                    "userId": account,
                    "cascadeModelConfigData": {
                        "clientModelConfigs": [
                            {
                                "modelOrAlias": {"model": "FLASH"},
                                "quotaInfo": {"remainingFraction": 0.5},
                            }
                        ]
                    },
                }
            }
        return {"groups": []}

    snapshot = read_antigravity_quota(
        install_path=Path("fake"),
        endpoint=_Endpoint(40011, "csrf"),
        post=post,
    )
    assert snapshot.status == "identity_changed"
    assert snapshot.buckets == ()
    assert "account-one" not in repr(snapshot)
