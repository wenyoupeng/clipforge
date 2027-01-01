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
    monkeypatch.setattr("clipforge.series_worker.series_download_window_open", lambda *args: True)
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
    assert row["progress_step"] == "整批下载完成\uff0c已导入长解说精剪"
    assert len(submitted) == 1
    assert get_job(submitted[0])["pipeline_type"] == "longform"
    assert get_job(submitted[0])["title"] == "The White Lotus 第三季第一集"


def test_series_worker_auto_imports_movie_as_three_parts(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    video = tmp_path / "obsession.movie.mp4"
    video.write_bytes(b"video")
    result = make_result()
    object.__setattr__(result, "file_path", str(video))
    download_id = enqueue_series_download(
        1339713,
        "obsession",
        0,
        1,
        series_title="痴迷 Obsession",
        media_type="movie",
    )
    monkeypatch.setattr(
        "clipforge.series_worker.download_series_episode",
        lambda *args, **kwargs: result,
    )
    submitted: list[str] = []
    item: dict[str, Any] = require_series_download(download_id)

    SeriesDownloadWorker(on_job_created=submitted.append)._process(item)

    assert len(submitted) == 3
    assert [get_job(job_id)["title"] for job_id in submitted] == [
        "痴迷 Obsession 电影解说 上",
        "痴迷 Obsession 电影解说 中",
        "痴迷 Obsession 电影解说 下",
    ]
    assert all(get_job(job_id)["pipeline_type"] == "longform" for job_id in submitted)


def test_queued_series_download_respects_scheduled_start() -> None:
    from clipforge.db import next_queued_series_download, update_series_download

    download_id = enqueue_series_download(111803, "white-lotus", 3, 1)
    update_series_download(download_id, scheduled_after="2999-01-01T19:00:00+00:00")

    assert next_queued_series_download() is None

    update_series_download(download_id, scheduled_after="2000-01-01T19:00:00+00:00")
    assert next_queued_series_download()["id"] == download_id


def test_series_batch_imports_only_after_all_episodes_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    first_id = enqueue_series_download(111803, "white-lotus", 3, 1, series_title="The White Lotus")
    second_id = enqueue_series_download(111803, "white-lotus", 3, 2, series_title="The White Lotus")

    def fake_download(
        _tmdb_id: int,
        _slug: str,
        _season: int,
        episode: int,
        **kwargs: object,
    ) -> EpisodeDownloadResult:
        video = tmp_path / f"episode-{episode}.mp4"
        video.write_bytes(b"video")
        result = make_result()
        object.__setattr__(result, "episode", episode)
        object.__setattr__(result, "file_path", str(video))
        return result

    monkeypatch.setattr("clipforge.series_worker.download_series_episode", fake_download)
    submitted: list[str] = []
    worker = SeriesDownloadWorker(on_job_created=submitted.append)

    first: dict[str, Any] = require_series_download(first_id)
    worker._process(first)
    assert submitted == []
    assert "等待整部剩余 1 个文件" in str(require_series_download(first_id)["progress_step"])

    second: dict[str, Any] = require_series_download(second_id)
    worker._process(second)

    assert len(submitted) == 2
    assert (
        require_series_download(first_id)["progress_step"] == "整批下载完成\uff0c已导入长解说精剪"
    )
    assert (
        require_series_download(second_id)["progress_step"] == "整批下载完成\uff0c已导入长解说精剪"
    )


def test_series_download_window_blocks_daytime() -> None:
    from datetime import datetime

    from clipforge.series_worker import series_download_window_open

    daytime = datetime.fromisoformat("2026-01-01T12:00:00+08:00")
    evening = datetime.fromisoformat("2026-01-01T21:00:00+08:00")
    overnight = datetime.fromisoformat("2026-01-02T08:59:00+08:00")
    morning = datetime.fromisoformat("2026-01-02T09:00:00+08:00")

    assert not series_download_window_open("21:00", "09:00", daytime)
    assert series_download_window_open("21:00", "09:00", evening)
    assert series_download_window_open("21:00", "09:00", overnight)
    assert not series_download_window_open("21:00", "09:00", morning)


def test_editing_follows_click_order_not_download_completion_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    first_id = enqueue_series_download(1, "first-show", 1, 1, series_title="First")
    second_id = enqueue_series_download(2, "second-show", 1, 1, series_title="Second")

    def fake_download(
        tmdb_id: int,
        slug: str,
        _season: int,
        episode: int,
        **kwargs: object,
    ) -> EpisodeDownloadResult:
        video = tmp_path / f"{slug}-{episode}.mp4"
        video.write_bytes(b"video")
        result = make_result()
        object.__setattr__(result, "series_slug", slug)
        object.__setattr__(result, "file_path", str(video))
        return result

    monkeypatch.setattr("clipforge.series_worker.download_series_episode", fake_download)
    submitted: list[str] = []
    worker = SeriesDownloadWorker(on_job_created=submitted.append)

    worker._process(require_series_download(second_id))
    assert submitted == []

    worker._process(require_series_download(first_id))
    assert len(submitted) == 2
    assert get_job(submitted[0])["title"] == "First 第一季第一集"
    assert get_job(submitted[1])["title"] == "Second 第一季第一集"


def test_prioritize_batch_moves_it_to_front_of_download_queue() -> None:
    from clipforge.db import next_queued_series_download, prioritize_series_download_batch

    first_id = enqueue_series_download(1, "first-show", 1, 1)
    second_id = enqueue_series_download(2, "second-show", 1, 1)
    assert next_queued_series_download()["id"] == first_id

    prioritize_series_download_batch(2, "second-show", "tv")
    assert next_queued_series_download()["id"] == second_id


def test_download_timeout_at_window_end_requeues_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    download_id = enqueue_series_download(1, "first-show", 1, 1)

    def fail(*args: object, **kwargs: object) -> EpisodeDownloadResult:
        raise RuntimeError("command timed out")

    monkeypatch.setattr("clipforge.series_worker.download_series_episode", fail)
    monkeypatch.setattr(
        "clipforge.series_worker.series_download_window_open", lambda *args, **kwargs: False
    )
    SeriesDownloadWorker()._process(require_series_download(download_id))

    row = require_series_download(download_id)
    assert row["status"] == "QUEUED"
    assert "今晚 21:00 自动继续" in str(row["progress_step"])


def test_download_window_pause_requeues_even_before_clock_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipforge.pipeline.series_download import DownloadWindowPaused

    download_id = enqueue_series_download(1, "first-show", 1, 1)

    def pause(*args: object, **kwargs: object) -> EpisodeDownloadResult:
        raise DownloadWindowPaused("下载时段结束")

    monkeypatch.setattr("clipforge.series_worker.download_series_episode", pause)
    monkeypatch.setattr(
        "clipforge.series_worker.series_download_window_open", lambda *args, **kwargs: True
    )
    SeriesDownloadWorker()._process(require_series_download(download_id))

    row = require_series_download(download_id)
    assert row["status"] == "QUEUED"
    assert "今晚 21:00 自动继续" in str(row["progress_step"])


def test_series_download_deadline_is_next_morning() -> None:
    from datetime import datetime

    from clipforge.series_worker import series_download_window_deadline

    evening = datetime.fromisoformat("2026-01-01T22:00:00+08:00")
    overnight = datetime.fromisoformat("2026-01-02T08:30:00+08:00")

    evening_deadline = datetime.fromtimestamp(
        series_download_window_deadline("21:00", "09:00", evening) or 0, tz=evening.tzinfo
    )
    overnight_deadline = datetime.fromtimestamp(
        series_download_window_deadline("21:00", "09:00", overnight) or 0, tz=overnight.tzinfo
    )
    assert evening_deadline.isoformat().startswith("2026-01-02T09:00:00")
    assert overnight_deadline.isoformat().startswith("2026-01-02T09:00:00")
    assert (
        series_download_window_deadline(
            "21:00", "09:00", datetime.fromisoformat("2026-01-01T12:00:00+08:00")
        )
        is None
    )


def test_scheduler_reprioritizes_existing_longform_jobs(tmp_path) -> None:
    from clipforge.db import prioritize_series_download_batch
    from clipforge.scheduler import ClipForgeScheduler
    from clipforge.series_import import import_series_download_job

    first_video = tmp_path / "first.mp4"
    second_video = tmp_path / "second.mp4"
    first_video.write_bytes(b"video")
    second_video.write_bytes(b"video")
    first_id = enqueue_series_download(1, "first-show", 1, 1, series_title="First")
    second_id = enqueue_series_download(2, "second-show", 1, 1, series_title="Second")
    for download_id, video in ((first_id, first_video), (second_id, second_video)):
        item = require_series_download(download_id)
        item["file_path"] = str(video)
        if download_id == first_id:
            first_job = import_series_download_job(item)
        else:
            second_job = import_series_download_job(item)

    scheduler = ClipForgeScheduler()
    scheduler.submit(str(first_job))
    scheduler.submit(str(second_job))
    prioritize_series_download_batch(2, "second-show", "tv")
    scheduler.reprioritize_jobs({str(second_job)}, 1)

    assert scheduler._queue.get()[2] == second_job
    assert scheduler._queue.get()[2] == first_job


def test_same_show_with_different_slugs_is_one_download_batch() -> None:
    from clipforge.db import list_series_download_batch, prioritize_series_download_batch

    manual_id = enqueue_series_download(99, "manual-slug", 3, 1)
    formal_id = enqueue_series_download(99, "formal-slug", 3, 2)

    batch = list_series_download_batch(99, "formal-slug", media_type="tv")

    assert {str(row["id"]) for row in batch} == {manual_id, formal_id}
    assert prioritize_series_download_batch(99, "formal-slug", "tv") == 2
