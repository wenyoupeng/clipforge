from datetime import UTC

import pytest

from clipforge.db import (
    append_agent_log,
    connect,
    create_job,
    get_job,
    list_agent_logs,
    prepare_retry,
    transition_job,
    update_job_status,
)


def test_job_state_machine_and_wal() -> None:
    job_id = create_job("url", "https://example.com/video", "测试任务")
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "QUEUED"

    with connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"

    assert transition_job(job_id, ["QUEUED"], "INGESTED") is True
    assert transition_job(job_id, ["QUEUED"], "SHOTS_READY") is False
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "INGESTED"

    update_job_status(job_id, "FAILED", failed_step="INGESTED", error_message="boom")
    prepared = prepare_retry(job_id)
    assert prepared == "INGESTED"
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "INGESTED"


def test_agent_logs_are_persisted() -> None:
    job_id = create_job("upload", "dummy.mp4", "日志任务")
    append_agent_log(job_id, 1, "list_available_shots", "{}", "S01,S02")
    append_agent_log(job_id, 1, "update_line_shots", '{"line_id":"L01"}', "ok")
    logs = list_agent_logs(job_id)
    assert [log["tool_name"] for log in logs] == ["list_available_shots", "update_line_shots"]
    assert all(log["round_num"] == 1 for log in logs)


def test_worker_requeues_unfinished_jobs() -> None:
    queued_id = create_job("url", "https://example.com/pending", "待恢复")
    rendered_id = create_job("url", "https://example.com/done", "已完成")
    update_job_status(rendered_id, "RENDERED")
    from clipforge.worker import JobWorker

    worker = JobWorker()

    assert worker.requeue_unfinished_jobs() == 1
    assert worker._queue.get_nowait()[2:] == (queued_id, None)


def test_invalid_source_type_rejected() -> None:
    with pytest.raises(ValueError, match="source_type"):
        create_job("bad", "x")


def test_v2_tables_and_publish_record_uniqueness() -> None:
    job_id = create_job("upload", "dummy.mp4", "发布记录")
    with connect() as conn:
        tables = {
            str(row["name"])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert {
        "watch_sources",
        "candidates",
        "jobs",
        "publish_records",
        "agent_logs",
        "llm_usage",
    }.issubset(tables)

    from clipforge.db import (
        count_publish_success_today,
        ensure_publish_records,
        get_publish_record_for_platform,
        list_publish_records,
        reset_publish_record,
        update_publish_record,
    )

    ensure_publish_records(job_id, ["douyin", "douyin", "kuaishou"], "draft")
    ensure_publish_records(job_id, ["douyin"], "draft")
    records = list_publish_records(job_id)
    assert len(records) == 2
    assert {record["platform"] for record in records} == {"douyin", "kuaishou"}
    douyin = get_publish_record_for_platform(job_id, "douyin")
    assert douyin is not None
    update_publish_record(int(douyin["id"]), status="DRAFT_SAVED", attempts=1)
    assert count_publish_success_today("douyin") == 1
    reset_publish_record(int(douyin["id"]))
    douyin = get_publish_record_for_platform(job_id, "douyin")
    assert douyin is not None
    assert douyin["status"] == "PENDING"
    assert douyin["attempts"] == 1
    assert douyin["error_message"] is None


def test_watch_source_and_candidate_crud() -> None:
    from clipforge.db import (
        create_watch_source,
        list_candidates,
        list_watch_sources,
        set_watch_source_enabled,
        update_candidate,
        upsert_candidate,
    )

    source_id = create_watch_source("频道", "youtube_rss", "https://example.com/feed", "收纳")
    sources = list_watch_sources()
    assert len(sources) == 1
    assert sources[0]["enabled"] == 1
    set_watch_source_enabled(source_id, False)
    assert list_watch_sources()[0]["enabled"] == 0

    candidate_id = upsert_candidate(
        source_id=source_id,
        source_url="https://example.com/a",
        title="候选",
        description="desc",
        thumbnail_url="",
        duration_sec=60,
        published_at=None,
    )
    assert candidate_id is not None
    assert (
        upsert_candidate(
            source_id=source_id,
            source_url="https://example.com/a",
            title="重复",
            description="desc",
            thumbnail_url="",
            duration_sec=60,
            published_at=None,
        )
        is None
    )
    update_candidate(candidate_id, ai_score=8, ai_reason="适合种草", status="NEW")
    candidates = list_candidates(status="NEW")
    assert len(candidates) == 1
    assert candidates[0]["ai_score"] == 8


def test_cleanup_old_job_files_preserves_output_and_storyboard(tmp_path) -> None:
    from datetime import datetime, timedelta

    from clipforge.config import get_settings
    from clipforge.scheduler import cleanup_old_job_files

    job_id = create_job("upload", "dummy.mp4", "清理测试")
    update_job_status(job_id, "COMPLETED")
    old_time = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (old_time, job_id))
    job_dir = get_settings().jobs_dir / job_id
    (job_dir / "previews").mkdir(parents=True)
    (job_dir / "audio").mkdir()
    (job_dir / "curiosity_scenes").mkdir()
    (job_dir / "curiosity_segments").mkdir()
    (job_dir / "output").mkdir()
    (job_dir / "raw.mp4").write_bytes(b"raw")
    (job_dir / "previews" / "S01.mp4").write_bytes(b"preview")
    (job_dir / "audio" / "L01.mp3").write_bytes(b"audio")
    (job_dir / "output" / "video_9x16.mp4").write_bytes(b"output")
    (job_dir / "storyboard.json").write_text("{}", encoding="utf-8")

    assert cleanup_old_job_files(retention_days=7) == 1
    assert not (job_dir / "raw.mp4").exists()
    assert not (job_dir / "previews").exists()
    assert not (job_dir / "audio").exists()
    assert not (job_dir / "curiosity_scenes").exists()
    assert not (job_dir / "curiosity_segments").exists()
    assert (job_dir / "output" / "video_9x16.mp4").exists()
    assert (job_dir / "storyboard.json").exists()


