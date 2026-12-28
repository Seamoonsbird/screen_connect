"""Main Fluent window: 5-mode lifecycle, RDP & Moonlight dual-protocol streaming,
Phone Mirror (scrcpy) window, Share mode floating windows & IME, global clipboard
sync, multi-port ADB reverse, and Android auto-rotation -> VDD synchronous rotation.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import replace

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
from qfluentwidgets import FluentIcon, FluentWindow, InfoBar

from adb import (
    connect_wireless,
    get_device_screen_state,
    get_foreground_package,
    list_devices,
    remove_all_reverse,
    setup_reverse_ports,
)
from clipboard_sync import ClipboardSyncManager
from config import Settings
from input.injector import (
    PenInjector,
    is_admin,
    relaunch_as_admin,
    send_key,
    send_mouse_wheel,
)
from input.keyboard_capture import KeyboardMonitor
from input.mouse_capture import MouseMonitor
from models import (
    Mode,
    StreamProtocol,
    compute_aspect_dimensions,
    compute_tier_dimensions,
    compute_tier_scale,
    tier_short_edge,
)
from streaming import MoonlightHostManager, RdpHostManager
from streaming.app_pad import AppPad
from transport.server import WsServer
from virtual_display import VirtualDisplaySession
from .ime_proxy import WindowsImeProxyWindow
from .pages import ConnPage, SettingsPage, StatsPage
from .phone_mirror_window import PhoneMirrorWindow
from .share_controller import ShareController

log = logging.getLogger("screenconnect.ui")


class _UiRelay(QObject):
    share_error = Signal(str)
    ime_proxy_toggle = Signal(bool, str)
    wireless_adb_done = Signal(bool, str)
    continuity_app_detected = Signal(str, str)  # (serial, package_or_empty)
    pad_changed = Signal(object, str, str)
    adb_screen_state = Signal(bool, bool)       # (locked, screen_on) fallback poll


class MainWindow(FluentWindow):
    _usb_updated = Signal(object)
    _host_failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.settings = Settings.load()
        if self.settings.phone_mirror_source == "app_cast":
            self.settings.phone_mirror_source = "scrcpy"
            self.settings.save()
        self.host = WsServer(port=self.settings.tablet_port)
        self.rdp_host = RdpHostManager(self.settings)
        self.moonlight_host = MoonlightHostManager(self.settings)

        self.mouse = MouseMonitor(self._on_mouse_event)
        self.keyboard = KeyboardMonitor(self._on_key_event)

        self._relay = _UiRelay()
        self._relay.share_error.connect(self._show_share_error)
        self._relay.ime_proxy_toggle.connect(self._toggle_ime_proxy)
        self._relay.wireless_adb_done.connect(self._on_wireless_adb_done)
        self._relay.continuity_app_detected.connect(self._on_continuity_app_detected)
        self._relay.pad_changed.connect(self._on_pad_changed)
        self._pad: AppPad | None = None
        self._relay.adb_screen_state.connect(self._on_device_screen_state)

        self.share = ShareController(
            self.host,
            self.mouse,
            self.settings,
            on_error=self._relay.share_error.emit,
            on_ime_proxy_toggle=self._relay.ime_proxy_toggle.emit,
            get_adb_serial=lambda: self._usb_serial,
            get_ime_proxy_hwnd=lambda: int(self._ime_proxy.winId()) if self._ime_proxy.isVisible() else 0,
        )
        self.clipboard = ClipboardSyncManager(
            self.host.send_json,
            on_event=self._on_clipboard_event,
        )
        self._ime_proxy = WindowsImeProxyWindow(
            on_commit_text=self._on_ime_commit_text,
            on_special_key=self._on_ime_special_key,
        )
        self._phone_win = PhoneMirrorWindow(
            always_on_top=self.settings.phone_mirror_always_on_top
        )
        self._phone_win.closed_by_user.connect(self._on_phone_window_closed)
        self._phone_win.pad_size_changed.connect(self._on_pad_size)
        self._phone_win.pad_failed.connect(self._on_pad_failure)
        self._phone_win.open_in_new_window.connect(self._on_open_foreground_app_new_window)
        self._phone_win.source_switch_requested.connect(self._on_phone_source_switch)
        self._phone_win.input_activity.connect(self._on_phone_input_activity)

        # Up to 2 independent App Continuity virtual-display child windows
        # (+ 1 main phone mirror = 3 concurrent apps total, matching Huawei multi-window).
        self._continuity_slot_specs: tuple[tuple[int, int, str], ...] = (
            (0x1A2B3C4E, 27184, "ScreenConnect-App1"),
            (0x1A2B3C4F, 27185, "ScreenConnect-App2"),
        )
        self._continuity_slots: dict[int, PhoneMirrorWindow] = {}
        self._continuity_busy = False

        self._connected = False
        self._host_started = False
        self._usb_serial: str | None = None
        self._usb_busy = False
        self._phone_locked = False
        self._phone_screen_on = True
        self._last_ws_screen_state_ts = 0.0
        self._adb_lock_poll_busy = False
        self._mode: Mode = Mode.CLOSED
        self._tablet_w: int = 0
        self._tablet_h: int = 0
        self._tablet_rotation: int = 0
        self._pen_injector: PenInjector | None = None

        # Extend mode Parsec VDD session
        self._vdd: VirtualDisplaySession | None = None
        self._vdd_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._vdd_device_name: str = ""
        self._vdd_monitor: int = -1

        # Stats bookkeeping
        self._tablet_stats: dict = {}
        self._device_name = "Android"
        self._input_counts = {
            "mouse": 0,
            "keyboard": 0,
            "touch": 0,
            "pen": 0,
            "clipboard": 0,
        }
        self._input_window = (time.monotonic(), dict(self._input_counts))
        self._tray = None

        from .app_icon import get_app_icon
        self.setWindowTitle("ScreenConnect · 多屏协同")
        self.setWindowIcon(get_app_icon())
        self.resize(540, 780)

        # Pages
        self.conn_page = ConnPage(self)
        self.conn_page.setObjectName("conn")
        self.stats_page = StatsPage(self)
        self.stats_page.setObjectName("stats")
        self.settings_page = SettingsPage(self)
        self.settings_page.setObjectName("settings")
        self.addSubInterface(self.conn_page, FluentIcon.CONNECT, "设备连接")
        self.addSubInterface(self.stats_page, FluentIcon.VIEW, "统计")
        self.addSubInterface(self.settings_page, FluentIcon.SETTING, "设置")
        self.navigationInterface.setCurrentItem("conn")
        self._refresh_protocol_badge()

        # Signals
        self.host.tablet_connected.connect(self._on_connected)
        self.host.tablet_disconnected.connect(self._on_disconnected)
        self._usb_updated.connect(self._apply_usb_result)
        self._host_failed.connect(self._on_disconnected)
        self.host.input_events.connect(self._on_tablet_input)
        self.host.key_event.connect(self._on_tablet_key)
        self.host.wheel_event.connect(self._on_tablet_wheel)
        self.host.stats.connect(self._on_stats)
        self.host.mode_changed.connect(self._on_tablet_mode)
        self.host.rotate_reported.connect(self._on_tablet_rotate)
        self.host.clipboard_reported.connect(self._on_tablet_clipboard)
        self.host.clipboard_acked.connect(self.clipboard.on_remote_ack)
        self.host.focus_reported.connect(self.share.on_android_focus)
        self.host.share_win_input.connect(self._on_share_win_input)
        self.host.pad_event.connect(self._on_pad_event)
        self.host.stream_params_updated.connect(self._on_tablet_stream_params)
        self.host.moonlight_pin_reported.connect(self._on_tablet_moonlight_pin)
        self.host.phone_frame_received.connect(self._phone_win.feed_android_cast_frame)
        self.host.phone_cast_state.connect(self._on_phone_cast_state)
        self.host.phone_cast_requested.connect(self._on_phone_source_switch)
        self.host.inject_fallback.connect(self.share.handle_inject_fallback)
        self.host.cleanup_android_vd.connect(self._on_cleanup_android_vd)
        self.host.screen_state_reported.connect(self._on_ws_screen_state)

        # Gentle ADB lockscreen poll fallback (only runs in phone_mirror when WS isn't reporting)
        self._lock_poll_timer = QTimer(self)
        self._lock_poll_timer.setInterval(1800)
        self._lock_poll_timer.timeout.connect(self._poll_phone_lock_via_adb)
        self._lock_poll_timer.start()

        # Periodic USB/ADB poll
        self._usb_timer = QTimer(self)
        self._usb_timer.setInterval(4000)
        self._usb_timer.timeout.connect(self._refresh_usb)
        self._usb_timer.start()

        # Periodic stats refresh
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(1000)
        self._stats_timer.timeout.connect(self._feed_stats)
        self._stats_timer.start()

        self.connect_tablet()
        self._refresh_usb()
        self._detect_leftover_vdd()
        QTimer.singleShot(350, self._check_admin_privilege)

    # ---- startup checks -----------------------------------------------------
    def _check_admin_privilege(self) -> None:
        """Prompt user to elevate via UAC when not running as Administrator.

        Without Administrator privileges, Windows 11 blocks CreateSyntheticPointerDevice
        (PT_TOUCH / PT_PEN) and UIPI restricts InjectTouchInput when ScreenConnect
        loses focus or touches elevated/system windows.
        """
        if not self.isVisible() or is_admin():
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("建议以管理员权限运行")
        box.setText("当前未以管理员身份运行，触控与手写笔注入在后台/失焦时会受限。")
        box.setInformativeText(
            "由于 Windows 11 安全机制（UIPI）：\n"
            "• 普通权限下无法创建全局虚拟触摸屏与 Windows Ink 触控笔设备（CreateSyntheticPointerDevice）；\n"
            "• 当 ScreenConnect 失去焦点、最小化，或触控系统任务栏/高权限窗口时，模拟触摸屏注入会被系统拦截。\n\n"
            "是否立即以管理员身份重启 ScreenConnect？"
        )
        elevate_btn = box.addButton("以管理员身份重启（推荐）", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("继续普通权限运行", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(elevate_btn)
        box.exec()
        if box.clickedButton() is elevate_btn:
            if relaunch_as_admin():
                self.quit_app()
            else:
                InfoBar.warning(
                    "提权已取消",
                    "未获得管理员权限，将继续以普通权限运行（后台/高权限窗口触控可能失效）。",
                    duration=5000,
                    parent=self,
                )

    def _detect_leftover_vdd(self) -> None:
        try:
            from virtual_display import device
            leftovers = device.attached_vdd_displays()
        except Exception:
            return
        if not leftovers:
            return
        desc = "、".join(f"{d.device}({d.width}x{d.height})" for d in leftovers[:4])
        InfoBar.warning(
            "检测到残留虚拟屏",
            f"检测到 {len(leftovers)} 个残留虚拟显示器（{desc}），可在「虚拟屏驱动」卡片强制关闭。",
            duration=7000,
            parent=self,
        )

    def _refresh_protocol_badge(self) -> None:
        detail = (
            self.settings.rdp_backend
            if self.settings.protocol == StreamProtocol.RDP.value
            else "Sunshine/Apollo"
        )
        self.conn_page.set_protocol_badge(self.settings.protocol, detail)

    # ---- 5-mode state machine -----------------------------------------------
    def on_ui_mode_selected(self, mode: Mode) -> None:
        self.set_mode(mode)

    def set_mode(self, mode: Mode) -> None:
        if mode == self._mode:
            return
        log.info("mode transition: %s -> %s", self._mode.value, mode.value)
        prev = self._mode

        # 1. Tear down previous mode cleanly
        if prev in (Mode.PHONE_MIRROR, Mode.SHARE):
            self._close_all_continuity_windows()
            self._stop_phone_window()
        if prev in (Mode.PC_MIRROR, Mode.EXTEND):
            self._stop_stream_hosts()
        if prev == Mode.EXTEND:
            self._leave_extend()
        if prev == Mode.SHARE:
            self.share.leave()

        self._mode = mode

        # 2. Global bidirectional clipboard sync: active in ALL modes except CLOSED
        self.clipboard.set_enabled(self._connected and mode != Mode.CLOSED)

        # 3. Enter new mode
        stream_info: dict | None = None
        try:
            if mode == Mode.PHONE_MIRROR:
                self._enter_phone_mirror()
            elif mode == Mode.PC_MIRROR:
                stream_info = self._start_pc_stream_for_mirror()
            elif mode == Mode.EXTEND:
                self._enter_extend()
                stream_info = self._start_pc_stream_for_extend()
            elif mode == Mode.SHARE:
                self._enter_share()
        except Exception as exc:
            log.error("enter mode %s failed: %s", mode.value, exc)
            InfoBar.error("模式切换失败", str(exc), duration=5000, parent=self)
            if self._connected:
                self.host.send_json({"t": "error", "msg": f"模式切换失败: {exc}"})
            # Clean fallback to CLOSED
            self._stop_stream_hosts()
            self._leave_extend()
            self.share.leave()
            self._phone_win.stop_mirror()
            self._mode = Mode.CLOSED
            self.conn_page.select_mode(Mode.CLOSED.value)
            self.clipboard.set_enabled(False)

        self.stats_page.set_mode(self._mode.value)
        is_running = self._mode != Mode.CLOSED
        self.conn_page.set_running_locked(is_running, self._mode)
        self.settings_page.set_running_locked(is_running)
        self._push_mode_and_stream_config(stream_info)
        if self._mode == Mode.SHARE:
            # Ensure Android has received config(mode="share") BEFORE floating windows & frames push!
            QTimer.singleShot(250, self.share.force_window_refresh)

    def _push_mode_and_stream_config(self, stream_info: dict | None = None) -> None:
        if not self._connected:
            return
        cfg = {
            "t": "config",
            "mode": self._mode.value,
            **self.settings.to_wire_params(),
        }
        if stream_info:
            cfg["stream"] = stream_info
            cfg["w"] = stream_info.get("w")
            cfg["h"] = stream_info.get("h")
        self.host.send_json(cfg)

    # ---- Phone Mirror (scrcpy + Android native MediaProjection + Continuity) ----
    def _resolve_phone_mirror_max_size(self) -> int:
        """Main Android->PC mirror window: effective short edge = min(device_res, setting_tier).
        Returns scrcpy/MediaProjection max_size (long edge), or 0 for native full device res."""
        tier = self.settings.phone_mirror_resolution
        target_short = tier_short_edge(tier)
        if target_short <= 0:
            return 0  # native = full Android device resolution (never upscales!)
        ref_w = self._tablet_w or 1080
        ref_h = self._tablet_h or 1920
        dev_short = min(ref_w, ref_h)
        if target_short >= dev_short:
            return 0  # capped at Android device's real physical resolution
        w, h = compute_tier_dimensions(tier, ref_w, ref_h, allow_upscale=False)
        return max(w, h)

    def _resolve_continuity_display(self) -> tuple[str, int]:
        """App Continuity child window: uses Android->PC setting tier DIRECTLY
        (MAY EXCEED physical Android screen resolution!), aspect adapts to PC window."""
        s = self.settings
        tier = s.phone_mirror_resolution or "1080p"
        dev_short = min(self._tablet_w, self._tablet_h) if (self._tablet_w > 0 and self._tablet_h > 0) else 1080
        short_target = tier_short_edge(tier) or dev_short
        if not s.app_cast_tablet_mode:
            aspect = "9:16"
            w, h = compute_aspect_dimensions(tier if tier != "native" else f"{short_target}p", aspect)
            if tier == "native":
                w = (short_target // 8) * 8
                h = (int(round(short_target * 16 / 9)) // 8) * 8
            dpi = max(160, min(560, int(round(min(w, h) * 160 / 411))))
            return f"{w}x{h}/{dpi}", min(w, h)
        # Tablet mode enabled: start in 16:9 landscape with tablet sw>=640dp DPI
        if tier == "native":
            h = (short_target // 8) * 8
            w = (int(round(short_target * 16 / 9)) // 8) * 8
        else:
            w, h = compute_aspect_dimensions(tier, "16:9")
        short = min(w, h)
        dpi = max(120, min(320, int(short * 160 / 640)))
        return f"{w}x{h}/{dpi}", short

    def _resolve_pc_to_android_scale_and_fps(
        self,
        source_w: int,
        source_h: int,
        source_hz: int = 60,
    ) -> tuple[float, int]:
        """Compute exact PC->Android stream scale & FPS:
          - resolution = min(android_device_res, setting_tier, source_screen_res)
          - fps        = min(setting_fps, source_screen_hz)
        """
        src_short = min(source_w, source_h)
        candidates: list[int] = [src_short] if src_short > 0 else []
        if self._tablet_w > 0 and self._tablet_h > 0:
            candidates.append(min(self._tablet_w, self._tablet_h))
        tier_px = tier_short_edge(self.settings.resolution_tier)
        if tier_px > 0:
            candidates.append(tier_px)
        eff_short = min(candidates) if candidates else src_short
        scale = max(0.15, min(1.0, eff_short / float(max(1, src_short)))) if src_short > 0 else 1.0
        eff_fps = max(15, min(120, int(self.settings.fps), max(15, int(source_hz or 60))))
        return scale, eff_fps

    def _close_all_continuity_windows(self) -> None:
        """Stop and close all active App Continuity child virtual-display windows."""
        for slot, win in list(self._continuity_slots.items()):
            self._continuity_slots.pop(slot, None)
            try:
                win.blockSignals(True)
                win.stop_mirror()
                win.close()
                win.deleteLater()
            except Exception:
                pass

    def _on_continuity_child_closed(self, win: PhoneMirrorWindow) -> None:
        for slot, existing in list(self._continuity_slots.items()):
            if existing is win:
                self._continuity_slots.pop(slot, None)
                log.info("continuity child slot %d closed (%s)", slot, win.app_package)
                break
        win.deleteLater()

    def _on_open_foreground_app_new_window(self) -> None:
        """Triggered by '↗ 新窗口打开' in PhoneMirrorWindow top bar: detect foreground app on
        Display 0 and launch it in an independent gyroscope-free Android Virtual Display."""
        if self._continuity_busy:
            return
        if len(self._continuity_slots) >= len(self._continuity_slot_specs):
            InfoBar.warning(
                "已达同时流转上限",
                "最多同时运行 3 个窗口（1 个主投屏 + 2 个独立流转窗口），请先关闭一个流转窗口。",
                duration=4000,
                parent=self,
            )
            return
        serial = self._usb_serial
        if not serial:
            serials = list_devices()
            serial = serials[0] if serials else None
            self._usb_serial = serial
        if not serial:
            InfoBar.warning("未检测到 ADB 设备", "新窗口流转需要已连接的 ADB 设备。", duration=3000, parent=self)
            return

        self._continuity_busy = True
        self._phone_win.set_new_window_busy(True)

        def work() -> None:
            pkg = get_foreground_package(serial) or ""
            self._relay.continuity_app_detected.emit(serial, pkg)

        threading.Thread(target=work, daemon=True, name="continuity-detect-fg").start()

    def _on_continuity_app_detected(self, serial: str, pkg: str) -> None:
        self._continuity_busy = False
        self._phone_win.set_new_window_busy(False)
        if not pkg:
            InfoBar.info(
                "未检测到前台应用",
                "安卓设备当前停留在桌面或锁屏，请先打开要流转的应用后再点击「↗ 新窗口打开」。",
                duration=3500,
                parent=self,
            )
            return

        # If this exact app is already open in a continuity window, bring it to front
        for existing in self._continuity_slots.values():
            if existing.app_package == pkg:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                InfoBar.info("应用已在流转中", f"{pkg} 已在独立窗口运行。", duration=2500, parent=self)
                return

        free_slot = next(
            (idx for idx in range(len(self._continuity_slot_specs)) if idx not in self._continuity_slots),
            None,
        )
        if free_slot is None:
            InfoBar.warning(
                "已达同时流转上限",
                "最多同时运行 3 个窗口（含主投屏），请先关闭一个流转窗口。",
                duration=4000,
                parent=self,
            )
            return

        scid, port, vd_name = self._continuity_slot_specs[free_slot]
        vd_spec, short_edge = self._resolve_continuity_display()
        start_arg = ("+" + pkg) if self.settings.app_cast_force_relaunch else pkg
        short_label = pkg.rsplit(".", 1)[-1] or pkg

        child = PhoneMirrorWindow(
            always_on_top=self.settings.phone_mirror_always_on_top,
            is_child=True,
        )
        child.child_closed.connect(self._on_continuity_child_closed)
        child.input_activity.connect(self._on_phone_input_activity)

        # Cascade window position cleanly beside the main PhoneMirrorWindow
        base_pos = self._phone_win.pos()
        offset_x = self._phone_win.width() + 18 + free_slot * 48
        offset_y = free_slot * 36
        child.move(base_pos.x() + offset_x, base_pos.y() + offset_y)

        self._continuity_slots[free_slot] = child
        child.start_mirror(
            serial=serial,
            bitrate_mbps=self.settings.phone_mirror_bitrate_mbps,
            max_fps=self.settings.phone_mirror_max_fps,
            max_size=0,
            source_tag="app_cast",
            local_port=port,
            scid=scid,
            new_display=vd_spec,
            start_app=start_arg,
            app_title=short_label,
            app_package=pkg,
            vd_name=vd_name,
            lock_orientation=True,
            follow_window_aspect=True,
            target_short_edge=short_edge,
        )
        # Return physical phone Display 0 to Home so the app stays exclusively in its PC window
        QTimer.singleShot(450, self._phone_win.send_home_on_device)
        InfoBar.success(
            "已在新窗口打开",
            f"「{short_label}」已流转到独立虚拟屏（当前 {1 + len(self._continuity_slots)}/3 窗口，拖拽边缘可自由调整比例）",
            duration=3500,
            parent=self,
        )

    def _enter_phone_mirror(self, force_source: str | None = None) -> None:
        source = force_source or self.settings.phone_mirror_source or "scrcpy"
        if source == "app_cast":
            source = "scrcpy"
        if source != "android_cast" and not self._usb_serial:
            serials = list_devices()
            if serials:
                self._usb_serial = serials[0]

        if source == "android_cast" or (source == "auto" and not self._usb_serial):
            if not self._connected:
                raise RuntimeError("安卓原生投屏（选择应用投屏）需要先连接安卓设备 App")
            self._close_all_continuity_windows()
            max_sz = self._resolve_phone_mirror_max_size() or max(self._tablet_w, self._tablet_h, 1920)
            self._phone_win.start_android_cast(
                self.host.send_json, max_fps=self.settings.phone_mirror_max_fps
            )
            self._phone_win.set_device_lock_state(self._phone_locked, self._phone_screen_on)
            self.host.send_json({
                "t": "phone_cast",
                "action": "start",
                "bitrateMbps": self.settings.phone_mirror_bitrate_mbps,
                "maxFps": self.settings.phone_mirror_max_fps,
                "maxSize": max_sz,
            })
            return

        if not self._usb_serial:
            raise RuntimeError(
                "scrcpy 模式需要已授权的 ADB 设备（USB 或无线调试 ADB）；"
                "或切换为「安卓应用投屏」以无线免 ADB 使用。"
            )
        if self._connected:
            self.host.send_json({"t": "phone_cast", "action": "stop"})

        self._phone_win.start_mirror(
            serial=self._usb_serial,
            bitrate_mbps=self.settings.phone_mirror_bitrate_mbps,
            max_fps=self.settings.phone_mirror_max_fps,
            max_size=self._resolve_phone_mirror_max_size(),
            source_tag="scrcpy",
            local_port=27183,
            scid=0x1A2B3C4D,
        )
        self._phone_win.set_device_lock_state(self._phone_locked, self._phone_screen_on)

    def _on_ws_screen_state(self, locked: bool, screen_on: bool) -> None:
        self._last_ws_screen_state_ts = time.monotonic()
        self._on_device_screen_state(locked, screen_on)

    def _on_device_screen_state(self, locked: bool, screen_on: bool) -> None:
        self._phone_locked = locked
        self._phone_screen_on = screen_on
        if self._phone_win.active_source:
            self._phone_win.set_device_lock_state(locked, screen_on)

    def _poll_phone_lock_via_adb(self) -> None:
        """Pure-ADB lockscreen fallback when Phone Mirror is active without fresh WS events."""
        if self._mode != Mode.PHONE_MIRROR or self._adb_lock_poll_busy:
            return
        if self._connected and (time.monotonic() - self._last_ws_screen_state_ts) < 12.0:
            return
        serial = self._usb_serial
        if not serial:
            return
        self._adb_lock_poll_busy = True

        def work() -> None:
            try:
                st = get_device_screen_state(serial)
                if st is not None:
                    self._relay.adb_screen_state.emit(st[0], st[1])
            finally:
                self._adb_lock_poll_busy = False

        threading.Thread(target=work, daemon=True, name="adb-lock-poll").start()

    def toggle_app_pad(self) -> None:
        if self._mode != Mode.SHARE or not self._connected:
            return
        if self._pad is not None:
            self._stop_phone_window()
            return
        if self._phone_win.active_source:
            return
        devices = list_devices()
        if len(devices) != 1:
            InfoBar.warning("需要一台已授权的 ADB 设备", "请连接目标设备并断开其他调试设备。",
                            duration=4500, parent=self)
            return
        self._pad = AppPad(devices[0], self._relay.pad_changed.emit)
        self.conn_page.set_pad_active(True)
        self._pad.start()

    def _on_pad_changed(self, pad: AppPad, state: str, message: str) -> None:
        if self._pad is not pad:
            return  # Late result from a cancelled transfer.
        if state == "error":
            self._on_pad_failure(message)
        elif state == "open":
            w, h = compute_tier_dimensions(self.settings.phone_mirror_resolution,
                                           self._tablet_w, self._tablet_h)
            pad.size = (w, h)
            dpi = max(120, min(480, round(min(w, h) * 160 / (640 if w >= h else 411))))
            try:
                self._phone_win.start_mirror(
                    serial=pad.serial, source_tag="app_cast", max_size=0,
                    bitrate_mbps=self.settings.phone_mirror_bitrate_mbps,
                    max_fps=self.settings.phone_mirror_max_fps,
                    scid=0x1A2B3C51, local_port=27187, vd_name=pad.name,
                    new_display=f"{w}x{h}/{dpi}", preserve_task=True,
                    app_package=pad.task.package, app_title=pad.task.package.split(".")[-1],
                    lock_orientation=True, follow_window_aspect=True, target_short_edge=min(w, h),
                )
            except Exception as exc:
                self._on_pad_failure(str(exc))
        elif state == "ready":
            self._publish_pad()

    def _on_pad_failure(self, message: str) -> None:
        if self._pad is not None:
            self._stop_phone_window()
            InfoBar.error("应用移入失败", message, duration=5500, parent=self)

    def _on_pad_size(self, w: int, h: int) -> None:
        pad = self._pad
        if pad is not None and pad.size != (w, h):
            pad.send({"session": pad.token, "phase": "cancel"})
            self._phone_win.set_pad_cursor(None)
            pad.size = (w, h)
            self._publish_pad()

    def _publish_pad(self) -> None:
        pad = self._pad
        if pad is not None and pad.ready:
            self.host.send_json({"t": "pad_session", "id": pad.token,
                                 "name": pad.task.package.split(".")[-1],
                                 "w": pad.size[0], "h": pad.size[1]})

    def _on_pad_event(self, data: dict) -> None:
        pad = self._pad
        if not pad or not pad.ready or data.get("session") != pad.token:
            return
        if data["t"] == "pad_return":
            self._stop_phone_window()
        elif pad.send(data):
            point = None
            if data["phase"] in ("down", "move", "hover"):
                point = (min(1, max(0, data["x"])), min(1, max(0, data["y"])))
                self._input_counts["touch" if data["tool"] == "finger" else "pen"] += 1
            self._phone_win.set_pad_cursor(point)

    def _stop_phone_window(self, *, notify: bool = True) -> None:
        pad, self._pad = self._pad, None
        if pad is not None:
            if self._connected:
                self.host.send_json({"t": "pad_session", "id": None})
            pad.stop()
            self.conn_page.set_pad_active(False)
        if notify and self._connected and self._phone_win.active_source == "android_cast":
            self.host.send_json({"t": "phone_cast", "action": "stop"})
        self._phone_win.stop_mirror()
        self._phone_win.hide()
        self.conn_page.set_share_cast_active(False)

    def toggle_share_cast(self) -> None:
        if self._mode != Mode.SHARE or not self._connected:
            return
        if self._phone_win.active_source:
            self._stop_phone_window()
        else:
            self._on_phone_source_switch("android_cast")

    def _on_phone_cast_state(self, data: dict) -> None:
        self._phone_win.on_android_cast_state(data)
        if (self._mode == Mode.SHARE and self._phone_win.active_source == "android_cast"
                and data.get("state") in ("denied", "stopped", "error")):
            self._stop_phone_window(notify=False)
            if data.get("msg"):
                InfoBar.warning("安卓投屏", str(data["msg"]), duration=4000, parent=self)

    def _on_phone_source_switch(self, source: str) -> None:
        if self._mode == Mode.SHARE:
            if self._pad is not None:
                return
            # Keep this app on the physical Android display. Never move it
            # to a scrcpy virtual display or change standalone mirror settings.
            if source == "android_cast" and self._connected and not self._phone_win.active_source:
                try:
                    self._enter_phone_mirror(force_source="android_cast")
                    self.conn_page.set_share_cast_active(True)
                except Exception as exc:
                    self._stop_phone_window()
                    InfoBar.error("安卓投屏失败", str(exc), duration=4500, parent=self)
            return
        if source == "app_cast":
            source = "scrcpy"
        if source not in ("scrcpy", "android_cast", "auto"):
            return
        self.settings.phone_mirror_source = source
        self.settings.save()
        self.settings_page.load_from_settings(self.settings)
        self.conn_page.sync_protocol_controls(self.settings.protocol, source)
        if self._connected:
            self.host.send_json({"t": "stream_params", **self.settings.to_wire_params()})
        if self._mode == Mode.PHONE_MIRROR:
            try:
                self._enter_phone_mirror(force_source=source)
            except Exception as exc:
                InfoBar.error("切换投屏方式失败", str(exc), duration=4500, parent=self)

    def on_home_pc_protocol_selected(self, protocol: str) -> None:
        if protocol not in (StreamProtocol.RDP.value, StreamProtocol.MOONLIGHT.value):
            return
        if self.settings.protocol == protocol:
            return
        self.settings.protocol = protocol
        self.settings.save()
        self.settings_page.load_from_settings(self.settings)
        self.on_settings_applied()

    def on_home_phone_protocol_selected(self, source: str) -> None:
        self._on_phone_source_switch(source)

    def _on_phone_window_closed(self) -> None:
        if self._mode == Mode.SHARE:
            self._stop_phone_window()
        elif self._mode == Mode.PHONE_MIRROR:
            self.conn_page.select_mode(Mode.CLOSED.value)
            self.set_mode(Mode.CLOSED)

    def _on_cleanup_android_vd(self) -> None:
        """Force-close ALL Android virtual displays (scrcpy-server) on request from Android."""
        self._close_all_continuity_windows()
        if self._mode == Mode.PHONE_MIRROR:
            self.conn_page.select_mode(Mode.CLOSED.value)
            self.set_mode(Mode.CLOSED)
        else:
            self._stop_phone_window()
        serial = self._usb_serial
        if not serial:
            serials = list_devices()
            serial = serials[0] if serials else None
        if serial:
            from streaming.scrcpy_host import kill_scrcpy_server
            threading.Thread(
                target=kill_scrcpy_server, args=(serial,), daemon=True, name="kill-android-vd"
            ).start()
            InfoBar.info("已清理安卓虚拟屏", f"已强制终止 {serial} 上的虚拟屏进程", duration=3000, parent=self)

    # ---- PC Mirror / Extend dual-protocol streaming (RDP + Moonlight) -------
    def _stop_stream_hosts(self) -> None:
        self.rdp_host.stop()
        # Keep Sunshine running in background if externally installed; stop only if we launched it
        self.moonlight_host.stop()

    def _start_pc_stream_for_mirror(self) -> dict:
        from capture.dxgi_capture import enum_monitors
        monitors = enum_monitors()
        idx = self.conn_page.monitor_index()
        if 0 <= idx < len(monitors):
            rect = monitors[idx]["rect"]
            output_name = monitors[idx]["name"]
        else:
            rect = (0, 0, 1920, 1080)
            output_name = ""
        return self._start_active_protocol(rect, idx, output_name)

    def _start_pc_stream_for_extend(self) -> dict:
        if self._vdd_rect == (0, 0, 0, 0):
            raise RuntimeError("拓展模式虚拟显示器未就绪")
        idx = self._vdd_monitor if self._vdd_monitor >= 0 else 0
        vdd_hz = (self._vdd.info.hz if (self._vdd and self._vdd.info and self._vdd.info.hz) else self.settings.vdd_fps)
        return self._start_active_protocol(
            self._vdd_rect, idx, self._vdd_device_name, source_hz=vdd_hz
        )

    def _start_active_protocol(
        self,
        rect: tuple[int, int, int, int],
        monitor_index: int,
        output_name: str,
        source_hz: int = 60,
    ) -> dict:
        x, y, w, h = rect
        # PC -> Android resolution = min(android_device, setting_tier, source_screen)
        # PC -> Android fps        = min(setting_fps, source_hz)
        eff_scale, eff_fps = self._resolve_pc_to_android_scale_and_fps(w, h, source_hz)
        self.settings.scale = eff_scale
        orig_fps = self.settings.fps
        self.settings.fps = eff_fps
        proto = StreamProtocol.from_wire(self.settings.protocol)
        try:
            if proto == StreamProtocol.MOONLIGHT:
                out_w = max(240, int(round(w * eff_scale)) & ~7)
                out_h = max(240, int(round(h * eff_scale)) & ~7)
                info = self.moonlight_host.ensure_running(output_name=output_name, w=out_w, h=out_h)
            else:
                info = self.rdp_host.start(rect=rect, monitor_index=monitor_index)
        finally:
            self.settings.fps = orig_fps
        # Ensure ADB reverse covers the active streaming ports when USB is attached
        self._sync_adb_reverse_ports()
        return info

    # ---- Extend Mode VDD lifecycle + synchronous rotation -------------------
    def _resolve_vdd_target(self) -> tuple[int, int, int]:
        """Virtual Display (independent): uses `vdd_resolution` & `vdd_fps`, adapting aspect
        ratio to the connected Android device's real screen aspect ratio."""
        ref_w = self._tablet_w or self.settings.extend_w or 1920
        ref_h = self._tablet_h or self.settings.extend_h or 1080
        tier = (self.settings.vdd_resolution or "1080p").strip().lower()
        tw, th = compute_tier_dimensions(tier, ref_w, ref_h, allow_upscale=True)
        return tw, th, max(24, min(240, int(self.settings.vdd_fps or 60)))

    def _enter_extend(self) -> None:
        target_w, target_h, target_hz = self._resolve_vdd_target()
        vdd_x, vdd_y = self._primary_monitor_placement()
        session = VirtualDisplaySession(
            width=target_w,
            height=target_h,
            hz=target_hz,
            x=vdd_x,
            y=vdd_y,
        )
        dev = session.start()
        self._vdd = session
        from virtual_display import device as vdd_dev
        vdd_dev.set_display_dpi_scale(dev.device, self.settings.pc_to_android_dpi)
        self._vdd_rect = (dev.x, dev.y, dev.width, dev.height)
        self._vdd_device_name = dev.device
        self._refresh_extend_monitor_index()
        log.info("extend VDD ready: %s at (%d,%d) %dx%d@%dHz dpi=%s (vdd_tier=%s) idx=%d",
                 dev.device, dev.x, dev.y, dev.width, dev.height, dev.hz or target_hz,
                 self.settings.pc_to_android_dpi, self.settings.vdd_resolution, self._vdd_monitor)

    def _leave_extend(self) -> None:
        session, self._vdd = self._vdd, None
        self._vdd_rect = (0, 0, 0, 0)
        self._vdd_device_name = ""
        self._vdd_monitor = -1
        if session is not None:
            try:
                session.stop()
            except Exception as exc:
                log.error("extend: VDD removal failed: %s", exc)

    def _refresh_extend_monitor_index(self) -> None:
        self._vdd_monitor = -1
        try:
            from capture.dxgi_capture import enum_monitors
            for _ in range(4):
                for i, m in enumerate(enum_monitors()):
                    if m["rect"] == self._vdd_rect:
                        self._vdd_monitor = i
                        return
                time.sleep(0.35)
        except Exception as exc:
            log.warning("extend monitor lookup failed: %s", exc)

    def _on_tablet_rotate(self, data: dict) -> None:
        """Android rotated -> synchronously rotate virtual screen in BOTH Extend & Share modes!"""
        w = int(data.get("w", 0))
        h = int(data.get("h", 0))
        rot = data.get("rotation")
        rot_deg = int(rot) if rot is not None else None
        if w <= 0 or h <= 0:
            return
        self._tablet_w, self._tablet_h = w, h
        if rot_deg is not None:
            self._tablet_rotation = rot_deg
        self.share.set_tablet_size(w, h, self._tablet_rotation)

        if not self._connected:
            return

        if self._mode == Mode.SHARE:
            self.share.on_rotate(w, h, rot_deg)
            if not self.share.is_live:
                self.conn_page.select_mode(Mode.CLOSED.value)
                self.set_mode(Mode.CLOSED)
            return

        if self._mode == Mode.EXTEND and self._vdd is not None:
            log.info("extend: Android rotated -> %dx%d (rot=%s); rotating VDD synchronously",
                     w, h, rot_deg)
            updated = self._vdd.rotate(w, h, rot_deg)
            if updated is not None:
                self._vdd_rect = (updated.x, updated.y, updated.width, updated.height)
                self._vdd_device_name = updated.device
                self._refresh_extend_monitor_index()
                # Dynamically update active RDP/Moonlight stream geometry & notify Android
                if self.settings.protocol == StreamProtocol.RDP.value:
                    if not self.rdp_host.update_rect(self._vdd_rect):
                        info = self._start_pc_stream_for_extend()
                    else:
                        ow, oh = self.rdp_host.output_size
                        info = self.rdp_host._stream_info(ow, oh)
                else:
                    info = self._start_pc_stream_for_extend()
                self._push_mode_and_stream_config(info)
            else:
                log.warning("extend: in-place rotation failed; recreating VDD for %dx%d", w, h)
                self._stop_stream_hosts()
                self._leave_extend()
                self._enter_extend()
                info = self._start_pc_stream_for_extend()
                self._push_mode_and_stream_config(info)

    # ---- Share Mode ---------------------------------------------------------
    def _enter_share(self) -> None:
        if not self._connected:
            return
        w, h, _hz = self._resolve_vdd_target()
        if not self.share.enter(w, h, self._tablet_rotation):
            raise RuntimeError("虚拟显示器创建失败，请检查 Parsec VDD 驱动状态")

    def _toggle_ime_proxy(self, visible: bool, text: str = "") -> None:
        self._ime_proxy.update_android_text(text)
        if visible:
            # Auto-focus unified Win IME bar so user can type immediately; restores
            # previous Windows foreground app automatically when Android input finishes!
            self._ime_proxy.show_on_primary_monitor(activate=True)
        else:
            self._ime_proxy.release_focus_and_hide()

    # ---- Settings & Monitor change handlers ---------------------------------
    def on_settings_applied(self) -> None:
        self._refresh_protocol_badge()
        self.conn_page.load_protocol_settings(self.settings)
        self.settings_page.load_from_settings(self.settings)
        self.settings_page.refresh_backend_status()
        if self._mode == Mode.PHONE_MIRROR:
            self._phone_win._on_pin_toggled(self.settings.phone_mirror_always_on_top)
        if self._mode == Mode.SHARE:
            self.share._update_ime_proxy()
            if self.share._vdd and self.share._vdd.info:
                from virtual_display import device as vdd_dev
                vdd_dev.set_display_dpi_scale(
                    self.share._vdd.info.device, self.settings.pc_to_android_dpi
                )
        if self._connected:
            if self._mode in (Mode.PC_MIRROR, Mode.EXTEND):
                if self.settings.protocol == StreamProtocol.RDP.value and self.rdp_host.is_running:
                    # Apply live DPI scaling on Extend VDD immediately
                    if self._mode == Mode.EXTEND and self._vdd is not None and self._vdd.info:
                        from virtual_display import device as vdd_dev
                        vdd_dev.set_display_dpi_scale(
                            self._vdd.info.device, self.settings.pc_to_android_dpi
                        )
                    # Rebuild Extend VDD if the user changed independent `vdd_resolution`
                    want_vdd_rebuild = False
                    if self._mode == Mode.EXTEND and self._vdd is not None:
                        tw, th, _thz = self._resolve_vdd_target()
                        cur_short = min(self._vdd_rect[2], self._vdd_rect[3])
                        tgt_short = min(tw, th)
                        if abs(tgt_short - cur_short) > 160:
                            want_vdd_rebuild = True
                    if want_vdd_rebuild:
                        self._stop_stream_hosts()
                        self._leave_extend()
                        try:
                            self._enter_extend()
                            info = self._start_pc_stream_for_extend()
                            self._push_mode_and_stream_config(info)
                        except Exception as exc:
                            InfoBar.error("调整虚拟屏分辨率失败", str(exc), duration=5000, parent=self)
                    else:
                        rw, rh = self.rdp_host._active_rect[2], self.rdp_host._active_rect[3]
                        src_hz = (
                            self._vdd.info.hz
                            if (self._mode == Mode.EXTEND and self._vdd and self._vdd.info and self._vdd.info.hz)
                            else 120
                        )
                        eff_scale, eff_fps = self._resolve_pc_to_android_scale_and_fps(rw, rh, src_hz)
                        self.settings.scale = eff_scale
                        self.settings.save()
                        self.rdp_host.update_stream_params(
                            fps=eff_fps,
                            bitrate_kbps=self.settings.bitrate_kbps,
                            scale=eff_scale,
                        )
                        self.host.send_json({"t": "stream_params", **self.settings.to_wire_params()})
                else:
                    self.host.send_json({"t": "stream_params", **self.settings.to_wire_params()})
                    self._stop_stream_hosts()
                    try:
                        info = (
                            self._start_pc_stream_for_mirror()
                            if self._mode == Mode.PC_MIRROR
                            else self._start_pc_stream_for_extend()
                        )
                        self._push_mode_and_stream_config(info)
                    except Exception as exc:
                        InfoBar.error("切换串流协议失败", str(exc), duration=5000, parent=self)
            else:
                self.host.send_json({"t": "stream_params", **self.settings.to_wire_params()})

    def _on_tablet_stream_params(self, data: dict) -> None:
        # Reject protocol/codec/phone_mirror_source changes from Android while running
        if self._mode != Mode.CLOSED:
            data = {
                k: v for k, v in data.items()
                if k not in ("protocol", "codec", "phoneMirrorSource")
            }
            if self.settings.protocol == StreamProtocol.MOONLIGHT.value:
                data.pop("fps", None)
                data.pop("bitrateKbps", None)
                data.pop("resolutionTier", None)
        if data and self.settings.apply_wire_params(data):
            self.conn_page.load_protocol_settings(self.settings)
            self.settings_page.load_from_settings(self.settings)
            self.on_settings_applied()

    def _on_tablet_moonlight_pin(self, data: dict) -> None:
        pin = str(data.get("pin", "")).strip()
        name = str(data.get("name", "ScreenConnect-Android"))
        if pin:
            ok = self.moonlight_host.submit_pin(pin, name)
            self.host.send_json({"t": "moonlight_pin_result", "ok": ok})

    def on_monitor_changed(self) -> None:
        if self._mode == Mode.PC_MIRROR and self._connected:
            try:
                info = self._start_pc_stream_for_mirror()
                self._push_mode_and_stream_config(info)
            except Exception as exc:
                InfoBar.error("切换显示器失败", str(exc), duration=4000, parent=self)

    def _on_tablet_mode(self, mode_str: str) -> None:
        if not self._connected:
            return
        mode = Mode.from_wire(mode_str)
        if mode is None:
            return
        self.conn_page.select_mode(mode.value)
        self.set_mode(mode)

    def _on_tablet_clipboard(self, data: dict) -> None:
        if not self._connected or self._mode == Mode.CLOSED:
            return
        self.clipboard.on_remote_clipboard(
            text=str(data.get("text", "")),
            remote_hash=str(data.get("hash", "")),
            seq=int(data.get("seq", 0)),
        )

    def _show_share_error(self, message: str) -> None:
        QMessageBox.critical(self, "共享模式提示", message)

    # ---- USB / Wireless ADB -------------------------------------------------
    def _sync_adb_reverse_ports(self) -> None:
        if not self._usb_serial:
            return
        ports = [
            self.settings.tablet_port,
            self.rdp_host.port,
            self.settings.moonlight_http_port,
            self.settings.moonlight_https_port,
            48010,  # Moonlight RTSP control port
        ]
        threading.Thread(
            target=setup_reverse_ports,
            args=(self._usb_serial, ports),
            daemon=True,
            name="adb-reverse-sync",
        ).start()

    def _refresh_usb(self) -> None:
        if self._usb_busy:
            return
        self._usb_busy = True
        threading.Thread(target=self._usb_poll, daemon=True, name="usb-poll").start()

    def _usb_poll(self) -> None:
        try:
            serials = list_devices()
        except Exception:
            serials = []
        serial: str | None = None
        if serials:
            serial = self._usb_serial if self._usb_serial in serials else serials[0]
            self._usb_serial = serial
            ports = [
                self.settings.tablet_port,
                self.rdp_host.port,
                self.settings.moonlight_http_port,
                self.settings.moonlight_https_port,
            ]
            setup_reverse_ports(serial, ports)
        self._usb_updated.emit(serial)

    def _apply_usb_result(self, serial: str | None) -> None:
        self._usb_busy = False
        if serial:
            self.conn_page.set_usb_ready(True, serial)
        else:
            self._usb_serial = None
            self.conn_page.set_usb_ready(False)

    def refresh_usb_now(self) -> None:
        self._usb_serial = None
        self._refresh_usb()

    def connect_wireless_adb(self, addr: str) -> None:
        def work() -> None:
            ok = connect_wireless(addr)
            self._relay.wireless_adb_done.emit(ok, addr)
        threading.Thread(target=work, daemon=True, name="wireless-adb").start()

    def _on_wireless_adb_done(self, ok: bool, addr: str) -> None:
        if ok:
            InfoBar.success("无线 ADB 已连接", addr, duration=2500, parent=self)
            self.refresh_usb_now()
        else:
            InfoBar.error("无线 ADB 连接失败", f"无法连接到 {addr}", duration=3500, parent=self)

    def _shutdown_usb(self) -> None:
        if self._usb_serial:
            remove_all_reverse(self._usb_serial)
            self._usb_serial = None

    # ---- WebSocket server ---------------------------------------------------
    def connect_tablet(self) -> None:
        if self._host_started:
            return
        self._host_started = True
        loop = asyncio.new_event_loop()

        async def run() -> None:
            try:
                await self.host.start()
                await asyncio.Event().wait()
            except Exception as exc:
                self._host_failed.emit(repr(exc))

        threading.Thread(
            target=lambda: loop.run_until_complete(run()),
            daemon=True,
            name="ws-thread",
        ).start()

    # ---- Android -> Windows Pen / Touch / Key / Wheel Injection -------------
    def _on_tablet_input(self, events: list) -> None:
        if not self._connected:
            return
        for ev in events:
            if ev.tool in ("pen", "eraser"):
                self._input_counts["pen"] += 1
            elif ev.tool in ("touch", "finger"):
                self._input_counts["touch"] += 1
            else:
                self._input_counts["mouse"] += 1
        if self._mode not in (Mode.PC_MIRROR, Mode.EXTEND):
            return
        resolved = [self._resolve_touch(ev) for ev in events
                    if ev.tool in ("pen", "eraser", "finger", "mouse")]
        if resolved:
            if self._pen_injector is None:
                self._pen_injector = PenInjector()
            self._pen_injector.inject(resolved)

    def _resolve_touch(self, ev):
        from input.injector import _virtual_screen
        if self._mode == Mode.PC_MIRROR:
            from capture.dxgi_capture import enum_monitors
            idx = self.conn_page.monitor_index()
            try:
                ox, oy, w, h = enum_monitors()[idx]["rect"]
            except Exception:
                ox, oy, w, h = _virtual_screen()
        elif self._mode == Mode.EXTEND and self._vdd_rect != (0, 0, 0, 0):
            ox, oy, w, h = self._vdd_rect
        else:
            ox, oy, w, h = _virtual_screen()
        if ev.size is not None:
            return replace(
                ev,
                x=ox + ev.x * w,
                y=oy + ev.y * h,
                size=(ev.size[0] * w, ev.size[1] * h),
            )
        return replace(ev, x=ox + ev.x * w, y=oy + ev.y * h)

    def _on_tablet_key(self, data: dict) -> None:
        self._input_counts["keyboard"] += 1
        if self._mode in (Mode.PC_MIRROR, Mode.EXTEND):
            send_key(
                data.get("name", ""),
                data.get("text", ""),
                data.get("down", True),
                data.get("mods"),
            )

    def _on_tablet_wheel(self, data: dict) -> None:
        self._input_counts["mouse"] += 1
        if self._mode in (Mode.PC_MIRROR, Mode.EXTEND):
            send_mouse_wheel(int(data.get("dy", 0)))

    def _on_clipboard_event(self, _direction: str) -> None:
        self._input_counts["clipboard"] += 1

    def _on_phone_input_activity(self, kind: str) -> None:
        if kind in self._input_counts:
            self._input_counts[kind] += 1

    def _on_share_win_input(self, data: dict) -> None:
        self._input_counts["mouse"] += 1
        self.share.on_share_window_input(data)

    def _on_ime_commit_text(self, text: str) -> None:
        if text:
            self._input_counts["keyboard"] += 1
        self.share.send_committed_text(text)

    def _on_ime_special_key(self, name: str) -> None:
        if name:
            self._input_counts["keyboard"] += 1
        self.share.send_special_key(name)

    # ---- connection events --------------------------------------------------
    def _on_connected(self, hello: dict) -> None:
        self._connected = True
        self._device_name = hello.get("name") or "Android"
        self._tablet_w = int(hello.get("w", 0))
        self._tablet_h = int(hello.get("h", 0))
        self._tablet_rotation = int(hello.get("rotation", 0))
        self.share.set_tablet_size(self._tablet_w, self._tablet_h, self._tablet_rotation)

        InfoBar.success("已连接", self._device_name, duration=2000, parent=self)
        self.conn_page.set_connected(True, self._device_name)

        self.clipboard.set_enabled(self._mode != Mode.CLOSED)
        # Push current mode & settings immediately
        self._push_mode_and_stream_config(None)
        if self._mode == Mode.SHARE:
            try:
                self._enter_share()
                self.share.force_window_refresh()
            except Exception as exc:
                log.error("auto-start share on connect failed: %s", exc)
                self.conn_page.select_mode(Mode.CLOSED.value)
                self.set_mode(Mode.CLOSED)
        elif self._mode == Mode.PC_MIRROR:
            try:
                info = self._start_pc_stream_for_mirror()
                self._push_mode_and_stream_config(info)
            except Exception as exc:
                log.warning("auto-start pc_mirror on connect failed: %s", exc)
        elif self._mode == Mode.EXTEND:
            try:
                self._enter_extend()
                info = self._start_pc_stream_for_extend()
                self._push_mode_and_stream_config(info)
            except Exception as exc:
                log.warning("auto-start extend on connect failed: %s", exc)

    def _on_disconnected(self, reason: str) -> None:
        self._connected = False
        for k in self._input_counts:
            self._input_counts[k] = 0
        self._input_window = (time.monotonic(), dict(self._input_counts))
        self.clipboard.set_enabled(False)
        self._stop_stream_hosts()
        self.share.leave()
        self._leave_extend()
        self._close_all_continuity_windows()
        self._stop_phone_window()
        self._mode = Mode.CLOSED
        self.conn_page.select_mode(Mode.CLOSED.value)
        self.conn_page.set_running_locked(False, Mode.CLOSED)
        self.settings_page.set_running_locked(False)
        self.share.reset()
        self.conn_page.set_connected(False, reason[:60])
        self.stats_page.set_connected(False)
        InfoBar.error("断开连接", reason[:80], duration=2000, parent=self)

    def _on_stats(self, data: dict) -> None:
        self._tablet_stats.update(data)
        self._feed_stats()

    def _feed_stats(self) -> None:
        if not self._connected:
            return
        t = time.monotonic()
        start, prev = self._input_window
        rates = {
            k: int((v - prev.get(k, 0)) / max(0.001, t - start))
            for k, v in self._input_counts.items()
        }
        self._input_window = (t, dict(self._input_counts))
        self.stats_page.set_device(self._device_name)
        self.stats_page.set_mode(self._mode.value)
        if self._mode in (Mode.PC_MIRROR, Mode.EXTEND) and self.settings.protocol == StreamProtocol.RDP.value and self.rdp_host.is_running:
            stream_w, stream_h = self.rdp_host.output_size
        elif self._mode == Mode.EXTEND:
            stream_w, stream_h = self._vdd_rect[2], self._vdd_rect[3]
        else:
            stream_w, stream_h = self._tablet_w, self._tablet_h
        self.stats_page.set_stream(
            width=stream_w,
            height=stream_h,
            encoder=(
                "RDP (EGFX H.264)"
                if self.settings.protocol == StreamProtocol.RDP.value
                else f"MOONLIGHT ({self.settings.codec.upper()})"
            ),
            bitrate_kbps=self.settings.bitrate_kbps,
            fps=self.settings.fps,
            frames=0,
        )
        self.stats_page.set_input_rates(
            mouse=rates.get("mouse"),
            keyboard=rates.get("keyboard"),
            touch=rates.get("touch"),
            pen=rates.get("pen"),
            clipboard=rates.get("clipboard"),
            totals=dict(self._input_counts),
        )
        self.stats_page.set_connected(True)
        self.stats_page.update(self._tablet_stats)

    # ---- PC input routing ---------------------------------------------------
    def _on_mouse_event(self, name, x, y, delta) -> None:
        if self._mode == Mode.SHARE:
            self._input_counts["mouse"] += 1
            self.share.on_mouse(name, x, y, delta)

    def _on_key_event(self, name: str, text: str, down: bool) -> bool:
        if self._mode == Mode.SHARE:
            consumed = bool(self.share.on_key(name, text, down))
            if down and consumed:
                self._input_counts["keyboard"] += 1
            return consumed
        return False

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self.mouse.is_alive():
            self.mouse.start()
        if not self.keyboard.is_alive():
            self.keyboard.start()

    @staticmethod
    def _primary_monitor_placement() -> tuple[int, int]:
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
        except Exception:
            pass
        return (0, 0)

    # ---- tray & shutdown ----------------------------------------------------
    def attach_tray(self, tray) -> None:
        self._tray = tray

    def show_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        self.clipboard.stop()
        self._stop_stream_hosts()
        self._close_all_continuity_windows()
        self._stop_phone_window()
        self._leave_extend()
        self.share.leave()
        self._ime_proxy.hide()
        self._shutdown_usb()
        QApplication.quit()

    def closeEvent(self, event) -> None:
        if self._tray is None or not self._tray.is_visible():
            self.quit_app()
            event.accept()
            return
        event.ignore()
        self.hide()
        self._tray.notify("ScreenConnect", "已最小化到系统托盘，双击托盘图标恢复。")
