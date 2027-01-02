import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from clipforge.config import get_settings
from clipforge.db import (
    connect,
    create_job,
    ensure_publish_records,
    get_job,
    get_publish_record_for_platform,
    list_agent_logs,
    list_publish_records,
    mark_publish_record_manual,
    mark_publish_record_series,
    update_job_status,
    update_publish_record,
)
from clipforge.pipeline.longform import LongformPlan, LongformSegment, dump_longform_plan
from clipforge.publish.adb_publisher import ADBPlatformPublisher, PublishCoordinator
from clipforge.publish.base import PublishPayload
from clipforge.publish.device import ADBDevice, ElementNotFoundError
from clipforge.publish.mock import MockPublisher
from clipforge.publish.platforms.common import PopupRiskAbort
from clipforge.publish.platforms.douyin import publish_douyin
from clipforge.publish.platforms.kuaishou import publish_kuaishou
from clipforge.publish.platforms.xiaohongshu import publish_xiaohongshu
from clipforge.publish.popup_agent import PopupRescueAgent
from clipforge.schemas import PopupAction, PublishResult, dump_storyboard, load_storyboard
from tests.conftest import make_storyboard


def make_rendered_job() -> str:
    job_id = create_job("upload", "dummy.mp4", "发布测试")
    update_job_status(job_id, "RENDERED")
    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video_9x16.mp4").write_bytes(b"video")
    (output_dir / "cover_3x4.jpg").write_bytes(b"cover")
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())
    return job_id


def make_longform_rendered_job(episode: int = 1) -> str:
    job_id = create_job(
        "upload",
        f"data/series/demo/S01/demo.s01e{episode:02d}.mp4",
        f"白莲花度假村 第一季第{episode}集",
        pipeline_type="longform",
    )
    update_job_status(job_id, "RENDERED")
    job_dir = get_settings().jobs_dir / job_id
    output_dir = job_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video_16x9.mp4").write_bytes(b"video")
    (output_dir / "cover_9x16.jpg").write_bytes(b"cover916")
    (output_dir / "cover_3x4.jpg").write_bytes(b"cover34")
    plan = LongformPlan(
        series_title="The White Lotus S03E01",
        cover_title="枪声前的入住日",
        segments=[LongformSegment(id="LF01", start=0, end=30, mode="original")],
    )
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    return job_id


def test_legacy_horizontal_payload_uses_landscape_video_and_saved_storyboard() -> None:
    job_id = make_longform_rendered_job()
    with connect() as conn:
        conn.execute("UPDATE jobs SET pipeline_type = 'curiosity' WHERE id = ?", (job_id,))
    job_dir = get_settings().jobs_dir / job_id
    dump_storyboard(job_dir / "storyboard.json", make_storyboard())

    payload = PublishCoordinator()._payload(job_id, "direct", "douyin")

    assert payload.video_path == job_dir / "output" / "video_16x9.mp4"
    assert payload.cover_path == job_dir / "output" / "cover_9x16.jpg"
    assert payload.pipeline_type == "curiosity"


def payload_for(job_id: str, mode: str = "draft") -> PublishPayload:
    job_dir = get_settings().jobs_dir / job_id
    return PublishPayload(
        job_id=job_id,
        video_path=job_dir / "output" / "video_9x16.mp4",
        cover_path=job_dir / "output" / "cover_3x4.jpg",
        storyboard=load_storyboard(job_dir / "storyboard.json"),
        mode=mode,
    )


class FakeDevice:
    serial = "fake-serial"

    def __init__(
        self,
        fail_click_texts: set[str] | None = None,
        existing_texts: set[str] | None = None,
    ) -> None:
        self.fail_click_texts = fail_click_texts or set()
        self.existing_texts = {"发布"} if existing_texts is None else set(existing_texts)
        self.failed_once: set[str] = set()
        self.clicks: list[dict[str, Any]] = []
        self.inputs: list[tuple[dict[str, Any], str]] = []
        self.input_timeouts: list[float] = []
        self.packages: list[str] = []
        self.taps: list[tuple[float, float]] = []
        self.swipes: list[tuple[float, float, float, float, int]] = []
        self.screenshots: list[Path] = []
        self.pushed: list[tuple[Path, str]] = []
        self.cleanups: list[int] = []
        self.lock_count = 0
        self.ensure_ready_count = 0

    def ensure_ready(self) -> int:
        self.ensure_ready_count += 1
        return 80

    def push_media(self, local_path: Path, remote_name: str) -> str:
        self.pushed.append((local_path, remote_name))
        return f"/sdcard/DCIM/Camera/{remote_name}"

    def refresh_media(self, remote_path: str) -> None:
        return None

    def cleanup_old_files(self, days: int = 3) -> None:
        self.cleanups.append(days)

    def lock_screen(self) -> None:
        self.lock_count += 1

    def launch_app(self, package: str) -> None:
        self.packages.append(package)

    def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None:
        text = str(
            selector.get("text")
            or selector.get("textContains")
            or selector.get("resourceId")
            or selector.get("description")
            or selector
        )
        if text in self.fail_click_texts and text not in self.failed_once:
            self.failed_once.add(text)
            raise ElementNotFoundError(f"missing {text}")
        self.clicks.append(selector)
        if selector.get("resourceId") == "com.smile.gifmaker:id/publish_button":
            self.existing_texts.discard("发布")
        if selector.get("text") == "添加自主声明":
            self.existing_texts.add("内容为转载信息")
        elif selector.get("text") == "内容为转载信息":
            self.existing_texts.add("内容取材站外")
        elif selector.get("text") == "内容取材站外":
            self.existing_texts.add("内容为转载信息 · 站外")

    def input_text(self, selector: dict[str, Any], text: str, timeout: float = 8.0) -> None:
        self.inputs.append((selector, text))
        self.input_timeouts.append(timeout)

    def element_text(self, selector: dict[str, Any], timeout: float = 1.0) -> str:
        resource_id = selector.get("resourceId")
        for input_selector, text in reversed(self.inputs):
            if input_selector.get("resourceId") == resource_id:
                return text
        return ""

    def press_back(self) -> None:
        self.taps.append((-1.0, -1.0))

    def element_exists(self, selector: dict[str, Any], timeout: float = 1.0) -> bool:
        if selector.get("resourceId") == "com.smile.gifmaker:id/publish_button":
            return "发布" in self.existing_texts
        return True

    def text_exists(self, text: str, timeout: float = 1.0) -> bool:
        return text in self.existing_texts

    def tap_normalized(self, x: float, y: float) -> None:
        self.taps.append((x, y))
        if (x, y) == (0.875, 0.044):
            self.existing_texts.update({"添加标题", "添加作品描述.."})

    def swipe_normalized(
        self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 500
    ) -> None:
        self.swipes.append((x1, y1, x2, y2, duration_ms))
        if y1 > y2:
            self.existing_texts.add("添加自主声明")

    def screenshot(self, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"png")
        self.screenshots.append(target)
        return target


