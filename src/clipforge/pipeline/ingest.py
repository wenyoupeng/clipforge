import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from clipforge.config import Settings, get_settings
from clipforge.db import update_placeholder_job_title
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


def ingest_series_episode(source_path: Path, job_dir: Path, title: str) -> dict[str, Any]:
    target = job_dir / "raw.mp4"
    if not source_path.exists() and not target.exists():
        raise FileNotFoundError(f"剧集文件不存在: {source_path}")
    if source_path.exists() and source_path.resolve() != target.resolve():
        try:
            os.link(source_path, target)
        except FileExistsError:
            pass
        except OSError:
            shutil.copyfile(source_path, target)
    settings = get_settings()
    meta = validate_video_file(
        target, settings, max_seconds=float(settings.longform_max_video_seconds)
    )
    if meta["duration"] > settings.longform_max_video_seconds:
        raise ValueError(
            f"剧集时长 {meta['duration']:.2f}s 超过长视频上限 "
            f"{settings.longform_max_video_seconds:.0f}s"
        )
    if not meta["has_audio"]:
        raise ValueError("剧集文件没有音频轨\uff0c不能制作原声长解说")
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
