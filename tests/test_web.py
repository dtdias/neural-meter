from __future__ import annotations

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from neuralmeter.web import SOURCES, LocalDashboard, _OwnedSource


@pytest.fixture
def dashboard(tmp_path: Path):
    instance = LocalDashboard(port=0, data_dir=tmp_path)
    instance.start(open_browser=False)
    try:
        yield instance
    finally:
        instance.close()


def _install_synthetic_readers(monkeypatch, web, overrides):
    def fallback(_cancel):
        return None

    readers = {source: overrides.get(source, fallback) for source in web.SOURCES}
    readers["antigravity_cli_quota"] = overrides.get("antigravity_cli_quota", fallback)
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(lambda: readers),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))


def _wait_for_worker_idle(worker):
    deadline = time.monotonic() + 2
    with worker.condition:
        while worker.read_inflight and time.monotonic() < deadline:
            worker.condition.wait(timeout=deadline - time.monotonic())
        assert worker.read_inflight is False


def test_dashboard_binds_loopback_and_serves_local_assets(dashboard):
    assert dashboard.server.server_address[0] == "127.0.0.1"
    with urlopen(dashboard.url) as response:
        assert response.status == 200
        assert response.headers["Content-Security-Policy"]
        assert b"Seu trabalho, em perspectiva." in response.read()
    with urlopen(dashboard.url + "style.css") as response:
        assert b"--page" in response.read()
    with urlopen(dashboard.url + "app.js") as response:
        assert b"textContent" in response.read()
    for asset in ("mark", "dashboard", "usage", "refresh"):
        with urlopen(f"{dashboard.url}assets/icons/{asset}.svg") as response:
            assert response.headers["Content-Type"].startswith("image/svg+xml")
            assert b"<svg" in response.read()


def test_snapshot_unknown_without_user_data_or_consent(dashboard):
    with urlopen(dashboard.url + "api/snapshot") as response:
        data = json.loads(response.read())
    assert set(data["sources"]) == set(SOURCES)
    assert all(
        item["status"] == "unknown" and not item["consent"] and item["quotas"] == []
        for item in data["sources"].values()
    )


def test_consent_api_rejects_invalid_settings_without_runtime_change(dashboard):
    settings_path = dashboard.service.data_dir / "settings.json"
    original = b'{"foreign_setting":'
    settings_path.write_bytes(original)
    with urlopen(dashboard.url + "api/bootstrap") as response:
        bootstrap = json.loads(response.read())
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    request = Request(
        dashboard.url + "api/consent",
        data=json.dumps({"source": "claude", "enabled": True}).encode(),
        headers={
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": dashboard.url.rstrip("/"),
            "Sec-Fetch-Site": "same-origin",
            "X-NeuralMeter-CSRF": bootstrap["csrf"],
        },
        method="POST",
    )

    with pytest.raises(HTTPError) as error:
        urlopen(request)

    assert error.value.code == 500
    assert error.value.read() == b"operation failed"
    assert settings_path.read_bytes() == original
    assert dashboard.service.settings.get("claude_cli_enabled") is not True
    assert dashboard.service.workers["claude"].enabled is False
    assert dashboard.service.workers["claude"].current_generation() == 0
    assert dashboard.service.get_snapshot()["sources"]["claude"]["consent"] is False


def test_consent_api_returns_controlled_error_for_invalid_hud_position_without_side_effects(
    dashboard,
):
    settings_path = dashboard.service.data_dir / "settings.json"
    original = b'{"hud_pos":"not-a-coordinate-pair"}'
    settings_path.write_bytes(original)
    reader_counts = dict.fromkeys(dashboard.service.workers, 0)
    identity_counts = dict.fromkeys(dashboard.service.workers, 0)
    for source, worker in dashboard.service.workers.items():
        reader = worker.reader
        identity_reader = worker.identity_reader

        def counted_reader(cancel, *, source=source, reader=reader):
            reader_counts[source] += 1
            return reader(cancel)

        worker.reader = counted_reader
        if identity_reader is not None:

            def counted_identity(*, source=source, identity_reader=identity_reader):
                identity_counts[source] += 1
                return identity_reader()

            worker.identity_reader = counted_identity

    before_settings = dict(dashboard.service.settings)
    before_snapshot = dashboard.service.get_snapshot()
    before_generations = {
        source: worker.current_generation() for source, worker in dashboard.service.workers.items()
    }
    with urlopen(dashboard.url + "api/bootstrap") as response:
        bootstrap = json.loads(response.read())
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    request = Request(
        dashboard.url + "api/consent",
        data=json.dumps({"source": "claude", "enabled": True}).encode(),
        headers={
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": dashboard.url.rstrip("/"),
            "Sec-Fetch-Site": "same-origin",
            "X-NeuralMeter-CSRF": bootstrap["csrf"],
        },
        method="POST",
    )

    with pytest.raises(HTTPError) as error:
        urlopen(request, timeout=3)

    assert error.value.code == 500
    assert error.value.read() == b"operation failed"
    assert settings_path.read_bytes() == original
    assert dashboard.service.settings == before_settings
    assert dashboard.service.get_snapshot() == before_snapshot
    assert reader_counts == dict.fromkeys(reader_counts, 0)
    assert identity_counts == dict.fromkeys(identity_counts, 0)
    assert {
        source: worker.current_generation() for source, worker in dashboard.service.workers.items()
    } == before_generations
    assert all(not worker.enabled for worker in dashboard.service.workers.values())


def test_host_header_rejects_rebinding(dashboard):
    request = Request(
        dashboard.url,
        headers={"Host": f"localhost:{dashboard.server.server_port}"},
    )
    with pytest.raises(HTTPError) as error:
        urlopen(request)
    assert error.value.code == 403


def test_cross_site_fetch_rejected(dashboard):
    request = Request(dashboard.url, headers={"Sec-Fetch-Site": "cross-site"})
    with pytest.raises(HTTPError) as error:
        urlopen(request)
    assert error.value.code == 403


def test_foreign_origin_and_path_traversal_rejected(dashboard):
    for path, headers in (
        ("api/snapshot", {"Origin": "http://evil.invalid"}),
        ("%2e%2e/src/neuralmeter/config.py", {}),
    ):
        request = Request(dashboard.url + path, headers=headers)
        with pytest.raises(HTTPError) as error:
            urlopen(request)
        assert error.value.code in {403, 404}


def test_server_thread_stops(dashboard):
    thread = dashboard.thread
    dashboard.close()
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "framing",
    [
        "Content-Length: 2\r\nContent-Length: 2\r\n",
        "Content-Length: 1\r\nContent-Length: 2\r\n",
        "Content-Length: 2\r\nTransfer-Encoding: chunked\r\n",
        "Transfer-Encoding:\r\n",
        "Transfer-Encoding: identity\r\n",
        "Transfer-Encoding: chunked\r\n",
        "Transfer-Encoding: identity\r\nTransfer-Encoding: chunked\r\n",
        "Content-Length: +2\r\n",
        "Content-Length: -2\r\n",
        "Content-Length: 2, 2\r\n",
        "Content-Length: \xff2\r\n",
        "",
    ],
)
def test_post_rejects_invalid_framing_before_body_read(dashboard, framing):
    with urlopen(dashboard.url + "api/bootstrap") as response:
        bootstrap = json.loads(response.read())
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    request = (
        f"POST /api/refresh HTTP/1.1\r\nHost: 127.0.0.1:{dashboard.server.server_port}\r\n"
        f"Origin: {dashboard.url.rstrip('/')}\r\nSec-Fetch-Site: same-origin\r\n"
        f"Cookie: {cookie}\r\nX-NeuralMeter-CSRF: {bootstrap['csrf']}\r\n"
        "Content-Type: application/json\r\n" + framing + "\r\n{}"
    ).encode("latin-1")
    with socket.create_connection(("127.0.0.1", dashboard.server.server_port), timeout=2) as client:
        client.sendall(request)
        chunks = []
        while chunk := client.recv(4096):
            chunks.append(chunk)
        response = b"".join(chunks)
    assert b"400 Bad Request" in response
    assert b"invalid framing" in response
    assert all(
        not worker.enabled and worker.generation == 0
        for worker in dashboard.service.workers.values()
    )
    assert not (dashboard.service.data_dir / "settings.json").exists()


def test_post_body_limit_and_get_body_fail_closed(dashboard):
    with urlopen(dashboard.url + "api/bootstrap") as response:
        bootstrap = json.loads(response.read())
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    prefix = (
        f"Host: 127.0.0.1:{dashboard.server.server_port}\r\n"
        f"Origin: {dashboard.url.rstrip('/')}\r\nSec-Fetch-Site: same-origin\r\n"
        f"Cookie: {cookie}\r\nX-NeuralMeter-CSRF: {bootstrap['csrf']}\r\n"
    )
    for request, expected in (
        (
            "POST /api/refresh HTTP/1.1\r\n"
            + prefix
            + "Content-Type: application/json\r\nContent-Length: 8193\r\n\r\n",
            b"413 Content Too Large",
        ),
        (
            "GET /api/snapshot HTTP/1.1\r\n" + prefix + "Content-Length: 2\r\n\r\n{}",
            b"400 Bad Request",
        ),
        (
            "OPTIONS /api/snapshot HTTP/1.1\r\n" + prefix + "Transfer-Encoding: identity\r\n\r\n",
            b"400 Bad Request",
        ),
    ):
        with socket.create_connection(
            ("127.0.0.1", dashboard.server.server_port), timeout=2
        ) as client:
            client.sendall(request.encode("ascii"))
            chunks = []
            while chunk := client.recv(4096):
                chunks.append(chunk)
        assert expected in b"".join(chunks)
    assert all(
        not worker.enabled and worker.generation == 0
        for worker in dashboard.service.workers.values()
    )


def test_framing_rejection_closes_before_pipelined_request_and_options_requires_csrf(dashboard):
    with urlopen(dashboard.url + "api/bootstrap") as response:
        bootstrap = json.loads(response.read())
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    host = f"127.0.0.1:{dashboard.server.server_port}"
    origin = dashboard.url.rstrip("/")
    prefix = (
        f"Host: {host}\r\nOrigin: {origin}\r\nSec-Fetch-Site: same-origin\r\n"
        f"Cookie: {cookie}\r\nX-NeuralMeter-CSRF: {bootstrap['csrf']}\r\n"
    )
    smuggled = (
        f"POST /api/refresh HTTP/1.1\r\n{prefix}Content-Type: application/json\r\n"
        "Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}"
        f"GET /api/snapshot HTTP/1.1\r\nHost: {host}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", dashboard.server.server_port), timeout=2) as client:
        client.sendall(smuggled.encode("ascii"))
        chunks = []
        while chunk := client.recv(4096):
            chunks.append(chunk)
    response = b"".join(chunks)
    assert response.count(b"HTTP/1.0") == 1
    assert b"400 Bad Request" in response
    assert b"200 OK" not in response

    options = f"OPTIONS /api/snapshot HTTP/1.1\r\n{prefix}\r\n".encode("ascii")
    with socket.create_connection(("127.0.0.1", dashboard.server.server_port), timeout=2) as client:
        client.sendall(options)
        assert b"405 Method Not Allowed" in client.recv(4096)
    csrf_line = f"X-NeuralMeter-CSRF: {bootstrap['csrf']}\r\n".encode()
    no_csrf = options.replace(csrf_line, b"")
    with socket.create_connection(("127.0.0.1", dashboard.server.server_port), timeout=2) as client:
        client.sendall(no_csrf)
        assert b"403 Forbidden" in client.recv(4096)


def test_source_consent_worker_idempotence_and_cooldown(monkeypatch):
    import neuralmeter.web as web

    now = [100.0]
    monkeypatch.setattr(web.time, "monotonic", lambda: now[0])
    worker = _OwnedSource("claude", lambda _cancel: None, lambda *_args: None)
    generation = worker.set_enabled(True)
    assert worker.set_enabled(True) == generation
    worker.rate_limited_until = 160.0
    assert worker.refresh() is False
    worker.set_enabled(False)
    worker.set_enabled(True)
    assert worker.rate_limited_until == 160.0
    assert worker.refresh() is False
    now[0] = 160.0
    assert worker.refresh() is True


