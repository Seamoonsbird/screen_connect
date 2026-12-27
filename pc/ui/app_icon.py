"""Unified ScreenConnect application icon loader (shared across Windows & Android).

Renders the extracted FluentIcon.CONNECT multi-screen vector badge from
`pc/assets/app_icon.svg` at crisp standard Windows sizes (16..256 px) so the
main window, taskbar, PhoneMirrorWindow, and system tray all share one unified
brand icon matching the Android adaptive/dynamic launcher icon.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_ICON_SVG = Path(__file__).resolve().parents[1] / "assets" / "app_icon.svg"


@lru_cache(maxsize=1)
def get_app_icon() -> QIcon:
    """Return a multi-resolution QIcon rendered from `pc/assets/app_icon.svg`."""
    icon = QIcon()
    if _ICON_SVG.exists():
        renderer = QSvgRenderer(str(_ICON_SVG))
        if renderer.isValid():
            for sz in (16, 24, 32, 48, 64, 128, 256):
                pm = QPixmap(sz, sz)
                pm.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pm)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                renderer.render(painter)
                painter.end()
                icon.addPixmap(pm)
            return icon
    # Safe fallback if asset is ever missing
    from qfluentwidgets import FluentIcon, Theme
    return QIcon(FluentIcon.CONNECT.icon(Theme.AUTO, "#1F6FEB").pixmap(64, 64))
