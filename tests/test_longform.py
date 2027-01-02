import json
from pathlib import Path

import pytest

from clipforge.config import Settings
from clipforge.pipeline.common import media_duration, run_command
from clipforge.pipeline.longform import (
    LongformPlan,
    LongformSegment,
    compact_transcript,
    dump_longform_plan,
    fallback_longform_plan,
    original_cue_indexes,
    translate_original_cues,
)
from clipforge.pipeline.longform_render import render_longform_job
from clipforge.pipeline.tts import synthesize_text


def test_compact_transcript_groups_subtitle_cues() -> None:
    entries = [
        (0.0, 2.0, "Hello there."),
        (2.0, 4.0, "How are you?"),
        (50.0, 52.0, "A secret comes out."),
    ]

    compact = compact_transcript(entries, window_seconds=45)

    assert "[00:00-00:45] Hello there. How are you?" in compact
    assert "[00:45-01:30] A secret comes out." in compact


def test_fallback_longform_plan_is_ordered_and_has_original_audio() -> None:
    plan = fallback_longform_plan(1200, "测试剧")

    assert any(segment.mode == "original" for segment in plan.segments)
    assert plan.segments[0].kind == "cold_open"
    assert plan.segments[0].duration <= 8
    story_starts = [
        (segment.start, segment.end) for segment in plan.segments if segment.kind == "story"
    ]
    assert story_starts == sorted(story_starts)
    assert all(start < end for start, end in story_starts)


def test_cold_open_may_duplicate_later_story_segment() -> None:
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=900, end=907, mode="original", kind="cold_open"),
            LongformSegment(
                id="LF02",
                start=0,
                end=30,
                mode="narration",
                narration="先交代人物关系和本集冲突。",
            ),
            LongformSegment(id="LF03", start=900, end=960, mode="original"),
        ],
    )

    assert plan.segments[0].kind == "cold_open"
    assert plan.segments[2].start == 900


def test_original_cue_indexes_only_include_kept_ranges() -> None:
    entries = [
        (0.0, 2.0, "skip"),
        (10.0, 12.0, "keep"),
        (100.0, 102.0, "skip later"),
    ]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=8, end=15, mode="original"),
        ],
    )

    assert original_cue_indexes(entries, plan) == [1]


def test_translation_parser_keeps_first_subtitle_cue(isolated_settings, monkeypatch) -> None:
    isolated_settings.llm_provider = "openai_compat"
    entries = [(0.0, 2.0, "hello")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=4, mode="original")],
    )

    def fake_chat_text(*args: object, **kwargs: object) -> str:
        return json.dumps({"translations": [{"index": 0, "text": "你好"}]})

    monkeypatch.setattr("clipforge.llm_client.LLMClient.chat_text", fake_chat_text)

    assert translate_original_cues("job", entries, plan) == {0: "你好"}


def test_render_longform_job_blocks_missing_original_translation(isolated_settings) -> None:
    from clipforge.config import get_settings

    isolated_settings.llm_provider = "openai_compat"
    job_id = "lfmissingtranslation"
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "raw.mp4").write_bytes(b"video")
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nhello\n",
        encoding="utf-8",
    )
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=4, mode="original")],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)

    with pytest.raises(RuntimeError, match="中文翻译缺失"):
        render_longform_job(job_id)