def test_mock_publisher_writes_platform_evidence() -> None:
    job_id = make_rendered_job()
    result = MockPublisher().publish(payload_for(job_id), "douyin")
    assert result.status == "DRAFT_SAVED"
    evidence_path = get_settings().jobs_dir / job_id / "output" / "publish_mock" / "douyin.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["platform"] == "douyin"
    assert evidence["douyin_caption"] == "测试文案"
    assert evidence["kuaishou_caption"] == "快手测试文案"
    assert len(evidence["hashtags"]) == 3


def test_publish_coordinator_completes_three_independent_platforms() -> None:
    job_id = make_rendered_job()
    final = PublishCoordinator().publish_job(job_id)
    assert final == "COMPLETED"
    job = get_job(job_id)
    assert job is not None
    assert job["status"] == "COMPLETED"
    records = list_publish_records(job_id)
    assert {record["platform"] for record in records} == {"douyin", "kuaishou", "xiaohongshu"}
    assert all(record["status"] == "DRAFT_SAVED" for record in records)
    assert all(record["attempts"] == 1 for record in records)
    evidence_dir = get_settings().jobs_dir / job_id / "output" / "publish_mock"
    assert {path.stem for path in evidence_dir.glob("*.json")} == {
        "douyin",
        "kuaishou",
        "xiaohongshu",
    }


def test_failed_platform_can_be_retried_independently() -> None:
    class FailDouyinPublisher(MockPublisher):
        failed = False

        def publish(self, payload: PublishPayload, platform: str):
            if platform == "douyin" and not self.failed:
                self.failed = True
                raise RuntimeError("抖音界面失联")
            return super().publish(payload, platform)

    job_id = make_rendered_job()
    publisher = FailDouyinPublisher()
    coordinator = PublishCoordinator(publisher=publisher)
    assert coordinator.publish_job(job_id) == "PARTIAL_PUBLISHED"
    douyin = get_publish_record_for_platform(job_id, "douyin")
    assert douyin is not None
    assert douyin["status"] == "FAILED"
    assert "抖音界面失联" in str(douyin["error_message"])

    assert coordinator.publish_job(job_id, only_platform="douyin") == "COMPLETED"
    douyin = get_publish_record_for_platform(job_id, "douyin")
    assert douyin is not None
    assert douyin["status"] == "DRAFT_SAVED"
    assert douyin["attempts"] == 2
    others = [record for record in list_publish_records(job_id) if record["platform"] != "douyin"]
    assert all(record["attempts"] == 1 for record in others)


def test_existing_direct_record_mode_is_preserved_for_platform_scan(isolated_settings) -> None:
    isolated_settings.publish_mode = "draft"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["douyin"], "direct")

    final = PublishCoordinator(
        publisher=MockPublisher(),
        now_func=lambda: datetime(2025, 1, 1, 10, 0, tzinfo=UTC),
    ).publish_job(job_id, only_platform="douyin")

    assert final == "COMPLETED"
    evidence = json.loads(
        (get_settings().jobs_dir / job_id / "output" / "publish_mock" / "douyin.json").read_text(
            encoding="utf-8"
        )
    )
    assert evidence["mode"] == "direct"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["mode"] == "direct"
    assert record["status"] == "PUBLISHED"


def test_series_only_platforms_do_not_apply_to_short_jobs(isolated_settings) -> None:
    isolated_settings.publish_platforms = ""
    isolated_settings.series_hourly_publish_episode_count = 2
    isolated_settings.series_hourly_publish_platforms = "douyin,kuaishou"
    short_job = make_rendered_job()
    longform_job = make_longform_rendered_job()
    coordinator = PublishCoordinator(
        publisher=MockPublisher(),
        now_func=lambda: datetime(2025, 1, 1, 10, 0, tzinfo=UTC),
    )

    assert coordinator.publish_job(short_job) == "RENDERED"
    assert list_publish_records(short_job) == []

    coordinator.publish_job(longform_job)
    assert {str(record["platform"]) for record in list_publish_records(longform_job)} == {
        "douyin",
        "kuaishou",
    }


def test_publish_window_quota_and_cooldown(isolated_settings) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_window_start = "09:00"
    isolated_settings.publish_window_end = "22:30"
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 5
    isolated_settings.publish_cooldown_max_sec = 5
    now = datetime(2025, 1, 1, 23, 0, tzinfo=UTC)
    job_id = make_rendered_job()
    coordinator = PublishCoordinator(now_func=lambda: now, sleep_func=lambda _seconds: None)
    assert coordinator.publish_job(job_id) == "PUBLISHING"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "PENDING"
    assert record["scheduled_after"]

    in_window = datetime(2025, 1, 2, 9, 0, tzinfo=UTC)
    isolated_settings.daily_publish_limit_per_platform = 1
    first_success = make_rendered_job()
    assert (
        PublishCoordinator(
            now_func=lambda: in_window, sleep_func=lambda _seconds: None
        ).publish_job(first_success)
        == "COMPLETED"
    )
    sleeps: list[float] = []
    limited = PublishCoordinator(now_func=lambda: in_window, sleep_func=sleeps.append)
    assert limited.publish_job(job_id) == "PUBLISHING"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "PENDING"
    assert "发布上限" in str(record["error_message"])
    assert sleeps == []


def test_series_schedule_due_record_still_respects_publish_cooldown(isolated_settings) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 1800
    isolated_settings.publish_cooldown_max_sec = 1800
    now = datetime.now().astimezone()
    first = make_rendered_job()
    coordinator = PublishCoordinator(
        publisher=MockPublisher(), now_func=lambda: now, sleep_func=lambda _seconds: None
    )
    assert coordinator.publish_job(first) == "COMPLETED"

    series_job = make_longform_rendered_job()
    ensure_publish_records(series_job, ["douyin"], "direct")
    record = get_publish_record_for_platform(series_job, "douyin")
    assert record is not None
    mark_publish_record_series(int(record["id"]))
    update_publish_record(
        int(record["id"]), scheduled_after=(now - timedelta(minutes=1)).isoformat()
    )

    assert coordinator.publish_job(series_job, only_platform="douyin") == "PUBLISHING"
    updated = get_publish_record_for_platform(series_job, "douyin")
    assert updated is not None
    assert updated["status"] == "PENDING"
    assert not (
        get_settings().jobs_dir / series_job / "output" / "publish_mock" / "douyin.json"
    ).exists()


