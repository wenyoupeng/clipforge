import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from datetime import time as dt_time
from secrets import SystemRandom
from typing import Any, Literal

from clipforge.config import get_settings
from clipforge.db import (
    SUCCESSFUL_PUBLISH_STATUSES,
    count_publish_success_today,
    ensure_publish_records,
    get_publish_record_for_platform,
    latest_publish_activity,
    list_jobs,
    list_publish_records,
    require_job,
    reset_publish_record,
    update_job_status,
    update_publish_record,
)
from clipforge.notify import notify_failure, notify_publish_completed, notify_risk
from clipforge.pipeline.curiosity import build_curiosity_storyboard
from clipforge.publish.base import BasePublisher, PublishPayload, UiDevice
from clipforge.publish.device import ADBDevice
from clipforge.publish.longform import build_longform_storyboard
from clipforge.publish.mock import MockPublisher
from clipforge.publish.platforms.common import PopupRiskAbort, ProgressCallback
from clipforge.publish.platforms.douyin import publish_douyin
from clipforge.publish.platforms.kuaishou import publish_kuaishou
from clipforge.publish.platforms.xiaohongshu import publish_xiaohongshu
from clipforge.publish.series_schedule import parse_longform_episode
from clipforge.schemas import PublishResult, as_platform, load_storyboard

logger = logging.getLogger(__name__)

PLATFORM_NAMES = {
    "douyin": "抖音",
    "kuaishou": "快手",
    "xiaohongshu": "小红书",
}


class ADBPlatformPublisher(BasePublisher):
    def __init__(self, device_factory: Callable[[], UiDevice] | None = None) -> None:
        self.device_factory = device_factory or ADBDevice
        self.progress_callback: ProgressCallback = None

    def set_progress_callback(self, callback: ProgressCallback) -> None:
        self.progress_callback = callback

    def _progress(self, label: str) -> None:
        if self.progress_callback is not None:
            self.progress_callback(label)

    @staticmethod
    def _capture_failure_screenshot(device: UiDevice, job_id: str, platform: str) -> str | None:
        relative = f"publish_screenshots/{platform}_failure.png"
        target = get_settings().jobs_dir / job_id / relative
        try:
            device.screenshot(target)
        except Exception:
            return None
        return relative

    def publish(self, payload: PublishPayload, platform: str) -> PublishResult:
        platform_name = as_platform(platform)
        device = self.device_factory()
        risk_result: PublishResult | None = None
        failure_result: PublishResult | None = None
        try:
            self._progress("唤醒并体检设备")
            device.ensure_ready()
            self._progress("推片中")
            device.push_media(payload.video_path, f"clipforge_{payload.job_id}.mp4")
            self._progress("重新唤醒设备")
            device.ensure_ready()
            self._progress("刷新相册")
            if platform == "douyin":
                publish_douyin(payload, device, progress_callback=self.progress_callback)
            elif platform == "kuaishou":
                publish_kuaishou(payload, device, progress_callback=self.progress_callback)
            elif platform == "xiaohongshu":
                publish_xiaohongshu(payload, device, progress_callback=self.progress_callback)
            else:
                raise ValueError(f"未知发布平台: {platform}")
        except PopupRiskAbort as exc:
            risk_result = PublishResult(
                platform=platform_name,
                status="ABORTED_RISK",
                message=str(exc),
                screenshot_path=exc.action.screenshot_path,
            )
        except Exception as exc:
            screenshot_path = self._capture_failure_screenshot(device, payload.job_id, platform)
            failure_result = PublishResult(
                platform=platform_name,
                status="FAILED",
                message=str(exc),
                screenshot_path=screenshot_path,
            )

        try:
            device.cleanup_old_files(days=3)
        except Exception as exc:
            logger.warning("phone cleanup failed for %s/%s: %s", payload.job_id, platform, exc)
        try:
            self._progress("锁定手机屏幕")
            device.lock_screen()
        except Exception as exc:
            logger.warning("phone lock screen failed for %s/%s: %s", payload.job_id, platform, exc)

        if risk_result is not None:
            return risk_result
        if failure_result is not None:
            return failure_result
        status: Literal["DRAFT_SAVED", "PUBLISHED"] = (
            "DRAFT_SAVED" if payload.mode == "draft" else "PUBLISHED"
        )
        return PublishResult(
            platform=platform_name,
            status=status,
            message=f"{PLATFORM_NAMES.get(platform, platform)}流程完成",
        )


