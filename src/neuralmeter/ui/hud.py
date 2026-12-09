"""CLI-only always-on-top HUD and visible connection entry point."""

import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from PySide6.QtCore import QObject, QPoint, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPen,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from neuralmeter.ui.hud_theme import (
    RADIUS_CARD,
    RADIUS_INNER,
    TOKENS,
    RingGauge,
    Sparkline,
    has_history_trend,
    hud_stylesheet,
    icon,
)
from neuralmeter.ui.settings import (
    SettingsFileError,
    clamp_opacity,
    normalize_hud_position,
    parse_displayed_sources,
    parse_quota_visibility,
)
from neuralmeter.ui.snap import anchor_resize, clamp_to_screens, pick_screen, snap_to_edges
from neuralmeter.ui.view_model import format_countdown

EXPANDED_MIN_WIDTH = 720
COMPACT_MIN_WIDTH = 500
# Floor for one provider card: ring gauge, reset text and margins must stay readable.
CARD_MIN_WIDTH = 200
LEAVE_DELAY_MS = 600


def _parse_observed(value) -> datetime | None:
    """ISO timestamp from the public snapshot (Z or offset); None when absent or invalid."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _valid_quota_value(percent, reset_at, reset_state, observed_at, now) -> bool:
    if (
        isinstance(percent, bool)
        or not isinstance(percent, int | float)
        or not math.isfinite(percent)
        or not 0 <= percent <= 100
    ):
        return False
    if isinstance(reset_at, datetime):
        return reset_at.tzinfo is not None and reset_at > now
    if percent != 0 or reset_at is not None or reset_state != "absent":
        return False
    if (
        not isinstance(observed_at, datetime)
        or observed_at.tzinfo is None
        or not isinstance(now, datetime)
        or now.tzinfo is None
    ):
        return False
    try:
        age = now.astimezone(UTC) - observed_at.astimezone(UTC)
    except (OverflowError, TypeError, ValueError):
        return False
    return timedelta(0) <= age <= timedelta(seconds=120)


class UpdateBridge(QObject):
    """Thread-safe Qt signal bridge for CLI collector results."""

    updated = Signal(str, dict)

    def emit_update(self, kind: str, payload: dict) -> None:
        self.updated.emit(kind, payload)


class _QuotaRow(QWidget):
    """Expanded quota window: title/value on top, ring gauge and reset underneath."""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.title = QLabel(title)
        self.title.setWordWrap(True)
        self.value = QLabel("Indisponível")
        self.value.setWordWrap(True)
        self.reset = QLabel("Reset desconhecido")
        self.reset.setWordWrap(True)
        self.reset.setStyleSheet(f"color:{TOKENS['muted']};font-size:8pt;")
        self.progress = RingGauge(44)
        self.progress.setAccessibleName(title)
        self.track = QFrame()
        self.track.setFixedSize(44, 44)
        self.track.setStyleSheet(
            f"QFrame {{ border:2px dashed {TOKENS['unknown']}; border-radius:22px; }}"
        )
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.title, 1)
        top.addWidget(self.value)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        body.addWidget(self.reset, 1)
        body.addWidget(self.progress)
        body.addWidget(self.track)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(6)
        layout.addLayout(top)
        layout.addLayout(body)
        self.setStyleSheet(f"QLabel {{ color:{TOKENS['text_soft']}; font-size:9pt; }}")

    def update_value(
        self,
        title: str,
        percent,
        reset_at,
        clock,
        tooltip: str | None = None,
        *,
        reset_state: str = "unknown",
        observed_at=None,
    ) -> None:
        self.title.setText(title)
        self.title.setToolTip(tooltip or title)
        valid = _valid_quota_value(percent, reset_at, reset_state, observed_at, clock())
        self.progress.setAccessibleName(
            f"{title}: {percent:g}% usado" if valid else f"{title}: indisponível"
        )
        self.progress.setVisible(valid)
        self.track.setVisible(not valid)
        if valid:
            self.progress.setValue(round(percent))
            self.value.setText(f"{percent:g}% usado")
        else:
            self.value.setText("Indisponível")
        self.reset.setText(
            f"Reset {format_countdown(reset_at, clock())}"
            if valid and isinstance(reset_at, datetime)
            else "Reset desconhecido"
        )


class _CompactQuotaRow(QWidget):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.title = QLabel(title)
        self.title.setMinimumWidth(50)
        self.title.setWordWrap(True)
        self.value = QLabel("Indisponível")
        self.value.setMinimumWidth(50)
        self.reset = QLabel("Reset desconhecido")
        self.reset.setMinimumWidth(80)
        self.reset.setStyleSheet("color:#aeb9c8;font-size:7pt;")
        self.progress = RingGauge(24)
        self.track = QFrame()
        self.track.setFixedSize(24, 24)
        self.track.setStyleSheet(
            f"QFrame {{ border:2px dashed {TOKENS['unknown']}; border-radius:12px; }}"
        )
        self.title.setStyleSheet(f"color:{TOKENS['text']};font-size:8pt;")
        self.value.setStyleSheet(f"color:{TOKENS['text']};font-size:8pt;font-weight:600;")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.title, 1)
        layout.addWidget(self.progress)
        layout.addWidget(self.track)
        layout.addWidget(self.value)
        layout.addWidget(self.reset)
        self.update_value(title, None, None, lambda: datetime.now(UTC))

    def update_value(
        self,
        title: str,
        percent,
        reset_at,
        clock,
        tooltip: str | None = None,
        *,
        reset_state: str = "unknown",
        observed_at=None,
    ) -> None:
        valid = _valid_quota_value(percent, reset_at, reset_state, observed_at, clock())
        self.title.setText(title)
        self.title.setToolTip(tooltip or title)
        self.progress.setAccessibleName(
            f"{title}: {percent:g}% usado" if valid else f"{title}: quota desconhecida"
        )
        self.progress.setVisible(valid)
        self.track.setVisible(not valid)
        self.progress.setValue(round(percent) if valid else 0)
        self.value.setText(f"{percent:g}%" if valid else "Indisponível")
        self.reset.setText(
            f"Reset {format_countdown(reset_at, clock())}"
            if valid and isinstance(reset_at, datetime)
            else "Reset desconhecido"
        )
        self.setToolTip(
            f"{title}: {percent:g}% usado; reset {format_countdown(reset_at, clock())}"
            if valid and isinstance(reset_at, datetime)
            else f"{title}: {percent:g}% usado; reset desconhecido"
            if valid
            else f"{title}: quota desconhecida; reset desconhecido"
        )


def _areas() -> list[tuple[int, int, int, int]]:
    return [
        (
            screen.availableGeometry().x(),
            screen.availableGeometry().y(),
            screen.availableGeometry().width(),
            screen.availableGeometry().height(),
        )
        for screen in QGuiApplication.screens()
    ]


def _history_summary(name: str, history: object, *, codex: bool = False) -> str | None:
    if not isinstance(history, dict):
        return None
    if history.get("consent") is not True:
        return f"{name}: histórico local desativado"
    status = history.get("status")
    labels = {
        "available": "disponível",
        "partial": "parcial",
        "no_local_data": "sem registros compatíveis",
        "request_failed": "leitura indisponível",
        "unknown": "aguardando leitura",
    }
    text = f"{name}: {labels.get(status, 'estado desconhecido')}"
    totals = history.get("totals")
    if status in {"available", "partial"} and isinstance(totals, dict):

        def count(value):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return f"{value:,}".replace(",", ".")
            return "—"

        semantics = (
            " (entrada inclui cache; saída inclui raciocínio)" if codex else " (entrada sem cache)"
        )
        text += (
            f" · entrada {count(totals.get('input_tokens'))}"
            f" · saída {count(totals.get('output_tokens'))}{semantics}"
        )
    if history.get("coverage_partial") is True and status != "partial":
        text += " · cobertura parcial"
    return text


class HudWindow(QWidget):
    opacity_changed = Signal(int)
    click_through_changed = Signal(bool)
    compact_changed = Signal(bool)
    request_quota_visibility = Signal()
    renewed = Signal(str)

    def __init__(
        self,
        on_moved: Callable[[int, int], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        compact: bool = False,
        on_compact_changed: Callable[[bool], None] | None = None,
        opacity: int = 100,
        click_through: bool = False,
    ) -> None:
        super().__init__()
        self.on_moved = on_moved
        self._clock = clock or (lambda: datetime.now(UTC))
        self._drag_offset: QPoint | None = None
        self._manage_callback: Callable[[], None] | None = None
        self._agy_refresh_callback: Callable[[], None] | None = None
        self._dashboard_callback: Callable[[], None] | None = None
        self._source_has_data = {
            "claude": False,
            "codex": False,
            "antigravity": False,
        }
        self._selection_active = False
        # Visual preference only: which provider cards are shown (never consent).
        self._displayed_sources = parse_displayed_sources(None)
        self._narrow_header_active = False
        self._expanded_layout_key: tuple | None = None
        self._compact_groups: dict[str, QWidget] = {}
        self._status_layout_pending = False
        self._quota_visibility = {
            "claude_cli_5h": True,
            "claude_cli_weekly": True,
            "codex_cli_primary": True,
            "codex_cli_secondary": True,
            "antigravity": True,
        }
        self.compact = bool(compact)
        self.on_compact_changed = on_compact_changed
        self._hover_expanded = False
        self.opacity = clamp_opacity(opacity)
        self.click_through = bool(click_through)
        self._payloads = {
            "claude": {"status": "not_connected"},
            "codex": {"status": "not_connected"},
            "antigravity": {"status": "not_connected"},
            "antigravity_cli": {"status": "unknown"},
        }
        self._codex_payload = self._payloads["codex"]
        self._codex_observed_at = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        if self.click_through:
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, True)
        self.setWindowOpacity(self.opacity / 100)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet(hud_stylesheet())

        self._leave_timer = QTimer(self)
        self._leave_timer.setSingleShot(True)
        self._leave_timer.setInterval(LEAVE_DELAY_MS)
        self._leave_timer.timeout.connect(self._on_leave_timeout)

        self.title_label = QLabel("NeuralMeter")
        self.title_label.setStyleSheet("color:#f2f2f2;font-weight:bold;font-size:13pt;")
        self.status_label = QLabel("0 de 3 IAs conectadas")
        self.status_label.setStyleSheet("color:#bdc7d3;font-size:9pt;")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.dashboard_button = QPushButton("Abrir Dashboard")
        self.dashboard_button.setAccessibleName("Abrir Dashboard local")
        self.dashboard_button.setEnabled(False)
        self.dashboard_button.setToolTip("Dashboard indisponível")
        self.dashboard_button.clicked.connect(self.open_dashboard)
        self.manage_button = QPushButton("Gerenciar conexões")
        self.manage_button.setAccessibleName("Gerenciar conexões")
        self.manage_button.clicked.connect(self.open_connections)
        # Header actions never shrink below their text (no clipping under font scaling).
        for action_button in (self.dashboard_button, self.manage_button):
            action_button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        # Grid header: one row when wide; actions move to a second row on narrow headers so
        # font scaling never squeezes or clips them (see _place_header_actions).
        header = QGridLayout()
        header.addWidget(self.title_label, 0, 0)
        header.addWidget(self.status_label, 0, 1)
        header.addWidget(self.dashboard_button, 0, 2)
        header.addWidget(self.manage_button, 0, 3)
        header.setColumnStretch(1, 1)
        self._header_grid = header
        self._header_actions_wrapped = False

        self.cli_status = self._status_label("Claude Code: desconectado")
        self.codex_status = self._status_label("Codex CLI: desconectado")
        self.antigravity_status = self._status_label("Antigravity: desconectado")

        self.expanded_page = QWidget()
        expanded = QVBoxLayout(self.expanded_page)
        expanded.setContentsMargins(16, 12, 16, 12)
        expanded.setSpacing(10)
        expanded.addLayout(header)
        self._expanded_cards_scroll = QScrollArea()
        self._expanded_cards_scroll.setObjectName("expandedCardsScroll")
        self._expanded_cards_scroll.setWidgetResizable(True)
        self._expanded_cards_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._expanded_cards_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._expanded_cards_scroll.setStyleSheet(
            "QScrollArea { background:transparent; border:0; }"
        )
        self._expanded_cards_scroll.viewport().setStyleSheet("background:transparent;")
        self._expanded_cards_content = QWidget()
        self._expanded_cards_content.setObjectName("expandedCardsContent")
        self._expanded_cards_content.setStyleSheet("background:transparent;border:0;")
        self._expanded_card_grid = QGridLayout(self._expanded_cards_content)
        self._expanded_card_grid.setContentsMargins(0, 0, 0, 0)
        self._expanded_card_grid.setSpacing(10)
        self._expanded_cards_scroll.setWidget(self._expanded_cards_content)
        self._expanded_cards_scroll.setMinimumHeight(0)
        self._quota_layouts = {}
        self._quota_scrolls = {}
        self.provider_cards = {}
        self._provider_headings = {}
        self._provider_status_labels = {}
        self._sparklines: dict[str, Sparkline] = {}
        for key, title, status, icon_name in (
            ("claude", "Claude Code", self.cli_status, "claude"),
            ("codex", "Codex CLI", self.codex_status, "codex"),
            ("antigravity", "Antigravity", self.antigravity_status, "antigravity"),
        ):
            card = QFrame()
            card.setObjectName("providerCard")
            card.setStyleSheet(
                f"QFrame#providerCard {{ background:{TOKENS['card_inner']};"
                f" border:1px solid {TOKENS['card_border']}; border-radius:{RADIUS_INNER}px; }}"
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 10, 12, 10)
            card_layout.setSpacing(7)
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            badge = QLabel()
            badge.setPixmap(icon(icon_name, TOKENS["accent"], 18).pixmap(18, 18))
            badge.setStyleSheet("border:0;")
            heading = QLabel(title)
            heading.setStyleSheet(
                f"color:{TOKENS['text']};font-size:11pt;font-weight:650;border:0;"
            )
            head.addWidget(badge)
            head.addWidget(heading, 1)
            card_layout.addLayout(head)
            status.setStyleSheet(f"color:{TOKENS['muted']};font-size:8pt;border:0;")
            status.setObjectName(f"{key}Status")
            card_layout.addWidget(status)
            if key == "antigravity":
                # Explicit agy quota is never polled: the action renews it on demand.
                self.antigravity_refresh_button = QPushButton("Atualizar quota do agy")
                self.antigravity_refresh_button.setObjectName("antigravityRefresh")
                self.antigravity_refresh_button.setVisible(False)
                self.antigravity_refresh_button.clicked.connect(self._on_antigravity_refresh)
                card_layout.addWidget(self.antigravity_refresh_button)
            if key in {"claude", "codex"}:
                spark = Sparkline()
                spark.setVisible(False)
                spark.setObjectName(f"{key}Sparkline")
                self._sparklines[key] = spark
                card_layout.addWidget(spark)
            quota_scroll = QScrollArea()
            quota_scroll.setObjectName(f"{key}QuotaScroll")
            quota_scroll.setWidgetResizable(True)
            quota_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            quota_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            quota_scroll.setFrameShape(QFrame.Shape.NoFrame)
            quota_scroll.setStyleSheet("QScrollArea { background:transparent; border:0; }")
            quota_scroll.viewport().setStyleSheet("background:transparent;")
            quota_content = QWidget()
            quota_content.setStyleSheet("background:transparent;border:0;")
            quota_layout = QVBoxLayout(quota_content)
            quota_layout.setContentsMargins(0, 0, 0, 0)
            quota_layout.setSpacing(4)
            quota_scroll.setWidget(quota_content)
            quota_scroll.setMinimumHeight(0)
            card_layout.addWidget(quota_scroll, 1)
            self._quota_layouts[key] = quota_layout
            self._quota_scrolls[key] = quota_scroll
            self.provider_cards[key] = card
            self._provider_headings[key] = heading
            self._provider_status_labels[key] = status
        self._expanded_columns = len(self.provider_cards)
        self._place_expanded_cards(self._expanded_columns)
        expanded.addWidget(self._expanded_cards_scroll, 1)
        self.empty_quota_label = QLabel("Nenhuma quota selecionada")
        self.empty_quota_label.setStyleSheet("color:#d0d0d0;font-size:9pt;")
        self.empty_quota_action = QPushButton("Escolher quotas")
        self.empty_quota_action.clicked.connect(self.request_quota_visibility.emit)
        expanded.addWidget(self.empty_quota_label)
        expanded.addWidget(self.empty_quota_action)
        self.empty_source_label = QLabel("Nenhuma fonte exibida")
        self.empty_source_label.setStyleSheet("color:#d0d0d0;font-size:9pt;")
        self.empty_source_action = QPushButton("Escolher fontes exibidas")
        self.empty_source_action.clicked.connect(self.request_quota_visibility.emit)
        self.empty_source_label.hide()
        self.empty_source_action.hide()
        expanded.addWidget(self.empty_source_label)
        expanded.addWidget(self.empty_source_action)
        expanded.addStretch(1)

        self.compact_page = QWidget()
        compact_layout = QVBoxLayout(self.compact_page)
        compact_layout.setContentsMargins(12, 8, 12, 8)
        compact_layout.setSpacing(3)
        compact_header = QHBoxLayout()
        self.dashboard_compact_button = QPushButton("Dashboard")
        self.dashboard_compact_button.setAccessibleName("Abrir Dashboard local")
        self.dashboard_compact_button.setEnabled(False)
        self.dashboard_compact_button.setToolTip("Dashboard indisponível")
        self.dashboard_compact_button.clicked.connect(self.open_dashboard)
        self.dashboard_compact_button.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )
        compact_header.addWidget(self.dashboard_compact_button)
        self.manage_compact_button = QPushButton("Conexões")
        self.manage_compact_button.setAccessibleName("Gerenciar conexões")
        self.manage_compact_button.clicked.connect(self.open_connections)
        self.manage_compact_button.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )
        compact_header.addWidget(self.manage_compact_button)
        compact_layout.addLayout(compact_header)
        self.compact_scroll = QScrollArea()
        self.compact_scroll.setObjectName("compactQuotaScroll")
        self.compact_scroll.setWidgetResizable(True)
        self.compact_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.compact_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.compact_scroll.setStyleSheet("QScrollArea { background:transparent; border:0; }")
        self.compact_scroll.viewport().setStyleSheet("background:transparent;")
        compact_content = QWidget()
        compact_content.setStyleSheet("background:transparent;border:0;")
        compact_content_layout = QVBoxLayout(compact_content)
        compact_content_layout.setContentsMargins(0, 0, 0, 0)
        compact_content_layout.setSpacing(4)
        self.compact_meters = {}
        self._compact_layouts = {}
        for key, title in (
            ("claude", "Claude Code"),
            ("codex", "Codex CLI"),
            ("antigravity", "Antigravity"),
        ):
            group = QWidget()
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(0, 0, 0, 2)
            group_layout.setSpacing(2)
            group_title = QLabel(title)
            group_title.setStyleSheet("color:#f2f5fa;font-size:9pt;font-weight:600;")
            group_layout.addWidget(group_title)
            meter_rows = []
            for _ in range(2):
                row = _CompactQuotaRow("Janela não informada", group)
                group_layout.addWidget(row)
                meter_rows.append(row)
            compact_content_layout.addWidget(group)
            self._compact_groups[key] = group
            self._compact_layouts[key] = group_layout
            self.compact_meters[key] = meter_rows
        compact_content.setFixedHeight(compact_content_layout.minimumSize().height())
        self.compact_scroll.setWidget(compact_content)
        self.compact_scroll.setMinimumHeight(0)
        self.compact_scroll.setMaximumHeight(compact_content_layout.minimumSize().height())
        compact_layout.addWidget(self.compact_scroll, 1)
        self.empty_quota_compact_label = QLabel("Nenhuma quota selecionada")
        self.empty_quota_compact_label.setStyleSheet("color:#d0d0d0;font-size:8pt;")
        self.empty_quota_compact_action = QPushButton("Mostrar quotas")
        self.empty_quota_compact_action.clicked.connect(self.request_quota_visibility.emit)
        compact_layout.addWidget(self.empty_quota_compact_label)
        compact_layout.addWidget(self.empty_quota_compact_action)
        self.empty_source_compact_label = QLabel("Nenhuma fonte exibida")
        self.empty_source_compact_label.setStyleSheet("color:#d0d0d0;font-size:8pt;")
        self.empty_source_compact_action = QPushButton("Escolher fontes exibidas")
        self.empty_source_compact_action.clicked.connect(self.request_quota_visibility.emit)
        self.empty_source_compact_label.hide()
        self.empty_source_compact_action.hide()
        compact_layout.addWidget(self.empty_source_compact_label)
        compact_layout.addWidget(self.empty_source_compact_action)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.expanded_page)
        self.stack.addWidget(self.compact_page)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.stack)
        self._quota_rows = {source: [] for source in ("claude", "codex", "antigravity")}
        self._apply_mode()

        self._tick_timer = QTimer(self)
        self._tick_timer.timeout.connect(self.tick)
        self._tick_timer.start(1000)
        self._render_statuses()
        self._render_quota_selection()
        self._schedule_status_layout()

    @staticmethod
    def _status_label(text: str, size: int = 10) -> QLabel:
        label = QLabel(text)
        label.setStyleSheet(f"color:#d0d0d0;font-size:{size}pt;")
        label.setWordWrap(True)
        return label

    @staticmethod
    def _minimum_label_word_width(label: QLabel) -> int:
        words = label.text().split()
        return max(
            (label.fontMetrics().horizontalAdvance(word) for word in words),
            default=0,
        )

    def _minimum_expanded_card_width(self) -> int:
        minimum = 0
        for source in self._visible_provider_keys():
            card = self.provider_cards[source]
            margins = card.layout().contentsMargins()
            content_width = (
                self._provider_headings[source]
                .fontMetrics()
                .horizontalAdvance(self._provider_headings[source].text())
            )
            content_width = max(
                content_width,
                self._minimum_label_word_width(self._provider_status_labels[source]),
            )
            for row in self._quota_rows[source]:
                top_layout = row.layout().itemAt(0).layout()
                row_width = (
                    self._minimum_label_word_width(row.title)
                    + self._minimum_label_word_width(row.value)
                    + max(8, top_layout.spacing())
                )
                content_width = max(
                    content_width,
                    row_width,
                    self._minimum_label_word_width(row.reset),
                )
            minimum = max(
                minimum,
                content_width + margins.left() + margins.right() + 40,
            )
        return max(minimum, CARD_MIN_WIDTH)

    def _visible_provider_keys(self) -> list[str]:
        return [key for key in self.provider_cards if self._displayed_sources.get(key, True)]

    def _expanded_cards_width(self) -> int:
        """Width the visible columns need: columns x minimum card width + gaps."""
        visible = max(1, len(self._visible_provider_keys()))
        columns = max(1, min(self._expanded_columns, visible))
        spacing = self._expanded_card_grid.spacing()
        card_width = max(1, self._minimum_expanded_card_width())
        return columns * card_width + (columns - 1) * spacing

    def _expanded_fixed_height(self, page_layout) -> int:
        """Height of the expanded page except the cards area (header, empty-state rows, gaps)."""
        if page_layout is None:
            return 0
        margins = page_layout.contentsMargins()
        scroll_visible = not self._expanded_cards_scroll.isHidden()
        others = 0
        visible_items = 1 if scroll_visible else 0
        for index in range(page_layout.count()):
            item = page_layout.itemAt(index)
            if item is None or item.isEmpty() or item.widget() is self._expanded_cards_scroll:
                continue
            others += item.sizeHint().height()
            visible_items += 1
        gaps = max(0, visible_items - 1) * page_layout.spacing()
        return margins.top() + margins.bottom() + others + gaps

    def _expanded_cards_height(self, width: int) -> int:
        """Height the cards need at this width (word-wrapped labels grow with narrower widths)."""
        layout = self._expanded_card_grid
        if layout.hasHeightForWidth():
            return max(0, layout.heightForWidth(width))
        return max(0, layout.sizeHint().height())

    def _place_expanded_cards(self, columns: int) -> None:
        while self._expanded_card_grid.count():
            self._expanded_card_grid.takeAt(0)
        visible = self._visible_provider_keys()
        for key, card in self.provider_cards.items():
            card.setVisible(key in visible)
        for index, key in enumerate(visible):
            self._expanded_card_grid.addWidget(
                self.provider_cards[key], index // columns, index % columns
            )
        # Reset every provider slot, not only the visible ones: a column left stretched
        # by an earlier, wider layout would take the spare width as an empty column.
        used = min(columns, len(visible))
        for column in range(len(self.provider_cards)):
            self._expanded_card_grid.setColumnStretch(column, int(column < used))

    def _reflow_expanded_cards(self, available_width: int) -> None:
        spacing = self._expanded_card_grid.spacing()
        minimum_width = max(1, self._minimum_expanded_card_width())
        visible_count = max(1, len(self._visible_provider_keys()))
        columns = max(
            1,
            min(
                visible_count,
                (max(1, available_width) + spacing) // (minimum_width + spacing),
            ),
        )
        if columns != self._expanded_columns:
            self._expanded_columns = columns
            self._place_expanded_cards(columns)

    def _schedule_status_layout(self) -> None:
        if self._status_layout_pending:
            return
        self._status_layout_pending = True
        QTimer.singleShot(0, self._reflow_status_labels)

    def _reflow_status_labels(self) -> None:
        self._status_layout_pending = False
        for label in (self.cli_status, self.codex_status, self.antigravity_status):
            document = QTextDocument()
            document.setDocumentMargin(0)
            document.setDefaultFont(label.font())
            document.setPlainText(label.text())
            margins = label.contentsMargins()
            document.setTextWidth(
                max(1, label.contentsRect().width() - margins.left() - margins.right())
            )
            minimum_height = math.ceil(document.size().height()) + margins.top() + margins.bottom()
            if label.minimumHeight() != minimum_height:
                label.setMinimumHeight(minimum_height)
        self._apply_mode()

    def paintEvent(self, event) -> None:  # noqa: N802
        """Translucent dark card: vertical gradient, rounded corners, hairline border."""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        gradient = QLinearGradient(0, 0, 0, self.height())
        top = QColor(TOKENS["card_top"])
        bottom = QColor(TOKENS["card_bottom"])
        gradient.setColorAt(0, QColor(top.red(), top.green(), top.blue(), 236))
        gradient.setColorAt(1, QColor(bottom.red(), bottom.green(), bottom.blue(), 240))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawRoundedRect(rect, RADIUS_CARD, RADIUS_CARD)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 22), 1))
        painter.drawRoundedRect(rect, RADIUS_CARD, RADIUS_CARD)
        painter.end()

    def set_connections_callback(self, callback: Callable[[], None]) -> None:
        self._manage_callback = callback

    def set_agy_refresh_callback(self, callback: Callable[[], None] | None) -> None:
        self._agy_refresh_callback = callback

    def _on_antigravity_refresh(self) -> None:
        if self._agy_refresh_callback is not None:
            self._agy_refresh_callback()

    def set_dashboard_callback(self, callback: Callable[[], None] | None) -> None:
        self._dashboard_callback = callback
        available = callback is not None
        for button in (self.dashboard_button, self.dashboard_compact_button):
            button.setEnabled(available)
            button.setToolTip("Abre Dashboard existente" if available else "Dashboard indisponível")

    def open_dashboard(self) -> None:
        if self._dashboard_callback is not None:
            self._dashboard_callback()

    def _set_quota_rows(self, source: str, rows: list[dict]) -> None:
        layout = self._quota_layouts[source]
        rendered = self._quota_rows[source]
        for index, data in enumerate(rows):
            if index >= len(rendered):
                row = _QuotaRow("Quota", self.provider_cards[source])
                rendered.append(row)
                layout.addWidget(row)
            row = rendered[index]
            row.update_value(
                str(data.get("label") or "Janela não informada"),
                data.get("percent"),
                data.get("reset_at"),
                self._clock,
                str(data.get("tooltip") or ""),
                reset_state=data.get("reset_state", "unknown"),
                observed_at=data.get("observed_at"),
            )
            row.setVisible(data.get("visible", True))
        for row in rendered[len(rows) :]:
            row.hide()

    def _set_compact_rows(self, source: str, rows: list[dict]) -> None:
        rendered = self.compact_meters[source]
        for index, row in enumerate(rendered):
            data = rows[index] if index < len(rows) else {}
            row.update_value(
                str(data.get("label") or "Janela não informada"),
                data.get("percent"),
                data.get("reset_at"),
                self._clock,
                str(data.get("tooltip") or ""),
                reset_state=data.get("reset_state", "unknown"),
                observed_at=data.get("observed_at"),
            )
            row.setVisible(data.get("visible", True))

    def open_connections(self) -> None:
        if self._manage_callback is not None:
            self._manage_callback()

    @staticmethod
    def _valid_percent(percent, reset_at, now, *, reset_state="unknown", observed_at=None) -> bool:
        return _valid_quota_value(percent, reset_at, reset_state, observed_at, now)

    def _update_source_summary(self, source: str, status: str) -> None:
        if source not in {"claude", "codex", "antigravity"}:
            return
        self._source_has_data[source] = status in {
            "available",
            "partial",
            "no_local_data",
            "connected",
            "ok",
        }
        self._refresh_status_summary()

    def _status_summary(self) -> tuple[str, str]:
        """(label, tooltip) counting only displayed sources; hidden ones are not summarized."""
        shown = [key for key in self._source_has_data if self._displayed_sources.get(key, True)]
        total = len(shown)
        if total == 0:
            return "Nenhuma IA exibida", "Nenhuma fonte exibida"
        count = sum(1 for key in shown if self._source_has_data[key])
        tooltip = f"{count} de {total} IAs exibidas conectadas"
        label = f"{count}/{total}" if self._narrow_header_active else tooltip
        return label, tooltip

    def _refresh_status_summary(self) -> None:
        label, tooltip = self._status_summary()
        self.status_label.setText(label)
        self.status_label.setToolTip(tooltip)

    def _set_sparkline(self, key: str, history: object) -> None:
        """7-day token trend only when local history is authorised and has evidence."""
        spark = self._sparklines.get(key)
        if spark is None:
            return
        values = history.get("daily_tokens") if isinstance(history, dict) else None
        visible = (
            isinstance(history, dict)
            and history.get("consent") is True
            and has_history_trend(values)
        )
        spark.setValues(values if visible else [])
        spark.setVisible(bool(visible))
        spark.setToolTip("Tokens locais · últimos 7 dias" if visible else "")

    def set_cli_status(self, data: dict) -> None:
        self._payloads["claude"] = dict(data)
        status = str(data.get("status", "unknown"))
        auth_status = data.get("auth_status", "unknown")
        history = data.get("history")
        self._set_sparkline("claude", history)
        summary_status = (
            status
            if status in {"available", "connected", "ok"}
            else (history.get("status") if isinstance(history, dict) else status)
        )
        self._update_source_summary("claude", summary_status)
        labels = {
            "unknown": "Verificando",
            "not_connected": "Não conectado",
            "available": "Conectado",
            "partial": "Cobertura parcial",
            "not_authenticated": "Autenticação necessária",
            "token_expired": "Quota indisponível",
            "identity_changed": "Sessão atualizada",
            "unsupported_auth": "Autenticação incompatível",
            "request_failed": "Consulta indisponível",
            "quota_unavailable": "Quota indisponível",
            "session_expired": "Sessão expirada; renove no Claude Code",
            "rate_limited": "Limite temporário",
            "cli_not_installed": "Fonte local não detectada",
            "disconnected": "Desconectado",
        }
        if status == "quota_unavailable" and auth_status == "authenticated":
            labels[status] = "Sessão autenticada; quota indisponível"
        details = []
        observed_at = data.get("observed_at")
        windows = (("five_hour", "5h", "claude_cli_5h"), ("seven_day", "7d", "claude_cli_weekly"))
        rows = []
        compact_rows = []
        for key, name, selection in windows:
            quota = data.get(key) if isinstance(data.get(key), dict) else {}
            percent = quota.get("percent")
            reset = quota.get("reset_at")
            reset_state = quota.get("reset_state", "unknown")
            visible = self._quota_visibility.get(selection, False)
            if visible:
                if isinstance(reset, datetime) and reset <= self._clock():
                    details.append(f"{name}: quota desconhecida; reset vencido")
                elif self._valid_percent(
                    percent,
                    reset,
                    self._clock(),
                    reset_state=reset_state,
                    observed_at=observed_at,
                ):
                    reset_text = (
                        format_countdown(reset, self._clock())
                        if isinstance(reset, datetime)
                        else "desconhecido"
                    )
                    details.append(f"{name}: {percent:g}% usado; reset {reset_text}")
                else:
                    details.append(f"{name}: quota desconhecida; reset desconhecido")
            rows.append(
                {
                    "label": name,
                    "percent": percent,
                    "reset_at": reset,
                    "reset_state": reset_state,
                    "observed_at": observed_at,
                    "visible": visible,
                }
            )
            compact_rows.append(
                {
                    "label": name,
                    "percent": percent,
                    "reset_at": reset,
                    "reset_state": reset_state,
                    "observed_at": observed_at,
                    "visible": visible,
                }
            )
        self._set_quota_rows("claude", rows)
        self._set_compact_rows("claude", compact_rows)
        history_text = _history_summary("Claude Code", history)
        if history_text is not None:
            details.append(history_text)
        self.cli_status.setText(labels.get(status, "Estado desconhecido"))
        self.cli_status.setToolTip(
            "\n".join(details or [labels.get(status, "Estado desconhecido")])
        )
        self._apply_mode()
        self._schedule_status_layout()

    def set_codex_status(self, data: dict) -> None:
        self._payloads["codex"] = dict(data)
        self._codex_payload = dict(data)
        self._codex_observed_at = data.get("observed_at")
        status = str(data.get("status", "unknown"))
        history = data.get("history")
        self._set_sparkline("codex", history)
        summary_status = (
            status
            if status in {"available", "connected", "ok"}
            else (history.get("status") if isinstance(history, dict) else status)
        )
        self._update_source_summary("codex", summary_status)
        labels = {
            "available": "Conectado",
            "not_connected": "Não conectado",
            "partial": "Cobertura parcial",
            "cli_not_installed": "Fonte local não detectada",
            "not_authenticated": "Autenticação necessária",
            "auth_required": "Autenticação necessária",
            "identity_changed": "Sessão atualizada",
            "timeout": "Sem resposta",
            "rate_limited": "Limite temporário",
            "quota_unavailable": "Quota indisponível",
            "session_expired": "Sessão expirada; renove no Claude Code",
            "request_failed": "Consulta indisponível",
            "unsupported_auth": "Autenticação incompatível",
        }
        details = []
        if data.get("coverage_partial"):
            details.append("Cobertura parcial (limite 256 janelas)")
        rows = []
        compact_candidates = []
        for window in data.get("windows", [])[:256]:
            if not isinstance(window, dict):
                continue
            scope = str(window.get("scope", ""))[:32]
            limit_id = str(window.get("limit_id", "codex"))[:48].lower()
            selected = (
                f"codex_cli_{scope}" if limit_id == "codex" else f"codex_cli_{limit_id}_{scope}"
            )
            if not self._quota_visibility.get(selected, False):
                continue
            percent = window.get("percent")
            reset = window.get("reset_at")
            reset_state = window.get("reset_state", "unknown")
            observed_at = data.get("observed_at")
            if isinstance(reset, datetime) and reset <= self._clock():
                value = "quota desconhecida (reset vencido)"
            elif self._valid_percent(
                percent,
                reset,
                self._clock(),
                reset_state=reset_state,
                observed_at=observed_at,
            ):
                value = f"{percent:g}% usado"
            else:
                value = "quota desconhecida"
            reset_text = (
                format_countdown(reset, self._clock())
                if isinstance(reset, datetime)
                else "desconhecido"
            )
            label = str(window.get("limit_name") or limit_id)[:48]
            duration = window.get("window_minutes")
            duration_text = (
                f" {duration}m"
                if isinstance(duration, int) and not isinstance(duration, bool)
                else ""
            )
            window_name = (
                "5h"
                if duration == 300
                else "7d"
                if duration == 10080
                else f"{duration} min"
                if isinstance(duration, int) and not isinstance(duration, bool)
                else "Janela não informada"
            )
            details.append(f"{label} · {scope}{duration_text}: {value}; reset {reset_text}")
            rows.append(
                {
                    "label": f"{window_name} · {label}",
                    "percent": percent,
                    "reset_at": reset,
                    "reset_state": reset_state,
                    "observed_at": observed_at,
                    "visible": self._quota_visibility.get(selected, False),
                }
            )
            compact_candidates.append(
                (duration, window_name, label, percent, reset, selected, reset_state, observed_at)
            )
        while len(rows) < 2:
            fallback_scope = "primary" if not rows else "secondary"
            rows.append(
                {
                    "label": "Janela não informada",
                    "percent": None,
                    "reset_at": None,
                    "reset_state": "unknown",
                    "observed_at": None,
                    "visible": self._quota_visibility.get(f"codex_cli_{fallback_scope}", False),
                }
            )
        self._set_quota_rows("codex", rows)
        compact_candidates.sort(
            key=lambda item: (
                0
                if item[0] == 300
                else 1
                if item[0] == 10080
                else 2
                if isinstance(item[0], int)
                else 3,
                item[0] if isinstance(item[0], int) else math.inf,
                item[2].casefold(),
            )
        )
        compact_rows = [
            {
                "label": item[1],
                "percent": item[3],
                "reset_at": item[4],
                "reset_state": item[6],
                "observed_at": item[7],
                "visible": self._quota_visibility.get(item[5], False),
            }
            for item in compact_candidates[:2]
        ]
        while len(compact_rows) < 2:
            fallback_scope = "primary" if not compact_rows else "secondary"
            compact_rows.append(
                {
                    "label": "Janela não informada",
                    "percent": None,
                    "reset_at": None,
                    "reset_state": "unknown",
                    "observed_at": None,
                    "visible": self._quota_visibility.get(f"codex_cli_{fallback_scope}", False),
                }
            )
        self._set_compact_rows("codex", compact_rows)
        history_text = _history_summary("Codex CLI", history, codex=True)
        if history_text is not None:
            details.append(history_text)
        self.codex_status.setText(labels.get(status, "Estado desconhecido"))
        self.codex_status.setToolTip(
            "\n".join(details or [labels.get(status, "Estado desconhecido")])
        )
        self._apply_mode()
        self._schedule_status_layout()

    def set_antigravity_status(self, data: dict) -> None:
        self._payloads["antigravity"] = dict(data)
        status = str(data.get("status", "unknown"))
        self._update_source_summary("antigravity", status)
        labels = {
            "unknown": "Verificando",
            "not_connected": "Não conectado",
            "consent_required": "Autorização necessária",
            "ide_not_found": "Serviço local não detectado",
            "server_not_found": "Serviço local não detectado",
            "quota_unavailable": "Quota indisponível",
            "request_failed": "Consulta indisponível",
            "identity_changed": "Estado atualizado",
            "available": "Conectado",
            "partial": "Cobertura parcial",
        }
        quota_rows = []
        compact_candidates = []
        for bucket in data.get("buckets", [])[:256]:
            if not isinstance(bucket, dict):
                continue
            bucket_id = str(bucket.get("bucket_id", ""))[:48].lower()
            window = str(bucket.get("window", "unknown"))[:24].lower()
            key = f"antigravity_{bucket_id}_{window}"
            if not self._quota_visibility.get(
                key, self._quota_visibility.get("antigravity", False)
            ):
                continue
            percent = bucket.get("used_percent")
            reset = bucket.get("reset_at")
            reset_state = bucket.get("reset_state", "unknown")
            observed_at = data.get("observed_at")
            model = str(bucket.get("model") or bucket_id)[:48]
            duration = bucket.get("window_minutes")
            window_name = (
                "5h"
                if duration == 300 or window == "5h"
                else "7d"
                if duration == 10080 or window == "weekly"
                else "Janela não informada"
            )
            unknown_window = window_name == "Janela não informada"
            quota_rows.append(
                {
                    "label": "Janela?" if unknown_window else f"{model} · {window_name}",
                    "tooltip": f"{model} · {window_name}",
                    "percent": percent,
                    "reset_at": reset,
                    "reset_state": reset_state,
                    "observed_at": observed_at,
                    "visible": self._quota_visibility.get(
                        key, self._quota_visibility.get("antigravity", False)
                    ),
                }
            )
            compact_candidates.append(
                (
                    duration,
                    window_name,
                    model,
                    percent,
                    reset,
                    key,
                    window,
                    reset_state,
                    observed_at,
                )
            )
        while len(quota_rows) < 2:
            quota_rows.append(
                {
                    "label": "Janela?",
                    "tooltip": "Janela não informada",
                    "percent": None,
                    "reset_at": None,
                    "reset_state": "unknown",
                    "observed_at": None,
                    "visible": self._quota_visibility.get("antigravity", False),
                }
            )
        self._set_quota_rows("antigravity", quota_rows)
        compact_candidates.sort(
            key=lambda item: (
                0
                if item[0] == 300 or item[6] == "5h"
                else 1
                if item[0] == 10080 or item[6] == "weekly"
                else 2
                if isinstance(item[0], int)
                else 3,
                item[0] if isinstance(item[0], int) else math.inf,
                item[2].casefold(),
            )
        )
        compact_rows = [
            {
                "label": (
                    "Janela?" if item[1] == "Janela não informada" else f"{item[2]} · {item[1]}"
                ),
                "tooltip": f"{item[2]} · {item[1]}",
                "percent": item[3],
                "reset_at": item[4],
                "reset_state": item[7],
                "observed_at": item[8],
                "visible": self._quota_visibility.get(
                    item[5], self._quota_visibility.get("antigravity", False)
                ),
            }
            for item in compact_candidates[:2]
        ]
        while len(compact_rows) < 2:
            compact_rows.append(
                {
                    "label": "Janela?",
                    "tooltip": "Janela não informada",
                    "percent": None,
                    "reset_at": None,
                    "reset_state": "unknown",
                    "observed_at": None,
                    "visible": self._quota_visibility.get("antigravity", False),
                }
            )
        self._set_compact_rows("antigravity", compact_rows)
        tooltip = [labels.get(status, "Estado desconhecido")]
        if data.get("coverage_partial"):
            tooltip.append("Cobertura parcial; limite de 256 janelas")
        if status == "available" and not data.get("identity_known", False):
            tooltip.append("Identidade de conta não exposta pelo serviço")
        if not any(row.get("percent") is not None for row in quota_rows):
            tooltip.append("Quota desconhecida; nenhuma janela válida recebida")
        elif len(quota_rows) > 4:
            tooltip.append(f"{len(quota_rows) - 4} janelas adicionais na lista expandida")
        label = labels.get(status, "Estado desconhecido")
        renewable = data.get("refresh_available") is True
        last_observed = _parse_observed(data.get("cli_quota_last_observed_at"))
        if last_observed is not None:
            # Explicit agy quota age is always visible; renewal hint only when it is gone.
            minutes = max(0, int((datetime.now(UTC) - last_observed).total_seconds() // 60))
            label = f"Atualizado há {minutes} min"
            if renewable:
                label += " · Atualize para renovar"
        elif renewable and status == "unknown" and data.get("cli_quota_last_observed_at"):
            label = "Quota expirada"
        self.antigravity_status.setText(label)
        self.antigravity_status.setToolTip("\n".join(tooltip))
        button = getattr(self, "antigravity_refresh_button", None)
        if button is not None:
            button.setVisible(
                bool(data.get("consent")) and data.get("refresh_available") is not False
            )
        self._apply_mode()
        self._schedule_status_layout()

    def set_antigravity_cli_status(self, data: dict) -> None:
        self._payloads["antigravity_cli"] = dict(data)

    def _render_statuses(self) -> None:
        self.cli_status.show()
        self.codex_status.show()
        self.antigravity_status.show()

    def set_quota_visibility(self, selection: dict[str, bool], *, resize: bool = True) -> None:
        self._quota_visibility = parse_quota_visibility(selection)
        self._selection_active = resize
        self._render_quota_selection()
        self._render_statuses()
        self.set_cli_status(self._payloads["claude"])
        self.set_codex_status(self._payloads["codex"])
        self.set_antigravity_status(self._payloads["antigravity"])
        self.set_antigravity_cli_status(self._payloads["antigravity_cli"])
        self._apply_mode()

    def set_displayed_sources(self, value: dict | None) -> None:
        """Show only displayed providers; hiding never changes consent or readers."""
        parsed = parse_displayed_sources(value)
        if parsed == self._displayed_sources:
            return
        self._displayed_sources = parsed
        visible = self._visible_provider_keys()
        self._place_expanded_cards(max(1, len(visible)))
        self._expanded_columns = max(1, len(visible))
        for key, group in self._compact_groups.items():
            group.setVisible(parsed.get(key, True))
        empty = not visible
        self._expanded_cards_scroll.setVisible(not empty)
        self.compact_scroll.setVisible(not empty)
        self.empty_source_label.setVisible(empty)
        self.empty_source_action.setVisible(empty)
        self.empty_source_compact_label.setVisible(empty)
        self.empty_source_compact_action.setVisible(empty)
        self._apply_mode()

    def _render_quota_selection(self) -> None:
        empty = not any(self._quota_visibility.values())
        self.empty_quota_label.setVisible(empty)
        self.empty_quota_action.setVisible(empty)
        self.empty_quota_compact_label.setVisible(empty)
        self.empty_quota_compact_action.setVisible(empty)

    def on_update(self, kind: str, payload: dict) -> None:
        if kind == "cli":
            self.set_cli_status(payload)
        elif kind == "codex":
            self.set_codex_status(payload)
        elif kind == "antigravity":
            self.set_antigravity_status(payload)
        elif kind == "antigravity_cli":
            self.set_antigravity_cli_status(payload)

    def tick(self) -> None:
        now = self._clock()
        for source, payload in tuple(self._payloads.items()):
            observed = payload.get("observed_at")
            if isinstance(observed, datetime) and (now - observed).total_seconds() > 120:
                status = {
                    "claude": self.set_cli_status,
                    "codex": self.set_codex_status,
                    "antigravity": self.set_antigravity_status,
                    "antigravity_cli": self.set_antigravity_cli_status,
                }[source]
                status({"status": "unknown"})
                continue
            if source == "codex":
                data = dict(payload)
                data["windows"] = [
                    {**w, "percent": None, "reset_at": None}
                    if isinstance(w, dict)
                    and isinstance(w.get("reset_at"), datetime)
                    and w["reset_at"] <= now
                    else w
                    for w in payload.get("windows", [])
                ]
                self.set_codex_status(data)
            elif source == "antigravity":
                data = dict(payload)
                data["buckets"] = [
                    {**b, "used_percent": None, "reset_at": None}
                    if isinstance(b, dict)
                    and isinstance(b.get("reset_at"), datetime)
                    and b["reset_at"] <= now
                    else b
                    for b in payload.get("buckets", [])
                ]
                self.set_antigravity_status(data)
        self._render_statuses()

    def refresh(self) -> None:
        """Refresh CLI labels without loading historic Web usage from SQLite."""
        self._render_statuses()

    def set_compact(self, value: bool) -> None:
        changed = bool(value) != self.compact
        self.compact = bool(value)
        self._hover_expanded = False
        self._leave_timer.stop()
        self._apply_mode()
        self._schedule_status_layout()
        if changed:
            if self.on_compact_changed:
                self.on_compact_changed(self.compact)
            self.compact_changed.emit(self.compact)

    def _place_header_actions(self, wrap: bool) -> None:
        if wrap == self._header_actions_wrapped:
            return
        grid = self._header_grid
        grid.removeWidget(self.dashboard_button)
        grid.removeWidget(self.manage_button)
        if wrap:
            grid.addWidget(self.dashboard_button, 1, 0, 1, 2)
            grid.addWidget(self.manage_button, 1, 2, 1, 2)
        else:
            grid.addWidget(self.dashboard_button, 0, 2)
            grid.addWidget(self.manage_button, 0, 3)
        self._header_actions_wrapped = wrap

    def _apply_mode(self) -> None:
        compact = self.effective_compact
        page = self.compact_page if compact else self.expanded_page
        minimum_width = COMPACT_MIN_WIDTH if compact else EXPANDED_MIN_WIDTH
        self.stack.setCurrentWidget(page)
        page_layout = page.layout()
        if page_layout is not None:
            page_layout.activate()
        if compact:
            page.adjustSize()
        hint = page.sizeHint()
        areas = _areas()
        if not areas:
            areas = [(0, 0, minimum_width, max(1, hint.height()))]
        win = (self.x(), self.y(), self.width(), self.height())
        area = pick_screen(win, areas)
        narrow_header = not compact and area[2] < 600
        if not compact:
            self._place_header_actions(narrow_header)
        self.dashboard_button.setText("Dashboard" if narrow_header else "Abrir Dashboard")
        self.manage_button.setText("Conexões" if narrow_header else "Gerenciar conexões")
        self._narrow_header_active = narrow_header
        self._refresh_status_summary()
        if page_layout is not None:
            page_layout.activate()
        if compact:
            page.adjustSize()
        hint = page.sizeHint()
        width_limit = max(1, area[2] - 32) if area[2] > 32 else area[2]
        height_limit = max(1, area[3] - 32) if area[3] > 32 else area[3]
        if not compact:
            margins = page_layout.contentsMargins() if page_layout is not None else None
            horizontal_margins = margins.left() + margins.right() if margins else 0
            self._reflow_expanded_cards(max(1, width_limit - horizontal_margins))
            for source, scroll in self._quota_scrolls.items():
                content = self._quota_layouts[source].parentWidget()
                content.adjustSize()
                scroll.setMinimumHeight(content.sizeHint().height())
            if page_layout is not None:
                page_layout.activate()
            # Width follows the visible columns (no empty column). The full 3-source
            # layout keeps its historical default width; fewer sources use only their content.
            content_width = max(self._header_grid.sizeHint().width(), self._expanded_cards_width())
            all_sources = len(self._visible_provider_keys()) == len(self.provider_cards)
            width = min(
                max(content_width + horizontal_margins, EXPANDED_MIN_WIDTH if all_sources else 0),
                max(1, width_limit),
            )
            inner_width = max(1, width - horizontal_margins)
            cards_height = self._expanded_cards_height(inner_width)
            fixed_height = self._expanded_fixed_height(page_layout)
            height = min(fixed_height + cards_height, max(1, height_limit))
            # The cards scroll only when the work area cannot hold them.
            scroll_height = max(0, height - fixed_height)
            self._expanded_cards_scroll.setFixedHeight(scroll_height)
            layout_key = (self._expanded_columns, inner_width, cards_height, scroll_height)
            if layout_key != self._expanded_layout_key:
                self._expanded_layout_key = layout_key
                # The offset referred to the previous layout; show the cards from the top again.
                self._expanded_cards_scroll.verticalScrollBar().setValue(0)
            size = (width, height)
        else:
            width = min(max(minimum_width, hint.width()), max(1, width_limit))
            height_hint = page.heightForWidth(width) if page.hasHeightForWidth() else hint.height()
            height = min(max(hint.height(), height_hint), max(1, height_limit))
            size = (width, height)
        old_size = (self.width(), self.height())
        if old_size != size:
            if self.isVisible():
                pos = anchor_resize(win, size, pick_screen(win, areas))
                self.setFixedSize(*size)
                self.move(*clamp_to_screens(pos, size, areas))
            else:
                self.setFixedSize(*size)
        elif self.isVisible():
            self.setFixedSize(*size)
        self.layout().activate()
        self.stack.setGeometry(self.contentsRect())
        page.setGeometry(self.stack.rect())
        if page_layout is not None:
            page_layout.activate()

    @property
    def effective_compact(self) -> bool:
        return self.compact and not self._hover_expanded

    def set_opacity(self, pct) -> None:
        value = clamp_opacity(pct)
        self.setWindowOpacity(value / 100)
        if value != self.opacity:
            self.opacity = value
            self.opacity_changed.emit(value)

    def set_click_through(self, on: bool) -> None:
        on = bool(on)
        if on == self.click_through:
            return
        self.click_through = on
        if on:
            self._leave_timer.stop()
            self._hover_expanded = False
        pos, visible = self.pos(), self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, on)
        if visible:
            self.show()
            self.move(pos)
        self.click_through_changed.emit(on)

    def toggle_visible(self) -> None:
        self.hide() if self.isVisible() else self.show()

    def apply_saved_position(self, pos) -> None:
        try:
            normalized = normalize_hud_position(pos)
        except SettingsFileError:
            normalized = None
        x, y = clamp_to_screens(
            tuple(normalized) if normalized is not None else None,
            (self.width(), self.height()),
            _areas(),
        )
        self.move(x, y)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.set_compact(not self.compact)

    def enterEvent(self, event) -> None:  # noqa: N802
        if self.compact and self._drag_offset is None and not self._hover_expanded:
            self._leave_timer.stop()
            self._hover_expanded = True
            self._apply_mode()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_expanded and self._drag_offset is None:
            self._leave_timer.start(LEAVE_DELAY_MS)

    def _on_leave_timeout(self) -> None:
        if self._hover_expanded:
            self._hover_expanded = False
            self._apply_mode()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton or self._drag_offset is None:
            return
        self._drag_offset = None
        win = (self.x(), self.y(), self.width(), self.height())
        x, y = snap_to_edges(win, pick_screen(win, _areas()))
        self.move(x, y)
        if self.on_moved:
            self.on_moved(x, y)
