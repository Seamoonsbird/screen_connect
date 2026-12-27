"""Global low-level Windows keyboard hook (`WH_KEYBOARD_LL`) with per-key suppression.

Supports true bidirectional input focus mutex in Share Mode:
  - Calls `on_key(vk_name, text, down) -> bool`.
  - When `on_key` returns `True` on key-down, the hook suppresses that key from
    reaching Windows (routing it exclusively to Android's UHID keyboard) AND
    remembers `vkCode` in `_suppressed_vks` so its matching key-up is also
    suppressed (never leaving stuck keys on Windows!).
  - When `on_key` returns `False`, the key passes cleanly to Windows.
  - Ignores our own `SendInput` events via native `LLKHF_INJECTED` flag.
  - Never suppresses `Win` key or `Alt+Tab` / `Alt+Esc` / `Ctrl+Alt+Del`.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes

log = logging.getLogger("screenconnect.input.keyboard_capture")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012
LLKHF_EXTENDED = 0x01
LLKHF_INJECTED = 0x10

# Canonical Win32 Virtual-Key code -> VK name used across ShareController & ScrcpyUhidKeyboard
_VK_CODE_TO_NAME: dict[int, str] = {
    0x08: "Backspace",
    0x09: "Tab",
    0x0D: "Enter",
    0x14: "CapsLock",
    0x1B: "Escape",
    0x20: "Space",
    0x21: "PageUp",
    0x22: "PageDown",
    0x23: "End",
    0x24: "Home",
    0x25: "ArrowLeft",
    0x26: "ArrowUp",
    0x27: "ArrowRight",
    0x28: "ArrowDown",
    0x2D: "Insert",
    0x2E: "Delete",
    0x5B: "MetaLeft",
    0x5C: "MetaRight",
    0x5D: "App",
    0xA0: "ShiftLeft",
    0xA1: "ShiftRight",
    0xA2: "ControlLeft",
    0xA3: "ControlRight",
    0xA4: "AltLeft",
    0xA5: "AltRight",
    0x10: "ShiftLeft",
    0x11: "ControlLeft",
    0x12: "AltLeft",
    0xBA: ";",
    0xBB: "=",
    0xBC: ",",
    0xBD: "-",
    0xBE: ".",
    0xBF: "/",
    0xC0: "`",
    0xDB: "[",
    0xDC: "\\",
    0xDD: "]",
    0xDE: "'",
}
for _i in range(26):
    _VK_CODE_TO_NAME[0x41 + _i] = f"Key{chr(ord('A') + _i)}"
for _i in range(10):
    _VK_CODE_TO_NAME[0x30 + _i] = f"Digit{_i}"
for _i in range(1, 13):
    _VK_CODE_TO_NAME[0x70 + _i - 1] = f"F{_i}"

# Keys we NEVER suppress so Windows global escape shortcuts always work
_NEVER_SUPPRESS_VKS = frozenset({
    0x5B, 0x5C,  # LWIN, RWIN
    0x2C,        # PrintScreen
    0xAD, 0xAE, 0xAF,  # Volume mute/down/up
    0xB0, 0xB1, 0xB2, 0xB3,  # Media keys
})

_NON_TEXT_VKS = frozenset({
    0x08, 0x09, 0x0D, 0x10, 0x11, 0x12, 0x14, 0x1B,
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
    0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
    0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,
    *range(0x70, 0x80),
})


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


_HOOKPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t,
    ctypes.c_int,
    wintypes.WPARAM,
    wintypes.LPARAM,
)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL


def _vk_to_name(vk: int) -> str:
    return _VK_CODE_TO_NAME.get(vk, f"vk_{vk}")


def _vk_to_unicode(vk: int, scan: int) -> str:
    if vk in _NON_TEXT_VKS:
        return ""
    try:
        state = (ctypes.c_ubyte * 256)()
        # Query live Shift/CapsLock state via GetAsyncKeyState (reliable in LL hook thread)
        if user32.GetAsyncKeyState(0x10) & 0x8000:
            state[0x10] = 0x80
        if user32.GetKeyState(0x14) & 0x0001:
            state[0x14] = 0x01
        buf = (ctypes.c_wchar * 8)()
        n = user32.ToUnicode(vk, scan & 0xFF, state, buf, 8, 0x04)
        if n == 1:
            return buf.value or ""
    except Exception:
        pass
    return ""


class KeyboardMonitor(threading.Thread):
    """Win32 `WH_KEYBOARD_LL` monitor invoking `on_key(vk_name, text, down) -> bool`.

    If `on_key` returns True on key-down (and the key isn't a protected Windows
    escape shortcut), the keystroke is consumed so Windows never receives it!
    """

    def __init__(self, on_key) -> None:
        super().__init__(daemon=True, name="keyboard-monitor")
        self._on_key = on_key
        self._stop = threading.Event()
        self._thread_id: int = 0
        self._hook = None
        self._proc = None
        self._suppressed_vks: set[int] = set()
        self._phys_alt_down = False
        self._phys_ctrl_down = False

    def run(self) -> None:
        self._thread_id = int(kernel32.GetCurrentThreadId())
        self._proc = _HOOKPROC(self._ll_callback)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
        if not self._hook:
            log.error("SetWindowsHookExW(WH_KEYBOARD_LL) failed (err=%d)", ctypes.get_last_error())
            return

        msg = wintypes.MSG()
        while not self._stop.is_set():
            res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if res <= 0:
                break

        hook, self._hook = self._hook, None
        if hook:
            user32.UnhookWindowsHookEx(hook)
        self._suppressed_vks.clear()

    def stop(self) -> None:
        self._stop.set()
        if self._thread_id:
            try:
                user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass

    def _ll_callback(self, ncode: int, wparam: int, lparam: int) -> int:
        if ncode == 0 and lparam:
            try:
                kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                if kb.flags & LLKHF_INJECTED:
                    return user32.CallNextHookEx(self._hook, ncode, wparam, lparam)

                vk = int(kb.vkCode)
                if wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    down = True
                elif wparam in (WM_KEYUP, WM_SYSKEYUP):
                    down = False
                else:
                    return user32.CallNextHookEx(self._hook, ncode, wparam, lparam)

                name = _vk_to_name(vk)
                if vk in (0x12, 0xA4, 0xA5):
                    self._phys_alt_down = down
                elif vk in (0x11, 0xA2, 0xA3):
                    self._phys_ctrl_down = down

                # Always allow Win key & Alt+Tab / Alt+Esc / Ctrl+Alt+Del to reach Windows
                alt_down = self._phys_alt_down or bool(user32.GetAsyncKeyState(0x12) & 0x8000)
                ctrl_down = self._phys_ctrl_down or bool(user32.GetAsyncKeyState(0x11) & 0x8000)
                is_win_escape = (
                    vk in _NEVER_SUPPRESS_VKS
                    or (alt_down and vk in (0x09, 0x1B, 0x73))  # Alt+Tab / Alt+Esc / Alt+F4
                    or (ctrl_down and alt_down and vk == 0x2E)  # Ctrl+Alt+Del
                )

                if down:
                    if is_win_escape:
                        # Notify controller so it yields focus back to Windows cleanly
                        self._on_key(name, "", True)
                        return user32.CallNextHookEx(self._hook, ncode, wparam, lparam)
                    text = _vk_to_unicode(vk, int(kb.scanCode))
                    if self._on_key(name, text, True):
                        self._suppressed_vks.add(vk)
                        return 1  # Consume: send EXCLUSIVELY to Android!
                else:
                    # ALWAYS notify key-UP so Android UHID releases any pressed key!
                    self._on_key(name, "", False)
                    if vk in self._suppressed_vks:
                        self._suppressed_vks.discard(vk)
                        return 1
            except Exception as exc:
                log.debug("keyboard LL hook err: %s", exc)
        return user32.CallNextHookEx(self._hook, ncode, wparam, lparam)
