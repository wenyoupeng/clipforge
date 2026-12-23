import threading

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


def test_review_page_handles_incomplete_job() -> None:
    create_job("url", "https://example.com/a", "未完成")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        jobs = client.get("/api/jobs").json()
        response = client.get(f"/jobs/{jobs[0]['id']}")
        assert response.status_code == 200
        assert "分镜尚未生成" in response.text


def test_review_page_renders_storyboard_and_shots() -> None:
    job_id = create_job("upload", "/tmp/a.mp4", "完整审片")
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
    job_id = create_job("upload", "/tmp/a.mp4", "重复镜头审片")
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
    job_id = create_job("upload", "/tmp/a.mp4", "换镜测试")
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
    job_id = create_job("upload", "/tmp/a.mp4", "未改镜头")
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
    job_id = create_job("upload", "/tmp/a.mp4", "空第二镜头")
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
    job_id = create_job("upload", "/tmp/a.mp4", "字卡换镜")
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
    job_id = create_job("upload", "/tmp/a.mp4", "提前渲染")
    update_job_status(job_id, "FAILED", failed_step="INGESTED", error_message="bad input")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(f"/jobs/{job_id}/render", follow_redirects=False)
        assert response.status_code == 409


def test_review_edit_rejected_before_wait_review() -> None:
    job_id = create_job("upload", "/tmp/a.mp4", "提前编辑")
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        response = client.post(
            f"/jobs/{job_id}/lines/L01/shots",
            data={"shot_ids": ["S01"]},
            follow_redirects=False,
        )
        assert response.status_code == 409


def test_regenerate_line_tts_endpoint() -> None:
    job_id = create_job("upload", "/tmp/a.mp4", "重配测试")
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
    job_id = create_job("upload", "/tmp/a.mp4", "重配失败")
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


def test_overlapping_narration_edits_are_serialized(monkeypatch) -> None:
    job_id = create_job("upload", "/tmp/a.mp4", "并发重配")
    update_job_status(job_id, "RENDERED")

    import clipforge.web.app as web_app

    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()

    def slow_regenerate(job_id: str, line_id: str, text: str) -> None:
        if text == "第一句":
            first_started.set()
            release_first.wait(timeout=3)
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
    job_id = create_job("upload", "/tmp/a.mp4", "媒体文件")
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
