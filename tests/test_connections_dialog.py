import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QRect, Qt
from PySide6.QtGui import (
    QDesktopServices,
    QFont,
    QFontDatabase,
    QFontInfo,
    QFontMetrics,
    QKeyEvent,
    QRawFont,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QPushButton, QScrollArea, QWidget

from neuralmeter.antigravity_cli import AntigravityCliDiscovery
from neuralmeter.ui.connections_dialog import GUIDE_URLS, ConnectionsDialog


def pump_until(qapp, predicate, timeout=1):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.002)
    qapp.processEvents()
    assert predicate()


def test_discovery_is_read_only_and_does_not_enable_consent(qapp, monkeypatch):
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_claude", lambda: "C:/claude.exe"
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_codex", lambda: ("C:/codex.exe", None)
    )
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_args: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(None, None),
    )
    changes = []
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda source, enabled: changes.append((source, enabled)),
    )
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert "Instalado" in dialog._rows["claude"]["installation"].text()
    assert "Instalado" in dialog._rows["codex"]["installation"].text()
    assert "Não encontrado" in dialog._rows["antigravity_auto"]["installation"].text()
    assert changes == []
    assert not dialog._enabled["claude"]
    dialog.close()


def test_connect_detected_requires_discovery_and_uses_explicit_opt_in(qapp, monkeypatch):
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_claude", lambda: "C:/claude.exe"
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_codex",
        lambda: None,
    )
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_args: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(None, None),
    )
    changes = []
    refreshes = []
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda source, enabled: changes.append((source, enabled)),
        on_refresh=refreshes.append,
    )
    assert not dialog._rows["claude"]["action"].isEnabled()
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert dialog._connect_detected.isEnabled()
    dialog.connect_detected()
    assert changes == [("claude", True)]
    assert dialog._enabled["claude"]
    assert not dialog._connect_detected.isEnabled()
    assert "Autorizada" in dialog._rows["claude"]["consent"].text()
    assert dialog._refresh.isEnabled()
    dialog._refresh.click()
    assert refreshes == [("claude",)]
    dialog._toggle("claude")
    assert changes[-1] == ("claude", False)
    dialog.update_status("claude", "quota_unavailable", "authenticated")
    qapp.processEvents()
    assert "Autenticação: sessão reconhecida" in dialog._rows["claude"]["auth"].text()
    assert "sessão autenticada não prova quota disponível" in dialog._rows["claude"]["quota"].text()
    assert "Coleta: Não autorizada" in dialog._rows["claude"]["consent"].text()
    dialog._toggle("claude")
    assert not dialog._connect_detected.isEnabled()
    dialog._toggle("claude")
    assert dialog._connect_detected.isEnabled()
    dialog.close()


def test_small_dialog_uses_scrollable_cards_without_hiding_source_states(qapp):
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.resize(400, 320)
    dialog.show()
    qapp.processEvents()
    assert dialog.width() == 400
    assert dialog.height() == 320
    assert dialog._scroll.widgetResizable()
    assert dialog._scroll.verticalScrollBar().maximum() > 0
    assert set(dialog._rows) == {
        "claude",
        "codex",
        "antigravity_auto",
        "antigravity_cli",
        "claude_history",
        "codex_history",
    }
    assert all(row["installation"].isVisible() for row in dialog._rows.values())
    dialog.close()


def _global_rect(widget, rect=None):
    local = rect if rect is not None else widget.rect()
    return QRect(widget.mapToGlobal(local.topLeft()), local.size())


def _assert_inside_ancestor_contents(widget, target_rect):
    ancestor = widget.parentWidget()
    while ancestor is not None:
        if isinstance(ancestor, QScrollArea):
            visible_rect = _global_rect(ancestor.viewport())
            assert visible_rect.contains(target_rect)
        contents = ancestor.contentsRect()
        contents_global = _global_rect(ancestor, contents)
        assert contents_global.contains(target_rect), type(ancestor).__name__
        ancestor = ancestor.parentWidget()


def _scale_widget_fonts(root, scale):
    for widget in (root, *root.findChildren(QWidget)):
        font = widget.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * scale)
            widget.setFont(font)


