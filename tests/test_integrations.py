import json
import stat
from typing import Any

import pytest
from fastapi.testclient import TestClient

from clipforge.config import Settings
from clipforge.db import connect, create_job
from clipforge.web.app import create_app


def test_integrations_and_xianyu_pages_render() -> None:
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        integrations = client.get("/integrations")
        assert integrations.status_code == 200
        assert "飞书群机器人 Webhook" in integrations.text
        assert "成片渲染完成" in integrations.text
        assert "发送测试消息" in integrations.text

        xianyu = client.get("/xianyu")
        assert xianyu.status_code == 200
        assert "闲鱼自动回复" in xianyu.text
        assert "采货助手" in xianyu.text
        assert "规划中 · 未启用" in xianyu.text


def test_feishu_webhook_web_save_test_and_clear(isolated_settings: Settings, monkeypatch) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any):
        captured.append((url, kwargs["json"]))

        class Response:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, object]:
                return {"code": 0, "msg": "success"}

        return Response()

    monkeypatch.setattr("httpx.post", fake_post)
    webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/test-secret-123456"
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        invalid = client.post(
            "/integrations/feishu",
            data={"feishu_webhook_url": "https://example.com/not-feishu"},
            follow_redirects=False,
        )
        assert invalid.status_code == 303
        assert "error=" in invalid.headers["location"]

        saved = client.post(
            "/integrations/feishu",
            data={"feishu_webhook_url": webhook},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        path = isolated_settings.data_dir / "integration_settings.json"
        assert json.loads(path.read_text(encoding="utf-8"))["feishu_webhook_url"] == webhook
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

        tested = client.post("/integrations/feishu/test", follow_redirects=False)
        assert tested.status_code == 303
        assert len(captured) == 1
        assert captured[0][0] == webhook
        assert captured[0][1]["card"]["header"]["title"]["content"] == "ClipForge 飞书连接测试"

        page = client.get("/integrations")
        assert "网页配置" in page.text
        assert "test-secret-123456" not in page.text
        assert "…123456" in page.text

        cleared = client.post("/integrations/feishu/clear", follow_redirects=False)
        assert cleared.status_code == 303
        assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_feishu_rejection_response_returns_false(isolated_settings: Settings, monkeypatch) -> None:
    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"code": 19021, "msg": "sign match fail"}

    monkeypatch.setattr("httpx.post", lambda *_args, **_kwargs: Response())
    isolated_settings.feishu_webhook_url = "https://feishu.example.com/webhook"

    from clipforge.notify import notify_feishu_test

    assert notify_feishu_test() is False


def test_render_completion_sends_feishu_notification(
    isolated_settings: Settings, monkeypatch
) -> None:
    from clipforge import scheduler

    isolated_settings.public_base_url = "https://clip.example.com"
    job_id = create_job("url", "https://example.com/a", "通知测试")
    sent: list[tuple[str, str, str]] = []

    def fake_notify(notify_job_id: str, url: str) -> bool:
        from clipforge.db import get_job

        job = get_job(notify_job_id)
        sent.append((notify_job_id, url, str(job["status"])))
        return True

    monkeypatch.setattr(scheduler, "render_job", lambda _job_id: None)
    monkeypatch.setattr(scheduler, "notify_render_completed", fake_notify)

    scheduler._run_render_step(job_id, isolated_settings)

    assert sent == [(job_id, f"https://clip.example.com/jobs/{job_id}", "PUBLISHING")]


