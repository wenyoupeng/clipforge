from pathlib import Path
from typing import Any

from clipforge.db import create_job, list_jobs
from clipforge.episodes import chinese_episode_label


def import_series_download_job(item: dict[str, Any]) -> str | None:
    file_path = str(item.get("file_path") or "")
    if not file_path or not Path(file_path).exists():
        return None
    for job in list_jobs(limit=1000):
        if (
            str(job.get("pipeline_type") or "short") == "longform"
            and str(job.get("source_value") or "") == file_path
        ):
            return str(job["id"])
    title = str(item.get("series_title") or item.get("series_slug") or "海外剧集")
    episode_label = chinese_episode_label(int(item["season"]), int(item["episode"]))
    return create_job(
        "upload",
        file_path,
        f"{title} {episode_label}",
        pipeline_type="longform",
    )