@pytest.mark.parametrize(
    ("size", "font_scale"),
    [((540, 530), 1.0), ((400, 320), 1.0), ((400, 320), 1.4)],
)
def test_connections_controls_fit_ancestors_and_scroll_focus_without_clipping(
    qapp, size, font_scale
):
    toggles = []
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda source, enabled: toggles.append((source, enabled)),
    )
    base_font_size = dialog.font().pointSizeF()
    _scale_widget_fonts(dialog, font_scale)
    dialog.resize(*size)
    dialog.show()
    dialog.activateWindow()
    qapp.processEvents()

    assert (dialog.width(), dialog.height()) == size
    assert "background:#11151b" in dialog.styleSheet()
    assert "background:#202936" in dialog.styleSheet()
    assert dialog.guide_button.text() == "Guias dos CLIs"
    assert dialog.guide_button.accessibleName() == "Como instalar/conectar CLIs"
    assert dialog._discovery.accessibleName() == "Procurar CLIs novamente"
    assert dialog._refresh.accessibleName() == "Atualizar leituras autorizadas"
    assert not dialog._refresh_feedback.isVisible()

    buttons = dialog.findChildren(QPushButton)
    source_actions = {id(row["action"]) for row in dialog._rows.values()}
    for button in buttons:
        metrics = QFontMetrics(button.font())
        assert metrics.horizontalAdvance(button.text()) + 18 <= button.width(), button.text()
        if id(button) not in source_actions:
            _assert_inside_ancestor_contents(button, _global_rect(button))

    for row in dialog._rows.values():
        action = row["action"]
        assert action.font().pointSizeF() == pytest.approx(base_font_size * font_scale)
        if action.isEnabled():
            action.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            dialog._scroll.ensureWidgetVisible(action, 6, 6)
        qapp.processEvents()
        if action.isEnabled():
            assert action.hasFocus()
        viewport = dialog._scroll.viewport()
        action_rect = _global_rect(action)
        assert viewport.height() >= action.height() + 8
        assert _global_rect(viewport).contains(action_rect)
        _assert_inside_ancestor_contents(action, action_rect)

    dialog._connect_detected.click()
    assert toggles == []
    target = dialog._rows["claude_history"]["action"]
    target.setFocus(Qt.FocusReason.OtherFocusReason)
    qapp.processEvents()
    QTest.keyClick(target, Qt.Key.Key_Space)
    assert toggles == [("claude_history", True)]
    assert target.accessibleName() == "Desativar histórico local"
    QTest.mouseClick(target, Qt.MouseButton.LeftButton, pos=target.rect().center())
    assert toggles == [("claude_history", True), ("claude_history", False)]
    assert target.accessibleName() == "Permitir histórico local"
    disabled = dialog._rows["claude"]["action"]
    assert not disabled.isEnabled()
    QTest.mouseClick(disabled, Qt.MouseButton.LeftButton, pos=disabled.rect().center())
    assert toggles == [("claude_history", True), ("claude_history", False)]
    dialog.close()


def test_antigravity_cli_detected_but_unsupported_never_grants_opt_in(qapp, monkeypatch, tmp_path):
    executable = tmp_path / "agy.exe"
    executable.touch()
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", lambda: None)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", lambda: None)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_args: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(executable, "1.5.9"),
    )
    changes = []
    observed = []
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda *args: changes.append(args),
        on_discovered=lambda source, status: observed.append((source, status)),
    )
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    row = dialog._rows["antigravity_cli"]
    assert "Leitura local disponível após opt-in" in row["installation"].text()
    assert "Histórico: aguardando leitura autorizada" in row["quota"].text()
    assert "Histórico local: Não autorizada" in row["consent"].text()
    assert not row["action"].isEnabled()
    quota_row = dialog._rows["antigravity_auto"]
    assert "quota não disponível por esta alternativa" in quota_row["quota"].text().lower()
    assert all(
        token not in quota_row[key].text()
        for key in ("installation", "auth", "consent", "quota")
        for token in ("CLI", "IDE")
    )
    assert "Coleta: Não autorizada" in quota_row["consent"].text()
    history_card_labels = [
        label.text() for label in row["action"].parentWidget().findChildren(QLabel)
    ]
    assert any("Histórico local (opcional)" in label for label in history_card_labels)
    assert "Antigravity CLI" not in history_card_labels
    assert dialog._enabled["antigravity_auto"] is False
    assert not dialog._connect_detected.isEnabled()
    dialog.connect_detected()
    assert changes == []
    assert observed == [
        (
            "antigravity_cli",
            {"status": "quota_unsupported", "version": "1.5.9"},
        )
    ]
    dialog.close()


