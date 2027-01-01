import sqlite3
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from clipforge.config import get_settings
from clipforge.content_directions import normalize_content_direction

JOB_STATUSES = [
    "QUEUED",
    "INGESTED",
    "SHOTS_READY",
    "SCRIPT_READY",
    "TTS_READY",
    "WAIT_REVIEW",
    "RENDERING",
    "RENDERED",
    "PUBLISHING",
    "COMPLETED",
    "PARTIAL_PUBLISHED",
    "FAILED",
]

PUBLISH_STATUSES = [
    "PENDING",
    "RUNNING",
    "DRAFT_SAVED",
    "PUBLISHED",
    "FAILED",
    "ABORTED_RISK",
]

TERMINAL_PUBLISH_STATUSES = {"DRAFT_SAVED", "PUBLISHED", "FAILED", "ABORTED_RISK"}
SUCCESSFUL_PUBLISH_STATUSES = {"DRAFT_SAVED", "PUBLISHED"}
WATCH_SOURCE_TYPES = {"youtube_rss", "ytdlp_playlist", "rss", "dailymotion_api"}
SERIES_DOWNLOAD_STATUSES = {"QUEUED", "RUNNING", "COMPLETED", "FAILED"}


def local_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def today_prefix() -> str:
    return datetime.now().astimezone().date().isoformat()


