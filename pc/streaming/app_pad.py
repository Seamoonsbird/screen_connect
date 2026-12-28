"""Move a single existing Android task and route pad gestures to its display."""
from __future__ import annotations

import json
import logging
import math
import queue
import re
import secrets
import subprocess
import threading
from dataclasses import dataclass

from adb import _LAUNCHER_PACKAGES, find_adb, run_adb

log = logging.getLogger("screenconnect.app_pad")
CLIENT = "com.screenconnect.client"


@dataclass(frozen=True)
class Task:
    package: str
    number: int


def foreground(text: str, display: int) -> Task | None:
    """Only accept a resumed standard root task. Never move a split-screen group."""
    section = re.search(
        rf"(?ms)^Display #{display}\b[^\n]*\n(.*?)(?=^Display #|\Z)", text)
    if not section:
        return None
    body = section[1]
    for task in re.split(r"(?m)(?=^  \* Task\{)", body):
        root = re.match(r"  \* Task\{[^\n]*?#(\d+) type=standard\b([^\n]*)", task)
        if not root or "mode=multi-window" in root[2]:
            continue
        top = re.search(
            r"(?:topResumedActivity=|mResumedActivity:\s*)ActivityRecord\{[^}\n]*?"
            r"\bu\d+ ([\w.]+)/[^}\n]*? t(\d+)\b", task)
        if top and top[2] == root[1] and top[1] not in _LAUNCHER_PACKAGES | {CLIENT}:
            return Task(top[1], int(top[2]))
    return None


def encode_event(data: dict, width: int, height: int) -> bytes | None:
    """Only pass known, bounded fields through stdin, never to an ADB command."""
    phase = data.get("phase")
    if phase == "cancel":
        return b'{"phase":"cancel"}\n'
    if phase not in ("down", "move", "up", "hover", "exit"):
        return None
    if data.get("tool") not in ("pen", "finger", "eraser"):
        return None
    if type(data.get("id")) is not int or not 0 <= data["id"] < 10:
        return None
    msg = {key: data[key] for key in ("phase", "tool", "id")}
    if "x" not in data or "y" not in data:
        return None
    for key in ("x", "y", "pressure", "tilt", "orientation"):
        value = data.get(key, 0)
        if type(value) not in (int, float) or not -10 <= value <= 10 or not math.isfinite(value):
            return None
        msg[key] = value
    msg["x"] = min(1, max(0, msg["x"])) * (width - 1)
    msg["y"] = min(1, max(0, msg["y"])) * (height - 1)
    msg["buttons"] = data["buttons"] & 96 if type(data.get("buttons")) is int else 0
    return (json.dumps(msg, separators=(",", ":")) + "\n").encode("ascii")


class AppPad:
    """Single owner for the lifetime of one transferred task and input pipe."""

    def __init__(self, serial: str, changed):
        self.serial = serial
        self.token = secrets.token_hex(8)
        self.name = "ScreenConnect-Pad-" + self.token
        self.task: Task | None = None
        self.display = 0
        self.size = (0, 0)
        self.ready = False
        self._changed = changed
        self._stop = threading.Event()
        self._events: queue.Queue[bytes] = queue.Queue(128)
        self._thread = threading.Thread(target=self._run, daemon=True, name="app-pad")

    def _shell(self, command):
        result = run_adb(["shell", command], serial=self.serial, timeout=3)
        if not result or result.returncode:
            raise RuntimeError("ADB 命令失败，请检查设备连接和调试权限")
        return result.stdout

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def send(self, data):
        if not self.ready or data.get("session") != self.token:
            return False
        event = encode_event(data, *self.size)
        if not event:
            return False
        try:
            self._events.put_nowait(event)
        except queue.Full:
            # Never let a delayed release leave a stuck stroke.
            while not self._events.empty():
                try:
                    self._events.get_nowait()
                except queue.Empty:
                    break
            self._events.put_nowait(encode_event({"phase": "cancel"}, *self.size))
            return False
        return True

    def _find_display(self):
        out = self._shell("cmd display get-displays")
        match = re.search(r'Display id (\d+): DisplayInfo\{"' + re.escape(self.name) + r'",', out)
        return int(match[1]) if match else 0

    def _start_input(self):
        apk = self._shell(f"pm path {CLIENT}").splitlines()
        path = next((line[8:] for line in apk if line.startswith("package:") and line.endswith("/base.apk")), "")
        if not re.fullmatch(r"/data/app/[\w./~+=-]+/base\.apk", path):
            raise RuntimeError("请在安卓端安装本分支的新版 ScreenConnect")
        command = (f"CLASSPATH={path} exec app_process / {CLIENT}.PadInput "
                   f"{self.display} {self.name}")
        proc = subprocess.Popen(
            [find_adb(), "-s", self.serial, "shell", "-T", command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        started = threading.Event()

        def read():
            for line in proc.stdout:
                if line.strip() == b"PAD_READY":
                    started.set()
                else:
                    log.debug("pad: %s", line.decode(errors="replace").strip())

        threading.Thread(target=read, daemon=True, name="pad-status").start()
        for _ in range(50):
            if self._stop.is_set() or proc.poll() is not None:
                break
            if started.wait(0.1):
                return proc
        proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
        raise RuntimeError("数位板初始化失败，请确认已安装新版安卓端且系统支持独立屏输入")

    def _run(self):
        proc = None
        moved = False
        error = ""
        try:
            self.task = foreground(self._shell("dumpsys activity activities"), 0)
            if not self.task:
                raise RuntimeError("请先在安卓主屏全屏打开要移入的应用，再点击移入")
            self._changed(self, "open", "")
            for _ in range(45):
                if self._stop.wait(0.2):
                    return
                self.display = self._find_display()
                if self.display > 0:
                    break
            if not self.display:
                raise RuntimeError("未找到独立安卓屏，请检查 scrcpy 和 ADB")
            proc = self._start_input()
            if self._stop.is_set():
                return
            if foreground(self._shell("dumpsys activity activities"), 0) != self.task:
                raise RuntimeError("前台应用已切换，请重新移入")
            self._shell(f"am display move-stack {self.task.number} {self.display}")
            moved = True
            for _ in range(12):
                if self._stop.wait(0.2):
                    return
                if foreground(self._shell("dumpsys activity activities"), self.display) == self.task:
                    break
            else:
                raise RuntimeError("系统或应用不允许移动此任务，可改用普通镜像")
            if self._stop.is_set():
                return
            self.ready = True
            self._changed(self, "ready", "")
            while not self._stop.is_set():
                if proc.poll() is not None:
                    raise RuntimeError("数位板连接中断，请检查 ADB 和输入权限")
                try:
                    event = self._events.get(timeout=0.1)
                except queue.Empty:
                    continue
                proc.stdin.write(event)
                proc.stdin.flush()
        except Exception as exc:
            log.warning("pad session: %s", exc)
            error = str(exc)
        finally:
            self.ready = False
            if proc:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=0.6)
                except (OSError, subprocess.TimeoutExpired):
                    proc.terminate()
            if moved:
                try:
                    if foreground(self._shell("dumpsys activity activities"), self.display) == self.task:
                        self._shell(f"am display move-stack {self.task.number} 0")
                except RuntimeError:
                    log.warning("Task return deferred to virtual display removal")
            if not self._stop.is_set():
                self._changed(self, "error", error)
