"""Phone Mirror engine powered by official `scrcpy-server` (Android -> PC).

Captures the entire Android screen at hardware H.264/HEVC low latency over
ADB (USB or Wireless ADB), decodes frames via PyAV into RGB images for the
PySide6 PhoneMirrorWindow, and injects real Android touch, mouse, scroll,
keyboard, clipboard, and 3-button nav bar keycodes (Back/Home/Recents)
regardless of whether Android uses gesture navigation or 3-button nav!
"""
from __future__ import annotations

import logging
import re
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import av
import numpy as np

from adb import find_adb, push_file, remove_forward, run_adb, setup_forward

log = logging.getLogger("screenconnect.streaming.scrcpy")

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRCPY_SERVER_LOCAL = REPO_ROOT / "tools" / "scrcpy-server"
SCRCPY_SERVER_REMOTE = "/data/local/tmp/scrcpy-server.jar"
SCRCPY_VERSION = "3.1"  # auto-probed from jar if needed; v5.2 jar also reads version arg
ANDROID_KILL_VD_MARKER = "/sdcard/Android/data/com.screenconnect.client/files/.kill_vd"

# Android KeyEvent keycodes
AKEYCODE_HOME = 3
AKEYCODE_BACK = 4
AKEYCODE_DEL = 67
AKEYCODE_ENTER = 66
AKEYCODE_APP_SWITCH = 187

# scrcpy control message types
TYPE_INJECT_KEYCODE = 0
TYPE_INJECT_TEXT = 1
TYPE_INJECT_TOUCH_EVENT = 2
TYPE_INJECT_SCROLL_EVENT = 3
TYPE_BACK_OR_SCREEN_ON = 4
TYPE_SET_CLIPBOARD = 9
TYPE_UHID_CREATE = 12
TYPE_UHID_INPUT = 13
TYPE_UHID_DESTROY = 14
TYPE_START_APP = 16
TYPE_RESIZE_DISPLAY = 21

# Standard USB HID Boot Keyboard Report Descriptor (63 bytes, matches scrcpy client)
_UHID_KEYBOARD_REPORT_DESC = bytes([
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    0x05, 0x07,  #   Usage Page (Key Codes)
    0x19, 0xE0,  #   Usage Minimum (224 - Left Control)
    0x29, 0xE7,  #   Usage Maximum (231 - Right GUI)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x01,  #   Logical Maximum (1)
    0x75, 0x01,  #   Report Size (1)
    0x95, 0x08,  #   Report Count (8)
    0x81, 0x02,  #   Input (Data, Variable, Absolute) - Modifier byte
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x08,  #   Report Size (8)
    0x81, 0x01,  #   Input (Constant) - Reserved byte
    0x95, 0x05,  #   Report Count (5)
    0x75, 0x01,  #   Report Size (1)
    0x05, 0x08,  #   Usage Page (LEDs)
    0x19, 0x01,  #   Usage Minimum (1)
    0x29, 0x05,  #   Usage Maximum (5)
    0x91, 0x02,  #   Output (Data, Variable, Absolute) - LED report
    0x95, 0x01,  #   Report Count (1)
    0x75, 0x03,  #   Report Size (3)
    0x91, 0x01,  #   Output (Constant) - LED padding
    0x95, 0x06,  #   Report Count (6)
    0x75, 0x08,  #   Report Size (8)
    0x15, 0x00,  #   Logical Minimum (0)
    0x25, 0x65,  #   Logical Maximum (101)
    0x05, 0x07,  #   Usage Page (Key Codes)
    0x19, 0x00,  #   Usage Minimum (0)
    0x29, 0x65,  #   Usage Maximum (101)
    0x81, 0x00,  #   Input (Data, Array) - 6 key slots
    0xC0,        # End Collection
])

# Windows VK name (from KeyboardMonitor) -> USB HID Usage ID (Page 0x07)
_VK_TO_HID_MODIFIER: dict[str, int] = {
    "ControlLeft": 0x01,
    "ShiftLeft": 0x02,
    "AltLeft": 0x04,
    "MetaLeft": 0x08,
    "ControlRight": 0x10,
    "ShiftRight": 0x20,
    "AltRight": 0x40,
    "MetaRight": 0x80,
}