def test_render_longform_job_outputs_horizontal_video_and_cover(tmp_path: Path) -> None:
    from clipforge.config import get_settings

    job_id = "lfrender01"
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True)
    audio_dir = job_dir / "audio"
    audio_dir.mkdir()
    source = tmp_path / "source.mp4"
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=12",
            "-t",
            "12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(source),
        ]
    )
    (job_dir / "raw.mp4").write_bytes(source.read_bytes())
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:05,000 --> 00:00:07,000\nThis is important.\n\n"
        "2\n00:00:07,000 --> 00:00:10,000\nThe truth comes out.\n",
        encoding="utf-8",
    )
    narration = "这一段先交代人物关系和冲突的起因\uff0c接下来的原声才是本期重点。"
    audio_path = audio_dir / "LF01.mp3"
    synthesize_text(narration, audio_path, 1)
    plan = LongformPlan(
        series_title="测试剧",
        episode_title="S01E01",
        cover_title="真相终于曝光",
        segments=[
            LongformSegment(
                id="LF01",
                start=0,
                end=5,
                mode="narration",
                narration=narration,
                audio_path="audio/LF01.mp3",
                audio_duration=media_duration(audio_path),
            ),
            LongformSegment(id="LF02", start=5, end=12, mode="original"),
        ],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    (job_dir / "longform_translations.json").write_text(
        '{"0":"这很重要。","1":"真相揭晓了。"}', encoding="utf-8"
    )

    result = render_longform_job(job_id)

    video = Path(result["video"])
    cover = Path(result["cover"])
    assert video.exists()
    assert cover.exists()
    assert 9.0 < media_duration(video) < 12.0
    assert (job_dir / "output" / "longform_render_meta.json").exists()
    assert (job_dir / "output" / "cover_9x16.jpg").exists()
    assert (job_dir / "output" / "cover_3x4.jpg").exists()


def test_render_longform_job_removes_rejected_video(tmp_path: Path, monkeypatch) -> None:
    import pytest

    import clipforge.pipeline.longform_render as longform_render
    from clipforge.config import get_settings

    job_id = "lfreject01"
    job_dir = get_settings().jobs_dir / job_id
    segments_dir = job_dir / "longform_segments"
    segments_dir.mkdir(parents=True)
    (job_dir / "raw.mp4").write_bytes(b"raw")
    (segments_dir / "LF01.mp4").write_bytes(b"segment")
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=10, mode="original")],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    longform_render.write_segment_subtitles([], {}, plan.segments[0], segments_dir / "LF01.ass")

    def fake_concat(_paths: list[Path], output_path: Path) -> None:
        output_path.write_bytes(b"bad-output")

    def fake_duration(path: Path) -> float:
        return 100.0 if path.name == "video_16x9.mp4" else 10.0

    monkeypatch.setattr(longform_render, "_concat_segments", fake_concat)
    monkeypatch.setattr(longform_render, "media_duration", fake_duration)

    with pytest.raises(RuntimeError, match="时长异常"):
        longform_render.render_longform_job(job_id)

    assert not (job_dir / "output" / "video_16x9.mp4").exists()


def test_moderation_assessments_censor_or_skip_segments() -> None:
    from clipforge.pipeline.longform_moderation import _apply_assessments

    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        character_aliases={"Timothy": "落魄老爸"},
        segments=[
            LongformSegment(id="LF01", start=0, end=30, mode="original", censor=True),
            LongformSegment(
                id="LF02",
                start=30,
                end=60,
                mode="narration",
                narration="过渡解说",
            ),
            LongformSegment(id="LF03", start=60, end=90, mode="original"),
        ],
    )

    moderated = _apply_assessments(
        plan,
        {
            "LF01": {"action": "keep", "reason": "普通对白"},
            "LF02": {"action": "skip", "reason": "露骨画面"},
            "LF03": {"action": "censor", "reason": "血腥伤口"},
        },
    )

    assert [segment.id for segment in moderated.segments] == ["LF01", "LF02"]
    assert [segment.mode for segment in moderated.segments] == ["original", "original"]
    assert moderated.segments[0].censor is False
    assert moderated.segments[1].censor is True
    assert moderated.character_aliases == {"Timothy": "落魄老爸"}


def test_snap_plan_to_subtitles_moves_boundaries_to_cue_edges() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(10.0, 12.0, "one"), (12.0, 15.0, "two"), (30.0, 33.0, "three")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=9.0, end=14.0, mode="original")],
    )

    snapped = snap_plan_to_subtitles(plan, entries)

    assert snapped.segments[0].start == 10.0
    assert snapped.segments[0].end == 15.0


