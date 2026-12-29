from clipforge.config import Settings
from clipforge.db import create_job, get_job, update_job_status
from clipforge.pipeline.longform import (
    LongformPlan,
    LongformSegment,
    SegmentMode,
    compact_transcript,
)
from clipforge.pipeline.longform_acceptance import (
    AcceptanceIssue,
    LongformAcceptance,
    accept_longform_plan,
    dump_longform_acceptance,
    structural_acceptance,
)


def narration_text(index: int) -> str:
    return f"第{index}段交代人物因前一事件产生的选择,以及这个选择怎样引向下一冲突。"


def make_full_plan() -> LongformPlan:
    ranges: list[tuple[int, int, SegmentMode]] = [
        (0, 120, "narration"),
        (120, 500, "original"),
        (500, 620, "narration"),
        (620, 1100, "original"),
        (1100, 1250, "narration"),
        (1250, 1800, "original"),
        (1800, 1950, "narration"),
        (1950, 2500, "original"),
        (2500, 2650, "narration"),
        (2650, 3300, "original"),
    ]
    segments = []
    narration_index = 0
    for index, (start, end, mode) in enumerate(ranges, start=1):
        if mode == "narration":
            narration_index += 1
        segments.append(
            LongformSegment(
                id=f"LF{index:02d}",
                start=start,
                end=end,
                mode=mode,
                narration=narration_text(narration_index) if mode == "narration" else "",
                reason="测试",
            )
        )
    return LongformPlan(series_title="测试剧", cover_title="测试", segments=segments)


def test_structural_acceptance_rejects_half_episode_plan() -> None:
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=900, mode="original")],
    )

    report = accept_longform_plan("job", plan, 3600, [], use_llm=False)

    assert not report.green
    assert report.score <= 55
    assert any(issue.check == "ending" and issue.severity == "red" for issue in report.issues)


def test_structural_acceptance_allows_full_episode_coverage() -> None:
    issues = structural_acceptance(make_full_plan(), 3600)

    assert not [issue for issue in issues if issue.severity == "red"]


def test_compact_transcript_uses_hour_windows_for_full_episode() -> None:
    entries = [(float(index * 5), float(index * 5 + 3), f"line {index}") for index in range(720)]

    compact = compact_transcript(entries, window_seconds=60, budget=30000)

    assert "[59:00-60:00]" in compact


def test_red_acceptance_blocks_auto_tts_and_waits_for_review(isolated_settings: Settings) -> None:
    from clipforge import scheduler

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "SCRIPT_READY")
    report = LongformAcceptance(
        green=False,
        score=40,
        summary="只讲了前半集",
        issues=[
            AcceptanceIssue(
                severity="red",
                check="ending",
                segment_id="LF01",
                message="缺少结局",
                suggestion="补充结尾",
            )
        ],
    )
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    dump_longform_acceptance(job_dir / "longform_acceptance.json", report)

    stopped = scheduler._run_longform_pipeline_step(dict(get_job(job_id) or {}), isolated_settings)

    assert stopped is True
    assert get_job(job_id)["status"] == "WAIT_REVIEW"
    assert not (job_dir / "audio").exists()


def write_red_report(settings: Settings, job_id: str) -> None:
    report = LongformAcceptance(
        green=False,
        score=40,
        summary="剧情不完整",
        issues=[
            AcceptanceIssue(
                severity="red",
                check="ending",
                segment_id="LF01",
                message="缺少结局",
                suggestion="补充结尾",
            )
        ],
    )
    job_dir = settings.jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_longform_acceptance(job_dir / "longform_acceptance.json", report)


def test_red_acceptance_blocks_manual_render_and_publish(isolated_settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from clipforge.web.app import create_app

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "WAIT_REVIEW")
    write_red_report(isolated_settings, job_id)
    output_dir = isolated_settings.jobs_dir / job_id / "output"
    output_dir.mkdir(parents=True)
    (output_dir / "video_16x9.mp4").write_bytes(b"video")

    with TestClient(create_app(autostart_worker=False)) as client:
        render_response = client.post(f"/jobs/{job_id}/render", follow_redirects=False)
        publish_response = client.post(f"/jobs/{job_id}/publish/douyin", follow_redirects=False)
        page = client.get("/acceptance")

    assert render_response.status_code == 409
    assert publish_response.status_code == 409
    assert page.status_code == 200
    assert "剧情不完整" in page.text
    assert "验收红灯" in page.text


def test_replan_clears_generated_longform_assets(isolated_settings: Settings) -> None:
    from fastapi.testclient import TestClient

    from clipforge.web.app import create_app

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "WAIT_REVIEW")
    write_red_report(isolated_settings, job_id)
    job_dir = isolated_settings.jobs_dir / job_id
    for dirname in ("audio", "moderation_frames", "longform_segments", "output"):
        target = job_dir / dirname
        target.mkdir(parents=True)
        (target / "stale.bin").write_bytes(b"stale")
    (job_dir / "moderation_sheet.jpg").write_bytes(b"sheet")
    (job_dir / "longform_translations.json").write_text("{}", encoding="utf-8")

    with TestClient(create_app(autostart_worker=False)) as client:
        response = client.post(f"/jobs/{job_id}/longform/replan", follow_redirects=False)

    assert response.status_code == 303
    assert get_job(job_id)["status"] == "INGESTED"
    for dirname in ("audio", "moderation_frames", "longform_segments", "output"):
        assert not (job_dir / dirname).exists()
    assert (job_dir / "longform_acceptance.json").exists()


def test_large_internal_time_hole_is_red() -> None:
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=0, end=300, mode="original"),
            LongformSegment(id="LF02", start=2400, end=3400, mode="original"),
        ],
    )

    report = accept_longform_plan("job", plan, 3600, [], use_llm=False)

    assert not report.green
    assert any(issue.check == "continuity_hole" for issue in report.issues)
