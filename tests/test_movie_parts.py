from pathlib import Path

from clipforge.db import enqueue_series_download, list_jobs, require_series_download
from clipforge.movie_parts import movie_part_label, movie_part_source_value, rebased_srt
from clipforge.series_import import import_series_download_jobs


def test_rebased_srt_clips_and_shifts_cues() -> None:
    content = (
        "1\n00:00:01,000 --> 00:00:02,500\nbefore\n\n"
        "2\n00:00:02,800 --> 00:00:04,000\nedge\n\n"
        "3\n00:00:04,500 --> 00:00:05,500\nmiddle\n"
    )

    result = rebased_srt(content, 3.0, 6.0)

    assert "before" not in result
    assert "00:00:00,000 --> 00:00:01,000\nedge" in result
    assert "00:00:01,500 --> 00:00:02,500\nmiddle" in result


def test_movie_import_creates_three_part_jobs(tmp_path: Path) -> None:
    video = tmp_path / "obsession.movie.mp4"
    video.write_bytes(b"video")
    download_id = enqueue_series_download(
        1339713,
        "obsession",
        0,
        1,
        series_title="痴迷 Obsession",
        media_type="movie",
    )
    item = require_series_download(download_id)
    item["file_path"] = str(video)

    job_ids = import_series_download_jobs(item)

    assert len(job_ids) == 3
    jobs = sorted(
        (job for job in list_jobs(limit=20) if job["id"] in set(job_ids)),
        key=lambda job: str(job["source_value"]),
    )
    assert [job["title"] for job in jobs] == [
        "痴迷 Obsession 电影解说 上",
        "痴迷 Obsession 电影解说 中",
        "痴迷 Obsession 电影解说 下",
    ]
    assert [job["source_value"] for job in jobs] == [
        movie_part_source_value(str(video), part) for part in (1, 2, 3)
    ]
    assert import_series_download_jobs(item) == job_ids


def test_legacy_whole_movie_job_blocks_duplicate_part_import(tmp_path: Path) -> None:
    from clipforge.db import create_job

    video = tmp_path / "clayface.movie.mp4"
    video.write_bytes(b"video")
    download_id = enqueue_series_download(
        1400940,
        "clayface",
        0,
        1,
        series_title="泥面人",
        media_type="movie",
    )
    item = require_series_download(download_id)
    item["file_path"] = str(video)
    legacy_job_id = create_job("upload", str(video), "泥面人 电影解说", pipeline_type="longform")

    assert import_series_download_jobs(item) == [legacy_job_id]
    assert import_series_download_jobs(item, reuse_existing=False) == []
    assert len([job for job in list_jobs(limit=20) if job["source_value"] == str(video)]) == 1

    part_job_ids = [
        create_job(
            "upload",
            movie_part_source_value(str(video), part),
            f"泥面人 电影解说 {movie_part_label(part)}",
            pipeline_type="longform",
        )
        for part in (1, 2, 3)
    ]
    assert import_series_download_jobs(item) == part_job_ids
    assert import_series_download_jobs(item, reuse_existing=False) == []


def test_movie_parts_are_recognized_as_a_three_episode_series(tmp_path: Path) -> None:
    from clipforge.db import create_job, update_job_status
    from clipforge.publish.series_schedule import complete_longform_series, parse_longform_episode

    video = tmp_path / "series" / "obsession" / "movie" / "obsession.movie.mp4"
    job_ids = [
        create_job(
            "upload",
            movie_part_source_value(str(video), part),
            f"痴迷 Obsession 电影解说 {label}",
            pipeline_type="longform",
        )
        for part, label in ((1, "上"), (2, "中"), (3, "下"))
    ]
    for job_id in job_ids:
        update_job_status(job_id, "RENDERED")

    groups = complete_longform_series(expected_episodes=8)

    assert len(groups) == 1
    assert [str(job["id"]) for job in groups[0]] == job_ids
    assert parse_longform_episode(groups[0][0]) == ("obsession", 0, 1)


def test_movie_part_cover_context_uses_original_download_and_part_label(tmp_path: Path) -> None:
    from clipforge.config import get_settings
    from clipforge.db import create_job, update_series_download
    from clipforge.pipeline.longform_render import _series_cover_context

    video = tmp_path / "series" / "obsession" / "movie" / "obsession.movie.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")
    download_id = enqueue_series_download(
        1339713,
        "obsession",
        0,
        1,
        series_title="痴迷 Obsession",
        media_type="movie",
    )
    update_series_download(download_id, status="COMPLETED", file_path=str(video))
    job_id = create_job(
        "upload",
        movie_part_source_value(str(video), 3),
        "痴迷 Obsession 电影解说 下",
        pipeline_type="longform",
    )

    _poster, label = _series_cover_context(job_id, get_settings())

    assert label == "电影解说·下"


def test_movie_part_publish_and_cover_labels_are_explicit() -> None:
    from clipforge.episodes import strip_episode_suffix
    from clipforge.publish.longform import _series_and_episode

    assert _series_and_episode("痴迷 Obsession 电影解说 中") == (
        "痴迷 Obsession",
        "电影解说·中",
    )
    assert strip_episode_suffix("痴迷 Obsession 电影解说 下") == "痴迷 Obsession"
