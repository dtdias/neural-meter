"""Read-only Codex app-server quota RPC over bounded stdio."""

from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import os
import queue
import re
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from neuralmeter.quota_numbers import bounded_percent, finite_number_to_float, parse_json_decimal

MAX_LINE_BYTES = 16 * 1024
MAX_STDOUT_BYTES = 64 * 1024
MAX_STDERR_BYTES = 16 * 1024
RPC_TIMEOUT = 5.0
_IDENTITY_KEY = secrets.token_bytes(32)


@dataclass(frozen=True)
class CodexWindow:
    scope: str
    percent: float | None
    reset_at: datetime | None
    limit_id: str = "codex"
    limit_name: str | None = None
    window_minutes: int | None = None
    reset_state: str = "unknown"


@dataclass(frozen=True)
class CodexSnapshot:
    status: str
    windows: tuple[CodexWindow, ...] = ()
    observed_at: datetime | None = None
    retry_after: int | None = None
    identity: str | None = dataclass_field(default=None, repr=False, compare=False)
    local_identity: str | None = dataclass_field(default=None, repr=False, compare=False)
    coverage_partial: bool = False


class CodexRpcError(ValueError):
    def __init__(self, status: str = "request_failed", retry_after: int | None = None):
        self.status = status
        self.retry_after = retry_after


_SHIM_NAMES = ("codex.cmd", "codex.ps1", "codex")
_DISCOVERY_POSITIVE_TTL = 300.0
_DISCOVERY_NEGATIVE_TTL = 30.0
_discovery_cache: dict[tuple, tuple[float, tuple[str, str | None] | None, tuple]] = {}
_discovery_lock = threading.Lock()


def _windows_arch() -> str | None:
    """Return 'x64' or 'arm64' for npm optional platform package selection, else None."""
    raw = (
        os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or ""
    ).upper()
    if raw in {"ARM64"}:
        return "arm64"
    if raw in {"AMD64", "X86_64", "X64"}:
        return "x64"
    return None


_TRIPLES = {"x64": "x86_64-pc-windows-msvc", "arm64": "aarch64-pc-windows-msvc"}


def _trusted_path_dirs() -> list[Path]:
    """Absolute PATH directories only; empty, relative, '.' and cwd aliases are ignored."""
    directories: list[Path] = []
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw_entry.strip()
        if len(entry) >= 2 and entry[0] == entry[-1] == '"':
            entry = entry[1:-1].strip()
        if not entry or entry in {".", ".."}:
            continue
        directory = Path(entry).expanduser()
        if directory.is_absolute():
            directories.append(directory)
    return directories


def _explicit_path_executable(name: str, directories: list[Path]) -> Path | None:
    for directory in directories:
        try:
            candidate = (directory / name).resolve(strict=True)
            if candidate.is_file() and candidate.suffix.lower() == ".exe":
                return candidate
        except OSError:
            continue
    return None


def _native_vendor(prefix: Path, arch: str | None) -> Path | None:
    """Vendor binary of @openai/codex npm prefix; checks hoisted and nested platform layouts."""
    if arch is None:
        return None
    triple = _TRIPLES[arch]
    platform_pkg = f"codex-win32-{arch}"
    scope = prefix / "node_modules" / "@openai"
    roots = (
        scope / "codex" / "node_modules" / "@openai" / platform_pkg,
        scope / platform_pkg,
    )
    # Layouts seen across npm releases: vendor/<triple>/codex/codex.exe and .../bin/codex.exe.
    for root in roots:
        for relative in (f"vendor/{triple}/codex/codex.exe", f"vendor/{triple}/bin/codex.exe"):
            candidate = root / relative
            try:
                if candidate.is_file():
                    return candidate.resolve()
            except OSError:
                continue
    return None


def _shim_prefixes(directories: list[Path]) -> list[Path]:
    """npm global shims (codex.cmd/.ps1) live beside their prefix's node_modules."""
    prefixes: list[Path] = []
    for directory in directories:
        try:
            if any((directory / name).is_file() for name in _SHIM_NAMES):
                prefixes.append(directory)
        except OSError:
            continue
    return prefixes


