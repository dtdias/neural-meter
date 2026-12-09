"""Visible CLI source manager; discovery is explicit and read-only."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEvent, QObject, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from neuralmeter.antigravity import _antigravity_install, antigravity_endpoint_available
from neuralmeter.antigravity_cli import agy_usage_supported, discover_antigravity_cli
from neuralmeter.claude_cli import discover_claude
from neuralmeter.codex_cli import discover_codex

GUIDE_URLS = frozenset(
    {
        "https://code.claude.com/docs/en/quickstart",
        "https://code.claude.com/docs/en/setup",
        "https://code.claude.com/docs/en/authentication",
        "https://developers.openai.com/codex/cli/",
        "https://developers.openai.com/codex/auth/",
        "https://antigravity.google/docs/getting-started/",
        "https://antigravity.google/docs/install/",
        "https://antigravity.google/docs/cli/commands/usage/",
    }
)
ANTIGRAVITY_GUIDE_URLS = frozenset(url for url in GUIDE_URLS if "antigravity.google" in url)
# Cards that carry a visual "Exibir no painel" toggle (display only, never consent).
DISPLAY_PROVIDERS = {"claude": "claude", "codex": "codex", "antigravity_auto": "antigravity"}


class _GuideCloseButton(QPushButton):
    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            if self.hasFocus() and self.isEnabled() and not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
            event.accept()
            return
        super().keyReleaseEvent(event)


class CliGuideDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Como instalar/conectar CLIs")
        self.setMinimumSize(360, 280)
        self.resize(500, 460)
        if parent is not None:
            self.setStyleSheet(parent.styleSheet())
        layout = QVBoxLayout(self)
        disclosure = QLabel(
            "Instalação e autenticação são manuais e externas ao NeuralMeter. "
            "Nenhum guia envia prompt, instala ferramenta ou altera consentimento."
        )
        disclosure.setWordWrap(True)
        layout.addWidget(disclosure)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("guideBody")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(4, 4, 4, 4)
        guides = (
            (
                "Claude Code",
                "Abra documentação oficial para seu sistema. Instale e autentique manualmente "
                "fora do NeuralMeter; não envie prompt de teste. Volte, procure CLIs novamente, "
                "conecte quota. Histórico local continua opt-in separado.",
                (
                    ("Início rápido", "https://code.claude.com/docs/en/quickstart"),
                    ("Instalação", "https://code.claude.com/docs/en/setup"),
                    ("Autenticação", "https://code.claude.com/docs/en/authentication"),
                ),
            ),
            (
                "Codex CLI",
                "Abra documentação oficial para seu sistema. Instale e autentique manualmente "
                "fora do NeuralMeter; não envie prompt de teste. Volte, procure CLIs novamente, "
                "conecte quota. Histórico local continua opt-in separado.",
                (
                    ("CLI", "https://developers.openai.com/codex/cli/"),
                    ("Autenticação", "https://developers.openai.com/codex/auth/"),
                ),
            ),
            (
                "Antigravity",
                "Instale e autentique manualmente fora do NeuralMeter. A quota CLI consulta "
                "somente após conectar/atualizar explicitamente; autenticação pode ser gerida "
                "internamente pela CLI, sem garantia contra refresh/escrita interna. Se exigir "
                "auth, siga guia manual. Histórico local é opt-in separado e não representa quota.",
                (
                    ("Instalação CLI", "https://antigravity.google/docs/getting-started/"),
                    ("Autenticação manual", "https://antigravity.google/docs/install/"),
                    ("Quota CLI", "https://antigravity.google/docs/cli/commands/usage/"),
                ),
            ),
        )
        self.guide_links = {}
        for title, instructions, links in guides:
            group = QGroupBox(title)
            group_layout = QVBoxLayout(group)
            text = QLabel(instructions)
            text.setWordWrap(True)
            text.setAccessibleName(f"Passos manuais: {title}")
            group_layout.addWidget(text)
            link_text = " · ".join(f'<a href="{url}">{label}</a>' for label, url in links)
            link = QLabel()
            link.setText(link_text)
            link.setWordWrap(True)
            link.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
            link.setOpenExternalLinks(False)
            link.setAccessibleName(f"Links oficiais: {title}")
            link.setAccessibleDescription("Abre documentação HTTPS oficial allowlisted")
            link.linkActivated.connect(self._open_guide)
            group_layout.addWidget(link)
            body_layout.addWidget(group)
            self.guide_links[title] = link
        body_layout.addStretch(1)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.close_button = _GuideCloseButton("Fechar")
        self.close_button.setAutoDefault(False)
        self.close_button.setDefault(False)
        self.close_button.setMinimumHeight(30)
        self.close_button.clicked.connect(self.close)
        layout.addWidget(self.close_button)

    @staticmethod
    def _open_guide(url: str) -> None:
        if url not in GUIDE_URLS:
            return
        parsed = QUrl(url)
        if parsed.scheme() != "https" or parsed.toString() != url:
            return
        QDesktopServices.openUrl(parsed)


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
            "antigravity_auto",
            "Antigravity",
            "Quota selecionada entre alternativas locais autorizadas. Consulta manual pode usar "
            "fonte compatível; sem resposta válida, quota permanece desconhecida.",
        ),
        (
            "antigravity_cli",
            "Histórico local (opcional)",
            "Opt-in separado; somente contadores e metadados locais permitidos; "
            "não representa quota oficial.",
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
        self,
        enabled: dict[str, bool],
        on_toggle,
        parent=None,
        on_refresh=None,
        on_discovered=None,
        on_open_dashboard=None,
        displayed: dict[str, bool] | None = None,
        on_display_toggle=None,
    ):
        super().__init__(parent)
        self._display_boxes: dict[str, QCheckBox] = {}
        self._on_display_toggle = on_display_toggle
        self._displayed = {"claude": True, "codex": True, "antigravity": True, **(displayed or {})}
        self.setWindowTitle("Gerenciar conexões")
        self.setMinimumSize(360, 280)
        self.resize(540, 530)
        self.setStyleSheet(
            "QDialog { background:#11151b; color:#edf2f7; }"
            "QLabel { color:#edf2f7; background:transparent; }"
            "QGroupBox { color:#edf2f7; background:#1a2029; border:1px solid #414b59; "
            "border-radius:8px; margin-top:10px; padding-top:6px; }"
            "QGroupBox::title { subcontrol-origin:margin; left:8px; padding:0 4px; }"
            "QPushButton { color:#edf2f7; background:#202936; min-height:28px; "
            "padding:3px 8px; border:1px solid #414b59; border-radius:6px; }"
            "QPushButton:enabled:hover { background:#2a3644; border-color:#91b5e8; }"
            "QPushButton:enabled:focus { border:2px solid #7fb2ff; }"
            "QPushButton:disabled { color:#bdc7d3; background:#1a2029; border-color:#343b46; }"
            "QScrollArea { background:#11151b; border:0; }"
            "QScrollArea > QWidget { background:#11151b; }"
            "QWidget#connectionCards, QWidget#guideBody { background:#11151b; }"
            "QWidget#connectionCard { background:#1a2029; border:1px solid #343b46; "
            "border-radius:6px; }"
            # Display toggles: text matches card labels (~14:1 on #1a2029); unchecked box keeps a
            # visible 2px border (non-text contrast); focus ring is white, distinct from checked.
            "QCheckBox { color:#edf2f7; background:transparent; spacing:8px; }"
            "QCheckBox:disabled { color:#bdc7d3; }"
            "QCheckBox::indicator { width:16px; height:16px; border:2px solid #91a4bb; "
            "border-radius:4px; background:#0b0f14; }"
            "QCheckBox::indicator:checked { background:#7fb2ff; border-color:#7fb2ff; }"
            "QCheckBox::indicator:focus { border:2px solid #ffffff; }"
        )
        self._enabled = {source: False for source in ("claude_history", "codex_history")}
        self._enabled.update(enabled)
        self._on_toggle = on_toggle
        self._on_refresh = on_refresh
        self._on_discovered = on_discovered
        self._locations = {key: None for key, _name, _description in self.SOURCES}
        self._versions: dict[str, str | None] = {}
        self._ide_location: str | None = None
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
        self._guide_dialog = None

        layout = QVBoxLayout(self)
        disclosure = QLabel(
            "Instalação e autenticação são manuais. Descoberta não autoriza leitura; "
            "quota e histórico usam consentimentos separados. NeuralMeter não envia prompts."
        )
        disclosure.setWordWrap(True)
        layout.addWidget(disclosure)
        header_actions = QHBoxLayout()
        self.guide_button = QPushButton("Guias dos CLIs")
        self.guide_button.setAccessibleName("Como instalar/conectar CLIs")
        self.guide_button.setAccessibleDescription(
            "Abre guia rolável para Claude Code, Codex CLI e Antigravity"
        )
        self.guide_button.setToolTip("Como instalar/conectar CLIs")
        self.guide_button.clicked.connect(self.open_guides)
        header_actions.addWidget(self.guide_button, 1)
        self.open_dashboard_button = QPushButton("Abrir Dashboard")
        self.open_dashboard_button.setEnabled(on_open_dashboard is not None)
        self.open_dashboard_button.setToolTip(
            "Abre Dashboard existente"
            if on_open_dashboard is not None
            else "Dashboard indisponível"
        )
        if on_open_dashboard is not None:
            self.open_dashboard_button.clicked.connect(on_open_dashboard)
        header_actions.addWidget(self.open_dashboard_button)
        layout.addLayout(header_actions)
        self._settings_warning = QLabel()
        self._settings_warning.setWordWrap(True)
        self._settings_warning.setStyleSheet("color:#ffb4ab;")
        self._settings_warning.hide()
        layout.addWidget(self._settings_warning)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setMinimumHeight(56)
        cards = QWidget()
        cards.setObjectName("connectionCards")
        cards_layout = QVBoxLayout(cards)
        cards_layout.setContentsMargins(2, 2, 2, 2)
        cards_layout.setSpacing(4)
        antigravity_card = None
        antigravity_card_layout = None
        for key, title, description in self.SOURCES:
            if key == "antigravity_cli":
                card = antigravity_card
                card_layout = antigravity_card_layout
                card_layout.addSpacing(8)
                heading = QLabel(f"<b>{title}</b>")
                heading.setWordWrap(True)
                card_layout.addWidget(heading)
                description_label = QLabel(description)
                description_label.setWordWrap(True)
                card_layout.addWidget(description_label)
            else:
                card = QWidget()
                card.setObjectName("connectionCard")
                card_layout = QVBoxLayout(card)
                card_layout.setContentsMargins(8, 5, 8, 5)
                card_layout.setSpacing(4)
                heading = QLabel(f"<b>{title}</b>")
                heading.setWordWrap(True)
                card_layout.addWidget(heading)
                description_label = QLabel(description)
                description_label.setWordWrap(True)
                card_layout.addWidget(description_label)
                if key == "antigravity_auto":
                    antigravity_card = card
                    antigravity_card_layout = card_layout
            status_labels = {}
            for state_key in ("installation", "auth", "consent", "quota"):
                label = QLabel()
                label.setWordWrap(True)
                status_labels[state_key] = label
                card_layout.addWidget(label)
            provider = DISPLAY_PROVIDERS.get(key)
            if provider is not None:
                display_box = QCheckBox("Exibir no painel · ocultar não desconecta")
                display_box.setAccessibleName(f"Exibir {provider} no painel")
                display_box.setAccessibleDescription(
                    "Preferência visual: não concede nem revoga consentimento de leitura"
                )
                display_box.setChecked(self._displayed[provider])
                display_box.toggled.connect(
                    lambda checked, name=provider: self._toggle_display(name, checked)
                )
                self._display_boxes[provider] = display_box
                card_layout.addWidget(display_box)
            action = QPushButton()
            action.setMinimumHeight(30)
            action.clicked.connect(lambda _checked=False, source=key: self._toggle(source))
            self._rows[key] = {**status_labels, "action": action}
            card_layout.addWidget(action)
            if key != "antigravity_cli":
                cards_layout.addWidget(card)
            self._render_action(key)
        cards_layout.addStretch(1)
        self._scroll.setWidget(cards)
        layout.addWidget(self._scroll, 1)
        footer = QGridLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setHorizontalSpacing(6)
        footer.setVerticalSpacing(4)
        footer.setColumnStretch(0, 1)
        footer.setColumnStretch(1, 1)
        self._discovery = QPushButton("Procurar CLIs")
        self._discovery.setAccessibleName("Procurar CLIs novamente")
        self._discovery.setToolTip("Procurar CLIs novamente")
        self._discovery.clicked.connect(self.discover)
        footer.addWidget(self._discovery, 0, 0)
        self._connect_detected = QPushButton("Conectar detectadas")
        self._connect_detected.setAccessibleName("Conectar fontes detectadas")
        self._connect_detected.setToolTip("Conectar fontes detectadas com opt-in explícito")
        self._connect_detected.setEnabled(False)
        self._connect_detected.clicked.connect(self.connect_detected)
        footer.addWidget(self._connect_detected, 0, 1)
        self._refresh = QPushButton("Atualizar fontes")
        self._refresh.setAccessibleName("Atualizar leituras autorizadas")
        self._refresh.setToolTip("Atualizar leituras autorizadas; respeita opt-in e cooldown")
        self._refresh.clicked.connect(self._request_refresh)
        footer.addWidget(self._refresh, 1, 0, 1, 2)
        self._refresh_feedback = QLabel()
        self._refresh_feedback.setWordWrap(True)
        self._refresh_feedback.setAccessibleName("Resultado da solicitação de atualização")
        self._refresh_feedback.hide()
        footer.addWidget(self._refresh_feedback, 2, 0, 1, 2)
        layout.addLayout(footer)
        for button in self.findChildren(QPushButton):
            button.installEventFilter(self)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setMinimumHeight(30)
        self._update_connect_detected_enabled()
        self._update_refresh_enabled()

    def open_guides(self) -> None:
        if self._guide_dialog is None:
            self._guide_dialog = CliGuideDialog(self)
        self._guide_dialog.show()
        self._guide_dialog.raise_()
        self._guide_dialog.activateWindow()

    def _render_action(self, source: str) -> None:
        row = self._rows[source]
        button = row["action"]
        enabled = self._enabled.get(source, False)
        if source in self.HISTORY_SOURCES:
            button.setText("Desativar histórico" if enabled else "Permitir histórico")
            button.setAccessibleName(
                "Desativar histórico local" if enabled else "Permitir histórico local"
            )
        else:
            button.setText("Desconectar" if enabled else "Conectar")
            button.setAccessibleName(button.text())
        button.setToolTip(button.accessibleName())
        button.setEnabled(
            source in self._enabled
            and (
                enabled
                or source in {"claude_history", "codex_history"}
                or source == "antigravity_auto"
                or (source not in self._discovery_errors and self._locations[source] is not None)
            )
        )
        if source in self._discovery_errors:
            install = "Descoberta indisponível; tente novamente"
        elif source == "antigravity_auto" and self._ide_location is not None:
            service = (
                "consulta indisponível; tente novamente"
                if "antigravity_service" in self._discovery_errors
                else "serviço identificado ativo"
                if self._antigravity_active
                else "serviço de quota não detectado"
            )
            install = f"Fonte local identificada; {service}"
        elif source == "antigravity_auto" and self._locations["antigravity_cli"] is not None:
            install = (
                "Fonte local identificada; consulta após ação explícita"
                if agy_usage_supported(self._versions.get("antigravity_cli"))
                else "Fonte local identificada; versão sem suporte a quota"
            )
        elif self._locations[source] is not None:
            if source == "antigravity_auto" and self._locations[source] == "collector-confirmed":
                install = "Fonte Antigravity respondeu"
            elif self._locations[source] == "collector-confirmed":
                install = "Instalado (CLI respondeu)"
            else:
                install = "Instalado (CLI detectado)"
        else:
            install = (
                "Não encontrado nos locais conhecidos" if self._searched else "Ainda não verificada"
            )
        if source == "antigravity_auto" and "antigravity_service" in self._discovery_errors:
            if self._ide_location is not None:
                install = "Fonte local identificada; serviço indisponível; tente novamente"
        consent = "Autorizada (opt-in salvo)" if enabled else "Não autorizada"
        if source in self.HISTORY_SOURCES:
            if source == "antigravity_cli":
                location = self._locations.get(source)
                install = (
                    "Descoberta indisponível; tente novamente"
                    if source in self._discovery_errors
                    else "Leitura local disponível após opt-in"
                    if location is not None
                    else "Fonte local não detectada nos locais conhecidos"
                    if self._searched
                    else "Fonte local ainda não verificada"
                )
            row["installation"].setText(
                install
                if source == "antigravity_cli"
                else "Layout local: consulta somente após opt-in"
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
            consent_label = (
                f"Histórico local: {consent}"
                if source in self.HISTORY_SOURCES
                else f"Coleta: {consent}"
            )
            row["consent"].setText(consent_label)
            row["quota"].setText(f"Quota: {self._quota_label(self._quota_status[source], source)}")
        self._update_connect_detected_enabled()
        self._update_refresh_enabled()

    def _update_connect_detected_enabled(self) -> None:
        button = getattr(self, "_connect_detected", None)
        if button is None:
            return
        button.setEnabled(
            any(
                source in self._enabled
                and source not in self.HISTORY_SOURCES
                and source not in self._discovery_errors
                and self._locations[source] is not None
                and not self._enabled.get(source, False)
                for source, _title, _description in self.SOURCES
            )
        )

    def _update_refresh_enabled(self) -> None:
        button = getattr(self, "_refresh", None)
        if button is not None:
            button.setEnabled(self._on_refresh is not None and any(self._enabled.values()))

    @Slot()
    def _request_refresh(self) -> None:
        if self._on_refresh is not None:
            sources = tuple(
                dict.fromkeys(
                    "antigravity" if source == "antigravity_auto" else source
                    for source, enabled in self._enabled.items()
                    if enabled
                )
            )
            results = self._on_refresh(sources)
            counts: dict[str, int] = {}
            details = []
            if isinstance(results, dict):
                for source, outcome in results.items():
                    key = outcome if isinstance(outcome, str) else "unknown"
                    counts[key] = counts.get(key, 0) + 1
                    details.append(f"{source}: {key}")
            labels = (
                ("queued", "fila"),
                ("in_progress", "em curso"),
                ("cooldown", "cooldown"),
                ("not_authorized", "sem opt-in"),
            )
            message = " · ".join(
                f"{label} {counts[key]}" for key, label in labels if counts.get(key)
            )
            if counts.get("unknown"):
                message += f" · indeterminado {counts['unknown']}"
            if not message:
                message = "Nenhuma leitura autorizada."
            detail_text = "; ".join(details) or message
            self._refresh_feedback.setAccessibleDescription(message)
            self._refresh_feedback.setToolTip(detail_text)
            self._refresh_feedback.setText(message)
            self._refresh_feedback.show()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.FocusIn and any(
            watched is row["action"] for row in self._rows.values()
        ):
            self._scroll.ensureWidgetVisible(watched, 6, 6)
        if (
            isinstance(watched, QPushButton)
            and event.type()
            in {
                QEvent.Type.KeyPress,
                QEvent.Type.KeyRelease,
            }
            and event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}
        ):
            if (
                event.type() == QEvent.Type.KeyPress
                and watched.hasFocus()
                and watched.isEnabled()
                and not event.isAutoRepeat()
            ):
                watched.click()
            return True
        return super().eventFilter(watched, event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._closed:
            self._closed = False
            self._discovery_generation += 1
            self._discovery_restart_pending = False
            self._discovery.setText("Procurar CLIs")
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
        if source == "antigravity_auto":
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
    def _quota_label(status: str, source: str | None = None) -> str:
        if source == "antigravity_auto":
            return {
                "unknown": "aguardando consulta",
                "not_connected": "não consultada (opt-in desligado)",
                "cli_not_installed": "fonte local não detectada",
                "available": "consulta recebida; valores ausentes permanecem desconhecidos",
                "quota_unavailable": "indisponível; quota permanece desconhecida",
                "request_failed": "consulta falhou; quota desconhecida",
                "rate_limited": "consulta limitada; aguarde nova tentativa",
                "quota_supported": "Fonte compatível; consulta após ação explícita",
                "identity_changed": "estado da conta atualizado; verificando quota",
                "not_authenticated": "autenticação necessária; quota desconhecida",
                "unsupported_auth": "autenticação incompatível; quota desconhecida",
                "ide_not_found": "serviço local não detectado",
                "server_not_found": "serviço local ausente",
                "quota_unsupported": "consulta de quota não disponível por esta alternativa",
                "discovery_unavailable": "descoberta local indisponível; tente novamente",
                "auth_required": "autenticação necessária no serviço local",
                "timeout": "sem resposta; quota desconhecida",
            }.get(status, "estado não confirmado; quota desconhecida")
        return {
            "unknown": "aguardando consulta",
            "not_connected": "não consultada (opt-in desligado)",
            "cli_not_installed": "CLI não detectado",
            "available": "consulta recebida; valores ausentes permanecem desconhecidos",
            "quota_unavailable": "indisponível; sessão autenticada não prova quota disponível",
            "session_expired": "sessão expirada; abra o Claude Code para renovar",
            "request_failed": "consulta falhou; quota desconhecida",
            "rate_limited": "consulta limitada; aguarde nova tentativa",
            "quota_supported": "CLI compatível; consulta após ação explícita",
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

    def _toggle_display(self, provider: str, checked: bool) -> None:
        self._displayed[provider] = bool(checked)
        if self._on_display_toggle is not None:
            self._on_display_toggle(provider, bool(checked))

    def set_displayed(self, provider: str, value: bool) -> None:
        """Mirror the shared display preference without emitting a change back."""
        self._displayed[provider] = bool(value)
        box = self._display_boxes.get(provider)
        if box is None or box.isChecked() == bool(value):
            return
        box.blockSignals(True)
        box.setChecked(bool(value))
        box.blockSignals(False)

    def _toggle(self, source: str) -> None:
        enabled = not self._enabled.get(source, False)
        self._enabled[source] = enabled
        self._on_toggle(source, enabled)
        authoritative_enabled = self._enabled.get(source) is True
        if authoritative_enabled is enabled:
            if enabled:
                self._quota_status[source] = "unknown"
            else:
                self._quota_status[source] = "not_connected"
        self._render_action(source)
        self._scroll.ensureWidgetVisible(self._rows[source]["action"])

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
                and source not in self.HISTORY_SOURCES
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
            self._ide_location = found.get("antigravity")
            self._antigravity_active = bool(found.get("antigravity_active", False))
        if "antigravity_cli" not in errors:
            location, version = found.get("antigravity_cli", (None, None))
            self._locations["antigravity_cli"] = location
            self._versions["antigravity_cli"] = version
        agy_cli_supported = agy_usage_supported(self._versions.get("antigravity_cli"))
        self._locations["antigravity_auto"] = self._ide_location or (
            self._locations["antigravity_cli"] if agy_cli_supported else None
        )
        if "antigravity" in errors and "antigravity_cli" in errors:
            self._discovery_errors["antigravity_auto"] = True
        self._searched = True
        for source in ("claude", "codex", "antigravity_auto"):
            if source in self._discovery_errors:
                self._quota_status[source] = "discovery_unavailable"
            elif source == "antigravity_auto" and self._ide_location is not None:
                self._quota_status[source] = (
                    "available" if self._antigravity_active else "server_not_found"
                )
            elif source == "antigravity_auto" and self._locations["antigravity_cli"] is not None:
                self._quota_status[source] = (
                    "quota_supported" if agy_cli_supported else "quota_unsupported"
                )
            else:
                self._quota_status[source] = "ide_not_found"
        self._discovery.setEnabled(True)
        self._discovery.setText("Procurar CLIs")
        for source, _title, _description in self.SOURCES:
            self._render_action(source)
        if self._on_discovered is not None:
            self._on_discovered(
                "antigravity_cli",
                {
                    "status": (
                        "discovery_unavailable"
                        if "antigravity_cli" in errors
                        else "quota_supported"
                        if self._locations["antigravity_cli"] and agy_cli_supported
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
            "session_expired",
            "request_failed",
            "rate_limited",
            "identity_changed",
            "not_authenticated",
            "unsupported_auth",
            "auth_required",
            "server_not_found",
            "quota_supported",
        }
        absent = {"cli_not_installed", "ide_not_found"}
        if source not in self.HISTORY_SOURCES and quota_status in confirmed_installed:
            self._locations[source] = "collector-confirmed"
            self._searched = True
        elif source not in self.HISTORY_SOURCES and quota_status in absent:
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