def test_narration_censor_uses_mosaic_filter(tmp_path: Path, monkeypatch) -> None:
    from clipforge.pipeline.longform_render import render_narration_segment

    commands: list[list[str]] = []
    monkeypatch.setattr(
        "clipforge.pipeline.longform_render.run_command",
        lambda command, timeout=0: commands.append(command),
    )
    raw = tmp_path / "raw.mp4"
    raw.write_bytes(b"fake")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / "LF01.mp3").write_bytes(b"fake")
    segment = LongformSegment(
        id="LF01",
        start=0,
        end=30,
        mode="narration",
        narration="过渡解说",
        censor=True,
        audio_path="audio/LF01.mp3",
        audio_duration=5,
    )
    subtitles = tmp_path / "segment.ass"
    subtitles.write_text("", encoding="utf-8")

    render_narration_segment(raw, segment, subtitles, tmp_path / "segments" / "LF01.mp4")

    assert "scale=160:90" in commands[0][commands[0].index("-filter_complex") + 1]
    input_index = commands[0].index(str(raw))
    assert commands[0][input_index - 3 : input_index - 1] == ["-t", "30.000"]


def test_cover_source_prefers_uncensored_original_segment() -> None:
    from clipforge.pipeline.longform_render import _cover_source_segment

    censored = LongformSegment(id="LF01", start=0, end=10, mode="original", censor=True)
    clean = LongformSegment(id="LF02", start=10, end=20, mode="original")
    plan = LongformPlan(series_title="测试剧", cover_title="测试", segments=[censored, clean])

    assert _cover_source_segment(plan) == clean


def test_moderation_does_not_restore_rejected_original_segments() -> None:
    import pytest

    from clipforge.pipeline.longform_moderation import _apply_assessments

    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )

    with pytest.raises(ValueError, match="重新规划"):
        _apply_assessments(plan, {"LF01": {"action": "skip", "reason": "露骨画面"}})


def test_snap_plan_to_subtitles_reverts_when_boundaries_would_overlap() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(0.0, 20.0, "long"), (20.0, 22.0, "next")]
    first = LongformSegment(id="LF01", start=0, end=15, mode="original")
    second = LongformSegment(id="LF02", start=15, end=22, mode="original")
    plan = LongformPlan(series_title="测试剧", cover_title="测试", segments=[first, second])

    snapped = snap_plan_to_subtitles(plan, entries, tolerance=6)

    assert [(segment.start, segment.end) for segment in snapped.segments] == [(0, 15), (15, 22)]


def test_validate_longform_allows_padded_narration_overrun() -> None:
    from clipforge.pipeline.longform import validate_longform_plan_ready

    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(
                id="LF01",
                start=0,
                end=10,
                mode="narration",
                narration="过渡解说",
                audio_path="audio/LF01.mp3",
                audio_duration=11,
            ),
            LongformSegment(id="LF02", start=10, end=150, mode="original"),
        ],
    )

    validate_longform_plan_ready(plan)


def test_narration_overrun_pads_video_inside_approved_range(tmp_path: Path, monkeypatch) -> None:
    from clipforge.pipeline.longform_render import render_narration_segment

    commands: list[list[str]] = []
    monkeypatch.setattr(
        "clipforge.pipeline.longform_render.run_command",
        lambda command, timeout=0: commands.append(command),
    )
    raw = tmp_path / "raw.mp4"
    raw.write_bytes(b"fake")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / "LF01.mp3").write_bytes(b"fake")
    segment = LongformSegment(
        id="LF01",
        start=0,
        end=30,
        mode="narration",
        narration="过渡解说",
        audio_path="audio/LF01.mp3",
        audio_duration=35,
    )
    subtitles = tmp_path / "segment.ass"
    subtitles.write_text("", encoding="utf-8")

    render_narration_segment(raw, segment, subtitles, tmp_path / "segments" / "LF01.mp4")

    filter_complex = commands[0][commands[0].index("-filter_complex") + 1]
    assert "tpad=stop_mode=clone:stop_duration=5.000" in filter_complex


