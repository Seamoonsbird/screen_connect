"""App transfer and input routing without ADB."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from streaming.app_pad import AppPad, Task, encode_event, foreground
from ui.main_window import MainWindow


ACTIVITIES = """Display #7 (activities from top to bottom):
  * Task{abc #11 type=standard A=1:com.example.other mode=fullscreen}
    topResumedActivity=ActivityRecord{abc u0 com.example.other/.Main t11}
Display #0 (activities from top to bottom):
  * Task{def #22 type=standard A=2:com.example.note mode=fullscreen}
    topResumedActivity=ActivityRecord{def u0 com.example.note/.Main t22}
"""


class PadTests(unittest.TestCase):
    def test_select_requested_display_and_root_only(self):
        self.assertEqual(foreground(ACTIVITIES, 0), Task("com.example.note", 22))
        self.assertEqual(foreground(ACTIVITIES, 7), Task("com.example.other", 11))
        self.assertIsNone(foreground(ACTIVITIES, 8))
        for change in (("t22", "t23"), ("type=standard", "type=home"),
                       ("fullscreen", "multi-window"), ("com.example.note", "com.screenconnect.client")):
            self.assertIsNone(foreground(ACTIVITIES.replace(*change), 0))

    def test_pad_coordinates_and_bounds(self):
        event = dict(phase="move", tool="pen", pressure=.64, id=2, x=1, y=.25,
                     tilt=.12, orientation=.34, buttons=33, display=0)
        value = json.loads(encode_event(event, 1600, 1001))
        self.assertEqual((value["x"], value["y"]), (1599, 250))
        self.assertEqual((value["pressure"], value["buttons"]), (.64, 32))
        self.assertNotIn("display", value)
        for bad in ({"x": float("nan")}, {"tool": "other"}, {"id": -1}, {"phase": "start"}):
            self.assertIsNone(encode_event(event | bad, 1600, 1001))

    def test_late_packets_and_old_sessions_ignored(self):
        pad = AppPad("serial", Mock())
        packet = {"session": pad.token, "phase": "cancel"}
        self.assertFalse(pad.send(packet))
        pad.ready = True
        self.assertFalse(pad.send(packet | {"session": "stale"}))
        self.assertTrue(pad.send(packet))
        win = Mock(_pad=pad)
        MainWindow._on_pad_event(win, {"t": "pad_return", "session": "stale"})
        win._stop_phone_window.assert_not_called()
        MainWindow._on_pad_event(win, {"t": "pad_return", "session": pad.token})
        win._stop_phone_window.assert_called_once()

    def test_task_changed_during_creation(self):
        changed = Mock()
        pad = AppPad("serial", changed)
        pad._shell = Mock(side_effect=[ACTIVITIES, ACTIVITIES.replace("22", "23")])
        pad._find_display = Mock(return_value=7)
        pad._start_input = Mock()
        pad._run()
        self.assertEqual(changed.call_args.args[1], "error")
        self.assertEqual(pad._shell.call_count, 2)
        pad._start_input.return_value.stdin.close.assert_called_once()

    def test_transfer_leaves_main_display_free_until_return(self):
        # While the note stays on display 7, the tablet switches to a reader.
        moved = ACTIVITIES.replace("Display #7", "Display #TEMP").replace(
            "Display #0", "Display #7").replace("Display #TEMP", "Display #0")
        states = []

        def changed(pad, state, message):
            states.append(state)
            if state == "ready":
                pad.stop()

        pad = AppPad("serial", changed)
        pad._shell = Mock(side_effect=[ACTIVITIES, ACTIVITIES, "", moved, moved, ""])
        pad._find_display = Mock(return_value=7)
        pad._start_input = Mock()
        pad._run()
        self.assertEqual(states, ["open", "ready"])
        commands = [c.args[0] for c in pad._shell.call_args_list
                    if c.args[0] != "dumpsys activity activities"]
        self.assertEqual(commands, ["am display move-stack 22 7", "am display move-stack 22 0"])


if __name__ == "__main__":
    unittest.main()
