from pathlib import Path

from PIL import Image

from clipforge.db import create_job, get_job, update_job_status
from clipforge.pipeline.common import ffprobe_json, run_command
from clipforge.schemas import load_shots, load_storyboard
from clipforge.worker import process_job


def make_input_video(path: Path) -> None:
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
            "testsrc2=size=640x360:rate=15:duration=12",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "28",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
    )


def test_video_info_uses_picture_duration_with_trailing_audio(tmp_path) -> None:
    target = tmp_path / "trailing-audio.mp4"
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
            "testsrc2=size=320x180:rate=10:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(target),
        ]
    )
    from clipforge.pipeline.common import video_info

    duration, width, height, has_audio = video_info(target)
    assert abs(duration - 1.0) < 0.15
    assert (width, height, has_audio) == (320, 180, True)


def test_repeated_shot_is_rendered_for_each_binding(tmp_path) -> None:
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
            "testsrc2=size=320x180:rate=15:duration=5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ]
    )
    from clipforge.pipeline.common import media_duration
    from clipforge.pipeline.render import _render_line_segment
    from clipforge.schemas import Line, Shot

    shot = Shot(id="S01", start=0.0, end=2.0, duration=2.0)
    line = Line(
        id="L01",
        text="重复镜头测试",
        highlight_keywords=[],
        shot_ids=["S01", "S01"],
        audio_duration=4.0,
    )
    target = tmp_path / "segment.mp4"

    _render_line_segment(source, line, {"S01": shot}, target, pad_end=False)

    assert abs(media_duration(target) - 4.0) < 0.15


def test_subtitle_chunks_preserve_highlight_keywords() -> None:
    from clipforge.pipeline.render import _chunks

    text = "前面的铺垫很长,关键时刻真的能省事不少。"
    chunks = _chunks(text, protected=["关键", "省事"])
    assert all(len(chunk) <= 12 for chunk in chunks)
    assert any("关键" in chunk for chunk in chunks)
    assert any("省事" in chunk for chunk in chunks)
    assert "".join(chunks) == text


def test_render_cover_label_follows_content_direction(monkeypatch) -> None:
    from clipforge.config import get_settings
    from clipforge.pipeline import render
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_id = create_job(
        "url", "https://example.com/video", "解压测试", content_direction="satisfying"
    )
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "raw.mp4").write_bytes(b"video")
    (job_dir / "audio").mkdir()
    (job_dir / "audio" / "L01.mp3").write_bytes(b"audio")
    shots = make_shots()
    storyboard = make_storyboard()
    dump_shots(job_dir / "shots.json", shots)
    dump_storyboard(job_dir / "storyboard.json", storyboard)

    monkeypatch.setattr(
        render,
        "_render_line_segment",
        lambda *_args, **_kwargs: _args[3].write_bytes(b"segment"),
    )
    monkeypatch.setattr(
        render,
        "_concat_final",
        lambda *_args, **_kwargs: _args[4].write_bytes(b"video"),
    )
    captured: list[str] = []

    def fake_make_cover(*_args, **_kwargs) -> None:
        captured.append(str(_args[4]))
        _args[3].write_bytes(b"cover")

    monkeypatch.setattr(render, "make_cover", fake_make_cover)

    result = render.render_job(job_id)

    assert result["video"].endswith("video_9x16.mp4")
    assert captured == ["解压修复 · 过程爽感"]


def test_multiline_narration_uses_ass_line_breaks(tmp_path) -> None:
    from clipforge.pipeline.render import write_subtitles
    from tests.conftest import make_storyboard

    target = tmp_path / "subtitles.ass"
    write_subtitles(make_storyboard(text="第一行\n第二行"), target)

    lines = target.read_text(encoding="utf-8").splitlines()
    events = [line for line in lines if line.startswith("Dialogue:")]
    assert len(events) == 1
    assert r"\N" in events[0]


def test_full_mock_pipeline_with_real_ffmpeg_render(tmp_path) -> None:
    source = tmp_path / "source.mp4"
    make_input_video(source)
    job_id = create_job("upload", str(source), "端到端测试")

    assert process_job(job_id) is True
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "WAIT_REVIEW", job.get("error_message")

    job_dir = tmp_path / "data" / "jobs" / job_id
    shots = load_shots(job_dir / "shots.json")
    storyboard = load_storyboard(job_dir / "storyboard.json")
    assert len(shots) >= 4
    assert 180 <= storyboard.total_text_length <= 250
    assert all(line.audio_duration and line.audio_duration >= 1.2 for line in storyboard.lines)
    from clipforge.pipeline.validator import validate_storyboard_timing

    timing_report = validate_storyboard_timing(storyboard, shots)
    assert timing_report.green is True, timing_report.model_dump_json()
    assert (job_dir / "sheets" / "sheet_01.jpg").exists()
    assert (job_dir / "previews" / "S01.mp4").exists()
    assert not (job_dir / "output" / "video_9x16.mp4").exists()

    update_job_status(job_id, "RENDERING")
    assert process_job(job_id) is True
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "COMPLETED", job.get("error_message")

    video_path = job_dir / "output" / "video_9x16.mp4"
    cover_path = job_dir / "output" / "cover_3x4.jpg"
    assert video_path.exists()
    assert cover_path.exists()
    from clipforge.pipeline.common import media_duration
    from clipforge.pipeline.render import GAP_SECONDS

    first_line = storyboard.lines[0]
    first_segment_duration = media_duration(job_dir / "segments" / f"{first_line.id}.mp4")
    assert abs(first_segment_duration - (float(first_line.audio_duration) + GAP_SECONDS)) < 0.12

    probe = ffprobe_json(video_path)
    video_stream = next(stream for stream in probe["streams"] if stream["codec_type"] == "video")
    audio_stream = next(stream for stream in probe["streams"] if stream["codec_type"] == "audio")
    assert video_stream["codec_name"] == "h264"
    assert video_stream["width"] == 1080
    assert video_stream["height"] == 1920
    assert audio_stream["sample_rate"] == "44100"
    assert float(probe["format"]["duration"]) > 15
    assert abs(float(video_stream["duration"]) - float(audio_stream["duration"])) < 0.15

    with Image.open(cover_path) as cover:
        assert cover.size == (1080, 1440)

    from clipforge.db import list_publish_records

    publish_records = list_publish_records(job_id)
    assert len(publish_records) == 3
    assert all(record["status"] == "DRAFT_SAVED" for record in publish_records)
    assert len(list((job_dir / "output" / "publish_mock").glob("*.json"))) == 3