def test_codex_discovery_failure_preserves_antigravity_local_discovery_state(
    qapp, monkeypatch, tmp_path
):
    exe = tmp_path / "agy.exe"
    exe.touch()
    ide = tmp_path / "Antigravity"
    ide.mkdir()
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", lambda: None)

    def fail_codex():
        raise OSError("private diagnostic must not escape")

    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", fail_codex)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: ide)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available",
        lambda *_: (_ for _ in ()).throw(OSError("listener failure")),
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(exe, "1.5.9"),
    )
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert dialog._locations["antigravity_cli"] == str(exe)
    assert dialog._versions["antigravity_cli"] == "1.5.9"
    assert dialog._quota_status["antigravity_auto"] == "server_not_found"
    assert "Descoberta indisponível" in dialog._rows["codex"]["installation"].text()
    assert "descoberta indisponível" in dialog._rows["codex"]["quota"].text()
    assert not dialog._rows["antigravity_cli"]["action"].isEnabled()
    assert dialog._locations["antigravity_auto"] == str(ide)
    assert (
        "fonte local identificada"
        in dialog._rows["antigravity_auto"]["installation"].text().lower()
    )
    assert "serviço indisponível" in dialog._rows["antigravity_auto"]["installation"].text()
    assert all(
        token not in dialog._rows["antigravity_auto"][key].text()
        for key in ("installation", "auth", "consent", "quota")
        for token in ("CLI", "IDE")
    )
    assert "private diagnostic" not in dialog._rows["codex"]["installation"].text()
    dialog.close()


def test_antigravity_cli_discovery_failure_preserves_claude_and_codex(qapp, monkeypatch):
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_claude", lambda: "C:/claude.exe"
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_codex", lambda: ("C:/codex.exe", None)
    )
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_: False
    )

    def fail_agy():
        raise OSError("credential-like private diagnostic")

    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_antigravity_cli", fail_agy)
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert dialog._locations["claude"] == "C:/claude.exe"
    assert dialog._locations["codex"] == "C:/codex.exe"
    assert "Instalado" in dialog._rows["claude"]["installation"].text()
    assert "Instalado" in dialog._rows["codex"]["installation"].text()
    assert "Descoberta indisponível" in dialog._rows["antigravity_cli"]["installation"].text()
    assert "credential-like" not in dialog._rows["antigravity_cli"]["installation"].text()
    assert not dialog._rows["antigravity_cli"]["action"].isEnabled()
    dialog.close()


def test_stale_discovery_result_is_ignored_and_close_fences_callback(qapp):
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog._discovery_generation = 3
    dialog._show_discovery(
        {
            "generation": 2,
            "errors": {},
            "claude": "C:/stale.exe",
            "codex": None,
            "antigravity": None,
            "antigravity_cli": (None, None),
        }
    )
    assert dialog._locations["claude"] is None


def test_real_dialog_close_reopen_starts_new_generation_and_applies_fresh_agy(
    qapp, monkeypatch, tmp_path
):
    exe = tmp_path / "agy.exe"
    exe.touch()
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_codex",
        lambda: (_ for _ in ()).throw(OSError("fresh source failure")),
    )
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(exe, "1.5.9"),
    )
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.show()
    qapp.processEvents()
    old_epoch = dialog._discovery_generation
    dialog.close()
    assert dialog._closed is True
    dialog.show()
    qapp.processEvents()
    assert dialog._closed is False
    assert dialog._discovery_generation > old_epoch
    dialog.discover()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert dialog._locations["antigravity_cli"] == str(exe)
    assert dialog._versions["antigravity_cli"] == "1.5.9"
    assert "Descoberta indisponível" in dialog._rows["codex"]["installation"].text()
    assert "descoberta indisponível" in dialog._rows["codex"]["quota"].text()
    fresh_epoch = dialog._discovery_generation
    dialog._result.ready.emit(
        {
            "generation": old_epoch,
            "errors": {"antigravity_cli": True},
            "antigravity_cli": (None, None),
        }
    )
    qapp.processEvents()
    assert dialog._discovery_generation == fresh_epoch
    assert dialog._locations["antigravity_cli"] == str(exe)
    assert dialog._versions["antigravity_cli"] == "1.5.9"
    assert dialog._quota_status["antigravity_auto"] == "quota_unsupported"
    dialog.close()


def test_close_while_discovery_future_active_suppresses_late_result(qapp, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def blocked_claude_probe():
        started.set()
        assert release.wait(timeout=2)
        return "C:/late-claude.exe"

    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", blocked_claude_probe)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", lambda: None)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(None, None),
    )
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.discover()
    assert started.wait(timeout=1)
    dialog.close()
    release.set()
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and dialog._executor._threads:
        if all(not thread.is_alive() for thread in dialog._executor._threads):
            break
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    assert dialog._closed is True
    assert dialog._locations["claude"] is None


