"""Share-mode controller: tablet-sized Parsec VDD virtual display (no full stream),
cursor cross-over to Android, floating Windows app overlays for apps dragged onto
the virtual screen, Android input-focus detection + dual IME forwarding, and
in-place virtual display rotation when Android rotates!
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes

from adb import (
    SCREENCONNECT_IME_ID,
    get_android_default_ime,
    inject_android_keycode,
    inject_android_swipe,
    inject_android_tap,
    set_android_default_ime,
)
from models import ImeMode
from streaming.scrcpy_host import ScrcpyUhidKeyboard
from virtual_display import VirtualDisplaySession, set_display_dpi_scale
from .share_window_tracker import ShareWindowTracker

log = logging.getLogger("screenconnect.share")

user32 = ctypes.windll.user32
imm32 = ctypes.windll.imm32
_VDD_HZ = 60

GUI_CARETBLINKING = 0x00000001
WM_IME_CONTROL = 0x0283
IMC_GETOPENSTATUS = 0x0005
SMTO_ABORTIFHUNG = 0x0002


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", _RECT),
    ]


def _snapshot_windows_focus() -> tuple[int, int, int, bool, bool]:
    """Read current Windows foreground/control/caret/IME state without blocking hung apps."""
    fg = int(user32.GetForegroundWindow() or 0)
    tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(fg), None) or 0) if fg else 0
    gui = _GUITHREADINFO()
    gui.cbSize = ctypes.sizeof(_GUITHREADINFO)
    hwnd_focus = 0
    hwnd_caret = 0
    caret_blink = False
    if user32.GetGUIThreadInfo(tid, ctypes.byref(gui)):
        hwnd_focus = int(gui.hwndFocus or 0)
        hwnd_caret = int(gui.hwndCaret or 0)
        caret_blink = bool(gui.flags & GUI_CARETBLINKING)
    ime_open = False
    target_hwnd = hwnd_focus or fg
    if target_hwnd:
        ime_hwnd = int(imm32.ImmGetDefaultIMEWnd(wintypes.HWND(target_hwnd)) or 0)
        if ime_hwnd:
            res = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                wintypes.HWND(ime_hwnd),
                WM_IME_CONTROL,
                IMC_GETOPENSTATUS,
                0,
                SMTO_ABORTIFHUNG,
                30,
                ctypes.byref(res),
            )
            if ok:
                ime_open = bool(res.value)
    return (fg, hwnd_focus, hwnd_caret, caret_blink, ime_open)

# Map Windows virtual key names -> Android KeyEvent keycodes (for native Android IME!)
_VK_TO_AKEYCODE: dict[str, int] = {
    "Enter": 66,
    "Backspace": 67,
    "Tab": 61,
    "Space": 62,
    "Escape": 111,
    "Delete": 112,
    "ArrowUp": 19,
    "ArrowDown": 20,
    "ArrowLeft": 21,
    "ArrowRight": 22,
    "Home": 122,
    "End": 123,
    ",": 55,
    ".": 56,
    "-": 69,
    "=": 70,
    "[": 71,
    "]": 72,
    "\\": 73,
    ";": 74,
    "'": 75,
    "/": 76,
}
for _i, _ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _VK_TO_AKEYCODE[f"Key{_ch}"] = 29 + _i  # KEYCODE_A = 29 .. KEYCODE_Z = 54
for _i in range(10):
    _VK_TO_AKEYCODE[f"Digit{_i}"] = 7 + _i  # KEYCODE_0 = 7 .. KEYCODE_9 = 16


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int)]


class ShareController:
    """Share mode: owns tablet-sized VDD, routes cursor/keys, and tracks floating PC windows."""

    def __init__(self, host, monitor, settings, on_error=None,
                 on_ime_proxy_toggle=None, get_adb_serial=None,
                 get_ime_proxy_hwnd=None) -> None:
        self._host = host
        self._monitor = monitor
        self._settings = settings
        self._on_error = on_error
        self._on_ime_proxy_toggle = on_ime_proxy_toggle
        self._get_adb_serial = get_adb_serial
        self._get_ime_proxy_hwnd = get_ime_proxy_hwnd

        self._tablet_w = 0
        self._tablet_h = 0
        self._tablet_rotation = 0
        self._vdd: VirtualDisplaySession | None = None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        self._on_tablet = False
        self._cursor_on_vdd = False
        self._android_editable_focus = False
        self._android_focus_text = ""
        # Bidirectional mutual-exclusion input focus owner ("windows" | "android"):
        # whichever device LAST gained input focus owns the keyboard exclusively!
        self._input_owner: str = "windows"
        self._last_win_focus_sig: tuple[int, int, int, bool, bool] = (0, 0, 0, False, False)
        self._last_synced_ime_mode: str = ""
        self._cursor_x = 0.0
        self._cursor_y = 0.0
        self._left_down = False
        self._down_norm: tuple[float, float] = (0.0, 0.0)
        self._down_time: float = 0.0
        self._dragging = False
        self._drag_points: list[list[float]] = []
        self._last_hook_btn_ts: float = 0.0
        self._last_hook_move_ts: float = 0.0
        self._last_vmouse_ts: float = 0.0
        self._last_vmouse_norm: tuple[float, float] = (-1.0, -1.0)
        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._mouse_lock = threading.Lock()
        self._uhid_kbd: ScrcpyUhidKeyboard | None = None
        self._tracker = ShareWindowTracker(
            host,
            fps=settings.share_window_fps,
            quality=settings.share_window_quality,
        )

    @property
    def is_live(self) -> bool:
        return self._vdd is not None

    @property
    def vdd_rect(self) -> tuple[int, int, int, int]:
        return self._vdd_rect

    def tablet_size(self) -> tuple[int, int]:
        return self._tablet_w, self._tablet_h

    def set_tablet_size(self, w: int, h: int, rotation: int = 0) -> None:
        if w > 0 and h > 0:
            self._tablet_w, self._tablet_h = w, h
            self._tablet_rotation = rotation

    # ---- virtual display lifecycle ------------------------------------------
    def enter(self, w: int, h: int, rotation: int = 0) -> bool:
        """Create tablet-sized Parsec VDD beside primary monitor and start floating window tracker."""
        if w <= 0 or h <= 0:
            w = self._tablet_w or self._settings.extend_w
            h = self._tablet_h or self._settings.extend_h
        if self._vdd is not None and (w, h) == (self._tablet_w, self._tablet_h):
            return True
        self._tablet_w, self._tablet_h = w, h
        self._tablet_rotation = rotation
        self._stop_session()

        x, y = self._placement()
        target_hz = max(24, int(getattr(self._settings, "vdd_fps", _VDD_HZ) or _VDD_HZ))
        session = VirtualDisplaySession(width=w, height=h, hz=target_hz, x=x, y=y)
        try:
            dev = session.start()
        except Exception as exc:
            log.error("share: virtual display failed: %s", exc)
            self._vdd = None
            if self._on_error:
                self._on_error(f"共享模式创建虚拟屏失败：{exc}")
            return False

        dpi = int(getattr(self._settings, "pc_to_android_dpi", 0) or 0)
        if dpi > 0 and dev.device_name:
            set_display_dpi_scale(dev.device_name, dpi)

        self._vdd = session
        self._vdd_rect = (dev.x, dev.y, dev.width, dev.height)
        self._refresh_monitor_index()
        log.info("share: virtual display at (%s,%s) %sx%s (capture idx %s)",
                 dev.x, dev.y, dev.width, dev.height, self._vdd_monitor)
        # Start streaming any Windows apps dragged onto the virtual screen
        self._tracker.start(self._vdd_rect)
        self._sync_android_default_ime(entering=True)
        self._sync_uhid_keyboard()
        self._sync_cross_state()
        self._start_cursor_poller()
        return True

    def leave(self) -> None:
        self._stop_cursor_poller()
        self._stop_uhid_keyboard()
        self._restore_android_default_ime()
        if self._on_tablet:
            self._host.send_json({"t": "cross", "to": "pc"})
        self._tracker.stop()
        self._stop_session()
        self._on_tablet = False
        self._cursor_on_vdd = False
        self._left_down = False
        self._dragging = False
        self._drag_points.clear()
        self._android_editable_focus = False
        self._android_focus_text = ""
        self._input_owner = "windows"
        if self._on_ime_proxy_toggle:
            self._on_ime_proxy_toggle(False, "")

    def force_window_refresh(self) -> None:
        """Re-sync OS VDD rect and force ShareWindowTracker to re-send floating windows."""
        self._refresh_vdd_rect_from_os()
        self._tracker.force_refresh()

    def _start_cursor_poller(self) -> None:
        """60Hz GetCursorPos + GetAsyncKeyState safety poller so cursor crossover,
        clicks, drags, and OS VDD rect sync work reliably even when mouse is idle."""
        self._stop_cursor_poller()
        self._poll_stop.clear()

        def _poll() -> None:
            last_pt = (-99999, -99999)
            last_l = False
            last_r = False
            last_os_sync = time.monotonic() - 2.2  # first OS rect sync ~0.8s after enter()
            last_win_focus_poll = 0.0
            self._last_win_focus_sig = _snapshot_windows_focus()
            pt = _POINT()
            while not self._poll_stop.wait(0.016):
                if self._vdd is None:
                    break
                now_mono = time.monotonic()
                if now_mono - last_os_sync >= 3.0:
                    last_os_sync = now_mono
                    self._refresh_vdd_rect_from_os()
                # Detect Windows foreground/caret/IME activation every ~80ms:
                # if a Windows app newly receives focus, caret, or IME open, Windows
                # becomes the last-focused device and exclusively owns keyboard input!
                if now_mono - last_win_focus_poll >= 0.08:
                    last_win_focus_poll = now_mono
                    self._check_windows_focus_changed()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    cur = (int(pt.x), int(pt.y))
                    # Only synthesize move when WH_MOUSE_LL has been silent (>60ms),
                    # avoiding hook-vs-poller coordinate races that cause cursor twitching!
                    if cur != last_pt and (now_mono - self._last_hook_move_ts) > 0.06:
                        last_pt = cur
                        self._on_mouse_internal("move", cur[0], cur[1], 0)
                    elif cur != last_pt:
                        last_pt = cur
                    l_now = bool(user32.GetAsyncKeyState(0x01) & 0x8000)
                    r_now = bool(user32.GetAsyncKeyState(0x02) & 0x8000)
                    # Only synthesize button transitions if WH_MOUSE_LL hasn't delivered one recently
                    hook_idle = (now_mono - self._last_hook_btn_ts) > 0.08
                    if l_now != last_l:
                        last_l = l_now
                        if hook_idle:
                            self._on_mouse_internal("ldown" if l_now else "lup", cur[0], cur[1], 0)
                    if r_now != last_r:
                        last_r = r_now
                        if hook_idle and r_now:
                            self._on_mouse_internal("rdown", cur[0], cur[1], 0)

        self._poll_thread = threading.Thread(
            target=_poll, daemon=True, name="share-cursor-poll"
        )
        self._poll_thread.start()

    def _stop_cursor_poller(self) -> None:
        self._poll_stop.set()
        t, self._poll_thread = self._poll_thread, None
        if t is not None and t.is_alive():
            t.join(timeout=0.5)

    def reset(self) -> None:
        self.leave()
        self._tablet_w = self._tablet_h = self._tablet_rotation = 0

    # ---- rotation (in-place VDD rotation without flicker!) ------------------
    def on_rotate(self, w: int, h: int, rotation: int | None = None) -> None:
        """Android rotated -> synchronously rotate the Share Mode VDD in-place!"""
        if w <= 0 or h <= 0:
            return
        self._tablet_w, self._tablet_h = w, h
        if rotation is not None:
            self._tablet_rotation = rotation
        if self._vdd is None:
            return
        log.info("share: tablet rotated -> %sx%s (rot=%s)", w, h, rotation)
        updated = self._vdd.rotate(w, h, rotation)
        if updated is not None:
            self._vdd_rect = (updated.x, updated.y, updated.width, updated.height)
            self._refresh_monitor_index()
            self._tracker.update_vdd_rect(self._vdd_rect)
            self._sync_cross_state()
        else:
            # Fallback to recreate if driver rejected in-place rotation
            self.enter(w, h, rotation or 0)

    # ---- Bidirectional input focus mutex (last-focused device wins!) --------
    def _set_input_owner(self, owner: str, reason: str) -> None:
        if owner not in ("windows", "android"):
            return
        if self._input_owner == owner:
            return
        prev = self._input_owner
        self._input_owner = owner
        # CRITICAL: Always send an all-zeros HID report on EVERY focus transition
        # so no key held across blur/submit/switch can ever remain stuck on Android!
        if self._uhid_kbd is not None:
            self._uhid_kbd.release_all(force=True)
        log.info("share focus mutex: %s -> %s (%s)", prev, owner, reason)
        self._update_ime_proxy()

    def _check_windows_focus_changed(self) -> None:
        try:
            sig = _snapshot_windows_focus()
        except Exception:
            return
        prev = self._last_win_focus_sig
        if sig == prev:
            return
        self._last_win_focus_sig = sig
        fg, hwnd_focus, hwnd_caret, caret_blink, ime_open = sig
        proxy_hwnd = int(self._get_ime_proxy_hwnd() or 0) if self._get_ime_proxy_hwnd else 0
        if proxy_hwnd and fg == proxy_hwnd:
            # User clicked our own Win IME bar -> keep focus owned by Android!
            return
        if self._input_owner == "android":
            # Windows foreground app, focused control, caret, or IME state changed ->
            # Windows is now the latest focused device!
            fg_changed = fg != prev[0] and fg != 0
            ctrl_changed = hwnd_focus != prev[1] and hwnd_focus != 0
            caret_gained = (hwnd_caret != 0 and hwnd_caret != prev[2]) or (caret_blink and not prev[3])
            ime_opened = ime_open and not prev[4]
            if fg_changed or ctrl_changed or caret_gained or ime_opened:
                self._set_input_owner(
                    "windows",
                    f"win focus/ime changed fg={fg} focus={hwnd_focus} caret={hwnd_caret} ime={ime_open}",
                )

    # ---- Android input focus + floating window reverse input ----------------
    def on_android_focus(self, editable: bool, text: str = "") -> None:
        """Android AccessibilityService / ImeService reports editable focus state and live text."""
        prev_editable = self._android_editable_focus
        self._android_editable_focus = editable
        self._android_focus_text = text if editable else ""
        if editable:
            # Android just opened, clicked, or focused an input field ->
            # Android is now the latest focused device!
            if self._input_owner != "android":
                self._last_win_focus_sig = _snapshot_windows_focus()
                self._set_input_owner("android", "android input box focused/clicked")
        elif prev_editable:
            # Android lost input focus -> ALWAYS release any pressed UHID keys immediately!
            if self._uhid_kbd is not None:
                self._uhid_kbd.release_all(force=True)
            self._set_input_owner("windows", "android input box blurred")
        self._update_ime_proxy()

    def on_share_window_input(self, data: dict) -> None:
        if data.get("type") == "down":
            self._set_input_owner("windows", "android tapped floating PC window")
        self._tracker.handle_android_input(data)

    def handle_inject_fallback(self, data: dict) -> None:
        """ADB shell fallback when Android's AccessibilityService is temporarily unbound."""
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if not serial:
            return
        tw = self._tablet_w or self._vdd_rect[2] or 1080
        th = self._tablet_h or self._vdd_rect[3] or 1920
        kind = str(data.get("kind", ""))
        if kind == "tap":
            px = int(max(0.0, min(1.0, float(data.get("x", 0.0)))) * (tw - 1))
            py = int(max(0.0, min(1.0, float(data.get("y", 0.0)))) * (th - 1))
            inject_android_tap(serial, px, py)
        elif kind == "longpress":
            px = int(max(0.0, min(1.0, float(data.get("x", 0.0)))) * (tw - 1))
            py = int(max(0.0, min(1.0, float(data.get("y", 0.0)))) * (th - 1))
            dur = int(data.get("durationMs", 600))
            inject_android_swipe(serial, px, py, px, py, dur)
        elif kind == "drag":
            x0 = int(max(0.0, min(1.0, float(data.get("x0", 0.0)))) * (tw - 1))
            y0 = int(max(0.0, min(1.0, float(data.get("y0", 0.0)))) * (th - 1))
            x1 = int(max(0.0, min(1.0, float(data.get("x1", 0.0)))) * (tw - 1))
            y1 = int(max(0.0, min(1.0, float(data.get("y1", 0.0)))) * (th - 1))
            dur = int(data.get("durationMs", 200))
            inject_android_swipe(serial, x0, y0, x1, y1, dur)
        elif kind == "nav":
            kc = {"back": 4, "home": 3, "recents": 187}.get(str(data.get("action", "")))
            if kc is not None:
                inject_android_keycode(serial, kc)

    # ---- PC mouse / keyboard routing ----------------------------------------
    def on_mouse(self, name: str, x: float, y: float, delta: int = 0) -> None:
        now = time.monotonic()
        if name == "move":
            self._last_hook_move_ts = now
        elif name in ("ldown", "lup", "rdown", "rup", "mdown", "mup"):
            self._last_hook_btn_ts = now
        self._on_mouse_internal(name, x, y, delta)

    def _emit_vmouse_paced(self, nx: float, ny: float, force: bool = False) -> None:
        """Send vmouse at most 60Hz (16ms) and skip sub-pixel jitter so Android's
        WindowManager never builds up a laggy backlog from 500-1000Hz gaming mice."""
        now = time.monotonic()
        lx, ly = self._last_vmouse_norm
        if not force:
            if (now - self._last_vmouse_ts) < 0.015:
                return
            if abs(nx - lx) < 0.0004 and abs(ny - ly) < 0.0004:
                return
        self._last_vmouse_ts = now
        self._last_vmouse_norm = (nx, ny)
        self._host.send_json({"t": "vmouse", "x": round(nx, 4), "y": round(ny, 4)})

    def _on_mouse_internal(self, name: str, x: float, y: float, delta: int = 0) -> None:
        with self._mouse_lock:
            self._on_mouse_locked(name, x, y, delta)

    def _on_mouse_locked(self, name: str, x: float, y: float, delta: int = 0) -> None:
        if self._vdd is None:
            return
        self._cursor_x, self._cursor_y = x, y

        pos = self._resolve(x, y)
        if pos is None:
            if name in ("ldown", "rdown") and self._input_owner == "android":
                # Clicking on primary Windows monitor transfers input focus back to Windows
                fg = int(user32.GetForegroundWindow() or 0)
                proxy_hwnd = int(self._get_ime_proxy_hwnd() or 0) if self._get_ime_proxy_hwnd else 0
                if not (proxy_hwnd and fg == proxy_hwnd):
                    self._last_win_focus_sig = _snapshot_windows_focus()
                    self._set_input_owner("windows", "mouse clicked on PC monitor")
            if self._on_tablet or self._cursor_on_vdd:
                self._on_tablet = False
                self._cursor_on_vdd = False
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                self._last_vmouse_norm = (-1.0, -1.0)
                if self._uhid_kbd is not None:
                    self._uhid_kbd.release_all(force=True)
                log.info("share: cursor returned to PC (%.0f, %.0f)", x, y)
                self._host.send_json({"t": "cross", "to": "pc"})
                self._update_ime_proxy()
            return

        self._cursor_on_vdd = True
        # If a Windows app (or its ~10px outer resize frame!) covers this pixel on the VDD,
        # let Windows handle clicks/drags/resizing natively, while KEEPING `vmouse` synced
        # so Android's pointer overlay stays visibly rendered on top of the floating window!
        nx, ny = pos
        if self._point_hits_vdd_window(x, y):
            if name in ("ldown", "rdown") and self._input_owner == "android":
                self._last_win_focus_sig = _snapshot_windows_focus()
                self._set_input_owner("windows", "mouse clicked Windows app on VDD")
            if self._on_tablet:
                self._on_tablet = False
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                if self._uhid_kbd is not None:
                    self._uhid_kbd.release_all(force=True)
                log.info("share: cursor entered Windows app on VDD (%.0f, %.0f) — keeping Android cursor visible", x, y)
                self._update_ime_proxy()
            if name == "move":
                self._emit_vmouse_paced(nx, ny)
            return

        if not self._on_tablet:
            self._on_tablet = True
            log.info("share: cursor crossed -> Android at (%.0f, %.0f) norm=(%.3f, %.3f) vdd=%s",
                     x, y, pos[0], pos[1], self._vdd_rect)
            self._host.send_json({"t": "cross", "to": "tablet"})
            self._emit_vmouse_paced(nx, ny, force=True)
            self._update_ime_proxy()

        if name == "move":
            self._emit_vmouse_paced(nx, ny)
            if self._left_down:
                dx0 = nx - self._down_norm[0]
                dy0 = ny - self._down_norm[1]
                if not self._dragging and (abs(dx0) > 0.012 or abs(dy0) > 0.012):
                    self._dragging = True
                if self._drag_points:
                    lx, ly = self._drag_points[-1]
                    if (abs(nx - lx) > 0.008 or abs(ny - ly) > 0.008) and len(self._drag_points) < 30:
                        self._drag_points.append([round(nx, 4), round(ny, 4)])
        elif name == "ldown":
            # Clicking on Android makes Android the latest focused device!
            self._last_win_focus_sig = _snapshot_windows_focus()
            self._set_input_owner("android", "mouse clicked on Android")
            self._left_down = True
            self._dragging = False
            self._down_norm = (nx, ny)
            self._down_time = time.monotonic()
            self._drag_points = [[round(nx, 4), round(ny, 4)]]
            self._emit_vmouse_paced(nx, ny, force=True)
        elif name == "lup":
            if self._left_down:
                dur_ms = int((time.monotonic() - self._down_time) * 1000)
                x0, y0 = self._down_norm
                pts = list(self._drag_points)
                was_dragging = self._dragging or abs(nx - x0) > 0.012 or abs(ny - y0) > 0.012
                self._left_down = False
                self._dragging = False
                self._drag_points.clear()
                if was_dragging:
                    end_pt = [round(nx, 4), round(ny, 4)]
                    if not pts or pts[-1] != end_pt:
                        pts.append(end_pt)
                    self._host.send_json({
                        "t": "vdrag",
                        "x0": x0, "y0": y0,
                        "x1": nx, "y1": ny,
                        "points": pts,
                        "durationMs": max(100, min(1200, dur_ms)),
                    })
                elif dur_ms >= 450:
                    self._host.send_json({
                        "t": "vlongpress",
                        "x": nx, "y": ny,
                        "durationMs": max(450, min(2000, dur_ms)),
                    })
                else:
                    self._host.send_json({
                        "t": "vclick", "x": nx, "y": ny, "down": True, "btn": 0,
                    })
        elif name == "rdown":
            self._host.send_json({"t": "vnav", "action": "back"})
        elif name == "mdown":
            self._host.send_json({"t": "vnav", "action": "home"})
        elif name == "wheel":
            self._host.send_json({"t": "vwheel", "dy": delta})

    def _sync_uhid_keyboard(self) -> None:
        """Start/stop the real `/dev/uhid` USB HID keyboard on Android when Share Mode
        uses Android IME mode (so 3rd-party Chinese Pinyin IMEs like Sogou/Baidu/Gboard/Honor
        receive genuine physical keyboard events and compose Chinese natively!)."""
        want = (
            self._vdd is not None
            and self._settings.ime_mode == ImeMode.ANDROID.value
        )
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if not want or not serial:
            self._stop_uhid_keyboard()
            return
        if self._uhid_kbd is not None and self._uhid_kbd._serial == serial:
            return
        self._stop_uhid_keyboard()
        kbd = ScrcpyUhidKeyboard(serial)
        self._uhid_kbd = kbd
        kbd.start()

    def _stop_uhid_keyboard(self) -> None:
        kbd, self._uhid_kbd = self._uhid_kbd, None
        if kbd is not None:
            kbd.stop()

    def on_key(self, name: str, text: str, down: bool) -> bool:
        """Route key event under strict Win/Android focus mutex.

        Returns True to SUPPRESS the key from Windows (so it goes exclusively to
        Android), or False to let Windows handle it normally.
        """
        # 1. CRITICAL: Always forward key-UP for any key currently held in UHID,
        #    even if focus already left Android (prevents stuck/repeating keys!).
        if not down:
            if self._uhid_kbd is not None:
                self._uhid_kbd.release_key_if_pressed(name)
            return False

        # 2. Windows escape shortcuts (Win key / Alt+Tab / Alt+Esc) immediately hand focus to Windows
        if name in ("MetaLeft", "MetaRight"):
            self._set_input_owner("windows", f"Windows key ({name}) pressed")
            return False
        alt_down = bool(user32.GetAsyncKeyState(0x12) & 0x8000)
        if alt_down and name in ("Tab", "Escape", "F4"):
            self._set_input_owner("windows", f"Windows shortcut Alt+{name}")
            return False

        # 3. Strict focus mutex: ONLY forward to Android when Android is the last-focused owner!
        if self._input_owner != "android":
            return False

        if self._settings.ime_mode == ImeMode.WINDOWS.value:
            # Windows top-center IME bar owns typing & commits Chinese text to Android
            return False

        # 4. Android IME mode: send EXCLUSIVELY to Android (suppress from Windows!)
        if self._uhid_kbd is not None and self._uhid_kbd.is_ready:
            if self._uhid_kbd.send_key_event(name, True):
                return True
        elif self._uhid_kbd is None:
            self._sync_uhid_keyboard()

        # Fallback when ADB/UHID is unavailable (WiFi-only)
        serial = self._get_adb_serial() if self._get_adb_serial else None
        kc = _VK_TO_AKEYCODE.get(name)
        if serial and kc is not None:
            if inject_android_keycode(serial, kc):
                return True
        self._host.send_json({"t": "vkey", "name": name, "text": text, "down": True})
        return True

    def send_committed_text(self, text: str) -> None:
        """Called by WindowsImeProxyWindow when Chinese/text is committed on PC primary monitor."""
        if text:
            self._host.send_json({"t": "vkey", "name": "", "text": text, "down": True})

    def send_special_key(self, name: str) -> None:
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if serial and name in _VK_TO_AKEYCODE:
            inject_android_keycode(serial, _VK_TO_AKEYCODE[name])
            return
        self._host.send_json({"t": "vkey", "name": name, "text": "", "down": True})

    def _sync_android_default_ime(self, entering: bool = False) -> None:
        """Auto-switch Android default IME via ADB when toggling Win IME <-> Android IME,
        saving and restoring the user's original 3rd-party Android IME automatically."""
        if self._vdd is None:
            return
        mode = self._settings.ime_mode
        if not entering and mode == self._last_synced_ime_mode:
            return
        self._last_synced_ime_mode = mode
        serial = self._get_adb_serial() if self._get_adb_serial else None
        if not serial:
            return

        def work() -> None:
            if mode == ImeMode.WINDOWS.value:
                cur = get_android_default_ime(serial)
                if cur and cur != SCREENCONNECT_IME_ID and not cur.startswith("com.screenconnect.client/"):
                    self._settings.android_prev_ime = cur
                    self._settings.save()
                    log.info("share IME: saved original Android default IME = %s", cur)
                if cur != SCREENCONNECT_IME_ID:
                    set_android_default_ime(serial, SCREENCONNECT_IME_ID)
            else:
                prev = (self._settings.android_prev_ime or "").strip()
                if prev and prev != SCREENCONNECT_IME_ID:
                    cur = get_android_default_ime(serial)
                    if cur == SCREENCONNECT_IME_ID or cur.startswith("com.screenconnect.client/"):
                        set_android_default_ime(serial, prev)

        threading.Thread(target=work, daemon=True, name="share-ime-switch").start()

    def _restore_android_default_ime(self) -> None:
        """Restore the user's original 3rd-party Android IME when leaving Share Mode."""
        self._last_synced_ime_mode = ""
        serial = self._get_adb_serial() if self._get_adb_serial else None
        prev = (self._settings.android_prev_ime or "").strip()
        if not serial or not prev or prev == SCREENCONNECT_IME_ID:
            return

        def work() -> None:
            cur = get_android_default_ime(serial)
            if cur == SCREENCONNECT_IME_ID or cur.startswith("com.screenconnect.client/"):
                set_android_default_ime(serial, prev)

        threading.Thread(target=work, daemon=True, name="share-ime-restore").start()

    # ---- internals ----------------------------------------------------------
    def _update_ime_proxy(self) -> None:
        self._sync_android_default_ime()
        self._sync_uhid_keyboard()
        if not self._on_ime_proxy_toggle:
            return
        # Show the top-center Windows IME bar ONLY when Windows IME mode is active,
        # Android is the current focus owner, AND Android has an active input box!
        should_show = (
            self._vdd is not None
            and self._settings.ime_mode == ImeMode.WINDOWS.value
            and self._input_owner == "android"
            and self._android_editable_focus
        )
        self._on_ime_proxy_toggle(should_show, self._android_focus_text)

    def _point_hits_vdd_window(self, x: float, y: float, border_pad: int = 10) -> bool:
        """Check whether `(x, y)` hits a VDD window or its ~10px outer Windows resize frame."""
        with self._tracker._lock:
            for w in self._tracker._windows_by_id.values():
                if (w.px - border_pad) <= x < (w.px + w.pw + border_pad) and (
                    w.py - border_pad
                ) <= y < (w.py + w.ph + border_pad):
                    return True
        return False

    def _resolve(self, x: float, y: float):
        ox, oy, w, h = self._vdd_rect
        if self._vdd is None or w <= 0 or h <= 0:
            return None
        if not (ox <= x < ox + w and oy <= y < oy + h):
            return None
        nx = min(1.0, max(0.0, (x - ox) / w))
        ny = min(1.0, max(0.0, (y - oy) / h))
        return nx, ny

    def _refresh_vdd_rect_from_os(self) -> None:
        if self._vdd is None:
            return
        try:
            from virtual_display import device
            dev = None
            if self._vdd.driver_index is not None:
                dev = device.find_vdd_display_by_driver_index(self._vdd.driver_index)
            if dev is None:
                attached = device.attached_vdd_displays()
                if attached:
                    dev = attached[0]
            if dev is not None and dev.width > 0 and dev.height > 0:
                new_rect = (dev.x, dev.y, dev.width, dev.height)
                if new_rect != self._vdd_rect:
                    log.info("share: VDD rect synced from OS %s -> %s", self._vdd_rect, new_rect)
                    self._vdd_rect = new_rect
                    self._tracker.update_vdd_rect(new_rect)
        except Exception:
            pass

    def _placement(self) -> tuple[int, int]:
        try:
            from virtual_display import device, vdd
            real = [
                d for d in device.list_displays()
                if d.attached
                and vdd.VDD_DISPLAY_ID not in d.device_id.upper()
                and "PARSEC" not in d.name.upper()
            ]
            if real:
                primary = next((d for d in real if d.primary), real[0])
                rightmost_x = max(d.x + d.width for d in real)
                return (rightmost_x, primary.y)
        except Exception as exc:
            log.debug("primary monitor lookup failed: %s", exc)
        return (0, 0)

    def _refresh_monitor_index(self) -> None:
        self._vdd_monitor = -1
        try:
            from capture.dxgi_capture import enum_monitors
            for i, m in enumerate(enum_monitors()):
                if m["rect"] == self._vdd_rect:
                    self._vdd_monitor = i
                    break
        except Exception as exc:
            log.warning("share: monitor lookup failed: %s", exc)

    def _sync_cross_state(self) -> None:
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        if self._resolve(pt.x, pt.y) is not None and not self._point_hits_vdd_window(pt.x, pt.y):
            self._on_tablet = True
            self._host.send_json({"t": "cross", "to": "tablet"})
        else:
            self._on_tablet = False
        self._update_ime_proxy()

    def _stop_session(self) -> None:
        session, self._vdd = self._vdd, None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_monitor = -1
        if session is not None:
            try:
                session.stop()
            except Exception as exc:
                log.error("share: virtual display removal failed: %s", exc)
