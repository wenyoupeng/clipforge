import heapq
import logging
import queue
import shutil
import threading
import time
import traceback as traceback_module
from datetime import UTC, datetime, timedelta
from typing import Any

from clipforge.config import Settings, get_settings
from clipforge.db import (
    ensure_publish_records,
    find_series_download_by_file,
    is_content_test_job,
    list_jobs,
    list_jobs_by_status,
    list_jobs_with_manual_pending_publish,
    mark_failed,
    require_job,
    update_job_status,
)
from clipforge.notify import notify_failure, notify_render_completed, notify_wait_review
from clipforge.pipeline.analyze import analyze_job
from clipforge.pipeline.curiosity import (
    build_curiosity_storyboard,
    curiosity_plan_job,
    curiosity_tts_job,
    render_curiosity_job,
)
from clipforge.pipeline.discover import run_discovery_once
from clipforge.pipeline.heal_agent import heal_job
from clipforge.pipeline.ingest import ingest_job
from clipforge.pipeline.longform import (
    longform_plan_job,
    longform_tts_job,
    validate_longform_plan_ready,
)
from clipforge.pipeline.longform_acceptance import load_longform_acceptance
from clipforge.pipeline.longform_render import render_longform_job
from clipforge.pipeline.render import render_job
from clipforge.pipeline.scene import scene_job
from clipforge.pipeline.tts import tts_job
from clipforge.publish.adb_publisher import PublishCoordinator
from clipforge.publish.longform import build_longform_storyboard
from clipforge.publish.series_schedule import schedule_completed_series_publish

logger = logging.getLogger(__name__)
PIPELINE_STATUSES = {"QUEUED", "INGESTED", "SHOTS_READY", "SCRIPT_READY", "TTS_READY"}
TERMINAL_STATUSES = {"WAIT_REVIEW", "RENDERED", "COMPLETED", "PARTIAL_PUBLISHED", "FAILED"}
EDITING_PRIORITY_STATUSES = PIPELINE_STATUSES | {"RENDERING"}


def process_job(job_id: str, only_platform: str | None = None) -> bool:
    """Process a job to its next stable stopping point, resuming from its stored status."""
    try:
        return _process_job(job_id, only_platform)
    except Exception as exc:
        try:
            job = require_job(job_id)
            step = str(job["status"])
        except Exception:
            step = "QUEUED"
        traceback_text = traceback_module.format_exc()
        mark_failed(job_id, step, str(exc), traceback_text)
        notify_failure(job_id, step, str(exc))
        return False


def is_longform_job(job: dict[str, Any]) -> bool:
    return str(job.get("pipeline_type") or "short") == "longform"


def is_curiosity_job(job: dict[str, Any]) -> bool:
    return str(job.get("pipeline_type") or "short") == "curiosity"


def _run_curiosity_pipeline_step(job: dict[str, Any], settings: Settings) -> bool:
    job_id = str(job["id"])
    status = str(job["status"])
    if status == "QUEUED":
        curiosity_plan_job(job_id)
        update_job_status(job_id, "SCRIPT_READY")
    elif status == "SCRIPT_READY":
        curiosity_tts_job(job_id)
        update_job_status(job_id, "TTS_READY")
    elif status == "TTS_READY":
        if settings.auto_approve_green:
            update_job_status(job_id, "RENDERING")
        else:
            update_job_status(job_id, "WAIT_REVIEW")
            base_url = settings.public_base_url.rstrip("/")
            notify_wait_review(job_id, f"{base_url}/jobs/{job_id}")
            return True
    else:
        raise ValueError(f"怪事图解任务状态异常:{status}")
    return False


def _run_longform_pipeline_step(job: dict[str, Any], settings: Settings) -> bool:
    job_id = str(job["id"])
    status = str(job["status"])
    if status == "QUEUED":
        ingest_job(job)
        update_job_status(job_id, "INGESTED")
    elif status == "INGESTED":
        longform_plan_job(job_id)
        update_job_status(job_id, "SCRIPT_READY")
    elif status == "SCRIPT_READY":
        acceptance_path = settings.jobs_dir / job_id / "longform_acceptance.json"
        if acceptance_path.exists():
            report = load_longform_acceptance(acceptance_path)
            if not report.green:
                update_job_status(job_id, "WAIT_REVIEW")
                base_url = settings.public_base_url.rstrip("/")
                notify_wait_review(job_id, f"{base_url}/jobs/{job_id}")
                return True
        plan = longform_tts_job(job_id)
        validate_longform_plan_ready(plan)
        update_job_status(job_id, "TTS_READY")
    elif status == "TTS_READY":
        if settings.auto_approve_green:
            update_job_status(job_id, "RENDERING")
        else:
            update_job_status(job_id, "WAIT_REVIEW")
            base_url = settings.public_base_url.rstrip("/")
            notify_wait_review(job_id, f"{base_url}/jobs/{job_id}")
            return True
    else:
        raise ValueError(f"长解说任务状态异常:{status}")
    return False


