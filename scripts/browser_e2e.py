"""Functional Chrome E2E and visual matrix using isolated synthetic CLI fixtures."""

from __future__ import annotations

import argparse
import atexit
import ctypes
import hashlib
import json
import os
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit

from e2e_abort_correlation import correlated_navigation_abort
from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from neuralmeter.antigravity_usage import read_antigravity_usage
from neuralmeter.claude_cli import CliSnapshot, QuotaWindow
from neuralmeter.cli_history import read_claude_history, read_codex_history
from neuralmeter.codex_cli import CodexWindow
from neuralmeter.web import LocalDashboard, _SourceService

THEMES = ("graphite", "light", "aurora")
VIEWPORTS = ((800, 600), (1440, 900))
DPRS = (1, 1.5, 2)
SOURCE_LABELS = {
    "claude": "Claude Code",
    "codex": "Codex CLI",
    "antigravity": "Antigravity",
}
PRIVATE_FIXTURE = "synthetic-private-prompt-sentinel-never-display"
SCREENSHOT_CONTEXT: dict = {}
SOURCE_MANIFEST_PATH: Path | None = None
SOURCE_MANIFEST_SHA256: str | None = None


def _verify_source_manifest_file() -> str:
    if SOURCE_MANIFEST_PATH is None or SOURCE_MANIFEST_SHA256 is None:
        raise AssertionError("source snapshot manifest binding is not configured")
    digest = hashlib.sha256(SOURCE_MANIFEST_PATH.read_bytes()).hexdigest()
    if digest.casefold() != SOURCE_MANIFEST_SHA256.casefold():
        raise AssertionError("source snapshot manifest hash changed")
    return digest


def _overflow_limit_px(measurement: str, css_zoom: float, dpr: float) -> int:
    if measurement in {"document", "shell", "main"} and css_zoom == 1.5 and dpr == 1.5:
        return 1
    return 0


def _assert_horizontal_overflow(
    overflow_px: int,
    *,
    measurement: str,
    css_zoom: float,
    dpr: float,
    diagnostics: dict | None = None,
) -> int:
    allowed_px = _overflow_limit_px(measurement, css_zoom, dpr)
    if overflow_px > allowed_px:
        raise AssertionError(
            {
                "measurement": measurement,
                "overflow_px": overflow_px,
                "allowed_px": allowed_px,
                "css_zoom": css_zoom,
                "dpr": dpr,
                "diagnostics": diagnostics,
            }
        )
    return allowed_px


def _verify_horizontal_overflow_gate_contract() -> None:
    cases = (
        (0, 1, 1, "document", True),
        (0, 1.5, 1.5, "document", True),
        (0, 2, 2, "document", True),
        (1, 1, 1, "document", False),
        (1, 1.5, 1.5, "document", True),
        (1, 1.5, 1.5, "shell", True),
        (1, 1.5, 1.5, "main", True),
        (1, 2, 2, "document", False),
        (2, 1.5, 1.5, "document", False),
        (2, 1.5, 1.5, "shell", False),
        (2, 1.5, 1.5, "main", False),
        (1, 1.5, 1.5, "aside", False),
    )
    for overflow_px, css_zoom, dpr, measurement, expected in cases:
        try:
            _assert_horizontal_overflow(
                overflow_px,
                measurement=measurement,
                css_zoom=css_zoom,
                dpr=dpr,
            )
        except AssertionError:
            allowed = False
        else:
            allowed = True
        assert allowed is expected, (overflow_px, css_zoom, dpr, measurement, expected)


