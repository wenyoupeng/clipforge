from pathlib import Path
from typing import Any

from clipforge.db import create_job, list_jobs
from clipforge.episodes import chinese_episode_label


def find_series_download_job(item: dict[str, Any]) -> str | None:
    file_path = str(item.get("file_path") or "")
    if not file_path:
        return None
    for job in list_jobs(limit=100000):
        if (
            str(job.get("pipeline_type") or "short") == "longform"
            and str(job.get("source_value") or "") == file_path
        ):
            return str(job["id"])
    return None


def import_series_download_job(item: dict[str, Any], *, reuse_existing: bool = True) -> str | None:
    file_path = str(item.get("file_path") or "")
    if not file_path or not Path(file_path).exists():
        return None
    existing_job_id = find_series_download_job(item)
    if existing_job_id is not None:
        return existing_job_id if reuse_existing else None
    title = str(item.get("series_title") or item.get("series_slug") or "海外剧集")
    if str(item.get("media_type") or "tv") == "movie":
        job_title = f"{title} 电影解说"
    else:
        episode_label = chinese_episode_label(int(item["season"]), int(item["episode"]))
        job_title = f"{title} {episode_label}"
    return create_job(
        "upload",
        file_path,
        job_title,
        pipeline_type="longform",
    )
