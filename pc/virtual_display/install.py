"""Parsec VDD driver: detect / install / uninstall.

The installer is vendored at <project root>\\tools\\parsec-vdd-*.exe (official
Parsec build, GPLv3). Detection reads the driver state via SetupDi/CfgMgr32;
install runs the exe with /S elevated (UAC, user-initiated only); uninstall
deletes the driver package via pnputil. Nothing here runs automatically --
the UI card calls these on button clicks.
"""

from __future__ import annotations

import ctypes
import glob
import logging
import os
import subprocess
import threading
import time

from . import vdd

log = logging.getLogger("screenconnect.virtual_display.install")

TOOLS_DIR_NAME = "tools"
_INSTALL_GUARD = threading.Lock()
_LAST_INSTALL_LAUNCH = 0.0
_INSTALL_COOLDOWN_S = 20.0


def _project_root() -> str:
    # pc/virtual_display/install.py -> screen_connect project root (2 levels up)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _tools_dir() -> str:
    return os.path.join(_project_root(), TOOLS_DIR_NAME)


def _version_key(path: str):
    """Parse 'parsec-vdd-<A.B.C...>.exe' into a comparable tuple."""
    import re
    m = re.search(r"parsec-vdd-(\d+(?:\.\d+)*)\.exe$", os.path.basename(path))
    if not m:
        return (0,)
    return tuple(int(x) for x in m.group(1).split("."))


# Prefer the version verified on the affected Windows host. Projection mode
# can also cause cloning, independently of the installed driver version.
_STABLE_VDD_VERSION = (0, 41)


def find_installer() -> str | None:
    """Locate the vendored parsec-vdd installer exe in tools/ (any version;
    the known-stable 0.41 wins when bundled, otherwise highest version)."""
    matches = glob.glob(os.path.join(_tools_dir(), "parsec-vdd-*.exe"))
    if not matches:
        return None
    return max(matches, key=lambda p: (
        1 if _version_key(p)[:2] == _STABLE_VDD_VERSION else 0,
        _version_key(p),
    ))


def detect() -> dict:
    """Driver state for the UI card: {'installed': bool, 'version': str,
    'installer': str | None}."""
    status = vdd._driver.status()
    installed = status not in (vdd.DEVICE_NOT_INSTALLED, vdd.DEVICE_INACCESSIBLE)
    version = ""
    if status == vdd.DEVICE_OK:
        try:
            if vdd._driver.open():
                version = vdd._driver.version()
        except Exception:
            version = ""
    return {"installed": installed, "version": version, "status": status,
            "installer": find_installer()}


def _run_elevated(cmd: list[str]) -> None:
    """Run cmd elevated via ShellExecuteW 'runas' (UAC prompt)."""
    exe, rest = cmd[0], cmd[1:]
    ret = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", exe, subprocess.list2cmdline(rest), None, 1)
    if ret <= 32:
        raise OSError(f"elevation failed (code {ret})")
    log.info("elevated: %s", " ".join(cmd))
    # ShellExecuteW already launched the command. Its arguments (e.g. /S)
    # are not a second executable.


def install() -> None:
    """Install the driver. User-initiated only: elevates and runs the
    vendored installer silently (/S)."""
    global _LAST_INSTALL_LAUNCH
    installer = find_installer()
    if not installer:
        raise FileNotFoundError(
            f"vendored installer not found: put parsec-vdd-*.exe into "
            f"{_tools_dir()}")
    # The installer creates a new root-enumerated adapter on every launch.
    # Multiple clicks while an elevated install is still in flight (or on a
    # driver that is already healthy) used to leave duplicate VDD adapters
    # behind and made the desktop flicker. Serialize and debounce launches.
    with _INSTALL_GUARD:
        now = time.monotonic()
        status = vdd._driver.status()
        if status == vdd.DEVICE_INACCESSIBLE:
            raise RuntimeError("无法检查 Parsec VDD 状态，已取消安装以避免重复添加")
        if status != vdd.DEVICE_NOT_INSTALLED:
            log.info("Parsec VDD already installed; skipping duplicate installer launch")
            return
        if _LAST_INSTALL_LAUNCH and now - _LAST_INSTALL_LAUNCH < _INSTALL_COOLDOWN_S:
            log.info("Parsec VDD installer was launched %.1fs ago; skipping duplicate launch",
                     now - _LAST_INSTALL_LAUNCH)
            return
        log.info("installing driver: %s /S", installer)
        _run_elevated([installer, "/S"])
        _LAST_INSTALL_LAUNCH = time.monotonic()


def uninstall() -> None:
    """Uninstall the driver: elevated pnputil deletes the driver package
    (removes the Root\\Parsec\\VDA device along with it)."""
    ps = r"""
$ErrorActionPreference = 'Stop'
$d = Get-CimInstance Win32_PnPSignedDriver |
    Where-Object { $_.DeviceName -like '*Parsec Virtual Display Adapter*' }
if (-not $d) { Write-Error 'driver not found'; exit 1 }
$inf = @($d)[0].InfName
if (-not $inf) { Write-Error 'no inf name'; exit 1 }
pnputil /delete-driver $inf /uninstall /force
"""
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps]
    _run_elevated(cmd)
    log.info("driver package deleted (inf %r)", "n/a (elevated)")
