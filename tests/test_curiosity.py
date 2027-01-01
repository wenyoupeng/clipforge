from pathlib import Path

import pytest

import clipforge.pipeline.curiosity as curiosity_module
from clipforge.config import get_settings
from clipforge.db import connect, create_job, init_db, migrate_jobs_table
from clipforge.llm_client import LLMClient
from clipforge.pipeline.common import video_info
from clipforge.pipeline.curiosity import (
    CuriosityScene,
    CuriosityScript,
    accept_curiosity_script,
    build_curiosity_storyboard,
    curiosity_plan_job,
    curiosity_tts_job,
    dump_curiosity_script,
    fallback_curiosity_script,
    load_curiosity_script,
    render_curiosity_job,
    validate_curiosity_script,
)
from clipforge.pipeline.longform_acceptance import LongformAcceptance
from clipforge.schemas import load_storyboard


def compact_curiosity_script() -> CuriosityScript:
    narrations = [
        "这条线不是马路标线而是国界,它直接穿过居民日常生活。",
        "两个同名小镇互相嵌套,地图上出现国家套国家的结构。",
        "真正的问题不是好不好看,而是公共服务会被几米距离切开。",
        "这说明很多世界怪事不是设计出来的,而是历史成本保留下来的。",
    ]
    visuals = ["map_hook", "nested_map", "daily_life", "insight"]
    return CuriosityScript(
        topic_slug="baarle-border-town",
        title="被国界切碎的小镇",
        hook="一栋房子可能同时属于两个国家",
        cover_title="房子里有一条国界",
        scenes=[
            CuriosityScene(
                id=f"C{index:02d}",
                heading=f"测试场景{index}",
                narration=narrations[index - 1],
                visual=visuals[index - 1],
                caption="测试标签",
                viewpoint=index >= 3,
            )
            for index in range(1, 5)
        ],
        key_facts=["边界会穿过房屋", "格局来自历史分封"],
        sources=["https://example.com/source-a", "https://example.com/source-b"],
    )


def test_quoted_false_acceptance_does_not_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        LLMClient,
        "chat_text",
        lambda *args, **kwargs: '{"green":"false","score":20,"summary":"拒绝","issues":[]}',
    )
    report = accept_curiosity_script("job-test", compact_curiosity_script())
    assert not report.green
    assert report.score == 20


