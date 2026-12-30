from pathlib import Path

from clipforge.config import Settings
from clipforge.db import create_job, get_job, update_job_status
from clipforge.pipeline.longform import (
    LongformPlan,
    LongformSegment,
    SegmentMode,
    compact_transcript,
    dump_longform_plan,
)
from clipforge.pipeline.longform_acceptance import (
    AcceptanceIssue,
    LongformAcceptance,
    accept_longform_plan,
    dump_longform_acceptance,
    structural_acceptance,
)


def narration_text(index: int) -> str:
    if index % 2:
        return (
            f"真正的问题不是表面争吵,而是第{index}段人物都在逃避代价;这个选择会把下一冲突彻底点燃。"
        )
    return f"关键不在谁先发火,而在第{index}段里谁掌握秘密;这说明前面的妥协其实是在积累反转。"


def make_full_plan() -> LongformPlan:
    cold_open = LongformSegment(
        id="LF01",
        start=3000,
        end=3007,
        mode="original",
        kind="cold_open",
        reason="不泄底的高张力瞬间",
    )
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
                viewpoint=mode == "narration",
                reason="测试",
            )
        )
    return LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        character_aliases={"Timothy": "落魄老爸"},
        segments=[cold_open, *segments],
    )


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


def test_structural_acceptance_requires_independent_viewpoints() -> None:
    plan = make_full_plan().model_copy(
        update={
            "segments": [
                segment.model_copy(
                    update={
                        "narration": (
                            f"第{segment.id}段只复述人物做了什么,以及事情怎样继续发展。"
                            if segment.mode == "narration"
                            else ""
                        )
                    }
                )
                for segment in make_full_plan().segments
            ]
        }
    )

    issues = structural_acceptance(plan, 3600)

    assert any(
        issue.check == "independent_viewpoint" and issue.severity == "red" for issue in issues
    )


def test_tagged_analysis_counts_without_keyword_matching() -> None:
    plan = make_full_plan().model_copy(
        update={
            "segments": [
                segment.model_copy(
                    update={
                        "narration": (
                            f"这段在{segment.start:.0f}秒暴露了人物把体面临场看得比亲情更重,所以后面的冲突并不是偶然失控。"
                            if segment.mode == "narration"
                            else ""
                        ),
                        "viewpoint": segment.mode == "narration",
                    }
                )
                for segment in make_full_plan().segments
            ]
        }
    )

    issues = structural_acceptance(plan, 3600)

    assert not [issue for issue in issues if issue.check.startswith("viewpoint")]
    assert not [issue for issue in issues if issue.check == "independent_viewpoint"]


def test_opening_only_viewpoints_are_rejected() -> None:
    segments = []
    for segment in make_full_plan().segments:
        if segment.mode != "narration":
            segments.append(segment)
            continue
        if segment.start < 3600 * 0.4:
            segments.append(
                segment.model_copy(
                    update={
                        "narration": f"这段在{segment.start:.0f}秒暴露了人物把体面临场看得比亲情更重,所以后面的冲突并不是偶然失控。",
                        "viewpoint": True,
                    }
                )
            )
        else:
            segments.append(
                segment.model_copy(
                    update={
                        "narration": "这一段只复述人物继续行动,以及事情随后继续发展。",
                        "viewpoint": False,
                    }
                )
            )
    plan = make_full_plan().model_copy(update={"segments": segments})

    issues = structural_acceptance(plan, 3600)

    assert any(
        issue.check == "viewpoint_distribution" and issue.severity == "red" for issue in issues
    )


def test_missing_cold_open_is_red() -> None:
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=3400, mode="original")],
    )

    report = accept_longform_plan("job", plan, 3600, [], use_llm=False)

    assert not report.green
    assert any(issue.check == "cold_open" and issue.severity == "red" for issue in report.issues)


def test_short_cold_open_is_rejected_by_plan_validation() -> None:
    import pytest

    cold_open = LongformSegment(id="LF01", start=3000, end=3002, mode="original", kind="cold_open")
    story = LongformSegment(id="LF02", start=0, end=3400, mode="original")

    with pytest.raises(ValueError, match="4-10"):
        LongformPlan(series_title="测试剧", cover_title="测试", segments=[cold_open, story])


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


def test_gateway_error_becomes_red_acceptance(monkeypatch) -> None:
    import httpx

    from clipforge.llm_client import LLMClient

    def fail_chat(self: object, *args: object, **kwargs: object) -> str:
        raise httpx.ConnectError("gateway unavailable")

    monkeypatch.setattr(LLMClient, "chat_text", fail_chat)
    plan = make_full_plan()

    report = accept_longform_plan("job", plan, 3600, [])

    assert not report.green
    assert any(issue.check == "acceptance_unavailable" for issue in report.issues)