_VK_TO_HID_KEY: dict[str, int] = {
    "Enter": 0x28,
    "Escape": 0x29,
    "Backspace": 0x2A,
    "Tab": 0x2B,
    "Space": 0x2C,
    "-": 0x2D,
    "=": 0x2E,
    "[": 0x2F,
    "]": 0x30,
    "\\": 0x31,
    ";": 0x33,
    "'": 0x34,
    "`": 0x35,
    ",": 0x36,
    ".": 0x37,
    "/": 0x38,
    "CapsLock": 0x39,
    "Insert": 0x49,
    "Home": 0x4A,
    "PageUp": 0x4B,
    "Delete": 0x4C,
    "End": 0x4D,
    "PageDown": 0x4E,
    "ArrowRight": 0x4F,
    "ArrowLeft": 0x50,
    "ArrowDown": 0x51,
    "ArrowUp": 0x52,
}
for _i, _ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _VK_TO_HID_KEY[f"Key{_ch}"] = 0x04 + _i
for _i, _d in enumerate("1234567890"):
    _VK_TO_HID_KEY[f"Digit{_d}"] = 0x1E + _i
for _i in range(1, 13):
    _VK_TO_HID_KEY[f"F{_i}"] = 0x3A + (_i - 1)

ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

POINTER_ID_MOUSE = 0xFFFFFFFFFFFFFFFE


# Valid FFmpeg 8 libswscale YUV colorspace / color_range enum values.
# Huawei/Qualcomm Android 12 encoders (e.g. c2.qti.avc.encoder on DBY2-W00) can emit
# reserved/unsupported VUI colorspace (e.g. 3/8/10+) or color_range (3), causing PyAV 19 /
# FFmpeg 8 swscale to fail with `[Errno 129] Error number -129 occurred` (AVERROR(ENOTSUP))!
_SWSCALE_VALID_YUV_CS = frozenset({1, 2, 4, 5, 6, 7, 9})
_SWSCALE_VALID_RANGE = frozenset({0, 1, 2})


def video_frame_to_rgb24(frame: av.VideoFrame) -> np.ndarray:
    """Convert a decoded PyAV VideoFrame to a C-contiguous RGB888 numpy array,
    sanitizing reserved/unsupported VUI color metadata that breaks FFmpeg 8 swscale."""
    try:
        cs = getattr(frame, "colorspace", 2)
        cr = getattr(frame, "color_range", 0)
        fmt_name = getattr(frame.format, "name", "")
        if fmt_name.startswith("yuv") or fmt_name.startswith("nv"):
            if cs not in _SWSCALE_VALID_YUV_CS:
                frame.colorspace = 1  # BT.709
        elif cs not in _SWSCALE_VALID_YUV_CS and cs != 0:
            frame.colorspace = 2  # UNSPECIFIED
        if cr not in _SWSCALE_VALID_RANGE:
            frame.color_range = 1  # MPEG / limited
    except Exception:
        pass
    try:
        return np.ascontiguousarray(frame.to_ndarray(format="rgb24"))
    except OSError:
        # Hard fallback: force safe BT.709 / MPEG tags and retry once
        frame.colorspace = 1
        frame.color_range = 1
        return np.ascontiguousarray(frame.to_ndarray(format="rgb24"))


def _detect_scrcpy_jar_version(jar_path: Path) -> str:
    """Inspect BuildConfig/manifest inside scrcpy-server jar for exact version."""
    try:
        import zipfile
        with zipfile.ZipFile(jar_path, "r") as zf:
            # scrcpy-server v2+/v3+/v5+ stores version string in dex; quick scan
            for name in zf.namelist():
                if name.endswith(".dex"):
                    data = zf.read(name)
                    for cand in (b"5.2", b"5.1", b"5.0", b"3.3.1", b"3.2", b"3.1", b"3.0", b"2.7"):
                        if cand in data:
                            return cand.decode("ascii")
    except Exception:
        pass
    return SCRCPY_VERSION


def kill_scrcpy_server(serial: str, scid: int | None = None) -> bool:
    """Force-terminate lingering `scrcpy-server` process(es) on Android.

    When `scid` is provided, terminates ONLY that specific scrcpy instance (so
    closing one App Continuity window never kills the main mirror or sibling
    continuity windows). When `scid` is None, terminates ALL scrcpy instances
    and nudges Display 0 focus back.
    """
    if not serial:
        return False
    pattern = f"scid={scid:08x}" if scid is not None else "com.genymobile.scrcpy.Server"
    rm_prefix = "" if scid is not None else f"rm -f {ANDROID_KILL_VD_MARKER}; "
    r = run_adb(
        [
            "shell",
            f"{rm_prefix}"
            f"pkill -TERM -f '{pattern}' 2>/dev/null; "
            "sleep 0.2; "
            f"pkill -KILL -f '{pattern}' 2>/dev/null; "
            "input -d 0 keyevent 0 2>/dev/null; "
            "true",
        ],
        serial=serial,
        timeout=5.0,
    )
    ok = r is not None and r.returncode == 0
    log.info("kill_scrcpy_server(%s, scid=%s) -> %s", serial, f"{scid:08x}" if scid is not None else "ALL", ok)
    return ok