def test_fallback_curiosity_script_is_valid_and_has_distributed_viewpoints() -> None:
    script = fallback_curiosity_script("baarle-border-town")
    report = validate_curiosity_script(script)
    assert report.green
    assert len(script.scenes) >= 8
    assert len(script.sources) >= 2
    assert sum(scene.viewpoint for scene in script.scenes) >= 2
    assert any(scene.viewpoint for scene in script.scenes[len(script.scenes) // 2 :])


def test_curiosity_plan_revises_rejected_script(monkeypatch: pytest.MonkeyPatch) -> None:
    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    initial = compact_curiosity_script()
    revised = compact_curiosity_script().model_copy(update={"title": "修订后的巴勒"})
    reports = iter(
        [
            LongformAcceptance(green=False, score=55, summary="驳回", issues=[]),
            LongformAcceptance(green=True, score=86, summary="通过", issues=[]),
        ]
    )
    revise_calls = []
    monkeypatch.setattr(curiosity_module, "generate_curiosity_script", lambda *_args: initial)
    monkeypatch.setattr(
        curiosity_module, "accept_curiosity_script", lambda *_args, **_kwargs: next(reports)
    )

    def fake_revise(*args):
        revise_calls.append(args)
        return revised

    monkeypatch.setattr(curiosity_module, "revise_curiosity_script", fake_revise)
    script = curiosity_module.curiosity_plan_job(job_id)
    assert script.title == "修订后的巴勒"
    assert len(revise_calls) == 1


def test_independent_rejection_is_not_erased_by_deterministic_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    script = compact_curiosity_script()
    reports = iter(
        [
            LongformAcceptance(
                green=False, score=55, summary="独立验收驳回", issues=[], source="deterministic+llm"
            ),
            LongformAcceptance(
                green=True,
                score=88,
                summary="预算耗尽后的结构绿灯",
                issues=[],
                source="deterministic",
            ),
            LongformAcceptance(
                green=True,
                score=88,
                summary="预算耗尽后的结构绿灯",
                issues=[],
                source="deterministic",
            ),
        ]
    )
    monkeypatch.setattr(curiosity_module, "generate_curiosity_script", lambda *_args: script)
    monkeypatch.setattr(curiosity_module, "revise_curiosity_script", lambda *_args: script)
    monkeypatch.setattr(
        curiosity_module, "accept_curiosity_script", lambda *_args, **_kwargs: next(reports)
    )
    with pytest.raises(ValueError, match="怪事图解验收未通过"):
        curiosity_module.curiosity_plan_job(job_id)


def test_curiosity_plan_job_writes_script_and_acceptance() -> None:
    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    script = curiosity_plan_job(job_id)
    job_dir = get_settings().jobs_dir / job_id
    assert script.title == "被国界切碎的小镇"
    assert (job_dir / "curiosity_script.json").exists()
    assert (job_dir / "curiosity_acceptance.json").exists()
    assert load_curiosity_script(job_dir / "curiosity_script.json").scenes[0].id == "C01"


def test_curiosity_render_job_produces_original_horizontal_motion_graphics() -> None:
    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_curiosity_script(job_dir / "curiosity_script.json", compact_curiosity_script())
    script = curiosity_tts_job(job_id)
    assert all(scene.audio_path for scene in script.scenes)
    result = render_curiosity_job(job_id)
    video_path = job_dir / "output" / "video_16x9.mp4"
    duration, width, height, has_audio = video_info(video_path)
    assert result["video"] == str(video_path)
    assert duration > 5
    assert (width, height) == (1920, 1080)
    assert has_audio
    assert (job_dir / "output" / "cover_16x9.jpg").stat().st_size > 1000
    assert (job_dir / "output" / "cover_9x16.jpg").stat().st_size > 1000
    assert (job_dir / "output" / "cover_3x4.jpg").stat().st_size > 1000
    storyboard = build_curiosity_storyboard(job_dir)
    assert "被国界切碎的小镇" in storyboard.douyin_caption
    assert load_storyboard(job_dir / "storyboard.json").hashtags


def test_curiosity_render_recovers_from_corrupt_segment_cache() -> None:
    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_curiosity_script(job_dir / "curiosity_script.json", compact_curiosity_script())
    curiosity_tts_job(job_id)
    segment_dir = job_dir / "curiosity_segments"
    segment_dir.mkdir(parents=True)
    (segment_dir / "C01.mp4").write_bytes(b"interrupted")
    result = render_curiosity_job(job_id)
    duration, width, height, has_audio = video_info(job_dir / "output" / "video_16x9.mp4")
    assert result["video"]
    assert duration > 5
    assert (width, height) == (1920, 1080)
    assert has_audio


def test_jobs_table_migration_accepts_topic_source_type(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = connect(db_path)
    conn.execute(
        """
        CREATE TABLE jobs (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            source_type TEXT NOT NULL CHECK(source_type IN ('url', 'upload')),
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
        "INSERT INTO jobs (id,title,source_type,source_value,status,created_at,updated_at) "
        "VALUES ('old','旧任务','url','https://example.com','QUEUED','now','now')"
    )
    conn.commit()
    migrate_jobs_table(conn)
    conn.execute(
        "INSERT INTO jobs (id,title,source_type,source_value,status,created_at,updated_at) "
        "VALUES ('new','怪事','topic','curiosity://demo','QUEUED','now','now')"
    )
    conn.commit()
    rows = conn.execute("SELECT id, source_type FROM jobs ORDER BY id").fetchall()
    conn.close()
    assert [(row["id"], row["source_type"]) for row in rows] == [("new", "topic"), ("old", "url")]


def test_unknown_topic_is_rejected() -> None:
    init_db()
    with pytest.raises(ValueError, match="未知怪事选题"):
        curiosity_plan_job(
            create_job(
                "topic",
                "curiosity://missing",
                "不存在",
                pipeline_type="curiosity",
                content_direction="curiosity",
            )
        )


def test_curiosity_page_submission_and_review_page() -> None:
    from fastapi.testclient import TestClient

    from clipforge.web.app import create_app

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        page = client.get("/curiosity")
        assert page.status_code == 200
        assert "世界怪事图解" in page.text
        assert "被国界切碎的小镇" in page.text
        created = client.post(
            "/curiosity/jobs",
            data={"topic_slug": "baarle-border-town"},
            follow_redirects=False,
        )
        assert created.status_code == 303
        job_id = created.headers["location"].rsplit("/", 1)[-1]
        from clipforge.db import require_job

        job = require_job(job_id)
        assert job["pipeline_type"] == "curiosity"
        assert job["source_type"] == "topic"
        curiosity_plan_job(job_id)
        review = client.get(f"/jobs/{job_id}")
        assert review.status_code == 200
        assert "原创怪事图解脚本" in review.text
        assert "独立验收" in review.text


def test_curiosity_publish_payload_uses_horizontal_video_and_vertical_cover() -> None:
    from clipforge.publish.adb_publisher import PublishCoordinator
    from clipforge.publish.mock import MockPublisher

    job_id = create_job(
        "topic",
        "curiosity://baarle-border-town",
        "被国界切碎的小镇",
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    dump_curiosity_script(job_dir / "curiosity_script.json", compact_curiosity_script())
    (output_dir / "video_16x9.mp4").write_bytes(b"video")
    (output_dir / "cover_9x16.jpg").write_bytes(b"cover")
    coordinator = PublishCoordinator(publisher=MockPublisher())
    payload = coordinator._payload(job_id, "direct", "douyin")
    assert payload.video_path == output_dir / "video_16x9.mp4"
    assert payload.cover_path == output_dir / "cover_9x16.jpg"
    assert "被国界切碎的小镇" in payload.storyboard.douyin_caption
