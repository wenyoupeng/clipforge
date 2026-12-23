import queue
import threading
import traceback as traceback_module
from typing import Any

from clipforge.db import list_jobs, mark_failed, require_job, update_job_status
from clipforge.pipeline.analyze import analyze_job
from clipforge.pipeline.heal_agent import heal_job
from clipforge.pipeline.ingest import ingest_job
from clipforge.pipeline.render import render_job
from clipforge.pipeline.scene import scene_job
from clipforge.pipeline.tts import tts_job


def process_job(job_id: str) -> bool:
    """Process a job to its next stable stopping point, resuming from its stored status."""
    try:
        return _process_job(job_id)
    except Exception as exc:
        try:
            job = require_job(job_id)
            step = str(job["status"])
        except Exception:
            step = "QUEUED"
        mark_failed(job_id, step, str(exc), traceback_module.format_exc())
        return False


def _process_job(job_id: str) -> bool:
    while True:
        job: dict[str, Any] = require_job(job_id)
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
            heal_job(job_id)
            update_job_status(job_id, "WAIT_REVIEW")
        elif status == "RENDERING":
            render_job(job_id)
            update_job_status(job_id, "RENDERED")
        elif status in {"WAIT_REVIEW", "RENDERED", "FAILED"}:
            return status != "FAILED"
        else:
            raise ValueError(f"unknown job status: {status}")


class JobWorker:
    def __init__(self) -> None:
        self._queue: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._queue = queue.Queue()
        self.requeue_unfinished_jobs()
        self._thread = threading.Thread(target=self._run, name="clipforge-worker", daemon=True)
        self._thread.start()

    def requeue_unfinished_jobs(self) -> int:
        active_statuses = {
            "QUEUED",
            "INGESTED",
            "SHOTS_READY",
            "SCRIPT_READY",
            "TTS_READY",
            "RENDERING",
        }
        count = 0
        for job in reversed(list_jobs()):
            if str(job["status"]) in active_statuses:
                self.submit(str(job["id"]))
                count += 1
        return count

    def submit(self, job_id: str) -> None:
        self._queue.put(job_id)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                job_id = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                process_job(job_id)
            finally:
                self._queue.task_done()
