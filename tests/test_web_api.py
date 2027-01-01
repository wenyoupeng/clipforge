import threading

import pytest
from fastapi.testclient import TestClient

from clipforge.db import create_job, get_job, update_job_status
from clipforge.web.app import create_app


def test_index_and_job_submission_api() -> None:
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "贴链接入库" in response.text
        assert "上传 MP4" in response.text

        created = client.post(
            "/jobs/url",
            data={"video_url": "https://example.com/product.mp4", "title": "网页测试"},
            follow_redirects=False,
        )
        assert created.status_code == 303

        jobs = client.get("/api/jobs")
        assert jobs.status_code == 200
        payload = jobs.json()
        assert payload[0]["title"] == "网页测试"
        assert payload[0]["status"] == "QUEUED"


def test_ab_test_page_creation_and_chinese_statuses() -> None:
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get("/ab")
        assert response.status_code == 200
        assert "新建一组 A/B 样片" in response.text

        created = client.post(
            "/ab/tests",
            data={
                "test_name": "第一轮方向测试",
                "direction_a": "drama",
                "title_a": "剧情样片",
                "source_url_a": "https://example.com/drama",
                "direction_b": "satisfying",
                "title_b": "解压样片",
                "source_url_b": "https://example.com/satisfying",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303

        page = client.get("/ab")
        assert "剧情样片" in page.text
        assert "解压样片" in page.text
        assert "排队等待" in page.text
        assert ">QUEUED<" not in page.text

        jobs = client.get("/api/jobs").json()
        from clipforge.config import get_settings

        first_job_dir = get_settings().jobs_dir / jobs[0]["id"] / "output"
        first_job_dir.mkdir(parents=True, exist_ok=True)
        (first_job_dir / "video_9x16.mp4").write_bytes(b"video")
        (first_job_dir / "cover_3x4.jpg").write_bytes(b"cover")
        rendered_page = client.get("/ab")
        assert f"/files/jobs/{jobs[0]['id']}/output/video_9x16.mp4" in rendered_page.text
        assert f"/files/jobs/{jobs[0]['id']}/output/cover_3x4.jpg" in rendered_page.text

        winner = client.post(
            "/ab/tests/invalid/winner", data={"variant": "A"}, follow_redirects=False
        )
        assert winner.status_code == 404
        assert {job["content_direction"] for job in jobs} == {"drama", "satisfying"}


def test_ab_page_prefers_ingested_source_title_for_blank_variant() -> None:
    from clipforge.db import create_content_test, update_placeholder_job_title

    _test_id, job_ids = create_content_test(
        "标题回填",
        [
            {"direction": "drama", "title": "", "source_url": "https://example.com/drama"},
            {
                "direction": "satisfying",
                "title": "",
                "source_url": "https://example.com/satisfying",
            },
        ],
    )
    update_placeholder_job_title(job_ids[0], "剧情源站标题")
    update_placeholder_job_title(job_ids[1], "解压源站标题")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        page = client.get("/ab")

    assert page.status_code == 200
    assert "剧情源站标题" in page.text
    assert "解压源站标题" in page.text
    assert "A 组测试素材" not in page.text
    assert "B 组测试素材" not in page.text


def test_expired_ab_sample_edit_preserves_existing_video() -> None:
    from clipforge.config import get_settings
    from clipforge.db import create_content_test
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    _test_id, job_ids = create_content_test(
        "过期素材保护",
        [
            {"direction": "drama", "title": "", "source_url": "https://example.com/drama"},
            {
                "direction": "satisfying",
                "title": "",
                "source_url": "https://example.com/satisfying",
            },
        ],
    )
    job_id = job_ids[0]
    update_job_status(job_id, "RENDERED")
    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"finished")
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        edited = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01", "S02"]},
            follow_redirects=False,
        )
        assert edited.status_code == 409
        rendered = client.post(f"/jobs/{job_id}/render", follow_redirects=False)
        assert rendered.status_code == 409

    assert (output_dir / "video_9x16.mp4").read_bytes() == b"finished"
    assert get_job(job_id)["status"] == "RENDERED"


def test_attention_queue_includes_jobs_older_than_recent_list_limit() -> None:
    old_job_id = create_job("url", "https://example.com/old", "旧的待审任务")
    update_job_status(old_job_id, "WAIT_REVIEW")
    for index in range(100):
        create_job("url", f"https://example.com/new-{index}", f"新任务{index}")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "旧的待审任务" in response.text
        assert "去审片" in response.text