def _discover_uncached(directories: list[Path], arch: str | None) -> tuple[str, str | None] | None:
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    prefixes: list[Path] = []
    if appdata:
        prefixes.append(Path(appdata) / "npm")
    if localappdata:
        prefixes.append(Path(localappdata) / "pnpm")
    prefixes.extend(_shim_prefixes(directories))
    seen: set[str] = set()
    unique: list[Path] = []
    for prefix in prefixes:
        if not prefix.is_absolute():
            continue
        key = os.path.normcase(str(prefix))
        if key not in seen:
            seen.add(key)
            unique.append(prefix)

    # 1. Native vendor under a known npm/pnpm prefix or a shim-derived prefix.
    for prefix in unique:
        native = _native_vendor(prefix, arch)
        if native is not None:
            return str(native), None
    # 2. Explicit codex.exe on absolute PATH directories.
    path_native = _explicit_path_executable("codex.exe", directories)
    if path_native is not None:
        return str(path_native), None
    # 3. node.exe + bin/codex.js of the npm package (PATH node, or node beside the prefix).
    for prefix in unique:
        script = prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if not script.is_file():
            continue
        node = _explicit_path_executable("node.exe", directories)
        if node is None and (prefix / "node.exe").is_file():
            node = (prefix / "node.exe").resolve()
        if node is not None:
            return str(node), str(script.resolve())
    return None


def _discovery_fingerprint(found: tuple[str, str | None] | None) -> tuple:
    paths = [p for p in (found or ()) if p]
    stamps = []
    for value in paths:
        try:
            stamps.append(Path(value).stat().st_mtime_ns)
        except OSError:
            stamps.append(None)
    return tuple(stamps)


def discover_codex() -> tuple[str, str | None] | None:
    """Resolve Codex CLI on Windows without executing any shim.

    Order: npm/pnpm native vendor (x64 or arm64) under known prefixes or prefixes derived
    from absolute PATH shims (codex.cmd/.ps1), explicit codex.exe on absolute PATH, then
    node.exe + bin/codex.js. Results are cached per environment; positive hits are
    revalidated by mtime and negative hits expire after a short TTL.
    """
    directories = _trusted_path_dirs()
    arch = _windows_arch()
    key = (
        os.environ.get("APPDATA", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("PATH", ""),
        arch,
    )
    now = time.monotonic()
    with _discovery_lock:
        cached = _discovery_cache.get(key)
    if cached is not None:
        stored_at, found, stamps = cached
        ttl = _DISCOVERY_POSITIVE_TTL if found is not None else _DISCOVERY_NEGATIVE_TTL
        if now - stored_at < ttl and _discovery_fingerprint(found) == stamps:
            return found
    found = _discover_uncached(directories, arch)
    with _discovery_lock:
        _discovery_cache[key] = (now, found, _discovery_fingerprint(found))
        if len(_discovery_cache) > 16:
            _discovery_cache.pop(next(iter(_discovery_cache)))
    return found


def clear_discovery_cache() -> None:
    with _discovery_lock:
        _discovery_cache.clear()


def _client_version() -> str:
    try:
        return importlib.metadata.version("neuralmeter")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def codex_auth_metadata_identity() -> str | None:
    """Opaque auth-file metadata only; never reads auth.json contents."""
    root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    auth = root / "auth.json"
    try:
        stat = auth.stat()
        material = f"{auth.resolve()}:{stat.st_mtime_ns}:{stat.st_size}".encode()
    except OSError:
        material = f"{auth}:missing".encode()
    return hmac.new(_IDENTITY_KEY, material, hashlib.sha256).hexdigest()


def _account_identity(account: dict) -> str | None:
    account_id = account.get("accountId", account.get("id"))
    if not isinstance(account_id, str | int) or isinstance(account_id, bool):
        return None
    account_id = str(account_id)
    if not account_id or "@" in account_id or "://" in account_id or "\\" in account_id:
        return None
    material = account_id.encode("utf-8", errors="ignore")
    return hmac.new(_IDENTITY_KEY, material, hashlib.sha256).hexdigest()


def _account_state(account: dict) -> str:
    fields = {
        key: account.get(key)
        for key in ("type", "planType", "plan")
        if isinstance(account.get(key), str)
    }
    material = json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(_IDENTITY_KEY, material, hashlib.sha256).hexdigest()


def _parse_time_state(value: object, *, present: bool = True) -> tuple[datetime | None, str]:
    if not present or value is None:
        return None, "absent"
    if isinstance(value, int | float | Decimal) and not isinstance(value, bool):
        numeric = finite_number_to_float(value)
        if numeric is None or numeric < 0:
            return None, "invalid"
        try:
            return datetime.fromtimestamp(numeric, UTC), "valid"
        except (OverflowError, OSError, ValueError):
            return None, "invalid"
    if not isinstance(value, str):
        return None, "invalid"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed.astimezone(UTC), "valid") if parsed.tzinfo else (None, "invalid")
    except ValueError:
        return None, "invalid"


