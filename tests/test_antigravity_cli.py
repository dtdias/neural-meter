import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from neuralmeter.antigravity_cli import (
    _MAX_VERSION_OUTPUT,
    AntigravityCliDiscovery,
    _UsageProcessResult,
    _version,
    agy_usage_supported,
    discover_antigravity_cli,
    parse_agy_usage,
    read_antigravity_cli_quota,
)

_REAL_POPEN = subprocess.Popen


class _FdStream:
    def __init__(self, fd):
        self.fd = fd

    def fileno(self):
        return self.fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


class _PipeProcess:
    def __init__(self, payload=b"agy 1.5.9\n", *, timeout=False, exited=True):
        read_fd, write_fd = os.pipe()
        if payload:
            os.write(write_fd, payload)
        os.close(write_fd)
        self.stdout = _FdStream(read_fd)
        self.returncode = 0 if exited else None
        self.timeout = timeout
        self.wait_calls = 0
        self.terminate_calls = 0
        self.kill_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.timeout and self.wait_calls == 1:
            raise subprocess.TimeoutExpired("agy --version", timeout)
        self.returncode = self.returncode if self.returncode is not None else 0
        return self.returncode

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        self.returncode = 1

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9


def _patch_process(monkeypatch, proc, calls=None):
    def popen(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        return proc

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", popen)


def test_discovers_absolute_path_and_runs_version_with_safe_arguments(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AGY_PRIVATE_SENTINEL", "must-not-be-inherited")
    process, calls = _PipeProcess(), []
    _patch_process(monkeypatch, process, calls)

    result = discover_antigravity_cli()

    assert result.executable == executable.resolve()
    assert result.version == "1.5.9"
    argv, kwargs = calls[0]
    assert argv == [str(executable.resolve()), "--version"]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == Path.home()
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert "AGY_PRIVATE_SENTINEL" not in kwargs["env"]
    assert "private" not in repr(result)


def test_ignores_relative_path_poison_and_shell_shims(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    (tmp_path / "agy.cmd").touch()
    monkeypatch.setenv("PATH", f".{os.pathsep}{tmp_path}")
    _patch_process(monkeypatch, _PipeProcess(b"1.5.9"))
    result = discover_antigravity_cli()
    assert result.executable == executable.resolve()


def test_unknown_version_output_stays_unknown(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setenv("PATH", str(tmp_path))
    _patch_process(monkeypatch, _PipeProcess(b"account-private 1.5.9"))
    assert discover_antigravity_cli().version is None


def test_missing_cli_does_not_spawn(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "isolated-local"))
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected spawn")),
    )
    assert discover_antigravity_cli().executable is None


def test_relative_localappdata_is_not_resolved_against_cwd(monkeypatch, tmp_path):
    local_candidate = tmp_path / "agy" / "bin" / "agy.exe"
    local_candidate.parent.mkdir(parents=True)
    local_candidate.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", ".")
    monkeypatch.setenv("PATH", ".")
    assert discover_antigravity_cli().executable is None


def test_discovers_official_localappdata_root_without_path(monkeypatch, tmp_path):
    executable = tmp_path / "local" / "agy" / "bin" / "agy.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("PATH", ".")
    _patch_process(monkeypatch, _PipeProcess(b"1.5.9"))
    result = discover_antigravity_cli()
    assert result.executable == executable.resolve()
    assert result.version == "1.5.9"


def test_stdout_reads_stop_at_oversize_limit_and_reject_version(monkeypatch):
    process = _PipeProcess(b"x" * (_MAX_VERSION_OUTPUT + 1), exited=False)
    read_sizes = []
    real_read = os.read

    def bounded_read(fd, size):
        read_sizes.append(size)
        return real_read(fd, size)

    monkeypatch.setattr("neuralmeter.antigravity_cli.os.read", bounded_read)
    _patch_process(monkeypatch, process)
    assert _version(Path("C:/trusted/agy.exe")) is None
    assert read_sizes == [_MAX_VERSION_OUTPUT + 1]
    assert process.terminate_calls == 1
    assert process.kill_calls == 0


def test_timeout_cleans_up_only_owned_probe_child_and_joins_reader(monkeypatch):
    process = _PipeProcess(b"", timeout=True, exited=False)
    _patch_process(monkeypatch, process)
    assert _version(Path("C:/trusted/agy.exe")) is None
    assert process.terminate_calls == 1
    assert process.kill_calls == 0


def test_inherited_pipe_writer_does_not_extend_probe_deadline(monkeypatch, tmp_path):
    pid_file = tmp_path / "fixture-writer.pid"
    helper = (
        "import subprocess,sys; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'], "
        "stdin=subprocess.DEVNULL,stdout=sys.stdout,stderr=subprocess.DEVNULL); "
        f"open({str(pid_file)!r},'w').write(str(p.pid)); "
        "sys.stdout.write('agy 1.5.9\\n'); sys.stdout.flush()"
    )

    def launch_owned_fixture(argv, **kwargs):
        assert argv[-1] == "--version"
        return _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            shell=False,
            bufsize=0,
            creationflags=kwargs.get("creationflags", 0),
        )

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", launch_owned_fixture)
    started = time.monotonic()
    try:
        assert _version(Path("C:/trusted/agy.exe")) is None
        assert time.monotonic() - started < 2.0
        helper_pid = int(pid_file.read_text(encoding="ascii"))
        import psutil

        assert psutil.pid_exists(helper_pid), "probe must not kill inherited writer/descendant"
    finally:
        if pid_file.exists():
            import psutil

            helper_pid = int(pid_file.read_text(encoding="ascii"))
            if psutil.pid_exists(helper_pid):
                owned_test_helper = psutil.Process(helper_pid)
                owned_test_helper.terminate()
                owned_test_helper.wait(timeout=2)


def test_agy_usage_parser_accepts_only_observed_schema_and_retains_reset_provenance():
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "UsAgE",
            "data": {
                "groups": [
                    {
                        "name": "Pro quota",
                        "buckets": [
                            {
                                "id": "model-a",
                                "name": "Model A",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                                "reset_time": None,
                            },
                            {
                                "id": "model-b",
                                "name": "Model B",
                                "window": "day",
                                "remaining_fraction": True,
                                "reset_time": "invalid",
                            },
                            {
                                "id": "model-c",
                                "name": "Model C",
                                "window": "weekly",
                                "remaining_fraction": 0.67,
                            },
                        ],
                    }
                ]
            },
            "email": "private@example.invalid",
        },
        "message": "private transcript sentinel",
    }

    parsed = parse_agy_usage(payload)

    assert parsed is not None
    buckets, partial = parsed
    assert not partial
    assert [(bucket.bucket_id, bucket.window) for bucket in buckets] == [
        ("model-a", "5h"),
        ("model-b", "unknown"),
        ("model-c", "weekly"),
    ]
    assert buckets[0].used_percent == 0
    assert buckets[1].used_percent is None
    assert buckets[2].used_percent == pytest.approx(33)
    assert buckets[0].reset_state == "absent"
    assert buckets[1].reset_state == "invalid"
    assert buckets[2].reset_state == "absent"
    assert "private" not in repr(buckets)
    assert parse_agy_usage({"status": "success", "command": {"name": "version"}}) is None
    assert parse_agy_usage({"status": "error", "command": {"name": "usage"}}) is None
    assert parse_agy_usage({"status": "ERROR", "command": {"name": "usage"}}) is None
    assert parse_agy_usage({"status": " success", "command": {"name": "usage"}}) is None
    assert agy_usage_supported("1.5.25")
    assert not agy_usage_supported("1.5.9")


