"""Frameless Android Mirror & App Continuity Window (`PhoneMirrorWindow`).

Features:
  - Sleek frameless window with native drag-to-move title bar, double-click
    maximize/restore, and 8-edge/corner system resize handles.
  - Top toolbar layout (left -> right):
      [App / Device Name  W×H@Hz]  <stretch>  [↗ 新窗口打开 (scrcpy main only)] | [📌] [─] [□] [⛶] [✕]
    (Last 5 window buttons are icon-only with tooltips; Pin toggles via Win32
    SetWindowPos HWND_TOPMOST without ever hiding/closing the window!)
  - Bottom Android navigation bar (icon-only):
      - Main mirror window: Back (◁) / Home (○) / Recents (▢)
      - Child App Continuity window: Back (◁) only (Home & Recents hidden)
  - Supports BOTH `scrcpy` (ADB) AND Android Native Cast (MediaProjection),
    with full mouse wheel, touch, keyboard, and in-frame lockscreen hint overlay.
"""
from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from streaming.scrcpy_host import (
    ACTION_DOWN,
    ACTION_MOVE,
    ACTION_UP,
    AKEYCODE_BACK,
    AKEYCODE_DEL,
    AKEYCODE_ENTER,
    AKEYCODE_HOME,
    ScrcpyHost,
    video_frame_to_rgb24,
)

log = logging.getLogger("screenconnect.ui.phone_mirror")

_user32 = ctypes.windll.user32
_HWND_TOPMOST = ctypes.c_void_p(-1)
_HWND_NOTOPMOST = ctypes.c_void_p(-2)
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040

_RESIZE_MARGIN = 6

# Qt key -> Android KeyEvent keycode for common non-printable keys
_QT_TO_AKEYCODE: dict[int, int] = {
    Qt.Key.Key_Return: AKEYCODE_ENTER,
    Qt.Key.Key_Enter: AKEYCODE_ENTER,
    Qt.Key.Key_Backspace: AKEYCODE_DEL,
    Qt.Key.Key_Escape: AKEYCODE_BACK,
    Qt.Key.Key_Home: AKEYCODE_HOME,
    Qt.Key.Key_Tab: 61,
    Qt.Key.Key_Space: 62,
    Qt.Key.Key_Delete: 112,
    Qt.Key.Key_Up: 19,
    Qt.Key.Key_Down: 20,
    Qt.Key.Key_Left: 21,
    Qt.Key.Key_Right: 22,
}

_QT_TO_SPECIAL_NAME: dict[int, str] = {
    Qt.Key.Key_Return: "Enter",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Escape: "Escape",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Space: "Space",
    Qt.Key.Key_Up: "ArrowUp",
    Qt.Key.Key_Down: "ArrowDown",
    Qt.Key.Key_Left: "ArrowLeft",
    Qt.Key.Key_Right: "ArrowRight",
}


class _AndroidCastDecoder:
    """Background PyAV H.264 Annex-B decoder for Android MediaProjection cast."""

    def __init__(
        self,
        on_frame: Callable[[np.ndarray, int, int], None],
        on_meta: Callable[[str, int, int], None],
    ) -> None:
        self._on_frame = on_frame
        self._on_meta = on_meta
        self._queue: queue.Queue[tuple[int, int, int, bytes] | None] = queue.Queue(maxsize=12)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="android-cast-dec")
        self._thread.start()

    def feed(self, flags: int, w: int, h: int, payload: bytes) -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait((flags, w, h, payload))
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait((flags, w, h, payload))
            except queue.Full:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        import av

        codec = av.CodecContext.create("h264", "r")
        codec.thread_type = "SLICE"
        last_dims = (0, 0)

        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            _flags, w, h, payload = item
            try:
                pkt = av.Packet(payload)
                for frame in codec.decode(pkt):
                    rgb = video_frame_to_rgb24(frame)
                    fh, fw = rgb.shape[:2]
                    if (fw, fh) != last_dims:
                        last_dims = (fw, fh)
                        self._on_meta("原生投屏", fw, fh)
                    self._on_frame(rgb, fw, fh)
            except Exception as exc:
                log.debug("android_cast decode packet skipped: %s", exc)


