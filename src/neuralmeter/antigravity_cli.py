"""Read-only Antigravity CLI discovery and explicit quota reader."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from neuralmeter.antigravity import AntigravityBucket, _reset_time_state, _safe_id, _safe_label
from neuralmeter.quota_numbers import parse_json_decimal, remaining_fraction_percent

_VERSION_RE = re.compile(
    r"^(?:agy(?:\s+CLI)?\s+)?v?(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)$",
    re.IGNORECASE,
)
_MAX_VERSION_OUTPUT = 1024
_MAX_USAGE_OUTPUT = 64 * 1024
_USAGE_TIMEOUT_SECONDS = 12.0
_MIN_USAGE_VERSION = (1, 5, 22)
_AGY_PROCESS_LOCK = threading.Lock()


@dataclass(frozen=True)
class AntigravityCliDiscovery:
    executable: Path | None
    version: str | None


@dataclass(frozen=True)
class AntigravityCliQuotaSnapshot:
    status: str
    buckets: tuple[AntigravityBucket, ...] = ()
    observed_at: datetime | None = None
    retry_after: int | None = None
    version: str | None = None
    auth_status: str = "unknown"
    coverage_partial: bool = False
    usage_attempted: bool = False


@dataclass(frozen=True)
class _UsageProcessResult:
    status: str
    stdout: bytes | None = None
    stderr: bytes | None = None
    exit_code: int | None = None
    spawned: bool = False


def _explicit_path_executable() -> Path | None:
    """Resolve official per-user path or absolute PATH; never cwd or shell shims."""
    local = os.environ.get("LOCALAPPDATA")
    candidates = (
        [Path(local) / "agy" / "bin" / "agy.exe"] if local and Path(local).is_absolute() else []
    )
    candidates.extend(
        Path(entry.strip().strip('"')) / "agy.exe"
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry.strip().strip('"') and Path(entry.strip().strip('"')).is_absolute()
    )
    for candidate in candidates:
        try:
            candidate = candidate.resolve(strict=True)
            if candidate.is_file() and candidate.suffix.casefold() == ".exe":
                return candidate
        except OSError:
            continue
    return None


def _version(executable: Path) -> str | None:
    """Run only documented, non-interactive --version; discard all unrecognized output."""
    if not _AGY_PROCESS_LOCK.acquire(timeout=3.0):
        return None
    env = {
        key: value
        for key, value in os.environ.items()
        if key.casefold() in {"path", "systemroot", "windir", "temp", "tmp"}
    }
    try:
        process = subprocess.Popen(
            [str(executable), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=Path.home(),
            env=env,
            shell=False,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        _AGY_PROCESS_LOCK.release()
        return None

    output = bytearray()
    deadline = time.monotonic() + 3.0
    try:
        if process.stdout is None:
            return None
        fd = process.stdout.fileno()
        # Windows supports non-blocking anonymous pipes in supported Python versions.
        # If platform/runtime lacks this, fail closed rather than create a reader thread.
        os.set_blocking(fd, False)
        while True:
            try:
                chunk = os.read(fd, _MAX_VERSION_OUTPUT + 1 - len(output))
            except BlockingIOError:
                chunk = None
            if chunk == b"":
                break
            if chunk:
                output.extend(chunk)
                if len(output) > _MAX_VERSION_OUTPUT:
                    _stop_probe_child(process)
                    return None
            elif process.poll() is not None:
                # Inherited writers can still append output; stop bounded and fail closed.
                if chunk is None:
                    return None
                break
            if time.monotonic() >= deadline:
                _stop_probe_child(process)
                return None
            if chunk is None:
                time.sleep(0.01)
        if process.poll() is None:
            process.wait(timeout=max(0.001, deadline - time.monotonic()))
    except (AttributeError, OSError, ValueError, NotImplementedError, subprocess.TimeoutExpired):
        _stop_probe_child(process)
        return None
    finally:
        if process.poll() is None:
            _stop_probe_child(process)
        try:
            process.stdout.close()
        except (OSError, ValueError):
            pass
        _AGY_PROCESS_LOCK.release()
    if process.returncode != 0:
        return None
    text = bytes(output).decode("utf-8", errors="replace").strip()
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def _stop_probe_child(process) -> None:
    """Stop only exact subprocess created above; never inspect or signal other PIDs."""
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            return
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            return


def discover_antigravity_cli() -> AntigravityCliDiscovery:
    executable = _explicit_path_executable()
    return AntigravityCliDiscovery(executable, _version(executable) if executable else None)


class _DuplicateJSONKey(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey("duplicate JSON key")
        result[key] = value
    return result


def _reject_nonfinite_json_constant(_value: str) -> None:
    raise ValueError("non-finite JSON constant")


def _supported_version(value: str | None) -> bool:
    match = _VERSION_RE.fullmatch(value or "")
    if match is None:
        return False
    version = match.group(1)
    if any(char in version for char in "-+"):
        return False
    try:
        return tuple(int(part) for part in version.split(".")) >= _MIN_USAGE_VERSION
    except ValueError:
        return False


def agy_usage_supported(version: str | None) -> bool:
    return _supported_version(version)


def parse_agy_usage(payload: object) -> tuple[tuple[AntigravityBucket, ...], bool] | None:
    """Parse only observed `agy usage --json` quota envelope; ignore response text and tokens."""
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if not isinstance(status, str) or status.casefold() != "success":
        return None
    command = payload.get("command")
    if not isinstance(command, dict):
        return None
    command_name = command.get("name")
    if not isinstance(command_name, str) or command_name.casefold() != "usage":
        return None
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return None
    rows: dict[tuple[str, str], AntigravityBucket] = {}
    partial = len(groups) > 128
    visited = 0
    for group in groups[:128]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        group_name = _safe_label(group.get("name"), "quota")
        for bucket in group["buckets"]:
            visited += 1
            if visited > 256:
                partial = True
                break
            if not isinstance(bucket, dict):
                continue
            name = _safe_label(bucket.get("name"), group_name)
            bucket_id = _safe_id(bucket.get("id"), "quota")
            raw_window = bucket.get("window")
            window = raw_window.casefold() if isinstance(raw_window, str) else "unknown"
            if window not in {"5h", "weekly"}:
                window = "unknown"
            percent = remaining_fraction_percent(bucket.get("remaining_fraction"))
            reset_at, reset_state = _reset_time_state(
                bucket.get("reset_time"), present="reset_time" in bucket
            )
            rows[(bucket_id, window)] = AntigravityBucket(
                bucket_id, name, window, percent, reset_at, reset_state
            )
        if visited > 256:
            break
    return tuple(rows.values())[:256], partial


def _usage_environment() -> dict[str, str]:
    allowed = {
        "path",
        "systemroot",
        "windir",
        "temp",
        "tmp",
        "userprofile",
        "appdata",
        "localappdata",
        "homedrive",
        "homepath",
        "home",
    }
    result = {key: value for key, value in os.environ.items() if key.casefold() in allowed}
    result["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return result


def _run_usage_process(executable: Path, *, cancel_event=None, timeout: float):
    deadline = time.monotonic() + timeout
    acquired = False
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return _UsageProcessResult("cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _UsageProcessResult("timeout")
        if _AGY_PROCESS_LOCK.acquire(timeout=min(0.05, remaining)):
            acquired = True
            break
    process = None
    streams = {}
    spawned = False
    try:
        if cancel_event is not None and cancel_event.is_set():
            return _UsageProcessResult("cancelled")
        if time.monotonic() >= deadline:
            return _UsageProcessResult("timeout")
        env = _usage_environment()
        argv = [str(executable), "usage", "--json"]
        cwd = Path.home()
        popen_kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": cwd,
            "env": env,
            "shell": False,
            "bufsize": 0,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }
        if cancel_event is not None and cancel_event.is_set():
            return _UsageProcessResult("cancelled")
        if time.monotonic() >= deadline:
            return _UsageProcessResult("timeout")
        try:
            process = subprocess.Popen(argv, **popen_kwargs)
        except OSError:
            return _UsageProcessResult("request_failed")
        spawned = True
        streams = {"stdout": process.stdout, "stderr": process.stderr}
        for stream in streams.values():
            if stream is None:
                return _UsageProcessResult("request_failed", spawned=spawned)
            os.set_blocking(stream.fileno(), False)
        buffers = {key: bytearray() for key in streams}
        closed = set()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return _UsageProcessResult("cancelled", spawned=spawned)
            for name, stream in streams.items():
                if name in closed:
                    continue
                try:
                    chunk = os.read(stream.fileno(), _MAX_USAGE_OUTPUT + 1 - len(buffers[name]))
                except BlockingIOError:
                    continue
                if not chunk:
                    closed.add(name)
                    continue
                buffers[name].extend(chunk)
                if len(buffers[name]) > _MAX_USAGE_OUTPUT:
                    return _UsageProcessResult("output_limit", spawned=spawned)
            if process.poll() is not None and len(closed) == len(streams):
                return _UsageProcessResult(
                    "complete",
                    bytes(buffers["stdout"]),
                    bytes(buffers["stderr"]),
                    process.returncode,
                    spawned,
                )
            if time.monotonic() >= deadline:
                return _UsageProcessResult("timeout", spawned=spawned)
            time.sleep(0.01)
    except (AttributeError, OSError, ValueError, NotImplementedError, subprocess.TimeoutExpired):
        return _UsageProcessResult("request_failed", spawned=spawned)
    finally:
        if process is not None:
            if process.poll() is None:
                _stop_probe_child(process)
            for stream in streams.values():
                try:
                    stream.close()
                except (AttributeError, OSError, ValueError):
                    pass
            if process.poll() is None:
                _stop_probe_child(process)
        if acquired:
            _AGY_PROCESS_LOCK.release()


def read_antigravity_cli_quota(
    *,
    cancel_event=None,
    discovery: AntigravityCliDiscovery | None = None,
    timeout: float = _USAGE_TIMEOUT_SECONDS,
) -> AntigravityCliQuotaSnapshot:
    if cancel_event is not None and cancel_event.is_set():
        return AntigravityCliQuotaSnapshot("cancelled")
    discovery = discovery or discover_antigravity_cli()
    if cancel_event is not None and cancel_event.is_set():
        return AntigravityCliQuotaSnapshot("cancelled")
    executable = discovery.executable
    if executable is None:
        return AntigravityCliQuotaSnapshot("cli_not_installed", version=discovery.version)
    try:
        executable = executable.resolve(strict=True)
        if (
            not executable.is_absolute()
            or executable.name.casefold() != "agy.exe"
            or not executable.is_file()
        ):
            return AntigravityCliQuotaSnapshot("quota_unsupported", version=discovery.version)
    except OSError:
        return AntigravityCliQuotaSnapshot("cli_not_installed", version=discovery.version)
    if not _supported_version(discovery.version):
        return AntigravityCliQuotaSnapshot("quota_unsupported", version=discovery.version)
    process_result = _run_usage_process(
        executable, cancel_event=cancel_event, timeout=max(0.1, min(float(timeout), 12.0))
    )
    if process_result.status != "complete":
        return AntigravityCliQuotaSnapshot(
            process_result.status,
            version=discovery.version,
            usage_attempted=process_result.spawned,
        )
    if process_result.exit_code != 0 or process_result.stdout is None:
        return AntigravityCliQuotaSnapshot(
            "request_failed", version=discovery.version, usage_attempted=process_result.spawned
        )
    try:
        payload = json.loads(
            process_result.stdout.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_nonfinite_json_constant,
            parse_float=parse_json_decimal,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        return AntigravityCliQuotaSnapshot(
            "quota_unsupported", version=discovery.version, usage_attempted=True
        )
    parsed = parse_agy_usage(payload)
    if parsed is None:
        return AntigravityCliQuotaSnapshot(
            "quota_unsupported", version=discovery.version, usage_attempted=True
        )
    buckets, partial = parsed
    if not buckets:
        return AntigravityCliQuotaSnapshot(
            "quota_unavailable", version=discovery.version, usage_attempted=True
        )
    if cancel_event is not None and cancel_event.is_set():
        return AntigravityCliQuotaSnapshot(
            "cancelled", version=discovery.version, usage_attempted=True
        )
    return AntigravityCliQuotaSnapshot(
        "available",
        buckets,
        datetime.now(UTC),
        version=discovery.version,
        coverage_partial=partial,
        usage_attempted=True,
    )