def _parse_time(value: object) -> datetime | None:
    return _parse_time_state(value)[0]


def parse_rate_limits(value: object) -> tuple[CodexWindow, ...]:
    if isinstance(value, dict):
        value = value.get("rateLimitsByLimitId") or value.get("rateLimits") or value
    if not isinstance(value, dict):
        raise ValueError("invalid rate limit response")
    if "primary" in value or "secondary" in value:
        value = {"codex": value}
    windows = []
    for raw_id, snapshot in value.items():
        if not isinstance(snapshot, dict):
            continue
        limit_id = snapshot.get("limitId", raw_id)
        if not isinstance(limit_id, str) or not limit_id or len(limit_id) > 100:
            continue
        if "@" in limit_id or "\\" in limit_id or "://" in limit_id:
            limit_id = (
                "id_" + hashlib.sha256(limit_id.encode("utf-8", errors="ignore")).hexdigest()[:12]
            )
        limit_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", limit_id).strip("_-").lower()[:48]
        if not limit_id:
            continue
        for scope in ("primary", "secondary"):
            raw = snapshot.get(scope)
            if not isinstance(raw, dict):
                continue
            pct = bounded_percent(raw.get("usedPercent"))
            duration = raw.get("windowDurationMins")
            duration = (
                duration
                if isinstance(duration, int)
                and not isinstance(duration, bool)
                and 0 < duration <= 525600
                else None
            )
            name = snapshot.get("limitName")
            name = (
                re.sub(r"[^a-zA-Z0-9 ._/-]+", "", name).strip()[:48]
                if isinstance(name, str) and "@" not in name and "\\" not in name
                else None
            )
            reset_at, reset_state = _parse_time_state(
                raw.get("resetsAt"), present="resetsAt" in raw
            )
            windows.append(
                CodexWindow(
                    scope,
                    pct,
                    reset_at,
                    limit_id,
                    name[:80] if isinstance(name, str) else None,
                    duration,
                    reset_state,
                )
            )
    if not windows:
        raise LookupError("quota unavailable")
    return tuple(windows[:257])


class _BoundedReader:
    def __init__(self, stream, limit: int, process):
        self.lines: queue.Queue[bytes | None] = queue.Queue(maxsize=128)
        self.limit = limit
        self.process = process
        self.overflow = threading.Event()
        self.pending: dict[int | str, dict] = {}
        self.thread = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self.thread.start()

    def _read(self, stream) -> None:
        total = 0
        try:
            while True:
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                total += len(line)
                if len(line) > MAX_LINE_BYTES or total > self.limit:
                    self.overflow.set()
                    self.process.terminate()
                    break
                try:
                    self.lines.put(line, timeout=0.1)
                except queue.Full:
                    self.overflow.set()
                    self.process.terminate()
                    break
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.lines.put_nowait(None)
            except queue.Full:
                pass


def _discard_stderr(stream, process) -> threading.Thread:
    def drain() -> None:
        total = 0
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    return
                total += len(chunk)
                if total > MAX_STDERR_BYTES:
                    process.terminate()
                    return
        except (OSError, ValueError):
            return

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


def _request(
    proc, reader: _BoundedReader, request_id: int, method: str, params: dict, timeout: float
):
    proc.stdin.write(
        (json.dumps({"id": request_id, "method": method, "params": params}) + "\n").encode()
    )
    proc.stdin.flush()
    # Queue timeout is bounded, even if child never answers.
    until = time.monotonic() + timeout
    if request_id in reader.pending:
        return reader.pending.pop(request_id).get("result")
    while True:
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex RPC timeout")
        try:
            line = reader.lines.get(timeout=remaining)
        except queue.Empty as exc:
            raise TimeoutError("Codex RPC timeout") from exc
        if line is None:
            raise ValueError("Codex server closed")
        try:
            message = json.loads(line, parse_float=parse_json_decimal)
        except (ValueError, UnicodeDecodeError):
            raise ValueError("Malformed Codex RPC response") from None
        if not isinstance(message, dict):
            raise ValueError("Malformed Codex RPC response")
        if message.get("id") == request_id:
            if "error" in message:
                error = message.get("error")
                error_message = error.get("message", "") if isinstance(error, dict) else ""
                if isinstance(error_message, str) and any(
                    marker in error_message.lower()
                    for marker in ("account authentication required", "authentication required")
                ):
                    raise CodexRpcError("auth_required")
                data = error.get("data", {}) if isinstance(error, dict) else {}
                is_429 = isinstance(error, dict) and (
                    error.get("code") == 429 or isinstance(data, dict) and data.get("status") == 429
                )
                retry = data.get("retryAfter") if isinstance(data, dict) else None
                retry_after = (
                    max(60, min(3600, retry))
                    if is_429 and isinstance(retry, int) and not isinstance(retry, bool)
                    else 60
                    if is_429
                    else None
                )
                raise CodexRpcError("rate_limited" if is_429 else "request_failed", retry_after)
            return message.get("result")
        if isinstance(message.get("id"), int | str):
            reader.pending[message["id"]] = message
            if len(reader.pending) > 16:
                raise ValueError("Too many unmatched Codex RPC responses")