def test_poster_cover_uses_series_poster_layout(tmp_path: Path) -> None:
    from PIL import Image

    from clipforge.pipeline.longform_render import make_longform_cover

    poster = tmp_path / "poster.jpg"
    Image.new("RGB", (780, 1170), "#254f7a").save(poster)
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="枪声前的入住日",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )
    target = tmp_path / "cover.jpg"

    make_longform_cover(
        tmp_path / "missing.mp4",
        plan,
        target,
        episode_label="第三季第一集",
        poster_path=poster,
    )

    assert target.exists()
    with Image.open(target) as cover:
        assert cover.size == (1920, 1080)


def test_platform_covers_use_vertical_sizes(tmp_path: Path) -> None:
    from PIL import Image

    from clipforge.pipeline.longform_render import make_longform_platform_covers

    poster = tmp_path / "poster.jpg"
    Image.new("RGB", (780, 1170), "#254f7a").save(poster)
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="枪声前的入住日",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )

    covers = make_longform_platform_covers(
        tmp_path / "missing.mp4",
        plan,
        tmp_path,
        episode_label="第三季第一集",
        poster_path=poster,
    )

    with Image.open(covers["portrait_9x16"]) as cover:
        assert cover.size == (1080, 1920)
        profile_crop = cover.convert("RGB").crop((0, 240, 1080, 1680))
        title_band = profile_crop.crop((100, 0, 1080, 300))
        gold_pixels = sum(
            1
            for red, green, blue in title_band.getdata()
            if red > 180 and green > 140 and blue < 120
        )
        assert gold_pixels > 500
    with Image.open(covers["xiaohongshu_3x4"]) as cover:
        assert cover.size == (1080, 1440)


def test_frame_cover_episode_title_survives_profile_crop(tmp_path: Path) -> None:
    from PIL import Image

    from clipforge.pipeline.longform_render import _finish_vertical_cover

    plan = LongformPlan(
        series_title="测试剧",
        cover_title="枪声前的入住日",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )
    target = tmp_path / "frame_cover.jpg"
    _finish_vertical_cover(
        Image.new("RGB", (1920, 1080), "#254f7a"),
        plan,
        target,
        episode_label="第三季第一集",
        width=1080,
        height=1920,
        show_series_title=True,
    )

    with Image.open(target) as cover:
        profile_crop = cover.convert("RGB").crop((0, 240, 1080, 1680))
    top_margin = profile_crop.crop((200, 0, 880, 12))
    title_zone = profile_crop.crop((100, 20, 1080, 140))

    def gold_pixels(image: Image.Image) -> int:
        return sum(
            1 for red, green, blue in image.getdata() if red > 180 and green > 140 and blue < 120
        )

    assert gold_pixels(top_margin) == 0
    assert gold_pixels(title_zone) > 500


