"""Top-center Unified Windows IME Bar for Share Mode (auto-focus & auto-restore).

Design:
  1. Single unified input box anchored at the TOP-CENTER of the PC primary monitor:
     displays the live Android EditText content inline AND hosts Windows Pinyin IME
     composition directly inside the same box (Windows TSF renders candidate pre-edit
     text with a dashed underline right inside the QLineEdit!).
  2. Automatically takes focus when Android opens/focuses an input box so the user
     can type immediately with Windows 3rd-party Pinyin IME (Sogou / WeChat /
     Microsoft Pinyin / Rime) — remembering the previous Windows foreground window
     and restoring it (`SetForegroundWindow`) as soon as Android input finishes or
     the user presses Esc!
  3. Pre-edit candidate text is NEVER transmitted to Android; ONLY committed text
     (`QInputMethodEvent.commitString()`) and direct edits are forwarded.
"""
from __future__ import annotations

import ctypes
import logging
from typing import Callable

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QInputMethodEvent, QKeyEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

log = logging.getLogger("screenconnect.ui.ime_proxy")

_user32 = ctypes.windll.user32


class _UnifiedImeLineEdit(QLineEdit):
    """Single QLineEdit showing live Android text + inline dashed-underline IME composition."""

    committed = Signal(str)
    special_key = Signal(str)
    clicked_to_focus = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._composing = False

    @property
    def is_composing(self) -> bool:
        return self._composing

    def mousePressEvent(self, ev) -> None:
        self.clicked_to_focus.emit()
        super().mousePressEvent(ev)

    def inputMethodEvent(self, ev: QInputMethodEvent) -> None:
        preedit = ev.preeditString() or ""
        commit = ev.commitString() or ""
        self._composing = bool(preedit)
        # Let QLineEdit render pre-edit inline with native dashed underline & commit cleanly
        super().inputMethodEvent(ev)
        # Forward ONLY final committed text (never candidate pre-edit strings!)
        if commit:
            self.committed.emit(commit)

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        # While IME candidate box is open, let the IME own every key (Space/Enter/Backspace/1-9)
        if self._composing:
            super().keyPressEvent(ev)
            return

        key = ev.key()
        if key == Qt.Key.Key_Backspace:
            super().keyPressEvent(ev)
            self.special_key.emit("Backspace")
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.special_key.emit("Enter")
            return
        if key == Qt.Key.Key_Escape:
            self.special_key.emit("Escape")
            return
        if key in (
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Tab,
        ):
            name = {
                Qt.Key.Key_Left: "ArrowLeft",
                Qt.Key.Key_Right: "ArrowRight",
                Qt.Key.Key_Up: "ArrowUp",
                Qt.Key.Key_Down: "ArrowDown",
                Qt.Key.Key_Tab: "Tab",
            }[key]
            super().keyPressEvent(ev)
            self.special_key.emit(name)
            return

        # Direct ASCII / symbol input when no IME composition is active
        txt = ev.text()
        mods = ev.modifiers()
        if (
            txt
            and txt.isprintable()
            and not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier))
        ):
            super().keyPressEvent(ev)
            self.committed.emit(txt)
            return

        super().keyPressEvent(ev)


class WindowsImeProxyWindow(QWidget):
    """Top-center single-box Windows IME bar (auto-focus on Android input, auto-restore on finish)."""

    def __init__(
        self,
        on_commit_text: Callable[[str], None],
        on_special_key: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_commit = on_commit_text
        self._on_special = on_special_key
        self._prev_hwnd: int = 0
        self._android_text: str = ""

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setFixedWidth(540)
        self.setStyleSheet(
            "QWidget#ImeRoot { background: #1f1f1f; border: 1px solid #0078d4; border-radius: 10px; }"
            "QLabel#TitleLbl { color: #8ab4f8; font-size: 11px; font-weight: 600; border: none; }"
            "QLineEdit { background: #2b2b2b; color: #ffffff; border: 1px solid #444; "
            "border-radius: 6px; padding: 6px 10px; font-size: 14px; }"
            "QLineEdit:focus { border: 1px solid #4cc2ff; }"
            "QPushButton { background: transparent; color: #aaa; border: none; font-size: 12px; padding: 2px 6px; }"
            "QPushButton:hover { color: #fff; background: #333; border-radius: 4px; }"
        )
        self.setObjectName("ImeRoot")

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 8, 12, 10)
        root.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        title = QLabel("安卓设备输入同步 · Win 输入法（输入结束自动归还焦点）", self)
        title.setObjectName("TitleLbl")
        top_row.addWidget(title, 1)

        close_btn = QPushButton("收起 (Esc)", self)
        close_btn.clicked.connect(self.release_focus_and_hide)
        top_row.addWidget(close_btn)
        root.addLayout(top_row)

        self._edit = _UnifiedImeLineEdit(self)
        self._edit.setPlaceholderText("直接在此输入（实时同步安卓设备输入框，选词后自动上屏）…")
        self._edit.clicked_to_focus.connect(self._activate_for_typing)
        self._edit.committed.connect(self._handle_committed)
        self._edit.special_key.connect(self._handle_special)
        root.addWidget(self._edit)

    def update_android_text(self, text: str) -> None:
        """Mirror the focused Android EditText's live content directly inside the unified box."""
        self._android_text = text or ""
        # Never overwrite the line edit mid-pinyin composition (would cancel Windows IME candidates!)
        if self._edit.is_composing:
            return
        shown = self._android_text.replace("\n", " ")
        if self._edit.text() != shown:
            self._edit.blockSignals(True)
            self._edit.setText(shown)
            self._edit.setCursorPosition(len(shown))
            self._edit.blockSignals(False)

    def show_on_primary_monitor(self, activate: bool = True) -> None:
        """Show at top-center of primary monitor, auto-focusing for immediate typing."""
        my_hwnd = int(self.winId())
        if not self.isVisible():
            cur = int(_user32.GetForegroundWindow() or 0)
            if cur and cur != my_hwnd:
                self._prev_hwnd = cur
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.adjustSize()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + 18
            self.move(x, y)
        if not self.isVisible():
            self.show()
        if activate:
            self._activate_for_typing()

    def _activate_for_typing(self) -> None:
        """Remember previous Windows foreground app (if not already saved) and focus unified box."""
        cur = int(_user32.GetForegroundWindow() or 0)
        my_hwnd = int(self.winId())
        if cur and cur != my_hwnd:
            self._prev_hwnd = cur
        self.raise_()
        self.activateWindow()
        self._edit.setFocus()
        self._edit.setCursorPosition(len(self._edit.text()))

    def release_focus_and_hide(self) -> None:
        """Hide bar and immediately restore focus back to the previous Windows foreground app."""
        prev = self._prev_hwnd
        self._prev_hwnd = 0
        was_visible = self.isVisible()
        self.hide_proxy()
        if was_visible and prev:
            try:
                _user32.SetForegroundWindow(prev)
            except Exception:
                pass

    def hide_proxy(self) -> None:
        self._edit.blockSignals(True)
        self._edit.clear()
        self._edit.blockSignals(False)
        self.hide()

    def _handle_committed(self, text: str) -> None:
        if text:
            self._on_commit(text)

    def _handle_special(self, name: str) -> None:
        if name == "Escape":
            self.release_focus_and_hide()
            return
        self._on_special(name)
