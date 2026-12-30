import re
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from clipforge.config import get_settings
from clipforge.db import (
    SUCCESSFUL_PUBLISH_STATUSES,
    ensure_publish_records,
    get_publish_record_for_platform,
    list_jobs,
    list_publish_records,
    mark_publish_record_series,
    update_job_status,
    update_publish_record,
)
from clipforge.episodes import strip_episode_suffix

CUT_LONGFORM_STATUSES = {"RENDERED", "PUBLISHING", "COMPLETED", "PARTIAL_PUBLISHED"}
ACTIVE_PUBLISH_STATUSES = {"PENDING", "RUNNING"}
EPISODE_SOURCE_RE = re.compile(r"s(\d{1,2})e(\d{1,3})", re.IGNORECASE)


def parse_longform_episode(job: dict[str, Any]) -> tuple[str, int, int] | None:
    if str(job.get("pipeline_type") or "short") != "longform":
        return None
    source_value = str(job.get("source_value") or "")
    match = EPISODE_SOURCE_RE.search(source_value)
    if match is None:
        return None
    source_path = PurePosixPath(source_value)
    series_key = ""
    season = int(match.group(1))
    season_dir = source_path.parent.name
    if re.fullmatch(r"s\d{1,2}", season_dir, re.IGNORECASE) and int(season_dir[1:]) == season:
        series_key = source_path.parent.parent.name
    if not series_key:
        stem_match = EPISODE_SOURCE_RE.search(source_path.stem)
        if stem_match is not None:
            series_key = source_path.stem[: stem_match.start()].rstrip("._- ")
    if not series_key:
        series_key = strip_episode_suffix(str(job.get("title") or "海外剧集"))
    return series_key.lower(), season, int(match.group(2))


def complete_longform_series(expected_episodes: int) -> list[list[dict[str, Any]]]:
    if expected_episodes <= 0:
        return []
    grouped: dict[tuple[str, int], dict[int, dict[str, Any]]] = {}
    for job in list_jobs(limit=1000):
        parsed = parse_longform_episode(job)
        if parsed is None:
            continue
        series_key, season, episode = parsed
        episodes = grouped.setdefault((series_key, season), {})
        episodes.setdefault(episode, job)
    complete: list[list[dict[str, Any]]] = []
    for episodes in grouped.values():
        if len(episodes) < expected_episodes:
            continue
        ordered = [episodes.get(episode) for episode in range(1, expected_episodes + 1)]
        if any(job is None for job in ordered):
            continue
        jobs = [job for job in ordered if job is not None]
        if all(str(job["status"]) in CUT_LONGFORM_STATUSES for job in jobs):
            complete.append(jobs)
    return complete


def _next_hour(now: datetime) -> datetime:
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def schedule_completed_series_publish(now: datetime | None = None) -> list[dict[str, str]]:
    settings = get_settings()
    expected_episodes = settings.series_hourly_publish_episode_count
    platforms = settings.enabled_series_hourly_publish_platforms
    if expected_episodes <= 0 or not platforms:
        return []
    current = now or datetime.now().astimezone()
    base = _next_hour(current)
    gap_minutes = max(0, settings.series_hourly_publish_platform_gap_minutes)
    scheduled: list[dict[str, str]] = []
    for jobs in complete_longform_series(expected_episodes):
        for platform_index, platform in enumerate(platforms):
            sequence = 0
            for job in jobs:
                job_id = str(job["id"])
                existing = get_publish_record_for_platform(job_id, platform)
                if existing is not None and str(existing.get("request_source", "auto")) == "manual":
                    continue
                ensure_publish_records(job_id, [platform], "direct")
                record = get_publish_record_for_platform(job_id, platform)
                if record is None or str(record["status"]) in SUCCESSFUL_PUBLISH_STATUSES:
                    continue
                mark_publish_record_series(int(record["id"]))
                if str(record["status"]) != "PENDING":
                    continue
                if record.get("scheduled_after"):
                    sequence += 1
                    continue
                scheduled_at = base + timedelta(
                    hours=sequence, minutes=platform_index * gap_minutes
                )
                update_publish_record(
                    int(record["id"]),
                    scheduled_after=scheduled_at.isoformat(),
                    progress_step="连续剧小时发布已排期",
                )
                scheduled.append(
                    {
                        "job_id": job_id,
                        "platform": platform,
                        "scheduled_after": scheduled_at.isoformat(),
                    }
                )
                sequence += 1
        for job in jobs:
            job_id = str(job["id"])
            has_active_record = any(
                str(record["platform"]) in platforms
                and str(record["status"]) in ACTIVE_PUBLISH_STATUSES
                for record in list_publish_records(job_id)
            )
            if has_active_record and str(job["status"]) in CUT_LONGFORM_STATUSES:
                update_job_status(job_id, "PUBLISHING")
    return scheduled