def test_yellow_issues_do_not_flatten_llm_score(monkeypatch) -> None:
    import json

    from clipforge.llm_client import LLMClient

    def fake_chat(self: object, *args: object, **kwargs: object) -> str:
        return json.dumps(
            {
                "green": True,
                "score": 88,
                "summary": "主线连贯但有局部瑕疵",
                "issues": [
                    {
                        "severity": "yellow",
                        "check": "causality",
                        "segment_id": "LF02",
                        "message": "局部承接偏快",
                        "suggestion": "补一句因果",
                    }
                ],
            },
            ensure_ascii=False,
        )

    monkeypatch.setattr(LLMClient, "chat_text", fake_chat)

    report = accept_longform_plan("job", make_full_plan(), 3600, [])

    assert report.green
    assert report.score == 88


def test_green_recheck_resumes_missing_narration(isolated_settings: Settings) -> None:
    import json

    from fastapi.testclient import TestClient

    from clipforge.pipeline.longform import dump_longform_plan
    from clipforge.web.app import create_app

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "WAIT_REVIEW")
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    dump_longform_plan(job_dir / "longform_plan.json", make_full_plan())
    (job_dir / "raw.en.srt").write_text("", encoding="utf-8")
    (job_dir / "meta.json").write_text(json.dumps({"duration": 3600}), encoding="utf-8")

    with TestClient(create_app(autostart_worker=False)) as client:
        response = client.post(f"/jobs/{job_id}/longform/acceptance", follow_redirects=False)

    assert response.status_code == 303
    assert get_job(job_id)["status"] == "SCRIPT_READY"


def test_red_acceptance_stops_queued_publish_before_worker(
    isolated_settings: Settings, monkeypatch
) -> None:
    from clipforge import scheduler
    from clipforge.publish.adb_publisher import PublishCoordinator

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "PUBLISHING")
    write_red_report(isolated_settings, job_id)

    def publish_must_not_run(self: PublishCoordinator, *args: object, **kwargs: object) -> str:
        raise AssertionError("publish should be blocked by red acceptance")

    monkeypatch.setattr(PublishCoordinator, "publish_job", publish_must_not_run)

    assert scheduler._process_job(job_id) is True
    assert get_job(job_id)["status"] == "WAIT_REVIEW"


def test_translation_gateway_failure_does_not_block_narration_recovery(
    isolated_settings: Settings, monkeypatch
) -> None:
    import json

    import httpx
    from fastapi.testclient import TestClient

    import clipforge.web.app as web_app
    from clipforge.llm_client import LLMClient
    from clipforge.pipeline.longform import dump_longform_plan
    from clipforge.web.app import create_app

    isolated_settings.llm_provider = "openai_compat"
    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "WAIT_REVIEW")
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    dump_longform_plan(job_dir / "longform_plan.json", make_full_plan())
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nhello\n", encoding="utf-8"
    )
    (job_dir / "meta.json").write_text(json.dumps({"duration": 3600}), encoding="utf-8")

    def fail_chat(self: object, *args: object, **kwargs: object) -> str:
        raise httpx.ConnectError("subtitle provider unavailable")

    def green_acceptance(*args: object, **kwargs: object) -> LongformAcceptance:
        return acceptance_report(True)

    monkeypatch.setattr(LLMClient, "chat_text", fail_chat)
    monkeypatch.setattr(web_app, "accept_longform_plan", green_acceptance)

    with TestClient(create_app(autostart_worker=False)) as client:
        response = client.post(f"/jobs/{job_id}/longform/acceptance", follow_redirects=False)

    assert response.status_code == 303
    assert get_job(job_id)["status"] == "SCRIPT_READY"