def test_cleanup_removes_intermediates_for_old_rendered_ab_samples() -> None:
    from datetime import datetime, timedelta

    from clipforge.config import get_settings
    from clipforge.db import create_content_test
    from clipforge.scheduler import cleanup_old_job_files

    _test_id, job_ids = create_content_test(
        "清理 AB 样片",
        [
            {"direction": "drama", "title": "", "source_url": "https://example.com/drama"},
            {
                "direction": "satisfying",
                "title": "",
                "source_url": "https://example.com/satisfying",
            },
        ],
    )
    job_id = job_ids[0]
    update_job_status(job_id, "RENDERED")
    old_time = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (old_time, job_id))
    job_dir = get_settings().jobs_dir / job_id
    (job_dir / "audio").mkdir(parents=True)
    (job_dir / "output").mkdir()
    (job_dir / "raw.mp4").write_bytes(b"raw")
    (job_dir / "audio" / "L01.mp3").write_bytes(b"audio")
    (job_dir / "output" / "video_9x16.mp4").write_bytes(b"output")

    assert cleanup_old_job_files(retention_days=7) == 1
    assert not (job_dir / "raw.mp4").exists()
    assert not (job_dir / "audio").exists()
    assert (job_dir / "output" / "video_9x16.mp4").exists()


def test_pending_publish_mode_follows_current_env_switch() -> None:
    from clipforge.db import ensure_publish_records, get_publish_record_for_platform

    job_id = create_job("upload", "dummy.mp4", "模式切换")
    ensure_publish_records(job_id, ["douyin"], "draft")
    ensure_publish_records(job_id, ["douyin"], "direct")
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["mode"] == "direct"


def test_mvp_storyboard_without_kuaishou_caption_remains_loadable(tmp_path) -> None:
    from clipforge.schemas import load_storyboard
    from tests.conftest import make_storyboard

    payload = make_storyboard().model_dump()
    payload.pop("kuaishou_caption")
    path = tmp_path / "storyboard.json"
    import json

    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    loaded = load_storyboard(path)
    assert loaded.kuaishou_caption == loaded.douyin_caption


def test_cleanup_preserves_failed_job_files_for_breakpoint_retry(tmp_path) -> None:
    from datetime import datetime, timedelta

    from clipforge.config import get_settings
    from clipforge.scheduler import cleanup_old_job_files

    job_id = create_job("upload", "dummy.mp4", "失败重试保留")
    update_job_status(job_id, "FAILED", failed_step="RENDERING", error_message="render failed")
    old_time = (datetime.now(UTC) - timedelta(days=8)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (old_time, job_id))
    job_dir = get_settings().jobs_dir / job_id
    (job_dir / "audio").mkdir(parents=True)
    (job_dir / "raw.mp4").write_bytes(b"raw")
    (job_dir / "audio" / "L01.mp3").write_bytes(b"audio")

    assert cleanup_old_job_files(retention_days=7) == 0
    assert (job_dir / "raw.mp4").exists()
    assert (job_dir / "audio" / "L01.mp3").exists()


def test_list_jobs_by_status_is_not_capped_by_recent_jobs() -> None:
    from clipforge.db import list_jobs_by_status

    publishing_id = create_job("upload", "dummy.mp4", "旧发布任务")
    update_job_status(publishing_id, "PUBLISHING")
    with connect() as conn:
        conn.execute(
            "UPDATE jobs SET created_at = ? WHERE id = ?", ("2020-01-01T00:00:00", publishing_id)
        )
    for index in range(105):
        newer_id = create_job("upload", "dummy.mp4", f"新任务{index}")
        update_job_status(newer_id, "COMPLETED")

    assert [job["id"] for job in list_jobs_by_status("PUBLISHING")] == [publishing_id]