def test_longform_segment_cache_invalidates_when_translations_change(
    isolated_settings: Settings, monkeypatch
) -> None:
    import json

    import clipforge.pipeline.longform_render as render_module
    from clipforge.pipeline.longform_render import render_longform_job

    job_id = "translation-cache-job"
    job_dir = isolated_settings.jobs_dir / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "raw.mp4").write_bytes(b"video")
    (job_dir / "raw.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nhello\n", encoding="utf-8"
    )
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    translations_path = job_dir / "longform_translations.json"
    translations_path.write_text("{}", encoding="utf-8")

    render_calls: list[str] = []

    def fake_render_original(
        raw_video: Path, segment: LongformSegment, subtitle_path: Path, target: Path
    ) -> None:
        render_calls.append(segment.id)
        target.write_bytes(subtitle_path.read_bytes())

    def fake_concat(segment_paths: list[Path], target: Path) -> None:
        target.write_bytes(b"video")

    def fake_cover(raw_video: Path, plan_arg: LongformPlan, target: Path, **kwargs: object) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"cover")

    def fake_platform_covers(
        raw_video: Path, plan_arg: LongformPlan, output_dir: Path, **kwargs: object
    ) -> dict[str, Path]:
        covers = {"portrait_9x16": output_dir / "cover_9x16.jpg"}
        covers["portrait_9x16"].write_bytes(b"cover")
        return covers

    monkeypatch.setattr(render_module, "render_original_segment", fake_render_original)
    monkeypatch.setattr(render_module, "_concat_segments", fake_concat)
    monkeypatch.setattr(render_module, "media_duration", lambda path: 30.0)
    monkeypatch.setattr(
        render_module, "_series_cover_context", lambda job, settings: (None, "第一季第一集")
    )
    monkeypatch.setattr(render_module, "make_longform_cover", fake_cover)
    monkeypatch.setattr(render_module, "make_longform_platform_covers", fake_platform_covers)

    render_longform_job(job_id)
    render_longform_job(job_id)
    assert render_calls == ["LF01"]

    translations_path.write_text(json.dumps({"0": "你好"}, ensure_ascii=False), encoding="utf-8")
    render_longform_job(job_id)

    assert render_calls == ["LF01", "LF01"]
    assert "你好" in (job_dir / "longform_segments" / "LF01.ass").read_text(encoding="utf-8")


def test_series_character_aliases_are_saved_and_reused(isolated_settings: Settings) -> None:
    from clipforge.db import create_job
    from clipforge.pipeline.longform import (
        load_series_character_aliases,
        save_series_character_aliases,
    )

    episode = (
        isolated_settings.series_download_dir / "white-lotus" / "S03" / "white-lotus.s03e03.mp4"
    )
    episode.parent.mkdir(parents=True)
    episode.write_bytes(b"video")
    job_id = create_job("upload", str(episode), "测试剧", pipeline_type="longform")

    save_series_character_aliases(job_id, {"Timothy": "落魄老爸", "Rick": "神秘老头"})
    save_series_character_aliases(job_id, {"Timothy": "破产富商", "Belinda": "黑人理疗师"})

    assert load_series_character_aliases(job_id) == {
        "Timothy": "落魄老爸",
        "Rick": "神秘老头",
        "Belinda": "黑人理疗师",
    }


def test_plan_prompt_includes_existing_character_aliases() -> None:
    from clipforge.pipeline.longform import _plan_prompt

    prompt = _plan_prompt("测试剧", 3600, "", existing_aliases={"Timothy": "落魄老爸"})

    assert '"Timothy": "落魄老爸"' in prompt


def test_snap_plan_to_subtitles_ignores_cold_open_story_jump() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(0.0, 3.0, "opening"), (30.0, 34.0, "hook"), (35.0, 38.0, "story")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=29.5, end=33.5, mode="original", kind="cold_open"),
            LongformSegment(id="LF02", start=0.4, end=3.4, mode="original"),
            LongformSegment(id="LF03", start=34.8, end=38.4, mode="original"),
        ],
    )

    snapped = snap_plan_to_subtitles(plan, entries)

    assert snapped.segments[0].start == 30.0
    assert snapped.segments[1].start == 0.0
    assert snapped.segments[1].end == 3.0


def test_cold_open_snap_keeps_original_when_boundaries_make_it_too_long() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(30.0, 42.0, "long cue")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=31.0, end=39.0, mode="original", kind="cold_open"),
            LongformSegment(id="LF02", start=0.0, end=30.0, mode="original"),
        ],
    )

    snapped = snap_plan_to_subtitles(plan, entries)

    assert snapped.segments[0].start == 31.0
    assert snapped.segments[0].end == 39.0