def parse_iso_datetime(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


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


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('url', 'upload', 'topic')),
                source_value TEXT NOT NULL,
                status TEXT NOT NULL,
                failed_step TEXT,
                error_message TEXT,
                traceback TEXT,
                content_direction TEXT NOT NULL DEFAULT 'court',
                pipeline_type TEXT NOT NULL DEFAULT 'short',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watch_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('youtube_rss', 'ytdlp_playlist', 'rss', 'dailymotion_api')),
                url TEXT NOT NULL,
                category_tag TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_fetched_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL REFERENCES watch_sources(id) ON DELETE CASCADE,
                source_url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                thumbnail_url TEXT NOT NULL DEFAULT '',
                duration_sec REAL,
                published_at TEXT,
                ai_score REAL,
                ai_reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL CHECK(status IN ('NEW', 'QUEUED', 'IGNORED', 'FILTERED')),
                job_id TEXT REFERENCES jobs(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS publish_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                platform TEXT NOT NULL CHECK(platform IN ('douyin', 'kuaishou', 'xiaohongshu')),
                mode TEXT NOT NULL CHECK(mode IN ('draft', 'direct')),
                status TEXT NOT NULL CHECK(status IN (
                    'PENDING', 'RUNNING', 'DRAFT_SAVED', 'PUBLISHED', 'FAILED', 'ABORTED_RISK'
                )),
                attempts INTEGER NOT NULL DEFAULT 0,
                screenshot_path TEXT,
                error_message TEXT,
                scheduled_after TEXT,
                request_source TEXT NOT NULL DEFAULT 'auto',
                progress_step TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(job_id, platform)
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
                screenshot_path TEXT,
                agent_type TEXT NOT NULL DEFAULT 'heal',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                success INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS content_tests (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                winner_variant TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS series_downloads (
                id TEXT PRIMARY KEY,
                tmdb_id INTEGER NOT NULL,
                series_slug TEXT NOT NULL,
                series_title TEXT NOT NULL DEFAULT '',
                season INTEGER NOT NULL,
                episode INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'FAILED')),
                progress_step TEXT NOT NULL DEFAULT '',
                file_path TEXT NOT NULL DEFAULT '',
                subtitle_path TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(tmdb_id, season, episode)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS content_test_variants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_id TEXT NOT NULL REFERENCES content_tests(id) ON DELETE CASCADE,
                variant TEXT NOT NULL,
                direction TEXT NOT NULL,
                title TEXT NOT NULL,
                source_url TEXT NOT NULL,
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                UNIQUE(test_id, variant),
                UNIQUE(job_id)
            )
            """
        )
        _ensure_column(conn, "jobs", "content_direction", "TEXT NOT NULL DEFAULT 'court'")
        _ensure_column(conn, "jobs", "pipeline_type", "TEXT NOT NULL DEFAULT 'short'")
        _ensure_column(conn, "publish_records", "request_source", "TEXT NOT NULL DEFAULT 'auto'")
        _ensure_column(conn, "publish_records", "progress_step", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "agent_logs", "screenshot_path", "TEXT")
        _ensure_column(conn, "agent_logs", "agent_type", "TEXT NOT NULL DEFAULT 'heal'")
        _ensure_column(conn, "series_downloads", "scheduled_after", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "series_downloads", "media_type", "TEXT NOT NULL DEFAULT 'tv'")
        _ensure_column(conn, "series_downloads", "priority", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "series_downloads", "queue_order", "INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE series_downloads SET queue_order = rowid WHERE queue_order = 0")
        conn.commit()
        migrate_jobs_table(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_logs_job ON agent_logs(job_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_candidates_status ON candidates(status)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_publish_records_job ON publish_records(job_id)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_job ON llm_usage(job_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_series_downloads_status ON series_downloads(status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_content_test_variants_test "
            "ON content_test_variants(test_id)"
        )
        conn.commit()
        migrate_watch_sources_table(conn)


def migrate_jobs_table(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    if row is None or "'topic'" in str(row["sql"]):
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE jobs_new (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('url', 'upload', 'topic')),
                source_value TEXT NOT NULL,
                status TEXT NOT NULL,
                failed_step TEXT,
                error_message TEXT,
                traceback TEXT,
                content_direction TEXT NOT NULL DEFAULT 'court',
                pipeline_type TEXT NOT NULL DEFAULT 'short',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO jobs_new (
                id, title, source_type, source_value, status, failed_step,
                error_message, traceback, content_direction, pipeline_type,
                created_at, updated_at
            )
            SELECT
                id, title, source_type, source_value, status, failed_step,
                error_message, traceback, content_direction, pipeline_type,
                created_at, updated_at
            FROM jobs
            """
        )
        conn.execute("DROP TABLE jobs")
        conn.execute("ALTER TABLE jobs_new RENAME TO jobs")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def migrate_watch_sources_table(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'watch_sources'"
    ).fetchone()
    if row is None or "dailymotion_api" in str(row["sql"]):
        return
    sequence_row = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'watch_sources'"
    ).fetchone()
    previous_sequence = int(sequence_row["seq"]) if sequence_row is not None else None
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE watch_sources_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('youtube_rss', 'ytdlp_playlist', 'rss', 'dailymotion_api')),
                url TEXT NOT NULL,
                category_tag TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_fetched_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO watch_sources_new (
                id, name, source_type, url, category_tag, enabled,
                last_fetched_at, last_error, created_at
            )
            SELECT
                id, name, source_type, url, category_tag, enabled,
                last_fetched_at, last_error, created_at
            FROM watch_sources
            """
        )
        conn.execute("DROP TABLE watch_sources")
        conn.execute("ALTER TABLE watch_sources_new RENAME TO watch_sources")
        if previous_sequence is not None:
            migrated_sequence_row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'watch_sources'"
            ).fetchone()
            if migrated_sequence_row is None:
                conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('watch_sources', ?)",
                    (previous_sequence,),
                )
            elif int(migrated_sequence_row["seq"]) < previous_sequence:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'watch_sources'",
                    (previous_sequence,),
                )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_job(
    source_type: str,
    source_value: str,
    title: str = "",
    content_direction: str = "court",
    pipeline_type: str = "short",
) -> str:
    if source_type not in {"url", "upload", "topic"}:
        raise ValueError("source_type must be 'url', 'upload' or 'topic'")
    if pipeline_type not in {"short", "longform", "curiosity"}:
        raise ValueError("pipeline_type must be 'short', 'longform' or 'curiosity'")
    job_id = uuid.uuid4().hex[:12]
    now = local_now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                id, title, source_type, source_value, status,
                content_direction, pipeline_type, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?)
            """,
            (
                job_id,
                title or "未命名任务",
                source_type,
                source_value,
                normalize_content_direction(content_direction),
                pipeline_type,
                now,
                now,
            ),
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


def list_jobs_by_status(status: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? ORDER BY created_at ASC", (status,)
        ).fetchall()
    return [dict(row) for row in rows]