def test_green_original_only_recheck_prepares_translated_subtitles(
    isolated_settings: Settings, monkeypatch
) -> None:
    import json

    from fastapi.testclient import TestClient

    import clipforge.pipeline.longform as longform_module
    import clipforge.web.app as web_app
    from clipforge.pipeline.longform import dump_longform_plan
    from clipforge.web.app import create_app

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "WAIT_REVIEW")
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    original_only_plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=0, end=120, mode="original"),
            LongformSegment(id="LF02", start=120, end=300, mode="original"),
        ],
    )
    dump_longform_plan(job_dir / "longform_plan.json", original_only_plan)
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nhello\n", encoding="utf-8"
    )
    (job_dir / "meta.json").write_text(json.dumps({"duration": 300}), encoding="utf-8")

    def green_acceptance(*args: object, **kwargs: object) -> LongformAcceptance:
        return acceptance_report(True)

    def fake_translate(*args: object, **kwargs: object) -> dict[int, str]:
        return {0: "你好"}

    monkeypatch.setattr(web_app, "accept_longform_plan", green_acceptance)
    monkeypatch.setattr(longform_module, "translate_original_cues", fake_translate)

    with TestClient(create_app(autostart_worker=False)) as client:
        response = client.post(f"/jobs/{job_id}/longform/acceptance", follow_redirects=False)

    assert response.status_code == 303
    assert get_job(job_id)["status"] == "WAIT_REVIEW"
    assert "你好" in (job_dir / "longform_translations.json").read_text(encoding="utf-8")


def test_red_recheck_does_not_revert_finished_publication(
    isolated_settings: Settings, monkeypatch
) -> None:
    import json

    from fastapi.testclient import TestClient

    import clipforge.web.app as web_app
    from clipforge.pipeline.longform import dump_longform_plan
    from clipforge.web.app import create_app

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "PUBLISHING")
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    dump_longform_plan(job_dir / "longform_plan.json", make_full_plan())
    (job_dir / "raw.en.srt").write_text("", encoding="utf-8")
    (job_dir / "meta.json").write_text(json.dumps({"duration": 3600}), encoding="utf-8")

    def publish_finishes_during_acceptance(*args: object, **kwargs: object) -> LongformAcceptance:
        update_job_status(job_id, "COMPLETED")
        return acceptance_report(False)

    monkeypatch.setattr(web_app, "accept_longform_plan", publish_finishes_during_acceptance)

    with TestClient(create_app(autostart_worker=False)) as client:
        response = client.post(f"/jobs/{job_id}/longform/acceptance", follow_redirects=False)

    assert response.status_code == 303
    assert get_job(job_id)["status"] == "COMPLETED"


def write_planning_fixture(settings: Settings, job_id: str) -> None:
    import json

    job_dir = settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "meta.json").write_text(
        json.dumps({"duration": 120, "title": "测试剧"}), encoding="utf-8"
    )
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nhello\n", encoding="utf-8"
    )


def acceptance_report(green: bool) -> LongformAcceptance:
    return LongformAcceptance(
        green=green,
        score=90 if green else 40,
        summary="通过" if green else "剧情跳跃",
        issues=[]
        if green
        else [
            AcceptanceIssue(
                severity="red",
                check="continuity_hole",
                segment_id="LF01",
                message="中间跳跃",
                suggestion="补桥",
            )
        ],
    )


def install_replan_mocks(
    monkeypatch, reports: list[LongformAcceptance]
) -> dict[str, list[float] | int]:
    import clipforge.pipeline.longform as longform_module
    import clipforge.pipeline.longform_acceptance as acceptance_module
    import clipforge.pipeline.longform_moderation as moderation_module

    starts = iter([0.0, 80.0])
    state: dict[str, list[float] | int] = {"moderation_starts": [], "translation_calls": 0}

    def fake_generate(*args: object, **kwargs: object) -> LongformPlan:
        start = next(starts)
        return LongformPlan(
            series_title="测试剧",
            cover_title="测试",
            character_aliases={"Timothy": f"代称{int(start)}"},
            segments=[LongformSegment(id="LF01", start=start, end=120, mode="original")],
        )

    def fake_moderate(job_id: str, plan: LongformPlan) -> LongformPlan:
        frame = (
            longform_module.get_settings().jobs_dir
            / job_id
            / "moderation_frames"
            / f"{plan.segments[0].id}.jpg"
        )
        if state["moderation_starts"]:
            assert not frame.exists(), "second planning round must not reuse stale frames"
        frame.parent.mkdir(parents=True, exist_ok=True)
        frame.write_text(str(plan.segments[0].start), encoding="utf-8")
        moderation_starts = state["moderation_starts"]
        assert isinstance(moderation_starts, list)
        moderation_starts.append(plan.segments[0].start)
        return plan

    def fake_accept(*args: object, **kwargs: object) -> LongformAcceptance:
        return reports.pop(0)

    def fake_translate(*args: object, **kwargs: object) -> dict[int, str]:
        state["translation_calls"] = int(state["translation_calls"]) + 1
        return {}

    monkeypatch.setattr(longform_module, "generate_plan_with_llm", fake_generate)
    monkeypatch.setattr(moderation_module, "moderate_longform_plan", fake_moderate)
    monkeypatch.setattr(acceptance_module, "accept_longform_plan", fake_accept)
    monkeypatch.setattr(longform_module, "translate_original_cues", fake_translate)
    return state


