from typing import Any

import pytest

from clipforge.db import enqueue_series_download, require_series_download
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