def test_content_test_creation_and_winner() -> None:
    from clipforge.db import create_content_test, list_content_tests, set_content_test_winner

    test_id, job_ids = create_content_test(
        "第一轮方向测试",
        [
            {
                "direction": "drama",
                "title": "剧情样片",
                "source_url": "https://example.com/drama",
            },
            {
                "direction": "satisfying",
                "title": "解压样片",
                "source_url": "https://example.com/satisfying",
            },
        ],
    )

    tests = list_content_tests()
    assert len(tests) == 1
    assert tests[0]["id"] == test_id
    assert len(job_ids) == 2
    assert [item["variant"] for item in tests[0]["variants"]] == ["A", "B"]
    assert [item["direction"] for item in tests[0]["variants"]] == ["drama", "satisfying"]
    assert all(item["job_status"] == "QUEUED" for item in tests[0]["variants"])

    set_content_test_winner(test_id, "B")
    assert list_content_tests()[0]["winner_variant"] == "B"


def test_manual_pending_publish_jobs_exclude_automatic_only_records() -> None:
    from clipforge.db import (
        ensure_publish_records,
        get_publish_record_for_platform,
        list_jobs_with_manual_pending_publish,
        mark_publish_record_manual,
    )

    automatic_job_id = create_job("upload", "dummy.mp4", "自动发布")
    ensure_publish_records(automatic_job_id, ["douyin"], "draft")
    update_job_status(automatic_job_id, "PUBLISHING")
    manual_job_id = create_job("upload", "dummy.mp4", "手动发布")
    ensure_publish_records(manual_job_id, ["kuaishou"], "draft")
    record = get_publish_record_for_platform(manual_job_id, "kuaishou")
    assert record is not None
    mark_publish_record_manual(int(record["id"]))
    update_job_status(manual_job_id, "PUBLISHING")

    rows = list_jobs_with_manual_pending_publish()

    assert [row["id"] for row in rows] == [manual_job_id]
    assert rows[0]["manual_platforms"] == "kuaishou"


def test_content_test_blank_title_lets_ingest_use_source_title() -> None:
    from clipforge.db import create_content_test, list_content_tests

    _test_id, job_ids = create_content_test(
        "空标题测试",
        [
            {"direction": "drama", "title": "", "source_url": "https://example.com/drama"},
            {
                "direction": "satisfying",
                "title": "解压样片",
                "source_url": "https://example.com/satisfying",
            },
        ],
    )

    assert get_job(job_ids[0])["title"] == ""
    assert list_content_tests()[0]["variants"][0]["title"] == "A 组测试素材"


def test_series_download_identity_uses_tmdb_id_for_duplicate_slugs() -> None:
    from clipforge.db import enqueue_series_download, list_series_downloads

    first = enqueue_series_download(111803, "same-name", 1, 1)
    second = enqueue_series_download(222222, "same-name", 1, 1)
    first_again = enqueue_series_download(111803, "same-name", 1, 1)

    assert first != second
    assert first_again == first
    rows = list_series_downloads()
    slugs = {row["tmdb_id"]: row["series_slug"] for row in rows}
    assert slugs[111803] == "same-name"
    assert slugs[222222] != "same-name"


def test_series_download_second_duplicate_slug_uses_tmdb_suffix() -> None:
    from clipforge.db import enqueue_series_download, list_series_downloads

    enqueue_series_download(111803, "same-name", 1, 1)
    enqueue_series_download(222222, "same-name", 1, 1)
    enqueue_series_download(333333, "same-name", 1, 1)

    rows = list_series_downloads()
    slugs = [row["series_slug"] for row in rows]
    assert len(slugs) == len(set(slugs))
    assert "same-name-tmdb333333" in slugs


def test_init_db_upgrades_legacy_watch_sources_after_queue_backfill() -> None:
    from clipforge.db import connect, init_db

    with connect() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE watch_sources")
        conn.execute(
            """
            CREATE TABLE watch_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('youtube_rss', 'ytdlp_playlist', 'rss')),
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
            INSERT INTO watch_sources (name, source_type, url, created_at)
            VALUES ('旧源', 'rss', 'https://example.com/feed', 'now')
            """
        )
        conn.execute("PRAGMA foreign_keys=ON")

    init_db()

    with connect() as conn:
        conn.execute(
            """
            INSERT INTO watch_sources (name, source_type, url, created_at)
            VALUES ('新源', 'dailymotion_api', 'https://api.dailymotion.com/videos', 'now')
            """
        )
        names = [row["name"] for row in conn.execute("SELECT name FROM watch_sources ORDER BY id")]
    assert names == ["旧源", "新源"]


def test_worker_requeues_unfinished_jobs_beyond_newest_100() -> None:
    queued_id = create_job("url", "https://example.com/oldest-pending", "最早待恢复")
    for index in range(105):
        rendered_id = create_job("url", f"https://example.com/done-{index}", f"已完成{index}")
        update_job_status(rendered_id, "RENDERED")
    from clipforge.worker import JobWorker

    worker = JobWorker()

    assert worker.requeue_unfinished_jobs() == 1
    assert worker._queue.get_nowait()[2:] == (queued_id, None)
