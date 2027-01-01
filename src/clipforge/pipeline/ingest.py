import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from clipforge.config import Settings, get_settings
from clipforge.db import update_placeholder_job_title
from clipforge.movie_parts import movie_part_bounds, parse_movie_part_source, rebased_srt
from clipforge.pipeline.common import run_command, video_info

YTDLP_FORMAT_SELECTOR = "/".join(
    [
        "bestvideo*[height<=1080]+bestaudio",
        "best[height<=1080]",
        "bestvideo*+bestaudio",
        "best",
    ]
)


def validate_video_file(
    path: Path,
    settings: Settings,
    *,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    duration, width, height, has_audio = video_info(path)
    if duration <= 0:
        raise ValueError("视频时长无效")
    limit = settings.max_video_seconds if max_seconds is None else max_seconds
    if not settings.min_video_seconds <= duration <= limit:
        raise ValueError(
            f"视频时长 {duration:.2f}s 不在合法范围 "
            f"{settings.min_video_seconds:.0f}-{limit:.0f}s"
        )
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "has_audio": has_audio,
    }


def write_meta(job_dir: Path, meta: dict[str, Any]) -> None:
    (job_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def ingest_upload(source_path: Path, job_dir: Path, title: str) -> dict[str, Any]:
    target = job_dir / "raw.mp4"
    if not source_path.exists():
        if target.exists():
            settings = get_settings()
            meta = validate_video_file(target, settings)
            meta.update({"source_type": "upload", "title": title})
            write_meta(job_dir, meta)
            return meta
        raise FileNotFoundError(f"上传文件不存在: {source_path}")
    copied_from_stage = False
    if source_path.resolve() != target.resolve():
        shutil.copyfile(source_path, target)
        copied_from_stage = True
    settings = get_settings()
    uploads_dir = (settings.data_dir / "uploads").resolve()
    staged_upload = copied_from_stage and source_path.resolve().parent == uploads_dir
    try:
        meta = validate_video_file(target, settings)
        meta.update({"source_type": "upload", "title": title})
        write_meta(job_dir, meta)
    except Exception:
        if staged_upload:
            source_path.unlink(missing_ok=True)
        raise
    if staged_upload:
        source_path.unlink(missing_ok=True)
    return meta


def _video_keyframe_times(source_path: Path) -> list[float]:
    cache_path = source_path.with_suffix(".keyframes.json")
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cached = []
        if isinstance(cached, list) and cached:
            return sorted(float(value) for value in cached)
    try:
        result = run_command(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "packet=pts_time,flags",
                "-print_format",
                "json",
                str(source_path),
            ],
            timeout=600,
        )
        payload = json.loads(result.stdout)
        times = sorted(
            float(packet["pts_time"])
            for packet in payload.get("packets", [])
            if str(packet.get("flags") or "").startswith("K") and packet.get("pts_time") is not None
        )
    except (RuntimeError, json.JSONDecodeError, TypeError, ValueError):
        return []
    if times:
        cache_path.write_text(json.dumps(times), encoding="utf-8")
    return times


def _movie_part_keyframe_boundaries(duration: float, times: list[float]) -> tuple[float, float]:
    internal = sorted({value for value in times if 0.001 < value < duration - 0.001})
    best: tuple[tuple[float, float, float], float, float] | None = None
    ideal_first = duration / 3
    ideal_second = duration * 2 / 3
    minimum = duration / 6
    for first_index, first in enumerate(internal):
        for second in internal[first_index + 1 :]:
            lengths = (first, second - first, duration - second)
            shortage = max(0.0, minimum - min(lengths))
            deviation = max(abs(first - ideal_first), abs(second - ideal_second))
            cost = (shortage, deviation, -min(lengths))
            if best is None or cost < best[0]:
                best = (cost, first, second)
    if best is None or best[0][0] > 0:
        raise ValueError("电影关键帧分布无法切出三段可用时长")
    return best[1], best[2]


def _cut_movie_part(source_path: Path, target: Path, part_index: int) -> tuple[float, float]:
    duration, _width, _height, has_audio = video_info(source_path)
    if not has_audio:
        raise ValueError("电影文件没有音频轨,不能制作原声长解说")
    first_boundary, second_boundary = _movie_part_keyframe_boundaries(
        duration, _video_keyframe_times(source_path)
    )
    bounds = (
        (0.0, first_boundary),
        (first_boundary, second_boundary),
        (second_boundary, duration),
    )
    start, end = bounds[part_index - 1]
    temp_target = target.with_name("raw.cutting.mp4")
    temp_target.unlink(missing_ok=True)
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start:.6f}",
            "-i",
            str(source_path),
            "-t",
            f"{end - start:.6f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            str(temp_target),
        ],
        timeout=1800,
    )
    if not temp_target.exists():
        raise FileNotFoundError("ffmpeg 未产出电影分集片段")
    temp_target.replace(target)
    return start, end


