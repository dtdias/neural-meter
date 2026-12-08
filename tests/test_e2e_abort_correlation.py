"""Correlation rule for E2E snapshot aborts: exempt only navigation-correlated aborts."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from e2e_abort_correlation import correlated_navigation_abort  # noqa: E402


def _snapshot(**overrides):
    record = {
        "request_id": "snap",
        "context_id": "ctx-main",
        "method": "GET",
        "path": "/api/snapshot",
        "failure": "net::ERR_ABORTED",
        "request_started_monotonic": 100.000,
        "request_failed_monotonic": 100.012,
        "resource_type": "fetch",
    }
    record.update(overrides)
    return record


def _document(**overrides):
    document = {
        "request_id": "doc",
        "context_id": "ctx-main",
        "path": "/",
        "resource_type": "document",
        "request_started_monotonic": 100.002,
    }
    document.update(overrides)
    return document


def test_snapshot_started_before_same_context_document_is_exempt():
    # Mirrors the observed run: snapshot 13:45:30.077956, document .079782, failure .089565.
    match = correlated_navigation_abort(_snapshot(), [_document()])
    assert match is not None and match["request_id"] == "doc"


def test_snapshot_started_after_document_is_not_exempt():
    late = _snapshot(request_started_monotonic=100.005)
    assert correlated_navigation_abort(late, [_document()]) is None


def test_document_in_another_context_is_not_exempt():
    assert correlated_navigation_abort(_snapshot(), [_document(context_id="ctx-other")]) is None


def test_document_after_failure_is_not_exempt():
    assert (
        correlated_navigation_abort(_snapshot(), [_document(request_started_monotonic=101)]) is None
    )


def test_document_outside_one_second_window_is_not_exempt():
    late_failure = _snapshot(request_failed_monotonic=102.5)
    doc = _document(request_started_monotonic=100.001)
    assert correlated_navigation_abort(late_failure, [doc]) is None


def test_other_failures_and_routes_are_never_exempt():
    assert correlated_navigation_abort(_snapshot(failure="net::ERR_FAILED"), [_document()]) is None
    assert correlated_navigation_abort(_snapshot(path="/api/refresh"), [_document()]) is None
    assert correlated_navigation_abort(_snapshot(method="POST"), [_document()]) is None


def test_non_document_requests_cannot_explain_an_abort():
    fetch_like = _document(resource_type="fetch")
    assert correlated_navigation_abort(_snapshot(), [fetch_like]) is None


def test_missing_timestamps_are_not_exempt():
    assert (
        correlated_navigation_abort(_snapshot(request_failed_monotonic=None), [_document()]) is None
    )