def _run_pipeline_step(job: dict[str, Any], settings: Settings) -> bool:
    if is_curiosity_job(job):
        return _run_curiosity_pipeline_step(job, settings)
    if is_longform_job(job):
        return _run_longform_pipeline_step(job, settings)
    job_id = str(job["id"])
    status = str(job["status"])
    if status == "QUEUED":
        ingest_job(job)
        update_job_status(job_id, "INGESTED")
    elif status == "INGESTED":
        scene_job(job_id)
        update_job_status(job_id, "SHOTS_READY")
    elif status == "SHOTS_READY":
        analyze_job(job_id)
        update_job_status(job_id, "SCRIPT_READY")
    elif status == "SCRIPT_READY":
        tts_job(job_id)
        update_job_status(job_id, "TTS_READY")
    elif status == "TTS_READY":
        report = heal_job(job_id)
        if report.green and settings.auto_approve_green:
            update_job_status(job_id, "RENDERING")
        else:
            update_job_status(job_id, "WAIT_REVIEW")
            base_url = settings.public_base_url.rstrip("/")
            notify_wait_review(job_id, f"{base_url}/jobs/{job_id}")
            return True
    return False


def _run_render_step(job_id: str, settings: Settings) -> bool:
    job = require_job(job_id)
    longform = is_longform_job(job)
    if is_curiosity_job(job):
        render_curiosity_job(job_id)
        build_curiosity_storyboard(settings.jobs_dir / job_id)
    elif longform:
        render_longform_job(job_id)
        build_longform_storyboard(settings.jobs_dir / job_id)
    else:
        render_job(job_id)
    platforms = settings.enabled_publish_platforms
    if longform and settings.series_hourly_publish_episode_count > 0:
        platforms = []
    direct_publish_allowed = (
        settings.publish_mode == "draft" or settings.allow_unreviewed_direct_publish
    )
    if platforms and direct_publish_allowed and not is_content_test_job(job_id):
        ensure_publish_records(job_id, platforms, settings.publish_mode)
        update_job_status(job_id, "PUBLISHING")
        reached_stable_state = False
    else:
        update_job_status(job_id, "RENDERED")
        reached_stable_state = True
    base_url = settings.public_base_url.rstrip("/")
    notify_render_completed(job_id, f"{base_url}/jobs/{job_id}")
    return reached_stable_state


def _process_job(job_id: str, only_platform: str | None = None) -> bool:
    settings = get_settings()
    while True:
        job: dict[str, Any] = require_job(job_id)
        status = str(job["status"])
        if status in PIPELINE_STATUSES:
            if _run_pipeline_step(job, settings):
                return True
        elif status == "RENDERING":
            if _run_render_step(job_id, settings):
                return True
        elif status == "PUBLISHING":
            if is_longform_job(job):
                acceptance_path = settings.jobs_dir / job_id / "longform_acceptance.json"
                if acceptance_path.exists() and not load_longform_acceptance(acceptance_path).green:
                    update_job_status(job_id, "WAIT_REVIEW")
                    return True
            result = PublishCoordinator().publish_job(job_id, only_platform=only_platform)
            if result == "PUBLISHING":
                return True
            if result == "RENDERED":
                update_job_status(job_id, "RENDERED")
            return result != "FAILED"
        elif status in TERMINAL_STATUSES:
            return status != "FAILED"
        else:
            raise ValueError(f"unknown job status: {status}")


def cleanup_old_job_files(retention_days: int | None = None) -> int:
    settings = get_settings()
    days = retention_days if retention_days is not None else settings.retention_days
    cutoff = datetime.now(UTC) - timedelta(days=days)
    cleaned = 0
    for job in list_jobs(limit=1000):
        status = str(job["status"])
        cleanup_allowed = status in {"COMPLETED", "PARTIAL_PUBLISHED"} or (
            status == "RENDERED" and is_content_test_job(str(job["id"]))
        )
        if not cleanup_allowed:
            continue
        try:
            updated = datetime.fromisoformat(str(job["updated_at"]))
        except ValueError:
            continue
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if updated > cutoff:
            continue
        job_dir = settings.jobs_dir / str(job["id"])
        removed = False
        for relative in (
            "raw.mp4",
            "previews",
            "audio",
            "segments",
            "curiosity_scenes",
            "curiosity_segments",
        ):
            target = job_dir / relative
            if target.is_dir():
                shutil.rmtree(target)
                removed = True
            elif target.exists():
                target.unlink()
                removed = True
        cleaned += int(removed)
    return cleaned