def list_android_apps(serial: str) -> list[tuple[str, str, bool]]:
    """List launchable Android apps via `scrcpy-server list_apps=true`.

    Returns `[(label, package, is_user_app), ...]` sorted with user apps first.
    Falls back to `adb shell pm list packages -3` if scrcpy list_apps fails.
    """
    apps: list[tuple[str, str, bool]] = []
    if SCRCPY_SERVER_LOCAL.exists() and push_file(serial, str(SCRCPY_SERVER_LOCAL), SCRCPY_SERVER_REMOTE):
        ver = _detect_scrcpy_jar_version(SCRCPY_SERVER_LOCAL)
        r = run_adb(
            [
                "shell",
                f"CLASSPATH={SCRCPY_SERVER_REMOTE}",
                "app_process", "/", "com.genymobile.scrcpy.Server", ver,
                "list_apps=true",
                "cleanup=false",
            ],
            serial=serial,
            timeout=15.0,
        )
        if r and r.stdout:
            # scrcpy output format:
            #  * App Name                       com.example.pkg  (user app)
            #  - System App                     com.android.settings
            pat = re.compile(r"^\s*([*-])\s+(.+?)\s{2,}([A-Za-z0-9_.]+)\s*$")
            for line in r.stdout.splitlines():
                m = pat.match(line)
                if m:
                    is_user = m.group(1) == "*"
                    label = m.group(2).strip()
                    pkg = m.group(3).strip()
                    if pkg:
                        apps.append((label or pkg, pkg, is_user))
    if not apps:
        r = run_adb(["shell", "pm", "list", "packages", "-3"], serial=serial, timeout=10.0)
        if r and r.stdout:
            for line in r.stdout.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    pkg = line[len("package:"):].strip()
                    if pkg:
                        apps.append((pkg, pkg, True))
    apps.sort(key=lambda item: (0 if item[2] else 1, item[0].lower()))
    return apps


