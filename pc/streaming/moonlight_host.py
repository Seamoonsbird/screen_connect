"""Zero-config bundled Moonlight Host Manager (headless portable Sunshine CLI).

Manages the bundled portable Sunshine binary in `tools/sunshine/sunshine.exe`
completely invisibly on behalf of ScreenConnect:
  - Isolated runtime directory (`pc/.sunshine_runtime/`) — never interferes with
    any user-installed Sunshine or opens a browser / tray icon.
  - Automatic CLI credential bootstrap (`sunshine.exe <conf> --creds ...`) so
    the user never touches Sunshine's Web UI.
  - Pre-seeded mTLS client certificate (`tools/sunshine/sc_client.crt` + `.p12`)
    injected into `sunshine_state.json` AND shipped to Android over the local
    WebSocket so pairing succeeds automatically (`PairStatus=1`) with zero PIN.
  - Dynamic `output_name` / `codec` configuration for PC Mirror vs Extend VDD.
"""
from __future__ import annotations

import base64
import json
import logging
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path

import httpx

from config import Settings

log = logging.getLogger("screenconnect.streaming.moonlight")

REPO_ROOT = Path(__file__).resolve().parents[2]
PC_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
PORTABLE_DIR = TOOLS_DIR / "sunshine"
RUNTIME_DIR = PC_ROOT / ".sunshine_runtime"

_CLIENT_CRT = PORTABLE_DIR / "sc_client.crt"
_CLIENT_P12 = PORTABLE_DIR / "sc_client.p12"
_CLIENT_P12_PASS = "screenconnect"
_INTERNAL_USER = "screenconnect"
_INTERNAL_PASS = "ScLocal#2026"

_INSTALL_CANDIDATES = (
    PORTABLE_DIR / "sunshine.exe",
    TOOLS_DIR / "apollo" / "sunshine.exe",
    Path(r"C:\Program Files\Apollo\sunshine.exe"),
    Path(r"C:\Program Files\Sunshine\sunshine.exe"),
    Path(r"C:\Program Files (x86)\Sunshine\sunshine.exe"),
)


