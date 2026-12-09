"""Run one allowlisted frozen EXE with isolated profile and consent-free data."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import psutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from neuralmeter import __version__  # noqa: E402
from scripts import perf_check  # noqa: E402

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_exe(raw_path: str, expected_sha256: str) -> tuple[Path, str]:
    path = Path(raw_path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("EXE must be an absolute, non-symlink build output")
    exe = path.resolve(strict=True)
    if exe.name.casefold() != "neuralmeter.exe" or exe.parent.name.casefold() != "dist":
        raise ValueError("EXE must be named NeuralMeter.exe inside an explicit dist folder")
    expected = expected_sha256.lower()
    if not SHA256_RE.fullmatch(expected):
        raise ValueError("expected SHA-256 must contain exactly 64 hexadecimal characters")
    actual = _sha256(exe.read_bytes())
    if not hmac.compare_digest(actual, expected):
        raise ValueError("EXE SHA-256 does not match the build allowlist")
    return exe, actual


def _select_qpa(requested: str) -> str:
    if os.name != "nt":
        raise RuntimeError("frozen Windows smoke requires Windows")
    if requested == "auto":
        ci = any(os.environ.get(key, "").lower() == "true" for key in ("CI", "GITHUB_ACTIONS"))
        return "offscreen" if ci else "windows"
    if requested not in {"windows", "offscreen"}:
        raise ValueError("QPA must be auto, windows, or offscreen")
    return requested


def _isolated_environment(
    source: dict[str, str], data_dir: Path, profile: Path, temp_dir: Path, qpa: str
) -> dict[str, str]:
    system_root = source.get("SystemRoot") or source.get("WINDIR")
    if not system_root:
        raise RuntimeError("SystemRoot unavailable")
    roaming, local = profile / "AppData" / "Roaming", profile / "AppData" / "Local"
    for directory in (data_dir, profile, roaming, local, temp_dir):
        directory.mkdir(parents=True, exist_ok=True)
    env = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "COMSPEC": str(Path(system_root) / "System32" / "cmd.exe"),
        "PATH": str(Path(system_root) / "System32"),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "NEURALMETER_DATA_DIR": str(data_dir),
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "APPDATA": str(roaming),
        "LOCALAPPDATA": str(local),
        "TEMP": str(temp_dir),
        "TMP": str(temp_dir),
        "QT_QPA_PLATFORM": qpa,
        "PYTHONIOENCODING": "utf-8",
    }
    if qpa == "offscreen":
        env["QT_QPA_FONTDIR"] = str(Path(system_root) / "Fonts")
    return env


def _reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    request_headers = {"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}
    request_headers.update(headers or {})
    if body is None:
        conn.request(method, path, headers=request_headers)
    else:
        conn.request(method, path, body=body, headers=request_headers)
    response = conn.getresponse()
    payload = response.read(2 * 1024 * 1024 + 1)
    result = response.status, dict(response.getheaders()), payload
    conn.close()
    if len(payload) > 2 * 1024 * 1024:
        raise RuntimeError("loopback response exceeded 2 MiB smoke limit")
    return result


def _visible_qt_windows(process_ids: set[int]) -> list[dict[str, object]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    windows = []
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

    @callback_type
    def visit(hwnd: int, _param: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value not in process_ids:
            return True
        name, rect = ctypes.create_unicode_buffer(256), wintypes.RECT()
        if not user32.GetClassNameW(hwnd, name, len(name)) or not user32.GetWindowRect(
            hwnd, ctypes.byref(rect)
        ):
            return True
        if (
            not name.value.lower().startswith("qt")
            or rect.right <= rect.left
            or rect.bottom <= rect.top
        ):
            return True
        windows.append(
            {
                "pid": int(owner.value),
                "hwnd": hex(int(hwnd)),
                "class": name.value,
                "rect": [rect.left, rect.top, rect.right, rect.bottom],
            }
        )
        return True

    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows(visit, 0)
    return windows


def _port_is_closed(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return False
    except OSError:
        return True


def run_smoke(
    exe_arg: str,
    expected_sha256: str,
    qpa_arg: str,
    evidence_dir_arg: str,
    timeout: float = 45.0,
) -> dict[str, object]:
    evidence_dir = Path(evidence_dir_arg).resolve()
    if evidence_dir.is_relative_to(ROOT):
        raise ValueError("evidence directory must remain outside repository")
    if not math.isfinite(timeout) or not 10 <= timeout <= 180:
        raise ValueError("timeout must be between 10 and 180 seconds")
    evidence_dir.mkdir(parents=True, exist_ok=False)
    stdout_path, stderr_path = (
        evidence_dir / "process.stdout.bin",
        evidence_dir / "process.stderr.bin",
    )
    result: dict[str, object] = {
        "started_utc": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "evidence_dir": str(evidence_dir),
        "status": "failed",
        "ownership_status": "not_started",
        "owned_pids": [],
        "forced_cleanup_pids": [],
        "stdout": {"path": str(stdout_path)},
        "stderr": {"path": str(stderr_path)},
    }
    launcher = None
    records = {}
    scratch = None
    port = None
    ownership_unknown: perf_check.OwnedTreeUnknownError | None = None

    def note_ownership_unknown(exc: perf_check.OwnedTreeUnknownError) -> None:
        nonlocal ownership_unknown
        ownership_unknown = exc
        result.update(
            {
                "ownership_status": "unknown",
                "owned_tree_stopped": False,
                "possible_orphan": True,
                "ownership_failure": f"{type(exc).__name__}: {str(exc)[:160]}",
            }
        )
        if result["status"] == "passed":
            result["status"] = "failed"
            result["failure"] = result["ownership_failure"]

    stdout, stderr = stdout_path.open("wb"), stderr_path.open("wb")
    try:
        if os.name != "nt":
            raise RuntimeError("frozen Windows smoke requires Windows")
        exe, exe_hash = _resolve_exe(exe_arg, expected_sha256)
        qpa = _select_qpa(qpa_arg)
        temp_base = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Temp" / "opencode"
        temp_base.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="neuralmeter-release-smoke-", dir=temp_base))
        data_dir, profile, temp_dir = scratch / "data", scratch / "profile", scratch / "tmp"
        env = _isolated_environment(dict(os.environ), data_dir, profile, temp_dir, qpa)
        ready_file, nonce = data_dir / ".neuralmeter-perf-ready.json", secrets.token_hex(24)
        env.update(
            {
                "NEURALMETER_PERF_READY_FILE": str(ready_file),
                "NEURALMETER_PERF_NONCE": nonce,
            }
        )
        port = _reserve_loopback_port()
        argv = [str(exe), "--no-browser", "--port", str(port)]
        result.update(
            {
                "exe": str(exe),
                "exe_sha256": exe_hash,
                "version_source": __version__,
                "qpa": qpa,
                "argv": argv,
                "cwd": str(exe.parent),
                "selected_env": {
                    "NEURALMETER_DATA_DIR": "fresh isolated directory",
                    "profile": "fresh isolated HOME/USERPROFILE/APPDATA/LOCALAPPDATA",
                    "PATH": "Windows System32 only",
                    "QT_QPA_PLATFORM": qpa,
                    "QT_QPA_FONTDIR": env.get("QT_QPA_FONTDIR", "unset"),
                    "QT_SCALE_FACTOR": "unset",
                    "provider_auth_proxy_python_qt_overrides": "not inherited",
                },
                "port": port,
                "stdout": {"path": str(stdout_path)},
                "stderr": {"path": str(stderr_path)},
            }
        )
        started = datetime.now(UTC).isoformat(timespec="milliseconds")
        launcher = perf_check.win_job.spawn_in_job(
            argv,
            cwd=exe.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        result["ownership_status"] = "tracking"
        ready_pid = perf_check._wait_for_ready_pid(
            launcher, ready_file, nonce, psutil, records, timeout=timeout, stderr_path=stderr_path
        )
        ready = json.loads(ready_file.read_text(encoding="utf-8"))
        url = urlsplit(ready.get("dashboard_url", ""))
        if ready_pid not in records or ready.get("nonce") != nonce:
            raise RuntimeError("Qt-ready handshake did not match owned process tree")
        if (
            url.scheme != "http"
            or url.hostname != "127.0.0.1"
            or url.port != port
            or url.path != "/"
        ):
            raise RuntimeError("Qt-ready handshake did not report allocated loopback port")
        result.update(
            {"process_started_utc": started, "root_pid": launcher.pid, "ready_pid": ready_pid}
        )

        for name, path, marker in (
            ("http_root", "/", b"Seu trabalho"),
            ("http_asset", "/assets/icons/mark.svg", b"<svg"),
        ):
            status, _headers, body = _request(port, "GET", path)
            if status != 200 or marker not in (body if name == "http_root" else body.lower()):
                raise RuntimeError(f"packaged loopback readiness failed: {name}")
            result[name] = {"status": status, "bytes": len(body), "sha256": _sha256(body)}
        status, _headers, body = _request(port, "GET", "/api/snapshot")
        sources = json.loads(body).get("sources")
        no_consent = (
            status == 200
            and isinstance(sources, dict)
            and bool(sources)
            and all(
                isinstance(source, dict) and source.get("consent") is False
                for source in sources.values()
            )
        )
        result["http_snapshot"] = {
            "status": status,
            "source_count": len(sources) if isinstance(sources, dict) else 0,
            "all_consent_false": no_consent,
            "sha256": _sha256(body),
        }
        if not no_consent:
            raise RuntimeError("fixture startup unexpectedly enabled source consent")

        status, headers, body = _request(port, "GET", "/api/bootstrap")
        csrf = json.loads(body).get("csrf")
        cookie = next((value for key, value in headers.items() if key.lower() == "set-cookie"), "")
        if (
            status != 200
            or not isinstance(csrf, str)
            or not csrf
            or not cookie.startswith(f"nm_session={csrf};")
        ):
            raise RuntimeError("fresh in-memory shutdown CSRF bootstrap failed")
        result["http_bootstrap"] = {"status": status, "csrf": "not logged"}

        if qpa == "windows":
            deadline, windows = time.monotonic() + 5, []
            while time.monotonic() < deadline and not windows:
                perf_check._record_owned_tree(launcher, records, psutil)
                windows = _visible_qt_windows(set(records))
                time.sleep(0.1)
            if not windows:
                raise RuntimeError("native HUD window not observed in owned EXE process tree")
            result["hud"] = {"observable": True, "visible_owned_windows": windows}
        else:
            result["hud"] = {
                "observable": False,
                "limitation": "offscreen QPA cannot prove native HUD rendering",
            }

        origin = f"http://127.0.0.1:{port}"
        status, _headers, body = _request(
            port,
            "POST",
            "/api/shutdown",
            b"{}",
            {
                "Origin": origin,
                "Cookie": f"nm_session={csrf}",
                "X-NeuralMeter-CSRF": csrf,
                "Content-Type": "application/json",
            },
        )
        if status != 200 or body != b'{"ok":true}':
            raise RuntimeError("cooperative loopback shutdown rejected")
        result["http_shutdown"] = {"status": status, "body_sha256": _sha256(body)}
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            perf_check._record_owned_tree(launcher, records, psutil)
            if launcher.poll() is not None and not perf_check._active_owned(records, psutil):
                break
            time.sleep(0.1)
        if launcher.poll() is not None and not perf_check._active_owned(records, psutil):
            output = stdout_path.read_bytes()
            if f"NeuralMeter {__version__}".encode("ascii") not in output:
                raise RuntimeError("frozen executable startup version not observed in stdout")
            if launcher.returncode != 0:
                raise RuntimeError(f"EXE exited after shutdown (exit={launcher.returncode})")
            result["startup_version_observed"] = __version__
            if not _port_is_closed(port):
                raise RuntimeError(
                    "known loopback port still has a listener; listener left untouched"
                )
            result.update(
                {
                    "port_closed": True,
                    "owned_tree_stopped": True,
                    "ownership_status": "stopped",
                    "exit_code": launcher.returncode,
                    "owned_pids": sorted(records),
                    "status": "passed",
                }
            )
        else:
            raise RuntimeError("owned EXE process tree did not shut down cooperatively")
    except perf_check.OwnedTreeUnknownError as exc:
        note_ownership_unknown(exc)
        result["failure"] = f"{type(exc).__name__}: {str(exc)[:240]}"
    except Exception as exc:
        result["failure"] = f"{type(exc).__name__}: {str(exc)[:240]}"
    finally:
        if launcher is not None and ownership_unknown is None:
            try:
                if launcher.poll() is None:
                    perf_check._record_owned_tree(launcher, records, psutil)
                active = perf_check._active_owned(records, psutil)
                if launcher.poll() is None or active:
                    result["forced_cleanup_pids"] = [process.pid for process in active]
                    perf_check._terminate_owned_tree(launcher, records, psutil)
            except perf_check.OwnedTreeUnknownError as exc:
                note_ownership_unknown(exc)
            except (OSError, psutil.Error, subprocess.TimeoutExpired) as exc:
                result["cleanup_failure"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        stdout.close()
        stderr.close()
        if launcher is not None:
            result["exit_code"] = launcher.poll()
            if ownership_unknown is None:
                try:
                    active = perf_check._active_owned(records, psutil)
                except perf_check.OwnedTreeUnknownError as exc:
                    note_ownership_unknown(exc)
                else:
                    stopped = launcher.poll() is not None and not active
                    result["owned_tree_stopped"] = stopped
                    result["ownership_status"] = "stopped" if stopped else "active"
                    if launcher.poll() is None and not active:
                        note_ownership_unknown(
                            perf_check.OwnedTreeUnknownError(
                                launcher.pid, "launcher handle and owned identity disagree"
                            )
                        )
            result["owned_pids"] = sorted(records)
        else:
            result["owned_tree_stopped"] = True
            result["ownership_status"] = "not_started"
        if port is not None:
            result["port_closed"] = _port_is_closed(port)
        if scratch is not None and (scratch / "data" / "startup-error.log").is_file():
            # Local startup diagnostics (no console in the windowed exe): keep them as evidence.
            shutil.copy2(scratch / "data" / "startup-error.log", evidence_dir / "startup-error.log")
            result["startup_error_log"] = str(evidence_dir / "startup-error.log")
        if scratch is not None:
            if launcher is None or (
                ownership_unknown is None and result.get("owned_tree_stopped") is True
            ):
                shutil.rmtree(scratch)
                result["scratch_removed"] = True
            elif ownership_unknown is not None:
                result["scratch_preserved_for_possible_orphan"] = str(scratch)
            else:
                result["scratch_preserved_for_live_owned_process"] = str(scratch)
        for key, path in (("stdout", stdout_path), ("stderr", stderr_path)):
            data = path.read_bytes()
            result[key].update({"bytes": len(data), "sha256": _sha256(data)})
        if result.get("forced_cleanup_pids") and result["status"] == "passed":
            result["status"] = "failed"
            result["failure"] = "forced cleanup invalidated cooperative shutdown proof"
        result["ended_utc"] = datetime.now(UTC).isoformat(timespec="milliseconds")
        report_path = evidence_dir / "release-smoke.json"
        result["report_path"] = str(report_path)
        result["evidence_sha256"] = _sha256(json.dumps(result, sort_keys=True).encode("utf-8"))
        report_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", required=True, help="absolute NeuralMeter.exe in a dist folder")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--qpa", choices=("auto", "windows", "offscreen"), default="auto")
    parser.add_argument(
        "--evidence-dir", required=True, help="new external directory for smoke evidence"
    )
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args(argv)
    result = run_smoke(args.exe, args.expected_sha256, args.qpa, args.evidence_dir, args.timeout)
    print(
        f"release_smoke={result['status']} qpa={result.get('qpa', 'unselected')} "
        f"hud_observable={result.get('hud', {}).get('observable', False)} "
        f"report={result['report_path']}"
    )
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
