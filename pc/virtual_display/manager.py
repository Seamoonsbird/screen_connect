r"""Programmatic virtual-display session (what the future PC app calls).

    from virtual_display import VirtualDisplaySession

    session = VirtualDisplaySession(width=2800, height=1840, hz=60,
                                    x=2560, y=0)
    info = session.start()      # driver check -> add -> set mode -> keep-alive
    ... app runs, session.pings the driver on a background thread ...
    session.stop()              # unplug + release handle

The CLI (`python -m virtual_display create`) is a thin wrapper over this.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

from . import device, mode, vdd

log = logging.getLogger("screenconnect.virtual_display.manager")

KEEPALIVE_INTERVAL = 0.1  # s; driver unplugs everything after ~1s silence


class VirtualDisplaySession:
    """Owns one virtual display: create, keep-alive, remove."""

    def __init__(self, width: int = 1920, height: int = 1080,
                 hz: int | None = 60, x: int | None = None,
                 y: int | None = None) -> None:
        self.width = width
        self.height = height
        self.hz = hz
        self.x = x
        self.y = y
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.info: device.DisplayInfo | None = None
        self.driver_index: int | None = None
        self.orientation: int = 0  # DMDO_0..3
        self._primary: device.DisplayInfo | None = None

    # ---- lifecycle --------------------------------------------------------
    def start(self) -> device.DisplayInfo:
        """Create the display with WxH and start keep-alive.

        Handles portrait target resolutions (height > width) cleanly by
        selecting the matching landscape driver mode (height x width) and
        then rotating the display in-place via DMDO_90.
        """
        if self._thread is not None or self.driver_index is not None:
            raise RuntimeError("虚拟屏会话已经启动")
        self._stop.clear()
        try:
            return self._attach()
        except BaseException:
            self.stop()
            raise

    def _attach(self) -> device.DisplayInfo:
        if self.width <= 0 or self.height <= 0:
            raise RuntimeError("虚拟屏尺寸无效：宽高必须为正数")
        want_portrait = self.height > self.width
        base_w = max(self.width, self.height)
        base_h = min(self.width, self.height)
        if not vdd.is_installed():
            diag = vdd.diagnose()
            detail = "；".join(diag["recommendations"][:2]) or "未知原因"
            raise RuntimeError(
                "Parsec VDD driver not installed - see the 驱动 card "
                "on the connection page. 诊断：%s" % detail)
        if not vdd.is_reachable():
            diag = vdd.diagnose()
            detail = "；".join(diag["recommendations"][:3]) or "未知原因"
            raise RuntimeError(
                "VDD driver installed but not reachable. 诊断：%s" % detail)

        # Keep-alive must start BEFORE the attach: the driver deletes
        # every virtual display ~1s after the last IOCTL_UPDATE, and the
        # attach + mode-change sequence below takes seconds.
        self._thread = threading.Thread(target=self._keep_alive_loop,
                                        daemon=True,
                                        name="vdd-keepalive")
        self._thread.start()

        # Best-effort: register the exact requested Android aspect-ratio mode into
        # Parsec VDD custom preset slot 0 BEFORE add_display() (succeeds silently
        # when elevated, so arbitrary tablet ratios like 2500x1640 / 1648x1080
        # appear directly in EnumDisplaySettingsExW with zero black bars!).
        try:
            existing = mode.list_presets()
            if not any(p["width"] == base_w and p["height"] == base_h for p in existing):
                mode.add_preset(0, base_w, base_h, int(self.hz or 60))
        except OSError:
            pass  # unelevated — falls back cleanly to aspect-matched built-in VDD mode

        # Never treat a display that was already attached before VDD_ADD as
        # the one we just created. On machines with several virtual-display
        # drivers Windows can briefly (or, when the VDD driver is broken,
        # permanently) report the existing primary monitor through a
        # PSCCDD0 child device. The old fallback picked that primary and
        # resized the user's real screen instead of the new virtual one.
        initial_displays = device.list_displays()
        before_attached = {d.device for d in initial_displays if d.attached}
        self._primary = next((d for d in initial_displays if d.primary and d.attached), None)

        index = vdd.add_display()
        if index < 0:
            raise RuntimeError("VDD add_display failed (driver error?)")
        self.driver_index = index

        dev = None
        added_at = time.monotonic()
        deadline = added_at + 12.0
        extend_attempted = False
        while dev is None and time.monotonic() < deadline:
            time.sleep(0.25)
            attached = device.attached_vdd_displays()
            # A virtual display must be a NEW, non-primary display. Anything
            # already attached belongs to the user's desktop and must never
            # be resized, moved, or rotated by us.
            fresh = [cand for cand in attached
                     if cand.device not in before_attached and not cand.primary]
            # 1. Exact driver UID match
            for cand in fresh:
                if device.parse_vdd_monitor_uid(cand.device_id) == index:
                    dev = cand
                    break
            # Only accept an unknown UID if the new target is unambiguous.
            if dev is None and len(fresh) == 1 and device.parse_vdd_monitor_uid(fresh[0].device_id) < 0:
                dev = fresh[0]
            if dev is None and not extend_attempted \
                    and time.monotonic() - added_at >= 1.0:
                # On Windows 11, adding the VDD while the desktop is in
                # "Duplicate" projection mode attaches the new Parsec target
                # to the SAME display source as the physical panel. Windows
                # then exposes only the primary GDI display (1920x1200),
                # which is exactly how the old code ended up resizing the
                # user's real screen. Ask Windows to Extend instead; that
                # gives the VDD its own source/GDI name so it can be moved
                # and resized without touching the physical display.
                extend_attempted = True
                if not self._request_extend_topology():
                    raise RuntimeError("Windows 切换扩展模式失败，请在投影设置中选择扩展")
        if dev is None:
            log.error(
                "VDD_ADD index=%d produced no new non-primary display; "
                "pre-existing attached=%s; now attached=%s",
                index, sorted(before_attached),
                [(c.device, c.name, c.device_id, c.primary, c.width, c.height)
                 for c in device.list_displays() if c.attached],
            )
            raise RuntimeError("virtual display added but not visible to the OS")
        self.info = dev
        if not self._restore_primary():
            raise RuntimeError("主屏状态异常，已停止创建虚拟屏")

        if self.x is None or self.y is None:
            right = max((d for d in initial_displays if d.attached),
                        key=lambda d: d.x + d.width, default=None)
            if right is not None:
                self.x = right.x + right.width
                self.y = right.y

        # Resolve driver-supported landscape mode (Parsec VDD exposes landscape
        # modes natively; portrait is applied via DMDO_90 rotation right after).
        # Normalize EnumDisplaySettingsExW entries to landscape (max, min) because
        # if the VDD remembers a prior portrait orientation, EnumDisplaySettingsExW
        # returns swapped (h, w) pairs that fail set_mode(..., orientation=0).
        raw_supported = device.supported_modes(dev.device)
        supported = [(max(w, h), min(w, h), hz) for w, h, hz in raw_supported]
        target_w, target_h, target_hz = base_w, base_h, self.hz
        if supported and not any(w == base_w and h == base_h and (not self.hz or hz == self.hz)
                                 for w, h, hz in supported):
            nearest = device.nearest_supported_mode(supported, base_w, base_h, self.hz)
            if nearest is not None:
                log.warning(
                    "mode %dx%d@%sHz not supported by %s; nearest "
                    "supported mode %dx%d@%dHz — applying it",
                    base_w, base_h, self.hz or "cur",
                    dev.device, nearest[0], nearest[1], nearest[2])
                target_w, target_h, target_hz = nearest

        def _matches_requested(d: device.DisplayInfo) -> bool:
            exp_w = target_h if want_portrait else target_w
            exp_h = target_w if want_portrait else target_h
            return (exp_w, exp_h) == (d.width, d.height) \
                and self.x == d.x and self.y == d.y \
                and (not target_hz or d.hz == target_hz)

        if not _matches_requested(dev):
            for attempt in range(3):
                dev = self._require_display()
                if device.set_mode(dev.index, target_w, target_h,
                                   target_hz, x=self.x, y=self.y,
                                   orientation=0,
                                   device_name=dev.device):
                    break
                log.warning(
                    "mode change failed (attempt %d); display stays %dx%d@%sHz",
                    attempt + 1, dev.width, dev.height, target_hz or dev.hz)
                time.sleep(1.0)
            else:
                raise RuntimeError("无法设置虚拟屏显示模式")

        dev = self._require_display()
        if want_portrait and dev.orientation != 1:
            if not device.rotate_display(dev.device, 1, x=self.x, y=self.y):
                raise RuntimeError("无法旋转虚拟屏")
            time.sleep(0.35)
            dev = self._require_display()
        if dev.width <= 0 or dev.height <= 0 or not self.running:
            raise RuntimeError("虚拟屏未就绪")
        self.orientation = dev.orientation

        self.info = dev
        self.width = dev.width
        self.height = dev.height
        # Do not undo intentional user changes made later during the session.
        self._primary = None
        log.info("virtual display %s at (%s,%s) %sx%s@%sHz orient=%d ready",
                 dev.device, dev.x, dev.y, dev.width, dev.height,
                 dev.hz or target_hz, dev.orientation)
        return dev

    def current_display(self) -> device.DisplayInfo | None:
        if self.info is None or self.driver_index is None:
            return None
        for d in device.attached_vdd_displays():
            if d.device != self.info.device or d.primary:
                continue
            uid = device.parse_vdd_monitor_uid(d.device_id)
            if uid == self.driver_index or (uid < 0 and d.device_id == self.info.device_id):
                return d
        return None

    def _require_display(self) -> device.DisplayInfo:
        dev = self.current_display()
        if dev is None:
            raise RuntimeError("虚拟屏已断开或显示源改变，已取消操作")
        return dev

    @staticmethod
    def _request_extend_topology() -> bool:
        """Switch Windows to Extend and restore the physical primary's mode.

        ``DisplaySwitch.exe /extend`` is the built-in shell projection switch.
        It is used instead of SetDisplayConfig because the latter is rejected
        on some Windows 11 builds. On success the previously physical-only
        screen is again primary and the Parsec target is a separate,
        non-primary GDI display.
        """
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        exe = os.path.join(sysroot, "System32", "DisplaySwitch.exe")
        try:
            result = subprocess.run(
                [exe, "/extend"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
            log.info("requested Windows extend topology (DisplaySwitch rc=%s)",
                     result.returncode)
        except Exception as exc:  # noqa: BLE001
            log.warning("requested Windows extend topology failed: %s", exc)
            return False
        time.sleep(0.6)
        return result.returncode == 0

    def _restore_primary(self) -> bool:
        primary = self._primary
        if primary is None:
            return True
        current = next((d for d in device.list_displays()
                        if d.device == primary.device and d.attached and d.primary
                        and d.device_id == primary.device_id), None)
        if current is None:
            log.warning("physical primary %s missing after switching to extend",
                        primary.device)
            return False
        before = (current.x, current.y, current.width, current.height,
                  current.hz, current.orientation)
        original = (primary.x, primary.y, primary.width, primary.height,
                    primary.hz, primary.orientation)
        if before != original:
            log.info("extend changed physical primary %s mode %s -> %s; restoring",
                     primary.device, original, before)
            ok = device.set_mode(
                primary.index, primary.width, primary.height, primary.hz,
                x=primary.x, y=primary.y, orientation=primary.orientation,
                device_name=primary.device,
            )
            if not ok:
                log.warning("could not restore physical primary %s after extend",
                            primary.device)
                return False
        return True

    def rotate(self, w: int, h: int, rotation_deg: int | None = None) -> device.DisplayInfo | None:
        """Synchronously rotate this live virtual display to match Android's
        portrait/landscape parity WITHOUT unplugging/recreating the monitor.

        IMPORTANT: Android already rotates VideoScreen upright for 0°/90°/180°/270°!
        Therefore Windows VDD must ONLY ever use two orientations:
          - Landscape (w >= h) -> DMDO_DEFAULT (0)
          - Portrait  (h >  w) -> DMDO_90 (1)
        Never flip Windows to DMDO_180 (2) or DMDO_270 (3) — doing so double-rotates
        the image upside-down AND triggers a 2s Windows display mode reset on 180° flips!
        """
        if self.info is None or self.driver_index is None:
            return None
        dev = self.current_display()
        if dev is None:
            return None
        want_portrait = h > w
        orient = 1 if want_portrait else 0

        if dev.orientation == orient and (dev.width > dev.height) == (w >= h):
            self.info = dev
            log.info("virtual display %s already %s (orient=%d); skipping Windows display reset",
                     dev.device, "portrait" if want_portrait else "landscape", orient)
            return dev

        if device.rotate_display(dev.device, orient, x=self.x, y=self.y):
            self.orientation = orient
            # Wait briefly for Windows GDI/DWM mode store to settle
            deadline = time.monotonic() + 2.0
            updated = dev
            while time.monotonic() < deadline:
                time.sleep(0.2)
                cand = self.current_display()
                if cand is not None and (cand.width > cand.height) == (w >= h):
                    updated = cand
                    break
            else:
                return None
            self.info = updated
            self.width = updated.width
            self.height = updated.height
            log.info("virtual display %s rotated in-place -> %dx%d orient=%d at (%d,%d)",
                     updated.device, updated.width, updated.height,
                     updated.orientation, updated.x, updated.y)
            return updated
        log.warning("in-place rotation of %s to orient=%d failed", dev.device, orient)
        return None

    def _keep_alive_loop(self) -> None:
        while not self._stop.is_set():
            if not vdd.keep_alive():
                log.error("keep-alive failed - driver unplugged the display")
                return
            self._stop.wait(KEEPALIVE_INTERVAL)

    def stop(self) -> None:
        """Remove the display and stop pinging (reverse index order)."""
        self._stop.set()
        if self._thread is not None:
            if self._thread.ident is not None:
                self._thread.join(timeout=5)
            self._thread = None
        if self.driver_index is not None:
            try:
                if not vdd.remove_display(self.driver_index):
                    log.warning("VDD removal not confirmed for index %d", self.driver_index)
            finally:
                self.driver_index = None
                if self._primary is not None:
                    self._restore_primary()
                self._primary = None
        self.info = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()