def test_series_release_waits_for_previous_episode_success(isolated_settings) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 0
    isolated_settings.publish_cooldown_max_sec = 0
    current = [datetime.now().astimezone()]
    coordinator = PublishCoordinator(
        publisher=MockPublisher(),
        now_func=lambda: current[0],
        sleep_func=lambda _seconds: None,
    )
    second = make_longform_rendered_job(episode=2)
    first = make_longform_rendered_job(episode=1)
    for job_id in (first, second):
        ensure_publish_records(job_id, ["douyin"], "direct")
        record = get_publish_record_for_platform(job_id, "douyin")
        assert record is not None
        mark_publish_record_series(int(record["id"]))
    second_record = get_publish_record_for_platform(second, "douyin")
    assert second_record is not None
    update_publish_record(
        int(second_record["id"]),
        scheduled_after=(current[0] - timedelta(minutes=1)).isoformat(),
    )

    assert coordinator.publish_job(second, only_platform="douyin") == "PUBLISHING"
    blocked = get_publish_record_for_platform(second, "douyin")
    assert blocked is not None
    assert blocked["status"] == "PENDING"
    assert blocked["progress_step"] == "等待上一集发布成功"
    assert not (
        get_settings().jobs_dir / second / "output" / "publish_mock" / "douyin.json"
    ).exists()

    assert coordinator.publish_job(first, only_platform="douyin") == "COMPLETED"
    assert coordinator.publish_job(second, only_platform="douyin") == "PUBLISHING"
    blocked_after_success = get_publish_record_for_platform(second, "douyin")
    assert blocked_after_success is not None
    assert blocked_after_success["status"] == "PENDING"
    assert datetime.fromisoformat(str(blocked_after_success["scheduled_after"])) > current[
        0
    ] + timedelta(minutes=59)
    assert not (
        get_settings().jobs_dir / second / "output" / "publish_mock" / "douyin.json"
    ).exists()
    current[0] = current[0] + timedelta(hours=1, seconds=1)
    assert coordinator.publish_job(second, only_platform="douyin") == "COMPLETED"


def test_manual_draft_previous_episode_does_not_deadlock_series(isolated_settings) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 0
    isolated_settings.publish_cooldown_max_sec = 0
    first = make_longform_rendered_job(episode=1)
    second = make_longform_rendered_job(episode=2)
    ensure_publish_records(first, ["douyin"], "draft")
    first_record = get_publish_record_for_platform(first, "douyin")
    assert first_record is not None
    mark_publish_record_manual(int(first_record["id"]))
    update_publish_record(int(first_record["id"]), status="DRAFT_SAVED")
    ensure_publish_records(second, ["douyin"], "direct")
    second_record = get_publish_record_for_platform(second, "douyin")
    assert second_record is not None
    mark_publish_record_series(int(second_record["id"]))

    final = PublishCoordinator(
        publisher=MockPublisher(),
        now_func=lambda: datetime.now().astimezone(),
        sleep_func=lambda _seconds: None,
    ).publish_job(second, only_platform="douyin")

    assert final == "COMPLETED"


def test_adb_device_shell_sequences_cover_media_refresh_and_cleanup(monkeypatch) -> None:
    device = ADBDevice("serial-1")
    calls: list[list[str]] = []

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        calls.append(args)
        if args[:2] == ["shell", "dumpsys"]:
            return "level: 88"
        if args[0] == "get-state":
            return "device"
        return "ok"

    monkeypatch.setattr(device, "adb", fake_adb)
    monkeypatch.setattr("clipforge.publish.device.time.sleep", lambda _seconds: None)
    device.launch_app("com.example.app")
    device.refresh_media("/sdcard/DCIM/Camera/clipforge_x.mp4")
    device.cleanup_old_files(days=3)

    launch_index = calls.index(
        ["shell", "monkey", "-p", "com.example.app", "-c", "android.intent.category.LAUNCHER", "1"]
    )
    force_stop_index = calls.index(["shell", "am", "force-stop", "com.example.app"])
    assert force_stop_index < launch_index
    refresh_commands = [
        args for args in calls if "scan_file" in args or "MEDIA_SCANNER_SCAN_FILE" in args
    ]
    assert len(refresh_commands) == 2
    find_call = next(args for args in calls if args[:2] == ["shell", "find"])
    assert "clipforge_*" in find_call
    assert "+3" in find_call


def test_push_media_refreshes_timestamp_and_requires_target_to_be_newest(
    monkeypatch, tmp_path
) -> None:
    device = ADBDevice("serial-1")
    calls: list[list[str]] = []
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        calls.append(args)
        if "query" in args:
            uri = args[args.index("--uri") + 1]
            if "/video/" in uri:
                return (
                    "Row: 0 _display_name=clipforge_job.mp4, date_added=20, date_modified=200\n"
                    "Row: 1 _display_name=old.mp4, date_added=1, date_modified=100\n"
                )
            return "Row: 0 _display_name=photo.jpg, date_added=2, date_modified=150\n"
        return "ok"

    monkeypatch.setattr(device, "adb", fake_adb)
    monkeypatch.setattr("clipforge.publish.device.time.sleep", lambda _seconds: None)

    remote_path = device.push_media(source, "clipforge_job.mp4")

    assert remote_path == "/sdcard/DCIM/Camera/clipforge_job.mp4"
    push_index = calls.index(["push", str(source), remote_path])
    touch_index = calls.index(["shell", "touch", remote_path])
    assert push_index < touch_index
    assert any("content://media/external/images/media" in args for args in calls)


def test_push_media_reuses_same_size_remote_file(monkeypatch, tmp_path) -> None:
    device = ADBDevice("serial-1")
    calls: list[list[str]] = []
    source = tmp_path / "video.mp4"
    source.write_bytes(b"video")

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        calls.append(args)
        if args[:2] == ["shell", "stat"]:
            return str(source.stat().st_size)
        if "query" in args:
            return "Row: 0 _display_name=clipforge_job.mp4, date_added=20, date_modified=200\n"
        return "ok"

    monkeypatch.setattr(device, "adb", fake_adb)
    monkeypatch.setattr("clipforge.publish.device.time.sleep", lambda _seconds: None)

    device.push_media(source, "clipforge_job.mp4")

    assert not any(args and args[0] == "push" for args in calls)


