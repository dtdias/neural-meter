"""Central HUD visual tokens, ring gauges, sparkline and original vector icons."""

from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QByteArray, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

ICON_DIR = Path(__file__).parent / "hud_icons"
FONT_STACK = '"Segoe UI Variable Display", "Segoe UI", system-ui, sans-serif'

# One place for every HUD colour, radius and spacing. Widgets read these; they do not hardcode.
TOKENS = {
    "card_top": "#1f2733",
    "card_bottom": "#141a23",
    "card_inner": "#1a212c",
    "card_border": "rgba(255, 255, 255, 22)",
    "text": "#eef2f8",
    "text_soft": "#c9d2df",
    "muted": "#8f9bad",
    "track": "#2a3341",
    "track_border": "#44505f",
    "accent": "#8ee2bd",
    "ok": "#8ee2bd",
    "alerta": "#f2c879",
    "critico": "#f29bb4",
    "unknown": "#6b7689",
    "shadow": "rgba(0, 0, 0, 90)",
}
RADIUS_CARD = 16
RADIUS_INNER = 12
SPACING = 10
LEVEL_WARN = 70
LEVEL_CRIT = 90


def level(percent) -> str:
    """Quota level by used percent; unknown values never map to a colour of 'ok'."""
    if (
        isinstance(percent, bool)
        or not isinstance(percent, int | float)
        or not math.isfinite(percent)
    ):
        return "unknown"
    if percent >= LEVEL_CRIT:
        return "critico"
    if percent >= LEVEL_WARN:
        return "alerta"
    return "ok"


def level_color(percent) -> str:
    return TOKENS[level(percent)]


def hud_stylesheet() -> str:
    return (
        f"QLabel {{ color:{TOKENS['text_soft']}; font-family:{FONT_STACK}; font-size:9pt; }}"
        f"QPushButton {{ color:{TOKENS['text']}; background:{TOKENS['card_inner']};"
        f" border:1px solid {TOKENS['track_border']}; border-radius:9px; padding:5px 10px;"
        f" font-family:{FONT_STACK}; }}"
        "QPushButton:hover { border-color:" + TOKENS["accent"] + "; }"
        "QPushButton:disabled { color:" + TOKENS["muted"] + "; }"
    )


_ICON_CACHE: dict[tuple[str, str], str] = {}


def _icon_svg(name: str, color: str) -> bytes | None:
    if not name.isalnum():
        return None
    key = (name, color)
    if key not in _ICON_CACHE:
        path = ICON_DIR / f"{name}.svg"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        _ICON_CACHE[key] = text.replace("#ffffff", color)
    return _ICON_CACHE[key].encode("utf-8")


def icon(name: str, color: str | None = None, size: int = 18) -> QIcon:
    """Recoloured original SVG icon as QIcon; missing asset yields an empty icon."""
    data = _icon_svg(name, color or TOKENS["text_soft"])
    if data is None:
        return QIcon()
    renderer = QSvgRenderer(QByteArray(data))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return QIcon(pixmap)


class RingGauge(QWidget):
    """Circular quota gauge; value None/unknown draws only the empty track."""

    def __init__(self, diameter: int = 44, parent=None):
        super().__init__(parent)
        self._value = 0
        self._known = False
        self.setFixedSize(diameter, diameter)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def setRange(self, low: int, high: int) -> None:  # noqa: N802 - Qt-compatible no-op
        self._range = (low, high)

    def setValue(self, value) -> None:  # noqa: N802 - Qt-compatible name
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            self._value, self._known = 0, False
        else:
            self._value = max(0, min(100, int(round(value))))
            self._known = True
        self.update()

    def value(self) -> int:
        return self._value

    def known(self) -> bool:
        return self._known

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width = max(3.0, self.width() * 0.1)
        rect = QRectF(self.rect()).adjusted(width, width, -width, -width)
        painter.setPen(
            QPen(QColor(TOKENS["track"]), width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawArc(rect, 0, 360 * 16)
        if self._known and self._value > 0:
            color = QColor(level_color(self._value))
            painter.setPen(QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawArc(rect, 90 * 16, -int(self._value * 3.6 * 16))
        painter.end()


class Sparkline(QWidget):
    """Seven-day token trend; None values break the line instead of drawing zero."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._values: list[int | None] = []
        self.setMinimumHeight(26)
        self.setMaximumHeight(34)

    def setValues(self, values) -> None:  # noqa: N802
        self._values = [
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
            for value in list(values or [])[-14:]
        ]
        self.update()

    def values(self) -> list[int | None]:
        return list(self._values)

    def paintEvent(self, _event) -> None:  # noqa: N802
        known = [value for value in self._values if value is not None]
        if len(self._values) < 2 or not known:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        top = max(1, max(known))
        step = self.width() / max(1, len(self._values) - 1)
        points = []
        segments: list[list[QPointF]] = [[]]
        for index, value in enumerate(self._values):
            if value is None:
                if segments[-1]:
                    segments.append([])
                continue
            point = QPointF(index * step, self.height() - 3 - (value / top) * (self.height() - 6))
            segments[-1].append(point)
            points.append(point)
        gradient = QLinearGradient(0, 0, 0, self.height())
        accent = QColor(TOKENS["accent"])
        gradient.setColorAt(0, QColor(accent.red(), accent.green(), accent.blue(), 90))
        gradient.setColorAt(1, QColor(accent.red(), accent.green(), accent.blue(), 0))
        for segment in segments:
            if len(segment) < 2:
                continue
            area = QPainterPath(QPointF(segment[0].x(), self.height()))
            for point in segment:
                area.lineTo(point)
            area.lineTo(QPointF(segment[-1].x(), self.height()))
            painter.fillPath(area, gradient)
            line = QPainterPath(segment[0])
            for point in segment[1:]:
                line.lineTo(point)
            painter.setPen(QPen(accent, 1.6))
            painter.drawPath(line)
        painter.end()


def has_history_trend(values) -> bool:
    """A trend needs at least two known daily points; one point is not a trend."""
    if not isinstance(values, list):
        return False
    known = [value for value in values if isinstance(value, int) and not isinstance(value, bool)]
    return len(known) >= 2
