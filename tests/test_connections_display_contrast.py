"""Contrast of the Conexões "Exibir no painel" toggle, measured on rendered pixels.

Text must reach WCAG 4.5:1 against the card background; the indicator (non-text UI) 3:1.
Checked and unchecked states are both checked; the focus ring must be visible.
"""

from __future__ import annotations

from collections import Counter

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPalette

from neuralmeter.ui.connections_dialog import ConnectionsDialog

WHITE = "#ffffff"


def _channel(value: int) -> float:
    s = value / 255
    return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4


def _luminance(color: QColor) -> float:
    return (
        0.2126 * _channel(color.red())
        + 0.7152 * _channel(color.green())
        + 0.0722 * _channel(color.blue())
    )


def _contrast(a: QColor, b: QColor) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _pixels(image, rect: QRect) -> list[QColor]:
    xs = range(max(0, rect.left()), min(image.width(), rect.right() + 1))
    ys = range(max(0, rect.top()), min(image.height(), rect.bottom() + 1))
    return [QColor(image.pixel(x, y)) for y in ys for x in xs]


def _dialog(qapp, displayed_claude: bool):
    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda *_args: None,
        displayed={"claude": displayed_claude, "codex": True, "antigravity": True},
    )
    dialog.resize(540, 530)
    dialog.show()
    dialog.activateWindow()
    qapp.processEvents()
    return dialog


def _render(dialog, box):
    card = box.parentWidget()
    assert card.objectName() == "connectionCard"
    dialog._scroll.ensureWidgetVisible(box, 6, 6)
    dialog._scroll.viewport().update()
    dialog.update()
    image = card.grab().toImage()
    return image, box.geometry()


@pytest.mark.parametrize("checked", [True, False])
def test_display_toggle_text_and_indicator_contrast(qapp, checked):
    dialog = _dialog(qapp, checked)
    try:
        box = dialog._display_boxes["claude"]
        box.setChecked(checked)
        qapp.processEvents()
        assert box.isChecked() is checked
        image, rect = _render(dialog, box)

        # Card background = dominant colour inside the toggle rect (transparent checkbox).
        counts = Counter(color.name() for color in _pixels(image, rect))
        background = QColor(counts.most_common(1)[0][0])

        # Palette sanity: the widget's foreground role is not the card background.
        assert box.palette().color(QPalette.ColorRole.WindowText) != background

        text_rect = QRect(rect.left() + 24, rect.top(), rect.width() - 24, rect.height())
        text_ratio = max(_contrast(c, background) for c in _pixels(image, text_rect))
        assert text_ratio >= 4.5, (checked, text_ratio)

        indicator_rect = QRect(rect.left(), rect.top(), 16, rect.height())
        indicator_ratio = max(_contrast(c, background) for c in _pixels(image, indicator_rect))
        assert indicator_ratio >= 3.0, (checked, indicator_ratio)
    finally:
        dialog.close()


def test_display_toggle_focus_ring_is_visible(qapp):
    dialog = _dialog(qapp, False)
    try:
        box = dialog._display_boxes["claude"]
        box.clearFocus()
        qapp.processEvents()
        image, rect = _render(dialog, box)
        indicator_rect = QRect(rect.left(), rect.top(), 16, rect.height())
        unfocused = {c.name() for c in _pixels(image, indicator_rect)}

        box.setFocus(Qt.FocusReason.OtherFocusReason)
        qapp.processEvents()
        assert box.hasFocus()
        image, rect = _render(dialog, box)
        indicator_rect = QRect(rect.left(), rect.top(), 16, rect.height())
        focused = {c.name() for c in _pixels(image, indicator_rect)}

        assert WHITE in focused, "focus ring (white border) not rendered"
        assert WHITE not in unfocused
    finally:
        dialog.close()
