from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from clipforge.db import (
    create_job,
    create_watch_source,
    get_job,
    get_watch_source,
    list_candidates,
    list_watch_sources,
)
from clipforge.pipeline.discover import (
    normalize_url,
    parse_feed,
    passes_deterministic_filters,
    process_source,
)
from clipforge.schemas import DiscoveredItem

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>海外新品桌面收纳</title><link>https://example.com/a?utm_source=x</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
  <item><title>第二个产品</title><link>https://example.com/b</link><pubDate>Tue, 02 Jan 2024 00:00:00 GMT</pubDate></item>
</channel></rss>
"""


def item(
    url: str, duration: float | None = 90, title: str = "portable organizer review"
) -> DiscoveredItem:
    return DiscoveredItem(
        source_url=url,
        title=title,
        description="desk organization product demo",
        duration_sec=duration,
        published_at="2024-01-01T00:00:00+00:00",
    )


def test_normalize_url_strips_tracking_params() -> None:
    assert (
        normalize_url("https://example.com/watch?id=1&utm_source=x&fbclid=y#frag")
        == "https://example.com/watch?id=1"
    )


def test_parse_generic_rss_feed() -> None:
    items = parse_feed(FEED)
    assert len(items) == 2
    assert items[0].title == "海外新品桌面收纳"
    assert items[0].source_url == "https://example.com/a"
    assert items[0].published_at is not None


def test_deterministic_filters_duration_and_blacklist() -> None:
    assert passes_deterministic_filters(item("https://example.com/a", duration=30)) is True
    assert passes_deterministic_filters(item("https://example.com/a", duration=900)) is True
    assert passes_deterministic_filters(item("https://example.com/a", duration=29)) is False
    assert passes_deterministic_filters(item("https://example.com/a", duration=901)) is False
    assert (
        passes_deterministic_filters(item("https://example.com/a", title="livestream recap"))
        is False
    )
    assert (
        passes_deterministic_filters(item("https://example.com/a", title="GTA 6 gameplay")) is False
    )
    assert (
        passes_deterministic_filters(
            item("https://example.com/a", title="[COURSES2DAY.ORG] Mastering Ads")
        )
        is False
    )
    assert (
        passes_deterministic_filters(item("https://example.com/a", title="Full Drama English"))
        is False
    )
    gameplay_demo = item("https://example.com/a", title="handheld gaming accessory review")
    gameplay_demo.description = "Includes gameplay footage demonstrating latency and controls."
    assert passes_deterministic_filters(gameplay_demo) is True
    podcast = item("https://example.com/a", title="weekly tech talk")
    podcast.description = "A podcast episode about the industry."
    assert passes_deterministic_filters(podcast) is False
    trailer = item("https://example.com/a", title="new season preview")
    trailer.description = "Watch the official trailer now."
    assert passes_deterministic_filters(trailer) is False


def test_livestream_source_credit_does_not_filter_edited_court_clips() -> None:
    court_clip = item("https://example.com/court", title="Judge Perkins caught him lying")
    court_clip.description = (
        "Edited courtroom hearing with timestamped key moments. " * 5
        + "Footage: 36th District Court official live stream."
    )
    live_archive = item("https://example.com/live", title="LIVE: Bond hearing")
    live_archive.description = "Full live stream replay of the complete hearing."

    assert passes_deterministic_filters(court_clip) is True
    assert passes_deterministic_filters(live_archive) is False


def test_uppercase_live_broadcast_label_is_replay_noise() -> None:
    replay = item("https://example.com/live-hearing", title="LIVE Court Hearing: Bond Review")

    assert passes_deterministic_filters(replay) is False


def test_live_as_subject_word_in_title_is_not_replay_noise() -> None:
    edited_clip = item(
        "https://example.com/live-ammunition",
        title="Live ammunition found during traffic stop",
    )

    assert passes_deterministic_filters(edited_clip) is True


def test_description_cutoff_does_not_turn_lives_into_live_noise() -> None:
    edge_case = item("https://example.com/edge", title="Judge reviews livescan evidence")
    edge_case.description = "x" * 496 + "livescan evidence appears later in the hearing."
    assert edge_case.description[:500].endswith("live")

    assert passes_deterministic_filters(edge_case) is True


def test_blacklist_terms_are_still_found_late_in_long_descriptions() -> None:
    long_description = item("https://example.com/long", title="Court hearing recap")
    long_description.description = "ordinary context. " * 60 + "This is the official trailer."

    assert passes_deterministic_filters(long_description) is False


def test_duration_filter_uses_configured_maximum(isolated_settings) -> None:
    isolated_settings.max_video_seconds = 1500

    assert passes_deterministic_filters(item("https://example.com/a", duration=1200)) is True
    assert passes_deterministic_filters(item("https://example.com/a", duration=1501)) is False


def test_process_source_dedupes_scores_and_enqueues_with_daily_cap(
    monkeypatch, isolated_settings
) -> None:
    isolated_settings.discover_auto_enqueue = True
    isolated_settings.daily_auto_job_limit = 2
    isolated_settings.discover_min_score = 7
    source_id = create_watch_source("测试源", "youtube_rss", "https://example.com/feed", "收纳")
    source = next(source for source in list_watch_sources() if source["id"] == source_id)
    fetched = [
        item("https://example.com/a?utm_source=x"),
        item("https://example.com/a#frag", title="duplicate"),
        item("https://example.com/short", duration=10),
        item("https://example.com/c"),
    ]
    monkeypatch.setattr("clipforge.pipeline.discover.fetch_source_items", lambda _source: fetched)
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(9, "高分") for _item in items],
    )

    stats = process_source(source)

    assert stats == {"fetched": 4, "new": 2, "filtered": 0, "queued": 2}
    candidates = list_candidates()
    assert len(candidates) == 2
    assert len([candidate for candidate in candidates if candidate["status"] == "QUEUED"]) == 2
    assert all(candidate["ai_score"] == 9 for candidate in candidates)
    assert all(get_job(str(candidate["job_id"])) is not None for candidate in candidates)


def test_low_score_candidate_is_filtered(monkeypatch, isolated_settings) -> None:
    isolated_settings.discover_auto_enqueue = True
    isolated_settings.discover_min_score = 7
    source_id = create_watch_source("测试源", "youtube_rss", "https://example.com/feed", "")
    source = next(source for source in list_watch_sources() if source["id"] == source_id)
    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [item("https://example.com/low")],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(4, "视觉演示弱") for _item in items],
    )

    stats = process_source(source)

    assert stats["filtered"] == 1
    candidate = list_candidates()[0]
    assert candidate["status"] == "FILTERED"
    assert candidate["ai_score"] == 4
    assert candidate["job_id"] is None


def test_manual_enqueue_creates_existing_pipeline_job(monkeypatch) -> None:
    source_id = create_watch_source("测试源", "youtube_rss", "https://example.com/feed", "")
    source = next(source for source in list_watch_sources() if source["id"] == source_id)
    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [item("https://example.com/manual")],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(9, "高分") for _item in items],
    )
    process_source(source)
    candidate = list_candidates()[0]

    from clipforge.pipeline.discover import enqueue_candidate

    job_id = enqueue_candidate(int(candidate["id"]))
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "QUEUED"
    assert job["source_type"] == "url"
    with pytest.raises(ValueError, match="已忽略"):
        from clipforge.db import update_candidate

        update_candidate(int(candidate["id"]), status="IGNORED")
        enqueue_candidate(int(candidate["id"]))


def test_created_job_remains_compatible_with_manual_pipeline() -> None:
    job_id = create_job("url", "https://example.com/manual", "手工")
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "QUEUED"


def test_dailymotion_api_items_are_parsed(monkeypatch, isolated_settings) -> None:
    isolated_settings.ingest_proxy = "http://squid:3128"
    calls: list[dict[str, object]] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "list": [
                    {
                        "id": "xc83czu",
                        "title": "Powerhino Rechargeable Outdoor Gas Water Heater",
                        "description": "Portable heater<br />for camping",
                        "url": "https://www.dailymotion.com/video/xc83czu",
                        "duration": 39,
                        "thumbnail_url": "https://img.example.com/thumb.jpg",
                        "created_time": 1798153440,
                    }
                ]
            }

    def fake_get(url: str, **kwargs: object) -> Response:
        calls.append({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr("clipforge.pipeline.discover.httpx.get", fake_get)
    from clipforge.pipeline.discover import fetch_dailymotion_api

    items = fetch_dailymotion_api("https://api.dailymotion.com/videos?search=gadget")

    assert len(items) == 1
    assert items[0].source_url == "https://www.dailymotion.com/video/xc83czu"
    assert items[0].duration_sec == 39
    assert items[0].description == "Portable heater\nfor camping"
    assert items[0].published_at is not None
    assert calls[0]["proxy"] == "http://squid:3128"
    assert calls[0]["trust_env"] is False


def test_dailymotion_api_paginates_recent_results_to_watermark(
    monkeypatch, isolated_settings
) -> None:
    isolated_settings.ingest_proxy = None
    pages = {
        1: {
            "has_more": True,
            "list": [
                {"id": "new1", "title": "New 1", "created_time": 2000},
                {"id": "new2", "title": "New 2", "created_time": 1600},
            ],
        },
        2: {
            "has_more": True,
            "list": [
                {"id": "overlap", "title": "Overlap", "created_time": 1500},
                {"id": "old", "title": "Old", "created_time": 800},
            ],
        },
    }
    requested_pages: list[int] = []

    class Response:
        def __init__(self, payload: dict[str, object]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return self.payload

    def fake_get(url: str, **kwargs: object) -> Response:
        page = int(parse_qs(urlsplit(url).query)["page"][0])
        requested_pages.append(page)
        return Response(pages[page])

    monkeypatch.setattr("clipforge.pipeline.discover.httpx.get", fake_get)
    from clipforge.pipeline.discover import fetch_dailymotion_api

    since = datetime.fromtimestamp(1500, UTC).isoformat()
    items = fetch_dailymotion_api(
        "https://api.dailymotion.com/videos?search=gadget&sort=recent&limit=15", since=since
    )

    assert requested_pages == [1, 2]
    assert [item.source_url.rsplit("/", 1)[-1] for item in items] == [
        "new1",
        "new2",
        "overlap",
        "old",
    ]


def test_dailymotion_api_respects_configured_initial_page(monkeypatch, isolated_settings) -> None:
    isolated_settings.ingest_proxy = None
    requested_pages: list[int] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "has_more": True,
                "list": [{"id": "page2item", "title": "Page 2 item", "created_time": 2000}],
            }

    def fake_get(url: str, **kwargs: object) -> Response:
        requested_pages.append(int(parse_qs(urlsplit(url).query)["page"][0]))
        return Response()

    monkeypatch.setattr("clipforge.pipeline.discover.httpx.get", fake_get)
    from clipforge.pipeline.discover import fetch_dailymotion_api

    items = fetch_dailymotion_api("https://api.dailymotion.com/videos?search=gadget&page=2")

    assert requested_pages == [2]
    assert len(items) == 1


def test_ytdlp_playlist_flat_json_is_parsed(monkeypatch, isolated_settings) -> None:
    isolated_settings.ingest_proxy = "http://squid:3128"

    class Result:
        stdout = (
            '{"id":"abc","webpage_url":"https://youtu.be/abc?utm_source=x","title":"List item",'
            '"duration":120,"thumbnail":"https://img/1.jpg","upload_date":"20240102"}\n'
        )

    commands: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int = 600) -> Result:
        commands.append(command)
        return Result()

    monkeypatch.setattr("clipforge.pipeline.discover.run_command", fake_run)
    from clipforge.pipeline.discover import fetch_ytdlp_playlist

    items = fetch_ytdlp_playlist("https://youtube.com/playlist?list=PLTEST")
    assert len(items) == 1
    assert items[0].source_url == "https://www.youtube.com/watch?v=abc"
    assert items[0].duration_sec == 120
    assert items[0].title == "List item"
    assert "--flat-playlist" in commands[0]
    assert "--playlist-end" in commands[0]
    assert "15" in commands[0]
    assert commands[0][commands[0].index("--proxy") + 1] == "http://squid:3128"


def test_non_http_candidate_urls_are_rejected() -> None:
    assert passes_deterministic_filters(item("file:///etc/passwd")) is False
    assert passes_deterministic_filters(item("ftp://example.com/video.mp4")) is False
    assert (
        passes_deterministic_filters(item("https://example.com/a", title="fast delivery review"))
        is True
    )


def test_youtube_url_variants_normalize_to_watch_url() -> None:
    expected = "https://www.youtube.com/watch?v=abc123"
    assert normalize_url("https://youtu.be/abc123?si=xyz") == expected
    assert normalize_url("https://www.youtube.com/watch?v=abc123&utm_source=x") == expected
    assert normalize_url("https://www.youtube.com/shorts/abc123?feature=share") == expected


def test_auto_enqueue_prioritizes_higher_scores_within_daily_cap(
    monkeypatch, isolated_settings
) -> None:
    isolated_settings.discover_auto_enqueue = True
    isolated_settings.daily_auto_job_limit = 1
    source_id = create_watch_source("测试源", "youtube_rss", "https://example.com/feed", "")
    source = next(source for source in list_watch_sources() if source["id"] == source_id)
    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [item("https://example.com/good"), item("https://example.com/best")],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(8, "较好"), (10, "最好")],
    )

    stats = process_source(source)

    assert stats["queued"] == 1
    best = next(c for c in list_candidates() if "best" in c["source_url"])
    good = next(c for c in list_candidates() if "good" in c["source_url"])
    assert best["status"] == "QUEUED"
    assert good["status"] == "NEW"


def test_unscored_existing_candidate_is_scored_on_next_fetch(monkeypatch) -> None:
    from clipforge.db import upsert_candidate

    source_id = create_watch_source("测试源", "rss", "https://example.com/feed", "")
    upsert_candidate(
        source_id=source_id,
        source_url="https://example.com/retry",
        title="retry",
        description="",
        thumbnail_url="",
        duration_sec=90,
        published_at="",
    )
    source = next(source for source in list_watch_sources() if source["id"] == source_id)
    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [item("https://example.com/retry")],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates", lambda items: [(9, "补评分")]
    )

    stats = process_source(source)

    assert stats["new"] == 0
    candidate = list_candidates()[0]
    assert candidate["ai_score"] == 9
    assert candidate["ai_reason"] == "补评分"


def test_ytdlp_playlist_url_is_separated_from_options(monkeypatch) -> None:
    class Result:
        stdout = ""

    monkeypatch.setattr(
        "clipforge.pipeline.discover.run_command", lambda *_args, **_kwargs: Result()
    )
    from clipforge.pipeline.discover import fetch_ytdlp_playlist

    assert fetch_ytdlp_playlist("--help") == []


def test_fetch_ytdlp_command_uses_option_separator(monkeypatch) -> None:
    commands: list[list[str]] = []

    class Result:
        stdout = ""

    def fake_run(command: list[str], *, timeout: int = 600) -> Result:
        commands.append(command)
        return Result()

    monkeypatch.setattr("clipforge.pipeline.discover.run_command", fake_run)
    from clipforge.pipeline.discover import fetch_ytdlp_playlist

    fetch_ytdlp_playlist("--help")
    assert commands[0][-2:] == ["--", "--help"]


def test_failed_source_fetch_does_not_advance_watermark(monkeypatch) -> None:
    source_id = create_watch_source(
        "DM", "dailymotion_api", "https://api.dailymotion.com/videos?sort=recent"
    )

    def fail_fetch(source: dict[str, object]) -> list[DiscoveredItem]:
        raise RuntimeError("network down")

    monkeypatch.setattr("clipforge.pipeline.discover.fetch_source_items", fail_fetch)
    source = get_watch_source(source_id)
    assert source is not None
    with pytest.raises(RuntimeError, match="network down"):
        process_source(source)

    updated = get_watch_source(source_id)
    assert updated is not None
    assert updated["last_fetched_at"] is None
    assert updated["last_error"] == "network down"


def test_watch_sources_migration_preserves_rows_and_accepts_dailymotion(tmp_path) -> None:
    from clipforge.db import connect, migrate_watch_sources_table

    db_path = tmp_path / "legacy.db"
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE watch_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source_type TEXT NOT NULL CHECK(source_type IN ('youtube_rss', 'ytdlp_playlist', 'rss')),
                url TEXT NOT NULL,
                category_tag TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_fetched_at TEXT,
                last_error TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO watch_sources (name, source_type, url, category_tag, enabled, created_at)
            VALUES ('旧源', 'youtube_rss', 'https://example.com/feed', '科技', 1, 'now')
            """
        )
        conn.execute(
            """
            INSERT INTO watch_sources (name, source_type, url, category_tag, enabled, created_at)
            VALUES ('已删源', 'rss', 'https://example.com/deleted', '科技', 1, 'now')
            """
        )
        conn.execute("DELETE FROM watch_sources WHERE name = '已删源'")

    with connect(db_path) as conn:
        migrate_watch_sources_table(conn)
        conn.execute(
            """
            INSERT INTO watch_sources (name, source_type, url, category_tag, enabled, created_at)
            VALUES ('新源', 'dailymotion_api', 'https://api.dailymotion.com/videos', '科技', 1, 'now')
            """
        )
        rows = conn.execute(
            "SELECT id, name, source_type FROM watch_sources ORDER BY id"
        ).fetchall()

    assert [(row["id"], row["name"], row["source_type"]) for row in rows] == [
        (1, "旧源", "youtube_rss"),
        (3, "新源", "dailymotion_api"),
    ]


def test_recommended_sources_import_is_idempotent() -> None:
    from clipforge.pipeline.discover import RECOMMENDED_SOURCES, import_recommended_sources

    assert import_recommended_sources() == len(RECOMMENDED_SOURCES)
    assert import_recommended_sources() == 0
    sources = list_watch_sources()
    assert len(sources) == len(RECOMMENDED_SOURCES)
    assert {source["source_type"] for source in sources} == {"dailymotion_api"}
    assert {source["name"] for source in sources} >= {
        "Courtroom Reality 庭审现场",
        "CourtCaseUSA 法庭冲突",
        "Policecam Justice 执法纪实",
    }
    assert all("owners=" in str(source["url"]) for source in sources)


def test_source_connectivity_records_success_without_enqueue(monkeypatch) -> None:
    source_id = create_watch_source("测试源", "youtube_rss", "https://example.com/feed", "")
    source = list_watch_sources()[0]
    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [item("https://example.com/connectivity")],
    )
    from clipforge.pipeline.discover import test_source_connectivity

    ok, message = test_source_connectivity(source)

    assert ok is True
    assert "1 条" in message
    updated = next(row for row in list_watch_sources() if int(row["id"]) == source_id)
    assert updated["last_error"] is None
    assert list_candidates() == []