class ScrcpyHost:
    """Manages one scrcpy-server streaming session for Phone Mirror or App Continuity."""

    def __init__(
        self,
        serial: str,
        on_frame: Callable[[np.ndarray, int, int], None],
        on_error: Callable[[str], None] | None = None,
        on_device_meta: Callable[[str, int, int], None] | None = None,
        bitrate_mbps: int = 8,
        max_fps: int = 60,
        max_size: int = 1920,
        local_port: int = 27183,
        scid: int = 0x1A2B3C4D,
        new_display: str = "",
        start_app: str = "",
        app_title: str = "",
        vd_name: str = "",
        lock_orientation: bool = False,
    ) -> None:
        self._serial = serial
        self._on_frame = on_frame
        self._on_error = on_error
        self._on_meta = on_device_meta
        self._bitrate = max(1, bitrate_mbps) * 1_000_000
        self._max_fps = max(10, min(120, max_fps))
        self._max_size = 0 if max_size <= 0 else max(360, int(max_size))
        self._local_port = local_port
        self._scid = int(scid) & 0x7FFFFFFF
        self._new_display = new_display.strip()
        self._start_app = start_app.strip()
        self._app_title = app_title.strip()
        self._vd_name = vd_name.strip()
        self._lock_orientation = bool(lock_orientation)

        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._video_sock: socket.socket | None = None
        self._ctrl_sock: socket.socket | None = None
        self._ctrl_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.video_w: int = 1080
        self.video_h: int = 1920
        self.device_name: str = ""

    def start(self) -> None:
        if not SCRCPY_SERVER_LOCAL.exists():
            raise RuntimeError(f"缺少 scrcpy-server 文件：{SCRCPY_SERVER_LOCAL}")
        adb_exe = find_adb()
        if not adb_exe:
            raise RuntimeError("未检测到 adb，手机镜像模式需要 ADB（有线或无线调试）")

        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="scrcpy-host"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for s in (self._video_sock, self._ctrl_sock):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
        self._video_sock = None
        self._ctrl_sock = None
        proc, self._proc = self._proc, None
        if proc is not None:
            # Closing stdin sends instant EOF to the on-device shell watchdog so
            # scrcpy-server terminates cleanly and releases its VirtualDisplay!
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if self._new_display:
            # Belt-and-suspenders: ensure ONLY this scid's VirtualDisplay is cleaned up
            # (never kill sibling continuity windows or the main phone mirror!)
            kill_scrcpy_server(self._serial, scid=self._scid)
        remove_forward(self._serial, self._local_port)

    # ---- control injection (Android 3-button nav + touch + keyboard) --------
    def send_nav_back(self) -> None:
        self.send_keycode(AKEYCODE_BACK)

    def send_nav_home(self) -> None:
        self.send_keycode(AKEYCODE_HOME)

    def send_nav_recents(self) -> None:
        self.send_keycode(AKEYCODE_APP_SWITCH)

    def send_keycode(self, keycode: int, meta_state: int = 0) -> None:
        """Inject Android KeyEvent down + up (works in gesture nav & 3-button nav!)."""
        for action in (ACTION_DOWN, ACTION_UP):
            pkt = struct.pack(">BBiii", TYPE_INJECT_KEYCODE, action, keycode, 0, meta_state)
            self._send_ctrl(pkt)

    def send_text(self, text: str) -> None:
        if not text:
            return
        raw = text.encode("utf-8")
        pkt = struct.pack(">BI", TYPE_INJECT_TEXT, len(raw)) + raw
        self._send_ctrl(pkt)

    def send_start_app(self, app_name: str, force_restart: bool = True) -> None:
        """Launch an app on this scrcpy display via `TYPE_START_APP` (16).

        Prefixing `+` tells scrcpy-server to force-relaunch the app onto the
        virtual display so it picks up the virtual display's DPI/orientation.
        """
        pkg = app_name.strip()
        if not pkg:
            return
        if force_restart and not pkg.startswith(("+", "?")):
            pkg = "+" + pkg
        raw = pkg.encode("utf-8")[:255]
        pkt = struct.pack(">BB", TYPE_START_APP, len(raw)) + raw
        self._send_ctrl(pkt)
        log.info("scrcpy TYPE_START_APP sent: %s", pkg)

    def send_resize_display(self, width: int, height: int) -> None:
        """Dynamically resize the Android Virtual Display via `TYPE_RESIZE_DISPLAY` (21).

        Requires a `new_display` session; Android's VirtualDisplay.resize() triggers
        live onConfigurationChanged so resizable/tablet apps reflow without restarting!
        """
        if not self._new_display:
            return
        w = max(320, min(3840, (int(width) // 8) * 8))
        h = max(320, min(3840, (int(height) // 8) * 8))
        pkt = struct.pack(">BHH", TYPE_RESIZE_DISPLAY, w, h)
        self._send_ctrl(pkt)
        log.info("scrcpy TYPE_RESIZE_DISPLAY sent: %dx%d", w, h)

    def send_touch(self, action: int, nx: float, ny: float,
                   buttons: int = 1) -> None:
        """Inject touch at normalized (0..1, 0..1) coordinates."""
        px = max(0, min(self.video_w - 1, int(nx * self.video_w)))
        py = max(0, min(self.video_h - 1, int(ny * self.video_h)))
        pressure = 0xFFFF if action in (ACTION_DOWN, ACTION_MOVE) else 0
        # scrcpy v2+/v3+ INJECT_TOUCH_EVENT (32 bytes):
        # type(1) action(1) pointerId(8) x(4) y(4) w(2) h(2) pressure(2) actionBtn(4) buttons(4)
        pkt = struct.pack(
            ">BBQiiHHHII",
            TYPE_INJECT_TOUCH_EVENT,
            action,
            POINTER_ID_MOUSE,
            px,
            py,
            self.video_w,
            self.video_h,
            pressure,
            buttons,
            buttons if action != ACTION_UP else 0,
        )
        self._send_ctrl(pkt)

    def send_scroll(self, nx: float, ny: float, hscroll: float, vscroll: float) -> None:
        px = max(0, min(self.video_w - 1, int(nx * self.video_w)))
        py = max(0, min(self.video_h - 1, int(ny * self.video_h)))
        # scrcpy v2+/v3+ scroll uses fixed-point int16 (-1..1 -> -32768..32767)
        hs = max(-32768, min(32767, int(hscroll * 32767)))
        vs = max(-32768, min(32767, int(vscroll * 32767)))
        pkt = struct.pack(
            ">BiiHHhhI",
            TYPE_INJECT_SCROLL_EVENT,
            px,
            py,
            self.video_w,
            self.video_h,
            hs,
            vs,
            0,
        )
        self._send_ctrl(pkt)

    def _send_ctrl(self, pkt: bytes) -> None:
        with self._ctrl_lock:
            s = self._ctrl_sock
            if s is None:
                return
            try:
                s.sendall(pkt)
            except OSError as exc:
                log.debug("scrcpy ctrl send failed: %s", exc)

    # ---- main streaming loop ------------------------------------------------
    def _run(self) -> None:
        try:
            scid = self._scid
            # CRITICAL: Push to a per-scid jar path + cleanup=false so launching a
            # continuity window NEVER overwrites/truncates the jar currently mmapped
            # by the running main scrcpy-server process (which causes SIGBUS / socket closed)!
            remote_jar = f"/data/local/tmp/scrcpy-server_{scid:08x}.jar"
            if not push_file(self._serial, str(SCRCPY_SERVER_LOCAL), remote_jar):
                raise RuntimeError("adb push scrcpy-server 失败")

            socket_name = f"localabstract:scrcpy_{scid:08x}"
            if not setup_forward(self._serial, self._local_port, socket_name):
                raise RuntimeError("adb forward scrcpy 端口失败")

            ver = _detect_scrcpy_jar_version(SCRCPY_SERVER_LOCAL)
            adb_exe = find_adb()
            assert adb_exe is not None

            # Clean up any prior orphan instance occupying this exact scid ONLY
            if self._new_display:
                kill_scrcpy_server(self._serial, scid=scid)

            srv_args = [
                ver,
                f"scid={scid:08x}",
                "cleanup=false",
                "tunnel_forward=true",
                "audio=false",
                "control=true",
                "video_codec=h264",
                f"video_bit_rate={self._bitrate}",
                f"max_fps={self._max_fps}",
                f"max_size={self._max_size}",
                "send_device_meta=true",
                "send_stream_meta=true",
                "send_frame_meta=true",
            ]
            if self._new_display:
                # CRITICAL:
                # 1. `flex_display=true` is REQUIRED by scrcpy-server v5.2 for live
                #    TYPE_RESIZE_DISPLAY (21); without it NewDisplayCapture.requestResize()
                #    throws IllegalStateException("Cannot resize a non-flex display") and
                #    closes the socket immediately on window drag/maximize!
                # 2. Keep `vd_system_decorations=false` so Android SystemUI does NOT attach
                #    EdgeBackGestureHandler onto the VD (which breaks phone side-swipe back).
                srv_args.extend([
                    f"new_display={self._new_display}",
                    "flex_display=true",
                    "vd_destroy_content=true",
                    "vd_system_decorations=false",
                ])
                if self._vd_name:
                    srv_args.append(f"vd_name={self._vd_name}")
                if self._lock_orientation:
                    # Lock capture orientation to 0° so the virtual display is 100% controlled
                    # by the PC window's WxH dimensions (never rotated by phone gyroscope!).
                    srv_args.append("capture_orientation=@0")

            # Wrap scrcpy-server in an on-device POSIX sh watchdog:
            #  1. Instant self-destruct on stdin EOF (PC stop / crash / USB cable yank!)
            #  2. Instant self-destruct when Android App writes a newer ANDROID_KILL_VD_MARKER
            #  3. Removes ONLY its own per-scid jar & timestamp file on exit!
            joined_args = " ".join(srv_args)
            ts_file = f"/data/local/tmp/.sc_ts_{scid:08x}"
            shell_script = (
                f"KILL_FILE={ANDROID_KILL_VD_MARKER}; "
                f"TS_FILE={ts_file}; "
                f"JAR_FILE={remote_jar}; "
                "touch \"$TS_FILE\" 2>/dev/null; "
                f"CLASSPATH=\"$JAR_FILE\" app_process / com.genymobile.scrcpy.Server {joined_args} & "
                "PID=$!; "
                "( while kill -0 $PID 2>/dev/null; do "
                "if [ -f \"$KILL_FILE\" ] && [ \"$KILL_FILE\" -nt \"$TS_FILE\" ]; then "
                "kill -TERM $PID 2>/dev/null; sleep 0.3; kill -KILL $PID 2>/dev/null; "
                "break; fi; sleep 0.5; done ) & "
                "WPID=$!; "
                "cat >/dev/null 2>&1; "
                "kill -TERM $PID 2>/dev/null; sleep 0.25; kill -KILL $PID 2>/dev/null; "
                "kill -TERM $WPID 2>/dev/null; "
                "rm -f \"$TS_FILE\" \"$JAR_FILE\" 2>/dev/null; "
                "wait $PID 2>/dev/null"
            )
            cmd = [adb_exe, "-s", self._serial, "shell", shell_script]
            log.info(
                "Starting scrcpy-server v%s on %s (scid=%08x port=%d new_display=%r start_app=%r)",
                ver, self._serial, scid, self._local_port, self._new_display, self._start_app,
            )
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            threading.Thread(
                target=self._log_server, args=(self._proc,),
                daemon=True, name="scrcpy-srv-log",
            ).start()

            # Connect video socket, then control socket
            self._video_sock = self._connect_with_retry(self._local_port, expect_dummy=True)
            self._ctrl_sock = self._connect_with_retry(self._local_port, expect_dummy=False)
            # Clear connect timeout so an idle/static phone screen never times out!
            self._video_sock.settimeout(None)
            self._ctrl_sock.settimeout(5.0)

            # scrcpy v5+ stream opening:
            #   - 64 bytes device name (UTF-8, NUL-padded)
            #   - 4 bytes codec_id (writeVideoHeader: 'h264' / 'h265' / 'av1')
            # Dimensions arrive in 12-byte PACKET_FLAG_SESSION packets (bit 63 set).
            name_raw = self._recv_exact(self._video_sock, 64)
            self.device_name = self._app_title or name_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
            (codec_id,) = struct.unpack(">I", self._recv_exact(self._video_sock, 4))
            codec_name = "hevc" if codec_id == 0x68323635 else "h264"
            log.info("scrcpy connected: device=%r codec=%s (0x%08x)",
                     self.device_name, codec_name, codec_id)

            # In App Continuity mode, launch the requested app directly onto the new virtual display!
            if self._start_app:
                self.send_start_app(self._start_app, force_restart=False)

            ctx = av.CodecContext.create(codec_name, "r")
            ctx.thread_type = "SLICE"

            PACKET_FLAG_SESSION = 1 << 63
            PACKET_FLAG_CONFIG = 1 << 62

            config_buf = b""
            decoded_frames = 0
            decode_err_count = 0
            while not self._stop.is_set():
                # Every scrcpy v5+ video message begins with a 12-byte header:
                #  - Session Meta (bit 63 set): >III (flags, width, height), 0 payload bytes
                #  - Frame/Config (bit 63 clear): >QI (pts_flags, pkt_size), pkt_size payload bytes
                hdr = self._recv_exact(self._video_sock, 12)
                pts_flags, word2 = struct.unpack(">QI", hdr)
                if pts_flags & PACKET_FLAG_SESSION:
                    flags32, w, h = struct.unpack(">III", hdr)
                    self.video_w = max(1, min(8192, int(w)))
                    self.video_h = max(1, min(8192, int(h)))
                    log.info("scrcpy session meta: %dx%d (reset=%s)",
                             self.video_w, self.video_h, bool(flags32 & 1))
                    if flags32 & 1:
                        config_buf = b""
                        ctx = av.CodecContext.create(codec_name, "r")
                        ctx.thread_type = "SLICE"
                    if self._on_meta:
                        self._on_meta(self.device_name, self.video_w, self.video_h)
                    continue

                pkt_size = word2
                if pkt_size == 0 or pkt_size > 16 * 1024 * 1024:
                    continue
                payload = self._recv_exact(self._video_sock, pkt_size)
                is_config = bool(pts_flags & PACKET_FLAG_CONFIG)
                if is_config:
                    config_buf = payload
                    continue
                # Prepend cached SPS/PPS on IDR/first frame; decode directly without
                # ctx.parse() so single-frame MediaCodec AUs never stall in parser buffer.
                is_key = bool(pts_flags & (1 << 61))
                data = (config_buf + payload) if (config_buf and (decoded_frames == 0 or is_key)) else payload
                try:
                    pkt = av.Packet(data)
                    for frame in ctx.decode(pkt):
                        rgb = video_frame_to_rgb24(frame)
                        fh, fw = rgb.shape[0], rgb.shape[1]
                        decoded_frames += 1
                        if decoded_frames == 1:
                            log.info("scrcpy first video frame decoded: %dx%d", fw, fh)
                        if (fw, fh) != (self.video_w, self.video_h):
                            self.video_w, self.video_h = fw, fh
                            if self._on_meta:
                                self._on_meta(self.device_name, fw, fh)
                        self._on_frame(rgb, fw, fh)
                except Exception as dec_err:
                    decode_err_count += 1
                    if decode_err_count <= 5 or decode_err_count % 60 == 0:
                        log.warning("scrcpy decode/render frame err (#%d): %s", decode_err_count, dec_err)
        except Exception as exc:
            if not self._stop.is_set():
                log.error("scrcpy session failed: %s", exc)
                if self._on_error:
                    self._on_error(str(exc))
        finally:
            self.stop()

    def _connect_with_retry(self, port: int, expect_dummy: bool) -> socket.socket:
        deadline = time.monotonic() + 8.0
        last_err: Exception | None = None
        while time.monotonic() < deadline and not self._stop.is_set():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5.0)
            try:
                s.connect(("127.0.0.1", port))
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if expect_dummy:
                    dummy = s.recv(1)
                    if not dummy:
                        s.close()
                        time.sleep(0.15)
                        continue
                return s
            except OSError as exc:
                last_err = exc
                s.close()
                time.sleep(0.15)
        raise RuntimeError(f"连接 scrcpy-server 超时 ({last_err})")

    def _recv_exact(self, sock: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("scrcpy socket closed")
            buf.extend(chunk)
        return bytes(buf)

    @staticmethod
    def _log_server(proc: subprocess.Popen) -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            s = line.strip()
            if s:
                log.info("[scrcpy-server] %s", s)


class ScrcpyUhidKeyboard:
    """Zero-video `/dev/uhid` virtual USB HID keyboard on Android via scrcpy-server.

    Unlike `adb shell input keyevent` (which uses `VIRTUAL_KEYBOARD` deviceId=-1 and is
    bypassed by Chinese 3rd-party IMEs like Sogou/Baidu/Gboard/Honor IME, typing only raw
    English letters), UHID creates a genuine Linux kernel hardware keyboard (`/dev/input/eventX`),
    so Android's native 3rd-party Pinyin IME receives real physical keyboard events and
    displays its Pinyin candidate bar natively!
    """

    UHID_ID = 1

    def __init__(self, serial: str, local_port: int = 27186, scid: int = 0x1A2B3C50) -> None:
        self._serial = serial
        self._local_port = local_port
        self._scid = int(scid) & 0x7FFFFFFF
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._mod_mask: int = 0
        self._pressed_keys: list[int] = []

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._sock is not None and not self._stop.is_set()

    def start(self) -> None:
        if not self._serial or not SCRCPY_SERVER_LOCAL.exists() or not find_adb():
            return
        self._stop.clear()
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="scrcpy-uhid-kbd"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._ready.clear()
        with self._lock:
            s, self._sock = self._sock, None
            self._mod_mask = 0
            self._pressed_keys.clear()
        if s is not None:
            try:
                # Release any held keys and destroy the UHID device cleanly
                s.sendall(self._pack_input(0, []))
                s.sendall(struct.pack(">BH", TYPE_UHID_DESTROY, self.UHID_ID))
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
        kill_scrcpy_server(self._serial, scid=self._scid)
        remove_forward(self._serial, self._local_port)

    def send_key_event(self, vk_name: str, down: bool) -> bool:
        """Forward a Windows key press/release as a real 8-byte USB HID boot keyboard report."""
        if not self.is_ready:
            return False
        mod_bit = _VK_TO_HID_MODIFIER.get(vk_name)
        hid_key = _VK_TO_HID_KEY.get(vk_name)
        if mod_bit is None and hid_key is None:
            return False

        with self._lock:
            s = self._sock
            if s is None:
                return False
            changed = False
            if mod_bit is not None:
                new_mask = (self._mod_mask | mod_bit) if down else (self._mod_mask & ~mod_bit)
                if new_mask != self._mod_mask:
                    self._mod_mask = new_mask
                    changed = True
            elif hid_key is not None:
                if down:
                    if hid_key not in self._pressed_keys:
                        if len(self._pressed_keys) >= 6:
                            self._pressed_keys.pop(0)
                        self._pressed_keys.append(hid_key)
                        changed = True
                else:
                    if hid_key in self._pressed_keys:
                        self._pressed_keys.remove(hid_key)
                        changed = True
            if not changed:
                return True
            pkt = self._pack_input(self._mod_mask, self._pressed_keys)
            try:
                s.sendall(pkt)
                return True
            except OSError as exc:
                log.warning("UHID keyboard send failed: %s", exc)
                self._ready.clear()
                return False

    def has_pressed_keys(self) -> bool:
        with self._lock:
            return bool(self._mod_mask or self._pressed_keys)

    def release_key_if_pressed(self, vk_name: str) -> bool:
        """Release `vk_name` ONLY if it is currently pressed in our UHID state.

        Called unconditionally on key-UP even after focus has left Android so a
        key pressed right before blur/submit can NEVER remain stuck down!
        """
        mod_bit = _VK_TO_HID_MODIFIER.get(vk_name)
        hid_key = _VK_TO_HID_KEY.get(vk_name)
        if mod_bit is None and hid_key is None:
            return False
        with self._lock:
            changed = False
            if mod_bit is not None and (self._mod_mask & mod_bit):
                self._mod_mask &= ~mod_bit
                changed = True
            if hid_key is not None and hid_key in self._pressed_keys:
                self._pressed_keys.remove(hid_key)
                changed = True
            if not changed:
                return False
            s = self._sock
            if s is not None:
                try:
                    s.sendall(self._pack_input(self._mod_mask, self._pressed_keys))
                except OSError:
                    self._ready.clear()
            return True

    def release_all(self, force: bool = False) -> None:
        """Release all pressed keys/modifiers (e.g. when focus leaves or enters Android)."""
        with self._lock:
            if not force and not self._mod_mask and not self._pressed_keys:
                return
            self._mod_mask = 0
            self._pressed_keys.clear()
            s = self._sock
            if s is not None:
                try:
                    s.sendall(self._pack_input(0, []))
                except OSError:
                    pass

    @classmethod
    def _pack_create(cls, name: str = "ScreenConnect HID Keyboard") -> bytes:
        name_b = name.encode("utf-8")[:255]
        desc = _UHID_KEYBOARD_REPORT_DESC
        return (
            struct.pack(">BHHHB", TYPE_UHID_CREATE, cls.UHID_ID, 0x18D1, 0x4EE7, len(name_b))
            + name_b
            + struct.pack(">H", len(desc))
            + desc
        )

    @classmethod
    def _pack_input(cls, mod_mask: int, keys: list[int]) -> bytes:
        padded = (keys[:6] + [0, 0, 0, 0, 0, 0])[:6]
        report = bytes([mod_mask & 0xFF, 0, *padded])
        return struct.pack(">BHH", TYPE_UHID_INPUT, cls.UHID_ID, len(report)) + report

    def _run(self) -> None:
        try:
            scid = self._scid
            remote_jar = f"/data/local/tmp/scrcpy-server_{scid:08x}.jar"
            if not push_file(self._serial, str(SCRCPY_SERVER_LOCAL), remote_jar):
                log.warning("UHID keyboard: adb push failed")
                return
            socket_name = f"localabstract:scrcpy_{scid:08x}"
            if not setup_forward(self._serial, self._local_port, socket_name):
                log.warning("UHID keyboard: adb forward failed")
                return
            ver = _detect_scrcpy_jar_version(SCRCPY_SERVER_LOCAL)
            adb_exe = find_adb()
            if not adb_exe:
                return
            kill_scrcpy_server(self._serial, scid=scid)

            srv_args = " ".join([
                ver,
                f"scid={scid:08x}",
                "cleanup=false",
                "tunnel_forward=true",
                "video=false",
                "audio=false",
                "control=true",
                "send_device_meta=false",
                "send_dummy_byte=true",
            ])
            shell_script = (
                f"JAR_FILE={remote_jar}; "
                f"CLASSPATH=\"$JAR_FILE\" app_process / com.genymobile.scrcpy.Server {srv_args} & "
                "PID=$!; "
                "cat >/dev/null 2>&1; "
                "kill -TERM $PID 2>/dev/null; sleep 0.2; kill -KILL $PID 2>/dev/null; "
                "rm -f \"$JAR_FILE\" 2>/dev/null; "
                "wait $PID 2>/dev/null"
            )
            self._proc = subprocess.Popen(
                [adb_exe, "-s", self._serial, "shell", shell_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            threading.Thread(
                target=ScrcpyHost._log_server, args=(self._proc,),
                daemon=True, name="scrcpy-uhid-log",
            ).start()

            # Connect single control socket (expects 1 dummy byte)
            deadline = time.monotonic() + 6.0
            sock: socket.socket | None = None
            while time.monotonic() < deadline and not self._stop.is_set():
                cand = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                cand.settimeout(3.0)
                try:
                    cand.connect(("127.0.0.1", self._local_port))
                    cand.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    if cand.recv(1):
                        cand.settimeout(None)
                        sock = cand
                        break
                    cand.close()
                except OSError:
                    cand.close()
                time.sleep(0.15)
            if sock is None or self._stop.is_set():
                return

            sock.sendall(self._pack_create())
            with self._lock:
                self._sock = sock
            self._ready.set()
            log.info("UHID hardware keyboard active on %s (scid=%08x, port=%d)",
                     self._serial, scid, self._local_port)

            # Keep reading device messages (e.g. UHID output/LED feedback) until closed
            while not self._stop.is_set():
                try:
                    data = sock.recv(256)
                    if not data:
                        break
                except OSError:
                    break
        except Exception as exc:
            if not self._stop.is_set():
                log.warning("UHID keyboard stopped: %s", exc)
        finally:
            self._ready.clear()