def test_agy_usage_runs_exact_argv_and_discards_raw_output(monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    payload = {
        "status": "success",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Pro quota",
                        "buckets": [
                            {
                                "id": "model-a",
                                "name": "Model A",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                                "reset_time": None,
                            }
                        ],
                    }
                ],
                "private": "private stdout sentinel",
            },
        },
    }
    stdout = json.dumps(payload).encode("utf-8")
    stderr = b"private stderr sentinel"
    helper = (
        "import os; "
        f"os.write(1, bytes.fromhex({stdout.hex()!r})); "
        f"os.write(2, bytes.fromhex({stderr.hex()!r}))"
    )
    calls = []

    def launch(argv, **kwargs):
        calls.append((argv, kwargs))
        return _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            shell=False,
            bufsize=kwargs["bufsize"],
            creationflags=kwargs["creationflags"],
        )

    monkeypatch.setenv("AGY_PRIVATE_SENTINEL", "must-not-be-inherited")
    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", launch)

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert result.status == "available"
    assert result.buckets[0].used_percent == 0
    assert result.buckets[0].reset_state == "absent"
    assert calls[0][0] == [str(executable.resolve()), "usage", "--json"]
    kwargs = calls[0][1]
    assert kwargs["shell"] is False
    assert kwargs["cwd"] == Path.home()
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    assert "AGY_PRIVATE_SENTINEL" not in kwargs["env"]
    assert "private" not in repr(result)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_agy_usage_rejects_nonfinite_reset_constants_from_raw_json(monkeypatch, tmp_path, constant):
    executable = tmp_path / "agy.exe"
    executable.touch()
    raw_json = (
        b'{"status":"success","command":{"name":"usage","data":{"groups":[{"name":"quota",'
        b'"buckets":[{"id":"bad-reset","name":"Bad reset","window":"5h",'
        b'"remaining_fraction":1,"reset_time":' + constant.encode("ascii") + b"}]}]}}}"
    )
    helper = f"import os; os.write(1, bytes.fromhex({raw_json.hex()!r}))"
    calls = []

    def launch(argv, **kwargs):
        calls.append((argv, kwargs))
        return _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            shell=False,
            bufsize=kwargs["bufsize"],
            creationflags=kwargs["creationflags"],
        )

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", launch)
    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert calls[0][0] == [str(executable.resolve()), "usage", "--json"]
    assert result.status == "quota_unsupported"
    assert result.buckets == ()
    assert result.observed_at is None