def list_jobs_with_manual_pending_publish() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT j.*, GROUP_CONCAT(p.platform) AS manual_platforms
            FROM jobs j
            JOIN publish_records p ON p.job_id = j.id
            WHERE j.status = 'PUBLISHING'
              AND p.request_source IN ('manual', 'series')
              AND p.status IN ('PENDING', 'RUNNING')
            GROUP BY j.id
            ORDER BY j.updated_at ASC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def update_placeholder_job_title(job_id: str, title: str) -> None:
    clean_title = title.strip()
    if not clean_title:
        return
    with connect() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET title = ?, updated_at = ?
            WHERE id = ? AND title IN ('', '未命名任务')
            """,
            (clean_title, local_now(), job_id),
        )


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
            (status, failed_step, error_message, traceback_text, local_now(), job_id),
        )


def transition_job(job_id: str, from_statuses: Iterable[str], to_status: str) -> bool:
    statuses = list(from_statuses)
    if not statuses:
        raise ValueError("from_statuses cannot be empty")
    if to_status not in JOB_STATUSES:
        raise ValueError(f"invalid status: {to_status}")
    with connect() as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None or str(row["status"]) not in statuses:
            return False
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ?",
            (to_status, local_now(), job_id),
        )
        return True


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
            (failed_step, local_now(), job_id),
        )
    return failed_step


def enqueue_series_download(
    tmdb_id: int,
    series_slug: str,
    season: int,
    episode: int,
    *,
    series_title: str = "",
    media_type: str = "tv",
) -> str:
    slug = series_slug.strip().lower()
    if not slug:
        raise ValueError("series_slug cannot be empty")
    if media_type not in {"tv", "movie"}:
        raise ValueError("media_type must be tv or movie")
    if media_type == "movie":
        season, episode = 0, 1
    elif season < 1 or episode < 1:
        raise ValueError("season and episode must be positive")
    now = local_now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT id, status FROM series_downloads
            WHERE tmdb_id = ? AND season = ? AND episode = ?
            """,
            (tmdb_id, season, episode),
        ).fetchone()
        if row is not None:
            if str(row["status"]) in {"COMPLETED", "RUNNING", "QUEUED"}:
                return str(row["id"])
            conn.execute(
                """
                UPDATE series_downloads
                SET status = 'QUEUED', progress_step = '', error_message = '', updated_at = ?
                WHERE id = ?
                """,
                (now, row["id"]),
            )
            return str(row["id"])
        base_slug = slug
        suffix = 0
        while True:
            collision = conn.execute(
                "SELECT id FROM series_downloads WHERE series_slug = ? AND tmdb_id != ? LIMIT 1",
                (slug, tmdb_id),
            ).fetchone()
            if collision is None:
                break
            suffix += 1
            slug = (
                f"{base_slug}-tmdb{tmdb_id}"
                if suffix == 1
                else f"{base_slug}-tmdb{tmdb_id}-{suffix}"
            )
        download_id = uuid.uuid4().hex[:12]
        queue_order = int(
            conn.execute(
                "SELECT COALESCE(MAX(queue_order), 0) + 1 FROM series_downloads"
            ).fetchone()[0]
        )
        conn.execute(
            """
            INSERT INTO series_downloads (
                id, tmdb_id, series_slug, series_title, season, episode, status,
                progress_step, file_path, subtitle_path, source, error_message,
                media_type, queue_order, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', '', '', '', '', '', ?, ?, ?, ?)
            """,
            (
                download_id,
                tmdb_id,
                slug,
                series_title.strip(),
                season,
                episode,
                media_type,
                queue_order,
                now,
                now,
            ),
        )
        return download_id


def list_series_downloads(limit: int = 100) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM series_downloads
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def find_series_download_by_file(file_path: str) -> dict[str, Any] | None:
    if not file_path:
        return None
    lookup_paths = [file_path]
    movie_source_path = file_path.split("#part=", 1)[0]
    if movie_source_path != file_path:
        lookup_paths.append(movie_source_path)
    with connect() as conn:
        for lookup_path in lookup_paths:
            row = conn.execute(
                "SELECT * FROM series_downloads WHERE file_path = ? ORDER BY updated_at DESC LIMIT 1",
                (lookup_path,),
            ).fetchone()
            if row is not None:
                return row_to_dict(row)
    return None


