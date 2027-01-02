import asyncio
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import ImageFont

from clipforge.config import get_settings


class CommandTimeoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


async def _exec_bytes(command: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise CommandTimeoutError(f"command timed out after {timeout}s: {command[0]}") from exc
    return process.returncode or 0, stdout, stderr


def _run_coro_in_thread(coro: Any) -> Any:
    values: dict[str, Any] = {}

    def runner() -> None:
        try:
            values["result"] = asyncio.run(coro)
        except BaseException as exc:
            values["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join()
    if "error" in values:
        raise values["error"]
    return values.get("result")


def run_process_bytes(command: list[str], *, timeout: float = 600) -> tuple[int, bytes, bytes]:
    coro = _exec_bytes(command, timeout)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    return _run_coro_in_thread(coro)


def run_command(command: list[str], *, timeout: float = 600) -> CommandResult:
    returncode, stdout_bytes, stderr_bytes = run_process_bytes(command, timeout=timeout)
    result = CommandResult(
        args=command,
        returncode=returncode,
        stdout=stdout_bytes.decode("utf-8", errors="replace"),
        stderr=stderr_bytes.decode("utf-8", errors="replace"),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError(f"command failed ({result.returncode}): {command[0]}\n{detail}")
    return result


def ffprobe_json(path: Path) -> dict[str, Any]:
    result = run_command(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    return dict(json.loads(result.stdout))


def video_info(path: Path) -> tuple[float, int, int, bool]:
    data = ffprobe_json(path)
    streams = data.get("streams", [])
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
    if video is None:
        raise ValueError("文件不包含有效视频轨")
    duration_value = video.get("duration")
    if duration_value is None and video.get("nb_frames") and video.get("r_frame_rate"):
        try:
            numerator, denominator = str(video["r_frame_rate"]).split("/", 1)
            frame_rate = int(numerator) / max(1, int(denominator))
            duration_value = float(video["nb_frames"]) / frame_rate if frame_rate > 0 else None
        except (TypeError, ValueError, ZeroDivisionError):
            duration_value = None
    if duration_value is None:
        duration_value = data.get("format", {}).get("duration") or 0
    duration = float(duration_value)
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
    return duration, width, height, has_audio


def find_bgm_file(bgm_dir: Path) -> Path | None:
    candidates = sorted(
        path for suffix in ("*.mp3", "*.wav", "*.m4a", "*.aac") for path in bgm_dir.glob(suffix)
    )
    if not candidates:
        return None
    custom = [path for path in candidates if path.name != "city-loop.mp3"]
    return (custom or candidates)[0]


def media_duration(path: Path) -> float:
    data = ffprobe_json(path)
    return float(data.get("format", {}).get("duration") or 0)


def ffmpeg_escape_path(path: Path) -> str:
    value = str(path.resolve())
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def font_path() -> Path | None:
    settings = get_settings()
    custom_dir = settings.assets_dir / "fonts"
    for pattern in ("*.ttf", "*.otf", "*.ttc"):
        matches = sorted(custom_dir.glob(pattern))
        if matches:
            return matches[0]
    candidates = [
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ]
    return next((path for path in candidates if path.exists()), None)


def load_font(size: int) -> Any:
    path = font_path()
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def ass_time(seconds: float) -> str:
    centiseconds = max(0, round(seconds * 100))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    secs, centis = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"