def _write_movie_part_subtitle(source_path: Path, job_dir: Path, start: float, end: float) -> None:
    subtitle = next(
        (
            candidate
            for candidate in (
                source_path.with_suffix(".en.srt"),
                source_path.with_suffix(".srt"),
            )
            if candidate.exists()
        ),
        None,
    )
    if subtitle is None:
        return
    content = rebased_srt(subtitle.read_text(encoding="utf-8", errors="replace"), start, end)
    if content.strip():
        (job_dir / "raw.en.srt").write_text(content, encoding="utf-8")


def _validate_series_target(target: Path, settings: Settings) -> dict[str, Any]:
    meta = validate_video_file(
        target, settings, max_seconds=float(settings.longform_max_video_seconds)
    )
    if meta["duration"] > settings.longform_max_video_seconds:
        raise ValueError(
            f"剧集时长 {meta['duration']:.2f}s 超过长视频上限 "
            f"{settings.longform_max_video_seconds:.0f}s"
        )
    if not meta["has_audio"]:
        raise ValueError("剧集文件没有音频轨,不能制作原声长解说")
    return meta


def _ingest_movie_part(
    source_path: Path, target: Path, job_dir: Path, part_index: int, settings: Settings
) -> dict[str, Any]:
    if not source_path.exists() and not target.exists():
        raise FileNotFoundError(f"电影文件不存在: {source_path}")
    part_start = 0.0
    part_end = 0.0
    if not target.exists():
        part_start, part_end = _cut_movie_part(source_path, target, part_index)
    meta = _validate_series_target(target, settings)
    if source_path.exists():
        if not part_end:
            source_duration, _width, _height, _has_audio = video_info(source_path)
            part_start, part_end = movie_part_bounds(source_duration, part_index)
        _write_movie_part_subtitle(source_path, job_dir, part_start, part_end)
    return meta


def ingest_series_episode(source_path: Path, job_dir: Path, title: str) -> dict[str, Any]:
    target = job_dir / "raw.mp4"
    settings = get_settings()
    movie_part = parse_movie_part_source(str(source_path))
    if movie_part is not None:
        original_path, part_index = movie_part
        meta = _ingest_movie_part(original_path, target, job_dir, part_index, settings)
        meta.update({"source_type": "series", "title": title})
        write_meta(job_dir, meta)
        return meta

    if not source_path.exists() and not target.exists():
        raise FileNotFoundError(f"剧集文件不存在: {source_path}")
    if source_path.exists() and source_path.resolve() != target.resolve():
        try:
            os.link(source_path, target)
        except FileExistsError:
            pass
        except OSError:
            shutil.copyfile(source_path, target)
    meta = _validate_series_target(target, settings)
    subtitle_candidates = [
        source_path.with_suffix(".en.srt"),
        source_path.with_suffix(".srt"),
    ]
    for subtitle in subtitle_candidates:
        if subtitle.exists():
            shutil.copyfile(subtitle, job_dir / "raw.en.srt")
            break
    meta.update({"source_type": "series", "title": title})
    write_meta(job_dir, meta)
    return meta


def ingest_url(url: str, job_dir: Path, title: str) -> dict[str, Any]:
    settings = get_settings()
    output_template = str(job_dir / "raw.%(ext)s")
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--write-info-json",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "en.*",
        "--convert-subs",
        "srt",
        "-f",
        YTDLP_FORMAT_SELECTOR,
        "--merge-output-format",
        "mp4",
        "-o",
        output_template,
    ]
    if settings.ingest_proxy:
        command.extend(["--proxy", settings.ingest_proxy])
    if settings.ytdlp_cookies_path:
        command.extend(["--cookies", settings.ytdlp_cookies_path])
    command.extend(["--", url])
    run_command(command, timeout=1800)

    raw = job_dir / "raw.mp4"
    if not raw.exists():
        candidates = sorted(
            path
            for path in job_dir.glob("raw.*")
            if path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}
        )
        if not candidates:
            raise FileNotFoundError("yt-dlp 未产出视频文件")
        candidates[0].rename(raw)

    meta = validate_video_file(raw, settings)
    info_files = sorted(job_dir.glob("raw*.info.json"))
    if info_files:
        try:
            info = json.loads(info_files[0].read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            info = {}
    else:
        info = {}
    meta.update(
        {
            "source_type": "url",
            "source_url": url,
            "title": title or str(info.get("title") or "未命名视频"),
            "uploader": info.get("uploader"),
            "webpage_url": info.get("webpage_url", url),
        }
    )
    write_meta(job_dir, meta)
    return meta


def ingest_job(job: dict[str, Any]) -> dict[str, Any]:
    job_dir = get_settings().jobs_dir / str(job["id"])
    job_dir.mkdir(parents=True, exist_ok=True)
    source_type = str(job["source_type"])
    source_value = str(job["source_value"])
    title = str(job.get("title") or "")
    ingest_title = "" if title == "未命名任务" else title
    if str(job.get("pipeline_type") or "short") == "longform":
        meta = ingest_series_episode(Path(source_value), job_dir, ingest_title)
    elif source_type == "url":
        meta = ingest_url(source_value, job_dir, ingest_title)
    else:
        meta = ingest_upload(Path(source_value), job_dir, ingest_title)
    update_placeholder_job_title(str(job["id"]), str(meta.get("title") or ""))
    return meta