def test_push_media_fails_closed_when_newer_media_exists(monkeypatch) -> None:
    device = ADBDevice("serial-1")

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        if "query" not in args:
            return "ok"
        uri = args[args.index("--uri") + 1]
        if "/video/" in uri:
            return "Row: 0 _display_name=clipforge_job.mp4, date_added=20, date_modified=100\n"
        return "Row: 0 _display_name=photo.jpg, date_added=30, date_modified=200\n"

    monkeypatch.setattr(device, "adb", fake_adb)

    with pytest.raises(RuntimeError, match="避免选错素材"):
        device.wait_until_latest_media("clipforge_job.mp4", timeout=0)


def test_input_text_uses_named_paste_keyevent(monkeypatch) -> None:
    device = ADBDevice("serial-1")

    class Element:
        def wait(self, timeout: float) -> bool:
            return True

        def click(self) -> None:
            return None

        def clear_text(self) -> None:
            return None

    class U2:
        def __init__(self) -> None:
            self.clipboard: list[str] = []
            self.keyevents: list[str] = []

        def __call__(self, **kwargs: Any) -> Element:
            return Element()

        def set_clipboard(self, text: str) -> None:
            self.clipboard.append(text)

        def keyevent(self, key: str) -> None:
            self.keyevents.append(key)

    u2 = U2()
    monkeypatch.setattr(device, "_u2", lambda: u2)

    device.input_text({"className": "android.widget.EditText"}, "中文文案")

    assert u2.clipboard == ["中文文案"]
    assert u2.keyevents == ["KEYCODE_PASTE"]


def test_platform_flows_use_uiautomator_text_entry(monkeypatch) -> None:
    monkeypatch.setattr("clipforge.publish.platforms.kuaishou.time.sleep", lambda _seconds: None)
    job_id = make_rendered_job()
    payload = payload_for(job_id)
    douyin_device = FakeDevice()
    publish_douyin(payload, douyin_device)
    assert douyin_device.packages == ["com.ss.android.ugc.aweme", "com.ss.android.ugc.aweme"]
    assert douyin_device.inputs
    assert "测试文案" in douyin_device.inputs[0][1]
    assert "#测试" in douyin_device.inputs[0][1]
    assert douyin_device.clicks[-1].get("text") == "存草稿"

    direct_payload = payload_for(job_id, mode="direct")
    kuaishou_device = FakeDevice()
    publish_kuaishou(direct_payload, kuaishou_device)
    assert kuaishou_device.packages == ["com.smile.gifmaker"]
    assert "快手测试文案" in kuaishou_device.inputs[0][1]
    assert kuaishou_device.input_timeouts[0] == 180.0
    assert kuaishou_device.clicks[-1].get("resourceId") == "com.smile.gifmaker:id/publish_button"

    xhs_device = FakeDevice()
    publish_xiaohongshu(payload, xhs_device)
    input_texts = [text for _selector, text in xhs_device.inputs]
    assert "测试封面标题" in input_texts
    assert any("测试正文" in text and "#测试" in text for text in input_texts)
    assert xhs_device.clicks[-1].get("text") == "存草稿"


def test_kuaishou_limits_topics_and_verifies_caption_before_direct_publish(monkeypatch) -> None:
    monkeypatch.setattr("clipforge.publish.platforms.kuaishou.time.sleep", lambda _seconds: None)
    job_id = make_rendered_job()
    payload = payload_for(job_id, mode="direct")
    storyboard = payload.storyboard.model_copy(
        update={"hashtags": ["第一", "第二", "第三", "第四", "第五"]}
    )
    payload = PublishPayload(
        job_id=payload.job_id,
        video_path=payload.video_path,
        cover_path=payload.cover_path,
        storyboard=storyboard,
        mode=payload.mode,
    )
    device = FakeDevice()

    publish_kuaishou(payload, device)

    caption = device.inputs[0][1]
    assert "#第四" in caption
    assert "#第五" not in caption
    assert device.clicks[-1].get("resourceId") == "com.smile.gifmaker:id/publish_button"


def test_kuaishou_stops_before_publish_when_caption_is_not_retained(monkeypatch) -> None:
    monkeypatch.setattr("clipforge.publish.platforms.kuaishou.time.sleep", lambda _seconds: None)
    job_id = make_rendered_job()
    payload = payload_for(job_id, mode="direct")

    class EmptyEditorDevice(FakeDevice):
        def element_text(self, selector: dict[str, Any], timeout: float = 1.0) -> str:
            return "添加合适的话题和描述"

    device = EmptyEditorDevice()
    with pytest.raises(RuntimeError, match="裸视频"):
        publish_kuaishou(payload, device)

    publish_clicks = [
        selector
        for selector in device.clicks
        if selector.get("resourceId") == "com.smile.gifmaker:id/publish_button"
    ]
    assert not publish_clicks
    assert len(device.inputs) == 2


def test_kuaishou_reopens_camera_when_album_entry_is_interrupted(monkeypatch) -> None:
    monkeypatch.setattr("clipforge.publish.platforms.kuaishou.time.sleep", lambda _seconds: None)
    job_id = make_rendered_job()
    payload = payload_for(job_id, mode="direct")
    device = FakeDevice(fail_click_texts={"相册"})

    class UnknownPopup:
        def rescue(self, _step: str, _error: Exception) -> PopupAction:
            return PopupAction(action="UNKNOWN", reason="test")

    publish_kuaishou(payload, device, popup_factory=lambda *_args: UnknownPopup())

    camera_clicks = [
        selector
        for selector in device.clicks
        if selector.get("resourceId") == "com.smile.gifmaker:id/shoot_container"
    ]
    album_clicks = [selector for selector in device.clicks if selector.get("text") == "相册"]
    assert len(camera_clicks) == 2
    assert len(album_clicks) == 1
    assert device.clicks[-1].get("resourceId") == "com.smile.gifmaker:id/publish_button"


def test_douyin_coordinate_fallbacks_use_visible_page_guards() -> None:
    class GuardedDevice(FakeDevice):
        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            return text in {"首页", "朋友", "消息", "我", "所有照片", "视频"}

    job_id = make_rendered_job()
    device = GuardedDevice(
        fail_click_texts={"拍摄\uff0c按钮", "com.ss.android.ugc.aweme:id/first_video"}
    )
    publish_douyin(payload_for(job_id), device)

    assert device.taps == [(0.5, 0.948), (0.292, 0.165)]
    next_clicks = [selector for selector in device.clicks if selector.get("text") == "下一步"]
    assert len(next_clicks) == 2