def test_second_planning_round_refreshes_moderation_frames(
    isolated_settings: Settings, monkeypatch
) -> None:
    import clipforge.pipeline.longform as longform_module

    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "test-key"
    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    write_planning_fixture(isolated_settings, job_id)
    state = install_replan_mocks(monkeypatch, [acceptance_report(False), acceptance_report(True)])

    longform_module.longform_plan_job(job_id)

    assert state["moderation_starts"] == [0.0, 80.0]
    assert state["translation_calls"] == 1


def test_only_final_accepted_plan_saves_character_aliases(
    isolated_settings: Settings, monkeypatch
) -> None:
    import clipforge.pipeline.longform as longform_module

    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "test-key"
    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    write_planning_fixture(isolated_settings, job_id)
    install_replan_mocks(monkeypatch, [acceptance_report(False), acceptance_report(True)])
    saved: list[dict[str, str]] = []
    monkeypatch.setattr(
        longform_module,
        "save_series_character_aliases",
        lambda _job_id, aliases: saved.append(aliases),
    )

    longform_module.longform_plan_job(job_id)

    assert saved == [{"Timothy": "代称80"}]


def test_red_final_plan_skips_translation_to_preserve_recovery_budget(
    isolated_settings: Settings, monkeypatch
) -> None:
    import clipforge.pipeline.longform as longform_module

    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "test-key"
    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    write_planning_fixture(isolated_settings, job_id)
    state = install_replan_mocks(monkeypatch, [acceptance_report(False), acceptance_report(False)])

    longform_module.longform_plan_job(job_id)

    assert state["translation_calls"] == 0


def test_tts_regenerates_translations_after_red_plan_turns_green(
    isolated_settings: Settings, monkeypatch
) -> None:
    import clipforge.pipeline.longform as longform_module

    job_dir = isolated_settings.jobs_dir / "translate-job"
    job_dir.mkdir(parents=True)
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=0, end=30, mode="original"),
            LongformSegment(
                id="LF02",
                start=30,
                end=60,
                mode="narration",
                narration="这一段承接前后剧情并说明人物选择。",
            ),
        ],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nhello\n", encoding="utf-8"
    )
    (job_dir / "longform_translations.json").write_text("{}", encoding="utf-8")

    def fake_translate(*args: object, **kwargs: object) -> dict[int, str]:
        return {0: "你好"}

    def fake_synthesize(text: str, target: Path, index: int) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"audio")

    monkeypatch.setattr(longform_module, "translate_original_cues", fake_translate)
    monkeypatch.setattr(longform_module, "synthesize_text", fake_synthesize)
    monkeypatch.setattr(longform_module, "media_duration", lambda path: 2.0)

    longform_module.longform_tts_job("translate-job")

    assert "你好" in (job_dir / "longform_translations.json").read_text(encoding="utf-8")


def test_partial_translations_are_retried_until_complete(
    isolated_settings: Settings, monkeypatch, tmp_path: Path
) -> None:
    import json

    import clipforge.pipeline.longform as longform_module

    job_dir = tmp_path / "job"
    job_dir.mkdir()
    entries = [(0.0, 2.0, "hello"), (2.0, 4.0, "world")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=10, mode="original")],
    )
    translations_path = job_dir / "longform_translations.json"
    translations_path.write_text(json.dumps({"0": "你好"}, ensure_ascii=False), encoding="utf-8")
    batches = [{0: "你好"}, {0: "你好", 1: "世界"}]
    calls = 0

    def fake_translate(*args: object, **kwargs: object) -> dict[int, str]:
        nonlocal calls
        result = batches[min(calls, len(batches) - 1)]
        calls += 1
        return result

    monkeypatch.setattr(longform_module, "translate_original_cues", fake_translate)

    longform_module.ensure_longform_translations("job", job_dir, entries, plan)
    assert json.loads(translations_path.read_text(encoding="utf-8")) == {"0": "你好"}
    longform_module.ensure_longform_translations("job", job_dir, entries, plan)
    assert json.loads(translations_path.read_text(encoding="utf-8")) == {"0": "你好", "1": "世界"}
    longform_module.ensure_longform_translations("job", job_dir, entries, plan)
    assert calls == 2
