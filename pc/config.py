"""Persistent user settings for ScreenConnect PC."""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from models import ImeMode, RdpBackend, StreamProtocol

log = logging.getLogger("screenconnect.config")

SETTINGS_PATH = Path(__file__).resolve().parent / "settings.json"


@dataclass
class Settings:
    # ---- Dual streaming protocol (RDP / Moonlight) ----
    protocol: str = StreamProtocol.RDP.value      # "rdp" | "moonlight"
    codec: str = "hevc"                           # "hevc" | "h264" | "av1"
    # 1. PC -> Android stream resolution tier & FPS (capped to min(android, setting, source))
    resolution_tier: str = "native"               # native | 360p | 540p | 720p | 1080p | 1440p | 2160p
    fps: int = 60                                 # 15..120 FPS
    bitrate_kbps: int = 12000                     # 1000..80000 kbps
    scale: float = 1.0                            # derived from resolution_tier + source screen
    preset: str = "fast"

    # ---- RDP settings ----
    rdp_backend: str = RdpBackend.IRONRDP.value   # "ironrdp" | "freerdp_shadow" | "windows_rdp"
    rdp_port: int = 3390                          # 3390 for IronRDP/FreeRDP-shadow; 3389 for native
    rdp_username: str = "screenconnect"
    rdp_password: str = "screenconnect"
    freerdp_shadow_path: str = ""                 # optional path to wfreerdp-shadow-cli.exe

    # ---- Moonlight (Sunshine / Apollo) settings ----
    moonlight_host_path: str = ""                 # auto-detected or portable tools/sunshine/sunshine.exe
    moonlight_http_port: int = 47989
    moonlight_https_port: int = 47984
    moonlight_web_port: int = 47990
    moonlight_username: str = "screenconnect"
    moonlight_password: str = "screenconnect123"
    moonlight_app_name: str = "Desktop"

    # 2. Android -> PC stream resolution tier & FPS (independent; main mirror caps at device res,
    #    continuity child windows use the setting directly and may exceed physical device res!)
    phone_mirror_source: str = "scrcpy"           # "scrcpy" | "android_cast"
    phone_mirror_resolution: str = "1080p"        # native | 360p | 540p | 720p | 1080p | 1440p | 2160p
    phone_mirror_bitrate_mbps: int = 8
    phone_mirror_max_fps: int = 60                # 15..120 FPS
    phone_mirror_always_on_top: bool = True

    # ---- Single-App Continuity options (launched from top bar '↗ 新窗口打开') ----
    app_cast_tablet_mode: bool = False            # independent toggle: tablet sw600dp layout
    app_cast_force_relaunch: bool = True          # '+' prefix so app adopts new display density/orientation

    # ---- Share Mode & IME settings ----
    ime_mode: str = ImeMode.ANDROID.value         # "android" | "windows"
    android_prev_ime: str = ""                    # remembered 3rd-party Android IME ID for auto-restore
    share_window_fps: int = 24                    # FPS for floating Windows app overlays in share mode
    share_window_quality: int = 75                # JPEG quality for floating overlays

    # 3. Virtual Display (Parsec VDD) resolution tier, refresh rate & Windows DPI scale (independent)
    auto_reconnect: bool = True
    tablet_ip: str = ""
    tablet_port: int = 8765
    vdd_resolution: str = "1080p"                 # 720p | 1080p | 1440p | 2160p
    vdd_fps: int = 60                             # 24..240 Hz
    pc_to_android_dpi: int = 0                    # 0 = Auto, or 100/125/150/175/200/225/250 (%)
    # Backward-compatible aliases kept synced with vdd_resolution/vdd_fps
    extend_resolution: str = "1080p"
    extend_w: int = 1920
    extend_h: int = 1080
    extend_hz: int = 60

    def to_wire_params(self) -> dict:
        """Settings subset synchronized with the Android client."""
        return {
            "protocol": self.protocol,
            "codec": self.codec,
            "fps": self.fps,
            "bitrateKbps": self.bitrate_kbps,
            "resolutionTier": self.resolution_tier,
            "vddResolution": self.vdd_resolution,
            "vddFps": self.vdd_fps,
            "pcToAndroidDpi": self.pc_to_android_dpi,
            "androidToPcResolution": self.phone_mirror_resolution,
            "androidToPcFps": self.phone_mirror_max_fps,
            "scale": self.scale,
            "rdpPort": 3389 if self.rdp_backend == RdpBackend.WINDOWS_RDP.value else self.rdp_port,
            "rdpBackend": self.rdp_backend,
            "moonlightHttpPort": self.moonlight_http_port,
            "moonlightHttpsPort": self.moonlight_https_port,
            "imeMode": self.ime_mode,
            "phoneMirrorSource": self.phone_mirror_source,
        }

    def apply_wire_params(self, data: dict) -> bool:
        """Apply streaming parameters updated from Android; returns True if changed."""
        changed = False
        mapping = {
            "protocol": ("protocol", str),
            "codec": ("codec", str),
            "fps": ("fps", int),
            "bitrateKbps": ("bitrate_kbps", int),
            "resolutionTier": ("resolution_tier", str),
            "vddResolution": ("vdd_resolution", str),
            "vddFps": ("vdd_fps", int),
            "pcToAndroidDpi": ("pc_to_android_dpi", int),
            "androidToPcResolution": ("phone_mirror_resolution", str),
            "androidToPcFps": ("phone_mirror_max_fps", int),
            "scale": ("scale", float),
            "imeMode": ("ime_mode", str),
            "rdpBackend": ("rdp_backend", str),
            "phoneMirrorSource": ("phone_mirror_source", str),
        }
        for wire_key, (attr, cast) in mapping.items():
            if wire_key in data and data[wire_key] is not None:
                try:
                    val = cast(data[wire_key])
                    if getattr(self, attr) != val:
                        setattr(self, attr, val)
                        changed = True
                except (TypeError, ValueError):
                    pass
        if changed:
            self.extend_resolution = self.vdd_resolution
            self.extend_hz = self.vdd_fps
            self.save()
        return changed

    def save(self, path: Path = SETTINGS_PATH) -> None:
        try:
            self.extend_resolution = self.vdd_resolution
            self.extend_hz = self.vdd_fps
            path.write_text(
                json.dumps(asdict(self), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            log.warning("Failed to save settings: %s", exc)

    @classmethod
    def load(cls, path: Path = SETTINGS_PATH) -> "Settings":
        s = cls()
        if not path.exists():
            return s
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for k, v in raw.items():
                if hasattr(s, k):
                    setattr(s, k, v)
            # Migrate legacy extend_resolution / extend_hz -> vdd_resolution / vdd_fps
            if "vdd_resolution" not in raw and raw.get("extend_resolution"):
                s.vdd_resolution = str(raw["extend_resolution"])
            if "vdd_fps" not in raw and raw.get("extend_hz"):
                s.vdd_fps = int(raw["extend_hz"])
            if s.phone_mirror_source not in ("scrcpy", "android_cast"):
                s.phone_mirror_source = "scrcpy"
            s.extend_resolution = s.vdd_resolution
            s.extend_hz = s.vdd_fps
        except Exception as exc:
            log.warning("Failed to load settings (%s); using defaults", exc)
        return s