def test_douyin_missing_draft_button_fails_before_rescue() -> None:
    job_id = make_rendered_job()
    device = FakeDevice(fail_click_texts={"存草稿"})

    with pytest.raises(RuntimeError, match="草稿恢复入口未出现"):
        publish_douyin(payload_for(job_id), device)
    assert not device.screenshots


def test_douyin_recovery_prompt_is_dismissed_before_publish() -> None:
    class RecoveryDevice(FakeDevice):
        def __init__(self) -> None:
            super().__init__()
            self.prompt_visible = True

        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            return text == "继续编辑作品吗" and self.prompt_visible

        def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None:
            super().click(selector, timeout)
            if selector.get("text") == "存草稿":
                self.prompt_visible = False

        def tap_normalized(self, x: float, y: float) -> None:
            super().tap_normalized(x, y)
            self.prompt_visible = False

    job_id = make_rendered_job()
    device = RecoveryDevice()
    publish_douyin(payload_for(job_id), device)
    assert device.clicks[0].get("text") == "存草稿"
    assert not device.taps


def test_douyin_stale_recovery_prompt_falls_back_to_save_draft_button() -> None:
    class RecoveryDevice(FakeDevice):
        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            return text == "继续编辑作品吗"

    job_id = make_rendered_job()
    device = RecoveryDevice(fail_click_texts={"存草稿"})
    with pytest.raises(RuntimeError, match="继续编辑提示未关闭"):
        publish_douyin(payload_for(job_id), device)

    assert device.taps[0] == (0.32, 0.71)


def test_douyin_delayed_recovery_prompt_is_dismissed_before_plus_tab() -> None:
    class DelayedRecoveryDevice(FakeDevice):
        def __init__(self) -> None:
            super().__init__()
            self.prompt_checks = 0
            self.prompt_visible = False
            self.prompt_was_shown = False

        def element_exists(self, selector: dict[str, Any], timeout: float = 1.0) -> bool:
            if selector.get("description") == "拍摄\uff0c按钮":
                return self.prompt_was_shown and not self.prompt_visible
            return super().element_exists(selector, timeout)

        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            if text == "继续编辑作品吗":
                self.prompt_checks += 1
                if self.prompt_checks >= 3 and not self.prompt_was_shown:
                    self.prompt_visible = True
                return self.prompt_visible
            return super().text_exists(text, timeout)

        def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None:
            if selector.get("text") == "存草稿" and self.prompt_visible:
                self.clicks.append(selector)
                self.prompt_visible = False
                self.prompt_was_shown = True
                return
            super().click(selector, timeout)

    job_id = make_rendered_job()
    device = DelayedRecoveryDevice()
    publish_douyin(payload_for(job_id), device)

    assert device.clicks[0].get("text") == "存草稿"
    assert any(selector.get("description") == "拍摄\uff0c按钮" for selector in device.clicks)


def test_douyin_login_required_has_clear_error() -> None:
    class LoginDevice(FakeDevice):
        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            return text == "登录后即可拍摄视频"

    job_id = make_rendered_job()
    with pytest.raises(RuntimeError, match="抖音未登录"):
        publish_douyin(payload_for(job_id), LoginDevice())


def test_xiaohongshu_cover_fallback_keeps_first_frame() -> None:
    job_id = make_rendered_job()
    device = FakeDevice(fail_click_texts={"编辑封面"})
    publish_xiaohongshu(payload_for(job_id), device)
    logs = list_agent_logs(job_id)
    assert any(log["tool_name"] == "xiaohongshu_cover_fallback" for log in logs)
    assert device.clicks[-1].get("text") == "存草稿"


class ScriptedPopup(PopupRescueAgent):
    def __init__(self, actions: list[PopupAction], *args: Any) -> None:
        super().__init__(*args)
        self.actions = actions
        self.calls = 0

    def decide(self, screenshot: Path) -> PopupAction:
        action = self.actions[min(self.calls, len(self.actions) - 1)]
        self.calls += 1
        return action


def test_popup_rescue_closes_popup_within_two_rounds_and_retries() -> None:
    job_id = make_rendered_job()
    device = FakeDevice(fail_click_texts={"拍摄\uff0c按钮"})
    actions = [
        PopupAction(action="UNKNOWN", reason="未识别"),
        PopupAction(action="CLOSE_POPUP", tap_x=0.92, tap_y=0.08, reason="关闭弹窗"),
    ]

    def factory(job_id: str, platform: str, ui_device: FakeDevice) -> ScriptedPopup:
        return ScriptedPopup(actions, job_id, platform, ui_device)

    publish_douyin(payload_for(job_id), device, popup_factory=factory)
    assert device.taps == [(0.92, 0.08)]
    assert len(device.screenshots) == 2
    assert device.clicks[0].get("description") == "拍摄\uff0c按钮"
    logs = list_agent_logs(job_id)
    popup_logs = [log for log in logs if log["agent_type"] == "popup"]
    assert len(popup_logs) == 2
    assert all(log["screenshot_path"] for log in popup_logs)


def test_risk_record_is_not_retried_by_background_platform_scan(monkeypatch) -> None:
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["douyin"], "draft")
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    update_publish_record(int(record["id"]), status="ABORTED_RISK")
    publish_calls: list[str] = []

    def fake_publish(self: MockPublisher, payload: PublishPayload, platform: str) -> PublishResult:
        publish_calls.append(platform)
        return PublishResult(platform="douyin", status="DRAFT_SAVED", message="ok")

    monkeypatch.setattr(MockPublisher, "publish", fake_publish)

    PublishCoordinator().publish_job(job_id, only_platform="douyin")

    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "ABORTED_RISK"
    assert publish_calls == []


def test_popup_abort_risk_marks_publish_record_and_stops(monkeypatch) -> None:
    job_id = make_rendered_job()
    get_settings().publish_platforms = "douyin"
    device = FakeDevice(fail_click_texts={"拍摄\uff0c按钮"})

    monkeypatch.setattr(
        "clipforge.publish.popup_agent.PopupRescueAgent.decide",
        lambda self, screenshot: PopupAction(action="ABORT_RISK", reason="检测到账号封禁风险"),
    )
    risk_calls: list[tuple[str, str, str, str | None]] = []

    def fake_notify(
        job_id: str, platform: str, reason: str, screenshot_path: str | None = None
    ) -> bool:
        risk_calls.append((job_id, platform, reason, screenshot_path))
        return True

    monkeypatch.setattr("clipforge.publish.adb_publisher.notify_risk", fake_notify)
    publisher = ADBPlatformPublisher(device_factory=lambda: device)
    final = PublishCoordinator(publisher=publisher, sleep_func=lambda _seconds: None).publish_job(
        job_id
    )
    assert final == "FAILED"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "ABORTED_RISK"
    assert record["screenshot_path"]
    assert risk_calls and risk_calls[0][0] == job_id

    with pytest.raises(PopupRiskAbort):
        raise PopupRiskAbort(PopupAction(action="ABORT_RISK", reason="risk"))


