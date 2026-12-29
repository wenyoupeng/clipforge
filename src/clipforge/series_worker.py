import logging
import threading
import time
import traceback
from collections.abc import Callable

from clipforge.config import get_settings
from clipforge.db import (
    next_queued_series_download,
    requeue_interrupted_series_downloads,
    update_series_download,
)
from clipforge.pipeline.series_download import download_series_episode
from clipforge.series_import import import_series_download_job

logger = logging.getLogger(__name__)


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
            )
        except Exception as exc:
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
            try:
                completed_item = {
                    **item,
                    "file_path": result.file_path,
                    "subtitle_path": result.subtitle_path or "",
                }
                job_id = import_series_download_job(completed_item)
                if job_id and self._on_job_created is not None:
                    self._on_job_created(job_id)
                    update_series_download(download_id, progress_step="已自动导入长解说精剪")
            except Exception:
                logger.exception("series download auto-import failed: %s", download_id)
                update_series_download(download_id, progress_step="下载完成\uff0c自动导入剪辑失败")
