from typing import Any

import pytest

from clipforge.db import enqueue_series_download, get_job, require_series_download
from clipforge.pipeline.series_download import EpisodeDownloadResult
from clipforge.series_worker import SeriesDownloadWorker


def make_result() -> EpisodeDownloadResult:
    return EpisodeDownloadResult(
        series_slug="white-lotus",
        season=3,
        episode=1,
        file_path="data/test/episode.mp4",
        subtitle_path="data/test/episode.en.srt",
        duration=3600.0,
        width=1920,
        height=1080,
        has_audio=True,
        source="vidrift",
    )


def test_series_worker_marks_download_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    download_id = enqueue_series_download(111803, "white-lotus", 3, 1)
    monkeypatch.setattr(
        "clipforge.series_worker.download_series_episode",
        lambda *args, **kwargs: make_result(),
    )
    item: dict[str, Any] = require_series_download(download_id)
    SeriesDownloadWorker()._process(item)
    row = require_series_download(download_id)
    assert row["status"] == "COMPLETED"
    assert row["file_path"] == "data/test/episode.mp4"
    assert row["subtitle_path"] == "data/test/episode.en.srt"


def test_series_worker_marks_download_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    download_id = enqueue_series_download(111803, "white-lotus", 3, 1)

    def fail(*args: object, **kwargs: object) -> EpisodeDownloadResult:
        raise RuntimeError("解析失败")

    monkeypatch.setattr("clipforge.series_worker.download_series_episode", fail)
    item: dict[str, Any] = require_series_download(download_id)
    SeriesDownloadWorker()._process(item)
    row = require_series_download(download_id)
    assert row["status"] == "FAILED"
    assert "解析失败" in row["error_message"]


def test_series_worker_auto_imports_completed_episode(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"video")
    result = make_result()
    object.__setattr__(result, "file_path", str(video))
    download_id = enqueue_series_download(
        111803, "white-lotus", 3, 1, series_title="The White Lotus"
    )
    monkeypatch.setattr(
        "clipforge.series_worker.download_series_episode",
        lambda *args, **kwargs: result,
    )
    submitted: list[str] = []
    item: dict[str, Any] = require_series_download(download_id)

    SeriesDownloadWorker(on_job_created=submitted.append)._process(item)

    row = require_series_download(download_id)
    assert row["progress_step"] == "已自动导入长解说精剪"
    assert len(submitted) == 1
    assert get_job(submitted[0])["pipeline_type"] == "longform"
    assert get_job(submitted[0])["title"] == "The White Lotus 第三季第一集"