def test_series_slug_named_series_can_store_aliases(isolated_settings: Settings) -> None:
    from clipforge.db import create_job
    from clipforge.pipeline.longform import (
        load_series_character_aliases,
        save_series_character_aliases,
    )

    episode = isolated_settings.series_download_dir / "series" / "S01" / "episode.mp4"
    episode.parent.mkdir(parents=True)
    episode.write_bytes(b"video")
    job_id = create_job("upload", str(episode), "测试剧", pipeline_type="longform")

    save_series_character_aliases(job_id, {"Timothy": "落魄老爸"})

    assert load_series_character_aliases(job_id) == {"Timothy": "落魄老爸"}


def test_cold_open_snap_does_not_replace_selected_hook() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(30.0, 38.0, "different cue")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(id="LF01", start=35.0, end=43.0, mode="original", kind="cold_open"),
            LongformSegment(id="LF02", start=0.0, end=30.0, mode="original"),
        ],
    )

    snapped = snap_plan_to_subtitles(plan, entries)

    assert snapped.segments[0].start == 35.0
    assert snapped.segments[0].end == 43.0


def test_cold_open_exact_decimal_boundaries_are_valid() -> None:
    for end in (4.1, 10.1):
        plan = LongformPlan(
            series_title="测试剧",
            cover_title="测试",
            segments=[
                LongformSegment(id="LF01", start=0.1, end=end, mode="original", kind="cold_open"),
                LongformSegment(id="LF02", start=20.0, end=30.0, mode="original"),
            ],
        )
        assert plan.segments[0].kind == "cold_open"


def test_cold_open_snap_preserves_precision_at_duration_boundary() -> None:
    from clipforge.pipeline.longform import snap_plan_to_subtitles

    entries = [(100.0, 110.0096, "boundary cue")]
    plan = LongformPlan(
        series_title="测试剧",
        cover_title="测试",
        segments=[
            LongformSegment(
                id="LF01", start=100.0, end=110.0096, mode="original", kind="cold_open"
            ),
            LongformSegment(id="LF02", start=0.0, end=30.0, mode="original"),
        ],
    )

    snapped = snap_plan_to_subtitles(plan, entries)
    encoded = snapped.model_copy(deep=True)
    reloaded = LongformPlan.model_validate(encoded.model_dump())

    assert reloaded.segments[0].end == 110.0096


def test_longform_concat_mixes_low_volume_bgm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_settings: Settings
) -> None:
    from clipforge.pipeline import longform_render

    bgm_dir = isolated_settings.assets_dir / "bgm"
    bgm_dir.mkdir(parents=True)
    (bgm_dir / "city-loop.mp3").write_bytes(b"mp3")
    custom_bgm = bgm_dir / "custom.wav"
    custom_bgm.write_bytes(b"wav")
    segment = tmp_path / "LF01.mp4"
    segment.write_bytes(b"video")
    commands: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: float = 600) -> None:
        commands.append(command)

    monkeypatch.setattr(longform_render, "run_command", fake_run)

    longform_render._concat_segments([segment], tmp_path / "video_16x9.mp4")

    command = commands[0]
    filter_complex = command[command.index("-filter_complex") + 1]
    assert "-stream_loop" in command
    assert str(custom_bgm) in command
    assert "volume=-26dB" in filter_complex
    assert "normalize=0" in filter_complex
    custom_bgm.unlink()
    assert longform_render.find_bgm_file(bgm_dir) == bgm_dir / "city-loop.mp3"


def test_corrupt_cached_segment_is_recreated(tmp_path: Path) -> None:
    from clipforge.pipeline.longform_render import cached_segment_video_valid

    corrupt = tmp_path / "LF01.mp4"
    corrupt.write_bytes(b"partial ffmpeg output")

    assert cached_segment_video_valid(corrupt, 8.0) is False


def test_short_fallback_plan_has_scaled_viewpoint_output() -> None:
    from clipforge.pipeline.longform_acceptance import _viewpoint_issues

    plan = fallback_longform_plan(300, "测试剧")

    assert not _viewpoint_issues(plan, 300)
