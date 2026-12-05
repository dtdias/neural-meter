import threading
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel

from neuralmeter.antigravity_cli import AntigravityCliDiscovery
from neuralmeter.ui.connections_dialog import ConnectionsDialog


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
    dialog.connect_detected()
    assert changes == [("claude", True)]
    assert dialog._enabled["claude"]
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


def test_antigravity_guide_links_are_accessible_and_allowlisted(qapp, monkeypatch):
    opened = []
    toggles = []
    urls = (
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
    guide = dialog.antigravity_guide
    dialog.show()
    qapp.processEvents()

    assert guide.isVisible()
    assert guide.accessibleName()
    assert guide.accessibleDescription()
    assert guide.textInteractionFlags() & Qt.TextInteractionFlag.TextBrowserInteraction
    assert not guide.openExternalLinks()
    for url in urls:
        assert url in guide.text()
        guide.linkActivated.emit(url)
    assert opened == list(urls)

    guide.linkActivated.emit("https://antigravity.google.evil/docs/install/")
    guide.linkActivated.emit("javascript:alert(1)")
    assert opened == list(urls)
    assert toggles == []
    assert dialog._searched is False
    assert not any(dialog._enabled.values())
    dialog.close()
