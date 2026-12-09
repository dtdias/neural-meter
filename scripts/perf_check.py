"""CLI-only resource gate with Qt-ready process handshake and synthetic delivery latency."""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import win_job  # noqa: E402

USS_LIMIT_MB = 50.0
CPU_LIMIT_PCT = 1.0
LATENCY_P95_LIMIT_MS = 100.0


class OwnedTreeUnknownError(RuntimeError):
    def __init__(self, pid: int, operation: str) -> None:
        self.pid = pid
        self.operation = operation
        super().__init__(f"owned process tree unknown: pid {pid} {operation} failed")


def percentile(values: list[float], p: float) -> float:
    if not values:
        raise ValueError("percentile of empty sequence")
    ordered = sorted(values)
    rank = (len(ordered) - 1) * p / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def measure_cli_delivery_latency(frames: int = 20, timeout: float = 2.0) -> list[float]:
    """Fake collector signal to HUD slot; excludes network and provider query."""
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    from neuralmeter.ui.hud import HudWindow

    app = QApplication.instance() or QApplication([])
    hud = HudWindow()

    class FakeCollectorBridge(QObject):
        result = Signal(dict)

    bridge = FakeCollectorBridge()
    received: list[float] = []

    def deliver(snapshot: dict) -> None:
        hud.set_cli_status(snapshot)
        received.append(time.perf_counter())

    bridge.result.connect(deliver)
    latencies = []
    try:
        for index in range(frames):
            mark = len(received)
            started = time.perf_counter()
            worker = threading.Thread(
                target=bridge.result.emit,
                args=({"status": "available", "five_hour": {"percent": index}},),
            )
            worker.start()
            worker.join()
            while len(received) == mark:
                app.processEvents()
                if time.perf_counter() - started > timeout:
                    raise TimeoutError(f"Qt HUD update timeout frame={index}")
                time.sleep(0.0005)
            latencies.append((received[mark] - started) * 1000)
    finally:
        hud.close()
    return latencies


def measure_loopback_snapshot_latency(dashboard_url: str, samples: int = 30) -> list[float]:
    """Measure real loopback GET latency without proxies or browser/provider traffic."""
    if samples < 1:
        raise ValueError("HTTP sample count must be positive")
    parsed = urlsplit(dashboard_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.path != "/":
        raise ValueError("Dashboard URL must use literal loopback origin")
    port = parsed.port
    if port is None:
        raise ValueError("Dashboard URL must include port")
    host = f"127.0.0.1:{port}"
    timings = []
    for _ in range(samples):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        started = time.perf_counter()
        try:
            connection.request(
                "GET",
                "/api/snapshot",
                headers={"Host": host, "Accept": "application/json"},
            )
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"snapshot HTTP {response.status}")
            response.read()
            timings.append((time.perf_counter() - started) * 1000)
        finally:
            connection.close()
    return timings


def _pin_job_members(launcher, records: dict, psutil_module) -> None:
    """Pin every live member of the launcher's Job Object (descendants included)."""
    try:
        pids = launcher.members()
    except Exception as exc:  # JobUnavailableError or OS failure: fail closed
        raise OwnedTreeUnknownError(launcher.pid, "job membership query") from exc
    for pid in pids:
        if pid in records:
            continue
        try:
            process = psutil_module.Process(pid)
            created_at = process.create_time()
        except psutil_module.NoSuchProcess:
            continue
        except Exception as exc:
            raise OwnedTreeUnknownError(pid, "job member identity lookup") from exc
        records.setdefault(pid, (created_at, process))