class MoonlightHostManager:
    """Headless CLI lifecycle controller for ScreenConnect's bundled portable Sunshine."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._managed_by_us = False
        self._current_output_name: str = ""
        self._current_codec: str = ""
        self._unique_id: str = uuid.uuid4().hex.upper()[:16]

    # ---- detection & installation -------------------------------------------
    def find_host_binary(self) -> Path | None:
        """Prefer bundled `tools/sunshine/sunshine.exe` first for zero-config reliability."""
        bundled = PORTABLE_DIR / "sunshine.exe"
        if bundled.exists():
            return bundled
        if self._settings.moonlight_host_path:
            p = Path(self._settings.moonlight_host_path)
            if p.exists():
                return p
        for cand in _INSTALL_CANDIDATES:
            if cand.exists():
                return cand
        for exe in ("sunshine", "apollo"):
            found = shutil.which(exe)
            if found:
                return Path(found)
        return None

    def is_bundled(self) -> bool:
        return (PORTABLE_DIR / "sunshine.exe").exists()

    def is_host_listening(self) -> bool:
        try:
            with socket.create_connection(
                ("127.0.0.1", self._settings.moonlight_http_port), timeout=0.4
            ):
                return True
        except OSError:
            return False

    def detect_status(self) -> dict:
        exe = self.find_host_binary()
        return {
            "installed": exe is not None,
            "bundled": self.is_bundled(),
            "path": str(exe) if exe else "",
            "running": self.is_host_listening(),
            "prepaired": _CLIENT_CRT.exists() and _CLIENT_P12.exists(),
            "http_port": self._settings.moonlight_http_port,
            "https_port": self._settings.moonlight_https_port,
            "web_port": self._settings.moonlight_web_port,
        }

    def download_portable_sunshine(self, on_progress=None) -> Path:
        """Fallback downloader if `tools/sunshine/sunshine.exe` was manually deleted."""
        PORTABLE_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = TOOLS_DIR / "sunshine-portable.zip"
        urls = [
            "https://github.com/SunshineStream/Sunshine/releases/latest/download/Sunshine-Windows-AMD64-lite.zip",
            "https://github.com/LizardByte/Sunshine/releases/latest/download/Sunshine-Windows-AMD64-lite.zip",
        ]
        last_err: Exception | None = None
        for url in urls:
            try:
                if on_progress:
                    on_progress("正在下载 Sunshine 便携版…")
                req = urllib.request.Request(url, headers={"User-Agent": "ScreenConnect"})
                with urllib.request.urlopen(req, timeout=90) as resp, open(zip_path, "wb") as out:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if on_progress and total:
                            on_progress(f"下载 Sunshine: {done * 100 // total}%")
                break
            except Exception as exc:
                last_err = exc
        else:
            raise RuntimeError(f"下载 Sunshine 失败: {last_err}")

        if on_progress:
            on_progress("正在解压 Sunshine…")
        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(PORTABLE_DIR)
        finally:
            zip_path.unlink(missing_ok=True)

        for p in PORTABLE_DIR.rglob("sunshine.exe"):
            log.info("Portable Sunshine ready at %s", p)
            return p
        raise RuntimeError("解压完成但未找到 sunshine.exe")

    # ---- lifecycle & configuration ------------------------------------------
    def ensure_running(self, output_name: str = "", w: int = 1920, h: int = 1080) -> dict:
        """Start (or reconfigure) our headless bundled Sunshine for `output_name`.

        Returns full connection parameters (including pre-paired mTLS PKCS#12
        client credentials) for Android's `MoonlightStreamEngine`.
        """
        with self._lock:
            exe = self.find_host_binary()
            if exe is None and not self.is_host_listening():
                raise RuntimeError(
                    "未找到内置便携版 Sunshine（tools/sunshine/sunshine.exe）。"
                    "请检查 tools/sunshine 目录，或在设置页重新下载。"
                )

            want_codec = (self._settings.codec or "hevc").lower()
            need_restart = (
                self._managed_by_us
                and self._proc is not None
                and self._proc.poll() is None
                and (
                    output_name != self._current_output_name
                    or want_codec != self._current_codec
                )
            )
            if need_restart:
                log.info(
                    "Restarting managed Sunshine for config update (output=%r codec=%s)",
                    output_name, want_codec,
                )
                self._stop_locked()

            if exe is not None and not self.is_host_listening():
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                conf_file = self._prepare_runtime_files(output_name, want_codec)
                self._spawn_sunshine(exe, conf_file)
                self._wait_ready(timeout=40.0)
            elif output_name and output_name != self._current_output_name:
                self._api_update_config(output_name)

            self._current_output_name = output_name
            self._current_codec = want_codec
            return self.stream_info(w, h)

    def submit_pin(self, pin: str, client_name: str = "ScreenConnect-Android") -> bool:
        """Fallback PIN pairing via Sunshine Web API (unused when pre-paired mTLS cert is active)."""
        url = f"https://127.0.0.1:{self._settings.moonlight_web_port}/api/pin"
        user = _INTERNAL_USER if self._managed_by_us else self._settings.moonlight_username
        pwd = _INTERNAL_PASS if self._managed_by_us else self._settings.moonlight_password
        try:
            with httpx.Client(verify=False, trust_env=False, timeout=5.0) as client:
                r = client.post(
                    url,
                    json={"pin": pin, "name": client_name},
                    auth=(user, pwd),
                )
                ok = r.status_code == 200 and r.json().get("status") in (True, "true")
                log.info("Sunshine PIN pairing (%s) -> %s", pin, ok)
                return ok
        except Exception as exc:
            log.warning("Sunshine PIN pairing API failed: %s", exc)
            return False

    def _load_client_p12_b64(self) -> str:
        if _CLIENT_P12.exists():
            try:
                return base64.b64encode(_CLIENT_P12.read_bytes()).decode("ascii")
            except OSError as exc:
                log.warning("Failed reading bundled mTLS client p12: %s", exc)
        return ""

    def stream_info(self, w: int, h: int) -> dict:
        info = {
            "protocol": "moonlight",
            "httpPort": self._settings.moonlight_http_port,
            "httpsPort": self._settings.moonlight_https_port,
            "webPort": self._settings.moonlight_web_port,
            "appName": self._settings.moonlight_app_name or "Desktop",
            "w": w,
            "h": h,
            "fps": self._settings.fps,
            "bitrateKbps": self._settings.bitrate_kbps,
            "codec": self._settings.codec,
            "outputName": self._current_output_name,
        }
        p12_b64 = self._load_client_p12_b64()
        if p12_b64:
            info["clientP12B64"] = p12_b64
            info["clientP12Pass"] = _CLIENT_P12_PASS
        return info

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        if self._managed_by_us and self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._managed_by_us = False
            log.info("Managed Sunshine process stopped")

    # ---- headless runtime config & pre-pairing ------------------------------
    def _prepare_runtime_files(self, output_name: str, codec: str) -> Path:
        """Write isolated `apps.json`, pre-paired `sunshine_state.json`, and `sunshine.conf`."""
        apps_file = RUNTIME_DIR / "apps.json"
        apps_data = {
            "env": {},
            "apps": [
                {
                    "name": self._settings.moonlight_app_name or "Desktop",
                    "image-path": "desktop.png",
                }
            ],
        }
        apps_file.write_text(json.dumps(apps_data, indent=2), encoding="utf-8")

        state_file = RUNTIME_DIR / "sunshine_state.json"
        if _CLIENT_CRT.exists():
            cert_pem = _CLIENT_CRT.read_text(encoding="ascii")
            state_data: dict = {}
            if state_file.exists():
                try:
                    state_data = json.loads(state_file.read_text(encoding="utf-8"))
                except Exception:
                    state_data = {}
            root = state_data.setdefault("root", {})
            root.setdefault("uniqueid", self._unique_id)
            devices = root.setdefault("named_devices", [])
            if not any(d.get("cert") == cert_pem for d in devices if isinstance(d, dict)):
                devices.append({
                    "uuid": str(uuid.uuid4()),
                    "name": "ScreenConnect-Android",
                    "cert": cert_pem,
                })
            state_file.write_text(json.dumps(state_data, indent=2), encoding="utf-8")

        conf_file = RUNTIME_DIR / "sunshine.conf"
        conf_lines = [
            "sunshine_name = ScreenConnect-PC",
            f"port = {self._settings.moonlight_http_port}",
            "system_tray = disabled",
            "controller = disabled",
            "upnp = off",
            "notify_pre_releases = disabled",
            "origin_web_ui_allowed = pc",
            "min_threads = 2",
            "capture = ddx",
            f"hevc_mode = {'2' if codec == 'hevc' else '1'}",
            f"av1_mode = {'2' if codec == 'av1' else '0'}",
            f"file_state = {state_file}",
            f"file_apps = {apps_file}",
            f"credentials_file = {RUNTIME_DIR / 'creds.json'}",
            f"pkey = {RUNTIME_DIR / 'sunshine.key'}",
            f"cert = {RUNTIME_DIR / 'sunshine.crt'}",
        ]
        if output_name:
            conf_lines.append(f"output_name = {output_name}")
        conf_file.write_text("\n".join(conf_lines) + "\n", encoding="utf-8")
        return conf_file

    def _spawn_sunshine(self, exe: Path, conf_file: Path) -> None:
        """Silently seed internal CLI credentials (if missing) and launch Sunshine headless."""
        creds_file = RUNTIME_DIR / "creds.json"
        if not creds_file.exists():
            try:
                r = subprocess.run(
                    [str(exe), str(conf_file), "--creds", _INTERNAL_USER, _INTERNAL_PASS],
                    cwd=str(exe.parent),
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                log.info("Headless Sunshine CLI creds bootstrap rc=%s", r.returncode)
            except (OSError, subprocess.SubprocessError) as exc:
                log.warning("Sunshine --creds bootstrap warning: %s", exc)

        log.info("Launching headless bundled Sunshine: %s %s", exe, conf_file)
        self._proc = subprocess.Popen(
            [str(exe), str(conf_file)],
            cwd=str(exe.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._managed_by_us = True
        threading.Thread(
            target=self._drain_logs, args=(self._proc,),
            daemon=True, name="sunshine-log",
        ).start()

    @staticmethod
    def _drain_logs(proc: subprocess.Popen) -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            s = line.strip()
            if s:
                log.debug("[sunshine] %s", s)

    def _wait_ready(self, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_host_listening():
                return
            if self._proc is not None and self._proc.poll() is not None:
                log.error("Sunshine exited early with code %s", self._proc.returncode)
                return
            time.sleep(0.2)
        log.warning("Sunshine HTTP port %d not listening after %.1fs",
                    self._settings.moonlight_http_port, timeout)

    def _api_update_config(self, output_name: str) -> None:
        url = f"https://127.0.0.1:{self._settings.moonlight_web_port}/api/config"
        user = _INTERNAL_USER if self._managed_by_us else self._settings.moonlight_username
        pwd = _INTERNAL_PASS if self._managed_by_us else self._settings.moonlight_password
        try:
            with httpx.Client(verify=False, trust_env=False, timeout=3.0) as client:
                client.post(
                    url,
                    json={"output_name": output_name},
                    auth=(user, pwd),
                )
        except Exception as exc:
            log.debug("Sunshine API config update skipped: %s", exc)
