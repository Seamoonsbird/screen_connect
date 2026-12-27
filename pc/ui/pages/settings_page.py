"""Settings page: unified 3-group resolution & FPS configuration + PC->Android DPI
scaling + RDP/Moonlight backend settings + Share IME & App Continuity toggles.

The 3 clean resolution/FPS groups (all aspect-adaptive):
  1. 虚拟屏幕（独立 · 拓展 / 共享模式）: 分辨率档位 + 刷新率 + Windows DPI 缩放
  2. 电脑 → 安卓设备串流（自动取 min(安卓设备, 设定值, 串流源屏幕) ≤ 虚拟屏）: 分辨率档位 + 帧率 + 码率 + 编码格式
  3. 安卓设备 → 电脑串流（独立 · 主镜像≤设备，应用流转可超设备）: 分辨率档位 + 帧率 + 码率 + 置顶 + 流转平板适配
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    CardWidget,
    ComboBox,
    DoubleSpinBox,
    InfoBar,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
)

from config import Settings
from models import (
    ImeMode,
    RdpBackend,
    StreamProtocol,
    compute_aspect_dimensions,
)

_ALL_TIERS = (
    ("原生分辨率", "native"),
    ("360p", "360p"),
    ("540p", "540p"),
    ("720p", "720p"),
    ("1080p（推荐）", "1080p"),
    ("1440p (2K)", "1440p"),
    ("2160p (4K)", "2160p"),
)

_VDD_TIERS = (
    ("720p", "720p"),
    ("1080p（推荐）", "1080p"),
    ("1440p (2K)", "1440p"),
    ("2160p (4K)", "2160p"),
)

_DPI_OPTIONS = (
    ("自动（Windows 推荐）", 0),
    ("100%", 100),
    ("125%", 125),
    ("150%", 150),
    ("175%", 175),
    ("200%", 200),
    ("225%", 225),
    ("250%", 250),
)


class _DownloadRelay(QObject):
    progress = Signal(str)
    finished = Signal(bool, str)


class SettingsPage(QWidget):
    def __init__(self, win) -> None:
        super().__init__()
        self._win = win
        self._running_locked = False
        self._loading = False
        self._dl_relay = _DownloadRelay(self)
        self._dl_relay.progress.connect(self._on_dl_progress)
        self._dl_relay.finished.connect(self._on_dl_finished)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(14, 10, 14, 14)
        layout.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        layout.addWidget(StrongBodyLabel("串流与协同设置", content))

        self.lock_banner = BodyLabel(
            "当前正在运行：编码格式、RDP 引擎/端口/账密与安卓设备镜像码率已锁定（切回「关闭」模式可修改）；"
            "RDP 分辨率/帧率/码率、共享 IME 与虚拟屏 DPI 支持热切换。",
            content,
        )
        self.lock_banner.setStyleSheet("color: #d97706; font-weight: 600;")
        self.lock_banner.setWordWrap(True)
        self.lock_banner.setVisible(False)
        layout.addWidget(self.lock_banner)

        # ---------- Card 1: 1) Virtual Display (Independent) ----------
        vdd_card = CardWidget(content)
        vl = QVBoxLayout(vdd_card)
        vl.setContentsMargins(16, 14, 16, 14)
        vl.setSpacing(10)
        vl.addWidget(StrongBodyLabel("① 虚拟屏幕设置（独立 · 拓展 / 共享模式）", vdd_card))

        vdd_res_row = QHBoxLayout()
        vdd_res_row.addWidget(BodyLabel("虚拟屏幕分辨率档位:", vdd_card))
        self.vdd_res_combo = ComboBox(vdd_card)
        for label, val in _VDD_TIERS:
            self.vdd_res_combo.addItem(label, userData=val)
        self.vdd_res_combo.currentIndexChanged.connect(self._on_vdd_setting_changed)
        vdd_res_row.addWidget(self.vdd_res_combo, 1)
        vl.addLayout(vdd_res_row)

        vdd_fps_row = QHBoxLayout()
        vdd_fps_row.addWidget(BodyLabel("虚拟屏幕刷新率 (24–240 Hz):", vdd_card))
        self.vdd_fps_spin = SpinBox(vdd_card)
        self.vdd_fps_spin.setRange(24, 240)
        vdd_fps_row.addWidget(self.vdd_fps_spin)
        vl.addLayout(vdd_fps_row)

        vdd_dpi_row = QHBoxLayout()
        vdd_dpi_row.addWidget(BodyLabel("Windows DPI 缩放（电脑投至安卓设备）:", vdd_card))
        self.dpi_combo = ComboBox(vdd_card)
        for label, val in _DPI_OPTIONS:
            self.dpi_combo.addItem(label, userData=val)
        self.dpi_combo.currentIndexChanged.connect(self._on_dpi_changed)
        vdd_dpi_row.addWidget(self.dpi_combo, 1)
        vl.addLayout(vdd_dpi_row)

        vdd_note = BodyLabel(
            "虚拟屏幕按设定档位与安卓设备屏幕比例自适应创建，DPI 缩放会直接应用到拓展/共享虚拟屏。",
            vdd_card,
        )
        vdd_note.setWordWrap(True)
        vl.addWidget(vdd_note)
        layout.addWidget(vdd_card)

        # ---------- Card 2: 2) PC -> Android Streaming ----------
        pc2a_card = CardWidget(content)
        pl = QVBoxLayout(pc2a_card)
        pl.setContentsMargins(16, 14, 16, 14)
        pl.setSpacing(10)
        pl.addWidget(StrongBodyLabel("② 电脑 → 安卓设备串流（电脑镜像 / 拓展 · 协议在首页切换）", pc2a_card))

        self.codec_hint_label = BodyLabel("视频编码格式", pc2a_card)
        self.codec_hint_label.setWordWrap(True)
        pl.addWidget(self.codec_hint_label)
        self.codec_combo = ComboBox(pc2a_card)
        self.codec_combo.addItem("HEVC (H.265 · 推荐)", userData="hevc")
        self.codec_combo.addItem("H.264 (AVC · 最佳兼容)", userData="h264")
        self.codec_combo.addItem("AV1 (需硬件支持)", userData="av1")
        pl.addWidget(self.codec_combo)

        p2a_res_row = QHBoxLayout()
        p2a_res_row.addWidget(BodyLabel("串流分辨率档位:", pc2a_card))
        self.res_tier_combo = ComboBox(pc2a_card)
        for label, val in _ALL_TIERS:
            self.res_tier_combo.addItem(label, userData=val)
        self.res_tier_combo.currentIndexChanged.connect(self._on_resolution_tier_changed)
        p2a_res_row.addWidget(self.res_tier_combo, 1)
        pl.addLayout(p2a_res_row)

        p2a_note = BodyLabel(
            "实际串流分辨率自动取 min(安卓设备分辨率, 设定档位, 串流源屏幕/虚拟屏分辨率)，"
            "实际帧率自动取 min(设定帧率, 串流源刷新率)。",
            pc2a_card,
        )
        p2a_note.setWordWrap(True)
        pl.addWidget(p2a_note)

        fps_row = QHBoxLayout()
        fps_row.addWidget(BodyLabel("串流帧率 (15–120 FPS):", pc2a_card))
        self.fps_spin = SpinBox(pc2a_card)
        self.fps_spin.setRange(15, 120)
        fps_row.addWidget(self.fps_spin)
        pl.addLayout(fps_row)

        br_row = QHBoxLayout()
        br_row.addWidget(BodyLabel("串流码率 (1.0–80.0 Mbps):", pc2a_card))
        self.bitrate_spin = DoubleSpinBox(pc2a_card)
        self.bitrate_spin.setRange(1.0, 80.0)
        self.bitrate_spin.setDecimals(1)
        self.bitrate_spin.setSingleStep(1.0)
        br_row.addWidget(self.bitrate_spin)
        pl.addLayout(br_row)
        layout.addWidget(pc2a_card)

        # ---------- Card 3: 3) Android -> PC Streaming + Continuity + Share IME ----------
        a2pc_card = CardWidget(content)
        sl = QVBoxLayout(a2pc_card)
        sl.setContentsMargins(16, 14, 16, 14)
        sl.setSpacing(10)
        sl.addWidget(StrongBodyLabel("③ 安卓设备 → 电脑串流（独立 · 镜像与流转新窗口）与共享输入法", a2pc_card))

        pm_res_row = QHBoxLayout()
        pm_res_row.addWidget(BodyLabel("串流分辨率档位:", a2pc_card))
        self.pm_res_combo = ComboBox(a2pc_card)
        for label, val in _ALL_TIERS:
            self.pm_res_combo.addItem(label, userData=val)
        self.pm_res_combo.currentIndexChanged.connect(self._on_a2pc_setting_changed)
        pm_res_row.addWidget(self.pm_res_combo, 1)
        sl.addLayout(pm_res_row)

        pm_fps_row = QHBoxLayout()
        pm_fps_row.addWidget(BodyLabel("串流帧率 (15–120 FPS):", a2pc_card))
        self.pm_fps_spin = SpinBox(a2pc_card)
        self.pm_fps_spin.setRange(15, 120)
        pm_fps_row.addWidget(self.pm_fps_spin)
        pm_fps_row.addWidget(BodyLabel("码率 (Mbps):", a2pc_card))
        self.pm_bitrate_spin = SpinBox(a2pc_card)
        self.pm_bitrate_spin.setRange(1, 30)
        pm_fps_row.addWidget(self.pm_bitrate_spin)
        sl.addLayout(pm_fps_row)

        a2pc_note = BodyLabel(
            "镜像主窗口最高不超过安卓设备物理分辨率（取 min(设备分辨率, 设定档位)）；"
            "顶部「↗ 新窗口打开」的应用流转窗口直接使用设定档位（可高于物理分辨率，比例跟随 PC 窗口自适应）。",
            a2pc_card,
        )
        a2pc_note.setWordWrap(True)
        sl.addWidget(a2pc_note)

        pm_opt_row = QHBoxLayout()
        pm_opt_row.addWidget(BodyLabel("默认窗口置顶", a2pc_card))
        self.pm_top_switch = SwitchButton(a2pc_card)
        pm_opt_row.addWidget(self.pm_top_switch)
        pm_opt_row.addSpacing(12)
        pm_opt_row.addWidget(BodyLabel("流转新窗口平板布局 (sw≥600dp)", a2pc_card))
        self.ac_tablet_switch = SwitchButton(a2pc_card)
        self.ac_tablet_switch.checkedChanged.connect(self._on_a2pc_setting_changed)
        pm_opt_row.addWidget(self.ac_tablet_switch)
        pm_opt_row.addStretch(1)
        sl.addLayout(pm_opt_row)

        ac_relaunch_row = QHBoxLayout()
        ac_relaunch_row.addWidget(BodyLabel("流转时重载应用以立即生效新分辨率/平板布局 (+)", a2pc_card))
        self.ac_relaunch_switch = SwitchButton(a2pc_card)
        self.ac_relaunch_switch.checkedChanged.connect(self._on_a2pc_setting_changed)
        ac_relaunch_row.addWidget(self.ac_relaunch_switch)
        ac_relaunch_row.addStretch(1)
        sl.addLayout(ac_relaunch_row)

        sl.addWidget(BodyLabel("共享模式输入方案 (IME · 支持运行中热切换并自动切换安卓默认输入法)", a2pc_card))
        self.ime_combo = ComboBox(a2pc_card)
        self.ime_combo.addItem("安卓端输入法（推荐 · UHID 虚拟键盘，自动恢复原三方拼音输入法）", userData=ImeMode.ANDROID.value)
        self.ime_combo.addItem("Windows 端一体化悬浮输入条（自动获焦与归还，自动切至配套输入法）", userData=ImeMode.WINDOWS.value)
        self.ime_combo.currentIndexChanged.connect(self._on_ime_mode_changed)
        sl.addWidget(self.ime_combo)

        ar_row = QHBoxLayout()
        ar_row.addWidget(BodyLabel("断线自动重连", a2pc_card))
        self.auto_reconnect = SwitchButton(a2pc_card)
        ar_row.addWidget(self.auto_reconnect)
        ar_row.addStretch(1)
        sl.addLayout(ar_row)

        self.apply_btn = PrimaryPushButton("保存并同步参数到安卓设备", a2pc_card)
        self.apply_btn.clicked.connect(self._on_apply)
        sl.addWidget(self.apply_btn)
        layout.addWidget(a2pc_card)

        # ---------- Card 4: RDP Protocol Settings ----------
        rdp_card = CardWidget(content)
        rl = QVBoxLayout(rdp_card)
        rl.setContentsMargins(16, 14, 16, 14)
        rl.setSpacing(8)
        rl.addWidget(StrongBodyLabel("RDP 协议参数", rdp_card))

        rl.addWidget(BodyLabel("RDP 服务端引擎（运行中锁定）", rdp_card))
        self.rdp_backend_combo = ComboBox(rdp_card)
        self.rdp_backend_combo.addItem("内置 IronRDP Server（免锁屏 · 支持家庭版与虚拟屏）", userData=RdpBackend.IRONRDP.value)
        self.rdp_backend_combo.addItem("FreeRDP Shadow（wfreerdp-shadow-cli）", userData=RdpBackend.FREERDP_SHADOW.value)
        self.rdp_backend_combo.addItem("Windows 原生远程桌面（:3389 · 仅专业版）", userData=RdpBackend.WINDOWS_RDP.value)
        rl.addWidget(self.rdp_backend_combo)

        rp_row = QHBoxLayout()
        rp_row.addWidget(BodyLabel("RDP 端口:", rdp_card))
        self.rdp_port_spin = SpinBox(rdp_card)
        self.rdp_port_spin.setRange(1024, 65535)
        rp_row.addWidget(self.rdp_port_spin)
        rl.addLayout(rp_row)

        cred_row = QHBoxLayout()
        self.rdp_user_edit = LineEdit(rdp_card)
        self.rdp_user_edit.setPlaceholderText("RDP 用户名")
        self.rdp_pass_edit = PasswordLineEdit(rdp_card)
        self.rdp_pass_edit.setPlaceholderText("RDP 密码")
        cred_row.addWidget(self.rdp_user_edit, 1)
        cred_row.addWidget(self.rdp_pass_edit, 1)
        rl.addLayout(cred_row)

        self.rdp_status_label = BodyLabel("状态: 检测中…", rdp_card)
        rl.addWidget(self.rdp_status_label)
        layout.addWidget(rdp_card)

        # ---------- Card 5: Moonlight (Sunshine / Apollo) Settings ----------
        ml_card = CardWidget(content)
        mll = QVBoxLayout(ml_card)
        mll.setContentsMargins(16, 14, 16, 14)
        mll.setSpacing(8)
        mll.addWidget(StrongBodyLabel("Moonlight 协议参数（Sunshine / Apollo）", ml_card))

        self.ml_status_label = BodyLabel("状态: 检测中…", ml_card)
        self.ml_status_label.setWordWrap(True)
        mll.addWidget(self.ml_status_label)

        ml_btn_row = QHBoxLayout()
        self.ml_download_btn = PrimaryPushButton("一键下载 Sunshine 便携版", ml_card)
        self.ml_download_btn.clicked.connect(self._download_sunshine)
        self.ml_refresh_btn = PushButton("刷新状态", ml_card)
        self.ml_refresh_btn.clicked.connect(self.refresh_backend_status)
        ml_btn_row.addWidget(self.ml_download_btn)
        ml_btn_row.addWidget(self.ml_refresh_btn)
        mll.addLayout(ml_btn_row)

        pin_row = QHBoxLayout()
        self.ml_pin_edit = LineEdit(ml_card)
        self.ml_pin_edit.setPlaceholderText("输入安卓设备显示的 4 位配对 PIN")
        self.ml_pin_btn = PushButton("完成配对", ml_card)
        self.ml_pin_btn.clicked.connect(self._submit_moonlight_pin)
        pin_row.addWidget(self.ml_pin_edit, 1)
        pin_row.addWidget(self.ml_pin_btn)
        mll.addLayout(pin_row)
        layout.addWidget(ml_card)

        layout.addStretch(1)
        self.load_from_settings(self._win.settings)
        self.refresh_backend_status()

    # ---- settings binding & runtime locks -----------------------------------
    @staticmethod
    def _select_combo_data(combo: ComboBox, value) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == value:
                combo.setCurrentIndex(i)
                return

    def load_from_settings(self, s: Settings) -> None:
        self._loading = True
        try:
            self._select_combo_data(self.vdd_res_combo, s.vdd_resolution)
            self.vdd_fps_spin.setValue(s.vdd_fps)
            self._select_combo_data(self.dpi_combo, s.pc_to_android_dpi)
            self._select_combo_data(self.codec_combo, s.codec)
            self._select_combo_data(self.res_tier_combo, s.resolution_tier)
            self.fps_spin.setValue(s.fps)
            self.bitrate_spin.setValue(s.bitrate_kbps / 1000.0)
            self._select_combo_data(self.pm_res_combo, s.phone_mirror_resolution)
            self.pm_fps_spin.setValue(s.phone_mirror_max_fps)
            self.pm_bitrate_spin.setValue(s.phone_mirror_bitrate_mbps)
            self.pm_top_switch.setChecked(s.phone_mirror_always_on_top)
            self.ac_tablet_switch.setChecked(s.app_cast_tablet_mode)
            self.ac_relaunch_switch.setChecked(s.app_cast_force_relaunch)
            self._select_combo_data(self.ime_combo, s.ime_mode)
            self._select_combo_data(self.rdp_backend_combo, s.rdp_backend)
            self.rdp_port_spin.setValue(s.rdp_port)
            self.rdp_user_edit.setText(s.rdp_username)
            self.rdp_pass_edit.setText(s.rdp_password)
            self.auto_reconnect.setChecked(s.auto_reconnect)
            self._sync_locks_and_codec()
        finally:
            self._loading = False

    def _on_vdd_setting_changed(self, *_args) -> None:
        if self._loading or not self.vdd_res_combo.isEnabled():
            return
        tier = self.vdd_res_combo.currentData() or "1080p"
        if self._win.settings.vdd_resolution == tier:
            return
        self._win.settings.vdd_resolution = tier
        ew, eh = compute_aspect_dimensions(tier, "16:9")
        self._win.settings.extend_w, self._win.settings.extend_h = ew, eh
        self._win.settings.save()
        self._win.on_settings_applied()

    def _on_dpi_changed(self, *_args) -> None:
        if self._loading:
            return
        dpi = int(self.dpi_combo.currentData() or 0)
        if self._win.settings.pc_to_android_dpi == dpi:
            return
        self._win.settings.pc_to_android_dpi = dpi
        self._win.settings.save()
        self._win.on_settings_applied()

    def _on_resolution_tier_changed(self, *_args) -> None:
        if self._loading or not self.res_tier_combo.isEnabled():
            return
        tier = self.res_tier_combo.currentData() or "native"
        if self._win.settings.resolution_tier == tier:
            return
        self._win.settings.resolution_tier = tier
        self._win.settings.save()
        self._win.on_settings_applied()

    def _on_a2pc_setting_changed(self, *_args) -> None:
        if self._loading:
            return
        s = self._win.settings
        s.phone_mirror_resolution = self.pm_res_combo.currentData() or "1080p"
        s.app_cast_tablet_mode = self.ac_tablet_switch.isChecked()
        s.app_cast_force_relaunch = self.ac_relaunch_switch.isChecked()
        s.save()

    def _on_ime_mode_changed(self, *_args) -> None:
        if self._loading:
            return
        mode = self.ime_combo.currentData() or ImeMode.ANDROID.value
        if self._win.settings.ime_mode == mode:
            return
        self._win.settings.ime_mode = mode
        self._win.settings.save()
        self._win.on_settings_applied()

    def set_running_locked(self, locked: bool) -> None:
        self._running_locked = locked
        self.lock_banner.setVisible(locked)
        self._sync_locks_and_codec()

    def _sync_locks_and_codec(self) -> None:
        is_rdp = self._win.settings.protocol == StreamProtocol.RDP.value
        locked = self._running_locked

        self.codec_combo.setEnabled((not is_rdp) and (not locked))
        if is_rdp:
            self._select_combo_data(self.codec_combo, "h264")
            self.codec_hint_label.setText(
                "视频编码格式（当前为 RDP：MS-RDPEGFX 规范仅支持 H.264；如需 H.265/AV1 请在首页切至 Moonlight）"
            )
        else:
            self._select_combo_data(self.codec_combo, self._win.settings.codec or "hevc")
            self.codec_hint_label.setText(
                "视频编码格式（Moonlight 生效：支持 HEVC / H.264 / AV1"
                + (" · 运行中已锁定" if locked else "")
                + "）"
            )

        ml_locked = locked and (not is_rdp)
        self.res_tier_combo.setEnabled(not ml_locked)
        self.fps_spin.setEnabled(not ml_locked)
        self.bitrate_spin.setEnabled(not ml_locked)

        # VDD resolution & DPI can update anytime (Extend rebuilds VDD cleanly; DPI applies live!)
        self.vdd_res_combo.setEnabled(not ml_locked)
        self.vdd_fps_spin.setEnabled(not locked)
        self.dpi_combo.setEnabled(True)

        self.rdp_backend_combo.setEnabled(not locked)
        self.rdp_port_spin.setEnabled(not locked)
        self.rdp_user_edit.setEnabled(not locked)
        self.rdp_pass_edit.setEnabled(not locked)
        self.pm_res_combo.setEnabled(True)  # new continuity windows pick up immediately!
        self.pm_fps_spin.setEnabled(True)
        self.pm_bitrate_spin.setEnabled(not locked)
        self.ac_tablet_switch.setEnabled(True)

    def read_settings(self, s: Settings) -> None:
        if self.codec_combo.isEnabled():
            s.codec = self.codec_combo.currentData() or "hevc"
        if self.res_tier_combo.isEnabled():
            s.resolution_tier = self.res_tier_combo.currentData() or "native"
        if self.fps_spin.isEnabled():
            s.fps = self.fps_spin.value()
        if self.bitrate_spin.isEnabled():
            s.bitrate_kbps = int(round(self.bitrate_spin.value() * 1000))
        if self.vdd_res_combo.isEnabled():
            s.vdd_resolution = self.vdd_res_combo.currentData() or "1080p"
            ew, eh = compute_aspect_dimensions(s.vdd_resolution, "16:9")
            s.extend_w, s.extend_h = ew, eh
        if self.vdd_fps_spin.isEnabled():
            s.vdd_fps = self.vdd_fps_spin.value()
        s.pc_to_android_dpi = int(self.dpi_combo.currentData() or 0)
        s.phone_mirror_resolution = self.pm_res_combo.currentData() or "1080p"
        s.phone_mirror_max_fps = self.pm_fps_spin.value()
        if not self._running_locked:
            s.rdp_backend = self.rdp_backend_combo.currentData() or RdpBackend.IRONRDP.value
            s.rdp_port = self.rdp_port_spin.value()
            s.rdp_username = self.rdp_user_edit.text().strip() or "screenconnect"
            s.rdp_password = self.rdp_pass_edit.text() or "screenconnect"
            s.phone_mirror_bitrate_mbps = self.pm_bitrate_spin.value()
        s.app_cast_tablet_mode = self.ac_tablet_switch.isChecked()
        s.app_cast_force_relaunch = self.ac_relaunch_switch.isChecked()
        s.ime_mode = self.ime_combo.currentData() or ImeMode.ANDROID.value
        s.phone_mirror_always_on_top = self.pm_top_switch.isChecked()
        s.auto_reconnect = self.auto_reconnect.isChecked()

    def _on_apply(self) -> None:
        self.read_settings(self._win.settings)
        self._win.settings.save()
        self._win.on_settings_applied()
        InfoBar.success("设置已保存", "串流参数已生效并同步到安卓设备", duration=2500, parent=self)

    def refresh_backend_status(self) -> None:
        rdp = self._win.rdp_host.detect_status()
        parts = []
        parts.append("IronRDP 已就绪" if rdp["ironrdp"] else "IronRDP 未编译")
        if rdp["freerdp_shadow"]:
            parts.append("FreeRDP-Shadow 已就绪")
        if rdp["windows_rdp"]:
            parts.append("Win原生RDP 在线")
        self.rdp_status_label.setText("状态: " + " · ".join(parts))

        ml = self._win.moonlight_host.detect_status()
        if ml["running"]:
            self.ml_status_label.setText(f"状态: Sunshine/Apollo 运行中 (:{ml['http_port']})")
            self.ml_download_btn.setEnabled(False)
        elif ml["installed"]:
            self.ml_status_label.setText(f"状态: 已安装 ({ml['path']})，切到 Moonlight 时自动启动")
            self.ml_download_btn.setEnabled(False)
        else:
            self.ml_status_label.setText("状态: 未检测到 Sunshine/Apollo（可点击下方一键下载便携版）")
            self.ml_download_btn.setEnabled(True)

    def _download_sunshine(self) -> None:
        self.ml_download_btn.setEnabled(False)
        self.ml_status_label.setText("状态: 正在下载 Sunshine 便携版…")

        def work() -> None:
            try:
                p = self._win.moonlight_host.download_portable_sunshine(
                    on_progress=self._dl_relay.progress.emit
                )
                self._dl_relay.finished.emit(True, f"Sunshine 便携版就绪: {p}")
            except Exception as exc:
                self._dl_relay.finished.emit(False, str(exc))

        threading.Thread(target=work, daemon=True, name="sunshine-dl").start()

    def _on_dl_progress(self, msg: str) -> None:
        self.ml_status_label.setText(f"状态: {msg}")

    def _on_dl_finished(self, ok: bool, msg: str) -> None:
        self.refresh_backend_status()
        if ok:
            InfoBar.success("Sunshine 下载完成", msg, duration=4000, parent=self)
        else:
            InfoBar.error("Sunshine 下载失败", msg, duration=5000, parent=self)

    def _submit_moonlight_pin(self) -> None:
        pin = self.ml_pin_edit.text().strip()
        if not pin:
            return
        ok = self._win.moonlight_host.submit_pin(pin)
        if ok:
            self.ml_pin_edit.clear()
            InfoBar.success("配对成功", "Moonlight PIN 配对完成", duration=2500, parent=self)
        else:
            InfoBar.error("配对失败", "请确认 Sunshine 已启动且 PIN 正确", duration=3500, parent=self)