def test_random_cooldown_defers_without_blocking_worker(isolated_settings) -> None:
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 5
    isolated_settings.publish_cooldown_max_sec = 5
    current = datetime.now(UTC)

    def dynamic_now() -> datetime:
        return current

    first_job = make_rendered_job()
    assert PublishCoordinator(now_func=dynamic_now).publish_job(first_job) == "COMPLETED"

    second_job = make_rendered_job()
    sleeps: list[float] = []
    coordinator = PublishCoordinator(now_func=dynamic_now, sleep_func=sleeps.append)
    assert coordinator.publish_job(second_job) == "PUBLISHING"
    assert sleeps == []
    record = get_publish_record_for_platform(second_job, "douyin")
    assert record is not None
    assert record["scheduled_after"] is not None

    current = current + timedelta(seconds=6)
    assert coordinator.publish_job(second_job) == "COMPLETED"
    assert sleeps == []


def test_adb_ready_wake_unlock_and_low_battery_notification(monkeypatch) -> None:
    device = ADBDevice("serial-1")
    calls: list[list[str]] = []

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        calls.append(args)
        if args[0] == "get-state":
            return "device"
        if args[:2] == ["shell", "dumpsys"]:
            return "level: 15"
        return "ok"

    notices: list[tuple[str, int]] = []
    monkeypatch.setattr(device, "adb", fake_adb)
    monkeypatch.setattr(
        "clipforge.publish.device.notify_low_battery",
        lambda serial, percent: notices.append((serial, percent)) or True,
    )
    assert device.ensure_ready() == 15
    device.lock_screen()
    assert ["shell", "input", "keyevent", "224"] in calls
    assert ["shell", "input", "keyevent", "82"] in calls
    assert ["shell", "input", "keyevent", "223"] in calls
    assert notices == [("serial-1", 15)]


def test_adb_ui_failure_captures_publish_screenshot() -> None:
    class AlwaysFailDevice(FakeDevice):
        def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None:
            raise ElementNotFoundError("控件永久缺失")

    job_id = make_rendered_job()
    device = AlwaysFailDevice()
    publisher = ADBPlatformPublisher(device_factory=lambda: device)
    result = publisher.publish(payload_for(job_id), "douyin")
    assert result.status == "FAILED"
    assert device.ensure_ready_count == 2
    assert result.screenshot_path == "publish_screenshots/douyin_failure.png"
    assert (
        get_settings().jobs_dir / job_id / "publish_screenshots" / "douyin_failure.png"
    ).exists()


def test_popup_rescue_budget_is_two_rounds_per_platform_publish() -> None:
    job_id = make_rendered_job()
    device = FakeDevice(fail_click_texts={"拍摄\uff0c按钮", "相册"})
    actions = [
        PopupAction(action="UNKNOWN", reason="未识别"),
        PopupAction(action="CLOSE_POPUP", tap_x=0.9, tap_y=0.1, reason="关闭"),
    ]

    def factory(job_id: str, platform: str, ui_device: FakeDevice) -> ScriptedPopup:
        return ScriptedPopup(actions, job_id, platform, ui_device)

    try:
        publish_douyin(payload_for(job_id), device, popup_factory=factory)
    except ElementNotFoundError:
        pass
    else:
        raise AssertionError("第二个控件耗尽救火预算后应失败")

    assert len(device.screenshots) == 2
    popup_logs = [log for log in list_agent_logs(job_id) if log["agent_type"] == "popup"]
    assert len(popup_logs) == 2
    assert max(log["round_num"] for log in popup_logs) == 2


def test_wireless_adb_serial_is_connected_before_state_check(monkeypatch) -> None:
    device = ADBDevice("192.168.1.23:5555")
    commands: list[list[str]] = []

    class Result:
        stdout = "already connected to 192.168.1.23:5555\n"
        stderr = ""

    def fake_run(command: list[str], *, timeout: int = 600) -> Result:
        commands.append(command)
        return Result()

    monkeypatch.setattr("clipforge.publish.device.run_command", fake_run)
    device.connect_wireless()
    assert commands[0][-2:] == ["connect", "192.168.1.23:5555"]


def test_missing_output_marks_platform_record_failed_not_stuck_running(isolated_settings) -> None:
    isolated_settings.publish_window_start = "00:00"
    isolated_settings.publish_window_end = "23:59"
    job_id = create_job("upload", "dummy.mp4", "缺失成片")
    ensure_publish_records(job_id, ["douyin"], "draft")

    result = PublishCoordinator(publisher=MockPublisher()).publish_job(job_id)

    assert result == "FAILED"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "FAILED"
    assert record["attempts"] == 1
    assert record["error_message"]


def test_draft_window_relaxation_is_configurable(isolated_settings) -> None:
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_mode = "draft"
    isolated_settings.publish_window_start = "09:00"
    isolated_settings.publish_window_end = "22:30"
    outside = datetime(2025, 1, 1, 23, 0, tzinfo=UTC)

    isolated_settings.publish_draft_ignore_window = True
    relaxed_job = make_rendered_job()
    assert (
        PublishCoordinator(now_func=lambda: outside, sleep_func=lambda _s: None).publish_job(
            relaxed_job
        )
        == "COMPLETED"
    )

    isolated_settings.publish_draft_ignore_window = False
    strict_job = make_rendered_job()
    assert (
        PublishCoordinator(now_func=lambda: outside, sleep_func=lambda _s: None).publish_job(
            strict_job
        )
        == "PUBLISHING"
    )
    record = get_publish_record_for_platform(strict_job, "douyin")
    assert record is not None
    assert record["status"] == "PENDING"
    assert record["scheduled_after"]


def test_cleanup_failure_after_successful_flow_does_not_duplicate_post() -> None:
    class CleanupFailDevice(FakeDevice):
        def cleanup_old_files(self, days: int = 3) -> None:
            raise RuntimeError("手机存储清理超时")

    job_id = make_rendered_job()
    device = CleanupFailDevice()
    publisher = ADBPlatformPublisher(device_factory=lambda: device)

    result = publisher.publish(payload_for(job_id), "douyin")

    assert result.status == "DRAFT_SAVED"
    assert device.lock_count == 1