def _record_owned_tree(launcher, records: dict, psutil_module) -> None:
    if hasattr(launcher, "members"):
        # Job-bound launcher: the Job Object is the ownership source. Descendants stay in the job
        # after the launcher exits early, so no parent-child enumeration is needed (or allowed to
        # fail the run) here.
        _pin_job_members(launcher, records, psutil_module)
        return
    root_pid = launcher.pid
    if launcher.poll() is not None:
        if records:
            return
        raise OwnedTreeUnknownError(
            root_pid,
            f"launcher exited before tree enumeration (exit={launcher.returncode})",
        )
    try:
        root = psutil_module.Process(root_pid)
        root_created_at = root.create_time()
    except psutil_module.NoSuchProcess as exc:
        raise OwnedTreeUnknownError(
            root_pid, "launcher disappeared before tree enumeration"
        ) from exc
    except Exception as exc:
        raise OwnedTreeUnknownError(root_pid, "launcher identity lookup") from exc

    pinned_root = records.get(root_pid)
    if pinned_root is not None and pinned_root[0] != root_created_at:
        return
    root_was_pinned = pinned_root is not None
    records.setdefault(root_pid, (root_created_at, root))

    try:
        children = root.children(recursive=True)
    except psutil_module.NoSuchProcess:
        # Root exited during enumeration. Only a root pinned by an earlier call (same identity,
        # so it was observed live before) is treated as a normal shutdown: the earlier records
        # are still verified by _active_owned. A root first seen in this call stays unknown.
        if root_was_pinned:
            return
        raise OwnedTreeUnknownError(
            root_pid, "launcher disappeared during child enumeration"
        ) from None
    except Exception as exc:
        raise OwnedTreeUnknownError(root_pid, "child enumeration") from exc

    try:
        current_root_created_at = root.create_time()
        root_is_running = root.is_running()
        if current_root_created_at != root_created_at:
            return
    except psutil_module.NoSuchProcess:
        root_is_running = False
    except Exception as exc:
        raise OwnedTreeUnknownError(root_pid, "launcher status lookup") from exc

    processes = children if not root_is_running else [root, *children]
    for process in processes:
        try:
            created_at = process.create_time()
            if process.pid == root_pid and created_at != root_created_at:
                continue
            records.setdefault(process.pid, (created_at, process))
        except psutil_module.NoSuchProcess:
            continue
        except Exception as exc:
            raise OwnedTreeUnknownError(process.pid, "owned process identity lookup") from exc


def _active_owned(records: dict, psutil_module) -> list:
    active = []
    for pid, (created_at, _old_process) in tuple(records.items()):
        try:
            process = psutil_module.Process(pid)
            if not process.is_running():
                continue
            current_created_at = process.create_time()
        except psutil_module.NoSuchProcess:
            continue
        except Exception as exc:
            raise OwnedTreeUnknownError(pid, "owned process status lookup") from exc
        if current_created_at == created_at:
            active.append(process)
    return active