def test_attention_queue_keeps_new_review_visible_behind_old_failures() -> None:
    for index in range(5):
        failed_id = create_job("url", f"https://example.com/failed-{index}", f"旧失败{index}")
        update_job_status(failed_id, "FAILED")
    review_id = create_job("url", "https://example.com/review", "新的待审任务")
    update_job_status(review_id, "WAIT_REVIEW")
    for index in range(100):
        create_job("url", f"https://example.com/queued-{index}", f"排队任务{index}")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "旧失败4" in response.text
        assert "新的待审任务" in response.text


def test_cross_site_write_requests_are_rejected() -> None:
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        foreign_origin = client.post(
            "/jobs/url",
            data={"video_url": "https://example.com/product.mp4", "title": "跨站"},
            headers={"origin": "https://evil.example"},
            follow_redirects=False,
        )
        assert foreign_origin.status_code == 403

        cross_site_fetch = client.post(
            "/jobs/url",
            data={"video_url": "https://example.com/product.mp4", "title": "跨站"},
            headers={"sec-fetch-site": "cross-site"},
            follow_redirects=False,
        )
        assert cross_site_fetch.status_code == 403
        assert client.get("/api/jobs").json() == []

        same_origin = client.post(
            "/jobs/url",
            data={"video_url": "https://example.com/product.mp4", "title": "同源"},
            headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
            follow_redirects=False,
        )
        assert same_origin.status_code == 303

        rewritten_host = client.post(
            "/jobs/url",
            data={"video_url": "https://example.com/product.mp4", "title": "反代同源"},
            headers={
                "host": "127.0.0.1:18081",
                "origin": "http://testserver",
                "sec-fetch-site": "same-origin",
            },
            follow_redirects=False,
        )
        assert rewritten_host.status_code == 303


def test_review_page_handles_incomplete_job() -> None:
    create_job("url", "https://example.com/a", "未完成")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        jobs = client.get("/api/jobs").json()
        response = client.get(f"/jobs/{jobs[0]['id']}")
        assert response.status_code == 200
        assert "分镜尚未生成" in response.text


def test_review_page_renders_storyboard_and_shots() -> None:
    job_id = create_job("upload", "dummy.mp4", "完整审片")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        assert "一键换镜" in response.text
        assert "单句重配" in response.text
        assert "倍速 1.0" in response.text
        assert response.text.count('name="shot_ids"') == 2
        assert 'type="checkbox" name="shot_ids"' not in response.text


def test_review_page_preserves_duplicate_shot_selection() -> None:
    job_id = create_job("upload", "dummy.mp4", "重复镜头审片")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard(shot_ids=["S01", "S01"]))

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        assert response.text.count('value="S01" selected') == 2


def test_update_line_shots_endpoint() -> None:
    job_id = create_job("upload", "dummy.mp4", "换镜测试")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard, load_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())
    output_dir = job_dir / "output"
    output_dir.mkdir()
    (output_dir / "video_9x16.mp4").write_bytes(b"stale")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01", "S02"]},
            follow_redirects=False,
        )
        assert response.status_code == 303
    updated = load_storyboard(job_dir / "storyboard.json")
    assert updated.lines[0].shot_ids == ["S01", "S02"]
    assert not output_dir.exists()
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "WAIT_REVIEW"


def test_unchanged_shot_selection_preserves_export() -> None:
    job_id = create_job("upload", "dummy.mp4", "未改镜头")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard(shot_ids=["S01"]))
    output_dir = job_dir / "output"
    output_dir.mkdir()
    (output_dir / "video_9x16.mp4").write_bytes(b"finished")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01"]},
            follow_redirects=False,
        )
        assert response.status_code == 303
    assert (output_dir / "video_9x16.mp4").read_bytes() == b"finished"
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "RENDERED"


def test_empty_second_shot_slot_is_treated_as_unchanged() -> None:
    job_id = create_job("upload", "dummy.mp4", "空第二镜头")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard(shot_ids=["S01"]))
    output_dir = job_dir / "output"
    output_dir.mkdir()
    (output_dir / "video_9x16.mp4").write_bytes(b"finished")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01", ""]},
            follow_redirects=False,
        )
        assert response.status_code == 303
    assert (output_dir / "video_9x16.mp4").read_bytes() == b"finished"
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "RENDERED"


