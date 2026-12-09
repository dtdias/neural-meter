"""Geometry of source display: hidden providers keep header actions visible and unclipped.

Scale 1.4 applies to widget font point sizes (same method as test_connections_dialog).
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QPushButton, QWidget

from neuralmeter.ui.hud import HudWindow

PROVIDERS = ("claude", "codex", "antigravity")


def _scale_fonts(root, scale: float) -> None:
    for widget in (root, *root.findChildren(QWidget)):
        font = widget.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * scale)
            widget.setFont(font)


def _global_rect(widget) -> QRect:
    return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())


def _inside(widget, container) -> bool:
    return _global_rect(container).contains(_global_rect(widget))


@pytest.mark.parametrize(
    ("size", "font_scale", "hidden"),
    [
        ((540, 530), 1.0, ("codex",)),
        ((540, 530), 1.4, ("claude", "codex")),
        ((400, 320), 1.0, ("codex",)),
        ((400, 320), 1.4, ("codex",)),
        ((400, 320), 1.4, ("claude", "codex")),
        ((400, 320), 1.4, PROVIDERS),
    ],
)
@pytest.mark.parametrize("compact", [False, True])
def test_hud_hidden_sources_keep_actions_visible_without_clipping(
    qapp, monkeypatch, size, font_scale, hidden, compact
):
    from neuralmeter.ui import hud as hud_module

    width, height = size
    monkeypatch.setattr(hud_module, "_areas", lambda: [(0, 0, width, height)])
    hud = HudWindow()
    try:
        hud.set_displayed_sources({key: key not in hidden for key in PROVIDERS})
        hud.set_compact(compact)
        _scale_fonts(hud, font_scale)
        hud.resize(width, height)
        hud.show()
        qapp.processEvents()
        if compact:
            # A pointer resting over the HUD can enter hover and expand it; geometry checks the
            # compact page itself, so clear the hover state the real cursor may have set.
            hud._hover_expanded = False
            hud._apply_mode()
            qapp.processEvents()
        assert hud.width() <= width and hud.height() <= height

        if compact:
            for key, group in hud._compact_groups.items():
                assert group.isHidden() == (key in hidden), key
            header = [hud.dashboard_compact_button, hud.manage_compact_button]
            empty_action = hud.empty_source_compact_action
        else:
            for key, card in hud.provider_cards.items():
                assert card.isHidden() == (key in hidden), key
                if key not in hidden:
                    # Expanded cards scroll; a shown card must be reachable inside the viewport.
                    hud._expanded_cards_scroll.ensureWidgetVisible(card, 2, 2)
                    qapp.processEvents()
                    assert card.isVisible(), key
                    assert _inside(card, hud._expanded_cards_scroll.viewport()), key
            header = [hud.dashboard_button, hud.manage_button]
            empty_action = hud.empty_source_action

        actions = header + ([empty_action] if len(hidden) == len(PROVIDERS) else [])
        for button in actions:
            assert button.isVisible(), (
                button.text(),
                compact,
                hud.isVisible(),
                hud.effective_compact,
                hud.stack.currentWidget() is hud.compact_page,
                button.parentWidget().isVisibleTo(hud),
            )
            # Not clipped: the widget is at least as wide as its size hint (text + padding).
            assert button.sizeHint().width() <= button.width(), (
                button.text(),
                button.sizeHint().width(),
                button.width(),
            )
            assert _inside(button, hud), button.text()
        assert all(isinstance(button, QPushButton) for button in actions)
    finally:
        hud.close()


@pytest.mark.parametrize(
    ("size", "font_scale", "hidden"),
    [
        ((540, 530), 1.0, ("codex",)),
        ((540, 530), 1.4, ("claude", "codex")),
        ((400, 320), 1.0, ("codex",)),
        ((400, 320), 1.4, ("claude", "codex")),
    ],
)
def test_connections_display_toggles_visible_without_clipping(qapp, size, font_scale, hidden):
    from neuralmeter.ui.connections_dialog import ConnectionsDialog

    dialog = ConnectionsDialog(
        {"claude": False, "codex": False, "antigravity_auto": False},
        lambda *_args: None,
        displayed={key: key not in hidden for key in PROVIDERS},
    )
    try:
        _scale_fonts(dialog, font_scale)
        dialog.resize(*size)
        dialog.show()
        dialog.activateWindow()
        qapp.processEvents()
        assert set(dialog._display_boxes) == set(PROVIDERS)
        for provider, box in dialog._display_boxes.items():
            assert box.isChecked() == (provider not in hidden), provider
            dialog._scroll.ensureWidgetVisible(box, 6, 6)
            qapp.processEvents()
            assert box.isVisible()
            assert _inside(box, dialog._scroll.viewport()), provider
            assert box.sizeHint().width() <= box.width(), provider
    finally:
        dialog.close()
