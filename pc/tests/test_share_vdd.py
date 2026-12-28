"""No hardware changes. Run from the project root with the PC venv."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from models import Mode
from ui.main_window import MainWindow
from virtual_display import VirtualDisplaySession, device, install, mode, vdd


class DriverTests(unittest.TestCase):
    def test_no_registry_key(self):
        with patch.object(mode._reg, "open", return_value=None), \
                patch.object(mode._reg, "open_slot") as slot:
            self.assertEqual(mode.list_presets(), [])
            slot.assert_not_called()

    def test_prefer_041(self):
        with patch.object(install.glob, "glob", return_value=[
                "parsec-vdd-0.41.0.0.exe", "parsec-vdd-0.45.0.0.exe"]):
            self.assertEqual(install.find_installer(), "parsec-vdd-0.41.0.0.exe")

    def test_install_only_if_missing_and_debounce_after_success(self):
        with patch.object(install, "_LAST_INSTALL_LAUNCH", 0), \
                patch.object(install, "find_installer", return_value="driver.exe"), \
                patch.object(vdd._driver, "status") as status, \
                patch.object(install, "_run_elevated") as run:
            for state in (vdd.DEVICE_OK, vdd.DEVICE_UNKNOWN_PROBLEM):
                status.return_value = state
                install.install()
            run.assert_not_called()
            status.return_value = vdd.DEVICE_NOT_INSTALLED
            run.side_effect = [OSError("cancel"), None]
            with self.assertRaises(OSError):
                install.install()
            install.install()
            install.install()
            self.assertEqual(run.call_count, 2)

    def test_never_reselect_cloned_primary_when_rotating(self):
        s = VirtualDisplaySession()
        s.driver_index = 0
        s.info = device.DisplayInfo(1, "second", "Parsec", "UID256", attached=True)
        primary = device.DisplayInfo(0, "first", "GPU", "UID256", attached=True, primary=True)
        with patch.object(device, "attached_vdd_displays", return_value=[primary]), \
                patch.object(device, "rotate_display") as rotate:
            self.assertIsNone(s.rotate(1080, 1920))
            rotate.assert_not_called()

    def test_clone_switch_and_failure_cleanup(self):
        primary = device.DisplayInfo(0, "first", "GPU", "UID256", attached=True,
                                     primary=True, width=3072, height=1920)
        new = device.DisplayInfo(1, "second", "Parsec", "UID256", attached=True)
        s = VirtualDisplaySession()
        with patch.multiple(vdd, is_installed=Mock(return_value=True),
                            is_reachable=Mock(return_value=True), keep_alive=Mock(return_value=True),
                            add_display=Mock(return_value=0), remove_display=Mock(return_value=True)), \
                patch.object(mode, "list_presets", return_value=[{"width": 1920, "height": 1080}]), \
                patch.object(device, "list_displays", return_value=[primary]), \
                patch.object(device, "attached_vdd_displays", side_effect=[[primary]] * 4 + [[primary, new]]), \
                patch.object(s, "_request_extend_topology", return_value=True) as extend, \
                patch.object(device, "supported_modes", side_effect=OSError("enumeration")) as modes:
            with self.assertRaisesRegex(OSError, "enumeration"):
                s.start()
            extend.assert_called_once()
            modes.assert_called_once_with("second")
            vdd.remove_display.assert_called_once_with(0)
            self.assertFalse(s.running)
            self.assertIsNone(s.info)


class ShareTests(unittest.TestCase):
    def test_reverse_window_close_does_not_leave_share(self):
        w = Mock(_mode=Mode.SHARE, _connected=True, _pad=None)
        w._phone_win.active_source = ""
        w._stop_phone_window = lambda **kw: MainWindow._stop_phone_window(w, **kw)
        MainWindow._on_phone_source_switch(w, "android_cast")
        w._enter_phone_mirror.assert_called_once_with(force_source="android_cast")
        w.settings.save.assert_not_called()
        w._phone_win.active_source = "android_cast"
        MainWindow._on_phone_window_closed(w)
        w.host.send_json.assert_called_once_with({"t": "phone_cast", "action": "stop"})
        w.set_mode.assert_not_called()
        w.share.leave.assert_not_called()

    def test_denied_does_not_stop_forward_windows(self):
        w = Mock(_mode=Mode.SHARE, _connected=True)
        w._phone_win.active_source = "android_cast"
        MainWindow._on_phone_cast_state(w, {"state": "denied"})
        w._stop_phone_window.assert_called_once_with(notify=False)
        w.set_mode.assert_not_called()
        w.share.leave.assert_not_called()


if __name__ == "__main__":
    unittest.main()