def _wait_for_ready_pid(
    launcher,
    ready_file: Path,
    nonce: str,
    psutil_module,
    records: dict,
    *,
    timeout: float,
    stderr_path: Path,
) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _record_owned_tree(launcher, records, psutil_module)
        except OwnedTreeUnknownError as exc:
            if launcher.poll() is not None:
                raise OwnedTreeUnknownError(
                    launcher.pid,
                    f"{exc.operation}; exit={launcher.returncode}; stderr={stderr_path}",
                ) from exc
            raise
        if ready_file.is_file():
            try:
                message = json.loads(ready_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                message = None
            if isinstance(message, dict) and message.get("nonce") == nonce:
                pid = message.get("pid")
                if isinstance(pid, int) and pid in records:
                    active = {process.pid for process in _active_owned(records, psutil_module)}
                    if pid in active:
                        return pid
        if launcher.poll() is not None:
            raise RuntimeError(
                f"GUI process exited before Qt-ready handshake (exit={launcher.returncode}); "
                f"stderr={stderr_path}"
            )
        time.sleep(0.025)
    raise TimeoutError(f"Qt-ready handshake timed out; stderr={stderr_path}")


def _owned_tree_metrics(records: dict, psutil_module, cores: int) -> tuple[float, float]:
    active = _active_owned(records, psutil_module)
    if not active:
        raise RuntimeError("no live profiler-owned app processes at measurement")
    uss = 0
    rss = 0
    for process in active:
        memory = process.memory_full_info()
        uss += memory.uss
        rss += memory.rss
    return uss / 2**20, rss / 2**20


def _terminate_owned_tree(launcher, records: dict, psutil_module) -> None:
    _record_owned_tree(launcher, records, psutil_module)
    active = _active_owned(records, psutil_module)
    # Terminate recorded descendants first; never enumerate or kill unrelated processes.
    active.sort(key=lambda process: process.pid == launcher.pid)
    for process in active:
        try:
            process.terminate()
        except psutil_module.NoSuchProcess:
            continue
        except Exception as exc:
            raise OwnedTreeUnknownError(process.pid, "owned process termination") from exc
    try:
        _, alive = psutil_module.wait_procs(active, timeout=5)
    except Exception as exc:
        pid = active[0].pid if active else launcher.pid
        raise OwnedTreeUnknownError(pid, "owned process wait") from exc
    for process in alive:
        try:
            process.kill()
        except psutil_module.NoSuchProcess:
            continue
        except Exception as exc:
            raise OwnedTreeUnknownError(process.pid, "owned process kill") from exc
    try:
        launcher.wait(timeout=5)
    except subprocess.TimeoutExpired:
        root = next(
            (
                process
                for process in _active_owned(records, psutil_module)
                if process.pid == launcher.pid
            ),
            None,
        )
        if root is None:
            raise
        root.kill()
        launcher.wait(timeout=5)
        launcher.wait(timeout=5)
    if hasattr(launcher, "terminate_job"):
        _finish_job(launcher)


def _finish_job(launcher) -> None:
    """Terminate only this launcher's Job Object, prove it is empty, then release the handles."""
    try:
        launcher.terminate_job()
        deadline = time.monotonic() + 5
        remaining = launcher.members()
        while remaining and time.monotonic() < deadline:
            time.sleep(0.05)
            remaining = launcher.members()
    except Exception as exc:
        raise OwnedTreeUnknownError(launcher.pid, "job termination") from exc
    if remaining:
        raise OwnedTreeUnknownError(remaining[0], "job member alive after job termination")
    launcher.close()


def measure_idle_resources(
    warmup: float = 10.0,
    cpu_samples: int = 30,
    frames: int = 20,
    readiness_timeout: float = 30.0,
    artifact_dir: Path | str | None = None,
    http_samples: int = 0,
) -> dict:
    """Measure ready QApplication process tree owned by this profiler instance."""
    import psutil

    artifacts = Path(
        artifact_dir
        or os.environ.get("NEURALMETER_PERF_ARTIFACT_DIR")
        or (Path(tempfile.gettempdir()) / "neuralmeter-perf")
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    stderr_path = artifacts / f"app-stderr-{run_id}.log"
    data_dir = Path(tempfile.mkdtemp(prefix="neuralmeter-perf-"))
    launcher = None
    tree_stopped = False
    try:
        ready_file = data_dir / ".neuralmeter-perf-ready.json"
        nonce = secrets.token_hex(24)
        env = {
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "NEURALMETER_DATA_DIR": str(data_dir),
            "NEURALMETER_PERF_READY_FILE": str(ready_file),
            "NEURALMETER_PERF_NONCE": nonce,
            "PYTHONIOENCODING": "utf-8",
        }
        windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        if windows_fonts.is_dir():
            env["QT_QPA_FONTDIR"] = str(windows_fonts)
        records: dict = {}
        with stderr_path.open("wb") as stderr_stream:
            launcher = win_job.spawn_in_job(
                [sys.executable, "-m", "neuralmeter", "--port", "0", "--no-browser"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=stderr_stream,
            )
            try:
                ready_pid = _wait_for_ready_pid(
                    launcher,
                    ready_file,
                    nonce,
                    psutil,
                    records,
                    timeout=readiness_timeout,
                    stderr_path=stderr_path,
                )
                ready = json.loads(ready_file.read_text(encoding="utf-8"))
                dashboard_url = ready.get("dashboard_url")
                if http_samples and not isinstance(dashboard_url, str):
                    raise RuntimeError("combined runtime did not publish Dashboard URL")
                _record_owned_tree(launcher, records, psutil)
                if ready_pid not in records:
                    raise RuntimeError("Qt-ready PID not in profiler-owned process tree")
                time.sleep(warmup)
                if launcher.poll() is not None:
                    raise RuntimeError(
                        f"GUI launcher exited during warmup (exit={launcher.returncode}); "
                        f"stderr={stderr_path}"
                    )
                _record_owned_tree(launcher, records, psutil)
                active = _active_owned(records, psutil)
                for process in active:
                    process.cpu_percent(None)
                cores = psutil.cpu_count(logical=True) or 1
                cpu_samples_pct = []
                for _ in range(max(1, cpu_samples)):
                    time.sleep(1)
                    if launcher.poll() is not None:
                        raise RuntimeError(
                            f"GUI launcher exited during CPU sampling "
                            f"(exit={launcher.returncode}); stderr={stderr_path}"
                        )
                    _record_owned_tree(launcher, records, psutil)
                    active = _active_owned(records, psutil)
                    cpu_samples_pct.append(
                        sum(process.cpu_percent(None) for process in active) / cores
                    )
                uss_mb, rss_mb = _owned_tree_metrics(records, psutil, cores)
                http_timings = (
                    measure_loopback_snapshot_latency(dashboard_url, http_samples)
                    if http_samples
                    else []
                )
                latency = measure_cli_delivery_latency(frames)
                count = len(_active_owned(records, psutil))
            finally:
                _terminate_owned_tree(launcher, records, psutil)
            remaining = _active_owned(records, psutil)
            if launcher.poll() is None or remaining:
                raise RuntimeError(
                    f"profiler-owned process tree did not stop; scratch preserved at {data_dir}"
                )
            tree_stopped = True
        result = {
            "uss_mb": round(uss_mb, 1),
            "rss_mb": round(rss_mb, 1),
            "cpu_pct_avg": round(sum(cpu_samples_pct) / len(cpu_samples_pct), 3),
            "measured_process_count": count,
            "readiness": (
                "single LocalSourceService + live Dashboard + visible HudWindow event loop"
            ),
            "fake_cli_delivery_p50_ms": round(percentile(latency, 50), 2),
            "fake_cli_delivery_p95_ms": round(percentile(latency, 95), 2),
            "latency_evidence": "synthetic collector signal; real provider and network excluded",
            "app_stderr_path": str(stderr_path),
        }
        if http_timings:
            result.update(
                {
                    "http_requests": len(http_timings),
                    "http_snapshot_p50_ms": round(percentile(http_timings, 50), 2),
                    "http_snapshot_p95_ms": round(percentile(http_timings, 95), 2),
                    "http_latency_evidence": (
                        "actual loopback GET /api/snapshot against combined runtime; "
                        "browser rendering and provider calls excluded"
                    ),
                }
            )
        return result
    except OwnedTreeUnknownError as exc:
        raise OwnedTreeUnknownError(
            exc.pid, f"{exc.operation}; scratch preserved at {data_dir}"
        ) from exc
    finally:
        if launcher is None or tree_stopped:
            shutil.rmtree(data_dir)


def evaluate(result: dict) -> list[str]:
    failures = []
    if result["uss_mb"] >= USS_LIMIT_MB:
        failures.append(f"USS {result['uss_mb']} MB >= {USS_LIMIT_MB}")
    if result["cpu_pct_avg"] >= CPU_LIMIT_PCT:
        failures.append(f"CPU {result['cpu_pct_avg']}% >= {CPU_LIMIT_PCT}")
    if result["fake_cli_delivery_p95_ms"] >= LATENCY_P95_LIMIT_MS:
        latency = result["fake_cli_delivery_p95_ms"]
        failures.append(f"fake CLI delivery p95 {latency} ms >= {LATENCY_P95_LIMIT_MS}")
    if result.get("http_snapshot_p95_ms", 0) >= LATENCY_P95_LIMIT_MS:
        latency = result["http_snapshot_p95_ms"]
        failures.append(f"HTTP snapshot p95 {latency} ms >= {LATENCY_P95_LIMIT_MS}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--artifact-dir", type=Path)
    parser.add_argument("--http-samples", type=int, default=30)
    args = parser.parse_args(argv)
    if args.http_samples < 0:
        parser.error("--http-samples must be non-negative")
    result = measure_idle_resources(
        artifact_dir=args.artifact_dir,
        http_samples=args.http_samples,
    )
    failures = evaluate(result)
    result["fails"] = failures
    print(json.dumps(result, indent=None if args.json else 2))
    return int(bool(failures) and not args.report_only)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    raise SystemExit(main())
