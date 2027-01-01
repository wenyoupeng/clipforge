from pathlib import Path
from typing import Any

from clipforge.db import create_job, list_jobs
from clipforge.episodes import chinese_episode_label
from clipforge.movie_parts import MOVIE_PART_LABELS, movie_part_label, movie_part_source_value


def _longform_jobs_by_source() -> dict[str, str]:
    return {
        str(job.get("source_value") or ""): str(job["id"])
        for job in list_jobs(limit=100000)
        if str(job.get("pipeline_type") or "short") == "longform"
    }


def _movie_part_source_values(file_path: str) -> list[str]:
    return [movie_part_source_value(file_path, part) for part in sorted(MOVIE_PART_LABELS)]


def find_series_download_jobs(item: dict[str, Any]) -> list[str]:
    file_path = str(item.get("file_path") or "")
    if not file_path:
        return []
    jobs_by_source = _longform_jobs_by_source()
    if str(item.get("media_type") or "tv") == "movie":
        return [
            jobs_by_source[source]
            for source in _movie_part_source_values(file_path)
            if source in jobs_by_source
        ]
    job_id = jobs_by_source.get(file_path)
    return [job_id] if job_id else []


def find_series_download_job(item: dict[str, Any]) -> str | None:
    jobs = find_series_download_jobs(item)
    return jobs[0] if jobs else None


def import_series_download_jobs(item: dict[str, Any], *, reuse_existing: bool = True) -> list[str]:
    file_path = str(item.get("file_path") or "")
    if not file_path or not Path(file_path).exists():
        return []
    jobs_by_source = _longform_jobs_by_source()
    title = str(item.get("series_title") or item.get("series_slug") or "海外剧集")
    if str(item.get("media_type") or "tv") == "movie":
        part_sources = _movie_part_source_values(file_path)
        has_part_jobs = any(source in jobs_by_source for source in part_sources)
        legacy_job_id = jobs_by_source.get(file_path)
        if legacy_job_id is not None and not has_part_jobs:
            return [legacy_job_id] if reuse_existing else []
        job_ids: list[str] = []
        for part_index in sorted(MOVIE_PART_LABELS):
            source_value = movie_part_source_value(file_path, part_index)
            existing_job_id = jobs_by_source.get(source_value)
            if existing_job_id is not None:
                if reuse_existing:
                    job_ids.append(existing_job_id)
                continue
            job_title = f"{title} 电影解说 {movie_part_label(part_index)}"
            job_ids.append(
                create_job(
                    "upload",
                    source_value,
                    job_title,
                    pipeline_type="longform",
                )
            )
        return job_ids

    existing_job_id = jobs_by_source.get(file_path)
    if existing_job_id is not None:
        return [existing_job_id] if reuse_existing else []
    episode_label = chinese_episode_label(int(item["season"]), int(item["episode"]))
    job_title = f"{title} {episode_label}"
    return [
        create_job(
            "upload",
            file_path,
            job_title,
            pipeline_type="longform",
        )
    ]


def import_series_download_job(item: dict[str, Any], *, reuse_existing: bool = True) -> str | None:
    jobs = import_series_download_jobs(item, reuse_existing=reuse_existing)
    return jobs[0] if jobs else None
