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
    job_id = create_job("upload", "/tmp/a.mp4", "日志任务")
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
    assert worker._queue.get_nowait() == queued_id


def test_invalid_source_type_rejected() -> None:
    with pytest.raises(ValueError, match="source_type"):
        create_job("bad", "x")