def test_update_line_shots_rejects_text_card() -> None:
    job_id = create_job("upload", "dummy.mp4", "字卡换镜")
    update_job_status(job_id, "WAIT_REVIEW")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    shots = make_shots()
    shots[1] = shots[1].model_copy(update={"is_text_card": True})
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", shots)
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S02"]},
            follow_redirects=False,
        )
        assert response.status_code == 400


def test_render_rejected_for_non_render_failure() -> None:
    job_id = create_job("upload", "dummy.mp4", "提前渲染")
    update_job_status(job_id, "FAILED", failed_step="INGESTED", error_message="bad input")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(f"/jobs/{job_id}/render", follow_redirects=False)
        assert response.status_code == 409


def test_review_edit_rejected_before_wait_review() -> None:
    job_id = create_job("upload", "dummy.mp4", "提前编辑")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01"]},
            follow_redirects=False,
        )
        assert response.status_code == 409


def test_regenerate_line_tts_endpoint() -> None:
    job_id = create_job("upload", "dummy.mp4", "重配测试")
    update_job_status(job_id, "WAIT_REVIEW")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard, load_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/tts",
            data={"text": "这是一句重新生成的口播。"},
            follow_redirects=False,
        )
        assert response.status_code == 303
    updated = load_storyboard(job_dir / "storyboard.json")
    assert updated.lines[0].text == "这是一句重新生成的口播。"
    assert (job_dir / "audio" / "L01.mp3").exists()
    assert (updated.lines[0].audio_duration or 0) >= 1.2


def test_failed_tts_edit_preserves_existing_export(monkeypatch) -> None:
    job_id = create_job("upload", "dummy.mp4", "重配失败")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings

    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"finished")

    import clipforge.web.app as web_app

    def fail_regenerate(job_id: str, line_id: str, text: str) -> None:
        raise RuntimeError("provider rejected text")

    monkeypatch.setattr(web_app, "regenerate_single_line_tts", fail_regenerate)
    app = create_app(autostart_worker=False)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/tts",
            data={"text": "新的口播"},
            follow_redirects=False,
        )
        assert response.status_code == 500
    assert (output_dir / "video_9x16.mp4").read_bytes() == b"finished"
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "RENDERED"


def test_longform_rejects_short_voiceover_edit_and_hides_editor() -> None:
    from clipforge.config import get_settings

    job_id = create_job("upload", "episode.mp4", "长解说", pipeline_type="longform")
    update_job_status(job_id, "RENDERED")
    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True)
    (output_dir / "video_16x9.mp4").write_bytes(b"finished")

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/tts",
            data={"text": "新的口播"},
            follow_redirects=False,
        )
        assert response.status_code == 409
        page = client.get(f"/jobs/{job_id}")
        assert page.status_code == 200
        assert "单句重配" not in page.text
        assert "口播与节奏" not in page.text

    assert (output_dir / "video_16x9.mp4").read_bytes() == b"finished"


def test_overlapping_narration_edits_are_serialized(monkeypatch) -> None:
    job_id = create_job("upload", "dummy.mp4", "并发重配")
    update_job_status(job_id, "RENDERED")

    import clipforge.web.app as web_app

    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()

    def slow_regenerate(job_id: str, line_id: str, text: str) -> None:
        if text == "第一句":
            first_started.set()
            release_first.wait(timeout=30)
        else:
            second_started.set()

    monkeypatch.setattr(web_app, "regenerate_single_line_tts", slow_regenerate)
    app = create_app(autostart_worker=False)

    def post_text(text: str) -> None:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post(
                f"/jobs/{job_id}/lines/L01/tts",
                data={"text": text},
                follow_redirects=False,
            )
            assert response.status_code == 303

    first = threading.Thread(target=post_text, args=("第一句",))
    first.start()
    assert first_started.wait(timeout=2)
    second = threading.Thread(target=post_text, args=("第二句",))
    second.start()
    second.join(timeout=0.15)
    assert not second_started.is_set()

    release_first.set()
    first.join(timeout=3)
    second.join(timeout=3)
    assert not first.is_alive()
    assert not second.is_alive()
    assert second_started.is_set()