class ClipForgeScheduler:
    def __init__(self) -> None:
        self._queue: queue.PriorityQueue[tuple[int, int, str, str | None]] = queue.PriorityQueue()
        self._queued: set[tuple[str, str | None]] = set()
        self._active: set[tuple[str, str | None]] = set()
        self._queue_lock = threading.Lock()
        self._submit_sequence = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._periodic_thread: threading.Thread | None = None
        self._last_discover_wallclock: float | None = None
        self._next_discover_wallclock: float | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._queue = queue.PriorityQueue()
        self._submit_sequence = 0
        with self._queue_lock:
            self._queued.clear()
            self._active.clear()
        self.requeue_unfinished_jobs()
        self._thread = threading.Thread(target=self._run, name="clipforge-worker", daemon=True)
        self._thread.start()
        self._periodic_thread = threading.Thread(
            target=self._run_periodic, name="clipforge-periodic", daemon=True
        )
        self._periodic_thread.start()

    def requeue_unfinished_jobs(self) -> int:
        active_statuses = PIPELINE_STATUSES | {"RENDERING", "PUBLISHING"}
        jobs: list[dict[str, Any]] = []
        for status in sorted(active_statuses):
            jobs.extend(list_jobs_by_status(status))
        jobs.sort(key=lambda job: (str(job.get("created_at") or ""), str(job.get("id") or "")))
        count = 0
        for job in jobs:
            self.submit(str(job["id"]))
            count += 1
        return count

    def _submit_priority(self, job_id: str) -> int:
        try:
            job = require_job(job_id)
            if not is_longform_job(job):
                return 0
            item = find_series_download_by_file(str(job.get("source_value") or ""))
            if item is None:
                return 0
            priority = int(item.get("priority") or 0)
            return -priority if priority > 0 else 0
        except (KeyError, TypeError, ValueError):
            return 0

    def submit(self, job_id: str, only_platform: str | None = None) -> None:
        key = (job_id, only_platform)
        with self._queue_lock:
            if key in self._queued or key in self._active:
                return
            self._queued.add(key)
            self._submit_sequence += 1
            sequence = self._submit_sequence
        self._queue.put((self._submit_priority(job_id), sequence, job_id, only_platform))

    def reprioritize_jobs(self, job_ids: set[str], priority: int) -> None:
        if priority <= 0:
            return
        with self._queue.mutex:
            entries = []
            for _priority, sequence, job_id, only_platform in self._queue.queue:
                entries.append(
                    (-priority if job_id in job_ids else _priority, sequence, job_id, only_platform)
                )
            self._queue.queue.clear()
            self._queue.queue.extend(entries)
            heapq.heapify(self._queue.queue)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._periodic_thread is not None:
            self._periodic_thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                _priority, _sequence, job_id, only_platform = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            with self._queue_lock:
                key = (job_id, only_platform)
                self._queued.discard(key)
                self._active.add(key)
            try:
                process_job(job_id, only_platform=only_platform)
            finally:
                with self._queue_lock:
                    self._active.discard(key)
                self._queue.task_done()

    def _scan_publish_jobs(self, settings: Settings) -> None:
        publishing_jobs: list[dict[str, Any]] = []
        try:
            if settings.automation_paused:
                publishing_jobs = list_jobs_with_manual_pending_publish()
            else:
                publishing_jobs = list_jobs_by_status("PUBLISHING")
        except Exception:
            logger.exception("scheduled publish scan failed")
        for job in publishing_jobs:
            job_id = str(job["id"])
            manual_platforms = str(job.get("manual_platforms") or "")
            if settings.automation_paused and manual_platforms:
                for platform in manual_platforms.split(","):
                    self.submit(job_id, only_platform=platform)
            else:
                self.submit(job_id)

    def _run_periodic(self) -> None:
        settings = get_settings()
        last_discover = -float("inf")
        last_cleanup = -float("inf")
        tick_seconds = min(60.0, max(0.2, settings.scheduler_tick_seconds))
        while not self._stop_event.is_set():
            now = time.monotonic()
            if settings.automation_paused:
                self._next_discover_wallclock = None
            elif now - last_discover >= settings.discover_interval_minutes * 60:
                last_discover = now
                self._last_discover_wallclock = time.time()
                self._next_discover_wallclock = (
                    self._last_discover_wallclock + settings.discover_interval_minutes * 60
                )
                try:
                    run_discovery_once()
                    self.requeue_unfinished_jobs()
                except Exception:
                    logger.exception("scheduled discovery failed")
            if now - last_cleanup >= 24 * 3600:
                last_cleanup = now
                try:
                    cleanup_old_job_files()
                except Exception:
                    logger.exception("scheduled cleanup failed")
            try:
                schedule_completed_series_publish()
            except Exception:
                logger.exception("series hourly publish scheduling failed")
            self._scan_publish_jobs(settings)
            if self._stop_event.wait(tick_seconds):
                break

    def discovery_status(self) -> dict[str, object]:
        now = time.time()
        next_at = self._next_discover_wallclock
        return {
            "running": self._periodic_thread is not None and self._periodic_thread.is_alive(),
            "last_run_at": (
                datetime.fromtimestamp(self._last_discover_wallclock)
                .astimezone()
                .isoformat(timespec="seconds")
                if self._last_discover_wallclock is not None
                else None
            ),
            "next_run_at": (
                datetime.fromtimestamp(next_at).astimezone().isoformat(timespec="seconds")
                if next_at is not None
                else None
            ),
            "countdown_seconds": max(0, round(next_at - now)) if next_at is not None else None,
        }

    def run_maintenance_once(self) -> dict[str, object]:
        discovery = run_discovery_once()
        requeued = self.requeue_unfinished_jobs()
        cleaned = cleanup_old_job_files()
        return {"discovery": discovery, "requeued": requeued, "cleaned_jobs": cleaned}