def test_reopen_without_explicit_discovery_click_does_not_probe(qapp, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_claude",
        lambda: calls.append("claude"),
    )
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", lambda: None)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(None, None),
    )
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity": False}, lambda *_: None
    )
    dialog.show()
    deadline = time.monotonic() + 0.05
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.002)
    assert calls == []
    dialog.close()
    dialog.show()
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.002)
    assert calls == []
    assert dialog._discovery.isEnabled()
    dialog.close()


def test_discovery_button_recovers_after_close_reopen_with_active_future(qapp, monkeypatch):
    started = [threading.Event() for _ in range(3)]
    releases = [threading.Event() for _ in range(3)]
    calls = 0

    def claude_probe():
        nonlocal calls
        index = calls
        calls += 1
        started[index].set()
        assert releases[index].wait(timeout=2)
        return f"C:/result-{index}.exe"

    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", claude_probe)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", lambda: None)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog._antigravity_install", lambda: None)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available", lambda *_: False
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.discover_antigravity_cli",
        lambda: AntigravityCliDiscovery(None, None),
    )
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity": False}, lambda *_: None
    )
    dialog.show()
    qapp.processEvents()
    dialog._discovery.click()
    assert started[0].wait(timeout=1)
    assert not dialog._discovery.isEnabled()
    dialog.close()
    dialog.show()
    qapp.processEvents()

    # Reopen alone does not probe; explicit click queues one replacement, serially.
    assert dialog._discovery.isEnabled()
    assert calls == 1
    dialog._discovery.click()
    assert not dialog._discovery.isEnabled()
    releases[0].set()
    pump_until(qapp, started[1].is_set)
    qapp.processEvents()
    assert not dialog._discovery.isEnabled()
    assert dialog._locations["claude"] is None

    # Repeated close/show supersedes queued result; next run still owns button state.
    dialog.close()
    dialog.show()
    qapp.processEvents()
    assert dialog._discovery.isEnabled()
    assert calls == 2
    dialog._discovery.click()
    assert not dialog._discovery.isEnabled()
    releases[1].set()
    pump_until(qapp, started[2].is_set)
    qapp.processEvents()
    assert not dialog._discovery.isEnabled()
    assert dialog._locations["claude"] is None
    releases[2].set()
    pump_until(qapp, lambda: dialog._discovery.isEnabled())
    assert calls == 3
    assert dialog._locations["claude"] == "C:/result-2.exe"
    dialog.close()
    dialog.show()
    qapp.processEvents()
    assert dialog._discovery.isEnabled()
    assert calls == 3
    assert dialog._locations["claude"] == "C:/result-2.exe"
    dialog.close()


def test_persistently_connected_source_reports_install_auth_consent_and_quota_separately(qapp):
    dialog = ConnectionsDialog(
        {"claude": True, "codex": False, "antigravity_auto": False}, lambda *_: None
    )
    dialog.update_status("claude", "available", "authenticated")
    qapp.processEvents()
    row = dialog._rows["claude"]
    assert "Instalação: Instalado" in row["installation"].text()
    assert "Autenticação: sessão reconhecida" in row["auth"].text()
    assert "Coleta: Autorizada" in row["consent"].text()
    assert "Quota: consulta recebida" in row["quota"].text()
    dialog.close()


def test_cli_guide_button_shows_manual_guides_without_discovery_or_consent(qapp, monkeypatch):
    opened = []
    toggles = []
    urls = (
        "https://code.claude.com/docs/en/quickstart",
        "https://code.claude.com/docs/en/setup",
        "https://code.claude.com/docs/en/authentication",
        "https://developers.openai.com/codex/cli/",
        "https://developers.openai.com/codex/auth/",
        "https://antigravity.google/docs/getting-started/",
        "https://antigravity.google/docs/install/",
        "https://antigravity.google/docs/cli/commands/usage/",
    )

    def unexpected_discovery(*_args, **_kwargs):
        raise AssertionError("guide must not start discovery")

    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_claude", unexpected_discovery)
    monkeypatch.setattr("neuralmeter.ui.connections_dialog.discover_codex", unexpected_discovery)
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog._antigravity_install", unexpected_discovery
    )
    monkeypatch.setattr(
        "neuralmeter.ui.connections_dialog.antigravity_endpoint_available",
        unexpected_discovery,
    )
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )

    dialog = ConnectionsDialog(enabled={}, on_toggle=toggles.append)
    dialog.show()
    qapp.processEvents()
    dialog.guide_button.click()
    qapp.processEvents()
    guide = dialog._guide_dialog

    assert guide.isVisible()
    assert guide.styleSheet() == dialog.styleSheet()
    assert "QWidget#guideBody" in guide.styleSheet()
    assert "QWidget#connectionCards" in dialog.styleSheet()
    assert set(guide.guide_links) == {"Claude Code", "Codex CLI", "Antigravity"}
    assert GUIDE_URLS == frozenset(urls)
    assert (
        "não envie prompt de teste"
        in guide.guide_links["Claude Code"].parentWidget().findChild(QLabel).text().lower()
    )
    for url in urls:
        links = [label for label in guide.findChildren(QLabel) if url in label.text()]
        assert len(links) == 1
        link = links[0]
        assert link.accessibleName()
        assert link.accessibleDescription()
        assert link.textInteractionFlags() & Qt.TextInteractionFlag.TextBrowserInteraction
        assert not link.openExternalLinks()
        link.linkActivated.emit(url)
    assert opened == list(urls)

    guide._open_guide("https://antigravity.google.evil/docs/install/")
    guide._open_guide("javascript:alert(1)")
    assert opened == list(urls)
    assert toggles == []
    assert dialog._searched is False
    assert not any(dialog._enabled.values())
    dialog.close()


