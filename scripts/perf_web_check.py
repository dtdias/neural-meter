"""Measure idle backend resources and actual loopback HTTP snapshot latency."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from perf_check import measure_idle_resources, measure_loopback_snapshot_latency  # noqa: E402

__all__ = ["measure_loopback_snapshot_latency"]

USS_LIMIT_MB = 50.0
CPU_LIMIT_PCT = 1.0
LATENCY_P95_LIMIT_MS = 100.0


def percentile(values: list[float], p: float) -> float:
    if not values:
        raise ValueError("percentile of empty sequence")
    ordered = sorted(values)
    rank = (len(ordered) - 1) * p / 100
    low, high = math.floor(rank), math.ceil(rank)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def measure(
    samples: int = 30,
    idle_seconds: float = 10.0,
    artifact_dir: Path | str | None = None,
) -> dict:
    if samples < 1 or idle_seconds < 0:
        raise ValueError("samples must be positive; idle_seconds non-negative")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    result = measure_idle_resources(
        warmup=0,
        cpu_samples=max(1, math.ceil(idle_seconds)),
        frames=1,
        artifact_dir=artifact_dir,
        http_samples=samples,
    )
    return {
        "scope": (
            "one NeuralMeter process with LocalSourceService, loopback Dashboard, "
            "visible HUD/tray; provider calls and browser rendering excluded"
        ),
        "uss_mb": result["uss_mb"],
        "cpu_pct_avg": result["cpu_pct_avg"],
        "measured_process_count": result["measured_process_count"],
        "http_requests": result["http_requests"],
        "http_snapshot_p50_ms": result["http_snapshot_p50_ms"],
        "http_snapshot_p95_ms": result["http_snapshot_p95_ms"],
        "readiness": result["readiness"],
        "http_latency_evidence": result["http_latency_evidence"],
        "app_stderr_path": result["app_stderr_path"],
    }


def evaluate(result: dict) -> list[str]:
    failures = []
    if result["uss_mb"] >= USS_LIMIT_MB:
        failures.append(f"USS {result['uss_mb']} MB >= {USS_LIMIT_MB} MB")
    if result["cpu_pct_avg"] >= CPU_LIMIT_PCT:
        failures.append(f"CPU {result['cpu_pct_avg']}% >= {CPU_LIMIT_PCT}%")
    if result["http_snapshot_p95_ms"] >= LATENCY_P95_LIMIT_MS:
        failures.append(
            f"HTTP snapshot p95 {result['http_snapshot_p95_ms']} ms >= {LATENCY_P95_LIMIT_MS} ms"
        )
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--idle-seconds", type=float, default=10.0)
    parser.add_argument("--artifact-dir", type=Path)
    args = parser.parse_args(argv)
    if args.samples < 1 or args.idle_seconds < 0:
        parser.error("--samples must be positive; --idle-seconds non-negative")
    result = measure(args.samples, args.idle_seconds, args.artifact_dir)
    failures = evaluate(result)
    result["fails"] = failures
    print(json.dumps(result, indent=None if args.json else 2))
    return int(bool(failures) and not args.report_only)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    raise SystemExit(main())
