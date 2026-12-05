"""Visible CLI source manager; discovery is explicit and read-only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from neuralmeter.antigravity import _antigravity_install, antigravity_endpoint_available
from neuralmeter.antigravity_cli import discover_antigravity_cli
from neuralmeter.claude_cli import discover_claude
from neuralmeter.codex_cli import discover_codex


class _DiscoveryResult(QObject):
    ready = Signal(object)
    finished = Signal()


class ConnectionsDialog(QDialog):
    """Explicit source cards; discovery never grants collection consent."""

    status_updated = Signal(str, str, str)

    SOURCES = (
        (
            "claude",
            "Claude Code",
            "Quota OAuth Claude Code; consulta oficial read-only após opt-in.",
        ),
        ("codex", "Codex CLI", "Quotas consultadas via app-server oficial após opt-in."),
        (
            "antigravity",
            "Antigravity IDE",
            "Experimental: quotas via serviço local identificado do IDE.",
        ),
        (
            "antigravity_cli",
            "Antigravity CLI",
            "Histórico local opt-in; quota oficial CLI/Gemini ainda não suportada.",
        ),
        (
            "claude_history",
            "Claude Code · histórico local",
            "Metadados de uso local; consentimento separado de quota e autenticação.",
        ),
        (
            "codex_history",
            "Codex CLI · histórico local",
            "Metadados de uso local; consentimento separado de quota e autenticação.",
        ),
    )
    HISTORY_SOURCES = frozenset({"antigravity_cli", "claude_history", "codex_history"})

    def __init__(
        self, enabled: dict[str, bool], on_toggle, parent=None, on_refresh=None, on_discovered=None
    ):
        super().__init__(parent)
        self.setWindowTitle("Gerenciar conexões CLI")
        self.setMinimumSize(360, 280)
        self.resize(540, 500)
        self._enabled = {source: False for source in ("claude_history", "codex_history")}
        self._enabled.update(enabled)
        self._on_toggle = on_toggle
        self._on_refresh = on_refresh
        self._on_discovered = on_discovered
        self._locations = {key: None for key, _name, _description in self.SOURCES}
        self._versions: dict[str, str | None] = {}
        self._antigravity_active = False
        self._auth_status = {key: "unknown" for key, _name, _description in self.SOURCES}
        self._quota_status = {key: "unknown" for key, _name, _description in self.SOURCES}
        self._searched = False
        self._discovery_generation = 0
        self._closed = False
        self._discovery_future = None
        self._discovery_restart_pending = False
        self._discovery_errors: dict[str, str] = {}
        self._rows = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cli-discovery")
        self._result = _DiscoveryResult(self)
        self._result.ready.connect(self._show_discovery)
        self._result.finished.connect(self._restart_discovery_if_needed)
        self.status_updated.connect(self._apply_status)

        layout = QVBoxLayout(self)
        disclosure = QLabel(
            "Descoberta local verifica instalações; para Antigravity CLI executa somente "
            "agy --version. Descoberta não autoriza leitura. Histórico local e quota têm "
            "consentimentos separados. Histórico Claude/Codex lê somente contadores e "
            "metadados dos layouts conhecidos; sem autenticação, conteúdo, login ou inferência."
        )
        disclosure.setWordWrap(True)
        disclosure.setStyleSheet("font-size: 10pt;")
        layout.addWidget(disclosure)
        self._settings_warning = QLabel()
        self._settings_warning.setWordWrap(True)
        self._settings_warning.setStyleSheet("color: #b42318; font-size: 10pt;")
        self._settings_warning.hide()
        layout.addWidget(self._settings_warning)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        cards = QWidget()
        cards_layout = QVBoxLayout(cards)
        cards_layout.setContentsMargins(2, 2, 2, 2)
        for key, title, description in self.SOURCES:
            card = QWidget()
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(10, 8, 10, 8)
            card_layout.addWidget(QLabel(f"<b>{title}</b>"))
            card_layout.addWidget(QLabel(description))
            status_labels = {}
            for state_key in ("installation", "auth", "consent", "quota"):
                label = QLabel()
                label.setWordWrap(True)
                label.setStyleSheet("font-size: 10pt;")
                status_labels[state_key] = label
                card_layout.addWidget(label)
            action = QPushButton()
            action.setMinimumHeight(34)
            action.clicked.connect(lambda _checked=False, source=key: self._toggle(source))
            self._rows[key] = {**status_labels, "action": action}
            card_layout.addWidget(action)
            cards_layout.addWidget(card)
            self._render_action(key)
        cards_layout.addStretch(1)
        self._scroll.setWidget(cards)
        layout.addWidget(self._scroll, 1)
        self._discovery = QPushButton("Procurar CLIs novamente")
        self._discovery.clicked.connect(self.discover)
        layout.addWidget(self._discovery)
        self._connect_detected = QPushButton("Conectar fontes detectadas")
        self._connect_detected.setEnabled(False)
        self._connect_detected.clicked.connect(self.connect_detected)
        layout.addWidget(self._connect_detected)
        self._refresh = QPushButton("Atualizar leituras autorizadas")
        self._refresh.clicked.connect(self._request_refresh)
        layout.addWidget(self._refresh)
        self._update_refresh_enabled()

    def _render_action(self, source: str) -> None:
        row = self._rows[source]
        button = row["action"]
        enabled = self._enabled.get(source, False)
        if source in self.HISTORY_SOURCES:
            button.setText("Desconectar histórico local" if enabled else "Conectar histórico local")
        else:
            button.setText("Desconectar" if enabled else "Conectar")
        button.setEnabled(
            source in self._enabled
            and (
                enabled
                or source in {"claude_history", "codex_history"}
                or (source not in self._discovery_errors and self._locations[source] is not None)
            )
        )
        if source in self._discovery_errors:
            install = "Descoberta indisponível; tente novamente"
        elif self._locations[source] is not None:
            if source == "antigravity":
                service = (
                    "serviço indisponível; tente novamente"
                    if "antigravity_service" in self._discovery_errors
                    else "serviço identificado ativo"
                    if self._antigravity_active
                    else "serviço não detectado"
                )
                install = f"IDE instalado; {service}"
            elif self._locations[source] == "collector-confirmed":
                install = "Instalado (CLI respondeu)"
            else:
                install = "Instalado (CLI detectado)"
        else:
            install = (
                "Não encontrado nos locais conhecidos" if self._searched else "Ainda não verificada"
            )
        if (
            source == "antigravity_cli"
            and source not in self._discovery_errors
            and self._locations[source] is not None
        ):
            version = self._versions.get(source)
            install = f"agy CLI detectado{f' (versão {version})' if version else ''}"
        if source == "antigravity" and "antigravity_service" in self._discovery_errors:
            install = "IDE instalado; descoberta do serviço indisponível; tente novamente"
        consent = "Autorizada (opt-in salvo)" if enabled else "Não autorizada"
        if source in {"claude_history", "codex_history"}:
            row["installation"].setText(
                "Layout local: consulta somente após opt-in"
                if enabled
                else "Layout local: não examinado"
            )
            row["auth"].setText("Autenticação: não necessária nem consultada")
            row["consent"].setText(f"Histórico local: {consent}")
            row["quota"].setText(f"Histórico: {self._history_label(self._quota_status[source])}")
        else:
            row["installation"].setText(f"Instalação: {install}")
            row["auth"].setText(
                f"Autenticação: {self._auth_label(source, self._auth_status[source])}"
            )
            row["consent"].setText(
                f"Histórico local: {consent}"
                if source == "antigravity_cli"
                else f"Coleta: {consent}"
            )
            row["quota"].setText(f"Quota: {self._quota_label(self._quota_status[source])}")
        self._update_refresh_enabled()

    def _update_refresh_enabled(self) -> None:
        button = getattr(self, "_refresh", None)
        if button is not None:
            button.setEnabled(self._on_refresh is not None and any(self._enabled.values()))

    @Slot()
    def _request_refresh(self) -> None:
        if self._on_refresh is not None:
            self._on_refresh(tuple(source for source, enabled in self._enabled.items() if enabled))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closed:
            self._closed = False
            self._discovery_generation += 1
            self._discovery_restart_pending = False
            self._discovery.setText("Procurar CLIs novamente")
            self._discovery.setEnabled(True)
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        bounds = screen.availableGeometry()
        width = min(max(self.width(), self.minimumWidth()), bounds.width())
        height = min(max(self.height(), self.minimumHeight()), bounds.height())
        self.resize(width, height)
        self.move(
            min(max(self.x(), bounds.left()), bounds.right() - width + 1),
            min(max(self.y(), bounds.top()), bounds.bottom() - height + 1),
        )

    @staticmethod
    def _auth_label(source: str, status: str) -> str:
        if source == "antigravity":
            return "serviço local não expõe identidade de autenticação"
        return {
            "unknown": "ainda não verificada",
            "not_checked": "não verificada",
            "authenticated": "sessão reconhecida pelo CLI",
            "not_authenticated": "CLI informa sessão não autenticada",
            "unsupported_auth": "sessão/método incompatível ou desconhecido",
            "auth_required": "autenticação necessária",
        }.get(status, "estado não confirmado")

    @staticmethod
    def _quota_label(status: str) -> str:
        return {
            "unknown": "aguardando consulta",
            "not_connected": "não consultada (opt-in desligado)",
            "cli_not_installed": "CLI não detectado",
            "available": "consulta recebida; valores ausentes permanecem desconhecidos",
            "quota_unavailable": "indisponível; sessão autenticada não prova quota disponível",
            "request_failed": "consulta falhou; quota desconhecida",
            "rate_limited": "serviço limitou consultas; quota desconhecida",
            "identity_changed": "sessão mudou; consulta reiniciada",
            "not_authenticated": "indisponível; CLI informa sessão não autenticada",
            "unsupported_auth": "indisponível; auth incompatível ou desconhecida",
            "ide_not_found": "IDE não detectado",
            "server_not_found": "IDE detectado; serviço local ausente",
            "quota_unsupported": (
                "CLI detectado; consulta de quotas ainda não suportada nesta versão"
            ),
            "discovery_unavailable": "descoberta indisponível; tente novamente",
            "auth_required": "autenticação necessária no serviço do provider",
            "timeout": "sem resposta; quota desconhecida",
        }.get(status, "estado não confirmado; quota desconhecida")

    @staticmethod
    def _history_label(status: str) -> str:
        return {
            "unknown": "aguardando leitura autorizada",
            "not_connected": "desativado; conteúdo não lido",
            "available": "contadores disponíveis",
            "partial": "cobertura parcial",
            "no_local_data": "nenhum registro compatível",
            "unavailable": "layout local indisponível",
            "request_failed": "leitura indisponível",
            "cancelled": "leitura cancelada",
        }.get(status, "estado desconhecido")

    def _toggle(self, source: str) -> None:
        enabled = not self._enabled.get(source, False)
        self._enabled[source] = enabled
        self._on_toggle(source, enabled)
        self._render_action(source)
        if enabled:
            self._quota_status[source] = "unknown"
            self._render_action(source)

    def discover(self) -> None:
        self._discovery_generation += 1
        generation = self._discovery_generation
        self._discovery.setEnabled(False)
        self._discovery.setText("Procurando…")
        if self._discovery_future is not None and not self._discovery_future.done():
            # A fresh user click queues one replacement behind the stale running probe.
            self._discovery_restart_pending = True
            return

        def work():
            found: dict[str, object] = {"generation": generation, "errors": {}}

            def probe(source, callback, normalize=lambda value: value):
                try:
                    found[source] = normalize(callback())
                except Exception:
                    found["errors"][source] = True

            probe("claude", discover_claude)
            probe("codex", discover_codex, lambda result: result[0] if result else None)
            probe(
                "antigravity_cli",
                discover_antigravity_cli,
                lambda result: (
                    (str(result.executable), result.version)
                    if result.executable
                    else (None, result.version)
                ),
            )

            try:
                install = _antigravity_install()
                found["antigravity"] = str(install) if install else None
            except Exception:
                install = None
                found["errors"]["antigravity"] = True
            if install is not None:
                try:
                    found["antigravity_active"] = antigravity_endpoint_available(install)
                except Exception:
                    found["antigravity_active"] = None
                    found["errors"]["antigravity_service"] = True
            else:
                found["antigravity_active"] = False
            if not self._closed and generation == self._discovery_generation:
                try:
                    self._result.ready.emit(found)
                except RuntimeError:
                    # C++ QObject may have been destroyed while worker was probing.
                    return

        future = self._executor.submit(work)
        self._discovery_future = future

        def finished(_future):
            try:
                self._result.finished.emit()
            except RuntimeError:
                # QObject may have been destroyed while worker was probing.
                return

        future.add_done_callback(finished)

    @Slot()
    def _restart_discovery_if_needed(self) -> None:
        if self._closed or not self._discovery_restart_pending:
            return
        self._discovery_restart_pending = False
        self.discover()

    @Slot()
    def connect_detected(self) -> None:
        for source, _title, _description in self.SOURCES:
            if (
                source in self._enabled
                and source not in self._discovery_errors
                and self._locations[source] is not None
                and not self._enabled[source]
            ):
                self._toggle(source)

    @Slot(object)
    def _show_discovery(self, found: dict) -> None:
        if self._closed or found.get("generation") != self._discovery_generation:
            return
        errors = found.get("errors", {})
        self._discovery_errors = dict(errors)
        for source in ("claude", "codex"):
            if source not in errors:
                value = found.get(source)
                self._locations[source] = str(value) if value is not None else None
        if "antigravity" not in errors:
            self._locations["antigravity"] = found.get("antigravity")
            self._antigravity_active = bool(found.get("antigravity_active", False))
        if "antigravity_cli" not in errors:
            location, version = found.get("antigravity_cli", (None, None))
            self._locations["antigravity_cli"] = location
            self._versions["antigravity_cli"] = version
        self._searched = True
        for source in ("claude", "codex", "antigravity", "antigravity_cli"):
            if source in errors:
                self._quota_status[source] = "discovery_unavailable"
            elif source == "antigravity_cli":
                self._quota_status[source] = (
                    "quota_unsupported"
                    if self._locations[source] is not None
                    else "cli_not_installed"
                )
        can_connect_detected = any(
            source in self._enabled
            and source not in errors
            and self._locations[source] is not None
            and not self._enabled.get(source, False)
            for source, _title, _description in self.SOURCES
        )
        self._connect_detected.setEnabled(can_connect_detected)
        self._discovery.setEnabled(True)
        self._discovery.setText("Procurar CLIs novamente")
        for source, _title, _description in self.SOURCES:
            self._render_action(source)
        if self._on_discovered is not None:
            self._on_discovered(
                "antigravity_cli",
                {
                    "status": (
                        "discovery_unavailable"
                        if "antigravity_cli" in errors
                        else "quota_unsupported"
                        if self._locations["antigravity_cli"]
                        else "cli_not_installed"
                    ),
                    "version": self._versions.get("antigravity_cli"),
                },
            )

    def closeEvent(self, event) -> None:  # noqa: N802
        self._closed = True
        self._discovery_restart_pending = False
        self._discovery_generation += 1
        super().closeEvent(event)

    def shutdown(self) -> None:
        self._closed = True
        self._discovery_restart_pending = False
        self._discovery_generation += 1
        self._executor.shutdown(wait=True, cancel_futures=True)

    def update_status(self, source: str, quota_status: str, auth_status: str = "unknown") -> None:
        self.status_updated.emit(source, quota_status, auth_status)

    @Slot(str, str, str)
    def _apply_status(self, source: str, quota_status: str, auth_status: str) -> None:
        if source not in self._rows:
            return
        confirmed_installed = {
            "available",
            "quota_unavailable",
            "request_failed",
            "rate_limited",
            "identity_changed",
            "not_authenticated",
            "unsupported_auth",
            "auth_required",
            "server_not_found",
        }
        absent = {"cli_not_installed", "ide_not_found"}
        if (
            source not in {"claude_history", "codex_history"}
            and quota_status in confirmed_installed
        ):
            self._locations[source] = "collector-confirmed"
            self._searched = True
        elif source not in {"claude_history", "codex_history"} and quota_status in absent:
            self._locations[source] = None
            self._searched = True
        self._quota_status[source] = quota_status
        self._auth_status[source] = auth_status
        self._render_action(source)

    def set_enabled(self, source: str, enabled: bool) -> None:
        self._enabled[source] = bool(enabled)
        if not enabled:
            self._quota_status[source] = "not_connected"
        self._render_action(source)

    def show_settings_error(self, message: str) -> None:
        self._settings_warning.setText(message)
        self._settings_warning.show()

    def clear_settings_error(self) -> None:
        self._settings_warning.clear()
        self._settings_warning.hide()