def _verify_source_snapshot() -> dict:
    digest = _verify_source_manifest_file()
    manifest = json.loads(SOURCE_MANIFEST_PATH.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("schema") != "neuralmeter-source-snapshot-v1":
        raise AssertionError("unsupported source snapshot manifest schema")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise AssertionError("source snapshot manifest has no files")
    root = Path(__file__).resolve().parents[1]
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise AssertionError("invalid source snapshot manifest entry")
        relative = entry.get("path")
        expected = entry.get("sha256")
        if not isinstance(relative, str) or not isinstance(expected, str):
            raise AssertionError("source snapshot manifest entry lacks path or hash")
        source_path = Path(relative)
        if source_path.is_absolute() or source_path.drive or ".." in source_path.parts:
            raise AssertionError("source snapshot path escapes repository")
        key = source_path.as_posix().casefold()
        if key in seen:
            raise AssertionError("duplicate source snapshot path")
        seen.add(key)
        candidate = root / source_path
        if candidate.is_symlink() or not candidate.is_file():
            raise AssertionError(f"source snapshot file missing or linked: {relative}")
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise AssertionError("source snapshot path escapes repository")
        actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if actual.casefold() != expected.casefold():
            raise AssertionError(f"source snapshot file hash changed: {relative}")
    return {
        "manifest_path": str(SOURCE_MANIFEST_PATH.resolve()),
        "manifest_sha256": digest,
        "file_count": len(files),
        "files_verified": True,
    }


def _open_process_wait_handle(pid: int):
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x00101000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel32, handle


def _wait_and_close_process_handle(process_handle, timeout_ms: int) -> tuple[bool, int | None]:
    if process_handle is None:
        return False, None
    kernel32, handle = process_handle
    try:
        exited = kernel32.WaitForSingleObject(handle, timeout_ms) == 0
        if not exited:
            return False, None
        exit_code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return True, exit_code.value
    finally:
        kernel32.CloseHandle(handle)


def _raise_on_console_break(signum, _frame) -> None:
    raise KeyboardInterrupt(f"browser E2E interrupted by signal {signum}")


def _png_dimensions(path: Path) -> tuple[int, int]:
    with path.open("rb") as image:
        header = image.read(24)
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError(f"screenshot is not PNG: {path.name}")
    return struct.unpack(">II", header[16:24])


def _assert_source_cards(page: Page) -> None:
    cards = page.locator("#source-cards article")
    assert cards.count() == len(SOURCE_LABELS)
    for source_id, label in SOURCE_LABELS.items():
        card = page.locator(f'#source-cards article[data-source="{source_id}"]')
        assert card.count() == 1
        assert card.get_attribute("aria-label") == label


def _screenshot(
    page: Page,
    output: Path,
    metadata: dict,
    records: list[dict],
    *,
    reset_scroll: bool = True,
) -> None:
    source_manifest_sha256_before = _verify_source_manifest_file()
    if reset_scroll:
        page.evaluate("window.scrollTo(0, 0)")
        page.evaluate(
            """() => document.querySelectorAll('.rail nav, .table-wrap').forEach((element) => {
              element.scrollLeft = 0;
            })"""
        )
    page.wait_for_timeout(35)
    page.screenshot(path=str(output), animations="disabled", full_page=False, timeout=15_000)
    source_manifest_sha256_after = _verify_source_manifest_file()
    if source_manifest_sha256_before.casefold() != source_manifest_sha256_after.casefold():
        raise AssertionError("source snapshot manifest changed during screenshot capture")
    width_px, height_px = _png_dimensions(output)
    expected_raster = metadata.get("target_raster_px")
    if expected_raster and (width_px, height_px) != tuple(expected_raster):
        raise AssertionError(
            f"PNG size mismatch: expected {expected_raster}, got {[width_px, height_px]}"
        )
    entry = {
        **SCREENSHOT_CONTEXT,
        **metadata,
        "captured_at_utc": datetime.now(UTC).isoformat(),
        "path": str(output.resolve()),
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "png_width_px": width_px,
        "png_height_px": height_px,
        "source_file_manifest_sha256_before": source_manifest_sha256_before,
        "source_file_manifest_sha256_after": source_manifest_sha256_after,
        "source_file_manifest_binding_verified": True,
    }
    records.append(entry)


def _fixture_overlay(page: Page) -> None:
    page.evaluate(
        """() => {
          const badge = document.createElement('div');
          badge.id = 'e2e-fixture-watermark';
          badge.textContent = 'FIXTURE SINTÉTICA — sem dados reais';
          badge.setAttribute('aria-label', badge.textContent);
          badge.style.cssText = 'position:fixed;z-index:2147483647;top:7px;right:8px;'
            + 'padding:4px 8px;border-radius:6px;background:#ffe08a;color:#241b00;'
            + 'font:600 11px/1.2 system-ui;box-shadow:0 1px 5px #0005;pointer-events:none';
          document.body.append(badge);
        }"""
    )


class _RequestCorrelator:
    def __init__(self, report: dict):
        self.report = report
        self._records_by_object: dict[int, dict] = {}
        self._records_by_id: dict[str, dict] = {}
        self._instrumented_contexts: set[str] = set()
        self._sequence = 0

    @staticmethod
    def _key(request) -> int:
        implementation = getattr(request, "_impl_obj", None)
        return id(implementation if implementation is not None else request)

    def get(self, request) -> dict | None:
        return self._records_by_object.get(self._key(request))

    def by_id(self, request_id: str | None) -> dict | None:
        return self._records_by_id.get(request_id) if request_id else None

    def record(self, request, context_id: str) -> dict:
        key = self._key(request)
        existing = self._records_by_object.get(key)
        if existing is not None:
            return existing
        parsed = urlsplit(request.url)
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        safe_url = f"{parsed.scheme}://{host}{parsed.path}"
        self._sequence += 1
        request_id = f"{self.report['run_id']}-r{self._sequence:06d}"
        record = {
            "request_id": request_id,
            "context_id": context_id,
            "method": request.method,
            "url": safe_url,
            "path": parsed.path,
            "request_started_phase": self.report.get("active_phase", "unknown"),
            "request_started_at_utc": datetime.now(UTC).isoformat(),
            "request_started_monotonic": time.monotonic(),
            "resource_type": getattr(request, "resource_type", None),
            "response_status": None,
            "response_phase": None,
            "request_finished_phase": None,
            "request_failed_phase": None,
        }
        self._records_by_object[key] = record
        self._records_by_id[request_id] = record
        self.report["requests"].append(record)
        if (
            self.report.get("expect_consent_rejection") is True
            and self.report.get("expected_consent_request_id") is None
            and record["method"] == "POST"
            and record["path"] == "/api/consent"
        ):
            self.report["expected_consent_request_id"] = request_id
        return record


def _run_delayed_consent_rejection(
    *,
    page: Page,
    dashboard: LocalDashboard,
    source: str,
    initially_enabled: bool,
    settings_file: Path,
    valid_settings_bytes: bytes,
    invalid_settings_bytes: bytes,
    response_gate: dict,
    fixture_lock,
    call_counts: dict[str, int],
    probe_counts: dict[str, int],
    probe_thread_counts: dict[str, dict[str, int]],
    report: dict,
    correlator: _RequestCorrelator,
    context_id: str,
    output_dir: Path,
    screenshots: list[dict],
    mark_phase,
) -> dict:
    # Install the shared poll gate first so the legacy inline block below is a no-op.
    page.evaluate(_POLL_GATE_JS)
    checkbox = page.locator(f'input[data-source="{source}"]')
    consent_key = {
        "claude": "claude_cli_enabled",
        "codex": "codex_cli_enabled",
        "antigravity_cli": "antigravity_cli_usage_enabled",
        "antigravity": "antigravity_enabled",
        "claude_history": "claude_cli_usage_enabled",
        "codex_history": "codex_cli_usage_enabled",
    }[source]
    worker = dashboard.service.workers[source]
    initial_snapshot = dashboard.service.get_snapshot()
    initial_runtime_consent = bool(initial_snapshot["sources"][source]["consent"])
    initial_worker_enabled = bool(worker.enabled)
    initial_generation = worker.current_generation()
    with fixture_lock:
        initial_reader_counts = dict(call_counts)
        initial_identity_counts = dict(probe_counts)
        initial_probe_thread_counts = {
            name: dict(counts) for name, counts in probe_thread_counts.items()
        }
    assert initial_runtime_consent is initially_enabled
    assert bool(dashboard.service.settings[consent_key]) is initially_enabled
    assert initial_worker_enabled is initially_enabled
    assert checkbox.is_checked() is initially_enabled

    settings_file.write_bytes(invalid_settings_bytes)
    response_gate["entered"].clear()
    response_gate["release"].clear()
    response_gate["hold"] = True
    report["expect_consent_rejection"] = True
    report["expected_consent_request_id"] = None
    race_id = "opt-out" if initially_enabled else "opt-in"

    try:
        page.evaluate(
            """() => {
              if (!window.__nmConsentRace) {
                const originalFetch = window.fetch.bind(window);
                window.__nmConsentRace = {post: null, snapshots: []};
                window.fetch = async (input, init = {}) => {
                  const url = new URL(
                    typeof input === 'string' ? input : input.url,
                    window.location.href
                  );
                  const method = String(
                    init.method || (input instanceof Request ? input.method : 'GET')
                  ).toUpperCase();
                  const startedAt = performance.now();
                  const state = window.__nmConsentRace;
                  if (method === 'POST' && url.pathname === '/api/consent') {
                    let payload = {};
                    try { payload = JSON.parse(init.body || '{}'); } catch {}
                    state.post = {
                      startedAt,
                      completedAt: null,
                      status: null,
                      source: payload.source,
                      enabled: payload.enabled
                    };
                  }
                  const isSnapshot = method === 'GET' && url.pathname === '/api/snapshot';
                  if (isSnapshot && state.hold) {
                    // Held while the scene ends: no new poll may be in flight when the next
                    // document navigates, which would abort it (see navigation candidates).
                    return new Promise(() => {});
                  }
                  if (isSnapshot) state.inFlight = (state.inFlight || 0) + 1;
                  let response;
                  try {
                    response = await originalFetch(input, init);
                    if (isSnapshot) {
                      // Read the whole body here, then give the app an in-memory copy: nothing is
                      // left on the network when the next document navigates (no aborted body).
                      const text = await response.text();
                      const data = JSON.parse(text);
                      state.snapshots.push({
                        startedAt,
                        completedAt: performance.now(),
                        status: response.status,
                        consent: data.sources?.claude?.consent
                      });
                      response = new Response(text, {
                        status: response.status,
                        statusText: response.statusText,
                        headers: response.headers
                      });
                    }
                  } finally {
                    if (isSnapshot) state.inFlight -= 1;
                  }
                  const completedAt = performance.now();
                  if (method === 'POST' && url.pathname === '/api/consent' && state.post) {
                    state.post.status = response.status;
                    state.post.completedAt = completedAt;
                  }
                  return response;
                };
              }
              window.__nmConsentRace.post = null;
              window.__nmConsentRace.hold = false;
              window.__nmConsentRace.snapshots = [];
            }"""
        )

        def expected_response(response) -> bool:
            record = correlator.get(response.request)
            return (
                record is not None
                and record["request_id"] == report.get("expected_consent_request_id")
                and record["method"] == "POST"
                and record["path"] == "/api/consent"
                and response.status == 500
            )

        def expected_finished(request) -> bool:
            record = correlator.get(request)
            return (
                record is not None
                and record["request_id"] == report.get("expected_consent_request_id")
                and record["response_status"] == 500
            )

        mark_phase(f"consent_{race_id}_rejection_armed")
        with page.expect_response(expected_response, timeout=15_000) as rejection_info:
            with page.expect_event(
                "requestfinished", predicate=expected_finished, timeout=15_000
            ) as finished_info:
                checkbox.click(timeout=3_000)
                clicked_value = checkbox.is_checked()
                assert clicked_value is not initially_enabled
                try:
                    page.wait_for_function(
                        """({source, initiallyEnabled}) => {
                          const race = window.__nmConsentRace;
                          const post = race && race.post;
                          const authoritativeSnapshot = post && race.snapshots.some(item =>
                            item.status === 200 && item.startedAt > post.startedAt &&
                            item.completedAt > post.startedAt &&
                            item.consent === initiallyEnabled
                          );
                          const checkbox = document.querySelector(
                            `input[data-source="${source}"]`
                          );
                          return post && post.source === source &&
                            post.enabled === !initiallyEnabled &&
                            post.completedAt === null &&
                            performance.now() - post.startedAt >= 3200 &&
                            authoritativeSnapshot && checkbox &&
                            checkbox.checked === initiallyEnabled;
                        }""",
                        arg={"source": source, "initiallyEnabled": initially_enabled},
                        timeout=12_000,
                    )
                except PlaywrightTimeoutError:
                    report["consent_poll_wait_diagnostic"] = page.evaluate(
                        """source => {
                          const race = window.__nmConsentRace;
                          const checkbox = document.querySelector(
                            `input[data-source="${source}"]`
                          );
                          return {
                            post: race?.post ?? null,
                            snapshots: race?.snapshots ?? [],
                            checkboxExists: Boolean(checkbox),
                            checkboxChecked: checkbox?.checked ?? null
                          };
                        }""",
                        source,
                    )
                    report["consent_failure_gate_entered"] = response_gate["entered"].is_set()
                    raise
                assert response_gate["entered"].is_set()
                pending_state = page.evaluate(
                    """() => {
                      const race = window.__nmConsentRace;
                      const post = race.post;
                      return {
                        post,
                        pendingSnapshots: race.snapshots.filter(item =>
                          item.status === 200 && item.startedAt > post.startedAt &&
                          item.completedAt > post.startedAt
                        )
                      };
                    }"""
                )
                assert pending_state["post"]["completedAt"] is None
                assert pending_state["post"]["enabled"] is (not initially_enabled)
                assert pending_state["pendingSnapshots"]
                assert pending_state["pendingSnapshots"][-1]["consent"] is initially_enabled
                assert checkbox.is_checked() is initially_enabled
                mark_phase(f"consent_{race_id}_poll_observed_pending")
                response_gate["hold"] = False
                response_gate["release"].set()
        response = rejection_info.value
        finished_request = finished_info.value
        request_record = correlator.get(finished_request)
        assert request_record is not None
        assert request_record["request_id"] == report["expected_consent_request_id"]
        assert request_record["response_status"] == 500
        assert request_record["response_body_complete"] is True
        request_payload = json.loads(finished_request.post_data or "{}")
        assert request_payload == {"source": source, "enabled": not initially_enabled}
        body = response.body()
        assert body == b"operation failed"
        assert response.status == 500

        rejection_record = next(
            item
            for item in report["expected_api_rejections"]
            if item["request_id"] == request_record["request_id"]
        )
        rejection_record["request_finished"] = True
        rejection_record["generic_body_verified"] = True
        rejection_record["body_bytes"] = len(body)
        rejection_record["body_sha256"] = hashlib.sha256(body).hexdigest()
        rejection_record["request_payload"] = request_payload
        rejection_record["delayed_poll_observed"] = True

        race_state = page.evaluate(
            """() => ({
              post: window.__nmConsentRace.post,
              snapshots: window.__nmConsentRace.snapshots
            })"""
        )
        delay_ms = race_state["post"]["completedAt"] - race_state["post"]["startedAt"]
        snapshots_during_request = [
            item
            for item in race_state["snapshots"]
            if item["startedAt"] > race_state["post"]["startedAt"]
            and item["completedAt"] < race_state["post"]["completedAt"]
        ]
        assert delay_ms >= 3200
        assert snapshots_during_request
        assert race_state["post"]["status"] == 500
        assert race_state["post"]["source"] == source
        assert race_state["post"]["enabled"] is (not initially_enabled)
        page.locator("#notice").get_by_text("Não foi possível salvar autorização.").wait_for(
            timeout=3_000
        )
        assert checkbox.is_checked() is initially_enabled
        assert not checkbox.is_disabled()

        api_consent = page.evaluate(
            """async source => {
              const response = await fetch('/api/snapshot', {
                headers: {Accept: 'application/json'}, credentials: 'same-origin'
              });
              return (await response.json()).sources[source].consent;
            }""",
            source,
        )
        final_snapshot = dashboard.service.get_snapshot()
        final_runtime_consent = bool(final_snapshot["sources"][source]["consent"])
        final_worker_enabled = bool(worker.enabled)
        final_generation = worker.current_generation()
        with fixture_lock:
            final_reader_counts = dict(call_counts)
            final_identity_counts = dict(probe_counts)
            final_probe_thread_counts = {
                name: dict(counts) for name, counts in probe_thread_counts.items()
            }
        assert api_consent is initially_enabled
        assert final_runtime_consent is initially_enabled
        assert bool(dashboard.service.settings[consent_key]) is initially_enabled
        assert final_worker_enabled is initial_worker_enabled
        assert final_generation == initial_generation
        assert final_reader_counts == initial_reader_counts
        unexpected_identity_probe_deltas = {
            name: {
                thread: count - initial_probe_thread_counts[name].get(thread, 0)
                for thread, count in final_probe_thread_counts[name].items()
                if thread != "neuralmeter-identity"
                and count > initial_probe_thread_counts[name].get(thread, 0)
            }
            for name in final_probe_thread_counts
        }
        assert not any(unexpected_identity_probe_deltas.values())
        assert settings_file.read_bytes() == invalid_settings_bytes
        assert not any(
            item["request_id"] == request_record["request_id"] for item in report["failed_requests"]
        )

        race_record = {
            "case": race_id,
            "context_id": context_id,
            "source": source,
            "initial_consent": initially_enabled,
            "clicked_consent": not initially_enabled,
            "final_checkbox": checkbox.is_checked(),
            "final_api_consent": api_consent,
            "final_runtime_consent": final_runtime_consent,
            "settings_bytes_preserved": True,
            "worker_enabled_before_and_after": [
                initial_worker_enabled,
                final_worker_enabled,
            ],
            "generation_before_and_after": [initial_generation, final_generation],
            "reader_counts_before_and_after": [
                initial_reader_counts,
                final_reader_counts,
            ],
            "identity_counts_before_and_after": [
                initial_identity_counts,
                final_identity_counts,
            ],
            "identity_probe_thread_counts_before_and_after": [
                initial_probe_thread_counts,
                final_probe_thread_counts,
            ],
            "unexpected_identity_probe_thread_deltas": unexpected_identity_probe_deltas,
            "request_id": request_record["request_id"],
            "request_body": request_payload,
            "http_status": response.status,
            "request_finished": True,
            "request_aborted": False,
            "response_body_bytes": len(body),
            "response_body_sha256": hashlib.sha256(body).hexdigest(),
            "post_elapsed_ms": delay_ms,
            "snapshot_gets_completed_while_post_pending": len(snapshots_during_request),
            "snapshot_consent_during_post": snapshots_during_request[-1]["consent"],
        }
        report["consent_poll_race_cases"].append(race_record)
        report["assertions"].append(
            f"{race_id}: delayed HTTP 500 after snapshot poll restores confirmed consent "
            "without provider reader activity"
        )
        mark_phase(f"consent_{race_id}_rollback_verified")
        checkbox.scroll_into_view_if_needed(timeout=3_000)
        _screenshot(
            page,
            output_dir / f"consent-poll-race-{race_id}.png",
            {
                "state": (
                    f"synthetic {source} consent rollback after delayed HTTP 500: "
                    f"{initially_enabled}"
                ),
                "theme": page.locator("html").get_attribute("data-theme"),
                "viewport_css_px": [1440, 900],
                "device_scale_factor": 1,
                "css_zoom": 1,
            },
            screenshots,
            reset_scroll=False,
        )
        # Settle the poll loop before the caller navigates: hold new snapshot polls and wait for
        # the one in flight. Nothing is removed from the scene; only its request timing is ordered.
        page.evaluate("() => { window.__nmConsentRace.hold = true; }")
        page.wait_for_function("() => window.__nmConsentRace.inFlight === 0", timeout=5_000)
        # networkidle is declared only after Playwright has processed the finished events of the
        # requests already sent, so no snapshot record is still pending when the next page loads.
        page.wait_for_load_state("networkidle", timeout=5_000)
        return race_record
    finally:
        report["expect_consent_rejection"] = False
        response_gate["hold"] = False
        response_gate["release"].set()
        settings_file.write_bytes(valid_settings_bytes)


def _instrument_page(
    page: Page,
    origin: str,
    report: dict,
    private_values: tuple[str, ...],
    correlator: _RequestCorrelator,
    context_id: str,
) -> None:
    def request_seen(request) -> None:
        parsed = urlsplit(request.url)
        if parsed.scheme not in {"http", "https"}:
            return
        record = correlator.record(request, context_id)
        if f"{parsed.scheme}://{parsed.netloc}" != origin:
            report["external_requests"].append(f"{parsed.scheme}://{parsed.netloc}")
        record["request_seen_phase"] = report.get("active_phase", "unknown")

    def response_seen(response) -> None:
        parsed = urlsplit(response.url)
        if parsed.scheme not in {"http", "https"}:
            return
        record = correlator.record(response.request, context_id)
        record["response_status"] = response.status
        record["response_phase"] = report.get("active_phase", "unknown")
        record["response_received_at_utc"] = datetime.now(UTC).isoformat()
        response_record = {
            "request_id": record["request_id"],
            "method": record["method"],
            "url": record["url"],
            "status": response.status,
            "phase": record["response_phase"],
        }
        report["responses"].append(response_record)
        if f"{parsed.scheme}://{parsed.netloc}" != origin:
            return
        if response.status >= 400:
            expected_consent_rejection = (
                record["request_id"] == report.get("expected_consent_request_id")
                and record["method"] == "POST"
                and record["path"] == "/api/consent"
                and response.status == 500
            )
            if expected_consent_rejection:
                report["expected_api_rejections"].append(
                    {
                        **response_record,
                        "request_finished": False,
                        "generic_body_verified": False,
                    }
                )
                report["expect_consent_rejection"] = False
            else:
                report["bad_responses"].append(response_record)

    def request_finished(request) -> None:
        record = correlator.record(request, context_id)
        phase = report.get("active_phase", "unknown")
        record["request_finished_phase"] = phase
        record["request_finished_at_utc"] = datetime.now(UTC).isoformat()
        record["response_body_complete"] = record["response_status"] is not None
        event = {
            "request_id": record["request_id"],
            "method": record["method"],
            "url": record["url"],
            "response_status": record["response_status"],
            "phase": phase,
        }
        report["request_finished_events"].append(event)
        for rejection in report["expected_api_rejections"]:
            if rejection["request_id"] == record["request_id"]:
                rejection["request_finished"] = True

    def navigated(frame) -> None:
        # Main-frame navigations (reload, goto, same-document) with monotonic timestamps, so a
        # request abort can be correlated by time with the navigation that caused it.
        if frame != page.main_frame:
            return
        report.setdefault("navigation_events", []).append(
            {
                "context_id": context_id,
                "page_key": id(page),
                "url": frame.url.split("?", 1)[0][:200],
                "monotonic": time.monotonic(),
                "utc": datetime.now(UTC).isoformat(),
                "phase": report.get("active_phase", "unknown"),
            }
        )

    def request_failed(request) -> None:
        record = correlator.record(request, context_id)
        phase = report.get("active_phase", "unknown")
        failure = request.failure or "unknown"
        record["request_failed_phase"] = phase
        record["request_failed_at_utc"] = datetime.now(UTC).isoformat()
        record["request_failed_monotonic"] = time.monotonic()
        record["failure"] = failure
        event = {
            "request_id": record["request_id"],
            "method": record["method"],
            "url": record["url"],
            "response_status": record["response_status"],
            "failure": failure,
            "request_started_phase": record["request_started_phase"],
            "failure_phase": phase,
        }
        report["request_failed_events"].append(event)

        if record["method"] == "POST" and record["path"] == "/api/consent":
            report["failed_requests"].append(event)
            return

        # Exempt only aborts correlated with a same-context document navigation that started
        # after this snapshot request began (see scripts/e2e_abort_correlation.py).
        documents = [item for item in report["requests"] if item.get("resource_type") == "document"]
        document = correlated_navigation_abort(record, documents)
        if document is not None:
            report.setdefault("navigation_abort_candidates", []).append(
                {
                    **event,
                    "correlated_document_request_id": document["request_id"],
                    "snapshot_started_monotonic": record["request_started_monotonic"],
                    "document_started_monotonic": document["request_started_monotonic"],
                    "failed_monotonic": record["request_failed_monotonic"],
                    "rule": "document request same context; snapshot started before it; "
                    "failure within 1 s after it",
                }
            )
            return

        candidate = None
        if (
            failure == "net::ERR_ABORTED"
            and record["method"] == "GET"
            and record["path"] == "/api/snapshot"
        ):
            context = report["owned_contexts"].get(context_id)
            if (
                context is not None
                and context.get("close_started_monotonic") is not None
                and record["request_started_monotonic"] < context["close_started_monotonic"]
            ):
                candidate = {
                    **event,
                    "resource_id": context_id,
                    "resource_kind": "browser_context",
                    "resource_close_phase": context["close_started_phase"],
                    "resource_close_started_at_utc": context["close_started_at_utc"],
                }
            else:
                server = report["dashboard_server_close"]
                if (
                    server.get("close_started_monotonic") is not None
                    and record["request_started_monotonic"] < server["close_started_monotonic"]
                ):
                    candidate = {
                        **event,
                        "resource_id": "dashboard-server",
                        "resource_kind": "dashboard_server",
                        "resource_close_phase": server["close_started_phase"],
                        "resource_close_started_at_utc": server["close_started_at_utc"],
                    }
        if candidate is None:
            report["failed_requests"].append(event)
        else:
            report["lifecycle_abort_candidates"].append(candidate)

    def console_message_seen(message) -> None:
        if message.type not in {"error", "warning"}:
            return
        expected_consent_error = (
            "Failed to load resource: the server responded with a status of 500 "
            "(Internal Server Error)"
        )
        expected_id = report.get("expected_consent_request_id")
        if message.type == "error" and message.text == expected_consent_error and expected_id:
            report["expected_console_candidates"].append(
                {
                    "request_id": expected_id,
                    "type": message.type,
                    "message": message.text[:240],
                    "phase": report.get("active_phase", "unknown"),
                }
            )
            return
        report["console_messages"].append(
            {
                "type": message.type,
                "message": message.text[:240],
                "phase": report.get("active_phase", "unknown"),
            }
        )

    page.on("framenavigated", navigated)
    if context_id not in correlator._instrumented_contexts:
        context = page.context
        context.on("request", request_seen)
        context.on("response", response_seen)
        context.on("requestfinished", request_finished)
        context.on("requestfailed", request_failed)
        correlator._instrumented_contexts.add(context_id)
    page.on("pageerror", lambda error: report["page_errors"].append(str(error)))
    page.on("console", console_message_seen)


def _start_context_close(report: dict, context_id: str, phase: str) -> None:
    state = report["owned_contexts"][context_id]
    state["close_started_phase"] = phase
    state["close_started_at_utc"] = datetime.now(UTC).isoformat()
    state["close_started_monotonic"] = time.monotonic()


def _finish_context_close(report: dict, context_id: str, succeeded: bool) -> None:
    state = report["owned_contexts"][context_id]
    state["close_call_succeeded"] = succeeded
    state["close_completed_phase"] = report.get("active_phase", "unknown")
    state["close_completed_at_utc"] = datetime.now(UTC).isoformat()


def _context_closed(report: dict, context_id: str) -> None:
    state = report["owned_contexts"][context_id]
    state["closed_event"] = True
    state["closed_event_phase"] = report.get("active_phase", "unknown")
    state["closed_event_at_utc"] = datetime.now(UTC).isoformat()
    if context_id == report.get("main_context_id"):
        report["browser_context_closed"] = True


def _finalize_lifecycle_abort_candidates(report: dict) -> None:
    for candidate in report["lifecycle_abort_candidates"]:
        if candidate.get("cleanup_proven") is not None:
            continue
        if candidate["resource_kind"] == "browser_context":
            resource = report["owned_contexts"].get(candidate["resource_id"], {})
            proven = (
                resource.get("close_call_succeeded") is True
                and resource.get("closed_event") is True
            )
        else:
            server = report["dashboard_server_close"]
            proven = (
                server.get("close_call_succeeded") is True
                and report.get("dashboard_server_joined") is True
            )
        candidate["cleanup_proven"] = proven
        if proven:
            candidate["resource_close_completed_phase"] = (
                resource.get("close_completed_phase")
                if candidate["resource_kind"] == "browser_context"
                else server.get("close_completed_phase")
            )
            report["expected_lifecycle_aborts"].append(candidate)
        else:
            report["failed_requests"].append(
                {**candidate, "failure_classification": "owned_cleanup_not_proven"}
            )


def _finalize_expected_console_candidates(report: dict) -> None:
    complete_rejection_ids = {
        rejection["request_id"]
        for rejection in report["expected_api_rejections"]
        if rejection.get("status") == 500
        and rejection.get("request_finished") is True
        and rejection.get("generic_body_verified") is True
    }
    for candidate in report["expected_console_candidates"]:
        if candidate["request_id"] in complete_rejection_ids:
            report["expected_console_rejections"].append(candidate)
        else:
            report["console_messages"].append(
                {
                    "type": candidate["type"],
                    "message": candidate["message"],
                    "phase": candidate["phase"],
                    "request_id": candidate["request_id"],
                }
            )


def _wait_page(page: Page, origin: str) -> None:
    page.goto(origin, wait_until="domcontentloaded")
    page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)