def test_interrupted_running_release_requires_manual_confirmation() -> None:
    job_id = make_rendered_job()
    get_settings().publish_platforms = "douyin"
    ensure_publish_records(job_id, ["douyin"], "draft")
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    from clipforge.db import update_publish_record

    update_publish_record(int(record["id"]), status="RUNNING", attempts=1)

    final = PublishCoordinator(publisher=MockPublisher()).publish_job(job_id)

    assert final == "FAILED"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["status"] == "FAILED"
    assert record["attempts"] == 1
    assert "人工确认" in str(record["error_message"])
    assert not (
        get_settings().jobs_dir / job_id / "output" / "publish_mock" / "douyin.json"
    ).exists()


def test_deferred_manual_platform_outside_automatic_list_resumes(isolated_settings) -> None:
    isolated_settings.publish_platforms = "douyin"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["xiaohongshu"], "draft")
    record = get_publish_record_for_platform(job_id, "xiaohongshu")
    assert record is not None
    mark_publish_record_manual(int(record["id"]))
    from clipforge.db import update_publish_record

    update_publish_record(
        int(record["id"]), scheduled_after=datetime(2000, 1, 1, tzinfo=UTC).isoformat()
    )

    final = PublishCoordinator(publisher=MockPublisher(), sleep_func=lambda _s: None).publish_job(
        job_id
    )

    assert final == "COMPLETED"
    record = get_publish_record_for_platform(job_id, "xiaohongshu")
    assert record is not None
    assert record["status"] == "DRAFT_SAVED"
    assert record["attempts"] == 1


def test_manual_single_platform_resume_does_not_create_unselected_platforms(
    isolated_settings,
) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_platforms = "douyin,kuaishou,xiaohongshu"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["douyin"], "direct")
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    mark_publish_record_manual(int(record["id"]))
    from clipforge.db import update_publish_record

    update_publish_record(
        int(record["id"]), scheduled_after=datetime(2000, 1, 1, tzinfo=UTC).isoformat()
    )

    final = PublishCoordinator(
        publisher=MockPublisher(),
        now_func=lambda: datetime(2026, 1, 1, 12, tzinfo=UTC),
        sleep_func=lambda _s: None,
    ).publish_job(job_id)

    assert final == "COMPLETED"
    assert [record["platform"] for record in list_publish_records(job_id)] == ["douyin"]


def test_disabled_automatic_platform_does_not_resume_or_block_completion(isolated_settings) -> None:
    isolated_settings.publish_platforms = "xiaohongshu"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["xiaohongshu"], "draft")

    isolated_settings.publish_platforms = "douyin"
    final = PublishCoordinator(publisher=MockPublisher(), sleep_func=lambda _s: None).publish_job(
        job_id
    )

    assert final == "COMPLETED"
    xhs = get_publish_record_for_platform(job_id, "xiaohongshu")
    douyin = get_publish_record_for_platform(job_id, "douyin")
    assert xhs is not None and douyin is not None
    assert xhs["status"] == "PENDING"
    assert xhs["attempts"] == 0
    assert douyin["status"] == "DRAFT_SAVED"


def test_window_reopening_does_not_bypass_unfinished_cooldown(
    isolated_settings, monkeypatch
) -> None:
    isolated_settings.publish_mode = "direct"
    isolated_settings.publish_window_start = "22:00"
    isolated_settings.publish_window_end = "21:00"
    isolated_settings.publish_platforms = "douyin"
    isolated_settings.publish_cooldown_min_sec = 7200
    isolated_settings.publish_cooldown_max_sec = 7200
    current = datetime(2025, 1, 1, 20, 30, tzinfo=UTC)

    def dynamic_now() -> datetime:
        return current

    monkeypatch.setattr(
        "clipforge.db.local_now", lambda: current.isoformat(timespec="milliseconds")
    )

    first_job = make_rendered_job()
    assert PublishCoordinator(now_func=dynamic_now).publish_job(first_job) == "COMPLETED"

    current = datetime(2025, 1, 1, 21, 30, tzinfo=UTC)
    second_job = make_rendered_job()
    coordinator = PublishCoordinator(now_func=dynamic_now)
    assert coordinator.publish_job(second_job) == "PUBLISHING"
    record = get_publish_record_for_platform(second_job, "douyin")
    assert record is not None
    assert str(record["scheduled_after"]).startswith("2025-01-01T22:30")

    current = datetime(2025, 1, 1, 22, 0, tzinfo=UTC)
    assert coordinator.publish_job(second_job) == "PUBLISHING"

    current = datetime(2025, 1, 1, 22, 31, tzinfo=UTC)
    assert coordinator.publish_job(second_job) == "COMPLETED"


def test_disabled_interrupted_platform_is_recovered_without_reposting(isolated_settings) -> None:
    isolated_settings.publish_platforms = "xiaohongshu"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["xiaohongshu"], "draft")
    record = get_publish_record_for_platform(job_id, "xiaohongshu")
    assert record is not None
    from clipforge.db import update_publish_record

    update_publish_record(int(record["id"]), status="RUNNING", attempts=1)

    isolated_settings.publish_platforms = "douyin"
    final = PublishCoordinator(publisher=MockPublisher(), sleep_func=lambda _s: None).publish_job(
        job_id
    )

    assert final == "COMPLETED"
    record = get_publish_record_for_platform(job_id, "xiaohongshu")
    assert record is not None
    assert record["status"] == "FAILED"
    assert record["attempts"] == 1
    assert "人工确认" in str(record["error_message"])
    assert not (
        get_settings().jobs_dir / job_id / "output" / "publish_mock" / "xiaohongshu.json"
    ).exists()


def test_disabled_platform_success_still_counts_toward_partial_completion(
    isolated_settings,
) -> None:
    class DouyinFailPublisher(MockPublisher):
        def publish(self, payload: PublishPayload, platform: str) -> PublishResult:
            if platform == "douyin":
                return PublishResult(platform="douyin", status="FAILED", message="douyin failed")
            return super().publish(payload, platform)

    isolated_settings.publish_platforms = "douyin,xiaohongshu"
    job_id = make_rendered_job()
    ensure_publish_records(job_id, ["douyin", "xiaohongshu"], "draft")
    xhs = get_publish_record_for_platform(job_id, "xiaohongshu")
    assert xhs is not None
    from clipforge.db import update_publish_record

    update_publish_record(int(xhs["id"]), status="DRAFT_SAVED", attempts=1)

    isolated_settings.publish_platforms = "douyin"
    final = PublishCoordinator(
        publisher=DouyinFailPublisher(), sleep_func=lambda _seconds: None
    ).publish_job(job_id)

    assert final == "PARTIAL_PUBLISHED"


