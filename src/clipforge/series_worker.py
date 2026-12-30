import logging
import threading
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from clipforge.config import get_settings
from clipforge.db import (
    list_series_download_batch,
    list_series_downloads,
    next_queued_series_download,
    requeue_interrupted_series_downloads,
    update_series_download,
)
from clipforge.pipeline.series_download import DownloadWindowPaused, download_series_episode
from clipforge.series_import import import_series_download_job

logger = logging.getLogger(__name__)


def series_download_window_open(
    start_time: str, end_time: str, now: datetime | None = None
) -> bool:
    current = now or datetime.now().astimezone()

    def minutes(value: str) -> int:
        hour_text, minute_text = value.split(":", 1)
        return int(hour_text) * 60 + int(minute_text)

    current_minute = current.hour * 60 + current.minute
    start = minutes(start_time)
    end = minutes(end_time)
    if start == end:
        return True
    if start < end:
        return start <= current_minute < end
    return current_minute >= start or current_minute < end


def series_download_window_deadline(
    start_time: str, end_time: str, now: datetime | None = None
) -> float | None:
    current = now or datetime.now().astimezone()
    if not series_download_window_open(start_time, end_time, current):
        return None
    hour_text, minute_text = end_time.split(":", 1)
    end_at = current.replace(hour=int(hour_text), minute=int(minute_text), second=0, microsecond=0)
    if current >= end_at:
        end_at = end_at + timedelta(days=1)
    return end_at.timestamp()


class SeriesDownloadWorker:
    def __init__(self, on_job_created: Callable[[str], None] | None = None) -> None:
        self._on_job_created = on_job_created
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        requeue_interrupted_series_downloads()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="series-download-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            settings = get_settings()
            if not series_download_window_open(
                settings.series_download_start_time, settings.series_download_end_time
            ):
                self._stop_event.wait(30)
                continue
            item = next_queued_series_download()
            if item is None:
                self._stop_event.wait(3)
                continue
            self._process(item)
            time.sleep(0.2)

    def _process(self, item: dict[str, object]) -> None:
        settings = get_settings()
        download_id = str(item["id"])
        update_series_download(
            download_id,
            status="RUNNING",
            progress_step="解析播放地址并下载合并音视频",
            error_message="",
        )
        try:

            def report_progress(step: str) -> None:
                update_series_download(download_id, progress_step=step)

            result = download_series_episode(
                int(str(item["tmdb_id"])),
                str(item["series_slug"]),
                int(str(item["season"])),
                int(str(item["episode"])),
                root=settings.series_download_dir,
                proxy=settings.stream_ingest_proxy,
                progress_callback=report_progress,
                media_type=str(item.get("media_type") or "tv"),
                deadline_ts=series_download_window_deadline(
                    settings.series_download_start_time, settings.series_download_end_time
                ),
            )
        except DownloadWindowPaused:
            update_series_download(
                download_id,
                status="QUEUED",
                progress_step="已到下载时段结束\uff0c今晚 21:00 自动继续",
                error_message="",
            )
            return
        except Exception as exc:
            if not series_download_window_open(
                settings.series_download_start_time, settings.series_download_end_time
            ):
                update_series_download(
                    download_id,
                    status="QUEUED",
                    progress_step="已到下载时段结束\uff0c今晚 21:00 自动继续",
                    error_message="",
                )
                return
            update_series_download(
                download_id,
                status="FAILED",
                progress_step="下载失败",
                error_message=f"{exc}\n{traceback.format_exc(limit=4)}",
            )
            return
        update_series_download(
            download_id,
            status="COMPLETED",
            progress_step="下载完成\uff0c音视频轨已验证",
            file_path=result.file_path,
            subtitle_path=result.subtitle_path or "",
            source=result.source,
            error_message="",
        )
        if settings.series_auto_import:
            self._auto_import_batch_when_ready(item)

    def _auto_import_batch_when_ready(self, item: dict[str, object]) -> None:
        download_id = str(item["id"])
        media_type = str(item.get("media_type") or "tv")
        batch = list_series_download_batch(
            int(str(item["tmdb_id"])), str(item["series_slug"]), media_type=media_type
        )
        incomplete = [row for row in batch if str(row.get("status")) != "COMPLETED"]
        if incomplete:
            update_series_download(
                download_id,
                progress_step=f"下载完成\uff0c等待整部剩余 {len(incomplete)} 个文件下载齐后剪辑",
            )
            return
        self._import_ready_batches_in_order()

    @staticmethod
    def _ordered_batches() -> list[list[dict[str, Any]]]:
        rows = list_series_downloads(limit=100000)
        grouped: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
        for row in sorted(rows, key=lambda item: int(item.get("queue_order") or 0)):
            key = (
                int(row["tmdb_id"]),
                str(row["series_slug"]),
                str(row.get("media_type") or "tv"),
            )
            grouped.setdefault(key, []).append(row)
        return sorted(
            grouped.values(),
            key=lambda batch: min(int(row.get("queue_order") or 0) for row in batch),
        )

    def _import_batch(self, batch: list[dict[str, Any]]) -> int:
        created_count = 0
        for row in batch:
            try:
                job_id = import_series_download_job(row, reuse_existing=False)
                if job_id:
                    created_count += 1
                    if self._on_job_created is not None:
                        self._on_job_created(job_id)
                update_series_download(
                    str(row["id"]), progress_step="整批下载完成\uff0c已导入长解说精剪"
                )
            except Exception:
                logger.exception("series batch auto-import failed: %s", row.get("id"))
                update_series_download(
                    str(row["id"]), progress_step="下载完成\uff0c自动导入剪辑失败"
                )
        return created_count

    def _import_ready_batches_in_order(self) -> None:
        batches = self._ordered_batches()

        def complete(batch: list[dict[str, Any]]) -> bool:
            return all(str(row.get("status")) == "COMPLETED" for row in batch)

        def priority(batch: list[dict[str, Any]]) -> int:
            return max(int(row.get("priority") or 0) for row in batch)

        prioritized = [batch for batch in batches if priority(batch) > 0 and complete(batch)]
        prioritized.sort(
            key=lambda batch: (
                -priority(batch),
                min(int(row.get("queue_order") or 0) for row in batch),
            )
        )
        for batch in prioritized:
            created = self._import_batch(batch)
            if created:
                logger.info("prioritized series batch imported %s jobs", created)

        prioritized_keys = {
            (
                int(batch[0]["tmdb_id"]),
                str(batch[0]["series_slug"]),
                str(batch[0].get("media_type") or "tv"),
            )
            for batch in prioritized
        }
        for batch in batches:
            key = (
                int(batch[0]["tmdb_id"]),
                str(batch[0]["series_slug"]),
                str(batch[0].get("media_type") or "tv"),
            )
            if key in prioritized_keys:
                continue
            if not complete(batch):
                break
            created = self._import_batch(batch)
            if created:
                logger.info("series batch imported %s jobs", created)