@pytest.mark.parametrize(
    ("literal", "reset", "expected_percent", "expected_reset_state"),
    [
        ("1", "absent", 0.0, "absent"),
        ("1", "null", 0.0, "absent"),
        ("0", "null", 100.0, "absent"),
        ("0.99999999999999999", "absent", None, "absent"),
        ("0.99999999999999999", "null", None, "absent"),
        ("0.99999999999999999", "future", None, "valid"),
        ("1.00000000000000001", "absent", None, "absent"),
        ("1e-400", "absent", None, "absent"),
        ("-1e-400", "absent", None, "absent"),
    ],
)
def test_agy_usage_reader_validates_exact_raw_json_fraction(
    monkeypatch, tmp_path, literal, reset, expected_percent, expected_reset_state
):
    executable = tmp_path / "agy.exe"
    executable.touch()
    reset_field = {
        "absent": b"",
        "null": b',"reset_time":null',
        "future": b',"reset_time":"2099-01-01T00:00:00Z"',
    }[reset]
    raw_json = (
        b'{"status":"success","command":{"name":"usage","data":{"groups":[{'
        b'"name":"quota","buckets":[{"id":"exact","name":"Exact",'
        b'"window":"5h","remaining_fraction":' + literal.encode("ascii") + reset_field + b"}]}]}}}"
    )
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli._run_usage_process",
        lambda *_args, **_kwargs: _UsageProcessResult("complete", raw_json, b"", 0, True),
    )

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert result.status == "available"
    assert result.usage_attempted is True
    assert result.buckets[0].used_percent == expected_percent
    assert result.buckets[0].reset_state == expected_reset_state
    assert isinstance(result.buckets[0].used_percent, float | type(None))


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_agy_usage_rejects_nonfinite_raw_json_fraction(monkeypatch, tmp_path, literal):
    executable = tmp_path / "agy.exe"
    executable.touch()
    raw_json = (
        b'{"status":"success","command":{"name":"usage","data":{"groups":[{'
        b'"name":"quota","buckets":[{"id":"bad","name":"Bad",'
        b'"window":"5h","remaining_fraction":' + literal.encode("ascii") + b"}]}]}}}"
    )
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli._run_usage_process",
        lambda *_args, **_kwargs: _UsageProcessResult("complete", raw_json, b"", 0, True),
    )

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert result.status == "quota_unsupported"
    assert result.usage_attempted is True
    assert result.buckets == ()


