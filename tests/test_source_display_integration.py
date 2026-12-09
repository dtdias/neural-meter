"""Hidden source is still read: same reader call count shown vs hidden; consent and cache intact."""

from __future__ import annotations

import time

import neuralmeter.web as web
from neuralmeter.ui.settings import load_settings


def _count_readers(monkeypatch, calls: list[str]) -> None:
    def reader(name):
        def run(_cancel):
            calls.append(name)
            return None

        return run

    monkeypatch.setattr(
        web._SourceService,
        "_readers",
        staticmethod(
            lambda: (
                {source: reader(source) for source in web.SOURCES}
                | {"antigravity_cli_quota": reader("agy_quota")}
            )
        ),
    )
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(lambda: {}))


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_hidden_source_read_count_matches_shown_and_keeps_consent_and_cache(tmp_path, monkeypatch):
    calls: list[str] = []
    _count_readers(monkeypatch, calls)
    clock = [10_000.0]
    service = web._SourceService(tmp_path, monotonic=lambda: clock[0])
    try:
        service.set_consent("claude", True)
        assert _wait_for(lambda: calls.count("claude") >= 1)
        time.sleep(0.2)
        cache_before = service.history_cache
        generation_before = service.workers["claude"].current_generation()
        consent_before = service.get_snapshot()["sources"]["claude"]["consent"]
        flags_before = {
            key: load_settings(tmp_path / "settings.json").get(key)
            for key in ("claude_cli_enabled", "codex_cli_enabled", "antigravity_auto_enabled")
        }

        def one_refresh() -> int:
            clock[0] += 3600  # beyond the per-source minimum interval
            base = calls.count("claude")
            assert service.request_refresh("claude") == "queued"
            assert _wait_for(lambda: calls.count("claude") > base)
            time.sleep(0.2)  # let any extra read surface before counting
            return calls.count("claude") - base

        shown_reads = one_refresh()
        service.set_displayed_sources({"claude": False})
        hidden_reads = one_refresh()

        assert shown_reads == hidden_reads == 1, (shown_reads, hidden_reads)
        snapshot = service.get_snapshot()
        assert snapshot["displayed_sources"]["claude"] is False
        assert "claude" in snapshot["sources"]  # hidden source still in the snapshot
        assert snapshot["sources"]["claude"]["consent"] is consent_before is True
        assert service.history_cache is cache_before
        assert service.workers["claude"].current_generation() == generation_before
        flags_after = {
            key: load_settings(tmp_path / "settings.json").get(key)
            for key in ("claude_cli_enabled", "codex_cli_enabled", "antigravity_auto_enabled")
        }
        assert flags_after == flags_before
    finally:
        service.close()
