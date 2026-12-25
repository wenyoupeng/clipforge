import time

import pytest

from clipforge.db import create_job, list_agent_logs
from clipforge.pipeline.heal_agent import HealingAgent
from clipforge.schemas import Line
from tests.conftest import make_shots, make_storyboard


def fake_regenerate(line: Line, new_text: str, line_index: int) -> Line:
    del line_index
    return line.model_copy(
        update={
            "text": new_text,
            "audio_duration": max(1.2, len(new_text) * 0.1),
            "audio_path": f"audio/{line.id}.mp3",
        }
    )


def test_heal_agent_appends_shot_and_logs_tool_calls() -> None:
    job_id = create_job("upload", "dummy.mp4", "自愈测试")
    shots = make_shots(count=3, duration=3.0)
    storyboard = make_storyboard(shot_ids=["S01"], audio_duration=5.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert storyboard.lines[0].shot_ids == ["S01", "S02"]
    logs = list_agent_logs(job_id)
    assert "list_available_shots" in [log["tool_name"] for log in logs]
    assert "update_line_shots" in [log["tool_name"] for log in logs]
    assert max(log["round_num"] for log in logs) <= 2


def test_heal_agent_can_rewrite_and_regenerate_long_visual_line() -> None:
    job_id = create_job("upload", "dummy.mp4", "重写测试")
    shots = make_shots(count=2, duration=3.0)
    storyboard = make_storyboard(text="这是一句短测试。", shot_ids=["S01"], audio_duration=1.2)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert len(storyboard.lines[0].text) > len("这是一句短测试。")
    assert (storyboard.lines[0].audio_duration or 0) > 1.2
    assert any(log["tool_name"] == "rewrite_line" for log in list_agent_logs(job_id))


def test_heal_agent_replaces_short_fallback_shot_instead_of_oscillating() -> None:
    job_id = create_job("upload", "dummy.mp4", "兜底镜头自愈测试")
    shots = make_shots(count=5, duration=3.0)
    shots[4] = shots[4].model_copy(update={"duration": 1.0, "end": shots[4].start + 1.0})
    storyboard = make_storyboard(shot_ids=["S05"], audio_duration=3.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert storyboard.lines[0].shot_ids == ["S01"]
    assert storyboard.lines[0].text != ""
    update_rounds = [
        log["round_num"]
        for log in list_agent_logs(job_id)
        if log["tool_name"] == "update_line_shots"
    ]
    assert len(update_rounds) == 1


def test_heal_agent_combines_two_short_shots_before_shortening_narration() -> None:
    job_id = create_job("upload", "dummy.mp4", "短镜头组合测试")
    shots = make_shots(count=2, duration=1.0)
    storyboard = make_storyboard(text="字" * 30, shot_ids=["S01"], audio_duration=3.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert len(storyboard.lines[0].shot_ids) == 2
    assert len(storyboard.lines[0].text) < 30


def test_heal_agent_does_not_swap_short_narration_onto_impossible_short_shot() -> None:
    job_id = create_job("upload", "dummy.mp4", "短音频镜头测试")
    shots = make_shots(count=2, duration=3.0)
    shots[1] = shots[1].model_copy(update={"duration": 1.0, "end": shots[1].start + 1.0})
    storyboard = make_storyboard(text="字" * 12, shot_ids=["S01"], audio_duration=1.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert storyboard.lines[0].shot_ids == ["S01"]
    assert (storyboard.lines[0].audio_duration or 0) >= 1.2


def test_heal_agent_can_preserve_text_with_two_unassigned_mid_length_shots() -> None:
    job_id = create_job("upload", "dummy.mp4", "双中镜头保文案测试")
    shots = make_shots(count=3, duration=1.0)
    for index in (1, 2):
        shots[index] = shots[index].model_copy(
            update={"duration": 2.0, "end": shots[index].start + 2.0}
        )
    original_text = "字" * 40
    storyboard = make_storyboard(text=original_text, shot_ids=["S01"], audio_duration=4.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is True
    assert storyboard.lines[0].shot_ids == ["S02", "S03"]
    assert storyboard.lines[0].text == original_text


def test_heal_agent_handles_hundreds_of_shots_quickly() -> None:
    job_id = create_job("upload", "dummy.mp4", "大量镜头性能测试")
    shots = make_shots(count=300, duration=1.0)
    storyboard = make_storyboard(text="字" * 30, shot_ids=["S01"], audio_duration=3.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    started = time.perf_counter()
    report = agent.heal(max_rounds=2)
    elapsed = time.perf_counter() - started

    assert report.green is True
    assert elapsed < 1.0


def test_heal_agent_rejects_text_card_tool_update() -> None:
    job_id = create_job("upload", "dummy.mp4", "工具测试")
    shots = make_shots(count=2)
    shots[1] = shots[1].model_copy(update={"is_text_card": True})
    storyboard = make_storyboard(shot_ids=["S01"], audio_duration=3.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    with pytest.raises(ValueError, match="text-card"):
        agent.update_line_shots("L01", ["S02"], 1)


def test_auto_approve_green_enters_rendering(monkeypatch, isolated_settings) -> None:
    from clipforge.db import get_job, update_job_status
    from clipforge.pipeline.validator import ValidationReport
    from clipforge.scheduler import _run_pipeline_step

    isolated_settings.auto_approve_green = True
    job_id = create_job("upload", "dummy.mp4", "免审测试")
    update_job_status(job_id, "TTS_READY")
    monkeypatch.setattr(
        "clipforge.scheduler.heal_job", lambda _job_id: ValidationReport(lines=[], green=True)
    )
    job = get_job(job_id)
    assert job is not None
    assert _run_pipeline_step(job, isolated_settings) is False
    assert get_job(job_id)["status"] == "RENDERING"


def test_red_lines_force_wait_review_even_when_auto_approve_enabled(
    monkeypatch, isolated_settings
) -> None:
    from clipforge.db import get_job, update_job_status
    from clipforge.pipeline.validator import LineValidation, ValidationIssue, ValidationReport
    from clipforge.scheduler import _run_pipeline_step

    isolated_settings.auto_approve_green = True
    job_id = create_job("upload", "dummy.mp4", "红灯拦截测试")
    update_job_status(job_id, "TTS_READY")
    issue = ValidationIssue(
        line_id="L01", reason="口播偏快", suggestion="改写文案", speed_ratio=1.4
    )
    report = ValidationReport(
        lines=[
            LineValidation(
                line_id="L01",
                visual_duration=2.0,
                audio_duration=3.0,
                speed_ratio=1.4,
                green=False,
                issues=[issue],
            )
        ],
        green=False,
    )
    monkeypatch.setattr("clipforge.scheduler.heal_job", lambda _job_id: report)
    job = get_job(job_id)
    assert job is not None
    assert _run_pipeline_step(job, isolated_settings) is True
    assert get_job(job_id)["status"] == "WAIT_REVIEW"


def test_heal_agent_stops_after_two_rounds_when_impossible() -> None:
    job_id = create_job("upload", "dummy.mp4", "两轮上限测试")
    shots = [shot.model_copy(update={"is_text_card": True}) for shot in make_shots(count=2)]
    storyboard = make_storyboard(shot_ids=["S01"], audio_duration=3.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)

    report = agent.heal(max_rounds=2)

    assert report.green is False
    logs = list_agent_logs(job_id)
    assert max((log["round_num"] for log in logs), default=0) <= 2


def test_healing_hard_budget_error_is_not_swallowed(isolated_settings) -> None:
    from clipforge.llm_client import LLMBudgetExceeded

    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "fake"
    isolated_settings.max_llm_calls_per_job = 0
    job_id = create_job("upload", "dummy.mp4", "自愈熔断测试")
    storyboard = make_storyboard(audio_duration=6.0)
    agent = HealingAgent(job_id, storyboard, make_shots(), fake_regenerate)

    with pytest.raises(LLMBudgetExceeded):
        agent.heal(max_rounds=1)


def test_heal_agent_runs_heuristic_after_incomplete_llm_round(monkeypatch) -> None:
    job_id = create_job("upload", "dummy.mp4", "LLM 兜底测试")
    shots = make_shots(count=3, duration=3.0)
    storyboard = make_storyboard(shot_ids=["S01"], audio_duration=5.0)
    agent = HealingAgent(job_id, storyboard, shots, fake_regenerate)
    monkeypatch.setattr(agent, "_run_llm_round", lambda _round_num, _report: True)

    report = agent.heal(max_rounds=1)

    assert report.green is True
    assert storyboard.lines[0].shot_ids == ["S01", "S02"]