@pytest.mark.parametrize("remaining", [0.99999, math.nextafter(1.0, 0.0)])
@pytest.mark.parametrize("reset_kind", ["absent", "null", "future"])
def test_agy_usage_reader_preserves_near_zero_precision(
    monkeypatch, tmp_path, remaining, reset_kind
):
    from datetime import UTC, datetime, timedelta

    executable = tmp_path / "agy.exe"
    executable.touch()
    bucket = {
        "id": "precision",
        "name": "Precision",
        "window": "5h",
        "remaining_fraction": remaining,
    }
    if reset_kind == "null":
        bucket["reset_time"] = None
    elif reset_kind == "future":
        bucket["reset_time"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    raw_json = json.dumps(
        {
            "status": "success",
            "command": {
                "name": "usage",
                "data": {"groups": [{"name": "quota", "buckets": [bucket]}]},
            },
        },
        allow_nan=False,
    ).encode("utf-8")
    helper = f"import os; os.write(1, bytes.fromhex({raw_json.hex()!r}))"

    def launch(argv, **kwargs):
        return _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            shell=False,
            bufsize=kwargs["bufsize"],
            creationflags=kwargs["creationflags"],
        )

    monkeypatch.setattr("neuralmeter.antigravity_cli.subprocess.Popen", launch)
    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert result.status == "available"
    assert result.buckets[0].used_percent == pytest.approx((1 - remaining) * 100)
    assert result.buckets[0].used_percent > 0
    assert round(result.buckets[0].used_percent, 2) == 0
    assert result.buckets[0].reset_state == ("valid" if reset_kind == "future" else "absent")


def test_agy_usage_rejects_cancelled_request_without_spawning(monkeypatch, tmp_path):
    import threading

    executable = tmp_path / "agy.exe"
    executable.touch()
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected spawn")),
    )

    result = read_antigravity_cli_quota(
        cancel_event=cancel,
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
    )

    assert result.status == "cancelled"


def test_agy_usage_cancellation_during_discovery_skips_spawn(monkeypatch, tmp_path):
    import threading

    cancel = threading.Event()
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli.discover_antigravity_cli",
        lambda: cancel.set() or AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
    )
    monkeypatch.setattr(
        "neuralmeter.antigravity_cli.subprocess.Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected spawn")),
    )

    result = read_antigravity_cli_quota(cancel_event=cancel)

    assert result.status == "cancelled"
    assert result.usage_attempted is False


def test_agy_usage_cancellation_after_process_lock_acquire_skips_spawn(monkeypatch, tmp_path):
    import threading

    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    cancel = threading.Event()
    acquired = threading.Event()
    resume = threading.Event()
    released = threading.Event()

    class AcquisitionBarrier:
        def acquire(self, timeout=None):
            acquired.set()
            assert resume.wait(2)
            return True

        def release(self):
            released.set()

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", AcquisitionBarrier())
    monkeypatch.setattr(
        agy_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected spawn")),
    )
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            read_antigravity_cli_quota(
                cancel_event=cancel,
                discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
            )
        )
    )
    thread.start()
    assert acquired.wait(2)
    cancel.set()
    resume.set()
    thread.join(2)

    assert not thread.is_alive()
    assert released.is_set()
    assert len(results) == 1
    assert results[0].status == "cancelled"
    assert results[0].usage_attempted is False


def test_agy_usage_deadline_after_lock_acquire_skips_spawn_and_releases_lock(monkeypatch, tmp_path):
    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    clock = [10.0]
    releases = []
    spawns = []

    class LateAcquisition:
        def acquire(self, timeout=None):
            assert timeout == pytest.approx(0.05)
            clock[0] = 10.101
            return True

        def release(self):
            releases.append(True)

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", LateAcquisition())
    monkeypatch.setattr(agy_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        agy_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: spawns.append(True),
    )

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"), timeout=0.1
    )

    assert result.status == "timeout"
    assert result.usage_attempted is False
    assert spawns == []
    assert releases == [True]


def test_agy_usage_deadline_during_preparation_skips_spawn_and_releases_lock(monkeypatch, tmp_path):
    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    clock = [30.0]
    releases = []
    spawns = []

    class ImmediateLock:
        def acquire(self, timeout=None):
            return True

        def release(self):
            releases.append(True)

    def prepare_environment():
        clock[0] = 30.101
        return {}

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", ImmediateLock())
    monkeypatch.setattr(agy_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agy_cli, "_usage_environment", prepare_environment)
    monkeypatch.setattr(
        agy_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: spawns.append(True),
    )

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"), timeout=0.1
    )

    assert result.status == "timeout"
    assert result.usage_attempted is False
    assert spawns == []
    assert releases == [True]