def require_series_download(download_id: str) -> dict[str, Any]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM series_downloads WHERE id = ?", (download_id,)).fetchone()
    if row is None:
        raise KeyError(f"series download not found: {download_id}")
    return dict(row)


def update_series_download(download_id: str, **fields: object) -> None:
    allowed = {
        "status",
        "progress_step",
        "file_path",
        "subtitle_path",
        "source",
        "error_message",
        "scheduled_after",
    }
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise ValueError(f"unknown series download fields: {', '.join(unknown)}")
    if not fields:
        return
    status = fields.get("status")
    if status is not None and str(status) not in SERIES_DOWNLOAD_STATUSES:
        raise ValueError(f"invalid series download status: {status}")
    now = local_now()
    with connect() as conn:
        for name, value in fields.items():
            if name == "status":
                conn.execute(
                    "UPDATE series_downloads SET status = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "progress_step":
                conn.execute(
                    "UPDATE series_downloads SET progress_step = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "file_path":
                conn.execute(
                    "UPDATE series_downloads SET file_path = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "subtitle_path":
                conn.execute(
                    "UPDATE series_downloads SET subtitle_path = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "source":
                conn.execute(
                    "UPDATE series_downloads SET source = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "error_message":
                conn.execute(
                    "UPDATE series_downloads SET error_message = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )
            elif name == "scheduled_after":
                conn.execute(
                    "UPDATE series_downloads SET scheduled_after = ?, updated_at = ? WHERE id = ?",
                    (value, now, download_id),
                )


def next_queued_series_download() -> dict[str, Any] | None:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM series_downloads
            WHERE status = 'QUEUED'
            ORDER BY priority DESC, queue_order ASC, created_at ASC, episode ASC, id ASC
            """
        ).fetchall()
    now = datetime.now().astimezone()
    for row in rows:
        item = dict(row)
        due = parse_iso_datetime(str(item.get("scheduled_after") or ""))
        if due is None or due <= now:
            return item
    return None


def list_series_download_batch(
    tmdb_id: int, series_slug: str, season: int | None = None, media_type: str = "tv"
) -> list[dict[str, Any]]:
    del series_slug, season
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM series_downloads
            WHERE tmdb_id = ? AND media_type = ?
            ORDER BY queue_order ASC, season ASC, episode ASC
            """,
            (tmdb_id, media_type),
        ).fetchall()
    return [dict(row) for row in rows]


def prioritize_series_download_batch(tmdb_id: int, series_slug: str, media_type: str = "tv") -> int:
    del series_slug
    with connect() as conn:
        next_priority = int(
            conn.execute("SELECT COALESCE(MAX(priority), 0) + 1 FROM series_downloads").fetchone()[
                0
            ]
        )
        cursor = conn.execute(
            """
            UPDATE series_downloads
            SET priority = ?, updated_at = ?
            WHERE tmdb_id = ? AND media_type = ?
              AND status IN ('QUEUED', 'FAILED', 'COMPLETED')
            """,
            (next_priority, local_now(), tmdb_id, media_type),
        )
    return int(cursor.rowcount or 0)


def requeue_series_download(download_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE series_downloads
            SET status = 'QUEUED', progress_step = '', error_message = '', updated_at = ?
            WHERE id = ? AND status = 'FAILED'
            """,
            (local_now(), download_id),
        )


def requeue_interrupted_series_downloads() -> int:
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE series_downloads
            SET status = 'QUEUED', progress_step = '服务重启后继续排队', updated_at = ?
            WHERE status = 'RUNNING'
            """,
            (local_now(),),
        )
    return int(cursor.rowcount or 0)


def create_content_test(name: str, variants: list[dict[str, str]]) -> tuple[str, list[str]]:
    if len(variants) != 2:
        raise ValueError("A/B 测试必须包含 A、B 两个方向样本")
    test_id = uuid.uuid4().hex[:12]
    now = local_now()
    job_ids: list[str] = []
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO content_tests (id, name, winner_variant, note, created_at, updated_at)
            VALUES (?, ?, '', '', ?, ?)
            """,
            (test_id, name.strip() or "未命名 A/B 测试", now, now),
        )
        for index, item in enumerate(variants):
            variant = "AB"[index]
            direction = normalize_content_direction(item.get("direction"))
            source_url = str(item.get("source_url", "")).strip()
            if not source_url.startswith(("http://", "https://")):
                raise ValueError(f"{variant} 组素材链接无效")
            operator_title = str(item.get("title", "")).strip()
            display_title = operator_title or f"{variant} 组测试素材"
            job_id = uuid.uuid4().hex[:12]
            conn.execute(
                """
                INSERT INTO jobs (
                    id, title, source_type, source_value, status,
                    content_direction, created_at, updated_at
                )
                VALUES (?, ?, 'url', ?, 'QUEUED', ?, ?, ?)
                """,
                (job_id, operator_title, source_url, direction, now, now),
            )
            conn.execute(
                """
                INSERT INTO content_test_variants (
                    test_id, variant, direction, title, source_url, job_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (test_id, variant, direction, display_title, source_url, job_id, now),
            )
            job_ids.append(job_id)
    return test_id, job_ids


def list_content_tests() -> list[dict[str, Any]]:
    with connect() as conn:
        tests = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM content_tests ORDER BY created_at DESC"
            ).fetchall()
        ]
        variants = [
            dict(row)
            for row in conn.execute(
                """
                SELECT
                    v.*,
                    j.status AS job_status,
                    j.title AS job_title,
                    j.error_message AS job_error_message,
                    j.updated_at AS job_updated_at
                FROM content_test_variants v
                JOIN jobs j ON j.id = v.job_id
                ORDER BY v.test_id, v.variant
                """
            ).fetchall()
        ]
    by_test: dict[str, list[dict[str, Any]]] = {}
    for variant in variants:
        by_test.setdefault(str(variant["test_id"]), []).append(variant)
    for test in tests:
        test["variants"] = by_test.get(str(test["id"]), [])
    return tests


def is_content_test_job(job_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM content_test_variants WHERE job_id = ?", (job_id,)
        ).fetchone()
    return row is not None


def set_content_test_winner(test_id: str, variant: str) -> None:
    variant = variant.strip().upper()
    with connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM content_test_variants WHERE test_id = ? AND variant = ?",
            (test_id, variant),
        ).fetchone()
        if exists is None:
            raise KeyError("content test variant not found")
        conn.execute(
            "UPDATE content_tests SET winner_variant = ?, updated_at = ? WHERE id = ?",
            (variant, local_now(), test_id),
        )


def append_agent_log(
    job_id: str,
    round_num: int,
    tool_name: str,
    args_json: str,
    result_summary: str,
    *,
    screenshot_path: str | None = None,
    agent_type: str = "heal",
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO agent_logs
                (job_id, round_num, tool_name, args_json, result_summary,
                 screenshot_path, agent_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                round_num,
                tool_name,
                args_json,
                result_summary,
                screenshot_path,
                agent_type,
                local_now(),
            ),
        )


def list_agent_logs(job_id: str, agent_type: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM agent_logs WHERE job_id = ?"
    args: list[Any] = [job_id]
    if agent_type is not None:
        sql += " AND agent_type = ?"
        args.append(agent_type)
    sql += " ORDER BY id ASC"
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(row) for row in rows]


def create_watch_source(
    name: str, source_type: str, url: str, category_tag: str = "", enabled: bool = True
) -> int:
    if source_type not in WATCH_SOURCE_TYPES:
        raise ValueError("invalid watch source type")
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO watch_sources (name, source_type, url, category_tag, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (name, source_type, url, category_tag, int(enabled), local_now()),
        )
    rowid = cursor.lastrowid
    if rowid is None:
        raise RuntimeError("SQLite 未返回新记录 ID")
    return int(rowid)


def list_watch_sources(enabled_only: bool = False) -> list[dict[str, Any]]:
    sql = "SELECT * FROM watch_sources"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY id ASC"
    with connect() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(row) for row in rows]


def get_watch_source(source_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM watch_sources WHERE id = ?", (source_id,)).fetchone()
    return row_to_dict(row)


def update_watch_source_fetch(source_id: int, error: str | None = None, touch: bool = True) -> None:
    with connect() as conn:
        if touch:
            conn.execute(
                "UPDATE watch_sources SET last_fetched_at = ?, last_error = ? WHERE id = ?",
                (local_now(), error, source_id),
            )
        else:
            conn.execute(
                "UPDATE watch_sources SET last_error = ? WHERE id = ?",
                (error, source_id),
            )


def set_watch_source_enabled(source_id: int, enabled: bool) -> None:
    with connect() as conn:
        conn.execute("UPDATE watch_sources SET enabled = ? WHERE id = ?", (int(enabled), source_id))


def update_watch_source(
    source_id: int, *, name: str, source_type: str, url: str, category_tag: str = ""
) -> None:
    if source_type not in WATCH_SOURCE_TYPES:
        raise ValueError("invalid watch source type")
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE watch_sources
            SET name = ?, source_type = ?, url = ?, category_tag = ?
            WHERE id = ?
            """,
            (name, source_type, url, category_tag, source_id),
        )
    if cursor.rowcount == 0:
        raise KeyError(f"watch source not found: {source_id}")


def delete_watch_source(source_id: int) -> None:
    with connect() as conn:
        cursor = conn.execute("DELETE FROM watch_sources WHERE id = ?", (source_id,))
    if cursor.rowcount == 0:
        raise KeyError(f"watch source not found: {source_id}")


def upsert_candidate(
    *,
    source_id: int,
    source_url: str,
    title: str,
    description: str = "",
    thumbnail_url: str = "",
    duration_sec: float | None = None,
    published_at: str | None = None,
) -> int | None:
    with connect() as conn:
        existing = conn.execute(
            "SELECT id FROM candidates WHERE source_url = ?", (source_url,)
        ).fetchone()
        if existing is not None:
            return None
        cursor = conn.execute(
            """
            INSERT INTO candidates (
                source_id, source_url, title, description, thumbnail_url,
                duration_sec, published_at, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'NEW', ?)
            """,
            (
                source_id,
                source_url,
                title,
                description,
                thumbnail_url,
                duration_sec,
                published_at,
                local_now(),
            ),
        )
    rowid = cursor.lastrowid
    if rowid is None:
        raise RuntimeError("SQLite 未返回新记录 ID")
    return int(rowid)


def list_candidates(status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    sql = "SELECT candidates.*, watch_sources.name AS source_name FROM candidates JOIN watch_sources ON watch_sources.id = candidates.source_id"
    args: list[Any] = []
    if status is not None:
        sql += " WHERE candidates.status = ?"
        args.append(status)
    sql += " ORDER BY candidates.created_at DESC LIMIT ?"
    args.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(row) for row in rows]


def get_candidate(candidate_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    return row_to_dict(row)


def require_candidate(candidate_id: int) -> dict[str, Any]:
    candidate = get_candidate(candidate_id)
    if candidate is None:
        raise KeyError(f"candidate not found: {candidate_id}")
    return candidate


def update_candidate(
    candidate_id: int,
    *,
    ai_score: float | None = None,
    ai_reason: str | None = None,
    status: str | None = None,
    job_id: str | None = None,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE candidates
            SET ai_score = COALESCE(?, ai_score),
                ai_reason = COALESCE(?, ai_reason),
                status = COALESCE(?, status),
                job_id = COALESCE(?, job_id)
            WHERE id = ?
            """,
            (ai_score, ai_reason, status, job_id, candidate_id),
        )


def count_auto_enqueued_today() -> int:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM candidates JOIN jobs ON jobs.id = candidates.job_id
            WHERE candidates.status = 'QUEUED' AND jobs.created_at LIKE ?
            """,
            (f"{today_prefix()}%",),
        ).fetchone()
    return int(row["count"])


def ensure_publish_records(job_id: str, platforms: list[str], mode: str) -> None:
    now = local_now()
    with connect() as conn:
        for platform in platforms:
            conn.execute(
                """
                INSERT OR IGNORE INTO publish_records
                    (job_id, platform, mode, status, created_at, updated_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (job_id, platform, mode, now, now),
            )
            conn.execute(
                """
                UPDATE publish_records
                SET mode = ?
                WHERE job_id = ? AND platform = ?
                  AND status IN ('PENDING', 'FAILED', 'ABORTED_RISK')
                """,
                (mode, job_id, platform),
            )


def list_publish_records(job_id: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM publish_records"
    args: list[Any] = []
    if job_id is not None:
        sql += " WHERE job_id = ?"
        args.append(job_id)
    sql += " ORDER BY id ASC"
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(row) for row in rows]


def get_publish_record(record_id: int) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM publish_records WHERE id = ?", (record_id,)).fetchone()
    return row_to_dict(row)


def mark_publish_record_manual(record_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE publish_records SET request_source = 'manual', updated_at = ? WHERE id = ?",
            (local_now(), record_id),
        )


def mark_publish_record_series(record_id: int) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE publish_records
            SET request_source = 'series', updated_at = ?
            WHERE id = ? AND request_source != 'series'
            """,
            (local_now(), record_id),
        )


def get_publish_record_for_platform(job_id: str, platform: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM publish_records WHERE job_id = ? AND platform = ?", (job_id, platform)
        ).fetchone()
    return row_to_dict(row)


_UNSET = object()


def update_publish_record(
    record_id: int,
    *,
    status: str | None = None,
    attempts: int | None = None,
    screenshot_path: Any = _UNSET,
    error_message: Any = _UNSET,
    scheduled_after: Any = _UNSET,
    progress_step: Any = _UNSET,
) -> None:
    if status is not None and status not in PUBLISH_STATUSES:
        raise ValueError(f"invalid publish status: {status}")
    with connect() as conn:
        row = conn.execute("SELECT * FROM publish_records WHERE id = ?", (record_id,)).fetchone()
        if row is None:
            raise KeyError(f"publish record not found: {record_id}")
        conn.execute(
            """
            UPDATE publish_records
            SET status = ?, attempts = ?, screenshot_path = ?, error_message = ?,
                scheduled_after = ?, progress_step = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                status if status is not None else row["status"],
                attempts if attempts is not None else row["attempts"],
                row["screenshot_path"] if screenshot_path is _UNSET else screenshot_path,
                row["error_message"] if error_message is _UNSET else error_message,
                row["scheduled_after"] if scheduled_after is _UNSET else scheduled_after,
                row["progress_step"] if progress_step is _UNSET else progress_step,
                local_now(),
                record_id,
            ),
        )