_GUIDE_KEYBOARD_URLS = {
    "Claude Code": (
        "https://code.claude.com/docs/en/quickstart",
        "https://code.claude.com/docs/en/setup",
        "https://code.claude.com/docs/en/authentication",
    ),
    "Codex CLI": (
        "https://developers.openai.com/codex/cli/",
        "https://developers.openai.com/codex/auth/",
    ),
    "Antigravity": (
        "https://antigravity.google/docs/getting-started/",
        "https://antigravity.google/docs/install/",
        "https://antigravity.google/docs/cli/commands/usage/",
    ),
}


def _install_guide_keyboard_guards(monkeypatch, opened):
    def unexpected_discovery(*_args, **_kwargs):
        raise AssertionError("guide keyboard must not start discovery")

    for name in (
        "discover_claude",
        "discover_codex",
        "_antigravity_install",
        "antigravity_endpoint_available",
        "discover_antigravity_cli",
    ):
        monkeypatch.setattr(f"neuralmeter.ui.connections_dialog.{name}", unexpected_discovery)
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )


def _use_segoe_font_140(qapp):
    previous = qapp.font()
    assert any(family.casefold() == "segoe ui" for family in QFontDatabase.families())
    font = QFont("Segoe UI")
    font.setPointSizeF(9.0 * 1.4)
    assert QFontInfo(font).family().casefold() == "segoe ui"
    raw_font = QRawFont.fromFont(font)
    glyphs = "áÁãÃçÇéÉíÍóÓúÚõÕ"
    assert all(raw_font.supportsCharacter(ord(char)) for char in glyphs)
    qapp.setFont(font)
    return previous


