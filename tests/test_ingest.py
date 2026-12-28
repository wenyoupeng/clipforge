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
