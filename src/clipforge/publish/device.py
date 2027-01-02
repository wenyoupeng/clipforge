import re
import shutil
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from clipforge.config import get_settings
from clipforge.notify import notify_low_battery
from clipforge.pipeline.common import run_command, run_process_bytes


class ElementNotFoundError(RuntimeError):
    pass


def _adb_binary() -> str:
    return shutil.which("adb") or "/usr/bin/adb"


class ADBDevice:
    def __init__(self, serial: str | None = None) -> None:
        settings = get_settings()
        self.serial = serial or settings.adb_serial
        if not self.serial:
            raise ValueError("PUBLISHER_TYPE=adb 需要配置 ADB_SERIAL")

    def adb_raw(self, args: list[str], timeout: int = 30) -> str:
        result = run_command([_adb_binary(), *args], timeout=timeout)
        return result.stdout

    def adb(self, args: list[str], timeout: int = 30) -> str:
        result = run_command([_adb_binary(), "-s", self.serial, *args], timeout=timeout)
        return result.stdout

    def connect_wireless(self) -> None:
        if ":" not in self.serial:
            return
        result = run_command([_adb_binary(), "connect", self.serial], timeout=15)
        output = (result.stdout + result.stderr).lower()
        if "connected" not in output and "already connected" not in output:
            raise RuntimeError(f"无线 ADB 连接失败: {result.stdout.strip()}")

    def state(self) -> str:
        return self.adb(["get-state"], timeout=10).strip()

    def device_model(self) -> str:
        output = self.adb(["shell", "getprop", "ro.product.model"], timeout=10).strip()
        return output or "未知型号"

    def screen_on(self) -> bool | None:
        try:
            output = self.adb(["shell", "dumpsys", "power"], timeout=10)
        except RuntimeError:
            return None
        wakefulness = re.search(r"mWakefulness=([A-Za-z]+)", output)
        if wakefulness:
            return wakefulness.group(1).lower() in {"awake", "awake_or_dreaming"}
        display_state = re.search(r"Display Power: state=([A-Z]+)", output)
        if display_state:
            return display_state.group(1).upper() == "ON"
        screen_on = re.search(r"mScreenOn=(true|false)", output)
        if screen_on:
            return screen_on.group(1) == "true"
        return None

    def status_snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "serial": self.serial,
            "online": False,
            "state": "unknown",
            "model": "",
            "battery": None,
            "screen_on": None,
        }
        try:
            self.connect_wireless()
            state = self.state()
            snapshot["state"] = state
            snapshot["online"] = state == "device"
            if state == "device":
                snapshot["model"] = self.device_model()
                snapshot["battery"] = self.battery_percent()
                snapshot["screen_on"] = self.screen_on()
        except Exception as exc:
            snapshot["error"] = str(exc)[:180]
        return snapshot

    def wake(self) -> dict[str, Any]:
        self.connect_wireless()
        self.adb(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], timeout=10)
        try:
            self.adb(["shell", "wm", "dismiss-keyguard"], timeout=10)
        except RuntimeError:
            self.adb(["shell", "input", "keyevent", "KEYCODE_MENU"], timeout=10)
        return self.status_snapshot()

    def reconnect(self) -> dict[str, Any]:
        if ":" in self.serial:
            with suppress(RuntimeError):
                self.adb_raw(["disconnect", self.serial], timeout=10)
            self.connect_wireless()
        return self.status_snapshot()

    def ensure_ready(self) -> int:
        self.connect_wireless()
        state = self.state()
        if state != "device":
            raise RuntimeError(f"ADB 设备未就绪: {state}")
        self.adb(["shell", "input", "keyevent", "224"], timeout=10)
        time.sleep(0.8)
        self.adb(["shell", "input", "keyevent", "82"], timeout=10)
        time.sleep(0.5)
        width, height = self.screen_size()
        self.adb(
            [
                "shell",
                "input",
                "swipe",
                str(width // 2),
                str(round(height * 0.9)),
                str(width // 2),
                str(round(height * 0.1)),
                "300",
            ],
            timeout=10,
        )
        percent = self.battery_percent()
        if percent < 20:
            notify_low_battery(self.serial, percent)
        return percent

    def battery_percent(self) -> int:
        output = self.adb(["shell", "dumpsys", "battery"], timeout=10)
        match = re.search(r"level:\s*(\d+)", output)
        return int(match.group(1)) if match else 100

    def push_media(self, local_path: Path, remote_name: str) -> str:
        remote_path = f"/sdcard/DCIM/Camera/{remote_name}"
        self.adb(["shell", "mkdir", "-p", "/sdcard/DCIM/Camera"], timeout=10)
        needs_push = True
        try:
            size_output = self.adb(["shell", "stat", "-c", "%s", remote_path], timeout=10).strip()
            needs_push = int(size_output) != local_path.stat().st_size
        except (RuntimeError, ValueError, OSError):
            needs_push = True
        if needs_push:
            self.adb(["push", str(local_path), remote_path], timeout=300)
        self.adb(["shell", "touch", remote_path], timeout=10)
        self.refresh_media(remote_path)
        self.wait_until_latest_media(remote_name)
        return remote_path

    def _media_rows(self, media_type: str) -> list[str]:
        output = self.adb(
            [
                "shell",
                "content",
                "query",
                "--uri",
                f"content://media/external/{media_type}/media",
                "--projection",
                "_display_name:date_added:date_modified",
            ],
            timeout=30,
        )
        return [line for line in output.splitlines() if line.startswith("Row:")]

    def wait_until_latest_media(self, remote_name: str, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while True:
            target_times: list[int] = []
            other_times: list[int] = []
            for media_type in ("video", "images"):
                for line in self._media_rows(media_type):
                    match = re.search(r"date_modified=(\d+)", line)
                    if match is None:
                        continue
                    modified = int(match.group(1))
                    if f"_display_name={remote_name}" in line:
                        target_times.append(modified)
                    else:
                        other_times.append(modified)
            if target_times and max(target_times) > max(other_times, default=-1):
                return
            if time.monotonic() >= deadline:
                if not target_times:
                    raise RuntimeError(f"媒体库未索引刚推送的视频: {remote_name}")
                raise RuntimeError("媒体库中存在更新的媒体,已停止发布以避免选错素材")
            time.sleep(0.5)

    def refresh_media(self, remote_path: str) -> None:
        commands = [
            [
                "shell",
                "am",
                "broadcast",
                "-a",
                "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                "-d",
                f"file://{remote_path}",
            ],
            [
                "shell",
                "content",
                "call",
                "--uri",
                "content://media/none/media_scanner",
                "--method",
                "scan_file",
                "--arg",
                remote_path,
            ],
        ]
        errors: list[str] = []
        for args in commands:
            try:
                self.adb(args, timeout=20)
            except RuntimeError as exc:
                errors.append(str(exc))
        if len(errors) == len(commands):
            raise RuntimeError("媒体库刷新失败:" + "; ".join(errors))

    def lock_screen(self) -> None:
        self.adb(["shell", "input", "keyevent", "223"], timeout=10)

    def cleanup_old_files(self, days: int = 3) -> None:
        self.adb(
            [
                "shell",
                "find",
                "/sdcard/DCIM/Camera",
                "-name",
                "clipforge_*",
                "-mtime",
                f"+{days}",
                "-delete",
            ],
            timeout=60,
        )
        with suppress(RuntimeError):
            self.adb(
                [
                    "shell",
                    "content",
                    "call",
                    "--uri",
                    "content://media/none/media_scanner",
                    "--method",
                    "scan_file",
                    "--arg",
                    "/sdcard/DCIM/Camera",
                ],
                timeout=20,
            )

    def launch_app(self, package: str) -> None:
        self.adb(["shell", "am", "force-stop", package], timeout=10)
        self.adb(
            [
                "shell",
                "monkey",
                "-p",
                package,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            ],
            timeout=20,
        )
        time.sleep(2.0)

    def _u2(self) -> Any:
        try:
            import uiautomator2
        except ImportError as exc:
            raise RuntimeError("ADB 发布需要安装 uiautomator2 依赖") from exc
        return uiautomator2.connect(self.serial)

    @staticmethod
    def _selector_kwargs(selector: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in selector.items() if not key.startswith("_")}

    def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None:
        device = self._u2()
        element = device(**self._selector_kwargs(selector))
        try:
            exists = bool(element.wait(timeout=timeout))
            if exists:
                element.click()
        except Exception as exc:
            raise ElementNotFoundError(f"控件读取失败: {selector}") from exc
        if not exists:
            raise ElementNotFoundError(f"控件不存在: {selector}")

    def input_text(self, selector: dict[str, Any], text: str, timeout: float = 8.0) -> None:
        device = self._u2()
        element = device(**self._selector_kwargs(selector))
        try:
            exists = bool(element.wait(timeout=timeout))
        except Exception as exc:
            raise ElementNotFoundError(f"输入框读取失败: {selector}") from exc
        if not exists:
            raise ElementNotFoundError(f"输入框不存在: {selector}")
        element.click()
        time.sleep(0.4)
        element.clear_text()
        try:
            device.set_clipboard(text)
            device.keyevent("KEYCODE_PASTE")
            time.sleep(0.5)
        except Exception as exc:
            raise RuntimeError("剪贴板输入失败,请确认 uiautomator2 服务在线") from exc

    def element_text(self, selector: dict[str, Any], timeout: float = 1.0) -> str:
        device = self._u2()
        element = device(**self._selector_kwargs(selector))
        try:
            if not bool(element.wait(timeout=timeout)):
                return ""
            return str(element.get_text() or "")
        except Exception:
            return ""

    def press_back(self) -> None:
        self.adb(["shell", "input", "keyevent", "KEYCODE_BACK"], timeout=10)
        time.sleep(0.5)

    def element_exists(self, selector: dict[str, Any], timeout: float = 1.0) -> bool:
        device = self._u2()
        element = device(**self._selector_kwargs(selector))
        try:
            return bool(element.wait(timeout=timeout))
        except Exception:
            return False

    def text_exists(self, text: str, timeout: float = 1.0) -> bool:
        device = self._u2()
        try:
            return bool(device(text=text).wait(timeout=timeout))
        except Exception:
            return False

    def screen_size(self) -> tuple[int, int]:
        output = self.adb(["shell", "wm", "size"], timeout=10)
        match = re.search(r"(\d+)x(\d+)", output)
        if match is None:
            return (1080, 2400)
        return int(match.group(1)), int(match.group(2))

    def tap_normalized(self, x: float, y: float) -> None:
        width, height = self.screen_size()
        self.adb(
            ["shell", "input", "tap", str(round(width * x)), str(round(height * y))], timeout=10
        )

    def swipe_normalized(
        self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 500
    ) -> None:
        width, height = self.screen_size()
        self.adb(
            [
                "shell",
                "input",
                "swipe",
                str(round(width * x1)),
                str(round(height * y1)),
                str(round(width * x2)),
                str(round(height * y2)),
                str(duration_ms),
            ],
            timeout=10,
        )

    def screenshot(self, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        returncode, stdout, _stderr = run_process_bytes(
            [_adb_binary(), "-s", self.serial, "exec-out", "screencap", "-p"], timeout=20
        )
        if returncode != 0 or not stdout:
            raise RuntimeError("ADB 截屏失败")
        target.write_bytes(stdout)
        return target
