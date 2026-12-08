"""Per-source history cache revocation through the real service settings path (synthetic)."""

from __future__ import annotations

import pytest

from neuralmeter import web
from neuralmeter.cli_history import FileCursor, HistoryCache


def _readers_for(cache: HistoryCache) -> dict:
    def claude_history(cancel):
        return {"status": "unknown"}

    def codex_history(cancel):
        return {"status": "unknown"}

    claude_history.cache = cache
    codex_history.cache = cache
    readers = {
        name: (lambda cancel: {"status": "unknown"})
        for name in (
            "claude",
            "codex",
            "antigravity",
            "antigravity_cli",
            "antigravity_cli_quota",
        )
    }
    readers.update({"claude_history": claude_history, "codex_history": codex_history})
    return readers


def _seed(cache: HistoryCache, source: str, root):
    cursors, epoch = cache.bind(source, [root])
    cursors[str(root / "transcript.jsonl")] = FileCursor(source, (1, 1))
    return cursors, epoch


@pytest.fixture
def service(monkeypatch, tmp_path):
    cache = HistoryCache()
    monkeypatch.setattr(web._SourceService, "_readers", staticmethod(lambda: _readers_for(cache)))
    monkeypatch.setattr(web._SourceService, "_identity_readers", staticmethod(dict))
    (tmp_path / "data").mkdir()
    svc = web._SourceService(tmp_path / "data")
    yield svc, cache, tmp_path
    svc.close()


def test_revoking_claude_clears_only_claude_cursors(service):
    svc, cache, tmp = service
    svc.update_settings({"claude_cli_usage_enabled": True, "codex_cli_usage_enabled": True})
    _seed(cache, "claude", tmp / "claude-root")
    _seed(cache, "codex", tmp / "codex-root")
    svc.update_settings({"claude_cli_usage_enabled": False})
    assert cache.file_count("claude") == 0
    assert cache.file_count("codex") == 1


def test_revoking_codex_clears_only_codex_cursors(service):
    svc, cache, tmp = service
    svc.update_settings({"claude_cli_usage_enabled": True, "codex_cli_usage_enabled": True})
    _seed(cache, "claude", tmp / "claude-root")
    _seed(cache, "codex", tmp / "codex-root")
    svc.update_settings({"codex_cli_usage_enabled": False})
    assert cache.file_count("codex") == 0
    assert cache.file_count("claude") == 1


def test_unrelated_settings_never_clear_history_cache(service):
    svc, cache, tmp = service
    svc.update_settings({"claude_cli_usage_enabled": True, "codex_cli_usage_enabled": True})
    _seed(cache, "claude", tmp / "claude-root")
    _seed(cache, "codex", tmp / "codex-root")
    svc.update_settings({"theme": "aurora", "hud_pos": None})
    assert cache.file_count("claude") == 1
    assert cache.file_count("codex") == 1


def test_write_started_before_clear_is_discarded(service):
    svc, cache, tmp = service
    svc.update_settings({"claude_cli_usage_enabled": True})
    root = tmp / "claude-root"
    stale_cursors, stale_epoch = _seed(cache, "claude", root)
    svc.update_settings({"claude_cli_usage_enabled": False})
    # The worker that bound before the revoke keeps writing into its detached map...
    stale_cursors[str(root / "late.jsonl")] = FileCursor("claude", (2, 2))
    # ...and its listing store is refused by epoch, so nothing reappears after the clear.
    stored = cache.store_listing("claude", [root], [], False, stale_epoch)
    assert stored is False
    assert cache.file_count("claude") == 0
    assert cache.listing_for("claude", [root]) is None


def test_listing_store_accepted_with_current_epoch(service):
    svc, cache, tmp = service
    root = tmp / "claude-root"
    _cursors, epoch = cache.bind("claude", [root])
    assert cache.store_listing("claude", [root], [], False, epoch) is True
    assert cache.listing_for("claude", [root]) == ([], False)


def test_close_empties_all_history_cache(service):
    svc, cache, tmp = service
    _seed(cache, "claude", tmp / "claude-root")
    _seed(cache, "codex", tmp / "codex-root")
    svc.close()
    assert cache.file_count("claude") == 0
    assert cache.file_count("codex") == 0