# Poll gate: a fetch wrapper shared by every page of a context. While "hold" is on, /api/snapshot
# is answered locally from the last body already read, so no snapshot request can be in flight when
# the next document of the same context starts (such a request is aborted by that navigation and
# reported as a candidate). Nothing is removed from the app: only request timing is ordered.
_POLL_GATE_JS = """() => {
  if (window.__nmConsentRace) return;
  const originalFetch = window.fetch.bind(window);
  const state = {post: null, snapshots: [], hold: false, inFlight: 0, lastText: null};
  window.__nmConsentRace = state;
  window.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === 'string' ? input : input.url, window.location.href);
    const method = String(
      init.method || (input instanceof Request ? input.method : 'GET')
    ).toUpperCase();
    const startedAt = performance.now();
    const isSnapshot = method === 'GET' && url.pathname === '/api/snapshot';
    if (isSnapshot && state.hold && state.lastText !== null) {
      return new Response(state.lastText, {
        status: 200,
        headers: {'Content-Type': 'application/json'}
      });
    }
    if (method === 'POST' && url.pathname === '/api/consent') {
      let payload = {};
      try { payload = JSON.parse(init.body || '{}'); } catch {}
      state.post = {
        startedAt,
        completedAt: null,
        status: null,
        source: payload.source,
        enabled: payload.enabled
      };
    }
    let response;
    if (isSnapshot) state.inFlight += 1;
    try {
      response = await originalFetch(input, init);
      if (isSnapshot) {
        // Read the whole body here, then hand the app an in-memory copy.
        const text = await response.text();
        const data = JSON.parse(text);
        if (response.ok) state.lastText = text;
        state.snapshots.push({
          startedAt,
          completedAt: performance.now(),
          status: response.status,
          consent: data.sources?.claude?.consent
        });
        response = new Response(text, {
          status: response.status,
          statusText: response.statusText,
          headers: response.headers
        });
      }
    } finally {
      if (isSnapshot) state.inFlight -= 1;
    }
    if (method === 'POST' && url.pathname === '/api/consent' && state.post) {
      state.post.status = response.status;
      state.post.completedAt = performance.now();
    }
    return response;
  };
}"""
_POLL_HOLD_ON_JS = "() => { if (window.__nmConsentRace) window.__nmConsentRace.hold = true; }"
_POLL_HOLD_OFF_JS = "() => { if (window.__nmConsentRace) window.__nmConsentRace.hold = false; }"
_POLL_IDLE_JS = "() => !window.__nmConsentRace || window.__nmConsentRace.inFlight === 0"
_DOMCONTENT = "domcontentloaded"


def _quiesced(context, action):
    """Run a navigation of this context with no snapshot poll in flight on any of its pages."""
    pages = [page for page in context.pages if not page.is_closed()]
    for page in pages:
        page.evaluate(_POLL_GATE_JS)
    for page in pages:
        page.evaluate(_POLL_HOLD_ON_JS)
    try:
        for page in pages:
            page.wait_for_function(_POLL_IDLE_JS, timeout=10_000)
        for page in pages:
            page.wait_for_load_state("networkidle", timeout=10_000)
        return action()
    finally:
        for page in pages:
            if page.is_closed():
                continue
            try:
                page.evaluate(_POLL_HOLD_OFF_JS)
            except Exception:  # the page was replaced by the navigation; nothing is held there
                pass


def _quiesced_wait_page(page: Page, url: str) -> None:
    _quiesced(page.context, lambda: _wait_page(page, url))


def _quiesced_reload(page: Page) -> None:
    _quiesced(page.context, lambda: page.reload(wait_until=_DOMCONTENT))


def _wait_until(predicate, label: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {label}")


def _assert_chart_sections(page: Page, report: dict, label: str, *, expect_series: bool) -> None:
    """Chart sections (charts.js): SVG presence, absence != zero, tooltips, theme palette."""
    if not expect_series:
        for section in ("#chart-daily", "#chart-donut", "#chart-hourly", "#chart-mix"):
            assert page.locator(f"{section} svg").count() == 0, section
        assert "indisponível" in page.locator("#chart-daily").inner_text()
        report["assertions"].append(
            f"{label}: no series -> chart sections show 'indisponível', zero SVG (absence != zero)"
        )
        return
    _wait_until(lambda: page.locator("#chart-daily svg.chart").count() == 1, f"{label} daily chart")
    assert page.locator("#chart-donut svg.donut").count() == 1
    assert page.locator("#chart-hourly svg.chart").count() == 1
    assert page.locator("#chart-mix svg.chart").count() == 1
    assert page.locator("#kpis .kpi").count() == 5
    assert page.locator("#chart-daily rect.seg").count() >= 1
    # Hours without evidence are drawn as unavailable markers, not as zero-height bars.
    assert page.locator("#chart-hourly rect.unavailable").count() >= 1
    tip = page.locator("#chart-hourly .chart-tip")
    bar = page.locator("#chart-hourly rect.seg").first
    bar.hover()
    _wait_until(lambda: tip.is_visible(), f"{label} hover tooltip")
    assert "tokens" in tip.inner_text()
    page.mouse.move(0, 0)
    # Bars are not keyboard stops (no focusable element inside the aria-hidden drawing); the same
    # values are in the accessible table, which keyboard and screen-reader users read instead.
    assert not bar.evaluate("el => el.hasAttribute('tabindex')"), "bar must not be focusable"
    hourly_table = page.locator("#chart-hourly table")
    assert hourly_table.count() == 1
    assert hourly_table.locator("tbody tr").count() == 24
    header_text = hourly_table.locator("thead").inner_text()
    assert "Hora" in header_text and "Tokens" in header_text, header_text
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    palette = "getComputedStyle(document.documentElement).getPropertyValue('--chart-1').trim()"
    previous_theme = page.evaluate("document.documentElement.dataset.theme")
    page.get_by_label("Tema").select_option("graphite")
    dark_color = page.evaluate(palette)
    page.get_by_label("Tema").select_option("light")
    light_color = page.evaluate(palette)
    page.get_by_label("Tema").select_option(previous_theme)
    assert dark_color and light_color and dark_color != light_color, (dark_color, light_color)
    report["assertions"].append(
        f"{label}: SVG daily/donut/hourly/mix present; KPIs 5; unavailable hours marked; "
        "hover tooltips; bars not focusable; values in accessible table; "
        "chart palette changes between themes"
    )


def _rows(page: Page) -> dict[str, list[str]]:
    result = {}
    for row in page.locator("#model-rows tr").all():
        cells = row.locator("td").all_text_contents()
        if cells and cells[0] and not cells[0].startswith(("Nenhuma contagem", "Autorize ")):
            result[cells[0]] = cells
    return result


def _contrast_audit(page: Page) -> dict:
    return page.evaluate(
        """() => {
          const luminance = (color) => {
            let values;
            if (color.startsWith('#')) {
              const hex = color.slice(1);
              const expanded = hex.length === 3 ? [...hex].map((v) => v + v).join('') : hex;
              values = [0, 2, 4].map((i) => parseInt(expanded.slice(i, i + 2), 16));
            } else {
              values = color.match(/[\\d.]+/g)?.slice(0, 3).map(Number);
            }
            if (!values || values.length !== 3) return null;
            const linear = values.map((v) => {
              const c = v / 255;
              return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
            });
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
          };
          const ratio = (fg, bg) => {
            const a = luminance(fg), b = luminance(bg);
            if (a === null || b === null) return null;
            return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
          };
          const root = getComputedStyle(document.documentElement);
          const pageBg = root.getPropertyValue('--page').trim();
          const surface = root.getPropertyValue('--surface').trim();
          const lede = getComputedStyle(document.querySelector('.lede')).color;
          const th = getComputedStyle(document.querySelector('th')).color;
          const status = getComputedStyle(document.querySelector('.status')).color;
          return {
            lede: ratio(lede, pageBg),
            tableHeader: ratio(th, surface),
            status: ratio(status, surface)
          };
        }"""
    )


_SERIES_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")
_SCROLL_OVERFLOW_JS = """
() => {
  const vw = window.innerWidth;
  const doc = document.documentElement;
  const violations = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('.sr-only')) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    if (r.right <= vw + 1) continue;
    // Overflow is allowed only inside a declared scroll container (table wrap, horizontal nav).
    let anc = el.parentElement;
    let declared = false;
    while (anc && anc !== document.body) {
      const cs = getComputedStyle(anc);
      if (/(auto|scroll|hidden)/.test(cs.overflowX) && anc.scrollWidth > anc.clientWidth) {
        declared = true;
        break;
      }
      anc = anc.parentElement;
    }
    if (!declared) {
      const cls = (el.getAttribute('class') || '').toString().slice(0, 40);
      violations.push(`${el.tagName.toLowerCase()}.${cls}@${Math.round(r.right)}`);
    }
  }
  return {
    viewport: vw,
    documentScrollWidth: doc.scrollWidth,
    documentClientWidth: doc.clientWidth,
    undeclaredViolationCount: violations.length,
    undeclaredViolations: violations.slice(0, 12),
  };
}
"""


def _synthetic_series_snapshot() -> dict:
    """Deterministic synthetic snapshot with filled 30-day series (no provider, no user data)."""
    now = datetime.now(UTC).replace(microsecond=0)

    def iso(value: datetime) -> str:
        return value.isoformat().replace("+00:00", "Z")

    def model_row(model: str, scale: float, index: int) -> dict:
        inp = int(scale * (1200 + 340 * index))
        out = int(scale * (480 + 150 * index))
        return {
            "model": model,
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_tokens": int(inp * 3.1),
            "cache_write_tokens": int(inp * 0.22),
            "calculated_input_tokens": inp,
            "calculated_output_tokens": out,
            "calculated_input_rows": 1,
            "calculated_output_rows": 1,
            "coverage_partial": False,
            "unknown_timestamp_rows": 0,
        }

    def history(seed: int, scale: float) -> dict:
        period_rows = {
            "today": [model_row(m, scale * (1 - 0.2 * i), i) for i, m in enumerate(_SERIES_MODELS)],
            "last_7_days": [
                model_row(m, scale * 6 * (1 - 0.15 * i), i) for i, m in enumerate(_SERIES_MODELS)
            ],
            "history": [
                model_row(m, scale * 24 * (1 - 0.1 * i), i) for i, m in enumerate(_SERIES_MODELS)
            ],
        }
        days = []
        for offset in range(30, 0, -1):
            day = (now - timedelta(days=offset - 1)).date().isoformat()
            wave = 0.55 + 0.45 * abs(((offset * 7 + seed) % 11) - 5) / 5
            days.append(
                {
                    "date": day,
                    "models": [
                        {
                            "model": m,
                            "input_tokens": int(9000 * wave * (0.6 + 0.25 * i)),
                            "output_tokens": int(3200 * wave * (0.6 + 0.25 * i)),
                            "cache_read_tokens": int(26000 * wave * (0.6 + 0.25 * i)),
                            "cache_write_tokens": int(1900 * wave * (0.6 + 0.25 * i)),
                        }
                        for i, m in enumerate(_SERIES_MODELS)
                    ],
                }
            )
        hourly = []
        for hour in range(24):
            peak = max(0.0, 1 - abs(hour - 15) / 9)
            value = 0.15 + peak * (1.0 + 0.2 * ((hour * 3 + seed) % 4))
            hourly.append(
                {
                    "hour": hour,
                    "input_tokens": int(2600 * value),
                    "output_tokens": int(900 * value),
                    "cache_read_tokens": int(7800 * value),
                    "cache_write_tokens": int(520 * value),
                }
            )
        totals_rows = period_rows["history"]
        return {
            "periods": {
                name: {
                    "models": rows,
                    "partial": False,
                    "coverage_partial": False,
                    "range_is_complete": False,
                    "boundary_start_local": None,
                    "boundary_end_local": None,
                    "observed_start": None,
                    "observed_end": None,
                }
                for name, rows in period_rows.items()
            },
            "models": totals_rows,
            "totals": {
                "input_tokens": sum(r["input_tokens"] for r in totals_rows),
                "output_tokens": sum(r["output_tokens"] for r in totals_rows),
                "calculated_input_tokens": sum(r["calculated_input_tokens"] for r in totals_rows),
                "calculated_output_tokens": sum(r["calculated_output_tokens"] for r in totals_rows),
            },
            "series": {
                "days": days,
                "top_models": list(_SERIES_MODELS),
                "other_model": None,
                "hourly_today": hourly,
                "window_days": 30,
            },
        }

    def source(status: str, consent: bool, quotas: list, history_block: dict | None) -> dict:
        base = {
            "status": status,
            "status_label": "Dados disponíveis" if status == "available" else "Desconhecido",
            "consent": consent,
            "installed": status == "available",
            "auth_status": "Autenticado" if status == "available" else "unknown",
            "discovery_status": "available" if status == "available" else "unknown",
            "version": None,
            "observed_at": iso(now - timedelta(minutes=2)) if status == "available" else None,
            "quotas": quotas,
            "buckets": [],
            "models": [],
            "periods": {},
            "totals": {
                "input_tokens": None,
                "output_tokens": None,
                "calculated_input_tokens": None,
                "calculated_output_tokens": None,
            },
            "coverage_partial": False,
            "identity_known": status == "available",
        }
        if history_block is not None:
            base.update(history_block)
        return base

    def quota(label: str, percent: int, hours: float) -> dict:
        return {
            "label": label,
            "percent": percent,
            "used_percent": percent,
            "reset_at": iso(now + timedelta(hours=hours)),
            "reset_state": "valid",
        }

    return {
        "sources": {
            "claude": source(
                "available", True, [quota("5 horas", 58, 2.5), quota("7 dias", 31, 70)], None
            ),
            "codex": source(
                "available", True, [quota("Principal", 23, 3.2), quota("Secundária", 64, 96)], None
            ),
            "antigravity_cli": source("unknown", False, [], None),
            "claude_history": source("available", True, [], history(3, 1.0)),
            "codex_history": source("available", True, [], history(8, 0.7)),
            "antigravity": source("unknown", False, [], None),
        }
    }


def _series_layout_gate(browser, origin: str, report: dict) -> None:
    """Overflow gate with filled series: themes x viewports x CSS zoom/DPR 1, 1.5, 2.

    Series charts used to leave a page-wide horizontal scroll (1720 px on a 1440 px viewport)
    through the screen-reader table of the charts. This gate fails if that returns.
    """
    snapshot_body = json.dumps(_synthetic_series_snapshot())
    for theme in THEMES:
        for target_width, target_height in VIEWPORTS:
            for zoom in DPRS:
                width = round(target_width / zoom)
                height = round(target_height / zoom)
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=zoom,
                )
                report["series_layout_contexts_created"] += 1
                try:
                    context.set_default_timeout(15_000)
                    context.set_default_navigation_timeout(15_000)
                    page = context.new_page()
                    page.route(
                        "**/api/snapshot*",
                        lambda route, *_args: route.fulfill(
                            status=200, content_type="application/json", body=snapshot_body
                        ),
                    )
                    _quiesced_wait_page(page, origin)
                    page.get_by_label("Tema").select_option(theme)
                    _quiesced_reload(page)
                    page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                    page.get_by_text("Consumo por modelo", exact=True).first.click()
                    history_select = page.locator("select").filter(
                        has=page.locator("option", has_text="Claude")
                    )
                    claude_option = next(
                        text
                        for text in history_select.first.locator("option").all_inner_texts()
                        if "Claude" in text
                    )
                    history_select.first.select_option(label=claude_option)
                    page.get_by_text("Visão geral", exact=True).first.click()
                    page.evaluate(
                        "zoom => { document.documentElement.style.zoom = String(zoom); }", zoom
                    )
                    page.locator("#chart-daily svg").first.wait_for(timeout=6000)
                    # Accessibility: each chart host is a named figure whose data table is in the
                    # accessibility tree, and the drawing itself is hidden from assistive tech.
                    for chart_id in ("chart-daily", "chart-donut", "chart-hourly", "chart-mix"):
                        host = page.locator(f"#{chart_id}")
                        assert host.get_attribute("role") == "figure", chart_id
                        assert host.get_attribute("aria-label"), chart_id
                        assert host.get_by_role("table").count() == 1, (chart_id, theme, zoom)
                        assert host.locator("svg").first.get_attribute("aria-hidden") == "true", (
                            chart_id
                        )
                        assert host.get_by_role("table").evaluate(
                            "el => !el.closest('[aria-hidden=\"true\"]')"
                        ), chart_id
                    # Nothing focusable may live inside aria-hidden content (no focus traps or
                    # invisible tab stops); the sr-only tables stay reachable for assistive tech.
                    focusable_in_hidden = page.evaluate(
                        """() => [...document.querySelectorAll('[aria-hidden="true"] *')].filter(
                          (el) => el.matches(
                            '[tabindex]:not([tabindex="-1"]), a[href], button, input, ' +
                            'select, textarea'
                          )
                        ).length"""
                    )
                    assert focusable_in_hidden == 0, (theme, zoom, focusable_in_hidden)
                    measured = page.evaluate(_SCROLL_OVERFLOW_JS)
                    dpr = page.evaluate("devicePixelRatio")
                    document_overflow = max(
                        0, measured["documentScrollWidth"] - measured["documentClientWidth"]
                    )
                    _assert_horizontal_overflow(
                        document_overflow,
                        measurement="document",
                        css_zoom=zoom,
                        dpr=dpr,
                        diagnostics=measured,
                    )
                    if measured["undeclaredViolationCount"]:
                        raise AssertionError(
                            {
                                "theme": theme,
                                "viewport": [target_width, target_height],
                                "zoom": zoom,
                                **measured,
                            }
                        )
                    report["series_layout_gate"].append(
                        {
                            "theme": theme,
                            "target_raster_px": [target_width, target_height],
                            "viewport_css_px": [width, height],
                            "css_zoom": zoom,
                            "dpr": dpr,
                            "document_overflow_px": document_overflow,
                            "undeclared_overflow_count": measured["undeclaredViolationCount"],
                        }
                    )
                finally:
                    try:
                        context.close()
                    finally:
                        report["series_layout_contexts_closed"] += 1
    report["assertions"].append(
        "series layout overflow gate: 3 themes x 2 viewports x CSS zoom/DPR 1, 1.5, 2; "
        "document overflow within allowance; no undeclared overflowing element"
    )


