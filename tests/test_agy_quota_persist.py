"""Explicit agy quota must not go blank silently when automatic (IDE) cycles run after TTL."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import neuralmeter.web as web

AGY_GONE = "Quota expirada"


def _bucket(percent: float = 40.0, reset_delta: timedelta = timedelta(hours=2)):
    return SimpleNamespace(
        bucket_id="gemini-pro",
        model="Gemini 2.5 Pro",
        window="5h",
        used_percent=percent,
        reset_at=datetime.now(UTC) + reset_delta,
        reset_state="valid",
    )


def _install(monkeypatch, *, ttl: float, reset_delta: timedelta = timedelta(hours=2)):
    monkeypatch.setattr(web, "SOURCE_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(web, "SOURCE_SNAPSHOT_TTL_SECONDS", ttl)
    monkeypatch.setattr(web, "AGY_CLI_QUOTA_TTL_SECONDS", ttl)
    calls = {"cli": 0, "ide": 0}

    def cli(_cancel):
        calls["cli"] += 1
        return SimpleNamespace(
            status="available",
            buckets=[_bucket(reset_delta=reset_delta)],
            observed_at=datetime.now(UTC),
            identity=None,
            coverage_partial=False,
            usage_attempted=True,
            version="1.5.26",
        )

    def ide(_cancel):
        calls["ide"] += 1
        return SimpleNamespace(
            status="unknown", buckets=[], observed_at=None, identity=None, coverage_partial=False
        )

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: {
                "claude": lambda _c: None,
                "codex": lambda _c: None,
                "antigravity": ide,
                "antigravity_cli_quota": cli,
                "antigravity_cli": lambda _c: {"status": "no_local_data"},
                "claude_history": lambda _c: None,
                "codex_history": lambda _c: None,
            }
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))
    return calls


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_explicit_quota_survives_ttl_window_without_ide_polling(tmp_path, monkeypatch):
    calls = _install(monkeypatch, ttl=60.0)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["buckets"])
        time.sleep(0.15)
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["status"] == "available"
        assert card["refresh_available"] is False
        assert card["cli_quota_last_observed_at"] is not None
        assert calls["ide"] == 0
        assert calls["cli"] == 1  # never repeated by polling
    finally:
        service.close()


def test_agy_quota_keeps_its_own_ttl_not_the_generic_source_ttl(tmp_path, monkeypatch):
    # Generic sources expire after 120 s; the explicit agy quota must survive that window.
    calls = _install(monkeypatch, ttl=60.0)
    monkeypatch.setattr(web, "SOURCE_SNAPSHOT_TTL_SECONDS", 0.05)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["buckets"])
        time.sleep(0.4)  # well past the generic TTL, still inside the agy TTL
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["buckets"], card
        assert card["status"] == "available"
        assert calls["ide"] == 0
    finally:
        service.close()


def test_passed_reset_time_invalidates_the_window_and_offers_renewal(tmp_path, monkeypatch):
    calls = _install(monkeypatch, ttl=60.0, reset_delta=timedelta(seconds=-60))
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(
            lambda: service.get_snapshot()["sources"]["antigravity"].get("status_label") == AGY_GONE
        )
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["buckets"] == []
        assert card["quotas"] == []
        assert card["refresh_available"] is True
        assert calls["cli"] == 1
    finally:
        service.close()


def test_after_ttl_card_says_quota_gone_and_offers_renewal_not_blank_unknown(tmp_path, monkeypatch):
    calls = _install(monkeypatch, ttl=0.3)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["buckets"])
        assert _wait(lambda: calls["ide"] > 0, timeout=5.0)  # automatic cycle after TTL ran
        assert _wait(
            lambda: service.get_snapshot()["sources"]["antigravity"].get("status_label") == AGY_GONE
        )
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["status"] == "unknown"
        assert card["buckets"] == []
        assert card["refresh_available"] is True
        assert card["cli_quota_last_observed_at"] is not None
        assert calls["cli"] == 1  # still no agy polling
    finally:
        service.close()


def test_renewal_is_explicit_and_restores_quota(tmp_path, monkeypatch):
    calls = _install(monkeypatch, ttl=0.3)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(lambda: calls["ide"] > 0, timeout=5.0)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["refresh_available"])
        # Explicit renewal respects the per-source minimum interval; wait for the window to open.
        assert _wait(lambda: service.request_refresh("antigravity") == "queued", timeout=10.0)
        assert _wait(lambda: calls["cli"] == 2)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["buckets"])
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["status"] == "available"
        assert card["refresh_available"] is False
    finally:
        service.close()


def test_revoke_forgets_explicit_agy_quota_memory(tmp_path, monkeypatch):
    _install(monkeypatch, ttl=60.0)
    service = web._SourceService(tmp_path)
    try:
        service.set_consent("antigravity_auto", True)
        assert _wait(lambda: service.get_snapshot()["sources"]["antigravity"]["buckets"])
        assert service.agy_cli_last_observed_at is not None
        service.set_consent("antigravity_auto", False)
        assert service.agy_cli_last_observed_at is None
        assert service.agy_cli_quota_expired is False
        card = service.get_snapshot()["sources"]["antigravity"]
        assert card["buckets"] == []
        assert card.get("cli_quota_last_observed_at") is None
    finally:
        service.close()


def test_hud_renewal_label_and_button_follow_public_state(qapp):
    from neuralmeter.ui.hud import HudWindow

    hud = HudWindow()
    try:
        stamp = (datetime.now(UTC) - timedelta(minutes=7)).isoformat().replace("+00:00", "Z")
        hud.set_antigravity_status(
            {
                "status": "unknown",
                "consent": True,
                "refresh_available": True,
                "cli_quota_last_observed_at": stamp,
            }
        )
        assert hud.antigravity_status.text().startswith("Atualizado há 7 min")
        assert "Atualize para renovar" in hud.antigravity_status.text()
        assert hud.antigravity_refresh_button.isHidden() is False

        # Unparseable observation stamp after a lost quota: neutral gone-label, not a fake age.
        hud.set_antigravity_status(
            {
                "status": "unknown",
                "consent": True,
                "refresh_available": True,
                "cli_quota_last_observed_at": "not-a-date",
            }
        )
        assert hud.antigravity_status.text() == AGY_GONE

        hud.set_antigravity_status(
            {"status": "available", "consent": True, "refresh_available": False}
        )
        assert hud.antigravity_refresh_button.isHidden() is True
    finally:
        hud.close()


def test_hud_refresh_button_calls_callback(qapp):
    from neuralmeter.ui.hud import HudWindow

    hud = HudWindow()
    calls = []
    try:
        hud.set_agy_refresh_callback(lambda: calls.append("refresh"))
        hud.antigravity_refresh_button.click()
        assert calls == ["refresh"]
    finally:
        hud.close()
