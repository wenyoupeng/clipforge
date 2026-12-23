import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from clipforge.config import get_settings

JOB_STATUSES = [
    "QUEUED",
    "INGESTED",
    "SHOTS_READY",
    "SCRIPT_READY",
    "TTS_READY",
    "WAIT_REVIEW",
    "RENDERING",
    "RENDERED",
    "FAILED",
]


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class ClosingConnection(sqlite3.Connection):
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        super().__exit__(exc_type, exc_value, traceback)
        self.close()
        return False


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_settings().database_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('url', 'upload')),
                source_value TEXT NOT NULL,
                status TEXT NOT NULL,
                failed_step TEXT,
                error_message TEXT,
                traceback TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                round_num INTEGER NOT NULL,
                tool_name TEXT NOT NULL,
                args_json TEXT NOT NULL,
                result_summary TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_logs_job ON agent_logs(job_id)")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_job(source_type: str, source_value: str, title: str = "") -> str:
    if source_type not in {"url", "upload"}:
        raise ValueError("source_type must be 'url' or 'upload'")
    job_id = uuid.uuid4().hex[:12]
    now = utc_now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (id, title, source_type, source_value, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'QUEUED', ?, ?)
            """,
            (job_id, title or "未命名任务", source_type, source_value, now, now),
        )
    return job_id


def get_job(job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return row_to_dict(row)


def require_job(job_id: str) -> dict[str, Any]:
    job = get_job(job_id)
    if job is None:
        raise KeyError(f"job not found: {job_id}")
    return job


def list_jobs(limit: int = 100) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def update_job_status(
    job_id: str,
    status: str,
    *,
    failed_step: str | None = None,
    error_message: str | None = None,
    traceback_text: str | None = None,
) -> None:
    if status not in JOB_STATUSES:
        raise ValueError(f"invalid status: {status}")
    with connect() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = ?, failed_step = ?, error_message = ?, traceback = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, failed_step, error_message, traceback_text, utc_now(), job_id),
        )


def transition_job(job_id: str, from_statuses: Iterable[str], to_status: str) -> bool:
    statuses = list(from_statuses)
    if not statuses:
        raise ValueError("from_statuses cannot be empty")
    if to_status not in JOB_STATUSES:
        raise ValueError(f"invalid status: {to_status}")
    placeholders = ",".join("?" for _ in statuses)
    with connect() as conn:
        sql = (
            "UPDATE jobs SET status = ?, updated_at = ? "
            f"WHERE id = ? AND status IN ({placeholders})"
        )
        cursor = conn.execute(sql, (to_status, utc_now(), job_id, *statuses))
        return cursor.rowcount == 1


def mark_failed(job_id: str, failed_step: str, error_message: str, traceback_text: str) -> None:
    update_job_status(
        job_id,
        "FAILED",
        failed_step=failed_step,
        error_message=error_message,
        traceback_text=traceback_text,
    )


def prepare_retry(job_id: str) -> str:
    job = require_job(job_id)
    if job["status"] != "FAILED":
        raise ValueError("only FAILED jobs can be retried")
    failed_step = str(job["failed_step"] or "QUEUED")
    with connect() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = ?, failed_step = NULL, error_message = NULL,
                traceback = NULL, updated_at = ?
            WHERE id = ?
            """,
            (failed_step, utc_now(), job_id),
        )
    return failed_step


def append_agent_log(
    job_id: str,
    round_num: int,
    tool_name: str,
    args_json: str,
    result_summary: str,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO agent_logs
                (job_id, round_num, tool_name, args_json, result_summary, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (job_id, round_num, tool_name, args_json, result_summary, utc_now()),
        )


def list_agent_logs(job_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_logs WHERE job_id = ? ORDER BY id ASC", (job_id,)
        ).fetchall()
    return [dict(row) for row in rows]