def _agy_snapshot(now: datetime, *, expired: bool) -> dict:
    """Synthetic public snapshot for the Antigravity card only; no agy process involved."""

    def iso(value: datetime) -> str:
        return value.isoformat().replace("+00:00", "Z")

    def empty(label: str, consent: bool = False) -> dict:
        return {
            "status": "unknown",
            "status_label": label,
            "consent": consent,
            "installed": None,
            "auth_status": "unknown",
            "discovery_status": "unknown",
            "version": None,
            "observed_at": None,
            "quotas": [],
            "buckets": [],
            "models": [],
            "periods": {},
            "totals": {
                "input_tokens": None,
                "output_tokens": None,
                "calculated_input_tokens": None,
                "calculated_output_tokens": None,
            },
            "coverage_partial": False,
            "identity_known": False,
        }

    agy = empty("Desconhecido", consent=True)
    agy["installed"] = True
    agy["discovery_status"] = "quota_supported"
    agy["version"] = "1.5.26"
    if expired:
        agy["status_label"] = "Quota expirada"
        agy["cli_quota_last_observed_at"] = iso(now - timedelta(minutes=35))
        agy["refresh_available"] = True
    else:
        agy.update(
            {
                "status": "available",
                "status_label": "Dados disponíveis",
                "observed_at": iso(now - timedelta(minutes=3)),
                "quotas": [
                    {
                        "label": "gemini-2.5-pro · 5h",
                        "percent": 40,
                        "used_percent": 40,
                        "reset_at": iso(now + timedelta(hours=2)),
                        "reset_state": "valid",
                    }
                ],
                "refresh_available": False,
                "cli_quota_last_observed_at": iso(now - timedelta(minutes=3)),
            }
        )
    return {
        "sources": {
            "claude": empty("Desconhecido"),
            "codex": empty("Desconhecido"),
            "antigravity_cli": empty("Desconhecido"),
            "claude_history": empty("Desconhecido"),
            "codex_history": empty("Desconhecido"),
            "antigravity": agy,
        }
    }


def _agy_card_gate(browser, origin: str, output_dir: Path, report: dict) -> None:
    """Antigravity card: valid explicit quota shows its age; expired quota shows the renewal action,
    keyboard-activatable, which POSTs /api/refresh with source antigravity (intercepted)."""
    now = datetime.now(UTC)
    current = {"body": json.dumps(_agy_snapshot(now, expired=False))}
    refresh_posts: list[dict] = []
    context = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
    try:
        context.set_default_timeout(15_000)
        page = context.new_page()
        page.route(
            "**/api/snapshot*",
            lambda route, *_args: route.fulfill(
                status=200, content_type="application/json", body=current["body"]
            ),
        )

        def on_refresh(route, request):
            refresh_posts.append(
                {
                    "method": request.method,
                    "body": request.post_data_json,
                    "csrf_header": bool(request.headers.get("x-neuralmeter-csrf")),
                }
            )
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"accepted": True, "outcomes": {"antigravity": "queued"}}),
            )

        page.route("**/api/refresh", on_refresh)
        seen_responses: list[str] = []
        page_errors: list[str] = []
        page.on("response", lambda r: seen_responses.append(f"{r.status} {urlsplit(r.url).path}"))
        page.on("pageerror", lambda exc: page_errors.append(str(exc)[:160]))
        _quiesced_wait_page(page, origin)
        card = page.locator('[data-source="antigravity"]')
        try:
            card.wait_for(timeout=6000)
        except PlaywrightTimeoutError as exc:
            raise AssertionError(
                {
                    "agy_card_not_visible": True,
                    "responses": seen_responses[-12:],
                    "page_errors": page_errors[:5],
                    "source_cards_html": page.locator("#source-cards").inner_html()[:300],
                }
            ) from exc
        _wait_until(lambda: "Atualizado há 3 min" in card.inner_text(), "agy valid age", 6.0)
        valid_text = card.inner_text()
        assert "Atualize para renovar" not in valid_text, valid_text
        assert card.get_by_role("button", name="Atualizar quota do agy").count() == 0
        valid_status = card.locator(".status")
        assert "stale" not in (valid_status.get_attribute("class") or ""), valid_status.evaluate(
            "el => el.className"
        )
        valid_color = valid_status.evaluate("el => getComputedStyle(el).color")
        assert "Fonte local detectada" in card.locator(".card-foot").inner_text()
        clipped = page.evaluate(
            "() => [...document.querySelectorAll('#source-cards .status')]"
            ".filter((el) => el.scrollWidth > el.clientWidth + 1).length"
        )
        assert clipped == 0, f"{clipped} status labels clipped horizontally"
        card.screenshot(path=str(output_dir / "agy-card-valid.png"))

        current["body"] = json.dumps(_agy_snapshot(now, expired=True))
        _quiesced_reload(page)
        card.wait_for(timeout=6000)
        _wait_until(lambda: "Quota expirada" in card.inner_text(), "agy expired label", 6.0)
        expired_text = card.inner_text()
        assert "Atualizado há 35 min · Atualize para renovar" in expired_text, expired_text
        expired_status = card.locator(".status")
        assert "stale" in (expired_status.get_attribute("class") or "")
        assert "Quota expirada" in expired_status.inner_text()
        assert expired_status.evaluate("el => getComputedStyle(el).color") != valid_color
        assert "Fonte local detectada" in card.locator(".card-foot").inner_text()
        assert "Instalação desconhecida" not in card.locator(".card-foot").inner_text()
        clipped_expired = page.evaluate(
            "() => [...document.querySelectorAll('#source-cards .status')]"
            ".filter((el) => el.scrollWidth > el.clientWidth + 1).length"
        )
        assert clipped_expired == 0, f"{clipped_expired} status labels clipped (expired)"
        button = card.get_by_role("button", name="Atualizar quota do agy")
        assert button.is_visible()
        assert button.evaluate("el => !el.disabled && el.tabIndex >= 0")
        card.screenshot(path=str(output_dir / "agy-card-expired.png"))
        button.focus()
        assert button.evaluate("el => el === document.activeElement")
        page.keyboard.press("Enter")
        _wait_until(lambda: len(refresh_posts) >= 1, "agy refresh POST", 6.0)
        post = refresh_posts[0]
        assert post["method"] == "POST", post
        assert post["body"] == {"source": "antigravity"}, post
        assert post["csrf_header"] is True, post
        # Reopened app: no remembered quota or observation time, but local discovery found the
        # executable. The footer comes from discovery; no quota value is shown from memory.
        reopened = _agy_snapshot(now, expired=True)
        agy_reopened = reopened["sources"]["antigravity"]
        agy_reopened.update(
            {
                "status": "unknown",
                "status_label": "Desconhecido",
                "quotas": [],
                "cli_quota_last_observed_at": None,
                "refresh_available": True,
            }
        )
        current["body"] = json.dumps(reopened)
        _quiesced_reload(page)
        card.wait_for(timeout=6000)
        _wait_until(
            lambda: "Fonte local detectada" in card.locator(".card-foot").inner_text(),
            "agy reopened footer from discovery",
            6.0,
        )
        reopened_text = card.inner_text()
        assert "Instalação desconhecida" not in card.locator(".card-foot").inner_text()
        assert "40%" not in reopened_text, reopened_text
        assert "gemini-2.5-pro" not in reopened_text, reopened_text
        report["agy_card_gate"] = {
            "valid_age_visible": True,
            "expired_label_visible": True,
            "renewal_button_keyboard_activated": True,
            "refresh_post": {"method": post["method"], "body": post["body"]},
            "screenshots": ["agy-card-valid.png", "agy-card-expired.png"],
        }
        report["assertions"].append(
            "Antigravity card: valid explicit quota shows age; expired quota shows label and a "
            "keyboard-activated renewal POST with source antigravity (no agy process)"
        )
    finally:
        context.close()


def _source_display_gate(browser, output_dir: Path, report: dict) -> None:
    """Visual source display: hiding never changes consent, readers or stored data.

    Real LocalDashboard on a temporary settings file, no consent granted (no provider reads).
    Checks: card/history/empty-state behavior, both toggle locations in sync, persistence after
    reload, consent unchanged, no external requests, and no horizontal overflow at the zoom/DPR
    matrix (CSS zoom via documentElement.style.zoom; not browser-toolbar zoom).
    """
    data_dir = output_dir / "display-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    settings_file = data_dir / "settings.json"
    dashboard = LocalDashboard(port=0, data_dir=data_dir)
    dashboard.start(open_browser=False)
    origin = dashboard.url
    external: list[str] = []
    overflow_log: list[dict] = []
    try:
        consent_before = dashboard.service.get_snapshot()["sources"]["codex"]["consent"]
        flags_before = {
            key: dashboard.service.settings.get(key)
            for key in ("claude_cli_enabled", "codex_cli_enabled", "antigravity_auto_enabled")
        }

        def measure(page, zoom: float, dpr: float, label: str) -> None:
            dims = page.evaluate(
                """() => {
                  const d = document.documentElement;
                  return { documentWidth: d.scrollWidth, documentClientWidth: d.clientWidth,
                           cssZoom: getComputedStyle(d).zoom };
                }"""
            )
            overflow = max(0, dims["documentWidth"] - dims["documentClientWidth"])
            overflow_log.append({"label": label, "zoom": zoom, "overflow_px": overflow, **dims})
            _assert_horizontal_overflow(
                overflow,
                measurement="document",
                css_zoom=zoom,
                dpr=dpr,
                diagnostics=dims,
            )

        def card_count(page) -> int:
            return page.locator("#source-cards > *").count()

        def theme_box(page, provider: str):
            return page.locator(f"fieldset.display-control [data-display='{provider}']")

        def consent_row_box(page, provider: str):
            return page.locator(f"#consent-controls input[data-display='{provider}']")

        def run_combo(zoom: float, target_w: int, target_h: int) -> None:
            context = browser.new_context(
                viewport={"width": round(target_w / zoom), "height": round(target_h / zoom)},
                device_scale_factor=zoom,
            )
            try:
                context.set_default_timeout(15_000)
                page = context.new_page()
                page.on(
                    "request",
                    lambda r: external.append(r.url) if not r.url.startswith(origin) else None,
                )
                _quiesced_wait_page(page, origin)
                page.evaluate(
                    "zoom => { document.documentElement.style.zoom = String(zoom); }", zoom
                )
                page.wait_for_selector("fieldset.display-control [data-display='codex']")
                _wait_until(lambda: card_count(page) == 3, "three cards shown", 6.0)
                tag = str(zoom).replace(".", "_")
                measure(page, zoom, zoom, f"all-shown-z{tag}")

                theme_box(page, "codex").uncheck()
                _wait_until(lambda: card_count(page) == 2, "codex hidden: two cards", 6.0)
                _wait_until(
                    lambda: not consent_row_box(page, "codex").is_checked(),
                    "consent-row mirror off",
                    6.0,
                )
                assert page.locator("#source-cards [data-source='codex']").count() == 0
                assert page.locator("#history-source option[value='codex_history']").evaluate(
                    "el => el.disabled"
                )
                assert page.locator("#history-source").input_value() != "codex_history"
                measure(page, zoom, zoom, f"codex-hidden-z{tag}")
                if zoom == 1:
                    page.screenshot(path=str(output_dir / "dashboard-codex-hidden.png"))
                    page.locator("fieldset.display-control").screenshot(
                        path=str(output_dir / "dashboard-display-group.png")
                    )

                theme_box(page, "claude").uncheck()
                theme_box(page, "antigravity").uncheck()
                _wait_until(
                    lambda: "Nenhuma fonte exibida" in page.locator("#source-cards").inner_text(),
                    "all hidden: empty state",
                    6.0,
                )
                empty_text = page.locator("#source-cards").inner_text()
                assert "Nenhuma fonte exibida" in empty_text, empty_text
                choose = page.get_by_role("button", name="Escolher fontes exibidas")
                assert choose.is_visible()
                assert page.locator("#charts").is_hidden()
                assert page.locator("#models").is_hidden()
                measure(page, zoom, zoom, f"all-hidden-z{tag}")
                if zoom == 1:
                    page.screenshot(path=str(output_dir / "dashboard-all-hidden.png"))
                choose.click()
                assert page.evaluate("document.activeElement.dataset.display") == "claude"

                # Reverse via the consent-row mirror (second toggle location).
                consent_row_box(page, "claude").check()
                _wait_until(
                    lambda: (
                        theme_box(page, "claude").is_checked()
                        and "Nenhuma fonte exibida"
                        not in page.locator("#source-cards").inner_text()
                    ),
                    "claude back via mirror",
                    6.0,
                )
                _wait_until(lambda: card_count(page) == 1, "only claude card", 6.0)
                assert theme_box(page, "claude").is_checked()
                for provider in ("codex", "antigravity"):
                    consent_row_box(page, provider).check()
                _wait_until(lambda: card_count(page) == 3, "all shown again", 6.0)
                measure(page, zoom, zoom, f"restored-z{tag}")
                if zoom == 1:
                    _quiesced_reload(page)
                    page.wait_for_selector("fieldset.display-control [data-display='codex']")
                    _wait_until(lambda: card_count(page) == 3, "restored after reload", 6.0)

                # Persistence: hide codex, reload, still hidden; then restore for next zoom.
                theme_box(page, "codex").uncheck()
                _wait_until(lambda: card_count(page) == 2, "codex hidden before reload", 6.0)
                _quiesced_reload(page)
                page.wait_for_selector("fieldset.display-control [data-display='codex']")
                _wait_until(lambda: card_count(page) == 2, "codex hidden after reload", 6.0)
                assert not theme_box(page, "codex").is_checked()
                assert not consent_row_box(page, "codex").is_checked()
                theme_box(page, "codex").check()
                _wait_until(lambda: card_count(page) == 3, "codex restored", 6.0)
            finally:
                context.close()

        for zoom, target_w, target_h in ((1, 1440, 900), (1.5, 1200, 900), (2, 800, 600)):
            run_combo(zoom, target_w, target_h)

        consent_after = dashboard.service.get_snapshot()["sources"]["codex"]["consent"]
        assert consent_after is consent_before is False
        flags_after = {
            key: dashboard.service.settings.get(key)
            for key in ("claude_cli_enabled", "codex_cli_enabled", "antigravity_auto_enabled")
        }
        assert flags_after == flags_before, (flags_before, flags_after)
        saved = json.loads(settings_file.read_text(encoding="utf-8"))
        assert saved["displayed_sources"] == {"claude": True, "codex": True, "antigravity": True}
        assert not external, external[:5]
        report["source_display_gate"] = {
            "cards_three_to_two": True,
            "history_option_disabled_when_codex_hidden": True,
            "both_toggles_synced": True,
            "empty_state_with_action": True,
            "persisted_after_reload": True,
            "consent_unchanged": consent_after is False,
            "external_requests": len(external),
            "overflow": overflow_log,
            "screenshots": [
                "dashboard-codex-hidden.png",
                "dashboard-display-group.png",
                "dashboard-all-hidden.png",
            ],
            "css_zoom_not_toolbar_zoom": True,
        }
        report["assertions"].append(
            "source display: hide Codex cards 3->2 with history option disabled; toggles in "
            "Configurações and consent rows synced; persists after reload; empty state action; "
            "consent/flags unchanged; no external requests; no overflow at CSS zoom 1/1.5/2"
        )
    finally:
        dashboard.close()