def _exercise_guide_keyboard_cycle(qapp, opened, changes, refreshes):
    cycle_start = len(opened)
    dialog = None

    def open_dialog():
        created = ConnectionsDialog(
            {
                "claude": False,
                "codex": False,
                "antigravity_auto": False,
                "antigravity_cli": False,
            },
            lambda *args: changes.append(args),
            on_refresh=lambda sources: refreshes.append(sources) or {},
        )
        created.show()
        created.guide_button.setFocus()
        qapp.processEvents()
        QTest.keyClick(created.guide_button, Qt.Key.Key_Return)
        qapp.processEvents()
        guide_dialog = created._guide_dialog
        assert guide_dialog is not None and guide_dialog.isVisible()
        for widget in (
            created,
            guide_dialog,
            guide_dialog.close_button,
            *guide_dialog.guide_links.values(),
        ):
            assert QFontInfo(widget.font()).family().casefold() == "segoe ui"
            assert widget.font().pointSizeF() == pytest.approx(12.6)
        return created, guide_dialog

    def dispose_dialog(owner):
        if owner._guide_dialog is not None:
            owner._guide_dialog.close()
        owner.close()
        owner.shutdown()
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

    try:
        dialog, guide = open_dialog()

        for title, urls in _GUIDE_KEYBOARD_URLS.items():
            link = guide.guide_links[title]
            assert link.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard
            assert not link.openExternalLinks()
            link.setFocus()
            qapp.processEvents()
            for url in urls:
                QTest.keyClick(link, Qt.Key.Key_Tab)
                qapp.processEvents()
                assert guide.focusWidget() is link
                for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    before = len(opened)
                    QTest.keyClick(link, key)
                    qapp.processEvents()
                    assert opened[before:] == [url]

        assert set(opened[cycle_start:]) == GUIDE_URLS
        assert len(opened) - cycle_start == 16
        before = len(opened)
        guide._open_guide("https://antigravity.google.evil/docs/install/")
        guide._open_guide("javascript:alert(1)")
        assert opened[before:] == []
        first_close_clicks = []
        guide.close_button.clicked.connect(lambda: first_close_clicks.append(True))
        guide.close_button.setFocus()
        QTest.keyClick(guide.close_button, Qt.Key.Key_Space)
        qapp.processEvents()
        assert not guide.isVisible()
        assert first_close_clicks == [True]
        dispose_dialog(dialog)
        dialog = None

        dialog, guide = open_dialog()
        reverse_start = len(opened)
        for title, urls in _GUIDE_KEYBOARD_URLS.items():
            link = guide.guide_links[title]
            assert link.textInteractionFlags() & Qt.TextInteractionFlag.LinksAccessibleByKeyboard
            assert not link.openExternalLinks()
            link.setFocus()
            qapp.processEvents()
            for url in reversed(urls):
                QTest.keyClick(link, Qt.Key.Key_Tab, Qt.KeyboardModifier.ShiftModifier)
                qapp.processEvents()
                assert guide.focusWidget() is link
                for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    before = len(opened)
                    QTest.keyClick(link, key)
                    qapp.processEvents()
                    assert opened[before:] == [url]
        assert set(opened[reverse_start:]) == GUIDE_URLS
        assert len(opened) - reverse_start == 16
        close_clicks = []
        guide.close_button.clicked.connect(lambda: close_clicks.append(True))

        def reopen_guide():
            dialog.activateWindow()
            qapp.processEvents()
            QTest.mouseClick(dialog.guide_button, Qt.MouseButton.LeftButton)
            qapp.processEvents()
            reopened = dialog._guide_dialog
            assert reopened is not None and reopened.isVisible()
            return reopened

        guide.close_button.setFocus()
        QTest.keyClick(guide.close_button, Qt.Key.Key_Tab)
        qapp.processEvents()
        assert guide.focusWidget() is not guide.close_button
        guide.close_button.setFocus()
        qapp.processEvents()
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            guide.close_button.setFocus()
            qapp.processEvents()
            before = len(close_clicks)
            QTest.keyClick(guide.close_button, key)
            qapp.processEvents()
            assert not guide.isVisible()
            assert close_clicks[before:] == [True]
            guide = reopen_guide()

        guide.close_button.setFocus()
        repeated = QKeyEvent(
            QEvent.Type.KeyPress,
            Qt.Key.Key_Return,
            Qt.KeyboardModifier.NoModifier,
            "",
            True,
            1,
        )
        QCoreApplication.sendEvent(guide.close_button, repeated)
        QTest.keyRelease(guide.close_button, Qt.Key.Key_Return)
        assert guide.isVisible()
        assert close_clicks == [True, True, True]

        guide.guide_links["Claude Code"].setFocus()
        qapp.processEvents()
        QTest.keyClick(guide.close_button, Qt.Key.Key_Return)
        assert guide.isVisible()
        guide.close_button.setEnabled(False)
        QTest.keyClick(guide.close_button, Qt.Key.Key_Enter)
        assert guide.isVisible()
        guide.close_button.setEnabled(True)
        QTest.keyClick(guide, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert not guide.isVisible()
        assert close_clicks == [True, True, True]
        assert changes == []
        assert refreshes == []
        assert dialog._searched is False
        assert not any(dialog._enabled.values())
        return {"urls": len(GUIDE_URLS), "activations": len(opened) - cycle_start}
    finally:
        if dialog is not None:
            dispose_dialog(dialog)


def test_guide_keyboard_all_links(qapp, monkeypatch):
    opened = []
    changes = []
    refreshes = []
    _install_guide_keyboard_guards(monkeypatch, opened)
    previous_font = _use_segoe_font_140(qapp)
    try:
        result = _exercise_guide_keyboard_cycle(qapp, opened, changes, refreshes)
        assert result == {"urls": 8, "activations": 32}
    finally:
        qapp.setFont(previous_font)


def test_guide_keyboard_stability(qapp, monkeypatch):
    opened = []
    changes = []
    refreshes = []
    _install_guide_keyboard_guards(monkeypatch, opened)
    previous_font = _use_segoe_font_140(qapp)
    try:
        cycles = [
            _exercise_guide_keyboard_cycle(qapp, opened, changes, refreshes) for _ in range(30)
        ]

        assert len(cycles) == 30
        assert all(cycle == {"urls": 8, "activations": 32} for cycle in cycles)
        assert changes == []
        assert refreshes == []
    finally:
        qapp.setFont(previous_font)


def test_connections_refresh_feedback_uses_actual_source_results(qapp):
    calls = []

    def refresh(sources):
        calls.append(sources)
        return {
            "claude": "queued",
            "antigravity": "cooldown",
            "antigravity_cli": "not_authorized",
        }

    dialog = ConnectionsDialog(
        {"claude": True, "antigravity_auto": True, "antigravity_cli": True},
        lambda *_args: None,
        on_refresh=refresh,
    )

    dialog._refresh.click()

    assert len(calls) == 1
    assert calls[0] == ("claude", "antigravity", "antigravity_cli")
    assert dialog._refresh_feedback.text() == "fila 1 · cooldown 1 · sem opt-in 1"
    assert "antigravity_cli: not_authorized" in dialog._refresh_feedback.toolTip()
    dialog._on_refresh = lambda sources: {source: "in_progress" for source in sources}
    dialog._request_refresh()
    assert dialog._refresh_feedback.text() == "em curso 3"
    dialog._on_refresh = lambda sources: {source: "not_authorized" for source in sources}
    dialog._request_refresh()
    assert dialog._refresh_feedback.text() == "sem opt-in 3"
    dialog.close()


@pytest.mark.parametrize(
    ("initial", "requested", "authoritative", "authoritative_status"),
    [
        (False, True, False, "quota_unavailable"),
        (True, False, True, "available"),
    ],
)
def test_toggle_keeps_authoritative_consent_and_status_after_callback_rollback(
    qapp, initial, requested, authoritative, authoritative_status
):
    calls = []
    dialog = None

    def toggle(source, enabled):
        calls.append((source, enabled))
        dialog.set_enabled(source, authoritative)
        dialog.update_status(source, authoritative_status, "authenticated")

    dialog = ConnectionsDialog({"claude": initial}, toggle)
    dialog._toggle("claude")

    assert calls == [("claude", requested)]
    assert dialog._enabled["claude"] is authoritative
    assert dialog._quota_status["claude"] == authoritative_status
    assert dialog._auth_status["claude"] == "authenticated"
    dialog.close()


@pytest.mark.parametrize(
    ("size", "font_scale"),
    [((540, 530), 1.0), ((400, 320), 1.0), ((400, 320), 1.4)],
)
def test_mixed_refresh_feedback_stays_visible_with_scrollable_cards(qapp, size, font_scale):
    dialog = ConnectionsDialog(
        {"claude": True, "antigravity_auto": True, "antigravity_cli": True},
        lambda *_args: None,
        on_refresh=lambda _sources: {
            "claude": "queued",
            "antigravity": "cooldown",
            "antigravity_cli": "not_authorized",
        },
    )
    _scale_widget_fonts(dialog, font_scale)
    dialog.resize(*size)
    dialog.show()
    qapp.processEvents()

    dialog._request_refresh()
    qapp.processEvents()
    assert dialog._refresh_feedback.isVisible()
    assert "fila 1" in dialog._refresh_feedback.text()
    assert "cooldown 1" in dialog._refresh_feedback.text()
    assert "sem opt-in 1" in dialog._refresh_feedback.text()
    _assert_inside_ancestor_contents(
        dialog._refresh_feedback, _global_rect(dialog._refresh_feedback)
    )
    source_actions = {id(row["action"]) for row in dialog._rows.values()}
    for button in dialog.findChildren(QPushButton):
        if id(button) not in source_actions:
            _assert_inside_ancestor_contents(button, _global_rect(button))
    for row in dialog._rows.values():
        action = row["action"]
        if action.isEnabled():
            action.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            dialog._scroll.ensureWidgetVisible(action, 6, 6)
        qapp.processEvents()
        assert dialog._scroll.viewport().height() >= action.height() + 8
        action_rect = _global_rect(action)
        assert _global_rect(dialog._scroll.viewport()).contains(action_rect)
        _assert_inside_ancestor_contents(action, action_rect)
    dialog.close()


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_connections_dialog_enter_clicks_only_focused_button_once(qapp, key):
    changes = []
    refreshes = []
    dialog = ConnectionsDialog(
        {"claude": True, "codex": False, "antigravity_auto": False},
        lambda source, enabled: changes.append((source, enabled)),
        on_refresh=lambda sources: refreshes.append(sources) or {},
    )
    dialog.show()
    dialog.activateWindow()
    qapp.processEvents()

    dialog._refresh.setFocus()
    qapp.processEvents()
    QTest.keyClick(dialog._refresh, key)
    assert refreshes == [("claude",)]
    assert changes == []

    action = dialog._rows["claude"]["action"]
    action.setFocus()
    qapp.processEvents()
    assert action.hasFocus()
    QTest.keyClick(action, key)
    assert changes == [("claude", False)]
    assert refreshes == [("claude",)]

    dialog.guide_button.setFocus()
    qapp.processEvents()
    QTest.keyClick(dialog.guide_button, key)
    qapp.processEvents()
    assert dialog._guide_dialog is not None and dialog._guide_dialog.isVisible()
    assert changes == [("claude", False)]
    assert dialog._searched is False
    dialog._guide_dialog.close()
    dialog.close()


def test_connections_dialog_enter_ignores_key_repeat_unfocused_and_disabled_buttons(qapp):
    changes = []
    dialog = ConnectionsDialog(
        {"claude": True, "codex": False, "antigravity_auto": False},
        lambda source, enabled: changes.append((source, enabled)),
    )
    dialog.show()
    qapp.processEvents()
    action = dialog._rows["claude"]["action"]
    action.setFocus()
    qapp.processEvents()
    repeated = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_Return,
        Qt.KeyboardModifier.NoModifier,
        "",
        True,
        1,
    )
    QCoreApplication.sendEvent(action, repeated)
    QTest.keyRelease(action, Qt.Key.Key_Return)
    assert changes == []

    dialog.setFocus()
    qapp.processEvents()
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    assert changes == []

    action.setEnabled(False)
    disabled_press = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_Return,
        Qt.KeyboardModifier.NoModifier,
        "",
        False,
        1,
    )
    QCoreApplication.sendEvent(action, disabled_press)
    assert changes == []
    dialog.close()


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_cli_guide_focused_close_button_accepts_enter_once_without_side_effects(qapp, key):
    changes = []
    refreshes = []
    dialog = ConnectionsDialog(
        {"claude": True, "antigravity_auto": False, "antigravity_cli": False},
        lambda *args: changes.append(args),
        on_refresh=lambda sources: refreshes.append(sources),
    )
    dialog.show()
    dialog.guide_button.click()
    qapp.processEvents()
    guide = dialog._guide_dialog
    clicked = []
    finished = []
    accepted = []
    rejected = []
    guide.close_button.clicked.connect(lambda: clicked.append(True))
    guide.finished.connect(finished.append)
    guide.accepted.connect(lambda: accepted.append(True))
    guide.rejected.connect(lambda: rejected.append(True))

    guide.close_button.setFocus()
    qapp.processEvents()
    assert guide.close_button.hasFocus()
    QTest.keyClick(guide.close_button, key)
    qapp.processEvents()

    assert not guide.isVisible()
    assert clicked == [True]
    assert finished == [0]
    assert accepted == []
    assert rejected == [True]
    assert changes == []
    assert refreshes == []
    assert dialog._searched is False
    dialog.close()


