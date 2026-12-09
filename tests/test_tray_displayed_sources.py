"""Tray "Quotas exibidas…" uses the live display state and writes only what the user changed."""

from __future__ import annotations

from PySide6.QtWidgets import QDialog

import neuralmeter.ui.tray as tray_mod
from neuralmeter.ui.hud import HudWindow
from neuralmeter.ui.quota_visibility_dialog import QuotaVisibilityDialog
from neuralmeter.ui.tray import build_tray


class _Harness:
    """A fake shared service: holds state, merges partial writes like _SourceService does."""

    def __init__(self):
        self.state = {"claude": True, "codex": True, "antigravity": True}
        self.writes: list[dict] = []

    def provider(self) -> dict:
        return dict(self.state)

    def write(self, changed: dict) -> None:
        self.writes.append(dict(changed))
        self.state = {**self.state, **changed}


def _open_tray(qapp, monkeypatch, harness: _Harness, during_open):
    opened: list[dict] = []

    class Dialog(QuotaVisibilityDialog):
        def exec(self):  # noqa: D401 - modal stand-in
            opened.append(dict(self.displayed_selection()))
            during_open(self)
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(tray_mod, "QuotaVisibilityDialog", Dialog)
    tray = build_tray(
        HudWindow(),
        lambda: None,
        displayed_sources=harness.provider(),
        on_displayed_sources_changed=harness.write,
        get_displayed_sources=harness.provider,
    )
    return tray, opened


def test_dialog_opens_with_value_changed_in_service(qapp, monkeypatch):
    harness = _Harness()
    harness.state["codex"] = False  # changed by Dashboard/Conexões before opening
    tray, opened = _open_tray(qapp, monkeypatch, harness, during_open=lambda d: None)
    tray._configure_quota_visibility()
    assert opened == [{"claude": True, "codex": False, "antigravity": True}]


def test_accept_without_change_writes_nothing(qapp, monkeypatch):
    harness = _Harness()
    tray, opened = _open_tray(qapp, monkeypatch, harness, during_open=lambda d: None)
    tray._configure_quota_visibility()
    assert harness.writes == []
    assert harness.state == {"claude": True, "codex": True, "antigravity": True}


def test_toggle_and_back_writes_nothing(qapp, monkeypatch):
    harness = _Harness()

    def toggle_twice(dialog):
        dialog.display_checkboxes["claude"].setChecked(False)
        dialog.display_checkboxes["claude"].setChecked(True)

    tray, _opened = _open_tray(qapp, monkeypatch, harness, during_open=toggle_twice)
    tray._configure_quota_visibility()
    assert harness.writes == []


def test_external_change_while_open_is_not_reverted(qapp, monkeypatch):
    harness = _Harness()

    def user_and_dashboard(dialog):
        # User hides Claude in the dialog; meanwhile the Dashboard hides Codex in the service.
        dialog.display_checkboxes["claude"].setChecked(False)
        harness.state["codex"] = False

    tray, _opened = _open_tray(qapp, monkeypatch, harness, during_open=user_and_dashboard)
    tray._configure_quota_visibility()
    # Only the user's change is written; the external Codex change survives.
    assert harness.writes == [{"claude": False}]
    assert harness.state == {"claude": False, "codex": False, "antigravity": True}
    # Cached copy now reflects the service, not the dialog's stale snapshot.
    assert tray.displayed_sources == {"claude": False, "codex": False, "antigravity": True}


def test_changed_displayed_sources_reports_only_toggled_keys(qapp):
    dialog = QuotaVisibilityDialog(None, None, displayed={"claude": True, "codex": False})
    try:
        assert dialog.changed_displayed_sources() == {}
        dialog.display_checkboxes["antigravity"].setChecked(False)
        dialog.display_checkboxes["codex"].setChecked(True)
        assert dialog.changed_displayed_sources() == {"antigravity": False, "codex": True}
    finally:
        dialog.close()