def test_device_status_snapshot_and_black_screen_wake(monkeypatch) -> None:
    device = ADBDevice("serial-1")
    calls: list[list[str]] = []

    def fake_adb(args: list[str], timeout: int = 30) -> str:
        calls.append(args)
        if args[0] == "get-state":
            return "device\n"
        if args == ["shell", "getprop", "ro.product.model"]:
            return "Xiaomi 14\n"
        if args == ["shell", "dumpsys", "battery"]:
            return "level: 67\n"
        if args == ["shell", "dumpsys", "power"]:
            return "mWakefulness=Asleep\nDisplay Power: state=OFF\n"
        return "ok\n"

    monkeypatch.setattr(device, "adb", fake_adb)
    snapshot = device.status_snapshot()

    assert snapshot["online"] is True
    assert snapshot["model"] == "Xiaomi 14"
    assert snapshot["battery"] == 67
    assert snapshot["screen_on"] is False

    device.wake()
    assert ["shell", "input", "keyevent", "KEYCODE_WAKEUP"] in calls
    assert ["shell", "wm", "dismiss-keyguard"] in calls


def test_platform_flow_reports_realtime_progress_steps() -> None:
    job_id = make_rendered_job()
    progress: list[str] = []

    publish_douyin(payload_for(job_id), FakeDevice(), progress_callback=progress.append)

    assert "打开 App" in progress
    assert "刷新相册" in progress
    assert "填写文案" in progress
    assert "保存草稿" in progress


def test_mock_publish_records_include_final_progress_step() -> None:
    job_id = make_rendered_job()
    final = PublishCoordinator(publisher=MockPublisher()).publish_job(job_id)

    assert final == "COMPLETED"
    record = get_publish_record_for_platform(job_id, "douyin")
    assert record is not None
    assert record["progress_step"] == "已存草稿"


def test_longform_payload_uses_horizontal_video_platform_cover_and_generated_copy() -> None:
    job_id = make_longform_rendered_job()
    publisher = PublishCoordinator()

    douyin_payload = publisher._payload(job_id, "direct", "douyin")
    assert douyin_payload.video_path.name == "video_16x9.mp4"
    assert douyin_payload.pipeline_type == "longform"
    assert douyin_payload.cover_path.name == "cover_9x16.jpg"
    assert "白莲花度假村 第三季第一集" in douyin_payload.storyboard.douyin_caption
    assert douyin_payload.storyboard.xhs_title == "第三季第一集 | 枪声前的入住日"

    xhs_payload = publisher._payload(job_id, "direct", "xiaohongshu")
    assert xhs_payload.cover_path.name == "cover_3x4.jpg"

    (get_settings().jobs_dir / job_id / "output" / "cover_3x4.jpg").unlink()
    (get_settings().jobs_dir / job_id / "output" / "cover_16x9.jpg").write_bytes(b"cover169")
    fallback_payload = publisher._payload(job_id, "direct", "xiaohongshu")
    assert fallback_payload.cover_path.name == "cover_16x9.jpg"


def test_douyin_longform_flow_sets_cover_title_body_and_direct_confirmation() -> None:
    job_id = make_longform_rendered_job()
    payload = PublishCoordinator()._payload(job_id, "direct", "douyin")

    class CoverNextDevice(FakeDevice):
        def element_exists(self, selector: dict[str, Any], timeout: float = 1.0) -> bool:
            if selector.get("text") == "保存":
                return False
            return super().element_exists(selector, timeout)

    device = CoverNextDevice(existing_texts={"内容由AI生成"})
    progress: list[str] = []

    publish_douyin(payload, device, progress_callback=progress.append)

    input_texts = [text for _selector, text in device.inputs]
    assert payload.storyboard.xhs_title in input_texts
    assert any("#白莲花度假村" in text for text in input_texts)
    assert (0.166, 0.175) in device.taps
    assert (0.875, 0.044) in device.taps
    pushed_names = [remote_name for _path, remote_name in device.pushed]
    assert f"clipforge_{job_id}_cover.jpg" in pushed_names
    clicked_texts = [
        str(selector.get("text") or selector.get("description") or "") for selector in device.clicks
    ]
    assert "编辑封面" in clicked_texts
    assert "保存" not in clicked_texts
    assert clicked_texts.count("下一步") >= 2
    assert "添加自主声明" in clicked_texts
    assert "内容为转载信息" in clicked_texts
    assert "内容取材站外" in clicked_texts
    assert clicked_texts.index("内容取材站外") < clicked_texts.index("发作品")
    assert "内容由AI生成" in clicked_texts
    assert clicked_texts.count("发作品") == 2
    assert "上传竖版封面" in progress
    assert "添加转载信息站外声明" in progress
    assert "确认发布" in progress


def test_douyin_cover_confirm_uses_fixed_top_right_tap() -> None:
    job_id = make_longform_rendered_job()
    payload = PublishCoordinator()._payload(job_id, "direct", "douyin")
    device = FakeDevice(existing_texts={"内容由AI生成"})

    publish_douyin(payload, device)

    assert (0.875, 0.044) in device.taps


def test_douyin_cover_confirm_retries_until_publish_page_is_visible(monkeypatch) -> None:
    monkeypatch.setattr("clipforge.publish.platforms.douyin.time.sleep", lambda _seconds: None)
    job_id = make_longform_rendered_job()
    payload = PublishCoordinator()._payload(job_id, "direct", "douyin")

    class HiddenPublishPageDevice(FakeDevice):
        def text_exists(self, text: str, timeout: float = 1.0) -> bool:
            return text == "内容为转载信息 · 站外"

    device = HiddenPublishPageDevice(existing_texts={"内容由AI生成"})
    publish_douyin(payload, device)

    assert device.taps.count((0.875, 0.044)) == 3


def test_douyin_direct_publish_fails_when_submit_button_remains() -> None:
    import pytest

    job_id = make_longform_rendered_job()
    payload = PublishCoordinator()._payload(job_id, "direct", "douyin")
    device = FakeDevice(existing_texts={"发作品"})

    with pytest.raises(RuntimeError, match="未能确认作品已提交"):
        publish_douyin(payload, device)


def test_longform_publish_copy_accepts_chinese_episode_label() -> None:
    from clipforge.publish.longform import _series_and_episode

    assert _series_and_episode("白莲花度假村 第三季第一集") == ("白莲花度假村", "第三季第一集")