@pytest.mark.parametrize("preparation_outcome", ["timeout", "cancelled"])
def test_agy_usage_rechecks_after_cwd_preparation_before_spawn(
    monkeypatch, tmp_path, preparation_outcome
):
    import threading

    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    cancel = threading.Event()
    clock = [10.0]
    releases = []
    spawns = []

    class ImmediateLock:
        def acquire(self, timeout=None):
            return True

        def release(self):
            releases.append(True)

    def prepare_cwd():
        if preparation_outcome == "timeout":
            clock[0] = 12.0
        else:
            cancel.set()
        return tmp_path

    def unexpected_spawn(*_args, **_kwargs):
        spawns.append(True)
        raise OSError("spawn must not follow expired preparation")

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", ImmediateLock())
    monkeypatch.setattr(agy_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(agy_cli.Path, "home", prepare_cwd)
    monkeypatch.setattr(agy_cli.subprocess, "Popen", unexpected_spawn)

    result = read_antigravity_cli_quota(
        cancel_event=cancel,
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
        timeout=1.0,
    )

    assert result.status == preparation_outcome
    assert result.usage_attempted is False
    assert spawns == []
    assert releases == [True]


@pytest.mark.parametrize("cancel_while_waiting", [False, True])
def test_agy_usage_cancel_or_deadline_while_waiting_skips_spawn(
    monkeypatch, tmp_path, cancel_while_waiting
):
    import threading

    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    cancel = threading.Event()
    clock = [20.0]
    attempts = []
    spawns = []

    class WaitingLock:
        def acquire(self, timeout=None):
            attempts.append(timeout)
            if cancel_while_waiting:
                cancel.set()
            else:
                clock[0] = 20.1
            return False

        def release(self):
            raise AssertionError("unacquired lock released")

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", WaitingLock())
    monkeypatch.setattr(agy_cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        agy_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: spawns.append(True),
    )

    result = read_antigravity_cli_quota(
        cancel_event=cancel,
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
        timeout=0.1,
    )

    assert result.status == ("cancelled" if cancel_while_waiting else "timeout")
    assert result.usage_attempted is False
    assert attempts == [pytest.approx(0.05)]
    assert spawns == []


def test_agy_usage_popen_failure_does_not_mark_usage_attempted(monkeypatch, tmp_path):
    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    releases = []
    spawns = []

    class ImmediateLock:
        def acquire(self, timeout=None):
            return True

        def release(self):
            releases.append(True)

    def fail_before_spawn(*_args, **_kwargs):
        spawns.append(True)
        raise OSError("synthetic Popen failure")

    monkeypatch.setattr(agy_cli, "_AGY_PROCESS_LOCK", ImmediateLock())
    monkeypatch.setattr(agy_cli.subprocess, "Popen", fail_before_spawn)

    result = read_antigravity_cli_quota(
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25")
    )

    assert result.status == "request_failed"
    assert result.usage_attempted is False
    assert spawns == [True]
    assert releases == [True]


def test_agy_usage_cancellation_after_spawn_remains_an_attempt(monkeypatch, tmp_path):
    import threading

    import neuralmeter.antigravity_cli as agy_cli

    executable = tmp_path / "agy.exe"
    executable.touch()
    cancel = threading.Event()

    class Stream:
        def fileno(self):
            return 1

        def close(self):
            pass

    class SpawnedProcess:
        stdout = Stream()
        stderr = Stream()
        returncode = 0

        def poll(self):
            return 0

    monkeypatch.setattr(agy_cli.os, "set_blocking", lambda *_args: None)
    monkeypatch.setattr(
        agy_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: cancel.set() or SpawnedProcess(),
    )

    result = read_antigravity_cli_quota(
        cancel_event=cancel,
        discovery=AntigravityCliDiscovery(executable.resolve(), "1.5.25"),
    )

    assert result.status == "cancelled"
    assert result.usage_attempted is True