def test_oversized_upload_is_rejected_and_removed(monkeypatch) -> None:
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    from clipforge.config import get_settings, reset_settings_cache

    reset_settings_cache()
    app = create_app(autostart_worker=False)
    payload = b"0" * (1024 * 1024 + 1)
    with TestClient(app) as client:
        response = client.post(
            "/jobs/upload",
            files={"file": ("large.mp4", payload, "video/mp4")},
            follow_redirects=False,
        )
        assert response.status_code == 413
    assert not list((get_settings().data_dir / "uploads").glob("*.mp4"))


def test_files_route_serves_job_media_without_exposing_database() -> None:
    job_id = create_job("upload", "dummy.mp4", "媒体文件")
    from clipforge.config import get_settings

    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "thumb.jpg").write_bytes(b"jpg")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        assert client.get("/files/clipforge.db").status_code == 404
        assert client.get(f"/files/jobs/{job_id}/thumb.jpg").status_code == 200


def test_basic_auth_when_configured(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "auth-data"))
    monkeypatch.setenv("ASSETS_DIR", str(tmp_path / "auth-assets"))
    monkeypatch.setenv("WEB_AUTH_USER", "u")
    monkeypatch.setenv("WEB_AUTH_PASS", "p")
    from clipforge.config import reset_settings_cache

    reset_settings_cache()
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        assert client.get("/", auth=("u", "p")).status_code == 200
    reset_settings_cache()


def test_discover_page_crud_and_manual_candidate_actions(monkeypatch) -> None:
    from clipforge.schemas import DiscoveredItem

    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [
            DiscoveredItem(
                source_url="https://example.com/found",
                title="候选商品视频",
                duration_sec=90,
            )
        ],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(8, "功能直观") for _item in items],
    )
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        created = client.post(
            "/discover/sources",
            data={
                "name": "海外频道",
                "source_type": "youtube_rss",
                "url": "https://example.com/feed",
                "category_tag": "家居",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        page = client.get("/discover")
        assert page.status_code == 200
        assert "海外频道" in page.text

        assert client.post("/discover/run", follow_redirects=False).status_code == 303
        page = client.get("/discover")
        assert "候选商品视频" in page.text
        assert "功能直观" in page.text

        from clipforge.db import list_candidates, list_watch_sources

        source_id = int(list_watch_sources()[0]["id"])
        candidate_id = int(list_candidates()[0]["id"])
        toggled = client.post(f"/discover/sources/{source_id}/toggle", follow_redirects=False)
        assert toggled.status_code == 303
        assert list_watch_sources()[0]["enabled"] == 0
        enqueued = client.post(f"/candidates/{candidate_id}/enqueue", follow_redirects=False)
        assert enqueued.status_code == 303
        assert list_candidates()[0]["status"] == "QUEUED"

        edited = client.post(
            f"/discover/sources/{source_id}/edit",
            data={
                "name": "海外频道改",
                "source_type": "rss",
                "url": "https://example.com/rss.xml",
                "category_tag": "数码",
            },
            follow_redirects=False,
        )
        assert edited.status_code == 303
        source = list_watch_sources()[0]
        assert source["name"] == "海外频道改"
        assert source["source_type"] == "rss"
        assert source["url"] == "https://example.com/rss.xml"

        from clipforge.db import create_watch_source

        removable_id = create_watch_source("待删除", "rss", "https://example.com/delete", "")
        deleted = client.post(f"/discover/sources/{removable_id}/delete", follow_redirects=False)
        assert deleted.status_code == 303
        assert all(int(item["id"]) != removable_id for item in list_watch_sources())


def test_index_health_strip_and_review_publish_trigger() -> None:
    job_id = create_job("upload", "dummy.mp4", "发布触发")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"video")
    (output_dir / "cover_3x4.jpg").write_bytes(b"cover")
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "LLM 网关" in index.text
        assert "ADB" in index.text
        assert "磁盘" in index.text

        review = client.get(f"/jobs/{job_id}")
        assert review.status_code == 200
        assert "推送到抖音" in review.text
        assert "推送到快手" in review.text
        assert "推送到小红书" in review.text
        response = client.post(f"/jobs/{job_id}/publish/douyin", follow_redirects=False)
        assert response.status_code == 303

    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "PUBLISHING"
    from clipforge.db import get_publish_record_for_platform

    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "PENDING"


def test_successful_platform_cannot_be_published_twice() -> None:
    job_id = create_job("upload", "dummy.mp4", "防重复发布")
    update_job_status(job_id, "COMPLETED")
    from clipforge.config import get_settings
    from clipforge.db import (
        ensure_publish_records,
        get_publish_record_for_platform,
        update_publish_record,
    )

    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"video")
    ensure_publish_records(job_id, ["douyin"], "draft")
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    update_publish_record(int(record["id"]), status="DRAFT_SAVED", attempts=1)

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(f"/jobs/{job_id}/publish/douyin", follow_redirects=False)
        assert response.status_code == 409