def reset_publish_record(record_id: int) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE publish_records
            SET status = 'PENDING', error_message = NULL, screenshot_path = NULL,
                scheduled_after = NULL, progress_step = '等待调度', updated_at = ?
            WHERE id = ?
            """,
            (local_now(), record_id),
        )


def count_publish_success_today(platform: str) -> int:
    return count_publish_today(platform)


def count_publish_today(platform: str | None = None) -> int:
    sql = """
        SELECT COUNT(*) AS count FROM publish_records
        WHERE status IN ('DRAFT_SAVED', 'PUBLISHED') AND updated_at LIKE ?
    """
    args: list[Any] = [f"{today_prefix()}%"]
    if platform is not None:
        sql += " AND platform = ?"
        args.append(platform)
    with connect() as conn:
        row = conn.execute(sql, args).fetchone()
    return int(row["count"])


def latest_publish_activity() -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT * FROM publish_records
            WHERE status IN ('DRAFT_SAVED', 'PUBLISHED', 'FAILED', 'ABORTED_RISK')
            ORDER BY updated_at DESC LIMIT 1
            """
        ).fetchone()
    return row_to_dict(row)


def record_llm_usage(
    *,
    job_id: str | None,
    stage: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    success: bool,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO llm_usage
                (job_id, stage, model, prompt_tokens, completion_tokens,
                 latency_ms, success, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                stage,
                model,
                prompt_tokens,
                completion_tokens,
                latency_ms,
                int(success),
                local_now(),
            ),
        )


def count_llm_calls(job_id: str | None, stage: str | None = None) -> int:
    if job_id is None:
        return 0
    sql = "SELECT COUNT(*) AS count FROM llm_usage WHERE job_id = ?"
    args: list[Any] = [job_id]
    if stage is not None:
        sql += " AND stage = ?"
        args.append(stage)
    with connect() as conn:
        row = conn.execute(sql, args).fetchone()
    return int(row["count"])


def list_llm_usage(job_id: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM llm_usage"
    args: list[Any] = []
    if job_id is not None:
        sql += " WHERE job_id = ?"
        args.append(job_id)
    sql += " ORDER BY id ASC"
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(row) for row in rows]