def test_owned_worker_enforces_normal_interval_and_keeps_floor_across_reconsent():
    now = [100.0]
    calls = []
    second_call = threading.Event()

    def reader(_cancel):
        calls.append(len(calls) + 1)
        if len(calls) == 2:
            second_call.set()
        raise RuntimeError("synthetic read failure")

    worker = _OwnedSource(
        "claude",
        reader,
        lambda *_args: None,
        interval=60,
        monotonic=lambda: now[0],
    )
    worker.start()
    try:
        worker.set_enabled(True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with worker.condition:
                if not worker.read_inflight and calls:
                    break
            time.sleep(0.005)
        assert calls == [1]
        assert worker.refresh() is False
        assert worker.refresh() is False
        worker.set_enabled(False)
        worker.set_enabled(True)
        assert worker.refresh() is False
        now[0] = 159.0
        with worker.condition:
            worker.condition.notify_all()
        time.sleep(0.03)
        assert calls == [1]
        now[0] = 160.0
        with worker.condition:
            worker.condition.notify_all()
        assert second_call.wait(2)
        assert calls == [1, 2]
    finally:
        worker.close()
        worker.thread.join()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (60, 60.0),
        (90.5, 90.5),
        (1, 1.0),
        (3601, 3600.0),
        (0, None),
        (-5, None),
        (float("inf"), None),
        (float("nan"), None),
        (True, None),
        ("60", None),
        (10**10000, None),
    ],
    ids=[
        "normal",
        "fractional",
        "small-valid",
        "above-max",
        "zero",
        "negative",
        "infinity",
        "nan",
        "bool",
        "string",
        "huge-integer",
    ],
)
def test_retry_after_is_finite_positive_and_bounded(value, expected):
    from neuralmeter.web import _bounded_retry_delay

    assert _bounded_retry_delay(value) == expected


def test_source_service_closes_started_workers_if_startup_fails(tmp_path, monkeypatch):
    import neuralmeter.web as web

    started_workers = []
    original_start = web._OwnedSource.start

    def failing_start(worker):
        if worker.source == "codex":
            raise RuntimeError("synthetic startup fault")
        original_start(worker)
        started_workers.append(worker)

    monkeypatch.setattr(web._OwnedSource, "start", failing_start)
    with pytest.raises(RuntimeError, match="synthetic startup fault"):
        web._SourceService(tmp_path)
    assert len(started_workers) == 1
    assert all(not worker.thread.is_alive() for worker in started_workers)


@pytest.mark.parametrize(
    "consents",
    [
        (False, False, False),
        (False, False, True),
        (False, True, False),
        (False, True, True),
        (True, False, False),
        (True, False, True),
        (True, True, False),
        (True, True, True),
    ],
)
def test_startup_restores_only_literal_persisted_opt_ins_without_rewriting_settings(
    tmp_path, monkeypatch, consents
):
    import neuralmeter.web as web

    source_flags = dict.fromkeys(web.SOURCES, False)
    source_flags.update(dict(zip(web.CLI_SOURCES, consents, strict=True)))
    settings = {web.CONSENT_KEYS[source]: source_flags[source] for source in web.SOURCES}
    settings.update({"theme": "aurora", "unrelated_preference": {"keep": True}})
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    original_bytes = settings_path.read_bytes()
    original_mtime = settings_path.stat().st_mtime_ns
    calls = {source: [] for source in web.SOURCES}
    identities = {source: [] for source in web.SOURCES}
    called = {source: threading.Event() for source in web.SOURCES}
    release = {source: threading.Event() for source in web.SOURCES}

    def reader_for(source):
        def reader(_cancel):
            calls[source].append("read")
            called[source].set()
            assert release[source].wait(2)
            if source == "antigravity_cli":
                return {"status": "no_local_data", "models": [], "periods": {}}
            window = SimpleNamespace(percent=None, reset_at=None)
            if source == "claude":
                return SimpleNamespace(
                    status="not_authenticated",
                    auth_status="not_authenticated",
                    five_hour=window,
                    seven_day=window,
                    observed_at=datetime.now(UTC),
                    retry_after=None,
                )
            return SimpleNamespace(
                status="not_authenticated",
                windows=[],
                observed_at=datetime.now(UTC),
                coverage_partial=False,
                retry_after=None,
            )

        return reader

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(lambda: {source: reader_for(source) for source in web.SOURCES}),
    )
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(
            lambda: {
                source: (lambda source=source: identities[source].append("identity") or None)
                for source in ("claude", "codex")
            }
        ),
    )
    for _launch in range(2):
        service = web._SourceService(tmp_path)
        try:
            for source in web.SOURCES:
                if source_flags[source]:
                    assert called[source].wait(2), source
                    current = service.get_snapshot()["sources"][source]
                    assert current["quotas"] == []
                    assert current["models"] == [] and current["periods"] == {}
                    assert current["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
                else:
                    assert calls[source] == []
                    assert identities[source] == []
                expected_worker_enabled = (
                    source_flags["antigravity"] or source_flags["antigravity_cli"]
                    if source in {"antigravity", "antigravity_cli"}
                    else source_flags[source]
                )
                assert service.workers[source].enabled is expected_worker_enabled
                assert service.get_snapshot()["sources"][source]["consent"] is source_flags[source]
                if source in {"claude", "codex"}:
                    assert len(identities[source]) == int(source_flags[source])
            for source in web.SOURCES:
                release[source].set()
            for source in web.SOURCES:
                if source_flags[source]:
                    worker = service.workers[source]
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        with worker.condition:
                            if not worker.read_inflight:
                                break
                        time.sleep(0.005)
            assert all(len(calls[source]) == int(source_flags[source]) for source in web.SOURCES)
            for source in {"claude", "codex"}:
                assert len(identities[source]) == 2 * int(source_flags[source])
            assert settings_path.read_bytes() == original_bytes
            assert settings_path.stat().st_mtime_ns == original_mtime
        finally:
            for source in web.SOURCES:
                release[source].set()
            service.close()
        for source in web.SOURCES:
            calls[source].clear()
            called[source].clear()
            release[source].clear()
            if source in identities:
                identities[source].clear()


@pytest.mark.parametrize(
    "auto_mode",
    ["absent", True, False, "true"],
    ids=["legacy", "enabled", "disabled", "invalid"],
)
@pytest.mark.parametrize(
    "legacy_quota,legacy_history", [(False, False), (False, True), (True, False), (True, True)]
)
def test_antigravity_startup_consent_matrix_preserves_stored_scope(
    tmp_path, monkeypatch, auto_mode, legacy_quota, legacy_history
):
    import neuralmeter.web as web

    settings = {
        "antigravity_enabled": legacy_quota,
        "antigravity_cli_usage_enabled": legacy_history,
    }
    if auto_mode != "absent":
        settings["antigravity_auto_enabled"] = auto_mode
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    original = settings_path.read_bytes()
    now = datetime.now(UTC)
    calls = []
    quota_called = threading.Event()
    history_called = threading.Event()

    def quota_reader(_cancel):
        calls.append("quota")
        quota_called.set()
        return SimpleNamespace(
            status="available",
            buckets=[],
            observed_at=now,
            identity=None,
            coverage_partial=False,
            retry_after=None,
        )

    def history_reader(_cancel):
        calls.append("history")
        history_called.set()
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": quota_reader,
                "antigravity_cli": history_reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    quota_allowed = legacy_quota if auto_mode == "absent" else auto_mode is True
    history_allowed = legacy_history
    service = web._SourceService(tmp_path)
    try:
        assert service.workers["antigravity"] is service.workers["antigravity_cli"]
        assert service.workers["antigravity"].enabled is (quota_allowed or history_allowed)
        snapshot = service.get_snapshot()["sources"]
        assert snapshot["antigravity"]["consent"] is quota_allowed
        assert snapshot["antigravity_cli"]["consent"] is history_allowed
        if quota_allowed:
            assert quota_called.wait(1)
        if history_allowed:
            assert history_called.wait(1)
        if not quota_allowed and not history_allowed:
            time.sleep(0.03)
        assert calls.count("quota") == int(quota_allowed)
        assert calls.count("history") == int(history_allowed)
        assert settings_path.read_bytes() == original
    finally:
        service.close()


def test_antigravity_unified_consent_keeps_history_opt_in_separate_and_clears_both_sources(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    calls = []
    quota_called = threading.Event()
    history_called = threading.Event()
    now = datetime.now(UTC)

    def quota_reader(_cancel):
        calls.append("quota")
        quota_called.set()
        return SimpleNamespace(
            status="available",
            buckets=[],
            observed_at=now,
            identity=None,
            coverage_partial=False,
            retry_after=None,
        )

    def history_reader(_cancel):
        calls.append("history")
        history_called.set()
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": quota_reader,
                "antigravity_cli_quota": lambda _cancel: SimpleNamespace(
                    status="quota_unsupported", usage_attempted=False
                ),
                "antigravity_cli": history_reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert quota_called.wait(1)
        assert not history_called.wait(0.05)
        assert calls == ["quota"]
        settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert settings["antigravity_auto_enabled"] is True
        assert settings["antigravity_enabled"] is True
        assert settings.get("antigravity_cli_usage_enabled") is not True
        assert service.workers["antigravity"] is service.workers["antigravity_cli"]
        service.set_consent("antigravity_auto", False)
        snapshot = service.get_snapshot()["sources"]
        for source in ("antigravity", "antigravity_cli"):
            assert snapshot[source]["consent"] is False
            assert snapshot[source]["quotas"] == []
            assert snapshot[source]["models"] == []
            assert snapshot[source]["periods"] == {}
        settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert settings["antigravity_auto_enabled"] is False
        assert settings["antigravity_enabled"] is False
        assert settings.get("antigravity_cli_usage_enabled") is not True
    finally:
        service.close()


def test_agy_usage_runs_only_after_explicit_consent_not_automatic_polling(tmp_path, monkeypatch):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.02)
    cli_calls = []
    ide_calls = []
    now = datetime.now(UTC)
    bucket = SimpleNamespace(
        bucket_id="cli-zero",
        model="gemini-2.5-pro",
        window="5h",
        used_percent=0,
        reset_at=None,
        reset_state="absent",
    )
    cli_result = SimpleNamespace(
        status="available",
        buckets=[bucket],
        observed_at=now,
        identity=None,
        coverage_partial=False,
    )

    def cli_quota(_cancel):
        cli_calls.append("usage")
        return cli_result

    def ide_quota(_cancel):
        ide_calls.append("ide")
        return SimpleNamespace(
            status="available",
            buckets=[bucket],
            observed_at=datetime.now(UTC),
            identity=None,
            coverage_partial=False,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": ide_quota,
                "antigravity_cli_quota": cli_quota,
                "antigravity_cli": lambda _cancel: {"status": "no_local_data"},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        assert cli_calls == []
        service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not cli_calls:
            time.sleep(0.005)
        assert cli_calls == ["usage"]
        deadline = time.monotonic() + 2
        quota = service.get_snapshot()["sources"]["antigravity"]
        while time.monotonic() < deadline:
            buckets = quota.get("buckets", [])
            if buckets and buckets[0]["used_percent"] == 0:
                break
            time.sleep(0.005)
            quota = service.get_snapshot()["sources"]["antigravity"]
        assert quota["buckets"][0]["used_percent"] == 0
        time.sleep(0.1)
        assert cli_calls == ["usage"]
        assert ide_calls == []

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            outcome = service.request_refresh("antigravity")
            if outcome == "queued":
                break
            time.sleep(0.01)
        assert outcome == "queued"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and len(cli_calls) < 2:
            time.sleep(0.005)
        assert cli_calls == ["usage", "usage"]
        time.sleep(0.1)
        assert cli_calls == ["usage", "usage"]
    finally:
        service.close()


@pytest.mark.parametrize("status", ["cli_not_installed", "quota_unsupported"])
def test_agy_preexecution_unavailability_falls_back_to_authorized_ide_quota(
    tmp_path, monkeypatch, status
):
    import neuralmeter.web as web

    cli_calls = []
    ide_calls = []
    now = datetime.now(UTC)

    def cli_quota(_cancel):
        cli_calls.append("usage")
        return SimpleNamespace(
            status=status,
            usage_attempted=False,
            buckets=(),
            observed_at=None,
        )

    def ide_quota(_cancel):
        ide_calls.append("ide")
        return SimpleNamespace(
            status="available",
            buckets=[
                SimpleNamespace(
                    bucket_id="ide-week",
                    model="gemini-2.5-pro",
                    window="weekly",
                    used_percent=37,
                    reset_at=now + timedelta(hours=2),
                    reset_state="valid",
                )
            ],
            observed_at=datetime.now(UTC),
            identity=None,
            coverage_partial=False,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": ide_quota,
                "antigravity_cli_quota": cli_quota,
                "antigravity_cli": lambda _cancel: {"status": "not_connected"},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not ide_calls:
            time.sleep(0.005)
        snapshot = service.get_snapshot()["sources"]["antigravity"]
        assert cli_calls == ["usage"]
        assert ide_calls
        assert snapshot["status"] == "available"
        assert snapshot["buckets"][0]["used_percent"] == 37
        assert service.antigravity_quota_source == "ide"
    finally:
        service.close()


def test_agy_history_refresh_requires_only_history_consent_and_never_reads_quota(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    settings = {
        "antigravity_auto_enabled": False,
        "antigravity_enabled": False,
    }
    (tmp_path / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    calls = []

    def quota_reader(_cancel):
        calls.append("ide")
        return SimpleNamespace(status="available", buckets=[], observed_at=datetime.now(UTC))

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(status="request_failed", usage_attempted=True)

    def history_reader(_cancel):
        calls.append("history")
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 30.0)
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": quota_reader,
                "antigravity_cli_quota": cli_reader,
                "antigravity_cli": history_reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_cli", True)
        worker = service.workers["antigravity"]
        assert worker is service.workers["antigravity_cli"]
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "history" not in calls:
            time.sleep(0.005)
        assert calls == ["history"]
        assert service.request_refresh("antigravity") == "not_authorized"
        _wait_for_worker_idle(worker)
        with worker.condition:
            worker.next_read_at = 0
        assert service.request_refresh("antigravity_cli") == "queued"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and calls.count("history") < 2:
            time.sleep(0.005)
        assert calls == ["history", "history"]
        assert service.get_snapshot()["sources"]["antigravity"]["consent"] is False
        assert service.get_snapshot()["sources"]["antigravity_cli"]["consent"] is True
        persisted = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert persisted["antigravity_auto_enabled"] is False
        assert persisted["antigravity_cli_usage_enabled"] is True
    finally:
        service.close()


def test_agy_quota_refresh_does_not_read_history_without_history_consent(tmp_path, monkeypatch):
    import neuralmeter.web as web

    (tmp_path / "settings.json").write_text(
        json.dumps({"antigravity_auto_enabled": True, "antigravity_enabled": True}),
        encoding="utf-8",
    )
    calls = []

    def quota_reader(_cancel):
        calls.append("ide")
        return SimpleNamespace(status="available", buckets=[], observed_at=datetime.now(UTC))

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(status="request_failed", usage_attempted=True)

    def history_reader(_cancel):
        calls.append("history")
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 30.0)
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": quota_reader,
                "antigravity_cli_quota": cli_reader,
                "antigravity_cli": history_reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        worker = service.workers["antigravity"]
        _wait_for_worker_idle(worker)
        assert calls == ["ide"]
        assert service.request_refresh("antigravity_cli") == "not_authorized"
        with worker.condition:
            worker.next_read_at = 0
        assert service.request_refresh("antigravity") == "queued"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and "cli" not in calls:
            time.sleep(0.005)
        assert calls == ["ide", "cli"]
        assert service.get_snapshot()["sources"]["antigravity_cli"]["consent"] is False
    finally:
        service.close()


@pytest.mark.parametrize(
    ("status", "retry_after"),
    [("request_failed", None), ("unknown", None), ("rate_limited", 120)],
)
def test_agy_postexecution_failures_never_fallback_and_only_typed_retry_sets_backoff(
    tmp_path, monkeypatch, status, retry_after
):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 30.0)
    calls = []

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(
            status=status,
            retry_after=retry_after,
            usage_attempted=True,
            buckets=(),
            observed_at=None,
        )

    def ide_reader(_cancel):
        calls.append("ide")
        return SimpleNamespace(status="available", buckets=[], observed_at=datetime.now(UTC))

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": cli_reader, "antigravity": ide_reader},
    )
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not calls:
            time.sleep(0.005)
        assert calls == ["cli"]
        worker = service.workers["antigravity"]
        _wait_for_worker_idle(worker)
        if retry_after is None:
            assert worker.rate_limited_until == 0.0
        else:
            assert worker.rate_limited_until - time.monotonic() > retry_after - 1.0
        assert service.request_refresh("antigravity") == "cooldown"
        assert calls == ["cli"]
    finally:
        service.close()


def test_antigravity_rate_limited_quota_keeps_separately_opted_in_history_available(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "antigravity_auto_enabled": True,
                "antigravity_enabled": True,
                "antigravity_cli_usage_enabled": True,
            }
        ),
        encoding="utf-8",
    )
    quota_called = threading.Event()
    history_called = threading.Event()
    now = datetime.now(UTC)

    def quota_reader(_cancel):
        quota_called.set()
        return SimpleNamespace(
            status="rate_limited",
            retry_after=300,
            buckets=[],
            observed_at=now,
            identity=None,
            coverage_partial=False,
        )

    def history_reader(_cancel):
        history_called.set()
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity": quota_reader,
                "antigravity_cli": history_reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        assert quota_called.wait(1)
        assert history_called.wait(1)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            snapshot = service.get_snapshot()["sources"]
            if (
                snapshot["antigravity"]["status"] == "rate_limited"
                and snapshot["antigravity_cli"]["status"] == "no_local_data"
            ):
                break
            time.sleep(0.005)
        assert snapshot["antigravity"]["status"] == "rate_limited"
        assert snapshot["antigravity_cli"]["status"] == "no_local_data"
    finally:
        service.close()