class _PhoneCanvas(QWidget):
    """Aspect-ratio-preserving Android video surface with touch/mouse/wheel/key forwarding."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._image: QImage | None = None
        self._draw_rect = QRect()
        self.pad_cursor: tuple[float, float] | None = None
        self._pressed = False
        self._press_norm: tuple[float, float] | None = None
        self._scrcpy: ScrcpyHost | None = None
        self._ws_sender: Callable[[dict], None] | None = None
        self._on_input: Callable[[str], None] | None = None
        self._placeholder = "正在连接安卓设备画面…"
        self._lock_overlay_text: str = ""
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setStyleSheet("background-color: #111111;")

    def set_scrcpy(self, host: ScrcpyHost | None) -> None:
        self._scrcpy = host

    def set_ws_sender(self, sender: Callable[[dict], None] | None) -> None:
        self._ws_sender = sender

    def set_input_callback(self, cb: Callable[[str], None] | None) -> None:
        self._on_input = cb

    def set_placeholder(self, text: str) -> None:
        self._placeholder = text
        self.update()

    def set_lock_overlay(self, text: str) -> None:
        if text != self._lock_overlay_text:
            self._lock_overlay_text = text
            self.update()

    def update_image(self, image: QImage) -> None:
        self._image = image
        self.update()

    def clear_image(self, placeholder: str = "正在连接安卓设备画面…") -> None:
        self._image = None
        self._placeholder = placeholder
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.GlobalColor.black)
        img = self._image
        if img is None or img.isNull():
            p.setPen(Qt.GlobalColor.gray)
            p.drawText(
                self.rect().adjusted(24, 24, -24, -24),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._placeholder,
            )
            return
        avail = self.rect()
        iw, ih = img.width(), img.height()
        scale = min(avail.width() / max(1, iw), avail.height() / max(1, ih))
        dw, dh = int(iw * scale), int(ih * scale)
        dx = (avail.width() - dw) // 2
        dy = (avail.height() - dh) // 2
        self._draw_rect = QRect(dx, dy, dw, dh)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawImage(self._draw_rect, img)
        if self.pad_cursor is not None:
            x, y = self.pad_cursor
            point = QPoint(dx + round(x * dw), dy + round(y * dh))
            p.setPen(Qt.GlobalColor.black)
            p.drawEllipse(point, 7, 7)
            p.setPen(Qt.GlobalColor.white)
            p.drawEllipse(point, 6, 6)
        if self._lock_overlay_text:
            p.fillRect(self.rect(), QColor(0, 0, 0, 175))
            font = QFont(p.font())
            font.setPointSize(11)
            font.setBold(True)
            p.setFont(font)
            p.setPen(QColor(240, 240, 240))
            p.drawText(
                self.rect().adjusted(24, 24, -24, -24),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._lock_overlay_text,
            )

    def _to_norm(self, pos) -> tuple[float, float] | None:
        r = self._draw_rect
        if r.width() <= 0 or r.height() <= 0:
            return None
        nx = (pos.x() - r.x()) / r.width()
        ny = (pos.y() - r.y()) / r.height()
        if nx < 0.0 or nx > 1.0 or ny < 0.0 or ny > 1.0:
            return None
        return nx, ny

    def mousePressEvent(self, ev: QMouseEvent) -> None:
        self.setFocus()
        if ev.button() == Qt.MouseButton.RightButton:
            if self._scrcpy is not None:
                self._scrcpy.send_nav_back()
            elif self._ws_sender is not None:
                self._ws_sender({"t": "vnav", "action": "back"})
            return
        norm = self._to_norm(ev.position())
        if norm is None:
            return
        self._pressed = True
        self._press_norm = norm
        if self._on_input:
            self._on_input("mouse")
        if self._scrcpy is not None:
            self._scrcpy.send_touch(ACTION_DOWN, norm[0], norm[1], buttons=1)

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        if not self._pressed:
            return
        norm = self._to_norm(ev.position())
        if norm is not None and self._scrcpy is not None:
            if self._on_input:
                self._on_input("mouse")
            self._scrcpy.send_touch(ACTION_MOVE, norm[0], norm[1], buttons=1)

    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        if not self._pressed:
            return
        self._pressed = False
        norm = self._to_norm(ev.position())
        start = self._press_norm
        self._press_norm = None
        if norm is None:
            return
        if self._scrcpy is not None:
            self._scrcpy.send_touch(ACTION_UP, norm[0], norm[1], buttons=1)
        elif self._ws_sender is not None:
            if start is not None and (abs(norm[0] - start[0]) > 0.015 or abs(norm[1] - start[1]) > 0.015):
                self._ws_sender({
                    "t": "vdrag",
                    "x0": start[0], "y0": start[1],
                    "x1": norm[0], "y1": norm[1],
                })
            else:
                self._ws_sender({"t": "vclick", "x": norm[0], "y": norm[1], "down": True})

    def wheelEvent(self, ev: QWheelEvent) -> None:
        norm = self._to_norm(ev.position())
        if norm is None:
            return
        dy = ev.angleDelta().y() / 120.0
        dx = ev.angleDelta().x() / 120.0
        if dx == 0.0 and dy == 0.0:
            return
        ev.accept()
        if self._on_input:
            self._on_input("mouse")
        if self._scrcpy is not None:
            self._scrcpy.send_scroll(norm[0], norm[1], dx, dy)
        elif self._ws_sender is not None:
            self._ws_sender({"t": "vwheel", "x": norm[0], "y": norm[1], "dx": dx, "dy": dy})

    def keyPressEvent(self, ev: QKeyEvent) -> None:
        win = self.window()
        if ev.key() == Qt.Key.Key_Escape and isinstance(win, PhoneMirrorWindow) and win.isFullScreen():
            win._toggle_fullscreen()
            return
        if self._on_input:
            self._on_input("keyboard")
        if self._scrcpy is not None:
            ak = _QT_TO_AKEYCODE.get(ev.key())
            if ak is not None:
                self._scrcpy.send_keycode(ak)
                return
            txt = ev.text()
            if txt and txt.isprintable():
                self._scrcpy.send_text(txt)
        elif self._ws_sender is not None:
            name = _QT_TO_SPECIAL_NAME.get(ev.key())
            if name is not None:
                self._ws_sender({"t": "vkey", "name": name})
                return
            txt = ev.text()
            if txt and txt.isprintable():
                self._ws_sender({"t": "vkey", "text": txt})


class _DragTitleBar(QWidget):
    """Frameless top title bar supporting drag-to-move and double-click maximize."""

    double_clicked = Signal()

    def __init__(self, host_window: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host_window
        self._fallback_drag_offset: QPoint | None = None

    def mousePressEvent(self, ev: QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            wh = self._host.windowHandle()
            if wh is not None and not self._host.isFullScreen():
                if wh.startSystemMove():
                    ev.accept()
                    return
            self._fallback_drag_offset = ev.globalPosition().toPoint() - self._host.frameGeometry().topLeft()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        if self._fallback_drag_offset is not None and (ev.buttons() & Qt.MouseButton.LeftButton):
            self._host.move(ev.globalPosition().toPoint() - self._fallback_drag_offset)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        self._fallback_drag_offset = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev: QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)


class PhoneMirrorWindow(QWidget):
    """Frameless always-on-top Android mirror & app continuity window."""

    _frame_ready = Signal(QImage)
    _meta_ready = Signal(str, int, int)
    _error_ready = Signal(str)
    closed_by_user = Signal()
    child_closed = Signal(object)          # emitted by child continuity windows
    open_in_new_window = Signal()          # main mirror top bar "↗ 新窗口打开" button
    source_switch_requested = Signal(str)  # "scrcpy" | "android_cast"
    input_activity = Signal(str)           # "mouse" | "keyboard"
    pad_size_changed = Signal(int, int)
    pad_failed = Signal(str)

    def __init__(
        self,
        always_on_top: bool = True,
        *,
        is_child: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._is_child = is_child
        self.app_package: str = ""
        self._display_label: str = "应用流转" if is_child else "安卓设备镜像"
        self._target_fps: int = 60
        self._scrcpy: ScrcpyHost | None = None
        self._cast_decoder: _AndroidCastDecoder | None = None
        self._ws_sender: Callable[[dict], None] | None = None
        self._active_source: str = ""
        self._always_on_top = always_on_top
        self._last_video_size: tuple[int, int] = (0, 0)
        self._top_bar_h = 36
        self._nav_bar_h = 40
        self._follow_window_aspect = False
        self._target_short_edge = 1080
        self._autofit_in_progress = False
        self._suppress_autofit_until = 0.0
        self._last_requested_vd_size: tuple[int, int] = (0, 0)
        self._normal_geo: QRect | None = None

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(260)
        self._resize_timer.timeout.connect(self._apply_window_aspect_to_vd)

        flags = Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
        if always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        from .app_icon import get_app_icon
        self.setWindowTitle("ScreenConnect · 应用流转" if is_child else "ScreenConnect · 安卓设备镜像")
        self.setWindowIcon(get_app_icon())
        self.setMinimumSize(240, 260)
        self.resize(360, 760)
        self.setMouseTracking(True)
        self.setObjectName("MirrorRoot")
        self.setStyleSheet(
            "QWidget#MirrorRoot { background-color: #111111; border: 1px solid #323232; }"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)

        # ---- frameless top toolbar:
        # Left: App/Device name + W×H@Hz
        # Right: [↗ 新窗口打开 (scrcpy main only)] | [📌] [─] [□] [⛶] [✕] (5 icon-only buttons) ----
        self._top_bar = _DragTitleBar(self, self)
        self._top_bar.setFixedHeight(self._top_bar_h)
        self._top_bar.setStyleSheet("background-color: #1b1b1b; color: #f0f0f0;")
        self._top_bar.double_clicked.connect(self._toggle_maximize)
        tl = QHBoxLayout(self._top_bar)
        tl.setContentsMargins(10, 0, 4, 0)
        tl.setSpacing(4)

        self._title_lbl = QLabel(
            "应用流转 · 连接中…" if is_child else "安卓设备镜像 · 等待连接",
            self._top_bar,
        )
        self._title_lbl.setStyleSheet("font-weight: 600; font-size: 12px; color: #eaeaea; background: transparent;")
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        tl.addWidget(self._title_lbl, 1)

        self._new_win_btn = QPushButton("↗ 新窗口打开", self._top_bar)
        self._new_win_btn.setToolTip("将安卓设备当前前台应用放到独立虚拟屏新窗口（最多同时运行 3 个窗口，含主投屏）")
        self._new_win_btn.setFixedHeight(24)
        self._new_win_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._new_win_btn.setStyleSheet(
            "QPushButton { background: #26598a; color: #fff; border: none; border-radius: 4px; padding: 0 8px; font-size: 11px; }"
            "QPushButton:hover { background: #316ea8; }"
            "QPushButton:disabled { background: #333; color: #777; }"
        )
        self._new_win_btn.clicked.connect(self.open_in_new_window.emit)
        self._new_win_btn.setVisible(False)
        tl.addWidget(self._new_win_btn)

        self._split_line = QFrame(self._top_bar)
        self._split_line.setFrameShape(QFrame.Shape.VLine)
        self._split_line.setFixedSize(1, 16)
        self._split_line.setStyleSheet("background-color: #3c3c3c; border: none; margin: 0 3px;")
        self._split_line.setVisible(False)
        tl.addWidget(self._split_line)

        icon_btn_css = (
            "QPushButton { background: transparent; color: #dcdcdc; border: none; "
            "border-radius: 4px; font-size: 13px; padding: 0; }"
            "QPushButton:hover { background: #303030; color: #ffffff; }"
            "QPushButton:pressed { background: #3e3e3e; }"
            "QPushButton:checked { background: #0078d4; color: #ffffff; }"
        )
        close_btn_css = (
            "QPushButton { background: transparent; color: #dcdcdc; border: none; "
            "border-radius: 4px; font-size: 13px; padding: 0; }"
            "QPushButton:hover { background: #c42b1c; color: #ffffff; }"
            "QPushButton:pressed { background: #a82014; }"
        )

        # 5 icon-only window control buttons in exact requested order:
        # 置顶 | 最小化 | 最大化 | 全屏 | 关闭
        self._pin_btn = QPushButton("📌", self._top_bar)
        self._pin_btn.setCheckable(True)
        self._pin_btn.setChecked(always_on_top)
        self._pin_btn.setToolTip("取消置顶" if always_on_top else "窗口置顶")
        self._pin_btn.toggled.connect(self._on_pin_toggled)

        self._min_btn = QPushButton("─", self._top_bar)
        self._min_btn.setToolTip("最小化")
        self._min_btn.clicked.connect(self.showMinimized)

        self._max_btn = QPushButton("□", self._top_bar)
        self._max_btn.setToolTip("最大化")
        self._max_btn.clicked.connect(self._toggle_maximize)

        self._fs_btn = QPushButton("⛶", self._top_bar)
        self._fs_btn.setToolTip("全屏 (Esc 退出)")
        self._fs_btn.clicked.connect(self._toggle_fullscreen)

        self._close_btn = QPushButton("✕", self._top_bar)
        self._close_btn.setToolTip("关闭")
        self._close_btn.clicked.connect(self.close)

        for btn in (self._pin_btn, self._min_btn, self._max_btn, self._fs_btn, self._close_btn):
            btn.setFixedSize(28, 26)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setStyleSheet(close_btn_css if btn is self._close_btn else icon_btn_css)
            tl.addWidget(btn)

        root.addWidget(self._top_bar)

        # ---- center video canvas ----
        self._canvas = _PhoneCanvas(self)
        self._canvas.set_input_callback(self.input_activity.emit)
        root.addWidget(self._canvas, 1)

        # ---- bottom Android navigation bar (icon-only; child continuity keeps Back ONLY!) ----
        self._nav_bar = QWidget(self)
        self._nav_bar.setFixedHeight(self._nav_bar_h)
        self._nav_bar.setStyleSheet("background-color: #181818; border-top: 1px solid #2c2c2c;")
        nl = QHBoxLayout(self._nav_bar)
        nl.setContentsMargins(20, 2, 20, 2)
        nl.setSpacing(28)

        nav_btn_style = (
            "QPushButton { background: transparent; color: #e8e8e8; "
            "font-size: 18px; font-weight: 600; border: none; border-radius: 8px; padding: 2px 18px; }"
            "QPushButton:hover { background: #2c2c2c; }"
            "QPushButton:pressed { background: #404040; }"
        )
        self._btn_back = QPushButton("◁", self._nav_bar)
        self._btn_back.setToolTip("返回")
        self._btn_home = QPushButton("○", self._nav_bar)
        self._btn_home.setToolTip("主页")
        self._btn_recents = QPushButton("▢", self._nav_bar)
        self._btn_recents.setToolTip("多任务")
        for btn in (self._btn_back, self._btn_home, self._btn_recents):
            btn.setStyleSheet(nav_btn_style)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._btn_back.clicked.connect(lambda: self._send_nav("back"))
        self._btn_home.clicked.connect(lambda: self._send_nav("home"))
        self._btn_recents.clicked.connect(lambda: self._send_nav("recents"))

        # In App Continuity child windows, hide Home & Recents — keep ONLY Back!
        if is_child:
            self._btn_home.setVisible(False)
            self._btn_recents.setVisible(False)

        nl.addStretch(1)
        nl.addWidget(self._btn_back)
        if not is_child:
            nl.addWidget(self._btn_home)
            nl.addWidget(self._btn_recents)
        nl.addStretch(1)
        root.addWidget(self._nav_bar)

        # Install event filter on canvas & nav_bar so 6px border hover/resize works smoothly
        self._canvas.installEventFilter(self)
        self._nav_bar.installEventFilter(self)

        # Thread-safe signal wiring
        self._frame_ready.connect(self._canvas.update_image)
        self._meta_ready.connect(self._on_meta_ui)
        self._error_ready.connect(self._on_error_ui)

    @property
    def active_source(self) -> str:
        return self._active_source

    # ---- frameless edge/corner resize support -------------------------------
    def _edges_at(self, pos: QPoint) -> Qt.Edge:
        if self.isMaximized() or self.isFullScreen():
            return Qt.Edge(0)
        m = _RESIZE_MARGIN
        edges = Qt.Edge(0)
        if pos.x() <= m:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= self.width() - m:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= m:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= self.height() - m:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _update_resize_cursor(self, edges: Qt.Edge) -> None:
        if edges in (
            Qt.Edge.LeftEdge | Qt.Edge.TopEdge,
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
        ):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in (
            Qt.Edge.RightEdge | Qt.Edge.TopEdge,
            Qt.Edge.LeftEdge | Qt.Edge.BottomEdge,
        ):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.MouseMove:
            pt = self.mapFromGlobal(event.globalPosition().toPoint())
            self._update_resize_cursor(self._edges_at(pt))
        elif event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            pt = self.mapFromGlobal(event.globalPosition().toPoint())
            edges = self._edges_at(pt)
            if edges != Qt.Edge(0):
                wh = self.windowHandle()
                if wh is not None and wh.startSystemResize(edges):
                    return True
        return super().eventFilter(watched, event)

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        self._update_resize_cursor(self._edges_at(ev.position().toPoint()))
        super().mouseMoveEvent(ev)

    def mousePressEvent(self, ev: QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            edges = self._edges_at(ev.position().toPoint())
            if edges != Qt.Edge(0):
                wh = self.windowHandle()
                if wh is not None and wh.startSystemResize(edges):
                    ev.accept()
                    return
        super().mousePressEvent(ev)

    # ---- window controls (Pin / Minimize / Maximize / Fullscreen) -----------
    def _toggle_maximize(self) -> None:
        if self.isFullScreen():
            self._toggle_fullscreen()
            return
        if self.isMaximized():
            self.showNormal()
            self._max_btn.setText("□")
            self._max_btn.setToolTip("最大化")
        else:
            self._normal_geo = self.geometry()
            self.showMaximized()
            self._max_btn.setText("❐")
            self._max_btn.setToolTip("还原")

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            if self._normal_geo is not None:
                self.setGeometry(self._normal_geo)
            self._fs_btn.setToolTip("全屏 (Esc 退出)")
            self._apply_topmost_win32(self._always_on_top)
        else:
            if not self.isMaximized():
                self._normal_geo = self.geometry()
            self.showFullScreen()
            self._fs_btn.setToolTip("退出全屏 (Esc)")

    def _on_pin_toggled(self, checked: bool) -> None:
        self._always_on_top = checked
        self._pin_btn.blockSignals(True)
        self._pin_btn.setChecked(checked)
        self._pin_btn.blockSignals(False)
        self._pin_btn.setToolTip("取消置顶" if checked else "窗口置顶")
        self._apply_topmost_win32(checked)

    def _apply_topmost_win32(self, on_top: bool) -> None:
        """Toggle Always-On-Top via Win32 SetWindowPos (NEVER hides/closes the window!)."""
        hwnd = int(self.winId() or 0)
        if hwnd:
            try:
                insert_after = _HWND_TOPMOST if on_top else _HWND_NOTOPMOST
                _user32.SetWindowPos(
                    ctypes.c_void_p(hwnd),
                    insert_after,
                    0, 0, 0, 0,
                    _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
                )
                return
            except Exception as exc:
                log.debug("SetWindowPos topmost failed: %s", exc)
        # Safe Qt fallback remembering visibility BEFORE setWindowFlags
        was_visible = self.isVisible()
        flags = self.windowFlags()
        if on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        if was_visible:
            self.show()

    # ---- navigation & stream lifecycle --------------------------------------
    def _send_nav(self, action: str) -> None:
        if self._scrcpy is not None:
            if action == "back":
                self._scrcpy.send_nav_back()
            elif action == "home":
                self._scrcpy.send_nav_home()
            elif action == "recents":
                self._scrcpy.send_nav_recents()
        elif self._ws_sender is not None:
            self._ws_sender({"t": "vnav", "action": action})

    def _update_source_buttons(self) -> None:
        show_system_nav = not self._is_child and self._active_source != "app_cast"
        self._btn_home.setVisible(show_system_nav)
        self._btn_recents.setVisible(show_system_nav)
        show_new_win = (not self._is_child) and self._active_source == "scrcpy"
        self._new_win_btn.setVisible(show_new_win)
        self._split_line.setVisible(show_new_win)

    def _refresh_title_text(self) -> None:
        w, h = self._last_video_size
        if w > 0 and h > 0:
            self._title_lbl.setText(f"{self._display_label}  {w}×{h}@{self._target_fps}Hz")
        else:
            self._title_lbl.setText(f"{self._display_label} · 连接中…")

    def set_new_window_busy(self, busy: bool) -> None:
        self._new_win_btn.setEnabled(not busy)
        self._new_win_btn.setText("识别中…" if busy else "↗ 新窗口打开")

    def send_home_on_device(self) -> None:
        if self._scrcpy is not None:
            self._scrcpy.send_nav_home()

    def start_mirror(
        self,
        serial: str,
        bitrate_mbps: int = 8,
        max_fps: int = 60,
        max_size: int = 1920,
        *,
        source_tag: str = "scrcpy",
        local_port: int = 27183,
        scid: int = 0x1A2B3C4D,
        new_display: str = "",
        start_app: str = "",
        app_title: str = "",
        app_package: str = "",
        vd_name: str = "",
        lock_orientation: bool = False,
        follow_window_aspect: bool = False,
        target_short_edge: int = 1080,
        preserve_task: bool = False,
    ) -> None:
        self.stop_mirror()
        self._active_source = source_tag
        self.app_package = app_package.strip()
        self._target_fps = max(10, min(120, int(max_fps)))
        self._follow_window_aspect = bool(follow_window_aspect and new_display)
        self._target_short_edge = max(360, min(2160, int(target_short_edge)))
        self._last_requested_vd_size = (0, 0)
        self._update_source_buttons()
        if source_tag == "app_cast":
            label = app_title or app_package or "应用流转"
            self._display_label = label
            self.setWindowTitle(f"ScreenConnect · 应用流转 · {label}")
            self._refresh_title_text()
            self._canvas.set_placeholder(
                f"正在安卓设备独立虚拟屏启动「{label}」…\n\n"
                "提示：此窗口不受安卓设备陀螺仪控制，拖动窗口边缘即可实时改变比例与横竖屏布局"
            )
        else:
            self.setWindowTitle("ScreenConnect · 安卓设备镜像")
            self._display_label = "安卓设备"
            self._title_lbl.setText(f"scrcpy · 连接 {serial}…")
            self._canvas.set_placeholder("正在通过 ADB scrcpy 连接安卓设备画面…")
        host = ScrcpyHost(
            serial=serial,
            on_frame=self._on_frame_bg,
            on_error=lambda msg: self._error_ready.emit(msg),
            on_device_meta=lambda name, w, h: self._meta_ready.emit(name, w, h),
            bitrate_mbps=bitrate_mbps,
            max_fps=max_fps,
            max_size=max_size,
            local_port=local_port,
            scid=scid,
            new_display=new_display,
            start_app=start_app,
            app_title=app_title,
            vd_name=vd_name,
            lock_orientation=lock_orientation,
            preserve_task=preserve_task,
        )
        self._scrcpy = host
        self._canvas.set_scrcpy(host)
        self._canvas.set_ws_sender(None)
        host.start()
        self.show()
        self._apply_topmost_win32(self._always_on_top)
        self.raise_()
        self.activateWindow()

    def start_android_cast(self, send_json: Callable[[dict], None], max_fps: int = 60) -> None:
        self.stop_mirror()
        self.setWindowTitle("ScreenConnect · 安卓设备镜像")
        self._active_source = "android_cast"
        self._target_fps = max(10, min(120, int(max_fps)))
        self._display_label = "原生投屏"
        self._ws_sender = send_json
        self._update_source_buttons()
        self._title_lbl.setText("原生投屏 · 等待安卓设备选择应用或屏幕…")
        self._canvas.set_placeholder(
            "请在安卓设备弹窗中选择「共享单个应用」或「共享整个屏幕」…\n\n"
            "提示：可在主界面「设备连接」页随时切换 scrcpy / 安卓应用投屏"
        )
        self._canvas.set_scrcpy(None)
        self._canvas.set_ws_sender(send_json)
        self._cast_decoder = _AndroidCastDecoder(
            on_frame=self._on_frame_bg,
            on_meta=lambda name, w, h: self._meta_ready.emit(name, w, h),
        )
        self.show()
        self._apply_topmost_win32(self._always_on_top)
        self.raise_()
        self.activateWindow()

    def feed_android_cast_frame(self, flags: int, w: int, h: int, payload: bytes) -> None:
        dec = self._cast_decoder
        if dec is not None and self._active_source == "android_cast":
            dec.feed(flags, w, h, payload)

    def on_android_cast_state(self, data: dict) -> None:
        if self._active_source != "android_cast":
            return
        st = str(data.get("state", ""))
        if st in ("started", "resized"):
            w, h = int(data.get("w", 0)), int(data.get("h", 0))
            if w > 0 and h > 0:
                self._on_meta_ui("", w, h)
        elif st == "denied":
            self._title_lbl.setText("原生投屏已取消")
            self._canvas.clear_image("安卓设备端取消了屏幕/应用共享授权\n\n可重新切回「安卓应用投屏」重试，或切换到「scrcpy」")
        elif st == "stopped":
            self._title_lbl.setText("原生投屏已停止")
            self._canvas.clear_image("安卓原生投屏已停止")
        elif st == "error":
            msg = str(data.get("msg", "投屏启动失败"))
            self._title_lbl.setText(f"原生投屏错误：{msg[:40]}")

    def set_device_lock_state(self, locked: bool, screen_on: bool = True) -> None:
        """Display an in-frame hint inside the stream canvas when the Android device is locked/screen-off."""
        if not screen_on:
            self._canvas.set_lock_overlay("🔒 安卓设备已息屏\n请在安卓设备上亮屏并解锁以恢复画面")
        elif locked:
            self._canvas.set_lock_overlay("🔒 安卓设备已锁屏\n请在安卓设备上解锁以恢复画面")
        else:
            self._canvas.set_lock_overlay("")

    def set_pad_cursor(self, point: tuple[float, float] | None) -> None:
        self._canvas.pad_cursor = point
        self._canvas.update()

    def stop_mirror(self) -> None:
        self.set_pad_cursor(None)
        self._resize_timer.stop()
        self._follow_window_aspect = False
        self._canvas.set_lock_overlay("")
        host, self._scrcpy = self._scrcpy, None
        dec, self._cast_decoder = self._cast_decoder, None
        self._ws_sender = None
        self._active_source = ""
        self._canvas.set_scrcpy(None)
        self._canvas.set_ws_sender(None)
        if host is not None:
            host.stop()
        if dec is not None:
            dec.stop()
        self._update_source_buttons()
        self._last_video_size = (0, 0)
        self._canvas.clear_image()

    def _on_frame_bg(self, rgb: np.ndarray, w: int, h: int) -> None:
        if w <= 0 or h <= 0 or rgb is None or rgb.size == 0:
            return
        rgb_c = np.ascontiguousarray(rgb)
        qimg = QImage(
            rgb_c.data, w, h, int(rgb_c.strides[0]), QImage.Format.Format_RGB888
        ).copy()
        self._frame_ready.emit(qimg)

    def _fit_window_to_video(self, vw: int, vh: int) -> None:
        if vw <= 0 or vh <= 0 or self.isMaximized() or self.isFullScreen():
            return
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            avail_w, avail_h = geo.width(), geo.height()
        else:
            avail_w, avail_h = 1920, 1040
        chrome_h = self._top_bar_h + self._nav_bar_h + 2
        max_canvas_h = max(320, int(avail_h * 0.84) - chrome_h)
        max_canvas_w = max(240, int(avail_w * (0.45 if vh >= vw else 0.72)))
        scale = min(max_canvas_w / vw, max_canvas_h / vh, 1.0)
        canvas_w = max(240, int(round(vw * scale)))
        canvas_h = max(220, int(round(vh * scale)))
        self._autofit_in_progress = True
        try:
            self.resize(canvas_w + 2, canvas_h + chrome_h)
        finally:
            self._autofit_in_progress = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if (
            self._follow_window_aspect
            and self._scrcpy is not None
            and not self._autofit_in_progress
            and not self.isMinimized()
            and self.isVisible()
        ):
            self._resize_timer.start()

    def _apply_window_aspect_to_vd(self) -> None:
        if not self._follow_window_aspect or self._scrcpy is None or self.isMinimized():
            return
        cw = max(120, self._canvas.width())
        ch = max(120, self._canvas.height())
        short_edge = self._target_short_edge
        if cw >= ch:
            th = short_edge
            tw = int(round(short_edge * (cw / ch)))
        else:
            tw = short_edge
            th = int(round(short_edge * (ch / cw)))
        max_edge = 3840
        if max(tw, th) > max_edge:
            ratio = max_edge / max(tw, th)
            tw = int(round(tw * ratio))
            th = int(round(th * ratio))
        tw = max(360, min(max_edge, (tw // 8) * 8))
        th = max(360, min(max_edge, (th // 8) * 8))
        if (tw, th) == self._last_requested_vd_size or (tw, th) == self._last_video_size:
            return
        self._last_requested_vd_size = (tw, th)
        self._suppress_autofit_until = time.monotonic() + 2.5
        self._scrcpy.send_resize_display(tw, th)

    def _on_meta_ui(self, name: str, w: int, h: int) -> None:
        if self._active_source == "app_cast" and w > 0 and h > 0:
            self.pad_size_changed.emit(w, h)
        if name:
            self._display_label = name
        if (w, h) != self._last_video_size and w > 0 and h > 0:
            self._last_video_size = (w, h)
            if time.monotonic() >= self._suppress_autofit_until:
                self._fit_window_to_video(w, h)
        self._refresh_title_text()

    def _on_error_ui(self, msg: str) -> None:
        self._title_lbl.setText(f"安卓设备镜像错误：{msg[:44]}")
        if self._active_source == "app_cast":
            self.pad_failed.emit(msg)

    def closeEvent(self, event) -> None:
        if self._is_child:
            self.stop_mirror()
            self.child_closed.emit(self)
        else:
            # The owner needs active_source to stop MediaProjection on Android.
            self.closed_by_user.emit()
            if self._active_source:
                self.stop_mirror()
        super().closeEvent(event)