def main(argv: list[str] | None = None) -> int:
    global SOURCE_MANIFEST_PATH, SOURCE_MANIFEST_SHA256
    if os.name == "nt" and hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _raise_on_console_break)
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    output_dir = args.artifact_dir or (
        Path.home() / "AppData" / "Local" / "Temp" / "opencode" / f"web-preview-B-{stamp}"
    )
    output_dir.mkdir(parents=True, exist_ok=False)
    screenshots: list[dict] = []
    report = {
        "run_id": uuid.uuid4().hex,
        "created_at_utc": datetime.now(UTC).isoformat(),
        "fixture_mode": ("synthetic temp settings/transcript; no provider or user-profile access"),
        "browser_profile": "ephemeral Playwright context; not personal Chrome profile",
        "scale_method": (
            "Inject documentElement.style.zoom; CSS zoom is not browser-toolbar zoom or "
            "physical Windows DPI; CSS viewport reduced by scale and DPR selected for target raster"
        ),
        "screenshots": screenshots,
        "requests": [],
        "responses": [],
        "request_finished_events": [],
        "request_failed_events": [],
        "phase_transitions": [],
        "active_phase": None,
        "bad_responses": [],
        "expected_api_rejections": [],
        "consent_poll_race_cases": [],
        "expected_console_rejections": [],
        "expected_console_candidates": [],
        "expect_consent_rejection": False,
        "expected_consent_request_id": None,
        "external_requests": [],
        "failed_requests": [],
        "expected_lifecycle_aborts": [],
        "lifecycle_abort_candidates": [],
        "page_errors": [],
        "console_messages": [],
        "privacy_leaks": [],
        "assertions": [],
        "browser_process_pid": None,
        "browser_process_exit_code": None,
        "browser_process_joined": False,
        "playwright_driver_pid": None,
        "playwright_driver_exit_code": None,
        "playwright_driver_joined": False,
        "browser_context_closed": False,
        "browser_disconnected": False,
        "browser_context_close_call_succeeded": False,
        "browser_close_call_succeeded": False,
        "playwright_manager_stopped": False,
        "matrix_contexts_created": 0,
        "matrix_contexts_closed": 0,
        "matrix_context_close_errors": [],
        "series_layout_contexts_created": 0,
        "series_layout_contexts_closed": 0,
        "series_layout_gate": [],
        "main_context_id": None,
        "owned_contexts": {},
        "dashboard_server_close": {
            "close_started_phase": None,
            "close_started_at_utc": None,
            "close_started_monotonic": None,
            "close_call_succeeded": False,
        },
        "dashboard_server_joined": False,
        "dashboard_close_call_succeeded": False,
        "owned_workers_joined": False,
        "identity_monitor_joined": False,
    }
    _verify_horizontal_overflow_gate_contract()
    report["assertions"].append(
        "overflow gate: 0 allowed; 1 px only at document/shell/main CSS zoom/DPR 1.5; >1 rejected"
    )
    manifest_path = output_dir / "preview-manifest.json"
    progress_path = output_dir / "e2e-progress.json"
    manifest_value = os.environ.get("NEURALMETER_SOURCE_SNAPSHOT_PATH")
    manifest_hash = os.environ.get("NEURALMETER_SOURCE_SNAPSHOT_SHA256")
    try:
        if not manifest_value or not manifest_hash:
            raise AssertionError("source snapshot manifest path and SHA-256 are required")
        SOURCE_MANIFEST_PATH = Path(manifest_value).resolve(strict=True)
        SOURCE_MANIFEST_SHA256 = manifest_hash.casefold()
        pre_snapshot = _verify_source_snapshot()
        report.update(
            source_file_manifest_path=pre_snapshot["manifest_path"],
            source_file_manifest_sha256=pre_snapshot["manifest_sha256"],
            source_file_manifest_file_count=pre_snapshot["file_count"],
            source_file_manifest_verified_before_e2e=True,
            source_snapshot_pre_e2e=pre_snapshot,
        )
        SCREENSHOT_CONTEXT.update(
            {
                "source_file_manifest_path": pre_snapshot["manifest_path"],
                "source_file_manifest_sha256": pre_snapshot["manifest_sha256"],
                "source_file_manifest_verified_before_e2e": True,
            }
        )
    except (AssertionError, AttributeError, OSError, TypeError, ValueError) as exc:
        report.update(
            status="FAIL",
            phase="source_snapshot_validation",
            source_file_manifest_path=manifest_value,
            source_file_manifest_sha256=manifest_hash,
            source_file_manifest_error=repr(exc),
        )
        manifest_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Browser E2E: FAIL | source snapshot binding invalid | {repr(exc)}")
        return 2

    def mark_phase(phase: str) -> None:
        now = datetime.now(UTC).isoformat()
        current_transition = (
            report["phase_transitions"][-1] if report["phase_transitions"] else None
        )
        if current_transition is not None and current_transition["ended_at_utc"] is None:
            current_transition["ended_at_utc"] = now
        report["phase_transitions"].append(
            {"phase": phase, "started_at_utc": now, "ended_at_utc": None}
        )
        report["active_phase"] = phase
        if phase.endswith(("_cleanup_started", "_cleanup_complete")):
            report.setdefault("phase_before_cleanup", report.get("phase"))
            report["cleanup_phase"] = phase
        else:
            report["phase"] = phase
        progress = {
            "phase": report.get("phase"),
            "phase_before_cleanup": report.get("phase_before_cleanup"),
            "cleanup_phase": report.get("cleanup_phase"),
            "active_phase": phase,
            "updated_at_utc": now,
            "assertion_count": len(report["assertions"]),
            "screenshot_count": len(screenshots),
            "request_count": len(report["requests"]),
        }
        try:
            progress_path.write_text(json.dumps(progress, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            report["progress_write_error"] = repr(exc)

    mark_phase("initializing")

    def preserve_partial_manifest() -> None:
        if manifest_path.exists():
            return
        report.setdefault("status", "INCOMPLETE")
        report.setdefault("phase", "unknown")
        report["screenshot_count"] = len(screenshots)
        report["network_external_count"] = len(report["external_requests"])
        report["expected_lifecycle_abort_count"] = len(report["expected_lifecycle_aborts"])
        report["page_error_count"] = len(report["page_errors"])
        report["console_warning_or_error_count"] = len(report["console_messages"])
        report["source_read_counts"] = dict(call_counts)
        report["identity_probe_counts"] = dict(probe_counts)
        current_dashboard = dashboard_ref[0]
        if current_dashboard is not None:
            state = current_dashboard.service.get_snapshot()["sources"]
            report["debug_source_states"] = {
                name: {
                    "enabled": worker.enabled,
                    "generation": worker.generation,
                    "refresh_requested": worker.refresh_requested,
                    "cooldown_active": worker.rate_limited_until > fixture_clock[0],
                    "consent": bool(state[name]["consent"]),
                    "status": state[name]["status"],
                    "quota_count": len(state[name]["quotas"]),
                }
                for name, worker in current_dashboard.service.workers.items()
            }
        manifest_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    atexit.register(preserve_partial_manifest)
    original_readers = _SourceService.__dict__["_readers"]
    original_identity_readers = _SourceService.__dict__["_identity_readers"]
    browser = None
    context = None
    matrix_contexts = []
    correlator = None
    main_context_id = None
    playwright_manager = None
    browser_process_handle = None
    driver_process_handle = None
    fixture_lock = threading.RLock()
    call_counts = {
        "claude": 0,
        "codex": 0,
        "antigravity_cli_quota": 0,
        "antigravity_quota": 0,
        "antigravity_cli": 0,
        "claude_history": 0,
        "codex_history": 0,
    }
    probe_counts = {"claude": 0, "codex": 0}
    probe_thread_counts: dict[str, dict[str, int]] = {"claude": {}, "codex": {}}
    fixture_clock = [time.monotonic()]
    dashboard_ref = [None]
    identities = {"claude": "a" * 64, "codex": "c" * 64}
    claude_mode = {"reset": "future"}
    agy_quota_value = {"used_percent": 0, "reset_at": None}
    first_claude_rate_limit = {"pending": True}
    barriers = {
        source: {"next": False, "entered": threading.Event(), "release": threading.Event()}
        for source in call_counts
    }
    consent_failure_gate = {
        "hold": False,
        "entered": threading.Event(),
        "release": threading.Event(),
    }
    original_service_set_consent = None
    private_values = (
        PRIVATE_FIXTURE,
        "synthetic-private-tool-args-sentinel",
        "synthetic-private-path",
    )

    with TemporaryDirectory(prefix="neuralmeter-browser-B-") as temporary:
        root = Path(temporary)
        data_dir = root / "settings"
        data_dir.mkdir()
        (data_dir / "settings.json").write_text(
            json.dumps(
                {
                    "unrelated_legacy_setting": "preserve-me",
                    "claude_cli_enabled": False,
                    "codex_cli_enabled": False,
                    "antigravity_auto_enabled": False,
                    "antigravity_enabled": False,
                    "antigravity_cli_usage_enabled": False,
                    "claude_cli_usage_enabled": False,
                    "codex_cli_usage_enabled": False,
                }
            ),
            encoding="utf-8",
        )
        history_root = root / "synthetic-antigravity-history"
        claude_history_root = root / "synthetic-claude-history" / "projects"
        codex_history_root = root / "synthetic-codex-history" / "sessions"
        history_file = (
            history_root / "session-001" / ".system_generated" / "logs" / "transcript.jsonl"
        )
        history_root.mkdir(parents=True)

        def write_history(version: str) -> None:
            now = datetime.now(UTC)
            flash_output = 17 if version == "A" else 99
            rows = [
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-2.5-flash",
                    "input_tokens": 0,
                    "output_tokens": flash_output,
                    "cache_read_tokens": 3,
                    "cache_write_tokens": 6,
                    "timestamp": now.isoformat(),
                },
                {
                    "type": "USER_INPUT",
                    "model": "gemini-2.5-pro",
                    "content": PRIVATE_FIXTURE,
                    "timestamp": now.isoformat(),
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-2.0-flash",
                    "thinking": "synthetic derived output",
                    "tool_calls": [{"args": {"query": "synthetic-private-tool-args-sentinel"}}],
                    "timestamp": now.isoformat(),
                },
            ]
            history_file.parent.mkdir(parents=True, exist_ok=True)
            history_file.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8",
            )

        write_history("A")
        now = datetime.now(UTC)
        claude_history_file = claude_history_root / "project-a" / "session-a.jsonl"
        claude_history_file.parent.mkdir(parents=True, exist_ok=True)
        claude_history_file.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": "synthetic-claude-row",
                    "requestId": "synthetic-claude-request",
                    "timestamp": now.isoformat(),
                    "message": {
                        "id": "synthetic-claude-message",
                        "model": "claude-sonnet-4-5",
                        "usage": {
                            "input_tokens": 12,
                            "output_tokens": 7,
                            "cache_read_input_tokens": 3,
                            "cache_creation_input_tokens": 2,
                        },
                        "content": PRIVATE_FIXTURE,
                    },
                    "toolUseResult": {"text": "synthetic-private-tool-args-sentinel"},
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        codex_history_file = (
            codex_history_root / now.strftime("%Y/%m/%d") / "rollout-synthetic.jsonl"
        )
        codex_history_file.parent.mkdir(parents=True, exist_ok=True)
        codex_history_rows = [
            {
                "type": "session_meta",
                "timestamp": now.isoformat(),
                "payload": {"id": "synthetic-codex-session", "cwd": "synthetic-private-path"},
            },
            {
                "type": "turn_context",
                "timestamp": now.isoformat(),
                "payload": {"model": "gpt-6.1-sol", "cwd": "synthetic-private-path"},
            },
            {
                "type": "event_msg",
                "timestamp": now.isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 20,
                            "cached_input_tokens": 5,
                            "output_tokens": 8,
                            "reasoning_output_tokens": 2,
                            "total_tokens": 28,
                        },
                        "last_token_usage": {
                            "input_tokens": 900,
                            "cached_input_tokens": 900,
                            "output_tokens": 900,
                            "reasoning_output_tokens": 900,
                        },
                    },
                },
                "content": PRIVATE_FIXTURE,
            },
        ]
        codex_history_file.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in codex_history_rows),
            encoding="utf-8",
        )
        codex_fixture_dir = codex_history_file.parent

        def write_codex_copy(path, session_id, model, timestamp, input_tokens, output_tokens):
            usage = {
                "input_tokens": input_tokens,
                "cached_input_tokens": 0,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": 0,
                "total_tokens": input_tokens + output_tokens,
            }
            rows = [
                {
                    "type": "session_meta",
                    "timestamp": timestamp.isoformat(),
                    "payload": {"id": session_id},
                },
                {
                    "type": "turn_context",
                    "timestamp": timestamp.isoformat(),
                    "payload": {"model": model},
                },
                {
                    "type": "event_msg",
                    "timestamp": timestamp.isoformat(),
                    "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
                },
            ]
            path.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                encoding="utf-8",
            )

        write_codex_copy(
            codex_fixture_dir / "rollout-conflict-a.jsonl",
            "synthetic-conflict-session",
            "gpt-6.1-sol",
            now,
            40,
            12,
        )
        write_codex_copy(
            codex_fixture_dir / "rollout-conflict-b.jsonl",
            "synthetic-conflict-session",
            "gpt-5.1",
            now - timedelta(days=8),
            90,
            9,
        )
        write_codex_copy(
            codex_fixture_dir / "rollout-unknown-independent.jsonl",
            "synthetic-independent-session",
            "synthetic-nonpublic-model",
            now,
            7,
            3,
        )
        mark_phase("synthetic_fixtures_ready")

        def maybe_block(source: str, result):
            barrier = barriers[source]
            with fixture_lock:
                should_block = barrier["next"]
                if should_block:
                    barrier["next"] = False
                    barrier["entered"].clear()
                    barrier["release"].clear()
            if should_block:
                barrier["entered"].set()
                if not barrier["release"].wait(8):
                    raise TimeoutError("synthetic E2E barrier timed out")
            return result

        def claude_reader(_cancel):
            with fixture_lock:
                call_counts["claude"] += 1
                identity = identities["claude"]
                mode = claude_mode["reset"]
                use_rate_limit = first_claude_rate_limit["pending"]
                if use_rate_limit:
                    first_claude_rate_limit["pending"] = False
            if use_rate_limit:
                result = CliSnapshot("rate_limited", retry_after=60, identity=identity)
            else:
                current = datetime.now(UTC)
                five_reset = {
                    "future": current + timedelta(hours=2),
                    "missing": None,
                    "expired": current - timedelta(minutes=1),
                    "zero": None,
                }[mode]
                five_quota = (
                    QuotaWindow(0, None, "absent")
                    if mode == "zero"
                    else QuotaWindow(81 if identity == "b" * 64 else 42, five_reset)
                )
                result = CliSnapshot(
                    "available",
                    five_quota,
                    QuotaWindow(65, None),
                    current,
                    identity=identity,
                    auth_status="authenticated",
                )
            return maybe_block("claude", result)

        def codex_reader(_cancel):
            with fixture_lock:
                call_counts["codex"] += 1
            now = datetime.now(UTC)
            result = type(
                "SyntheticCodex",
                (),
                {
                    "status": "available",
                    "windows": (
                        CodexWindow("primary", 23, now + timedelta(hours=3)),
                        CodexWindow("secondary", 0, None),
                    ),
                    "observed_at": now,
                    "retry_after": None,
                    "identity": "d" * 64,
                    "local_identity": identities["codex"],
                    "coverage_partial": False,
                },
            )()
            return maybe_block("codex", result)

        def antigravity_quota_reader(_cancel):
            with fixture_lock:
                call_counts["antigravity_quota"] += 1
            return None

        def antigravity_cli_quota_reader(_cancel):
            with fixture_lock:
                call_counts["antigravity_cli_quota"] += 1
                used_percent = agy_quota_value["used_percent"]
                reset_at = agy_quota_value["reset_at"]
            now = datetime.now(UTC)
            return SimpleNamespace(
                status="available",
                buckets=(
                    SimpleNamespace(
                        bucket_id="synthetic-agy",
                        model="gemini-2.5-pro",
                        window="5h",
                        used_percent=used_percent,
                        reset_at=reset_at,
                        reset_state="valid" if reset_at is not None else "absent",
                    ),
                ),
                observed_at=now,
                identity=None,
                coverage_partial=False,
                retry_after=None,
            )

        def agy_reader(cancel_event):
            with fixture_lock:
                call_counts["antigravity_cli"] += 1
            now = datetime.now(UTC)
            result = read_antigravity_usage(
                consent_granted=True,
                roots=(history_root,),
                cancel_event=cancel_event,
                max_seconds=2,
                now=now,
                timezone=UTC,
            )
            return maybe_block("antigravity_cli", result)

        def claude_history_reader(cancel_event):
            with fixture_lock:
                call_counts["claude_history"] += 1
            result = read_claude_history(
                consent_granted=True,
                roots=(claude_history_root,),
                cancel_event=cancel_event,
                max_seconds=2,
                now=datetime.now(UTC),
                timezone=UTC,
            )
            return maybe_block("claude_history", result)

        def codex_history_reader(cancel_event):
            with fixture_lock:
                call_counts["codex_history"] += 1
            result = read_codex_history(
                consent_granted=True,
                roots=(codex_history_root,),
                cancel_event=cancel_event,
                max_seconds=2,
                now=datetime.now(UTC),
                timezone=UTC,
            )
            return maybe_block("codex_history", result)

        def fake_readers():
            return {
                "claude": claude_reader,
                "codex": codex_reader,
                "antigravity": antigravity_quota_reader,
                "antigravity_cli_quota": antigravity_cli_quota_reader,
                "antigravity_cli": agy_reader,
                "claude_history": claude_history_reader,
                "codex_history": codex_history_reader,
            }

        def fake_identity_readers():
            def probe(source):
                with fixture_lock:
                    probe_counts[source] += 1
                    thread = threading.current_thread().name
                    probe_thread_counts[source][thread] = (
                        probe_thread_counts[source].get(thread, 0) + 1
                    )
                    return identities[source]

            return {"claude": lambda: probe("claude"), "codex": lambda: probe("codex")}

        _SourceService._readers = staticmethod(fake_readers)
        _SourceService._identity_readers = staticmethod(fake_identity_readers)
        dashboard = LocalDashboard(port=0, data_dir=data_dir)
        dashboard_ref[0] = dashboard
        original_service_set_consent = dashboard.service.set_consent

        def held_consent_failure(source: str, enabled: bool) -> None:
            try:
                return original_service_set_consent(source, enabled)
            except OSError:
                if consent_failure_gate["hold"]:
                    consent_failure_gate["entered"].set()
                    if not consent_failure_gate["release"].wait(15):
                        raise TimeoutError("synthetic consent failure gate timed out") from None
                raise

        dashboard.service.set_consent = held_consent_failure
        dashboard.service.monotonic = lambda: fixture_clock[0]
        for worker in dashboard.service.workers.values():
            worker.monotonic = lambda: fixture_clock[0]

        def advance_source_read_floor(source: str) -> None:
            worker = dashboard.service.workers[source]
            with worker.condition:
                fixture_clock[0] = (
                    max(fixture_clock[0], worker.rate_limited_until, worker.next_read_at) + 0.01
                )

        dashboard.start(open_browser=False)
        mark_phase("dashboard_started")
        report["origin"] = dashboard.url.rstrip("/")
        report["base_commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True
        ).strip()
        SCREENSHOT_CONTEXT.update(
            {
                "source_base": report["base_commit"],
                "fixture_mode": report["fixture_mode"],
                "browser": "Playwright-bundled Chromium headless"
                if not os.environ.get("NM_E2E_CHANNEL")
                else f"Chromium headless (channel={os.environ['NM_E2E_CHANNEL']})",
                "e2e_run_id": report["run_id"],
                "source_file_manifest_sha256": SOURCE_MANIFEST_SHA256,
                "source_file_manifest_path": str(SOURCE_MANIFEST_PATH),
                "source_file_manifest_verified_before_e2e": True,
            }
        )
        report["fixture_paths"] = {
            "settings": str((data_dir / "settings.json").resolve()),
            "antigravity_transcript": str(history_file.resolve()),
        }
        report["settings_data_dir_is_temporary"] = str(data_dir).startswith(str(root))
        report["fixture_transcript_is_temporary"] = str(history_file).startswith(str(root))

        try:
            playwright_manager = sync_playwright()
            try:
                playwright = playwright_manager.start()
                mark_phase("playwright_started")
                driver_process = playwright_manager._client._transport._proc
                report["playwright_driver_pid"] = driver_process.pid
                driver_process_handle = _open_process_wait_handle(driver_process.pid)
                # Default: Playwright-bundled Chromium (no system Chrome extensions injected).
                # NM_E2E_CHANNEL=chrome reproduces the earlier system-Chrome run for comparison.
                channel = os.environ.get("NM_E2E_CHANNEL") or None
                browser = playwright.chromium.launch(
                    channel=channel,
                    headless=True,
                    args=["--disable-extensions"],
                )
                report["browser"] = (
                    f"Chromium headless (channel={channel})"
                    if channel
                    else "Playwright-bundled Chromium headless"
                )
                report["browser_version"] = browser.version
                browser.on("disconnected", lambda: report.__setitem__("browser_disconnected", True))
                browser_processes = browser.new_browser_cdp_session().send(
                    "SystemInfo.getProcessInfo"
                )["processInfo"]
                report["browser_process_pid"] = next(
                    item["id"] for item in browser_processes if item["type"] == "browser"
                )
                browser_process_handle = _open_process_wait_handle(report["browser_process_pid"])
                context = browser.new_context(
                    viewport={"width": 1440, "height": 900}, device_scale_factor=1
                )
                main_context_id = f"{report['run_id']}-ctx-main"
                report["main_context_id"] = main_context_id
                report["owned_contexts"][main_context_id] = {
                    "role": "main",
                    "close_started_phase": None,
                    "close_started_at_utc": None,
                    "close_started_monotonic": None,
                    "close_call_succeeded": False,
                    "closed_event": False,
                }
                correlator = _RequestCorrelator(report)
                context.set_default_timeout(15_000)
                context.set_default_navigation_timeout(15_000)
                context.on(
                    "close",
                    lambda *_args, context_id=main_context_id: _context_closed(report, context_id),
                )
                page = context.new_page()
                _instrument_page(
                    page,
                    report["origin"],
                    report,
                    private_values,
                    correlator,
                    main_context_id,
                )
                _quiesced_wait_page(page, dashboard.url)
                _fixture_overlay(page)
                mark_phase("initial_dashboard_ready")
                assert call_counts == dict.fromkeys(call_counts, 0)
                assert probe_counts == {"claude": 0, "codex": 0}
                assert "0%" not in page.locator("#source-cards").inner_text()
                initial_sources = page.evaluate(
                    """async () => (await (await fetch('/api/snapshot',
                      {credentials: 'same-origin'})).json()).sources"""
                )
                assert set(initial_sources) == set(SOURCE_LABELS) | {
                    "antigravity_cli",
                    "claude_history",
                    "codex_history",
                }
                _assert_source_cards(page)
                guide = page.locator("#source-guides")
                guide_urls = (
                    "https://code.claude.com/docs/en/quickstart",
                    "https://code.claude.com/docs/en/setup",
                    "https://code.claude.com/docs/en/authentication",
                    "https://developers.openai.com/codex/cli/",
                    "https://developers.openai.com/codex/auth/",
                    "https://antigravity.google/docs/getting-started/",
                    "https://antigravity.google/docs/install/",
                    "https://antigravity.google/docs/cli/commands/usage/",
                )
                for guide_url in guide_urls:
                    link = guide.locator(f'a[href="{guide_url}"]')
                    assert link.count() == 1
                    assert link.get_attribute("target") == "_blank"
                    assert set(link.get_attribute("rel").split()) == {
                        "noopener",
                        "noreferrer",
                    }
                assert "não envie prompt de teste" in guide.inner_text().lower()
                assert "auth/config internamente" in page.locator("#sources").inner_text()
                report["assertions"].append(
                    "manual Claude/Codex/Antigravity guides expose fixed HTTPS official links "
                    "without source I/O"
                )
                report["assertions"].append(
                    "opt-in off: no reader/probe; unknown never 0%; source IDs claude, codex, "
                    "antigravity map to 3 visible cards; CLI history remains separate"
                )
                with page.expect_response(
                    lambda response: response.url.endswith("/api/refresh"), timeout=5000
                ) as unauthorized_refresh:
                    page.get_by_role("button", name="Atualizar autorizadas").click()
                assert unauthorized_refresh.value.json() == {
                    "accepted": False,
                    "reason": "not_opted_in",
                }
                page.locator("#notice").get_by_text(
                    "Nenhuma fonte autorizada para atualizar."
                ).wait_for(timeout=3000)
                assert call_counts == dict.fromkeys(call_counts, 0)
                report["assertions"].append(
                    "refresh refusal distinguishes missing opt-in in API and UI without source I/O"
                )

                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                checkbox = page.get_by_label("Permitir consulta de quota oficial: Claude Code")
                assert not checkbox.is_checked()
                settings_file = data_dir / "settings.json"
                valid_settings_bytes = settings_file.read_bytes()
                invalid_optin_settings_bytes = (
                    b'{"unrelated_legacy_setting":"preserve-me",'
                    b'"claude_cli_enabled":false,"codex_cli_enabled":false,'
                    b'"antigravity_cli_usage_enabled":false,'
                    b'"claude_cli_usage_enabled":false,"codex_cli_usage_enabled":false,'
                    b'"hud_pos":"not-a-coordinate-pair"}'
                )
                _run_delayed_consent_rejection(
                    page=page,
                    dashboard=dashboard,
                    source="claude",
                    initially_enabled=False,
                    settings_file=settings_file,
                    valid_settings_bytes=valid_settings_bytes,
                    invalid_settings_bytes=invalid_optin_settings_bytes,
                    response_gate=consent_failure_gate,
                    fixture_lock=fixture_lock,
                    call_counts=call_counts,
                    probe_counts=probe_counts,
                    probe_thread_counts=probe_thread_counts,
                    report=report,
                    correlator=correlator,
                    context_id=main_context_id,
                    output_dir=output_dir,
                    screenshots=screenshots,
                    mark_phase=mark_phase,
                )

                _screenshot(
                    page,
                    output_dir / "state-unknown.png",
                    {
                        "state": "all sources off; unknown values",
                        "theme": "graphite",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )

                # Theme/period are visual preferences; reload proves persistence and no source I/O.
                page.get_by_label("Tema").select_option("light")
                page.get_by_label("Período").select_option("history")
                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                _fixture_overlay(page)
                assert page.locator("html").get_attribute("data-theme") == "light"
                assert page.get_by_label("Período").input_value() == "history"
                assert call_counts == dict.fromkeys(call_counts, 0)
                report["assertions"].append("theme+period survive reload without enabling readers")
                persisted = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
                assert persisted["unrelated_legacy_setting"] == "preserve-me"

                # Synthetic 429: repeat consent from second tab and refresh must not repoll.
                page.get_by_label("Permitir consulta de quota oficial: Claude Code").check()
                _wait_until(lambda: call_counts["claude"] == 1, "synthetic Claude 429")
                assert call_counts["claude_history"] == 0
                assert (
                    dashboard.service.get_snapshot()["sources"]["claude_history"]["consent"]
                    is False
                )
                page.locator("article[aria-label='Claude Code'] .status").filter(
                    has_text="Consulta limitada; aguardando nova tentativa"
                ).wait_for(timeout=4000)
                generation_after_consent = dashboard.service.workers["claude"].current_generation()
                valid_optout_settings_bytes = settings_file.read_bytes()
                invalid_optout_settings = json.loads(valid_optout_settings_bytes)
                invalid_optout_settings["hud_pos"] = "not-a-coordinate-pair"
                invalid_optout_settings_bytes = json.dumps(
                    invalid_optout_settings,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                _run_delayed_consent_rejection(
                    page=page,
                    dashboard=dashboard,
                    source="claude",
                    initially_enabled=True,
                    settings_file=settings_file,
                    valid_settings_bytes=valid_optout_settings_bytes,
                    invalid_settings_bytes=invalid_optout_settings_bytes,
                    response_gate=consent_failure_gate,
                    fixture_lock=fixture_lock,
                    call_counts=call_counts,
                    probe_counts=probe_counts,
                    probe_thread_counts=probe_thread_counts,
                    report=report,
                    correlator=correlator,
                    context_id=main_context_id,
                    output_dir=output_dir,
                    screenshots=screenshots,
                    mark_phase=mark_phase,
                )
                second_tab = context.new_page()
                _instrument_page(
                    second_tab,
                    report["origin"],
                    report,
                    private_values,
                    correlator,
                    main_context_id,
                )
                _quiesced_wait_page(second_tab, dashboard.url)
                # Release the poll hold set at the end of the delayed-rejection scene.
                page.evaluate("() => { window.__nmConsentRace.hold = false; }")
                csrf = second_tab.evaluate(
                    "async () => (await (await fetch('/api/bootstrap')).json()).csrf"
                )
                for _ in range(2):
                    result = second_tab.evaluate(
                        """async (csrf) => {
                          const response = await fetch('/api/consent', {
                            method: 'POST', credentials: 'same-origin',
                            headers: {'Content-Type':'application/json','X-NeuralMeter-CSRF':csrf},
                            body: JSON.stringify({source:'claude', enabled:true})
                          }); return response.status;
                        }""",
                        csrf,
                    )
                    assert result == 200
                assert (
                    dashboard.service.workers["claude"].current_generation()
                    == generation_after_consent
                )
                second_tab.close()
                with page.expect_response(
                    lambda response: response.url.endswith("/api/refresh"), timeout=5000
                ) as cooldown_response:
                    page.get_by_role("button", name="Atualizar autorizadas").click()
                assert cooldown_response.value.json() == {
                    "accepted": False,
                    "reason": "cooldown",
                }
                page.locator("#notice").get_by_text(
                    "Aguarde o intervalo mínimo antes de atualizar novamente."
                ).wait_for(timeout=3000)
                time.sleep(0.15)
                assert call_counts["claude"] == 1
                advance_source_read_floor("claude")
                page.get_by_role("button", name="Atualizar autorizadas").click()
                _wait_until(
                    lambda: call_counts["claude"] == 2,
                    "synthetic quota after controlled cooldown expiry",
                )
                page.locator("article[aria-label='Claude Code'] .quota-line strong").filter(
                    has_text="42%"
                ).wait_for(timeout=5000)
                quota_card = page.locator("article[aria-label='Claude Code']")
                assert (
                    quota_card.locator(".quota-reset").first.inner_text().startswith("Renova em ")
                )
                assert "Renovação desconhecida" in quota_card.inner_text()
                report["assertions"].append(
                    "two-tab idempotent consent; cooldown refresh suppressed; "
                    "controlled expiry permits read"
                )
                _screenshot(
                    page,
                    output_dir / "state-quota-reset.png",
                    {
                        "state": "Claude synthetic 42%; future reset plus unknown weekly reset",
                        "theme": "light",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )

                claude_mode["reset"] = "expired"
                advance_source_read_floor("claude")
                page.get_by_role("button", name="Atualizar autorizadas").click()
                _wait_until(lambda: call_counts["claude"] >= 3, "synthetic expired reset")

                def claude_quotas_unknown():
                    source = dashboard.service.get_snapshot()["sources"]["claude"]
                    return (
                        source["status"] == "available"
                        and len(source["quotas"]) == 2
                        and all(item["percent"] is None for item in source["quotas"])
                    )

                _wait_until(
                    claude_quotas_unknown,
                    "expired or missing reset leaves quota percentages unknown",
                )
                api_source = dashboard.service.get_snapshot()["sources"]["claude"]
                assert api_source["quotas"][0]["expired"] is True
                assert api_source["quotas"][1]["expired"] is False
                claude_card = page.locator("article[aria-label='Claude Code']")
                claude_card.locator(".status").filter(has_text="Dados disponíveis").wait_for(
                    timeout=5000
                )
                _wait_until(
                    lambda: (
                        claude_card.locator(".quota-line strong").all_inner_texts() == ["—", "—"]
                    ),
                    "Dashboard reflects invalidated quota percentages",
                )
                assert claude_card.locator(".quota-line strong").all_inner_texts() == ["—", "—"]
                assert "Janela expirada · verificar novamente" in claude_card.inner_text()
                assert "Renovação desconhecida" in claude_card.inner_text()
                assert claude_card.locator(".quota-reset").count() == 2
                assert "0%" not in claude_card.inner_text()
                report["assertions"].append(
                    "expired and missing resets hide API/UI quota percentages; "
                    "local status remains; never 0%"
                )
                _screenshot(
                    page,
                    output_dir / "state-reset-expired.png",
                    {
                        "state": "Claude synthetic expired and missing resets; quotas unknown",
                        "theme": "light",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )
                claude_mode["reset"] = "future"
                advance_source_read_floor("claude")
                page.get_by_role("button", name="Atualizar autorizadas").click()
                _wait_until(lambda: call_counts["claude"] >= 4, "restore future synthetic reset")

                claude_mode["reset"] = "zero"
                advance_source_read_floor("claude")
                page.get_by_role("button", name="Atualizar autorizadas").click()
                _wait_until(lambda: call_counts["claude"] >= 5, "fresh explicit zero without reset")
                zero_api = dashboard.service.get_snapshot()["sources"]["claude"]
                assert zero_api["quotas"][0]["percent"] == 0
                assert zero_api["quotas"][0]["reset_state"] == "absent"
                zero_card = page.locator("article[aria-label='Claude Code']")
                zero_card.locator(".quota-line strong").first.get_by_text(
                    "0%", exact=True
                ).wait_for(timeout=5000)
                assert zero_card.locator(".quota-line strong").all_inner_texts() == ["0%", "—"]
                assert "Renovação desconhecida" in zero_card.inner_text()
                report["assertions"].append(
                    "fresh explicit 0% without reset survives API and Dashboard; "
                    "unknown reset remains explicit"
                )
                _screenshot(
                    page,
                    output_dir / "state-zero-without-reset.png",
                    {
                        "state": "Claude synthetic fresh explicit 0%; absent reset; "
                        "second window unknown",
                        "theme": "light",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )

                # Codex uses only in-memory fake identities/account data.
                page.get_by_label("Permitir consulta de quota oficial: Codex CLI").check()
                _wait_until(lambda: call_counts["codex"] >= 1, "synthetic Codex read")
                assert call_counts["codex_history"] == 0
                assert (
                    dashboard.service.get_snapshot()["sources"]["codex_history"]["consent"] is False
                )
                codex_card = page.locator("article[aria-label='Codex CLI']")
                codex_card.get_by_text("Principal", exact=True).wait_for(timeout=5000)
                codex_card.get_by_text("Secundária", exact=True).wait_for(timeout=5000)
                assert "23%" in codex_card.inner_text()
                report["assertions"].append(
                    "Codex synthetic scope labels render; source-specific opt-in only"
                )

                # Quota and local-history consent remain independent for Antigravity.
                agy_quota_checkbox = page.get_by_label(
                    "Permitir consulta de quota local: Antigravity"
                )
                agy_history_checkbox = page.get_by_label(
                    "Permitir leitura opcional de histórico local: Antigravity"
                )
                assert not agy_quota_checkbox.is_checked()
                assert not agy_history_checkbox.is_checked()
                agy_quota_checkbox.check()
                _wait_until(
                    lambda: call_counts["antigravity_cli_quota"] == 1,
                    "synthetic Antigravity CLI quota read",
                )
                _wait_until(
                    lambda: (
                        not agy_quota_checkbox.is_disabled()
                        and not agy_history_checkbox.is_disabled()
                    ),
                    "Antigravity consent controls settle",
                )

                def agy_quota_published():
                    buckets = dashboard.service.get_snapshot()["sources"]["antigravity"].get(
                        "buckets", []
                    )
                    return bool(buckets) and buckets[0].get("used_percent") == 0

                _wait_until(agy_quota_published, "synthetic Antigravity quota publication")
                agy_snapshot = dashboard.service.get_snapshot()["sources"]
                agy_settings = json.loads(settings_file.read_text(encoding="utf-8"))
                assert agy_snapshot["antigravity"]["consent"] is True
                assert agy_snapshot["antigravity_cli"]["consent"] is False
                assert agy_snapshot["antigravity"]["buckets"][0]["used_percent"] == 0
                assert agy_settings["antigravity_auto_enabled"] is True
                assert agy_settings["antigravity_cli_usage_enabled"] is False
                assert call_counts["antigravity_cli_quota"] == 1
                assert call_counts["antigravity_quota"] == 0
                assert call_counts["antigravity_cli"] == 0
                assert not agy_history_checkbox.is_checked()
                page.locator("article[aria-label='Antigravity']").get_by_text(
                    "0%", exact=True
                ).wait_for(timeout=5000)
                report["assertions"].append(
                    "Antigravity CLI quota runs once after explicit opt-in and renders; "
                    "IDE reader and local-history reader remain unused"
                )

                with fixture_lock:
                    agy_quota_value["used_percent"] = 0.001
                    agy_quota_value["reset_at"] = datetime.now(UTC) + timedelta(days=1)
                advance_source_read_floor("antigravity")
                csrf = page.evaluate(
                    "async () => (await (await fetch('/api/bootstrap')).json()).csrf"
                )
                with page.expect_response(
                    lambda response: (
                        response.url.endswith("/api/refresh") and response.request.method == "POST"
                    ),
                    timeout=5000,
                ) as agy_precision_refresh:
                    refresh_result = page.evaluate(
                        """async csrf => {
                          const response = await fetch('/api/refresh', {
                            method: 'POST',
                            headers: {
                              'Content-Type': 'application/json',
                              'X-NeuralMeter-CSRF': csrf
                            },
                            body: JSON.stringify({source: 'antigravity'})
                          });
                          return {status: response.status, body: await response.json()};
                        }""",
                        csrf,
                    )
                assert agy_precision_refresh.value.status == 200
                assert refresh_result["status"] == 200
                assert refresh_result["body"]["accepted"] is True
                _wait_until(
                    lambda: call_counts["antigravity_cli_quota"] == 2,
                    "synthetic Antigravity near-zero quota refresh",
                )
                _wait_until(
                    lambda: (
                        dashboard.service.get_snapshot()["sources"]["antigravity"]
                        .get("buckets", [])[0]
                        .get("used_percent")
                        == 0.001
                    ),
                    "fresh Antigravity near-zero quota publication",
                )
                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                _fixture_overlay(page)
                page.locator("article[aria-label='Antigravity'] .quota-line strong").filter(
                    has_text="0.001%"
                ).wait_for(timeout=5000)
                report["assertions"].append(
                    "positive 0.001% survives service/API and Dashboard with future reset"
                )
                with fixture_lock:
                    agy_quota_value["used_percent"] = 0
                    agy_quota_value["reset_at"] = None
                advance_source_read_floor("antigravity")
                with page.expect_response(
                    lambda response: (
                        response.url.endswith("/api/refresh") and response.request.method == "POST"
                    ),
                    timeout=5000,
                ) as agy_zero_restore_refresh:
                    refresh_result = page.evaluate(
                        """async csrf => {
                          const response = await fetch('/api/refresh', {
                            method: 'POST',
                            headers: {
                              'Content-Type': 'application/json',
                              'X-NeuralMeter-CSRF': csrf
                            },
                            body: JSON.stringify({source: 'antigravity'})
                          });
                          return {status: response.status, body: await response.json()};
                        }""",
                        csrf,
                    )
                assert agy_zero_restore_refresh.value.status == 200
                assert refresh_result["body"]["accepted"] is True
                _wait_until(
                    lambda: call_counts["antigravity_cli_quota"] == 3,
                    "synthetic Antigravity zero fixture restoration",
                )
                _wait_until(
                    lambda: (
                        dashboard.service.get_snapshot()["sources"]["antigravity"]
                        .get("buckets", [])[0]
                        .get("used_percent")
                        == 0
                    ),
                    "fresh Antigravity zero fixture restoration",
                )
                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                _fixture_overlay(page)
                assert (
                    page.locator(
                        "article[aria-label='Antigravity'] .quota-line strong"
                    ).inner_text()
                    == "0%"
                )
                report["assertions"].append(
                    "Antigravity zero fixture restored before history-only scenarios"
                )

                # AGY parser reads canonical temporary fixture only after its own checkbox opt-in.
                page.get_by_label("Período").select_option("today")
                advance_source_read_floor("antigravity_cli")
                with page.expect_response(
                    lambda response: (
                        response.url.endswith("/api/consent")
                        and response.request.method == "POST"
                        and json.loads(response.request.post_data or "{}").get("source")
                        == "antigravity_cli"
                    ),
                    timeout=5000,
                ) as agy_history_consent_response:
                    agy_history_checkbox.check()
                assert agy_history_consent_response.value.status == 200
                assert json.loads(agy_history_consent_response.value.request.post_data or "{}") == {
                    "source": "antigravity_cli",
                    "enabled": True,
                }
                _wait_until(
                    lambda: call_counts["antigravity_cli"] == 1,
                    "synthetic Antigravity local history read",
                )
                agy_snapshot = dashboard.service.get_snapshot()["sources"]
                agy_settings = json.loads(settings_file.read_text(encoding="utf-8"))
                assert agy_snapshot["antigravity"]["consent"] is True
                assert agy_snapshot["antigravity_cli"]["consent"] is True
                assert agy_settings["antigravity_auto_enabled"] is True
                assert agy_settings["antigravity_cli_usage_enabled"] is True
                report["assertions"].append(
                    "Antigravity local-history opt-in adds history without changing quota consent"
                )
                page.get_by_role("cell", name="gemini-2.5-flash").wait_for(timeout=6000)
                model_rows = _rows(page)
                assert model_rows["gemini-2.5-flash"][1:7] == ["0", "—", "17", "—", "3", "6"]
                assert model_rows["gemini-2.5-pro"][1] == "—" and model_rows["gemini-2.5-pro"][
                    2
                ].startswith("~")
                assert model_rows["gemini-2.5-pro"][3:5] == ["—", "—"]
                assert model_rows["gemini-2.0-flash"][1:4] == ["—", "—", "—"]
                assert model_rows["gemini-2.0-flash"][4].startswith("~")
                body_text = page.locator("body").inner_text()
                assert PRIVATE_FIXTURE not in body_text
                assert "synthetic-private-tool-args-sentinel" not in body_text
                api_snapshot = page.evaluate(
                    """async () => JSON.stringify(
                      await (await fetch('/api/snapshot', {credentials:'same-origin'})).json()
                    )"""
                )
                assert not any(value in api_snapshot for value in private_values)
                agy_card = page.locator("article[aria-label='Antigravity']")
                assert agy_card.locator(".quota-line").count() == 1
                assert agy_card.locator(".quota-line strong").inner_text() == "0%"
                assert agy_card.locator(".quota-row .quota-reset").count() == 1
                assert (
                    agy_card.locator(".quota-row .quota-reset").inner_text()
                    == "Renovação desconhecida"
                )
                assert "Quota Antigravity · janela informada pelo serviço" in agy_card.inner_text()
                assert all(
                    label not in agy_card.inner_text()
                    for label in ("Antigravity CLI", "Antigravity IDE")
                )
                assert (
                    "Identidade de autenticação não exposta pelo serviço" in agy_card.inner_text()
                )
                assert "Opt-in salvo" in agy_card.inner_text()
                _screenshot(
                    page,
                    output_dir / "state-usage-models.png",
                    {
                        "state": (
                            "synthetic AGY history; measured/derived/input-only/output-only/cache"
                        ),
                        "theme": "light",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )
                for selected_period in ("last_7_days", "history"):
                    page.get_by_label("Período").select_option(selected_period)
                    assert page.get_by_label("Período").input_value() == selected_period
                    assert "gemini-2.5-flash" in page.locator("#model-rows").inner_text()
                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                _fixture_overlay(page)
                assert page.get_by_label("Período").input_value() == "history"
                persisted = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
                assert persisted["unrelated_legacy_setting"] == "preserve-me"
                assert PRIVATE_FIXTURE not in json.dumps(persisted)
                report["assertions"].append(
                    "AGY canonical temp fixture; three periods; measured/derived/null/cache; "
                    "DOM/API/settings expose no transcript content"
                )

                page.get_by_label("Fonte do histórico local").select_option("claude_history")
                page.get_by_label("Período").select_option("today")
                claude_quota_reads_before_history = call_counts["claude"]
                page.get_by_label("Permitir leitura de histórico local: Claude Code").check()
                _wait_until(
                    lambda: (
                        call_counts["claude_history"] == 1
                        and dashboard.service.get_snapshot()["sources"]["claude_history"]["status"]
                        == "available"
                    ),
                    "synthetic Claude local history",
                )
                _wait_until(
                    lambda: "claude-sonnet-4-5" in page.locator("#model-rows").inner_text(),
                    "Claude history row rendered",
                )
                claude_history_rows = _rows(page)
                assert claude_history_rows["claude-sonnet-4-5"][1:7] == [
                    "12",
                    "—",
                    "7",
                    "—",
                    "3",
                    "2",
                ]
                assert call_counts["claude"] == claude_quota_reads_before_history
                _assert_chart_sections(page, report, "Claude Code", expect_series=True)

                page.get_by_label("Fonte do histórico local").select_option("codex_history")
                codex_quota_reads_before_history = call_counts["codex"]
                page.get_by_label("Permitir leitura de histórico local: Codex CLI").check()
                _wait_until(
                    lambda: (
                        call_counts["codex_history"] == 1
                        and dashboard.service.get_snapshot()["sources"]["codex_history"]["status"]
                        == "partial"
                    ),
                    "synthetic Codex local history",
                )
                _wait_until(
                    lambda: "gpt-6.1-sol" in page.locator("#model-rows").inner_text(),
                    "Codex history row rendered",
                )
                codex_history_rows = _rows(page)
                assert codex_history_rows["gpt-6.1-sol"][1:7] == [
                    "20",
                    "—",
                    "8",
                    "—",
                    "5",
                    "—",
                ]
                unknown_model_row = codex_history_rows["Modelo não identificado"]
                assert unknown_model_row[1:7] == ["7", "—", "3", "—", "0", "—"]
                assert unknown_model_row[7] == "Parcial"
                history_snapshot = dashboard.service.get_snapshot()["sources"]
                codex_history = history_snapshot["codex_history"]
                assert codex_history["coverage_partial"] is True
                assert codex_history["totals"]["input_tokens"] is None
                assert codex_history["totals"]["output_tokens"] is None
                codex_api_snapshot = page.evaluate(
                    "async () => await (await fetch('/api/snapshot')).json()"
                )
                codex_api_history = codex_api_snapshot["sources"]["codex_history"]
                assert codex_api_history["totals"]["input_tokens"] is None
                assert codex_api_history["totals"]["output_tokens"] is None
                api_unknown = next(
                    row
                    for row in codex_api_history["periods"]["today"]["models"]
                    if row["model"] == "Modelo não identificado"
                )
                assert (api_unknown["input_tokens"], api_unknown["output_tokens"]) == (7, 3)
                assert api_unknown["coverage_partial"] is True
                assert history_snapshot["claude_history"]["consent"] is True
                assert history_snapshot["codex_history"]["consent"] is True
                assert history_snapshot["claude"]["consent"] is True
                assert history_snapshot["codex"]["consent"] is True
                assert call_counts["claude"] == claude_quota_reads_before_history
                assert call_counts["codex"] == codex_quota_reads_before_history
                serialized_history = json.dumps(history_snapshot, ensure_ascii=False)
                assert not any(value in serialized_history for value in private_values)
                report["assertions"].append(
                    "separate Claude/Codex history opt-ins; metadata-only counters; "
                    "conflict-safe partial subtotal; unknown global totals; no content leakage"
                )

                # Verify keyboard operation, live region, labels, table scope, and focus.
                page.get_by_label("Tema").focus()
                page.keyboard.press("Tab")
                # Display toggles sit right after the theme selector in the tab order.
                assert page.evaluate("document.activeElement.dataset.display") == "claude"
                for _ in range(3):
                    page.keyboard.press("Tab")
                assert page.evaluate("document.activeElement.id") == "refresh"
                focus_width = page.evaluate(
                    "parseFloat(getComputedStyle(document.activeElement).outlineWidth)"
                )
                assert focus_width >= 2
                assert page.locator("#source-cards").get_attribute("aria-live") == "polite"
                # Chart data tables (sr-only, charts.js) are separate; model table keeps 8 columns.
                assert page.locator("#models table th[scope='col']").count() == 8
                assert (
                    page.get_by_label("Permitir consulta de quota oficial: Claude Code").count()
                    == 1
                )
                # Quota gauges are SVG rings (charts.js) with aria-label; progress meters retired.
                assert page.locator("svg.ring[aria-label]").count() >= 1
                report["assertions"].append(
                    "keyboard focus/outline, live region, labelled controls, table and quota rings"
                )

                # Identity change clears cache before delayed A callback can publish.
                claude_mode["reset"] = "future"
                claude_barrier = barriers["claude"]
                with fixture_lock:
                    claude_barrier["next"] = True
                advance_source_read_floor("claude")
                with page.expect_response(
                    lambda response: response.url.endswith("/api/refresh"), timeout=5000
                ) as refresh_response:
                    page.get_by_role("button", name="Atualizar autorizadas").click()
                assert refresh_response.value.status == 200
                assert claude_barrier["entered"].wait(3), (
                    "Claude controlled read did not enter barrier"
                )
                old_identity = identities["claude"]
                identity_generation = dashboard.service.workers["claude"].current_generation()
                identities["claude"] = "b" * 64
                assert (
                    dashboard.service._observe_identity(
                        "claude", identities["claude"], identity_generation
                    )
                    is not None
                )
                immediate = dashboard.service.get_snapshot()["sources"]["claude"]
                assert immediate["quotas"] == []
                _quiesced_reload(page)
                page.locator('#source-cards[aria-busy="false"]').wait_for(timeout=6000)
                _fixture_overlay(page)
                assert (
                    page.locator(
                        "article[aria-label='Claude Code'] .quota-stack .metric"
                    ).inner_text()
                    == "—"
                )
                advance_source_read_floor("claude")
                claude_barrier["release"].set()
                _wait_until(
                    lambda: any(
                        q.get("percent") == 81
                        for q in dashboard.service.get_snapshot()["sources"]["claude"]["quotas"]
                    ),
                    "new synthetic identity quota",
                    timeout=6,
                )
                page.locator("article[aria-label='Claude Code'] .quota-line strong").filter(
                    has_text="81%"
                ).wait_for(timeout=6000)
                final_claude = dashboard.service.get_snapshot()["sources"]["claude"]
                assert all(q["percent"] != 42 for q in final_claude["quotas"])
                assert old_identity not in json.dumps(final_claude)
                report["assertions"].append(
                    "local A→B probe clears cache; delayed A result fenced; only B data publishes"
                )

                # Disconnect/reconnect while fixture A blocks; old result must lose to fixture B.
                agy_barrier = barriers["antigravity_cli"]
                with fixture_lock:
                    agy_barrier["next"] = True
                advance_source_read_floor("antigravity_cli")
                page.get_by_label("Fonte do histórico local").select_option("antigravity_cli")
                _assert_chart_sections(page, report, "Antigravity", expect_series=False)
                page.get_by_role("button", name="Atualizar autorizadas").click()
                assert agy_barrier["entered"].wait(4), "AGY controlled read did not enter barrier"
                page.get_by_label(
                    "Permitir leitura opcional de histórico local: Antigravity"
                ).uncheck()
                page.locator("#model-rows").get_by_text(
                    "Autorize Antigravity para ler histórico local."
                ).wait_for(timeout=5000)
                _screenshot(
                    page,
                    output_dir / "state-disconnected.png",
                    {
                        "state": "Antigravity disconnected while prior generation is blocked",
                        "theme": "light",
                        "viewport_css_px": [1440, 900],
                        "device_scale_factor": 1,
                        "css_zoom": 1,
                    },
                    screenshots,
                )
                page.get_by_label(
                    "Permitir leitura opcional de histórico local: Antigravity"
                ).check()
                page.locator("#model-rows").get_by_text(
                    "Nenhuma contagem com horário conhecido neste período."
                ).wait_for(timeout=5000)
                write_history("B")
                advance_source_read_floor("antigravity_cli")
                agy_barrier["release"].set()
                _wait_until(
                    lambda: "99" in page.locator("#model-rows").inner_text(),
                    "new generation history",
                    timeout=7,
                )
                assert "17" not in _rows(page)["gemini-2.5-flash"][3]
                report["assertions"].append(
                    "disconnect clears counts; reconnect fences delayed generation; "
                    "rewritten temporary fixture B wins"
                )
                mark_phase("functional_lifecycle_checks_passed")

                # Real CSS zoom: keep target raster size; reduce CSS viewport by zoom factor.
                mark_phase("visual_matrix_started")
                for theme in THEMES:
                    for target_width, target_height in VIEWPORTS:
                        for zoom in DPRS:
                            width = round(target_width / zoom)
                            height = round(target_height / zoom)
                            matrix_context = browser.new_context(
                                viewport={"width": width, "height": height},
                                device_scale_factor=zoom,
                            )
                            matrix_context_id = (
                                f"{report['run_id']}-ctx-matrix-"
                                f"{report['matrix_contexts_created'] + 1:02d}"
                            )
                            matrix_contexts.append((matrix_context_id, matrix_context))
                            report["owned_contexts"][matrix_context_id] = {
                                "role": "visual_matrix",
                                "close_started_phase": None,
                                "close_started_at_utc": None,
                                "close_started_monotonic": None,
                                "close_call_succeeded": False,
                                "closed_event": False,
                            }
                            report["matrix_contexts_created"] += 1
                            matrix_context.set_default_timeout(15_000)
                            matrix_context.set_default_navigation_timeout(15_000)
                            matrix_context.on(
                                "close",
                                lambda *_args, context_id=matrix_context_id: _context_closed(
                                    report, context_id
                                ),
                            )
                            matrix_page = matrix_context.new_page()
                            _instrument_page(
                                matrix_page,
                                report["origin"],
                                report,
                                private_values,
                                correlator,
                                matrix_context_id,
                            )
                            _quiesced_wait_page(matrix_page, dashboard.url)
                            matrix_page.get_by_label("Tema").select_option(theme)
                            _quiesced_reload(matrix_page)
                            matrix_page.locator('#source-cards[aria-busy="false"]').wait_for(
                                timeout=6000
                            )
                            _fixture_overlay(matrix_page)
                            matrix_page.evaluate(
                                "zoom => { document.documentElement.style.zoom = String(zoom); }",
                                zoom,
                            )
                            matrix_page.evaluate(
                                """zoom => {
                                  document.querySelector('#e2e-fixture-watermark').style.zoom =
                                    String(1 / zoom);
                                }""",
                                zoom,
                            )
                            actual_zoom = matrix_page.evaluate(
                                "getComputedStyle(document.documentElement).zoom"
                            )
                            assert float(actual_zoom) == zoom
                            _assert_source_cards(matrix_page)
                            assert (
                                matrix_page.locator("#model-rows")
                                .get_by_text("gemini-2.5-flash")
                                .count()
                                == 1
                            )
                            dimensions = matrix_page.evaluate(
                                """() => {
                                  const shell = document.querySelector('.shell');
                                  const aside = document.querySelector('.rail');
                                  const main = document.querySelector('main');
                                  const table = document.querySelector('.table-wrap');
                                  return {
                                    width: innerWidth,
                                    height: innerHeight,
                                    dpr: devicePixelRatio,
                                    cssZoom: getComputedStyle(document.documentElement).zoom,
                                    visualViewportScale: visualViewport.scale,
                                    documentWidth: document.documentElement.scrollWidth,
                                    documentClientWidth: document.documentElement.clientWidth,
                                    shellWidth: shell.scrollWidth,
                                    shellClientWidth: shell.clientWidth,
                                    asideWidth: aside.scrollWidth,
                                    asideClientWidth: aside.clientWidth,
                                    mainWidth: main.scrollWidth,
                                    mainClientWidth: main.clientWidth,
                                    tableWidth: table.scrollWidth,
                                    tableClientWidth: table.clientWidth
                                  };
                                }"""
                            )
                            assert dimensions["dpr"] == zoom
                            assert float(dimensions["cssZoom"]) == zoom
                            # One-pixel document/shell/main rounding only at measured zoom/DPR 1.5.
                            overflow_px = {
                                "document": max(
                                    0,
                                    dimensions["documentWidth"] - dimensions["documentClientWidth"],
                                ),
                                "shell": max(
                                    0, dimensions["shellWidth"] - dimensions["shellClientWidth"]
                                ),
                                "aside": max(
                                    0, dimensions["asideWidth"] - dimensions["asideClientWidth"]
                                ),
                                "main": max(
                                    0, dimensions["mainWidth"] - dimensions["mainClientWidth"]
                                ),
                                "table": max(
                                    0, dimensions["tableWidth"] - dimensions["tableClientWidth"]
                                ),
                            }
                            allowed_overflow_px = {
                                measurement: _assert_horizontal_overflow(
                                    overflow_px[measurement],
                                    measurement=measurement,
                                    css_zoom=zoom,
                                    dpr=dimensions["dpr"],
                                    diagnostics=dimensions,
                                )
                                for measurement in ("document", "shell", "aside", "main")
                            }
                            report.setdefault("horizontal_overflow_by_scenario", []).append(
                                {
                                    "theme": theme,
                                    "target_raster_px": [target_width, target_height],
                                    "viewport_css_px": [dimensions["width"], dimensions["height"]],
                                    "css_zoom": zoom,
                                    "dpr": dimensions["dpr"],
                                    "overflow_px": overflow_px,
                                    "allowed_px": {
                                        **allowed_overflow_px,
                                        "table": "scrollable by design",
                                    },
                                }
                            )
                            rail_position = matrix_page.locator(".rail").evaluate(
                                "element => getComputedStyle(element).position"
                            )
                            assert rail_position == ("static" if width <= 760 else "fixed"), (
                                target_width,
                                zoom,
                                width,
                                rail_position,
                            )
                            if dimensions["tableWidth"] > dimensions["tableClientWidth"]:
                                table_scrolled = matrix_page.locator(".table-wrap").evaluate(
                                    "element => { element.scrollLeft = element.scrollWidth; "
                                    "return element.scrollLeft; }"
                                )
                                assert table_scrolled > 0
                                matrix_page.locator(".table-wrap").evaluate(
                                    "element => { element.scrollLeft = 0; }"
                                )
                            contrast = _contrast_audit(matrix_page)
                            report.setdefault("contrast_by_theme", {}).setdefault(theme, []).append(
                                contrast
                            )
                            assert all(
                                value is not None and value >= 4.5 for value in contrast.values()
                            ), contrast
                            if target_width == 800 and zoom == 1:
                                assert dimensions["tableWidth"] > dimensions["tableClientWidth"], (
                                    dimensions
                                )
                            interactive = matrix_page.locator("button, select, input, a[href]")
                            for index in range(interactive.count()):
                                element = interactive.nth(index)
                                element.scroll_into_view_if_needed(timeout=3000)
                                rect = element.bounding_box()
                                assert rect is not None
                                visible_width = dimensions["width"] * zoom
                                assert rect["x"] >= -1 and rect["x"] + rect["width"] <= (
                                    visible_width + 1
                                ), (
                                    theme,
                                    target_width,
                                    zoom,
                                    element.get_attribute("aria-label") or element.inner_text(),
                                    rect,
                                    visible_width,
                                )
                            filename = (
                                f"matrix-{theme}-{target_width}x{target_height}-csszoom"
                                f"{str(zoom).replace('.', '_')}-dpr"
                                f"{str(zoom).replace('.', '_')}.png"
                            )
                            _screenshot(
                                matrix_page,
                                output_dir / filename,
                                {
                                    "state": (
                                        "all synthetic sources opted-in; responsive dashboard/table"
                                    ),
                                    "theme": theme,
                                    "target_raster_px": [target_width, target_height],
                                    "actual_viewport_css_px": [width, height],
                                    "device_scale_factor": zoom,
                                    "css_zoom": zoom,
                                    "browser_toolbar_zoom": "not automated; CSS zoom differs",
                                    "actual_viewport": dimensions,
                                    "contrast_ratio": contrast,
                                },
                                screenshots,
                            )
                            _start_context_close(
                                report, matrix_context_id, "matrix_context_close_started"
                            )
                            try:
                                matrix_context.close()
                            except Exception:
                                _finish_context_close(report, matrix_context_id, False)
                                raise
                            _finish_context_close(report, matrix_context_id, True)
                            matrix_contexts.remove((matrix_context_id, matrix_context))
                            report["matrix_contexts_closed"] += 1
                report["assertions"].append(
                    "18 bundled-UI screenshots; 3 themes × 2 rasters; actual CSS zoom 1, 1.5, 2"
                )
                mark_phase("visual_matrix_complete")
                mark_phase("series_layout_gate_started")
                _series_layout_gate(browser, dashboard.url, report)
                mark_phase("series_layout_gate_complete")
                _agy_card_gate(browser, dashboard.url, output_dir, report)
                mark_phase("source_display_gate_started")
                _source_display_gate(browser, output_dir, report)
                mark_phase("source_display_gate_complete")

                # UI shutdown is local API action only; no OS process is terminated by E2E.
                page.get_by_role("button", name="Encerrar NeuralMeter").click()
                page.get_by_role("status").filter(has_text="NeuralMeter será encerrado").wait_for(
                    timeout=3000
                )
                report["assertions"].append(
                    "same-origin CSRF shutdown acknowledged; test cleanup stops workers"
                )
                mark_phase("shutdown_acknowledged")
            finally:
                mark_phase("browser_cleanup_started")
                if context is not None:
                    _start_context_close(report, main_context_id, "browser_context_close_started")
                    try:
                        context.close()
                        report["browser_context_close_call_succeeded"] = True
                        _finish_context_close(report, main_context_id, True)
                    except Exception as exc:
                        report["browser_context_close_error"] = repr(exc)
                        _finish_context_close(report, main_context_id, False)
                for matrix_context_id, matrix_context in list(matrix_contexts):
                    _start_context_close(report, matrix_context_id, "matrix_context_close_started")
                    try:
                        matrix_context.close()
                        _finish_context_close(report, matrix_context_id, True)
                        matrix_contexts.remove((matrix_context_id, matrix_context))
                        report["matrix_contexts_closed"] += 1
                    except Exception as exc:
                        _finish_context_close(report, matrix_context_id, False)
                        report["matrix_context_close_errors"].append(repr(exc))
                if browser is not None:
                    try:
                        browser.close()
                        report["browser_close_call_succeeded"] = True
                    except Exception as exc:
                        report["browser_close_error"] = repr(exc)
                if playwright_manager is not None:
                    try:
                        playwright_manager.__exit__(*sys.exc_info())
                        report["playwright_manager_stopped"] = True
                    except Exception as exc:
                        report["playwright_manager_stop_error"] = repr(exc)
                mark_phase("playwright_cleanup_complete")
        finally:
            mark_phase("dashboard_cleanup_started")
            for barrier in barriers.values():
                barrier["release"].set()
            consent_failure_gate["hold"] = False
            consent_failure_gate["release"].set()
            server_close = report["dashboard_server_close"]
            server_close["close_started_phase"] = "dashboard_server_close_started"
            server_close["close_started_at_utc"] = datetime.now(UTC).isoformat()
            server_close["close_started_monotonic"] = time.monotonic()
            try:
                dashboard.close()
                server_close["close_call_succeeded"] = True
                report["dashboard_close_call_succeeded"] = True
            except Exception as exc:
                report["dashboard_close_error"] = repr(exc)
            if original_service_set_consent is not None:
                dashboard.service.set_consent = original_service_set_consent
            report["consent_failure_gate_released"] = consent_failure_gate["release"].is_set()
            server_close["close_completed_phase"] = "dashboard_server_close_complete"
            server_close["close_completed_at_utc"] = datetime.now(UTC).isoformat()
            report["dashboard_server_joined"] = not dashboard.thread.is_alive()
            report["owned_workers_joined"] = all(
                not worker.thread.is_alive() for worker in dashboard.service.workers.values()
            )
            report["identity_monitor_joined"] = not dashboard.service.identity_thread.is_alive()
            if os.name == "nt":
                try:
                    report["browser_process_joined"], report["browser_process_exit_code"] = (
                        _wait_and_close_process_handle(browser_process_handle, 5000)
                    )
                except Exception as exc:
                    report["browser_process_join_error"] = repr(exc)
                try:
                    report["playwright_driver_joined"], report["playwright_driver_exit_code"] = (
                        _wait_and_close_process_handle(driver_process_handle, 5000)
                    )
                except Exception as exc:
                    report["playwright_driver_join_error"] = repr(exc)
            else:
                report["browser_process_joined"] = report["browser_disconnected"]
                report["playwright_driver_joined"] = True
            _SourceService._readers = original_readers
            _SourceService._identity_readers = original_identity_readers
            _finalize_lifecycle_abort_candidates(report)
            mark_phase("dashboard_cleanup_complete")

        _finalize_expected_console_candidates(report)
        report["source_read_counts"] = dict(call_counts)
        report["identity_probe_counts"] = dict(probe_counts)
        report["settings_legacy_value_preserved"] = (
            json.loads((data_dir / "settings.json").read_text(encoding="utf-8")).get(
                "unrelated_legacy_setting"
            )
            == "preserve-me"
        )
        report["screenshot_count"] = len(screenshots)
        report["network_external_count"] = len(report["external_requests"])
        report["expected_lifecycle_abort_count"] = len(report["expected_lifecycle_aborts"])
        report["private_fixture_leak_count"] = len(report["privacy_leaks"])
        report["page_error_count"] = len(report["page_errors"])
        report["console_warning_or_error_count"] = len(report["console_messages"])
        try:
            post_snapshot = _verify_source_snapshot()
        except (AssertionError, AttributeError, OSError, TypeError, ValueError) as exc:
            report["status"] = "FAIL"
            report["source_snapshot_verification_error"] = repr(exc)
            raise
        report["source_snapshot_post_e2e"] = post_snapshot
        report["source_file_manifest_sha256_after_e2e"] = post_snapshot["manifest_sha256"]
        report["source_file_manifest_verified_after_e2e"] = True
        report["source_file_manifest_screenshot_bindings_verified"] = bool(screenshots) and all(
            entry.get("source_file_manifest_binding_verified") is True
            and entry.get("source_file_manifest_sha256_before") == SOURCE_MANIFEST_SHA256
            and entry.get("source_file_manifest_sha256_after") == SOURCE_MANIFEST_SHA256
            for entry in screenshots
        )
        if not report["source_file_manifest_screenshot_bindings_verified"]:
            report["status"] = "FAIL"
            raise AssertionError("screenshot source snapshot bindings are incomplete")
        report["status"] = "PASS"
        if (
            report["external_requests"]
            or report["bad_responses"]
            or report["failed_requests"]
            or report["page_errors"]
            or report["privacy_leaks"]
            or report["console_messages"]
        ):
            report["status"] = "FAIL"
            raise AssertionError(
                "E2E recorded external traffic, failed requests, page errors, or private-data leak"
            )
        if not report["owned_workers_joined"] or not report["identity_monitor_joined"]:
            report["status"] = "FAIL"
            raise AssertionError("owned dashboard workers did not join")
        if (
            len(report["expected_api_rejections"]) != 2
            or len(report["consent_poll_race_cases"]) != 2
            or {item.get("case") for item in report["consent_poll_race_cases"]}
            != {"opt-in", "opt-out"}
            or any(
                not rejection.get("request_finished")
                or not rejection.get("generic_body_verified")
                or rejection.get("status") != 500
                or rejection.get("body_bytes") != 16
                for rejection in report["expected_api_rejections"]
            )
            or any(
                item.get("post_elapsed_ms", 0) < 3200
                or item.get("snapshot_gets_completed_while_post_pending", 0) < 1
                or item.get("request_aborted") is not False
                for item in report["consent_poll_race_cases"]
            )
            or len(report["expected_console_rejections"]) > len(report["expected_api_rejections"])
            or any(
                candidate.get("cleanup_proven") is None
                for candidate in report["lifecycle_abort_candidates"]
            )
        ):
            report["status"] = "FAIL"
            raise AssertionError("consent rejection or lifecycle abort correlation incomplete")
        if (
            not report["dashboard_server_joined"]
            or not report["dashboard_close_call_succeeded"]
            or not report["browser_process_joined"]
            or not report["playwright_driver_joined"]
            or not report["browser_context_closed"]
            or not report["browser_disconnected"]
            or not report["browser_context_close_call_succeeded"]
            or not report["browser_close_call_succeeded"]
            or not report["playwright_manager_stopped"]
            or report["matrix_contexts_created"] != report["matrix_contexts_closed"]
            or report["matrix_context_close_errors"]
            or report["series_layout_contexts_created"] != report["series_layout_contexts_closed"]
        ):
            report["status"] = "FAIL"
            raise AssertionError("owned browser or dashboard resources did not close")

    manifest_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    manifest_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    print(
        f"Browser E2E: {report['status']} | assertions={len(report['assertions'])} | "
        f"screenshots={len(screenshots)} | external={report['network_external_count']} | "
        f"expected_abort={report['expected_lifecycle_abort_count']} | "
        f"navigation_abort_candidates={len(report.get('navigation_abort_candidates', []))} | "
        f"page_errors={report['page_error_count']} | "
        f"console_warn_error={report['console_warning_or_error_count']}"
    )
    print(f"Preview manifest: {manifest_path.resolve()} | SHA-256 {manifest_hash}")
    for entry in screenshots:
        if (
            entry.get("state") == "all synthetic sources opted-in; responsive dashboard/table"
            and entry.get("target_raster_px") == [1440, 900]
            and entry.get("css_zoom") == 1
        ):
            print(f"Representative PNG: {entry['path']} | SHA-256 {entry['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