@pytest.mark.parametrize("source_name", ["claude", "codex", "antigravity_cli"])
@pytest.mark.parametrize("invalid", [1, "true", None, [], {}])
def test_startup_invalid_persisted_consent_never_enables_reader(
    tmp_path, monkeypatch, invalid, source_name
):
    import neuralmeter.web as web

    settings = {
        web.CONSENT_KEYS[source_name]: invalid,
        "theme": "light",
        "other_setting": "preserve",
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    original = path.read_bytes()
    reads = []
    identities = []
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: reads.append("claude"),
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: None,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(lambda: {"claude": lambda: identities.append("identity")}),
    )
    service = web._SourceService(tmp_path)
    try:
        time.sleep(0.03)
        assert not service.workers[source_name].enabled
        assert reads == identities == []
        assert service.get_snapshot()["sources"][source_name]["consent"] is False
        assert path.read_bytes() == original
    finally:
        service.close()


def test_startup_partial_settings_missing_consent_keys_stays_opted_out(tmp_path, monkeypatch):
    import neuralmeter.web as web

    path = tmp_path / "settings.json"
    original = b'{"theme":"aurora","custom_setting":7}'
    path.write_bytes(original)
    calls = []
    identities = []
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                source: (lambda _cancel, source=source: calls.append(source))
                for source in web.SOURCES
            }
        ),
    )
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(
            lambda: {
                "claude": lambda: identities.append("claude"),
                "codex": lambda: identities.append("codex"),
            }
        ),
    )
    service = web._SourceService(tmp_path)
    try:
        time.sleep(0.03)
        assert calls == identities == []
        assert all(not worker.enabled for worker in service.workers.values())
        assert path.read_bytes() == original
    finally:
        service.close()


def test_refresh_spam_from_parallel_http_clients_coalesces_and_reconsent_keeps_floor(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    calls = []
    first_read = threading.Event()
    window = SimpleNamespace(percent=31, reset_at=datetime.now(UTC) + timedelta(hours=1))

    def reader(_cancel):
        calls.append("read")
        first_read.set()
        return SimpleNamespace(
            status="available",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            retry_after=None,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": reader,
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: {},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    dashboard.start(open_browser=False)
    try:
        with urlopen(dashboard.url + "api/bootstrap") as response:
            bootstrap = json.loads(response.read())
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]

        def post(path, payload):
            request = Request(
                dashboard.url + path,
                data=json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie,
                    "Origin": dashboard.url.rstrip("/"),
                    "Sec-Fetch-Site": "same-origin",
                    "X-NeuralMeter-CSRF": bootstrap["csrf"],
                },
                method="POST",
            )
            with urlopen(request) as response:
                return json.loads(response.read())

        assert post("api/consent", {"source": "claude", "enabled": True}) == {"ok": True}
        assert first_read.wait(2)
        worker = dashboard.service.workers["claude"]
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with worker.condition:
                if not worker.read_inflight:
                    break
            time.sleep(0.005)
        generation = worker.current_generation()
        settings_before_idempotent_post = (tmp_path / "settings.json").read_bytes()
        mtime_before_idempotent_post = (tmp_path / "settings.json").stat().st_mtime_ns
        assert post("api/consent", {"source": "claude", "enabled": True}) == {"ok": True}
        assert worker.current_generation() == generation
        assert (tmp_path / "settings.json").read_bytes() == settings_before_idempotent_post
        assert (tmp_path / "settings.json").stat().st_mtime_ns == mtime_before_idempotent_post
        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(
                pool.map(
                    lambda _n: post("api/refresh", {"source": "claude"}),
                    range(20),
                )
            )
        assert replies == [{"accepted": False, "reason": "cooldown"}] * 20
        assert post("api/refresh", {"source": "all"}) == {
            "accepted": False,
            "reason": "cooldown",
        }
        assert post("api/consent", {"source": "claude", "enabled": False}) == {"ok": True}
        assert post("api/consent", {"source": "claude", "enabled": True}) == {"ok": True}
        assert post("api/refresh", {"source": "claude"}) == {
            "accepted": False,
            "reason": "cooldown",
        }
        time.sleep(0.03)
        assert calls == ["read"]
    finally:
        dashboard.close()


@pytest.mark.parametrize("transition", ["identity-change", "disable-enable"])
def test_stale_429_retry_after_survives_identity_and_generation_fences(
    tmp_path, transition, monkeypatch
):
    import neuralmeter.web as web

    now = [1000.0]
    identity = ["a" * 64]
    started = threading.Event()
    release = threading.Event()
    second_read = threading.Event()
    calls = []
    window = SimpleNamespace(percent=23, reset_at=datetime.now(UTC) + timedelta(hours=1))

    def reader(cancel):
        calls.append(cancel)
        if len(calls) == 1:
            started.set()
            assert release.wait(2)
            # Deliberately return a 429 even when old generation's cancel is set.
            return SimpleNamespace(
                status="rate_limited",
                five_hour=window,
                seven_day=window,
                observed_at=datetime.now(UTC),
                auth_status="unknown",
                retry_after=60,
            )
        second_read.set()
        return SimpleNamespace(
            status="available",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            retry_after=None,
            identity=identity[0],
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": reader,
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: {},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(lambda: {"claude": lambda: identity[0]}),
    )
    service = web._SourceService(tmp_path, monotonic=lambda: now[0])
    try:
        service.set_consent("claude", True)
        assert started.wait(2)
        worker = service.workers["claude"]
        old_generation = worker.current_generation()
        if transition == "identity-change":
            identity[0] = "b" * 64
            assert service._observe_identity("claude", identity[0], old_generation) == 1
        else:
            service.set_consent("claude", False)
            service.set_consent("claude", True)
            assert calls[0].is_set()
            assert worker.current_generation() == old_generation + 2
        release.set()

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with worker.condition:
                limited_until = worker.rate_limited_until
                inflight = worker.read_inflight
            if limited_until >= 1060.0 and not inflight:
                break
            time.sleep(0.005)
        assert limited_until == 1060.0
        assert calls.__len__() == 1
        assert worker.refresh() is False
        service.set_consent("claude", True)
        stale = service.get_snapshot()["sources"]["claude"]
        assert stale["quotas"] == [] and stale["models"] == []
        assert not any(item.get("percent") == 23 for item in stale["quotas"])

        now[0] = 1059.0
        with worker.condition:
            worker.condition.notify_all()
        time.sleep(0.03)
        assert len(calls) == 1
        now[0] = 1060.0
        with worker.condition:
            worker.condition.notify_all()
        assert second_read.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = service.get_snapshot()["sources"]["claude"]
            if current["quotas"]:
                break
            time.sleep(0.005)
        assert len(calls) == 2
        assert [item["percent"] for item in current["quotas"]] == [23, 23]
        assert current["status"] == "available"
    finally:
        release.set()
        service.close()


