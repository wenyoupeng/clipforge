from datetime import UTC, datetime

from clipforge.db import (
    create_job,
    ensure_publish_records,
    get_job,
    get_publish_record_for_platform,
    list_publish_records,
    mark_publish_record_manual,
    update_job_status,
    update_publish_record,
)
from clipforge.episodes import chinese_episode_label
from clipforge.publish.series_schedule import (
    complete_longform_series,
    schedule_completed_series_publish,
)


def make_episode(episode: int, status: str = "RENDERED") -> str:
    label = chinese_episode_label(1, episode)
    job_id = create_job(
        "upload",
        f"data/series/demo/S01/demo.s01e{episode:02d}.mp4",
        f"Demo Series {label}",
        pipeline_type="longform",
    )
    update_job_status(job_id, status)
    return job_id


def configure_series_schedule(isolated_settings, episodes: int = 2) -> None:
    isolated_settings.series_hourly_publish_episode_count = episodes
    isolated_settings.series_hourly_publish_platforms = "douyin,kuaishou"
    isolated_settings.series_hourly_publish_platform_gap_minutes = 10


def test_series_schedule_waits_until_every_episode_is_rendered(isolated_settings) -> None:
    configure_series_schedule(isolated_settings, episodes=2)
    make_episode(1)
    make_episode(2, status="RENDERING")

    assert schedule_completed_series_publish() == []
    assert list_publish_records() == []


def test_series_grouping_uses_download_identity_not_display_title(isolated_settings) -> None:
    for slug, episode in (("show-us", 1), ("show-uk", 2)):
        job_id = create_job(
            "upload",
            f"/mnt/series/downloads/{slug}/S01/{slug}.s01e{episode:02d}.mp4",
            "Same Display Title",
            pipeline_type="longform",
        )
        update_job_status(job_id, "RENDERED")

    assert complete_longform_series(2) == []


def test_series_schedule_does_not_convert_manual_draft(isolated_settings) -> None:
    configure_series_schedule(isolated_settings, episodes=2)
    first = make_episode(1)
    make_episode(2)
    ensure_publish_records(first, ["douyin"], "draft")
    record = get_publish_record_for_platform(first, "douyin")
    assert record is not None
    mark_publish_record_manual(int(record["id"]))

    schedule_completed_series_publish(datetime(2025, 1, 1, 22, 37, tzinfo=UTC))

    updated = get_publish_record_for_platform(first, "douyin")
    assert updated is not None
    assert updated["mode"] == "draft"
    assert updated["request_source"] == "manual"
    assert updated["scheduled_after"] is None


def test_series_schedule_staggers_platforms_and_skips_successes(isolated_settings) -> None:
    configure_series_schedule(isolated_settings, episodes=2)
    first = make_episode(1)
    second = make_episode(2)
    ensure_publish_records(first, ["douyin"], "direct")
    douyin_first = get_publish_record_for_platform(first, "douyin")
    assert douyin_first is not None
    update_publish_record(int(douyin_first["id"]), status="PUBLISHED")

    now = datetime(2025, 1, 1, 22, 37, tzinfo=UTC)
    scheduled = schedule_completed_series_publish(now)

    assert len(scheduled) == 3
    first_ks = get_publish_record_for_platform(first, "kuaishou")
    second_douyin = get_publish_record_for_platform(second, "douyin")
    second_ks = get_publish_record_for_platform(second, "kuaishou")
    assert first_ks is not None and second_douyin is not None and second_ks is not None
    assert str(second_douyin["scheduled_after"]).startswith("2025-01-01T23:00:00")
    assert str(first_ks["scheduled_after"]).startswith("2025-01-01T23:10:00")
    assert str(second_ks["scheduled_after"]).startswith("2025-01-02T00:10:00")
    assert get_job(first)["status"] == "PUBLISHING"
    assert get_job(second)["status"] == "PUBLISHING"

    assert schedule_completed_series_publish(now) == []
    assert (
        get_publish_record_for_platform(second, "douyin")["scheduled_after"]
        == second_douyin["scheduled_after"]
    )
