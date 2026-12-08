"""Correlation rule for dashboard snapshot aborts caused by a navigation in the same context.

Pure logic (no Playwright import) so it can be unit-tested. An ERR_ABORTED GET /api/snapshot is
exempt only when a document request in the same browser context started after the snapshot
started and before its failure, within ABORT_WINDOW_SECONDS. Anything else stays a failure.
"""

from __future__ import annotations

ABORT_FAILURE = "net::ERR_ABORTED"
ABORT_WINDOW_SECONDS = 1.0


def correlated_navigation_abort(record: dict, requests: list[dict]) -> dict | None:
    """Return the document request that explains this snapshot abort, or None."""
    if (
        record.get("failure") != ABORT_FAILURE
        or record.get("method") != "GET"
        or record.get("path") != "/api/snapshot"
    ):
        return None
    started = record.get("request_started_monotonic")
    failed = record.get("request_failed_monotonic")
    if started is None or failed is None:
        return None
    for request in requests:
        if request.get("resource_type") != "document":
            continue
        if request.get("context_id") != record.get("context_id"):
            continue
        document_started = request.get("request_started_monotonic")
        if document_started is None:
            continue
        if (
            started < document_started <= failed
            and failed - document_started <= ABORT_WINDOW_SECONDS
        ):
            return request
    return None