def test_openai_tts_does_not_fallback_llm_key_across_different_hosts(
    monkeypatch, isolated_settings, tmp_path
) -> None:
    isolated_settings.tts_provider = "openai_tts"
    isolated_settings.tts_api_key = ""
    isolated_settings.llm_api_key = "llm-secret"
    isolated_settings.llm_base_url = "http://new-api:3000/v1"
    isolated_settings.tts_base_url = "https://api.aipilot.wiki/v1"
    from clipforge.pipeline.tts import synthesize_text

    with pytest.raises(ValueError, match="仅同网关"):
        synthesize_text("测试", tmp_path / "voice.mp3")


def test_openai_tts_fallback_llm_key_only_for_same_gateway(
    monkeypatch, isolated_settings, tmp_path
) -> None:
    isolated_settings.tts_provider = "openai_tts"
    isolated_settings.tts_api_key = ""
    isolated_settings.llm_api_key = "llm-secret"
    isolated_settings.llm_base_url = "https://api.aipilot.wiki/v1"
    isolated_settings.tts_base_url = "https://api.aipilot.wiki/v1"
    calls: list[dict[str, object]] = []

    class Response:
        content = b"audio"

        def raise_for_status(self) -> None:
            return None

    def fake_post(url: str, **kwargs: object) -> Response:
        calls.append({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr("httpx.post", fake_post)
    from clipforge.pipeline.tts import synthesize_text

    target = tmp_path / "voice.mp3"
    synthesize_text("测试", target)
    assert target.read_bytes() == b"audio"
    assert calls[0]["headers"] == {"Authorization": "Bearer llm-secret"}


def test_device_status_wake_api_and_phone_screen_page(monkeypatch, isolated_settings) -> None:
    isolated_settings.publisher_type = "adb"
    isolated_settings.adb_serial = "192.168.1.23:5555"
    isolated_settings.phone_screen_url = "https://phone.example.com"
    snapshot = {
        "serial": "192.168.1.23:5555",
        "online": True,
        "state": "device",
        "model": "Xiaomi 14",
        "battery": 67,
        "screen_on": False,
    }
    from clipforge.publish.device import ADBDevice

    monkeypatch.setattr(ADBDevice, "status_snapshot", lambda _self: dict(snapshot))
    monkeypatch.setattr(ADBDevice, "wake", lambda _self: {**snapshot, "screen_on": True})
    monkeypatch.setattr(ADBDevice, "reconnect", lambda _self: dict(snapshot))

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        status = client.get("/api/device/status")
        assert status.status_code == 200
        assert status.json()["model"] == "Xiaomi 14"
        assert status.json()["battery"] == 67
        assert status.json()["screen_on"] is False

        wake = client.post("/api/device/wake")
        assert wake.status_code == 200
        assert wake.json()["screen_on"] is True
        reconnect = client.post("/api/device/reconnect")
        assert reconnect.status_code == 200

        phone = client.get("/phone")
        assert phone.status_code == 200
        assert "https://phone.example.com" in phone.text
        assert "一键亮屏唤醒" in phone.text
        assert "<iframe" in phone.text


def test_risk_notification_prefers_phone_screen_url(monkeypatch, isolated_settings) -> None:
    isolated_settings.ws_scrcpy_url = "https://legacy-phone.example.com"
    isolated_settings.phone_screen_url = "https://phone.example.com"
    payloads: list[dict[str, object]] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"code": 0, "msg": "success"}

    def fake_post(_url: str, **kwargs: object) -> Response:
        payloads.append(kwargs)
        return Response()

    monkeypatch.setattr("httpx.post", fake_post)
    isolated_settings.feishu_webhook_url = "https://feishu.example.com/webhook"

    from clipforge.notify import notify_risk

    assert notify_risk("job-1", "douyin", "验证码") is True
    card_text = str(payloads[0]["json"])
    assert "https://phone.example.com" in card_text
    assert "https://legacy-phone.example.com" not in card_text


def test_discover_presets_test_single_source_and_dashboard_status(monkeypatch) -> None:
    from clipforge.schemas import DiscoveredItem

    monkeypatch.setattr(
        "clipforge.pipeline.discover.fetch_source_items",
        lambda _source: [
            DiscoveredItem(
                source_url="https://example.com/preset-item",
                title="预设候选",
                duration_sec=90,
            )
        ],
    )
    monkeypatch.setattr(
        "clipforge.pipeline.discover.score_candidates",
        lambda items: [(8, "适合演示") for _item in items],
    )
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        imported = client.post("/discover/presets/import", follow_redirects=False)
        assert imported.status_code == 303
        page = client.get("/discover")
        assert "推荐源一键导入" in page.text
        assert "自动抓源运行状态" in page.text
        assert "今日自动入队" in page.text

        from clipforge.db import list_candidates, list_watch_sources

        source_id = int(list_watch_sources()[0]["id"])
        tested = client.post(f"/discover/sources/{source_id}/test", follow_redirects=False)
        assert tested.status_code == 303
        ran = client.post(f"/discover/sources/{source_id}/run", follow_redirects=False)
        assert ran.status_code == 303
        assert list_candidates()
        page = client.get("/discover")
        assert "预设候选" in page.text


def test_rendered_publish_copy_all_platforms_status_and_screen_takeover(
    isolated_settings,
) -> None:
    isolated_settings.phone_screen_url = "https://phone.example.com"
    job_id = create_job("upload", "dummy.mp4", "发布闭环")
    update_job_status(job_id, "RENDERED")
    from clipforge.config import get_settings
    from clipforge.schemas import dump_shots, dump_storyboard, load_storyboard
    from tests.conftest import make_shots, make_storyboard

    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"video")
    (output_dir / "cover_3x4.jpg").write_bytes(b"cover")
    screenshot_dir = job_dir / "publish_screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    (screenshot_dir / "douyin_failure.png").write_bytes(b"png")
    dump_shots(job_dir / "shots.json", make_shots())
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        review = client.get(f"/jobs/{job_id}")
        assert review.status_code == 200
        assert "一键三平台真机发布" in review.text
        assert "可直接微调" in review.text
        assert "手机实时屏幕" in review.text
        assert "https://phone.example.com" in review.text

        saved = client.post(
            f"/jobs/{job_id}/publish-copy",
            data={
                "douyin_caption": "新的抖音文案",
                "kuaishou_caption": "新的快手文案",
                "xhs_title": "新的小红书标题",
                "xhs_body": "新的小红书正文",
                "hashtags": "#新品 #黑科技 #开箱",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        storyboard = load_storyboard(job_dir / "storyboard.json")
        assert storyboard.douyin_caption == "新的抖音文案"
        assert storyboard.xhs_title == "新的小红书标题"

        publish_all = client.post(f"/jobs/{job_id}/publish-all", follow_redirects=False)
        assert publish_all.status_code == 303
        status = client.get(f"/api/jobs/{job_id}/publish-status")
        assert status.status_code == 200
        payload = status.json()
        assert payload["job_status"] == "PUBLISHING"
        assert payload["phone_screen_url"] == "https://phone.example.com"
        assert {record["platform"] for record in payload["records"]} == {
            "douyin",
            "kuaishou",
            "xiaohongshu",
        }
        assert all(record["progress_step"] == "等待调度" for record in payload["records"])

        from clipforge.db import get_publish_record_for_platform, update_publish_record

        record = get_publish_record_for_platform(job_id, "douyin")
        assert record is not None
        update_publish_record(
            int(record["id"]),
            status="FAILED",
            error_message="验证码风控",
            screenshot_path="publish_screenshots/douyin_failure.png",
            progress_step="异常中止",
        )
        failed_page = client.get(f"/jobs/{job_id}")
        assert "查看失败现场截图" in failed_page.text
        assert "打开手机屏幕接管" in failed_page.text
        assert "publish_screenshots/douyin_failure.png" in failed_page.text


def test_series_download_page_enqueue_and_file_links() -> None:
    from clipforge.config import get_settings
    from clipforge.db import list_series_downloads, update_series_download

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.get("/series")
        assert response.status_code == 200
        assert "新增下载" in response.text

        created = client.post(
            "/series/downloads",
            data={
                "series_title": "白莲花度假村 第三季",
                "series_slug": "white-lotus",
                "tmdb_id": "111803",
                "season": "3",
                "episodes": "1-2",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        rows = list_series_downloads()
        assert len(rows) == 2
        assert {row["episode"] for row in rows} == {1, 2}
        assert {row["status"] for row in rows} == {"QUEUED"}

        video = (
            get_settings().series_download_dir / "white-lotus" / "S03" / "white-lotus.s03e01.mp4"
        )
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"video")
        first = next(row for row in rows if row["episode"] == 1)
        update_series_download(
            first["id"],
            status="COMPLETED",
            file_path=str(video),
            progress_step="下载完成",
        )
        page = client.get("/series")
        assert page.status_code == 200
        assert "/files/series/white-lotus/S03/white-lotus.s03e01.mp4" in page.text
        assert "已完成" in page.text


def test_series_search_page_uses_tmdb_results(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipforge.tmdb import SeriesSearchResult

    monkeypatch.setattr(
        "clipforge.web.app.search_media",
        lambda query, token, proxy="": [
            SeriesSearchResult(
                tmdb_id=111803,
                name="白莲花度假村",
                original_name="The White Lotus",
                first_air_date="2021-07-11",
                overview="测试简介",
                poster_url="",
            ),
            SeriesSearchResult(
                tmdb_id=1400940,
                name="泥面人",
                original_name="Clayface",
                first_air_date="2026-10-19",
                overview="电影简介",
                poster_url="",
                media_type="movie",
            ),
        ],
    )
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        redirect = client.post("/series/search", data={"q": "白莲花"}, follow_redirects=False)
        assert redirect.status_code == 303
        page = client.get("/series?q=白莲花")
        assert page.status_code == 200
        assert "白莲花度假村" in page.text
        assert "The White Lotus" in page.text
        assert 'value="the-white-lotus"' in page.text
        assert "泥面人" in page.text
        assert "加入电影候选" in page.text


def test_completed_series_download_imports_as_longform_job() -> None:
    from clipforge.config import get_settings
    from clipforge.db import enqueue_series_download, require_job, update_series_download

    video = get_settings().series_download_dir / "white-lotus" / "S03" / "white-lotus.s03e01.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"video")
    download_id = enqueue_series_download(111803, "white-lotus", 3, 1, series_title="白莲花度假村")
    update_series_download(download_id, status="COMPLETED", file_path=str(video))
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(f"/series/downloads/{download_id}/import", follow_redirects=False)

        assert response.status_code == 303
        job_id = str(response.headers["location"]).rsplit("/", 1)[-1]
        job = require_job(job_id)
        assert job["pipeline_type"] == "longform"
        assert job["source_value"] == str(video)
        assert "第三季第一集" in job["title"]


def test_manual_series_import_waits_for_complete_batch() -> None:
    from clipforge.config import get_settings
    from clipforge.db import enqueue_series_download, update_series_download

    video = get_settings().series_download_dir / "white-lotus" / "S03" / "white-lotus.s03e01.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"video")
    first_id = enqueue_series_download(111803, "white-lotus", 3, 1, series_title="白莲花度假村")
    enqueue_series_download(111803, "white-lotus", 3, 2, series_title="白莲花度假村")
    update_series_download(first_id, status="COMPLETED", file_path=str(video))
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(f"/series/downloads/{first_id}/import", follow_redirects=False)
        assert response.status_code == 409
        assert "整批完成后才能剪辑" in response.text


def test_entire_tv_series_enqueue_uses_tmdb_season_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipforge.db import list_series_downloads

    monkeypatch.setattr(
        "clipforge.web.app.tv_series_episode_plan",
        lambda tmdb_id, token, proxy="": [(1, 2), (2, 1)],
    )
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            "/series/downloads",
            data={
                "series_title": "测试剧",
                "series_slug": "test-show",
                "tmdb_id": "123",
                "media_type": "tv",
                "entire_series": "1",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    rows = list_series_downloads()
    assert len(rows) == 3
    assert {(row["season"], row["episode"]) for row in rows} == {(1, 1), (1, 2), (2, 1)}
    assert all(row["media_type"] == "tv" for row in rows)


def test_movie_search_result_can_join_download_queue() -> None:
    from clipforge.db import list_series_downloads

    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            "/series/downloads",
            data={
                "series_title": "泥面人",
                "series_slug": "clayface",
                "tmdb_id": "1400940",
                "media_type": "movie",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    row = list_series_downloads()[0]
    assert row["media_type"] == "movie"
    assert (row["season"], row["episode"]) == (0, 1)


def test_prioritize_completed_batch_imports_it_immediately() -> None:
    from clipforge.config import get_settings
    from clipforge.db import enqueue_series_download, list_jobs, require_job, update_series_download

    video = get_settings().series_download_dir / "clayface" / "movie" / "clayface.movie.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"video")
    download_id = enqueue_series_download(
        1400940, "clayface", 0, 1, series_title="泥面人", media_type="movie"
    )
    update_series_download(download_id, status="COMPLETED", file_path=str(video))
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/series/downloads/{download_id}/prioritize", follow_redirects=False
        )
        assert response.status_code == 303
        job_id = str(response.headers["location"]).rsplit("/", 1)[-1]
        assert require_job(job_id)["title"] == "泥面人 电影解说 上"
        movie_jobs = sorted(
            (job for job in list_jobs(limit=20) if str(job["source_value"]).startswith(str(video))),
            key=lambda job: str(job["source_value"]),
        )
        assert [job["title"] for job in movie_jobs] == [
            "泥面人 电影解说 上",
            "泥面人 电影解说 中",
            "泥面人 电影解说 下",
        ]


def test_manual_import_order_includes_later_episodes_of_earlier_series() -> None:
    from clipforge.db import (
        enqueue_series_download,
        require_series_download,
        update_series_download,
    )
    from clipforge.web.app import _has_earlier_incomplete_series_batch

    earlier_first = enqueue_series_download(1, "earlier-show", 1, 1)
    current_id = enqueue_series_download(2, "current-show", 1, 1)
    earlier_later = enqueue_series_download(1, "earlier-show", 1, 2)
    update_series_download(earlier_first, status="COMPLETED")
    update_series_download(current_id, status="COMPLETED")

    assert _has_earlier_incomplete_series_batch(require_series_download(current_id)) is True
    update_series_download(earlier_later, status="COMPLETED")
    assert _has_earlier_incomplete_series_batch(require_series_download(current_id)) is False


def test_prioritize_incomplete_batch_moves_existing_editing_jobs() -> None:
    from clipforge.config import get_settings
    from clipforge.db import (
        create_job,
        enqueue_series_download,
        require_series_download,
        update_series_download,
    )
    from clipforge.series_import import import_series_download_job

    download_dir = get_settings().series_download_dir / "partial-show" / "season-1"
    download_dir.mkdir(parents=True, exist_ok=True)
    video = download_dir / "partial-show.s01e01.mp4"
    video.write_bytes(b"video")
    publishing_video = download_dir / "partial-show.s01e03.mp4"
    publishing_video.write_bytes(b"video")
    completed_id = enqueue_series_download(3, "partial-show", 1, 1)
    update_series_download(completed_id, status="COMPLETED", file_path=str(video))
    unfinished_id = enqueue_series_download(3, "partial-show", 1, 2)
    publishing_download_id = enqueue_series_download(3, "partial-show", 1, 3)
    update_series_download(
        publishing_download_id, status="COMPLETED", file_path=str(publishing_video)
    )

    series_job_id = import_series_download_job(require_series_download(completed_id))
    assert series_job_id is not None
    publishing_job_id = import_series_download_job(require_series_download(publishing_download_id))
    assert publishing_job_id is not None
    update_job_status(publishing_job_id, "PUBLISHING")
    other_job_id = create_job("upload", "other.mp4", "其他剧集")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        worker = app.state.worker
        worker.submit(other_job_id)
        worker.submit(series_job_id)
        response = client.post(
            f"/series/downloads/{completed_id}/prioritize", follow_redirects=False
        )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/series")
    first = worker._queue.get_nowait()
    second = worker._queue.get_nowait()
    assert first[2] == series_job_id
    assert second[2] == other_job_id
    assert worker._queue.empty()
    assert require_series_download(unfinished_id)["status"] == "QUEUED"
