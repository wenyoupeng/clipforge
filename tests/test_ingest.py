from pathlib import Path

import pytest
import yt_dlp

from clipforge.pipeline.ingest import YTDLP_FORMAT_SELECTOR


def test_ytdlp_selector_supports_split_audio_video_tracks() -> None:
    formats = [
        {
            "format_id": "video",
            "url": "https://example.com/video",
            "vcodec": "h264",
            "acodec": "none",
            "height": 1080,
            "ext": "mp4",
        },
        {
            "format_id": "audio",
            "url": "https://example.com/audio",
            "vcodec": "none",
            "acodec": "aac",
            "ext": "m4a",
        },
    ]
    ydl = yt_dlp.YoutubeDL()
    selector = ydl.build_format_selector(YTDLP_FORMAT_SELECTOR)

    selected = ydl._select_formats(formats, selector)

    assert selected[0]["format_id"] == "video+audio"
    assert [item["format_id"] for item in selected[0]["requested_formats"]] == [
        "video",
        "audio",
    ]


def test_ingest_job_updates_placeholder_title_from_source(monkeypatch) -> None:
    from clipforge.db import create_job, get_job, require_job
    from clipforge.pipeline import ingest

    job_id = create_job("url", "https://example.com/video", "")
    captured: list[str] = []

    def fake_ingest_url(_url, _job_dir, title):
        captured.append(title)
        return {"title": "源站真实标题"}

    monkeypatch.setattr(ingest, "ingest_url", fake_ingest_url)

    meta = ingest.ingest_job(require_job(job_id))

    assert meta["title"] == "源站真实标题"
    assert captured == [""]
    job = get_job(job_id)
    assert job is not None
    assert job["title"] == "源站真实标题"


def test_ingest_url_uses_option_separator(monkeypatch, tmp_path) -> None:
    commands: list[list[str]] = []

    class Result:
        stdout = ""
        stderr = ""
        returncode = 0

    def fake_run(command: list[str], *, timeout: int = 600) -> Result:
        commands.append(command)
        return Result()

    monkeypatch.setattr("clipforge.pipeline.ingest.run_command", fake_run)
    monkeypatch.setattr(
        "clipforge.pipeline.ingest.validate_video_file",
        lambda _path, _settings: {"duration": 10, "width": 1, "height": 1, "has_audio": True},
    )
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "raw.mp4").write_bytes(b"video")
    from clipforge.pipeline.ingest import ingest_url

    ingest_url("--help", job_dir, "x")
    assert commands[0][-2:] == ["--", "--help"]


def test_create_job_accepts_longform_pipeline_type() -> None:
    from clipforge.db import create_job, require_job

    job_id = create_job(
        "upload",
        "data/series/white-lotus/S03/white-lotus.s03e01.mp4",
        "白莲花度假村 S03E01",
        pipeline_type="longform",
    )

    job = require_job(job_id)
    assert job["pipeline_type"] == "longform"


def test_ingest_movie_part_cuts_video_and_rebases_subtitle(tmp_path) -> None:
    from clipforge.movie_parts import movie_part_source_value
    from clipforge.pipeline.common import run_command
    from clipforge.pipeline.ingest import ingest_series_episode

    source = tmp_path / "movie" / "obsession.movie.mp4"
    source.parent.mkdir()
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
            "testsrc2=size=320x180:rate=12",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100",
            "-t",
            "6.3",
            "-c:v",
            "libx264",
            "-g",
            "24",
            "-keyint_min",
            "24",
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            str(source),
        ]
    )
    source.with_suffix(".en.srt").write_text(
        "1\n00:00:00,500 --> 00:00:01,500\nfirst\n\n"
        "2\n00:00:02,500 --> 00:00:03,500\nsecond\n\n"
        "3\n00:00:04,500 --> 00:00:05,500\nthird\n",
        encoding="utf-8",
    )
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    part_source = movie_part_source_value(str(source), 2)

    meta = ingest_series_episode(Path(part_source), job_dir, "痴迷 电影解说 中")

    assert 1.8 <= float(meta["duration"]) <= 2.5
    subtitle = (job_dir / "raw.en.srt").read_text(encoding="utf-8")
    assert "second" in subtitle
    assert "first" not in subtitle
    assert "third" not in subtitle


def test_movie_part_keyframe_boundaries_do_not_overlap(monkeypatch, tmp_path) -> None:
    import clipforge.pipeline.ingest as ingest

    source = tmp_path / "obsession.movie.mp4"
    source.write_bytes(b"video")
    monkeypatch.setattr(
        ingest,
        "video_info",
        lambda _path: (6.3, 1920, 1080, True),
    )
    monkeypatch.setattr(ingest, "_video_keyframe_times", lambda _path: [0.0, 0.4, 2.4, 4.4, 6.0])

    def fake_run(command: list[str], *, timeout: int = 600) -> None:
        Path(command[-1]).write_bytes(b"part")

    monkeypatch.setattr(ingest, "run_command", fake_run)

    bounds = [
        ingest._cut_movie_part(source, tmp_path / f"part{part}.mp4", part) for part in (1, 2, 3)
    ]

    assert bounds == [(0.0, 2.4), (2.4, 4.4), (4.4, 6.3)]


def test_movie_part_keyframe_boundaries_reject_unusable_sparse_keyframes() -> None:
    import clipforge.pipeline.ingest as ingest

    with pytest.raises(ValueError, match="无法切出三段可用时长"):
        ingest._movie_part_keyframe_boundaries(6.3, [0.0, 0.4, 4.4, 6.0])


def test_ingest_series_episode_hardlinks_video_and_imports_subtitle(monkeypatch, tmp_path) -> None:
    from clipforge.pipeline.ingest import ingest_series_episode

    series_dir = tmp_path / "downloaded-series"
    series_dir.mkdir()
    source = series_dir / "show.s01e01.mp4"
    source.write_bytes(b"video")
    series_dir.joinpath("show.s01e01.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8"
    )
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    monkeypatch.setattr(
        "clipforge.pipeline.ingest.validate_video_file",
        lambda *_args, **_kwargs: {
            "duration": 1200.0,
            "width": 1920,
            "height": 1080,
            "has_audio": True,
        },
    )

    meta = ingest_series_episode(source, job_dir, "测试剧 S01E01")

    assert meta["source_type"] == "series"
    assert (job_dir / "raw.mp4").exists()
    assert (job_dir / "raw.en.srt").exists()
    assert source.exists()