def test_cli_guide_close_preserves_space_repeat_unfocused_and_tab_navigation(qapp, monkeypatch):
    changes = []
    opened = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    dialog = ConnectionsDialog(
        {"claude": False, "antigravity_auto": False, "antigravity_cli": False},
        lambda *args: changes.append(args),
    )
    dialog.show()
    dialog.guide_button.setFocus()
    qapp.processEvents()
    QTest.keyClick(dialog.guide_button, Qt.Key.Key_Tab)
    assert dialog.focusWidget() is not dialog.guide_button
    assert changes == []

    dialog.guide_button.click()
    qapp.processEvents()
    guide = dialog._guide_dialog
    close = guide.close_button
    link = guide.guide_links["Claude Code"]
    link.setFocus()
    qapp.processEvents()
    assert link.hasFocus()
    QTest.keyClick(link, Qt.Key.Key_Tab)
    qapp.processEvents()
    assert guide.focusWidget() is link
    QTest.keyClick(link, Qt.Key.Key_Return)
    assert opened == ["https://code.claude.com/docs/en/quickstart"]

    close.setFocus()
    qapp.processEvents()
    repeated = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_Return,
        Qt.KeyboardModifier.NoModifier,
        "",
        True,
        1,
    )
    QCoreApplication.sendEvent(close, repeated)
    QTest.keyRelease(close, Qt.Key.Key_Return)
    assert guide.isVisible()

    QTest.keyClick(guide, Qt.Key.Key_Return)
    assert guide.isVisible()
    QTest.keyClick(close, Qt.Key.Key_Space)
    qapp.processEvents()
    assert not guide.isVisible()
    assert changes == []
    dialog.close()