def _parse_time(value: str) -> dt_time:
    hour, minute = value.split(":", 1)
    return dt_time(int(hour), int(minute))


def _in_window(now: datetime, start: str, end: str) -> bool:
    current = now.time()
    start_time = _parse_time(start)
    end_time = _parse_time(end)
    if start_time <= end_time:
        return start_time <= current <= end_time
    return current >= start_time or current <= end_time


def _next_window(now: datetime, start: str) -> datetime:
    start_time = _parse_time(start)
    candidate = now.replace(hour=start_time.hour, minute=start_time.minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


class PublishCoordinator:
    def __init__(
        self,
        *,
        publisher: BasePublisher | None = None,
        now_func: Callable[[], datetime] | None = None,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        settings = get_settings()
        self.settings = settings
        self.publisher = publisher or (
            MockPublisher() if settings.publisher_type == "mock" else ADBPlatformPublisher()
        )
        self.now_func = now_func or (lambda: datetime.now().astimezone())
        self.sleep_func = sleep_func

    def _automatic_platforms(self, job_id: str) -> list[str]:
        platforms = list(self.settings.enabled_publish_platforms)
        job = require_job(job_id)
        if (
            self.settings.series_hourly_publish_episode_count > 0
            and str(job.get("pipeline_type") or "short") == "longform"
        ):
            for platform in self.settings.enabled_series_hourly_publish_platforms:
                if platform not in platforms:
                    platforms.append(platform)
        return platforms

    def _window_allows(self, record: dict[str, object], now: datetime) -> bool:
        mode = str(record["mode"])
        strict = mode == "direct" or not self.settings.publish_draft_ignore_window
        if not strict:
            return True
        return _in_window(now, self.settings.publish_window_start, self.settings.publish_window_end)

    def _cooldown_remaining(self, now: datetime) -> float:
        minimum = self.settings.publish_cooldown_min_sec
        maximum = max(minimum, self.settings.publish_cooldown_max_sec)
        if maximum <= 0:
            return 0.0
        latest = latest_publish_activity()
        if latest is None:
            return 0.0
        updated = _parse_iso(str(latest["updated_at"]))
        if updated is None:
            return 0.0
        target = SystemRandom().uniform(minimum, maximum)
        return max(0.0, target - (now - updated).total_seconds())

    def _window_or_cooldown_iso(self, now: datetime) -> str:
        window_start = _next_window(now, self.settings.publish_window_start)
        cooldown_due = now + timedelta(seconds=self._cooldown_remaining(now))
        return max(window_start, cooldown_due).isoformat()

    def _payload(self, job_id: str, mode: str, platform: str) -> PublishPayload:
        job_dir = self.settings.jobs_dir / job_id
        job = require_job(job_id)
        pipeline_type = str(job.get("pipeline_type") or "short")
        if pipeline_type in {"longform", "curiosity"}:
            cover_name = "cover_3x4.jpg" if platform == "xiaohongshu" else "cover_9x16.jpg"
            cover_path = job_dir / "output" / cover_name
            if not cover_path.exists():
                cover_path = job_dir / "output" / "cover_16x9.jpg"
            storyboard = (
                build_curiosity_storyboard(job_dir)
                if pipeline_type == "curiosity"
                else build_longform_storyboard(job_dir)
            )
            return PublishPayload(
                job_id=job_id,
                video_path=job_dir / "output" / "video_16x9.mp4",
                cover_path=cover_path,
                storyboard=storyboard,
                mode=mode,
                pipeline_type=pipeline_type,
            )
        return PublishPayload(
            job_id=job_id,
            video_path=job_dir / "output" / "video_9x16.mp4",
            cover_path=job_dir / "output" / "cover_3x4.jpg",
            storyboard=load_storyboard(job_dir / "storyboard.json"),
            mode=mode,
            pipeline_type=pipeline_type,
        )

    @staticmethod
    def _reset_failed_platform(job_id: str, platform: str) -> None:
        for existing in list_publish_records(job_id):
            if str(existing["platform"]) == platform and str(existing["status"]) == "FAILED":
                reset_publish_record(int(existing["id"]))

    def _schedule_gate(self, record: dict[str, Any], now: datetime) -> tuple[bool, bool]:
        scheduled_after = record.get("scheduled_after")
        if not scheduled_after:
            return False, False
        scheduled = _parse_iso(str(scheduled_after))
        if scheduled is not None and scheduled > now:
            return True, False
        return False, False

    def _series_episode_block_until(
        self, job_id: str, platform: str, now: datetime
    ) -> datetime | None:
        job = require_job(job_id)
        parsed = parse_longform_episode(job)
        if parsed is None:
            return None
        series_key, season, episode = parsed
        if episode <= 1:
            return None
        previous_job: dict[str, Any] | None = None
        for candidate in list_jobs(limit=1000):
            candidate_parsed = parse_longform_episode(candidate)
            if candidate_parsed == (series_key, season, episode - 1):
                previous_job = candidate
                break
        if previous_job is None:
            return now + timedelta(hours=1)
        previous_record = get_publish_record_for_platform(str(previous_job["id"]), platform)
        if previous_record is None:
            return now + timedelta(hours=1)
        if str(previous_record["status"]) == "PUBLISHED":
            previous_updated = _parse_iso(str(previous_record["updated_at"]))
            if previous_updated is None:
                return None
            next_due = previous_updated + timedelta(hours=1)
            return next_due if next_due > now else None
        if (
            str(previous_record["status"]) == "DRAFT_SAVED"
            and str(previous_record.get("request_source", "auto")) == "manual"
        ):
            return None
        return now + timedelta(hours=1)

    def _process_record(self, job_id: str, record: dict[str, Any]) -> None:
        platform = str(record["platform"])
        status = str(record["status"])
        if status == "RUNNING":
            message = "发布进程中断,需人工确认手机状态后重试"
            update_publish_record(int(record["id"]), status="FAILED", error_message=message)
            notify_failure(job_id, f"publish_{platform}", message)
            return
        if status != "PENDING":
            return
        now = self.now_func()
        waiting, deferral_served = self._schedule_gate(record, now)
        if waiting:
            return
        series_block_until = (
            self._series_episode_block_until(job_id, platform, now)
            if str(record.get("request_source", "auto")) == "series"
            else None
        )
        if series_block_until is not None:
            update_publish_record(
                int(record["id"]),
                scheduled_after=series_block_until.isoformat(),
                progress_step="等待上一集发布成功",
            )
            return
        if not self._window_allows(record, now):
            scheduled_iso = self._window_or_cooldown_iso(now)
            update_publish_record(int(record["id"]), scheduled_after=scheduled_iso)
            return
        if count_publish_success_today(platform) >= self.settings.daily_publish_limit_per_platform:
            update_publish_record(
                int(record["id"]),
                error_message="已达到今日平台发布上限",
                scheduled_after=self._window_or_cooldown_iso(now),
            )
            return
        if not deferral_served:
            remaining = self._cooldown_remaining(now)
            if remaining > 0:
                scheduled_iso = (now + timedelta(seconds=remaining)).isoformat()
                update_publish_record(int(record["id"]), scheduled_after=scheduled_iso)
                return
        now = self.now_func()
        if not self._window_allows(record, now):
            scheduled_iso = self._window_or_cooldown_iso(now)
            update_publish_record(int(record["id"]), scheduled_after=scheduled_iso)
            return
        self._execute_record(job_id, record, platform)

    def _execute_record(self, job_id: str, record: dict[str, Any], platform: str) -> None:
        attempts = int(record["attempts"]) + 1
        update_publish_record(
            int(record["id"]), status="RUNNING", attempts=attempts, progress_step="准备发布"
        )

        def update_progress(label: str) -> None:
            update_publish_record(int(record["id"]), progress_step=label)

        try:
            payload = self._payload(job_id, str(record["mode"]), platform)
            setter = getattr(self.publisher, "set_progress_callback", None)
            if callable(setter):
                setter(update_progress)
            result = self.publisher.publish(payload, platform)
        except Exception as exc:
            result = PublishResult(
                platform=as_platform(platform), status="FAILED", message=str(exc)
            )
        update_publish_record(
            int(record["id"]),
            status=result.status,
            attempts=attempts,
            screenshot_path=result.screenshot_path,
            error_message=(result.message if result.status in {"FAILED", "ABORTED_RISK"} else None),
            scheduled_after=None,
            progress_step=(
                "异常中止"
                if result.status in {"FAILED", "ABORTED_RISK"}
                else ("已存草稿" if result.status == "DRAFT_SAVED" else "已发布")
            ),
        )
        if result.status == "ABORTED_RISK":
            notify_risk(job_id, platform, result.message, result.screenshot_path)
        elif result.status == "FAILED":
            notify_failure(job_id, f"publish_{platform}", result.message)

    def publish_job(self, job_id: str, only_platform: str | None = None) -> str:
        platforms = self._automatic_platforms(job_id)
        existing_records = list_publish_records(job_id)
        if only_platform is not None:
            platforms = [only_platform]
            if get_publish_record_for_platform(job_id, only_platform) is None:
                ensure_publish_records(job_id, platforms, self.settings.publish_mode)
        else:
            has_automatic_batch = any(
                str(record.get("request_source", "auto")) == "auto" for record in existing_records
            )
            if not existing_records or has_automatic_batch:
                ensure_publish_records(job_id, platforms, self.settings.publish_mode)
        if only_platform is None:
            for record in list_publish_records(job_id):
                platform = str(record["platform"])
                if (
                    str(record.get("request_source", "auto")) in {"manual", "series"}
                    and platform not in platforms
                ):
                    platforms.append(platform)
        else:
            self._reset_failed_platform(job_id, only_platform)
        for record in list_publish_records(job_id):
            if str(record["platform"]) in platforms or str(record["status"]) == "RUNNING":
                self._process_record(job_id, record)
        return self._finalize_if_complete(job_id)

    def _active_records(self, job_id: str) -> list[dict[str, Any]]:
        automatic = set(self._automatic_platforms(job_id))
        return [
            record
            for record in list_publish_records(job_id)
            if str(record["platform"]) in automatic
            or str(record.get("request_source", "auto")) in {"manual", "series"}
            or str(record["status"]) in SUCCESSFUL_PUBLISH_STATUSES
        ]

    def _finalize_if_complete(self, job_id: str) -> str:
        records = self._active_records(job_id)
        if not records:
            return "RENDERED"
        statuses = [str(record["status"]) for record in records]
        if any(status in {"PENDING", "RUNNING"} for status in statuses):
            return "PUBLISHING"
        successes = sum(status in {"DRAFT_SAVED", "PUBLISHED"} for status in statuses)
        if successes == len(statuses):
            final_status = "COMPLETED"
        elif successes > 0:
            final_status = "PARTIAL_PUBLISHED"
        else:
            final_status = "FAILED"
        lines = [
            f"{PLATFORM_NAMES.get(str(record['platform']), record['platform'])}: {record['status']}"
            for record in records
        ]
        error_lines = [
            f"{record['platform']}: {record['error_message'] or record['status']}"
            for record in records
            if str(record["status"]) in {"FAILED", "ABORTED_RISK"}
        ]
        update_job_status(
            job_id,
            final_status,
            failed_step="PUBLISHING" if final_status == "FAILED" else None,
            error_message="; ".join(error_lines) if error_lines else None,
        )
        if final_status in {"COMPLETED", "PARTIAL_PUBLISHED"}:
            notify_publish_completed(job_id, lines)
        return final_status