def test_local_identity_change_fences_inflight_result_and_shutdown_joins(tmp_path, monkeypatch):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.02)

    identity = ["a" * 64]
    started = threading.Event()
    release = threading.Event()
    calls = []
    identity_reads = []

    def reader(_cancel):
        calls.append(identity[0])
        if len(calls) == 1:
            started.set()
            assert release.wait(2)
        percent = 11 if calls[-1] == "a" * 64 else 22
        window = SimpleNamespace(percent=percent, reset_at=datetime.now(UTC) + timedelta(hours=1))
        return SimpleNamespace(
            status="available",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            identity=calls[-1],
            retry_after=None,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": reader,
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: {},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )

    def identity_reader():
        identity_reads.append(identity[0])
        return identity[0]

    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(lambda: {"claude": identity_reader}),
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    try:
        assert calls == [] and identity_reads == []
        dashboard.service.get_snapshot()
        assert identity_reads == []
        dashboard.service.set_consent("claude", True)
        assert started.wait(2)
        worker = dashboard.service.workers["claude"]
        generation = worker.current_generation()
        stale_source = dashboard.service.snapshot["sources"]["claude"]
        stale_source.update(
            {
                "models": [{"model": "gemini-2.5-pro", "input_tokens": 7654321}],
                "periods": {"today": {"models": [{"output_tokens": 7654321}]}},
                "totals": {"input_tokens": 7654321},
                "coverage_partial": True,
            }
        )
        identity[0] = "b" * 64
        assert dashboard.service._observe_identity("claude", identity[0], generation) == 1
        while_snapshot = dashboard.service.get_snapshot()["sources"]["claude"]
        assert while_snapshot["quotas"] == []
        assert while_snapshot["models"] == [] and while_snapshot["periods"] == {}
        assert while_snapshot["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        assert "7654321" not in json.dumps(while_snapshot)
        assert len(calls) == 1
        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            snapshot = dashboard.service.get_snapshot()["sources"]["claude"]
            if snapshot["quotas"]:
                break
            time.sleep(0.01)
        assert [item["percent"] for item in snapshot["quotas"]] == [22, 22]
        assert calls == ["a" * 64, "b" * 64]
        assert "a" * 64 not in json.dumps(snapshot)
        assert "b" * 64 not in json.dumps(snapshot)
        before_get = len(identity_reads)
        dashboard.service.get_snapshot()
        assert len(identity_reads) == before_get
    finally:
        release.set()
        dashboard.close()
    assert not dashboard.service.identity_thread.is_alive()
    assert all(not worker.thread.is_alive() for worker in dashboard.service.workers.values())


def test_unavailable_identity_baseline_does_not_restart_reader(tmp_path, monkeypatch):
    import neuralmeter.web as web

    reads = []
    identity_probes = []

    def reader(_cancel):
        reads.append("read")
        window = SimpleNamespace(percent=12, reset_at=datetime.now(UTC) + timedelta(hours=1))
        return SimpleNamespace(
            status="available",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            identity=None,
            retry_after=None,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": reader,
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: {},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )

    def unknown_identity():
        identity_probes.append("probe")
        return None

    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(lambda: {"claude": unknown_identity}),
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    try:
        dashboard.service.set_consent("claude", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not reads:
            time.sleep(0.01)
        time.sleep(0.05)
        assert reads == ["read"]
        assert dashboard.service.identity_epochs["claude"] == 0
        assert identity_probes
    finally:
        dashboard.close()


@pytest.mark.parametrize(
    "source_name",
    ["claude", "codex", "antigravity_cli", "claude_history", "codex_history"],
)
def test_snapshot_ttl_clears_all_payload_fields_from_public_api(dashboard, source_name):
    import neuralmeter.web as web

    source = dashboard.service.snapshot["sources"][source_name]
    now = datetime.now(UTC)
    sentinel = 9876543210123
    source.update(
        {
            "status": "available",
            "status_label": "Dados disponíveis",
            "consent": True,
            "installed": True,
            "auth_status": "authenticated",
            "quotas": [
                {
                    "label": "expired",
                    "percent": 77,
                    "reset_at": (now - timedelta(seconds=1)).isoformat(),
                },
                {
                    "label": "fresh",
                    "percent": 33,
                    "reset_at": (now + timedelta(hours=1)).isoformat(),
                },
            ],
            "models": [{"model": "gemini-2.5-pro", "input_tokens": sentinel}],
            "periods": {
                "today": {"models": [{"model": "gemini-2.5-pro", "output_tokens": sentinel}]},
                "last_7_days": {"models": [{"model": "gemini-2.5-pro", "output_tokens": sentinel}]},
                "history": {"models": [{"model": "gemini-2.5-pro", "output_tokens": sentinel}]},
            },
            "totals": {
                "input_tokens": sentinel,
                "output_tokens": sentinel,
                "calculated_input_tokens": sentinel,
                "calculated_output_tokens": sentinel,
            },
            "coverage_partial": True,
            "observed_at": now.isoformat(),
            "future_data_field": sentinel,
        }
    )
    dashboard.service.settings[web.CONSENT_KEYS[source_name]] = True
    dashboard.service.snapshot_observed_mono[source_name] = 0.0
    dashboard.service.monotonic = lambda: web.SOURCE_SNAPSHOT_TTL_SECONDS + 1
    with urlopen(dashboard.url + "api/snapshot") as response:
        serialized = response.read().decode("utf-8")
        result = json.loads(serialized)["sources"][source_name]
    assert result["status"] == "unknown"
    assert result["status_label"] == "Desconhecido"
    assert result["auth_status"] == "unknown"
    assert result["consent"] is True and result["installed"] is True
    assert result["quotas"] == []
    assert result["models"] == []
    assert result["periods"] == {}
    assert result["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
    assert result["coverage_partial"] is False
    assert result["observed_at"] is None
    assert str(sentinel) not in serialized
    assert "future_data_field" not in result


def _history_payload(now: datetime, sentinel: int) -> dict:
    return {
        "status": "available",
        "models": [
            {
                "model": "gpt-6.1-sol",
                "input_tokens": sentinel,
                "output_tokens": sentinel,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
            }
        ],
        "periods": {
            name: {"models": [{"model": "gpt-6.1-sol", "output_tokens": sentinel}]}
            for name in ("today", "last_7_days", "history")
        },
        "totals": {
            "input_tokens": sentinel,
            "output_tokens": sentinel,
            "calculated_input_tokens": 0,
            "calculated_output_tokens": 0,
        },
        "coverage_partial": False,
        "observed_at": now.isoformat(),
    }


@pytest.mark.parametrize("source_name", ["claude_history", "codex_history"])
def test_history_reader_failure_clears_existing_snapshot_and_joins(
    tmp_path, monkeypatch, source_name
):
    import neuralmeter.web as web

    entered = threading.Event()
    release = threading.Event()

    def fail_reader(_cancel):
        entered.set()
        assert release.wait(timeout=1)
        raise RuntimeError("synthetic history failure")

    _install_synthetic_readers(monkeypatch, web, {source_name: fail_reader})
    service = web._SourceService(tmp_path)
    sentinel = 9876543210123
    try:
        service.set_consent(source_name, True, persist=False)
        worker = service.workers[source_name]
        assert entered.wait(timeout=1)
        service.snapshot["sources"][source_name].update(
            web._history_dto(_history_payload(datetime.now(UTC), sentinel))
        )
        release.set()
        with worker.condition:
            assert worker.condition.wait_for(lambda: not worker.read_inflight, timeout=1)

        snapshot = service.get_snapshot()["sources"][source_name]
        serialized = json.dumps(snapshot)
        assert snapshot["status"] == "request_failed"
        assert snapshot["models"] == []
        assert snapshot["periods"] == {}
        assert snapshot["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        assert str(sentinel) not in serialized
    finally:
        release.set()
        service.close()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


@pytest.mark.parametrize("source_name", ["claude_history", "codex_history"])
def test_history_disconnect_fences_late_callback_and_joins(tmp_path, monkeypatch, source_name):
    import neuralmeter.web as web

    entered = threading.Event()
    release = threading.Event()
    sentinel = 1234567890123

    def delayed_reader(_cancel):
        entered.set()
        assert release.wait(timeout=1)
        return _history_payload(datetime.now(UTC), sentinel)

    _install_synthetic_readers(monkeypatch, web, {source_name: delayed_reader})
    service = web._SourceService(tmp_path)
    try:
        service.set_consent(source_name, True, persist=False)
        worker = service.workers[source_name]
        assert entered.wait(timeout=1)
        service.snapshot["sources"][source_name].update(
            web._history_dto(_history_payload(datetime.now(UTC), sentinel))
        )
        service.set_consent(source_name, False, persist=False)
        release.set()
        with worker.condition:
            assert worker.condition.wait_for(lambda: not worker.read_inflight, timeout=1)

        snapshot = service.get_snapshot()["sources"][source_name]
        assert snapshot["status"] == "not_connected"
        assert snapshot["consent"] is False
        assert snapshot["models"] == []
        assert snapshot["periods"] == {}
        assert snapshot["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        assert str(sentinel) not in json.dumps(snapshot)
    finally:
        release.set()
        service.close()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


@pytest.mark.parametrize("source_name", ["claude_history", "codex_history"])
def test_history_ttl_fences_late_callback_and_joins(tmp_path, monkeypatch, source_name):
    import neuralmeter.web as web

    clock = [1000.0]
    entered = threading.Event()
    release = threading.Event()
    sentinel = 445566778899

    def delayed_reader(_cancel):
        entered.set()
        assert release.wait(timeout=1)
        return _history_payload(datetime.now(UTC), sentinel)

    _install_synthetic_readers(monkeypatch, web, {source_name: delayed_reader})
    service = web._SourceService(tmp_path, monotonic=lambda: clock[0])
    try:
        service.set_consent(source_name, True, persist=False)
        worker = service.workers[source_name]
        assert entered.wait(timeout=1)
        source = service.snapshot["sources"][source_name]
        source.update(web._history_dto(_history_payload(datetime.now(UTC), sentinel)))
        service.snapshot_observed_mono[source_name] = clock[0] - web.SOURCE_SNAPSHOT_TTL_SECONDS + 5
        assert (
            service.get_snapshot()["sources"][source_name]["models"][0]["input_tokens"] == sentinel
        )

        clock[0] += 6
        expired = service.get_snapshot()["sources"][source_name]
        assert expired["status"] == "unknown"
        assert expired["models"] == []
        assert expired["periods"] == {}
        assert expired["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        release.set()
        with worker.condition:
            assert worker.condition.wait_for(lambda: not worker.read_inflight, timeout=1)

        after_callback = service.get_snapshot()["sources"][source_name]
        assert after_callback["status"] == "unknown"
        assert after_callback["models"] == []
        assert str(sentinel) not in json.dumps(after_callback)
    finally:
        release.set()
        service.close()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def test_codex_conflicting_session_stays_unknown_through_api_and_hud(tmp_path, monkeypatch, qapp):
    import neuralmeter.web as web
    from neuralmeter.cli_history import UNKNOWN_MODEL, read_codex_history
    from neuralmeter.ui.app import _hud_payloads_from_snapshot
    from neuralmeter.ui.hud import HudWindow

    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    sessions = tmp_path / "codex" / "sessions"
    archived = tmp_path / "codex" / "archived_sessions"

    def write_copy(path, session_id, input_tokens, output_tokens, *, model="gpt-6.1-sol"):
        usage = {
            "input_tokens": input_tokens,
            "cached_input_tokens": 0,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": 0,
            "total_tokens": input_tokens + output_tokens,
        }
        rows = [
            {"type": "session_meta", "payload": {"id": session_id}},
            {"type": "turn_context", "payload": {"model": model}},
            {
                "type": "event_msg",
                "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
                "timestamp": now.isoformat(),
            },
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    write_copy(
        sessions / "2026" / "12" / "03" / "rollout-a.jsonl",
        "SYNTHETIC_SHARED_SESSION",
        10,
        4,
    )
    write_copy(archived / "rollout-b.jsonl", "SYNTHETIC_SHARED_SESSION", 90, 9)
    write_copy(
        sessions / "2026" / "12" / "03" / "rollout-independent.jsonl",
        "SYNTHETIC_INDEPENDENT_SESSION",
        7,
        3,
        model="synthetic-nonpublic-model",
    )
    _install_synthetic_readers(
        monkeypatch,
        web,
        {
            "codex_history": lambda cancel: read_codex_history(
                consent_granted=True,
                roots=(sessions, archived),
                cancel_event=cancel,
                now=now,
                timezone=UTC,
            )
        },
    )
    service_data = tmp_path / "service"
    service_data.mkdir()
    service = web.LocalSourceService(service_data)
    dashboard = LocalDashboard(port=0, service=service, owns_service=False)
    hud = HudWindow()
    dashboard.start(open_browser=False)
    try:
        hud.show()
        visibility_deadline = time.monotonic() + 2
        while not hud.isVisible() and time.monotonic() < visibility_deadline:
            qapp.processEvents()
            time.sleep(0.01)
        qapp.processEvents()
        assert hud.isVisible()
        service.set_consent("codex_history", True)
        deadline = time.monotonic() + 3
        snapshot = service.get_snapshot()
        while time.monotonic() < deadline:
            snapshot = service.get_snapshot()
            if snapshot["sources"]["codex_history"]["status"] == "partial":
                break
            time.sleep(0.01)
        assert snapshot["sources"]["codex_history"]["status"] == "partial"

        with urlopen(dashboard.url + "api/snapshot", timeout=3) as response:
            api = json.loads(response.read())
        history = api["sources"]["codex_history"]
        assert history["coverage_partial"] is True
        assert history["totals"]["input_tokens"] is None
        assert history["totals"]["output_tokens"] is None
        for period in ("today", "last_7_days", "history"):
            rows = history["periods"][period]["models"]
            unknown = next(row for row in rows if row["model"] == UNKNOWN_MODEL)
            assert (unknown["input_tokens"], unknown["output_tokens"]) == (7, 3)
            assert unknown["coverage_partial"] is True
        assert "synthetic-nonpublic-model" not in json.dumps(api)

        payload = _hud_payloads_from_snapshot(api)["codex"]
        hud.set_codex_status(payload)
        qapp.processEvents()
        assert hud.isVisible()
        assert payload["history"]["coverage_partial"] is True
        assert payload["history"]["totals"] == {
            "input_tokens": None,
            "output_tokens": None,
        }
        assert hud._payloads["codex"]["history"]["coverage_partial"] is True
        assert hud.codex_status.text() == "Estado desconhecido"
        hud_text = hud.codex_status.text() + hud.codex_status.toolTip()
        assert "parcial" in hud_text.lower()
        assert "entrada —" in hud_text
        assert "saída —" in hud_text
        assert all(
            token not in hud_text
            for token in ("entrada 7", "saída 3", "entrada 10", "saída 4", "entrada 90", "saída 9")
        )
        assert "SYNTHETIC_SHARED_SESSION" not in json.dumps(api)
        assert "SYNTHETIC_INDEPENDENT_SESSION" not in json.dumps(api)
    finally:
        dashboard.close()
        service.close()
        hud.close()
    assert all(not worker.thread.is_alive() for worker in service.workers.values())
    assert not service.identity_thread.is_alive()


def test_snapshot_payload_key_inventory_is_explicit():
    import neuralmeter.web as web

    window = SimpleNamespace(percent=None, reset_at=None)
    claude = web._claude_dto(
        SimpleNamespace(
            status="available",
            auth_status="authenticated",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
        )
    )
    codex = web._codex_dto(
        SimpleNamespace(
            status="available", windows=[], observed_at=datetime.now(UTC), coverage_partial=False
        )
    )
    agy = web._agy_dto({"status": "available", "models": [], "periods": {}})
    antigravity = web._antigravity_dto(
        SimpleNamespace(
            status="available",
            buckets=[],
            observed_at=datetime.now(UTC),
            identity=None,
            coverage_partial=False,
        )
    )
    api_keys = set().union(*(set(item) for item in (claude, codex, agy, antigravity)))
    data_keys = api_keys - web._SOURCE_METADATA_FIELDS
    assert data_keys == web._SOURCE_DATA_FIELDS
    assert api_keys == web._SOURCE_DATA_FIELDS | web._SOURCE_METADATA_FIELDS


def test_antigravity_supported_cli_discovery_state_is_accepted_and_not_quota(tmp_path, monkeypatch):
    import neuralmeter.web as web

    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path)
    try:
        service.set_discovery_state("antigravity_cli", "quota_supported", "1.5.25")
        source = service.get_snapshot()["sources"]["antigravity"]
        assert source["discovery_status"] == "quota_supported"
        assert source["version"] == "1.5.25"
        assert source["installed"] is True
        assert source["status"] == "unknown"
        assert source["quotas"] == []
    finally:
        service.close()


@pytest.mark.parametrize(
    ("reset_at", "expired"),
    [
        (None, False),
        ("invalid-reset", False),
        ("2026-12-03T12:00:00", False),
        ("2027-12-05T12:00:00+00:00", False),
        ("2026-12-03T11:59:59+00:00", True),
    ],
)
def test_quota_without_valid_reset_is_unknown_in_api_and_hud(
    tmp_path, monkeypatch, reset_at, expired
):
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    wall_now = [datetime(2026, 12, 3, 12, tzinfo=UTC)]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = wall_now[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    _install_synthetic_readers(monkeypatch, web, {})
    value = SimpleNamespace(
        status="available",
        auth_status="authenticated",
        five_hour=SimpleNamespace(percent=77, reset_at=reset_at),
        seven_day=SimpleNamespace(percent=55, reset_at=reset_at),
        observed_at=wall_now[0],
    )
    dto = web._claude_dto(value)
    snapshot = web._new_snapshot()
    snapshot["sources"]["claude"].update(dto)
    hud = _hud_payloads_from_snapshot(snapshot)["claude"]

    assert dto["quotas"][0]["percent"] is None
    assert dto["quotas"][0]["reset_at"] is None
    assert dto["quotas"][0]["expired"] is expired
    assert hud["five_hour"]["percent"] is None


def test_missing_reset_is_unknown_for_all_official_quota_dtos_and_hud():
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    now = datetime.now(UTC)
    window = SimpleNamespace(percent=77, reset_at=None)
    claude = web._claude_dto(
        SimpleNamespace(
            status="available",
            auth_status="authenticated",
            five_hour=window,
            seven_day=window,
            observed_at=now,
        )
    )
    codex = web._codex_dto(
        SimpleNamespace(
            status="available",
            windows=[SimpleNamespace(scope="primary", percent=77, reset_at=None)],
            observed_at=now,
            coverage_partial=False,
        )
    )
    antigravity = web._antigravity_dto(
        SimpleNamespace(
            status="available",
            buckets=[
                SimpleNamespace(
                    bucket_id="synthetic",
                    model="gemini-2.5-pro",
                    window="day",
                    used_percent=77,
                    reset_at=None,
                )
            ],
            observed_at=now,
            identity=None,
            coverage_partial=False,
        )
    )
    snapshot = web._new_snapshot()
    snapshot["sources"]["claude"].update(claude)
    snapshot["sources"]["codex"].update(codex)
    snapshot["sources"]["antigravity"].update(antigravity)
    hud = _hud_payloads_from_snapshot(snapshot)

    assert claude["quotas"][0]["percent"] is None
    assert codex["quotas"][0]["percent"] is None
    assert antigravity["quotas"][0]["percent"] is None
    assert hud["claude"]["five_hour"]["percent"] is None
    assert hud["codex"]["windows"][0]["percent"] is None
    assert hud["antigravity"]["buckets"][0]["used_percent"] is None


def test_fresh_explicit_zero_without_reset_survives_snapshot_and_hud(tmp_path, monkeypatch):
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    _install_synthetic_readers(monkeypatch, web, {})
    observed_zero = SimpleNamespace(percent=0, reset_at=None, reset_state="absent")
    dtos = {
        "claude": web._claude_dto(
            SimpleNamespace(
                status="available",
                auth_status="authenticated",
                five_hour=observed_zero,
                seven_day=observed_zero,
                observed_at=now,
            )
        ),
        "codex": web._codex_dto(
            SimpleNamespace(
                status="available",
                windows=[
                    SimpleNamespace(
                        scope="primary",
                        percent=0,
                        reset_at=None,
                        reset_state="absent",
                        window_minutes=300,
                    )
                ],
                observed_at=now,
                coverage_partial=False,
            )
        ),
        "antigravity": web._antigravity_dto(
            SimpleNamespace(
                status="available",
                buckets=[
                    SimpleNamespace(
                        bucket_id="zero",
                        model="gemini-2.5-pro",
                        window="5h",
                        used_percent=0,
                        reset_at=None,
                        reset_state="absent",
                    )
                ],
                observed_at=now,
                identity=None,
                coverage_partial=False,
            )
        ),
    }
    service = web._SourceService(tmp_path, monotonic=lambda: 50.0)
    try:
        for source, dto in dtos.items():
            service.snapshot["sources"][source].update(dto)
            service.settings[web.CONSENT_KEYS[source]] = True
            service.snapshot_observed_mono[source] = 50.0

        snapshot = service.get_snapshot()
        hud = _hud_payloads_from_snapshot(snapshot)

        assert snapshot["sources"]["claude"]["quotas"][0]["percent"] == 0
        assert snapshot["sources"]["codex"]["quotas"][0]["percent"] == 0
        assert snapshot["sources"]["antigravity"]["buckets"][0]["used_percent"] == 0
        assert hud["claude"]["five_hour"]["percent"] == 0
        assert hud["claude"]["five_hour"]["reset_state"] == "absent"
        assert hud["codex"]["windows"][0]["percent"] == 0
        assert hud["codex"]["windows"][0]["reset_state"] == "absent"
        assert hud["antigravity"]["buckets"][0]["used_percent"] == 0
        assert hud["antigravity"]["buckets"][0]["reset_state"] == "absent"
    finally:
        service.close()


@pytest.mark.parametrize(
    ("remaining", "reset_kind", "expected_percent"),
    [
        (0.99999, "absent", None),
        (0.99999, "null", None),
        (0.99999, "future", 0.001),
        (1.0, "absent", 0),
        (0.0, "future", 100),
    ],
)
def test_agy_precision_survives_service_api_dashboard_and_hud(
    tmp_path, monkeypatch, remaining, reset_kind, expected_percent
):
    import neuralmeter.web as web
    from neuralmeter.antigravity_cli import parse_agy_usage
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    now = datetime.now(UTC)
    bucket = {
        "id": "precision",
        "name": "Precision",
        "window": "5h",
        "remaining_fraction": remaining,
    }
    if reset_kind == "null":
        bucket["reset_time"] = None
    elif reset_kind == "future":
        bucket["reset_time"] = (now + timedelta(days=1)).isoformat()
    parsed = parse_agy_usage(
        {
            "status": "success",
            "command": {
                "name": "usage",
                "data": {"groups": [{"name": "quota", "buckets": [bucket]}]},
            },
        }
    )
    assert parsed is not None
    buckets, partial = parsed
    calls = []
    ide_calls = []

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(
            status="available",
            buckets=buckets,
            observed_at=now,
            identity=None,
            coverage_partial=partial,
        )

    def ide_reader(_cancel):
        ide_calls.append("ide")
        return SimpleNamespace(status="not_connected", buckets=(), observed_at=None, identity=None)

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": cli_reader, "antigravity": ide_reader},
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    dashboard.start(open_browser=False)
    try:
        dashboard.service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = dashboard.service.get_snapshot()["sources"]["antigravity"]
            if state["status"] == "available" and state["observed_at"] is not None:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("synthetic Antigravity quota did not publish")

        with urlopen(dashboard.url + "api/snapshot") as response:
            api_snapshot = json.loads(response.read())
        source = api_snapshot["sources"]["antigravity"]
        hud = _hud_payloads_from_snapshot(api_snapshot)["antigravity"]

        if expected_percent is None:
            assert source["buckets"][0]["used_percent"] is None
            assert hud["buckets"][0]["used_percent"] is None
        else:
            assert source["buckets"][0]["used_percent"] == pytest.approx(expected_percent)
            assert hud["buckets"][0]["used_percent"] == pytest.approx(expected_percent)
        assert source["buckets"][0]["reset_state"] == (
            "valid" if reset_kind == "future" else "absent"
        )
        assert calls == ["cli"]
        assert ide_calls == []
    finally:
        dashboard.close()


@pytest.mark.parametrize(
    ("literal", "reset", "expected_percent"),
    [
        ("1", "absent", 0.0),
        ("0", "future", 100.0),
        ("0.99999999999999999", "absent", None),
        ("0.99999999999999999", "future", None),
        ("1.00000000000000001", "future", None),
        ("1e-400", "future", None),
    ],
)
def test_agy_exact_raw_fraction_remains_sanitized_through_api_and_hud(
    tmp_path, monkeypatch, literal, reset, expected_percent
):
    import neuralmeter.web as web
    from neuralmeter.antigravity_cli import (
        AntigravityCliDiscovery,
        _UsageProcessResult,
        read_antigravity_cli_quota,
    )
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    executable = tmp_path / "agy.exe"
    executable.touch()
    reset_field = {
        "absent": b"",
        "future": b',"reset_time":"2027-06-01T00:00:00Z"',
    }[reset]
    raw_json = (
        b'{"status":"success","command":{"name":"usage","data":{"groups":[{'
        b'"name":"quota","buckets":[{"id":"raw","name":"Raw",'
        b'"window":"5h","remaining_fraction":' + literal.encode("ascii") + reset_field + b"}]}]}}}"
    )
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli._run_usage_process",
        lambda *_args, **_kwargs: _UsageProcessResult("complete", raw_json, b"", 0, True),
    )

    def cli_reader(_cancel):
        return read_antigravity_cli_quota(
            discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
        )

    (tmp_path / "service").mkdir()
    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": cli_reader},
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path / "service")
    dashboard.start(open_browser=False)
    try:
        dashboard.service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            source = dashboard.service.get_snapshot()["sources"]["antigravity"]
            if source["status"] == "available" and source["observed_at"] is not None:
                break
            time.sleep(0.005)
        else:
            raise AssertionError("synthetic raw quota did not publish")

        with urlopen(dashboard.url + "api/snapshot") as response:
            api_snapshot = json.loads(response.read())
        source = api_snapshot["sources"]["antigravity"]
        hud = _hud_payloads_from_snapshot(api_snapshot)["antigravity"]
        api_percent = source["buckets"][0]["used_percent"]
        hud_percent = hud["buckets"][0]["used_percent"]
        assert api_percent == expected_percent
        assert hud_percent == expected_percent
        assert api_percent is None or type(api_percent) in {int, float}
        assert hud_percent is None or type(hud_percent) in {int, float}
        assert source["buckets"][0]["reset_state"] == ("valid" if reset == "future" else "absent")
    finally:
        dashboard.close()


def test_rejected_nonfinite_agy_reset_fails_closed_without_ide_fallback(tmp_path, monkeypatch):
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    calls = []
    ide_calls = []

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(
            status="quota_unsupported",
            usage_attempted=True,
            buckets=(),
            observed_at=None,
        )

    def ide_reader(_cancel):
        ide_calls.append("ide")
        return SimpleNamespace(
            status="quota_unavailable",
            buckets=(),
            observed_at=None,
            identity=None,
            coverage_partial=False,
        )

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": cli_reader, "antigravity": ide_reader},
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    dashboard.start(open_browser=False)
    try:
        dashboard.service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not calls:
            time.sleep(0.005)
        assert calls == ["cli"]
        assert ide_calls == []
        with urlopen(dashboard.url + "api/snapshot") as response:
            api_snapshot = json.loads(response.read())
        source = api_snapshot["sources"]["antigravity"]
        hud = _hud_payloads_from_snapshot(api_snapshot)["antigravity"]
        assert source["status"] == "quota_unsupported"
        assert source["buckets"] == []
        assert source["quotas"] == []
        assert hud["buckets"] == []
    finally:
        dashboard.close()


def test_agy_cli_zero_requires_fresh_absent_reset_and_nonzero_requires_valid_reset(monkeypatch):
    import neuralmeter.web as web

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    buckets = [
        SimpleNamespace(
            bucket_id="zero-absent",
            model="synthetic-model",
            window="5h",
            used_percent=0,
            reset_at=None,
            reset_state="absent",
        ),
        SimpleNamespace(
            bucket_id="zero-invalid",
            model="synthetic-model",
            window="weekly",
            used_percent=0,
            reset_at=None,
            reset_state="invalid",
        ),
        SimpleNamespace(
            bucket_id="zero-expired",
            model="synthetic-model",
            window="5h",
            used_percent=0,
            reset_at=now - timedelta(seconds=1),
            reset_state="valid",
        ),
        SimpleNamespace(
            bucket_id="nonzero-absent",
            model="synthetic-model",
            window="weekly",
            used_percent=33,
            reset_at=None,
            reset_state="absent",
        ),
    ]

    dto = web._antigravity_dto(
        SimpleNamespace(
            status="available",
            buckets=buckets,
            observed_at=now,
            identity=None,
            coverage_partial=False,
        )
    )

    assert [item["used_percent"] for item in dto["buckets"]] == [0, None, None, None]
    assert [item["reset_state"] for item in dto["buckets"]] == [
        "absent",
        "invalid",
        "expired",
        "absent",
    ]


@pytest.mark.parametrize(
    ("reset_state", "observed_at", "reset_at", "expected"),
    [
        ("absent", datetime(2026, 12, 5, 12, tzinfo=UTC), None, 0),
        ("absent", datetime(2026, 12, 5, 11, 57, 59, tzinfo=UTC), None, None),
        ("absent", datetime(2026, 12, 5, 12, 0, 1, tzinfo=UTC), None, None),
        ("invalid", datetime(2026, 12, 5, 12, tzinfo=UTC), None, None),
        (
            "absent",
            datetime(2026, 12, 5, 12, tzinfo=UTC),
            datetime(2026, 12, 5, 11, 59, 59, tzinfo=UTC),
            None,
        ),
    ],
)
def test_zero_without_reset_requires_fresh_observation_and_absent_reset(
    reset_state, observed_at, reset_at, expected
):
    import neuralmeter.web as web

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    result = web._quota_window(
        0,
        reset_at,
        now,
        reset_state=reset_state,
        observed_at=observed_at,
    )

    assert result["percent"] == expected
    if reset_at is not None:
        assert result["expired"] is True


@pytest.mark.parametrize(
    ("seconds_until_reset", "expired"),
    [(1, False), (0, True), (-1, True)],
)
def test_expired_quota_window_does_not_expire_other_window(
    tmp_path, monkeypatch, seconds_until_reset, expired
):
    import neuralmeter.web as web

    wall_now = [datetime(2026, 12, 3, 12, tzinfo=UTC)]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = wall_now[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path, monotonic=lambda: 50.0)
    try:
        source_name = "antigravity"
        expired_reset = (wall_now[0] + timedelta(seconds=seconds_until_reset)).isoformat()
        valid_reset = (wall_now[0] + timedelta(hours=1)).isoformat()
        sentinel = 9876543210123
        source = service.snapshot["sources"][source_name]
        source.update(
            {
                "status": "available",
                "status_label": "Dados disponíveis",
                "consent": True,
                "installed": True,
                "auth_status": "authenticated",
                "quotas": [
                    {"label": "5 horas", "percent": 77, "reset_at": expired_reset},
                    {"label": "7 dias", "percent": 33, "reset_at": valid_reset},
                ],
                "buckets": [
                    {
                        "bucket_id": "expired",
                        "model": "gemini-2.5-pro",
                        "window": "day",
                        "used_percent": 77,
                        "reset_at": expired_reset,
                    },
                    {
                        "bucket_id": "valid",
                        "model": "gemini-2.5-pro",
                        "window": "week",
                        "used_percent": 33,
                        "reset_at": valid_reset,
                    },
                ],
                "models": [{"model": "gemini-2.5-pro", "input_tokens": sentinel}],
                "periods": {"today": {"models": [{"output_tokens": sentinel}]}},
                "totals": dict.fromkeys(web._SOURCE_TOTAL_FIELDS, sentinel),
                "coverage_partial": True,
                "observed_at": wall_now[0].isoformat(),
                "identity_known": True,
            }
        )
        service.settings[web.CONSENT_KEYS[source_name]] = True
        service.snapshot_observed_mono[source_name] = 50.0

        result = service.get_snapshot()["sources"][source_name]
        assert result["status"] == "available"
        assert result["auth_status"] == "authenticated"
        assert result["consent"] is True and result["installed"] is True
        assert result["quotas"][0]["percent"] == (None if expired else 77)
        assert result["quotas"][1]["percent"] == 33
        assert result["buckets"][0]["used_percent"] == (None if expired else 77)
        assert result["buckets"][1]["used_percent"] == 33
        if expired:
            assert result["quotas"][0]["reset_at"] is None
            assert result["quotas"][0]["expired"] is True
            assert result["buckets"][0]["reset_at"] is None
        assert result["models"][0]["input_tokens"] == sentinel
        assert result["periods"]["today"]["models"][0]["output_tokens"] == sentinel
        assert result["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS, sentinel)
        assert result["coverage_partial"] is True
        assert result["observed_at"] == wall_now[0].isoformat()
        assert result["identity_known"] is True
    finally:
        service.close()


def test_ttl_fences_callback_started_before_expiration(tmp_path, monkeypatch):
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    clock = [1000.0]
    wall_now = [datetime(2026, 12, 3, 12, tzinfo=UTC)]
    started = threading.Event()
    release = threading.Event()
    reads = []

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = wall_now[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    observed_at = wall_now[0]
    window = SimpleNamespace(percent=77, reset_at=observed_at + timedelta(hours=1))
    value = SimpleNamespace(
        status="available",
        auth_status="authenticated",
        five_hour=window,
        seven_day=window,
        observed_at=observed_at,
        identity=None,
        retry_after=None,
    )

    def reader(_cancel):
        reads.append("read")
        started.set()
        assert release.wait(timeout=3)
        return value

    _install_synthetic_readers(monkeypatch, web, {"claude": reader})
    service = web._SourceService(tmp_path, monotonic=lambda: clock[0])
    try:
        service.set_consent("claude", True, persist=False)
        assert started.wait(timeout=2)
        generation = service.workers["claude"].current_generation()
        source = service.snapshot["sources"]["claude"]
        source.update(web._claude_dto(value))
        service.snapshot_observed_mono["claude"] = clock[0] - web.SOURCE_SNAPSHOT_TTL_SECONDS + 5
        assert service.get_snapshot()["sources"]["claude"]["quotas"][0]["percent"] == 77

        clock[0] += 6
        expired = service.get_snapshot()
        assert expired["sources"]["claude"]["status"] == "unknown"
        assert expired["sources"]["claude"]["quotas"] == []
        wall_now[0] = observed_at + timedelta(days=1)
        assert wall_now[0].date() != observed_at.date()
        release.set()
        _wait_for_worker_idle(service.workers["claude"])

        after_callback = service.get_snapshot()
        assert after_callback["sources"]["claude"]["status"] == "unknown"
        assert after_callback["sources"]["claude"]["quotas"] == []
        hud = _hud_payloads_from_snapshot(after_callback)["claude"]
        assert hud["five_hour"]["percent"] is None
        assert hud["seven_day"]["percent"] is None
        assert reads == ["read"]
        assert service.workers["claude"].current_generation() == generation
    finally:
        release.set()
        service.close()


def test_consent_disconnect_snapshot_is_atomic_for_api_and_hud(tmp_path, monkeypatch):
    import neuralmeter.web as web
    from neuralmeter.ui.app import _hud_payloads_from_snapshot

    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path)
    reader_waiting = threading.Event()
    allow_reader = threading.Event()
    source_name = "claude"
    try:
        service.settings[web.CONSENT_KEYS[source_name]] = True
        source = service.snapshot["sources"][source_name]
        source.update(
            {
                "status": "available",
                "quotas": [
                    {"label": "5 horas", "percent": 77, "reset_at": None},
                    {"label": "7 dias", "percent": 55, "reset_at": None},
                ],
            }
        )
        original_lock = service.settings_lock

        class GatedSettingsLock:
            def __enter__(self):
                if threading.current_thread().name == "snapshot-race-reader":
                    reader_waiting.set()
                    assert allow_reader.wait(timeout=3)
                original_lock.acquire()
                return self

            def __exit__(self, *_args):
                original_lock.release()

        service.settings_lock = GatedSettingsLock()
        results = {}

        def capture_snapshot():
            results["snapshot"] = service.get_snapshot()

        reader_thread = threading.Thread(target=capture_snapshot, name="snapshot-race-reader")
        reader_thread.start()
        assert reader_waiting.wait(timeout=2)
        service.set_consent(source_name, False)
        allow_reader.set()
        reader_thread.join(timeout=2)
        assert not reader_thread.is_alive()

        api_source = results["snapshot"]["sources"][source_name]
        assert api_source["consent"] is False
        assert api_source["quotas"] == []
        hud = _hud_payloads_from_snapshot(results["snapshot"])[source_name]
        assert hud["five_hour"]["percent"] is None
        assert hud["seven_day"]["percent"] is None
    finally:
        allow_reader.set()
        service.close()


def test_expired_reset_fences_late_callback(tmp_path, monkeypatch):
    import neuralmeter.web as web

    wall_now = [datetime(2026, 12, 3, 12, tzinfo=UTC)]
    monotonic = [50.0]
    started = threading.Event()
    release = threading.Event()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = wall_now[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    reset_at = wall_now[0] + timedelta(seconds=1)
    window = SimpleNamespace(percent=77, reset_at=wall_now[0] + timedelta(hours=1))
    value = SimpleNamespace(
        status="available",
        auth_status="authenticated",
        five_hour=window,
        seven_day=window,
        observed_at=wall_now[0],
        identity=None,
        retry_after=None,
    )

    def reader(_cancel):
        started.set()
        assert release.wait(timeout=3)
        return value

    _install_synthetic_readers(monkeypatch, web, {"claude": reader})
    service = web._SourceService(tmp_path, monotonic=lambda: monotonic[0])
    try:
        service.set_consent("claude", True, persist=False)
        assert started.wait(timeout=2)
        source = service.snapshot["sources"]["claude"]
        source.update(
            {
                "status": "available",
                "auth_status": "authenticated",
                "quotas": [
                    {"label": "5 horas", "percent": 77, "reset_at": reset_at.isoformat()},
                    {
                        "label": "7 dias",
                        "percent": 55,
                        "reset_at": (reset_at + timedelta(days=7)).isoformat(),
                    },
                ],
            }
        )
        service.snapshot_observed_mono["claude"] = monotonic[0]
        wall_now[0] = reset_at
        expired = service.get_snapshot()["sources"]["claude"]
        assert expired["status"] == "available"
        assert expired["quotas"][0]["percent"] is None
        assert expired["quotas"][1]["percent"] == 55
        assert expired["quotas"][1]["reset_at"] == (reset_at + timedelta(days=7)).isoformat()

        release.set()
        _wait_for_worker_idle(service.workers["claude"])
        after_callback = service.get_snapshot()["sources"]["claude"]
        assert after_callback["status"] == "available"
        assert after_callback["quotas"][0]["percent"] is None
        assert after_callback["quotas"][1]["percent"] == 55
    finally:
        release.set()
        service.close()


def test_callback_publication_revalidates_expired_quota_without_dropping_other_window(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    wall_now = [datetime(2026, 12, 3, 12, tzinfo=UTC)]
    dto_built = threading.Event()
    allow_publish = threading.Event()

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = wall_now[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    monkeypatch.setattr(web, "datetime", FixedDateTime)
    five_hour_reset = wall_now[0] + timedelta(seconds=1)
    seven_day_reset = wall_now[0] + timedelta(days=7)
    value = SimpleNamespace(
        status="available",
        auth_status="authenticated",
        five_hour=SimpleNamespace(percent=77, reset_at=five_hour_reset),
        seven_day=SimpleNamespace(percent=55, reset_at=seven_day_reset),
        observed_at=wall_now[0],
        identity=None,
        retry_after=None,
    )

    def reader(_cancel):
        return value

    _install_synthetic_readers(monkeypatch, web, {"claude": reader})
    original_dto = web._claude_dto

    def gated_dto(result):
        dto = original_dto(result)
        dto_built.set()
        assert allow_publish.wait(timeout=3)
        return dto

    monkeypatch.setattr(web, "_claude_dto", gated_dto)
    service = web._SourceService(tmp_path, monotonic=lambda: 50.0)
    try:
        service.set_consent("claude", True, persist=False)
        assert dto_built.wait(timeout=2)
        wall_now[0] = five_hour_reset
        allow_publish.set()
        _wait_for_worker_idle(service.workers["claude"])

        source = service.get_snapshot()["sources"]["claude"]
        assert source["status"] == "available"
        assert source["quotas"][0]["percent"] is None
        assert source["quotas"][0]["reset_at"] is None
        assert source["quotas"][0]["expired"] is True
        assert source["quotas"][1]["percent"] == 55
        assert source["quotas"][1]["reset_at"] == seven_day_reset.isoformat()
        assert service.snapshot_epochs["claude"] == 1
    finally:
        allow_publish.set()
        service.close()


def test_provider_exception_clears_previously_published_quota(tmp_path, monkeypatch):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.02)

    reads = [0]
    error_seen = threading.Event()

    def reader(_cancel):
        reads[0] += 1
        if reads[0] > 1:
            error_seen.set()
            raise RuntimeError("synthetic private exception")
        window = SimpleNamespace(percent=44, reset_at=datetime.now(UTC) + timedelta(hours=1))
        return SimpleNamespace(
            status="available",
            five_hour=window,
            seven_day=window,
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            identity=None,
            retry_after=None,
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": reader,
                "codex": lambda _cancel: None,
                "antigravity_cli": lambda _cancel: {},
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(dict))
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    try:
        dashboard.service.set_consent("claude", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            quota = dashboard.service.get_snapshot()["sources"]["claude"]["quotas"]
            if quota:
                break
            time.sleep(0.01)
        assert [item["percent"] for item in quota] == [44, 44]
        assert error_seen.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = dashboard.service.get_snapshot()["sources"]["claude"]
            if current["status"] == "request_failed":
                break
            time.sleep(0.01)
        assert current["status"] == "request_failed"
        assert current["quotas"] == []
        assert "synthetic private exception" not in json.dumps(current)
    finally:
        dashboard.close()


def test_unavailable_fetch_clears_nested_antigravity_usage_payload(tmp_path, monkeypatch):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.02)
    calls = []
    complete = threading.Event()
    sentinel = 765432109876

    def reader(_cancel):
        calls.append("read")
        if len(calls) == 1:
            return {
                "status": "partial",
                "coverage_partial": True,
                "models": [
                    {
                        "model": "gemini-2.5-pro",
                        "input_tokens": sentinel,
                        "output_tokens": sentinel,
                        "cache_read_tokens": sentinel,
                        "cache_write_tokens": sentinel,
                    }
                ],
                "periods": {
                    "today": {"models": [{"model": "gemini-2.5-pro", "input_tokens": sentinel}]},
                    "last_7_days": {
                        "models": [{"model": "gemini-2.5-pro", "input_tokens": sentinel}]
                    },
                },
            }
        complete.set()
        return {"status": "no_local_data", "models": [], "periods": {}}

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: None,
                "codex": lambda _cancel: None,
                "antigravity_cli": reader,
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_cli", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = service.get_snapshot()["sources"]["antigravity_cli"]
            if current["models"]:
                break
            time.sleep(0.005)
        assert current["models"] and current["periods"]["today"]["models"]
        assert complete.wait(2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = service.get_snapshot()["sources"]["antigravity_cli"]
            if current["status"] == "no_local_data":
                break
            time.sleep(0.005)
        assert current["status"] == "no_local_data"
        assert current["models"] == [] and current["periods"] == {}
        assert current["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        assert current["coverage_partial"] is False
        assert current["observed_at"] is None
        assert str(sentinel) not in json.dumps(current)
    finally:
        service.close()


def test_mutation_requires_same_origin_session_and_csrf(tmp_path, monkeypatch):
    import neuralmeter.web as web

    reads = []
    result = {
        "status": "available",
        "models": [
            {
                "model": "GEMINI-2.5-FLASH",
                "input_tokens": 0,
                "output_tokens": 9,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "calculated_input_tokens": 0,
                "calculated_output_tokens": 0,
                "coverage_partial": False,
            }
        ],
        "periods": {},
        "coverage_partial": False,
    }
    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _cancel: reads.append("claude"),
                "codex": lambda _cancel: reads.append("codex"),
                "antigravity_cli": lambda _cancel: (reads.append("agy"), result)[1],
                "claude_history": lambda _cancel: None,
                "codex_history": lambda _cancel: None,
                "antigravity": lambda _cancel: None,
            }
        ),
    )
    dashboard = LocalDashboard(port=0, data_dir=tmp_path)
    dashboard.start(open_browser=False)
    try:
        with urlopen(dashboard.url + "api/bootstrap") as response:
            bootstrap = json.loads(response.read())
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        assert reads == []

        def post(payload, *, csrf="", origin=None):
            headers = {
                "Content-Type": "application/json",
                "Cookie": cookie,
                "X-NeuralMeter-CSRF": csrf,
                "Sec-Fetch-Site": "same-origin",
            }
            if origin is not None:
                headers["Origin"] = origin
            request = Request(
                dashboard.url + "api/consent",
                data=json.dumps(payload).encode(),
                headers=headers,
                method="POST",
            )
            return urlopen(request)

        with pytest.raises(HTTPError) as denied:
            post({"source": "antigravity_cli", "enabled": True})
        assert denied.value.code == 403
        assert reads == []

        with pytest.raises(HTTPError) as foreign:
            post(
                {"source": "antigravity_cli", "enabled": True},
                csrf=bootstrap["csrf"],
                origin="http://evil.invalid",
            )
        assert foreign.value.code == 403
        assert reads == []

        with post(
            {"source": "antigravity_cli", "enabled": True},
            csrf=bootstrap["csrf"],
            origin=dashboard.url.rstrip("/"),
        ) as response:
            assert response.status == 200
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            current = dashboard.service.get_snapshot()["sources"]["antigravity_cli"]
            if current.get("models"):
                break
            time.sleep(0.01)
        assert reads == ["agy"]
        snapshot = dashboard.service.get_snapshot()["sources"]["antigravity_cli"]
        assert snapshot["models"][0]["model"] == "gemini-2.5-flash"
        assert snapshot["models"][0]["input_tokens"] == 0
        assert snapshot["models"][0]["output_tokens"] == 9
        assert "private" not in json.dumps(snapshot).casefold()

        with post(
            {"source": "antigravity_cli", "enabled": False},
            csrf=bootstrap["csrf"],
            origin=dashboard.url.rstrip("/"),
        ) as response:
            assert response.status == 200
        cleared = dashboard.service.get_snapshot()["sources"]["antigravity_cli"]
        assert cleared["consent"] is False
        assert cleared["status"] == "not_connected"
        assert cleared["models"] == [] and cleared["periods"] == {}
        assert cleared["totals"] == dict.fromkeys(web._SOURCE_TOTAL_FIELDS)
        assert cleared["quotas"] == [] and cleared["observed_at"] is None
        persisted = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert persisted["antigravity_cli_usage_enabled"] is False
    finally:
        dashboard.close()


def test_agy_cli_failure_blocks_automatic_fallback_until_explicit_quota_retry(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.03)
    calls = []
    history_calls = []

    def cli_reader(_cancel):
        calls.append("cli")
        return SimpleNamespace(status="request_failed", usage_attempted=True)

    def ide_reader(_cancel):
        calls.append("ide")
        return SimpleNamespace(status="available", buckets=[], observed_at=datetime.now(UTC))

    def history_reader(_cancel):
        history_calls.append("history")
        return {"status": "no_local_data", "models": [], "periods": {}}

    _install_synthetic_readers(
        monkeypatch,
        web,
        {
            "antigravity_cli_quota": cli_reader,
            "antigravity": ide_reader,
            "antigravity_cli": history_reader,
        },
    )
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not calls:
            time.sleep(0.005)
        assert calls == ["cli"]
        time.sleep(0.12)
        assert calls == ["cli"]
        assert service._agy_cli_quota_failure_blocked is True

        with service.snapshot_lock:
            service.snapshot["sources"]["antigravity"]["status"] = "available"
            service.snapshot_observed_mono["antigravity"] = (
                service.monotonic() - web.SOURCE_SNAPSHOT_TTL_SECONDS - 1
            )
        assert service.get_snapshot()["sources"]["antigravity"]["status"] == "unknown"
        assert service._agy_cli_quota_failure_blocked is True

        worker = service.workers["antigravity"]
        generation = worker.current_generation()
        service.identity_initialized["antigravity"] = True
        service.identity_baselines["antigravity"] = "old-identity"
        service._observe_identity("antigravity", "new-identity", generation)
        assert service._agy_cli_quota_failure_blocked is True

        service.set_consent("antigravity_cli", True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not history_calls:
            time.sleep(0.005)
        assert history_calls == ["history"]
        assert calls == ["cli"]
        assert service._agy_cli_quota_failure_blocked is True

        _wait_for_worker_idle(worker)
        with worker.condition:
            while time.monotonic() < worker.next_read_at:
                time.sleep(0.001)
            assert service.request_refresh("antigravity") == "queued"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and calls.count("cli") < 2:
            time.sleep(0.005)
        assert calls == ["cli", "cli"]
        time.sleep(0.08)
        assert calls == ["cli", "cli"]
        assert service._agy_cli_quota_failure_blocked is True
    finally:
        service.close()


def test_pending_antigravity_refresh_rejects_second_scope_without_overwrite(tmp_path, monkeypatch):
    import neuralmeter.web as web

    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        service.settings["antigravity_auto_enabled"] = True
        service.settings["antigravity_enabled"] = True
        service.settings["antigravity_cli_usage_enabled"] = True
        with worker.condition:
            worker.enabled = True
            worker.refresh_requested = True
            worker.explicit_refresh_requested = False
            worker.refresh_scope = None
            assert service.request_refresh_many(("antigravity_cli",)) == {
                "antigravity_cli": "queued"
            }
            assert worker.refresh_scope == "history"
            assert service.request_refresh_many(("antigravity",)) == {"antigravity": "in_progress"}
            assert worker.refresh_scope == "history"

            worker.refresh_requested = False
            worker.refresh_request_pending = False
            worker.explicit_refresh_requested = False
            worker.refresh_scope = None
            assert service.request_refresh_many(("antigravity", "antigravity_cli")) == {
                "antigravity": "queued",
                "antigravity_cli": "queued",
            }
            assert worker.refresh_scope == "both"
    finally:
        service.close()


@pytest.mark.parametrize(
    ("queued_source", "enabled_source", "expected_scope"),
    [
        ("antigravity", "antigravity_cli", "both"),
        ("antigravity_cli", "antigravity_auto", "both"),
    ],
)
def test_antigravity_pending_scope_survives_independent_consent_reconfigure(
    tmp_path, monkeypatch, queued_source, enabled_source, expected_scope
):
    import neuralmeter.web as web

    calls = []
    quota_read = threading.Event()
    history_read = threading.Event()

    def quota_reader(_cancel):
        calls.append("quota")
        quota_read.set()
        return SimpleNamespace(
            status="available",
            buckets=(),
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            usage_attempted=True,
            retry_after=None,
        )

    def history_reader(_cancel):
        calls.append("history")
        history_read.set()
        return {"status": "no_local_data", "models": [], "periods": {}, "totals": {}}

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": quota_reader, "antigravity_cli": history_reader},
    )
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        initial = {
            "antigravity_auto_enabled": queued_source == "antigravity",
            "antigravity_enabled": queued_source == "antigravity",
            "antigravity_cli_usage_enabled": queued_source == "antigravity_cli",
        }
        if enabled_source == "antigravity_cli":
            initial["antigravity_auto_enabled"] = True
            initial["antigravity_enabled"] = True
        else:
            initial["antigravity_cli_usage_enabled"] = True
        with worker.condition:
            service.update_settings(initial)
            worker.enabled = True
            assert service.request_refresh_many((queued_source,))[queued_source] == "queued"
            assert worker.refresh_request_pending is True
            assert service.set_consent(enabled_source, True) is None
            assert worker.refresh_scope == expected_scope
            assert worker.refresh_request_pending is True
            assert worker.explicit_refresh_requested is True
            assert worker.explicit_quota_refresh_requested is True

        assert quota_read.wait(2)
        assert history_read.wait(2)
        _wait_for_worker_idle(worker)
        assert sorted(calls) == ["history", "quota"]
    finally:
        service.close()


def test_antigravity_history_intent_does_not_gain_explicit_quota_on_auto_reconfigure(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    calls = []
    history_read = threading.Event()

    def quota_reader(_cancel):
        calls.append("quota")
        raise AssertionError("history intent must not invoke quota CLI")

    def history_reader(_cancel):
        calls.append("history")
        history_read.set()
        return {"status": "no_local_data", "models": [], "periods": {}, "totals": {}}

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": quota_reader, "antigravity_cli": history_reader},
    )
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    received = []
    original_reader = worker.reader

    def capture_reader(cancel_event, **kwargs):
        received.append(kwargs)
        return original_reader(cancel_event, **kwargs)

    worker.reader = capture_reader
    try:
        with worker.condition:
            service.update_settings(
                {
                    "antigravity_auto_enabled": True,
                    "antigravity_enabled": True,
                    "antigravity_cli_usage_enabled": True,
                }
            )
            worker.enabled = True
            assert service.request_refresh_many(("antigravity_cli",))["antigravity_cli"] == "queued"
            generation = worker.reconfigure(
                True,
                force=True,
                explicit_refresh=False,
                refresh_scope=None,
                preserve_pending_scopes=frozenset({"quota", "history"}),
            )
            service.generations["antigravity"] = generation
            service.generations["antigravity_cli"] = generation
            assert worker.refresh_scope == "history"
            assert worker.explicit_refresh_requested is True
            assert worker.explicit_quota_refresh_requested is False

        assert history_read.wait(2)
        _wait_for_worker_idle(worker)
        assert calls == ["history"]
        assert received == [
            {
                "explicit_refresh": True,
                "explicit_quota_refresh": False,
                "refresh_scope": "history",
            }
        ]
    finally:
        service.close()


def test_antigravity_consent_reconfigure_preserves_quota_retry_and_poll_floors(
    tmp_path, monkeypatch
):
    import neuralmeter.web as web

    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        with worker.condition:
            service.update_settings(
                {
                    "antigravity_auto_enabled": True,
                    "antigravity_enabled": True,
                    "antigravity_cli_usage_enabled": False,
                }
            )
            worker.enabled = True
            assert service.request_refresh_many(("antigravity",))["antigravity"] == "queued"
            now = service.monotonic()
            worker.rate_limited_until = now + 300
            worker.next_read_at = now + 600
            service.set_consent("antigravity_cli", True)
            assert worker.refresh_scope == "both"
            assert worker.rate_limited_until == now + 300
            assert worker.next_read_at == now + 600
    finally:
        service.close()


@pytest.mark.parametrize(
    ("revoked_source", "expected_scope", "expected_calls"),
    [
        ("antigravity_auto", "history", ["history"]),
        ("antigravity_cli", "quota", ["quota"]),
    ],
)
def test_antigravity_pending_both_refresh_filters_revoked_scope(
    tmp_path, monkeypatch, revoked_source, expected_scope, expected_calls
):
    import neuralmeter.web as web

    calls = []
    read_finished = threading.Event()

    def quota_reader(_cancel):
        calls.append("quota")
        read_finished.set()
        return SimpleNamespace(
            status="available",
            buckets=(),
            observed_at=datetime.now(UTC),
            auth_status="authenticated",
            usage_attempted=True,
            retry_after=None,
        )

    def history_reader(_cancel):
        calls.append("history")
        read_finished.set()
        return {"status": "no_local_data", "models": [], "periods": {}, "totals": {}}

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": quota_reader, "antigravity_cli": history_reader},
    )
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        with worker.condition:
            service.update_settings(
                {
                    "antigravity_auto_enabled": True,
                    "antigravity_enabled": True,
                    "antigravity_cli_usage_enabled": True,
                }
            )
            worker.enabled = True
            assert service.request_refresh_many(("antigravity", "antigravity_cli")) == {
                "antigravity": "queued",
                "antigravity_cli": "queued",
            }
            assert worker.refresh_scope == "both"
            service.set_consent(revoked_source, False)
            assert worker.refresh_scope == expected_scope
            assert worker.refresh_request_pending is True
            assert worker.explicit_quota_refresh_requested is (expected_scope == "quota")

        assert read_finished.wait(2)
        _wait_for_worker_idle(worker)
        assert calls == expected_calls
    finally:
        service.close()


def test_antigravity_identity_change_invalidates_queued_manual_request(tmp_path, monkeypatch):
    import neuralmeter.web as web

    calls = []

    def quota_reader(_cancel):
        calls.append("quota")
        raise AssertionError("identity change invalidates old explicit quota request")

    def ide_reader(_cancel):
        calls.append("ide")
        return SimpleNamespace(status="unknown")

    _install_synthetic_readers(
        monkeypatch,
        web,
        {"antigravity_cli_quota": quota_reader, "antigravity": ide_reader},
    )
    identity = ["a" * 64]
    monkeypatch.setattr(
        web._SourceService,
        "_identity_readers",
        staticmethod(lambda: {"antigravity": lambda: identity[0]}),
    )
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        with worker.condition:
            service.update_settings({"antigravity_auto_enabled": True, "antigravity_enabled": True})
            worker.enabled = True
            assert service._observe_identity("antigravity", identity[0], worker.generation) == 0
            assert service.request_refresh_many(("antigravity",))["antigravity"] == "queued"
            old_cancel = worker.cancel_event
            identity[0] = "b" * 64
            assert service._observe_identity("antigravity", identity[0], worker.generation) is None
            assert old_cancel.is_set()
            assert worker.refresh_request_pending is False
            assert worker.explicit_refresh_requested is False
            assert worker.explicit_quota_refresh_requested is False
            assert worker.refresh_scope is None

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not calls:
            time.sleep(0.005)
        assert calls and "quota" not in calls
    finally:
        service.close()


def test_antigravity_worker_shutdown_clears_pending_request(tmp_path, monkeypatch):
    import neuralmeter.web as web

    _install_synthetic_readers(monkeypatch, web, {})
    service = web._SourceService(tmp_path)
    worker = service.workers["antigravity"]
    try:
        with worker.condition:
            service.update_settings({"antigravity_auto_enabled": True, "antigravity_enabled": True})
            worker.enabled = True
            assert service.request_refresh_many(("antigravity",))["antigravity"] == "queued"
            worker.close()
            assert worker.refresh_requested is False
            assert worker.refresh_request_pending is False
            assert worker.explicit_refresh_requested is False
            assert worker.explicit_quota_refresh_requested is False
            assert worker.refresh_scope is None
    finally:
        service.close()