def test_ab_samples_render_without_automatic_publish(
    isolated_settings: Settings, monkeypatch
) -> None:
    from clipforge import scheduler
    from clipforge.db import create_content_test, get_job, list_publish_records

    monkeypatch.setattr(scheduler, "render_job", lambda _job_id: None)
    monkeypatch.setattr(scheduler, "notify_render_completed", lambda *_args: False)
    _test_id, job_ids = create_content_test(
        "样片测试",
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

    scheduler._run_render_step(job_ids[0], isolated_settings)

    assert get_job(job_ids[0])["status"] == "RENDERED"
    assert list_publish_records(job_ids[0]) == []


def test_longform_render_generates_editable_publish_copy(
    isolated_settings: Settings, monkeypatch
) -> None:
    from clipforge import scheduler
    from clipforge.pipeline.longform import LongformPlan, LongformSegment, dump_longform_plan

    isolated_settings.publish_platforms = ""
    monkeypatch.setattr(scheduler, "render_longform_job", lambda _job_id: {})
    monkeypatch.setattr(scheduler, "notify_render_completed", lambda *_args: False)
    job_id = create_job(
        "upload",
        "episode.mp4",
        "白莲花度假村 S03E01",
        pipeline_type="longform",
    )
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    plan = LongformPlan(
        series_title="The White Lotus S03E01",
        cover_title="枪声前的入住日",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)

    scheduler._run_render_step(job_id, isolated_settings)

    assert (job_dir / "storyboard.json").exists()


def test_removed_pipeline_type_does_not_enter_short_video_production(
    isolated_settings: Settings,
) -> None:
    from clipforge import scheduler

    job_id = create_job("upload", "episode.mp4", "历史原创实验", pipeline_type="longform")
    with connect() as conn:
        conn.execute("UPDATE jobs SET pipeline_type = 'curiosity' WHERE id = ?", (job_id,))
    job = {"id": job_id, "pipeline_type": "curiosity", "status": "QUEUED"}

    with pytest.raises(ValueError, match="任务类型已下线"):
        scheduler._run_pipeline_step(job, isolated_settings)


def test_automation_pause_still_allows_manual_publish_scan(
    isolated_settings: Settings, monkeypatch
) -> None:
    import threading

    from clipforge import scheduler

    isolated_settings.automation_paused = True
    isolated_settings.scheduler_tick_seconds = 0.05
    monkeypatch.setattr(scheduler, "cleanup_old_job_files", lambda: 0)
    monkeypatch.setattr(
        scheduler,
        "list_jobs_with_manual_pending_publish",
        lambda: [{"id": "manual-job", "manual_platforms": "douyin"}],
    )
    submissions: list[tuple[str, str | None]] = []
    manual_submitted = threading.Event()

    def fake_submit(
        self: scheduler.ClipForgeScheduler, job_id: str, only_platform: str | None = None
    ) -> None:
        submissions.append((job_id, only_platform))
        if (job_id, only_platform) == ("manual-job", "douyin"):
            manual_submitted.set()

    monkeypatch.setattr(scheduler.ClipForgeScheduler, "submit", fake_submit)

    worker = scheduler.ClipForgeScheduler()
    thread = threading.Thread(target=worker._run_periodic, daemon=True)
    worker._periodic_thread = thread
    thread.start()
    assert manual_submitted.wait(timeout=1)
    worker.stop()
    thread.join(timeout=1)

    assert ("manual-job", "douyin") in submissions


def test_direct_render_requires_manual_publish_unless_explicitly_allowed(
    isolated_settings: Settings, monkeypatch
) -> None:
    from clipforge import scheduler
    from clipforge.db import get_job

    monkeypatch.setattr(scheduler, "render_job", lambda _job_id: None)
    monkeypatch.setattr(scheduler, "notify_render_completed", lambda *_args: False)
    isolated_settings.publish_mode = "direct"

    manual_job_id = create_job("url", "https://example.com/direct", "人工终审")
    scheduler._run_render_step(manual_job_id, isolated_settings)
    assert get_job(manual_job_id)["status"] == "RENDERED"

    isolated_settings.allow_unreviewed_direct_publish = True
    automatic_job_id = create_job("url", "https://example.com/direct-auto", "显式自动")
    scheduler._run_render_step(automatic_job_id, isolated_settings)
    assert get_job(automatic_job_id)["status"] == "PUBLISHING"