def read_codex_quota(
    *,
    timeout: float = RPC_TIMEOUT,
    launcher=subprocess.Popen,
    installation: tuple[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> CodexSnapshot:
    if cancel_event is not None and cancel_event.is_set():
        return CodexSnapshot("not_connected")
    found = installation if installation is not None else discover_codex()
    if found is None:
        return CodexSnapshot("cli_not_installed")
    executable, script = found
    args = [executable]
    if script is not None:
        args.append(script)
    args.extend(["-s", "read-only", "-a", "never", "app-server", "--listen", "stdio://"])
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = os.environ.copy()
    for name in ("NODE_OPTIONS", "NODE_PATH", "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        env.pop(name, None)
    proc = None
    readers = []
    cancel_done = threading.Event()
    local_identity = codex_auth_metadata_identity()
    try:
        proc = launcher(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(Path.home()),
            shell=False,
            creationflags=creationflags,
            bufsize=0,
            env=env,
        )

        def stop_on_cancel() -> None:
            while not cancel_done.wait(0.025):
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    return

        cancel_thread = threading.Thread(target=stop_on_cancel, daemon=True)
        cancel_thread.start()
        readers.append(cancel_thread)
        reader = _BoundedReader(proc.stdout, MAX_STDOUT_BYTES, proc)
        readers.extend([reader.thread, _discard_stderr(proc.stderr, proc)])
        initialize = _request(
            proc,
            reader,
            1,
            "initialize",
            {
                "clientInfo": {
                    "name": "neuralmeter",
                    "title": "NeuralMeter",
                    "version": _client_version(),
                },
                "capabilities": {},
            },
            timeout,
        )
        if not isinstance(initialize, dict):
            return CodexSnapshot("unsupported_auth")
        proc.stdin.write(b'{"method":"initialized","params":{}}\n')
        proc.stdin.flush()
        account = _request(proc, reader, 2, "account/read", {"refreshToken": False}, timeout)
        if not isinstance(account, dict) or not isinstance(account.get("account"), dict):
            return CodexSnapshot("not_authenticated")
        if account["account"].get("type") not in ("chatgpt", "chatgptAuthTokens"):
            return CodexSnapshot("unsupported_auth")
        account_identity = _account_identity(account["account"])
        account_state = _account_state(account["account"])
        result = _request(proc, reader, 3, "account/rateLimits/read", {}, timeout)
        try:
            windows = parse_rate_limits(result)
        except LookupError:
            return CodexSnapshot("quota_unavailable")
        account_after = _request(proc, reader, 4, "account/read", {"refreshToken": False}, timeout)
        if not isinstance(account_after, dict) or not isinstance(
            account_after.get("account"), dict
        ):
            return CodexSnapshot("identity_changed")
        if (
            _account_identity(account_after["account"]) != account_identity
            or _account_state(account_after["account"]) != account_state
        ):
            return CodexSnapshot("identity_changed")
        if codex_auth_metadata_identity() != local_identity:
            return CodexSnapshot("identity_changed")
        if reader.overflow.is_set():
            return CodexSnapshot("request_failed")
        partial = len(windows) > 256
        return CodexSnapshot(
            "available",
            windows[:256],
            datetime.now(UTC),
            identity=account_identity,
            local_identity=local_identity,
            coverage_partial=partial,
        )
    except TimeoutError:
        return CodexSnapshot("timeout")
    except CodexRpcError as exc:
        return CodexSnapshot(exc.status, retry_after=exc.retry_after)
    except Exception:
        return CodexSnapshot(
            "not_connected"
            if cancel_event is not None and cancel_event.is_set()
            else "request_failed"
        )
    finally:
        cancel_done.set()
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=0.5)
            except (OSError, subprocess.SubprocessError):
                pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    pipe.close()
                except (OSError, AttributeError):
                    pass
        for thread in readers:
            if thread is not threading.current_thread():
                thread.join(timeout=0.2)
