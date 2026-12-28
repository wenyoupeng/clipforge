import json
from pathlib import Path

from clipforge.db import create_job
from clipforge.pipeline.analyze import (
    _prompt,
    analyze_job,
    load_source_description,
    mock_storyboard,
    parse_srt_entries,
    transcript_context_for_shots,
)
from clipforge.schemas import Shot, Storyboard, dump_shots
from tests.conftest import make_shots, make_storyboard


def test_storyboard_prompt_uses_job_title_as_fact_anchor() -> None:
    title = "Judge Perkins Caught Him Lying Down in Zoom Court"
    prompt = _prompt(title)

    assert title in prompt
    assert "最高优先级事实锚点" in prompt
    assert "不能编造罪名、判决结果、罚款金额" in prompt
    assert "法庭、执法、调解现场" in prompt


def test_storyboard_prompt_switches_content_direction() -> None:
    prompt = _prompt("Amazing restoration", content_direction="satisfying")

    assert "解压修复/工厂爽感" in prompt
    assert "前后反差" in prompt
    assert "法庭、执法、调解现场" not in prompt


def test_mock_storyboard_uses_documentary_identity() -> None:
    storyboard = mock_storyboard(make_shots())

    assert storyboard.hook_title_line1 == "谎言被拆穿"
    assert "#海外庭审" in storyboard.hashtags
    assert 180 <= storyboard.total_text_length <= 250


def test_analyze_job_passes_source_title_to_llm(monkeypatch, isolated_settings) -> None:
    job_id = create_job("url", "https://example.com/court", "人工备注")
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    shots = make_shots()
    dump_shots(job_dir / "shots.json", shots)
    (job_dir / "meta.json").write_text(
        '{"title": "Judge Perkins Caught Him Lying Down in Zoom Court"}', encoding="utf-8"
    )
    isolated_settings.llm_provider = "openai_compat"
    captured: list[str] = []

    def fake_storyboard(
        job_id_arg: str,
        job_dir_arg: Path,
        shots_arg: list[Shot],
        job_title: str,
        content_direction: str = "court",
    ) -> Storyboard:
        captured.append(f"{job_title}|{content_direction}")
        return make_storyboard()

    monkeypatch.setattr("clipforge.pipeline.analyze.openai_compat_storyboard", fake_storyboard)

    storyboard = analyze_job(job_id)

    assert captured == ["Judge Perkins Caught Him Lying Down in Zoom Court|court"]
    assert storyboard is not None


def test_srt_transcript_is_mapped_to_shot_context() -> None:
    content = """1
00:00:01,000 --> 00:00:02,500
I was never there.

2
00:00:02,500 --> 00:00:05,000
The body camera says otherwise.
"""
    entries = parse_srt_entries(content)
    shots = make_shots(count=1, duration=4.0)

    context = transcript_context_for_shots(entries, shots)

    assert entries == [
        (1.0, 2.5, "I was never there."),
        (2.5, 5.0, "The body camera says otherwise."),
    ]
    assert "S01" in context
    assert "body camera says otherwise" in context
    assert "body camera says otherwise" in _prompt("Court test", context)


def test_source_description_is_loaded_and_included_in_prompt(tmp_path: Path) -> None:
    description = "Judge gave her one choice. 00:03:20 The shower cap moment happens here."
    (tmp_path / "raw.info.json").write_text(
        json.dumps({"description": description}), encoding="utf-8"
    )

    loaded = load_source_description(tmp_path)
    prompt = _prompt("Court test", source_description=loaded)

    assert loaded == description
    assert description in prompt
    assert "素材描述" in prompt
