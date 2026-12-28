"""Hardware smoke test for the Parsec VDD extend/share virtual display.

Run from ``pc/`` with the project virtual environment:

    .venv\\Scripts\\python.exe tests\\vdd_smoke.py

Creates one 1920x1200@60Hz virtual display, verifies that it is a NEW
non-primary display and that the real primary display keeps its original
mode/position, then removes it and confirms there are no leftovers.
"""
from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from virtual_display import device
from virtual_display.manager import VirtualDisplaySession


def _mode(display: device.DisplayInfo) -> tuple[int, int, int, int, int]:
    return (display.x, display.y, display.width, display.height, display.hz)


def _attached() -> list[device.DisplayInfo]:
    return [d for d in device.list_displays() if d.attached]


def main() -> int:
    baseline = _attached()
    if device.attached_vdd_displays():
        print("ERROR: close existing virtual displays before running this test")
        return 1
    primary = next((d for d in baseline if d.primary), None)
    if primary is None:
        print("ERROR: no attached primary display found")
        return 1
    original = _mode(primary)
    print("BASELINE primary:", primary.device, primary.name, original)
    print("BASELINE attached:", [(d.device, d.name, d.primary) for d in baseline])

    session = VirtualDisplaySession(width=1920, height=1200, hz=60)
    created = None
    ok = False
    try:
        created = session.start()
        print("CREATED:", created.device, created.name, _mode(created),
              "primary=", created.primary, "id=", created.device_id)
        now = _attached()
        print("NOW attached:", [(d.device, d.name, d.primary, _mode(d),
                                 d.device_id) for d in now])
        real_primary = next((d for d in now if d.device == primary.device), None)
        if real_primary is None or not real_primary.primary:
            print("ERROR: original primary display disappeared")
        elif _mode(real_primary) != original:
            print("ERROR: original primary mode changed from", original,
                  "to", _mode(real_primary))
        elif created.device == primary.device or created.device in {
                d.device for d in baseline}:
            print("ERROR: manager selected a pre-existing display")
        elif created.primary:
            print("ERROR: manager selected a primary display")
        else:
            ok = True
            print("PASS: new non-primary VDD display; physical primary untouched")
        time.sleep(1.0)
    except Exception:
        traceback.print_exc()
    finally:
        try:
            session.stop()
        except Exception:
            traceback.print_exc()
        time.sleep(1.5)

    post = _attached()
    print("AFTER attached:", [(d.device, d.name, d.primary, _mode(d)) for d in post])
    real_primary = next((d for d in post if d.device == primary.device), None)
    no_vdd = not device.attached_vdd_displays()
    primary_restored = (real_primary is not None and real_primary.primary
                        and _mode(real_primary) == original)
    print("RESULT:", "PASS" if ok and no_vdd and primary_restored else "FAIL",
          "valid_new_display=", ok, "no_vdd_leftovers=", no_vdd,
          "primary_restored=", primary_restored)
    return 0 if ok and no_vdd and primary_restored else 2


if __name__ == "__main__":
    sys.exit(main())
