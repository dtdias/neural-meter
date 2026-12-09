"""Subprocess probe for HUD expanded layout (real show(), DPI scale via QT_SCALE_FACTOR).

usage: hud_layout_probe.py <scale> <sequence> <data|nodata> [capture-dir]
Sequence: comma-separated steps. "initial:<hidden,list>" sets the starting hidden set; each
other step is "hide:<source>", "show:<source>", "hover", "leave". Prints one JSON document.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
SOURCES = ("claude", "codex", "antigravity")


def main(argv: list[str]) -> int:
    scale, sequence, mode = argv[1], argv[2], argv[3]
    capture = Path(argv[4]) if len(argv) > 4 else None
    os.environ["QT_SCALE_FACTOR"] = scale
    # NM_PROBE_SRC lets a before/after capture run another src tree (e.g. an export of HEAD).
    sys.path.insert(0, os.environ.get("NM_PROBE_SRC", str(SRC)))
    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QApplication

    from neuralmeter.ui.hud import HudWindow

    app = QApplication.instance() or QApplication([])
    from neuralmeter.ui import hud as hud_module

    area_height = os.environ.get("NM_PROBE_AREA_HEIGHT")
    if area_height:
        # Force a short work area so the expanded cards must scroll (tests scroll offset handling).
        forced = (0, 0, 2048, int(area_height))
        hud_module._areas = lambda: [forced]
    now = datetime(2026, 12, 9, 12, tzinfo=UTC)
    history = {"consent": True, "daily_tokens": [120, 340, 80, 510, 260, 0, 430]}
    hud = HudWindow(clock=lambda: now)
    if mode == "data":
        hud.set_cli_status(
            {
                "status": "available",
                "auth_status": "authenticated",
                "history": history,
                "five_hour": {"percent": 1, "reset_at": now + timedelta(hours=3)},
                "seven_day": {"percent": 24, "reset_at": now + timedelta(days=5)},
            }
        )
        hud.set_codex_status(
            {
                "status": "available",
                "history": history,
                "windows": [
                    {
                        "scope": "primary",
                        "limit_name": "5h Principal",
                        "percent": 0,
                        "window_minutes": 300,
                        "reset_at": now + timedelta(hours=4),
                    },
                    {
                        "scope": "secondary",
                        "limit_name": "7d Secundaria",
                        "percent": 7,
                        "window_minutes": 10080,
                        "reset_at": now + timedelta(days=5),
                    },
                ],
            }
        )
        hud.set_antigravity_status(
            {
                "status": "available",
                "identity_known": False,
                "buckets": [
                    {
                        "bucket_id": "flash",
                        "model": "Gemini Flash",
                        "window": "weekly",
                        "window_minutes": 10080,
                        "used_percent": 18,
                        "reset_at": now + timedelta(days=7),
                    }
                ],
            }
        )
    else:
        hud.set_cli_status({"status": "unknown"})
        hud.set_codex_status({"status": "unknown", "windows": []})
        hud.set_antigravity_status({"status": "unknown", "buckets": []})

    steps = [step.strip() for step in sequence.split(",") if step.strip()]
    hidden: set[str] = set()
    if steps and steps[0].startswith("initial:"):
        raw = steps.pop(0)[len("initial:") :]
        hidden = {name for name in raw.split("|") if name}
    hud.set_displayed_sources({s: s not in hidden for s in SOURCES})
    hud.set_compact(False)
    hud.show()
    for _ in range(6):
        app.processEvents()
    if area_height:
        # Start inside the forced work area (the saved default position may be off it).
        # NM_PROBE_ANCHOR=right parks the HUD against the area's right edge instead.
        right = os.environ.get("NM_PROBE_ANCHOR") == "right"
        hud.move(2048 - hud.width() - 40 if right else 40, 40)
        for _ in range(6):
            app.processEvents()

    def visible_keys():
        return [k for k in SOURCES if hud.provider_cards[k].isVisible()]

    def measure(label: str) -> dict:
        for _ in range(6):
            app.processEvents()
        scroll = hud._expanded_cards_scroll
        view = scroll.viewport()
        vbar = scroll.verticalScrollBar()
        cards = {}
        right_edge = 0
        for key in visible_keys():
            card = hud.provider_cards[key]
            head = hud._provider_headings[key]
            top_left = card.mapTo(hud, QPoint(0, 0))
            right_edge = max(right_edge, top_left.x() + card.width())
            title_top = head.mapTo(view, QPoint(0, 0)).y()
            cards[key] = {
                "title_in_viewport": title_top >= 0 and title_top + head.height() <= view.height(),
                "title_top": title_top,
                "card_right": top_left.x() + card.width(),
            }
        if area_height:
            available = QRect(0, 0, 2048, int(area_height))
        else:
            screen = app.screenAt(hud.geometry().center()) or app.primaryScreen()
            available = screen.availableGeometry()
        margin = hud.expanded_page.layout().contentsMargins().right()
        shot = None
        if capture is not None:
            capture.mkdir(parents=True, exist_ok=True)
            shot = str(capture / f"{label.replace(':', '_').replace(',', '_')}.png")
            hud.grab().save(shot)
        return {
            "label": label,
            "frame_left": hud.x(),
            "frame_right": hud.x() + hud.width(),
            "visible": visible_keys(),
            "columns": hud._expanded_columns,
            "hud": [hud.width(), hud.height()],
            "right_gap": hud.width() - right_edge,
            "right_margin": margin,
            "cards": cards,
            "vbar_visible": vbar.isVisible(),
            "vbar_range": [vbar.minimum(), vbar.maximum(), vbar.value()],
            "viewport": [view.width(), view.height()],
            "inside_screen": available.contains(hud.frameGeometry()),
            "screenshot": shot,
        }

    results = [measure("initial")]
    for step in steps:
        if step == "hover":
            hud._hover_expanded = True
            hud._apply_mode()
        elif step == "scroll:bottom":
            bar = hud._expanded_cards_scroll.verticalScrollBar()
            bar.setValue(bar.maximum())
            for _ in range(4):
                app.processEvents()
        elif step == "leave":
            hud._hover_expanded = False
            hud._apply_mode()
        else:
            action, _, source = step.partition(":")
            hud.set_displayed_sources({source: action == "show"})
        results.append(measure(step))
    print(json.dumps({"scale": app.devicePixelRatio(), "results": results}))
    hud.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
