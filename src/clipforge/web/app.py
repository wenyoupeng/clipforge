import base64
import secrets
import shutil
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from clipforge.config import get_settings
from clipforge.content_directions import CONTENT_DIRECTIONS, content_direction_label
from clipforge.db import (
    count_auto_enqueued_today,
    count_publish_today,
    create_content_test,
    create_job,
    create_watch_source,
    delete_watch_source,
    enqueue_series_download,
    ensure_publish_records,
    get_job,
    get_publish_record_for_platform,
    get_watch_source,
    init_db,
    is_content_test_job,
    list_agent_logs,
    list_candidates,
    list_content_tests,
    list_jobs,
    list_jobs_by_status,
    list_publish_records,
    list_series_download_batch,
    list_series_downloads,
    list_watch_sources,
    mark_publish_record_manual,
    parse_iso_datetime,
    prepare_retry,
    prioritize_series_download_batch,
    requeue_series_download,
    require_candidate,
    require_job,
    require_series_download,
    reset_publish_record,
    set_content_test_winner,
    set_watch_source_enabled,
    update_candidate,
    update_job_status,
    update_watch_source,
)
from clipforge.episodes import chinese_episode_label
from clipforge.integrations import (
    FEISHU_WEBHOOK_KEY,
    feishu_config_status,
    validate_feishu_webhook_url,
    write_integration_value,
)
from clipforge.model_config import (
    ACCEPTANCE_MODEL_KEY,
    FALLBACK_MODEL_KEY,
    TEXT_MODEL_KEY,
    VISION_MODEL_KEY,
    model_config_status,
    validate_model_name,
)
from clipforge.notify import notify_feishu_test
from clipforge.pipeline.curiosity import CURIOSITY_TOPICS, load_curiosity_script
from clipforge.pipeline.discover import (
    RECOMMENDED_SOURCES,
    enqueue_candidate,
    import_recommended_sources,
    process_source,
    run_discovery_once,
    test_source_connectivity,
)
from clipforge.pipeline.longform import ensure_longform_translations, load_longform_plan
from clipforge.pipeline.longform_acceptance import (
    LongformAcceptance,
    accept_longform_plan,
    dump_longform_acceptance,
    load_longform_acceptance,
)
from clipforge.pipeline.series_download import parse_episode_ranges
from clipforge.pipeline.tts import regenerate_single_line_tts
from clipforge.pipeline.validator import validate_storyboard_timing
from clipforge.publish.device import ADBDevice
from clipforge.scheduler import EDITING_PRIORITY_STATUSES, ClipForgeScheduler
from clipforge.schemas import Storyboard, dump_storyboard, load_shots, load_storyboard
from clipforge.series_import import find_series_download_jobs, import_series_download_jobs
from clipforge.series_worker import SeriesDownloadWorker, series_download_window_open
from clipforge.tmdb import search_media, tv_series_episode_plan

TEMPLATE_DIR = Path(__file__).parent / "templates"
REVIEW_EDIT_LOCK = threading.Lock()
PLATFORM_NAMES = {"douyin": "抖音", "kuaishou": "快手", "xiaohongshu": "小红书"}
JOB_STATUS_LABELS = {
    "QUEUED": "排队等待",
    "INGESTED": "素材已下载",
    "SHOTS_READY": "镜头已切好",
    "SCRIPT_READY": "文案已生成",
    "TTS_READY": "配音已完成",
    "WAIT_REVIEW": "等待审片",
    "RENDERING": "渲染中",
    "RENDERED": "成片已完成",
    "PUBLISHING": "发布中",
    "COMPLETED": "已完成",
    "PARTIAL_PUBLISHED": "部分平台完成",
    "FAILED": "失败",
}
CANDIDATE_STATUS_LABELS = {
    "NEW": "新候选",
    "QUEUED": "已入队",
    "IGNORED": "已忽略",
    "FILTERED": "已过滤",
}
SERIES_STATUS_LABELS = {
    "QUEUED": "排队中",
    "RUNNING": "下载中",
    "COMPLETED": "已完成",
    "FAILED": "失败",
}
PUBLISH_STATUS_LABELS = {
    "PENDING": "等待发布",
    "RUNNING": "发布中",
    "DRAFT_SAVED": "已存草稿",
    "PUBLISHED": "已发布",
    "FAILED": "发布失败",
    "ABORTED_RISK": "风控中止",
}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def is_horizontal_job(job: dict[str, Any]) -> bool:
    return str(job.get("pipeline_type") or "short") in {"longform", "curiosity"}


def status_label(value: object) -> str:
    text = str(value or "")
    return JOB_STATUS_LABELS.get(text, text or "未知")


def candidate_status_label(value: object) -> str:
    text = str(value or "")
    return CANDIDATE_STATUS_LABELS.get(text, text or "未知")


def series_status_label(value: object) -> str:
    text = str(value or "")
    return SERIES_STATUS_LABELS.get(text, text or "未知")


def publish_status_label(value: object) -> str:
    text = str(value or "")
    return PUBLISH_STATUS_LABELS.get(text, text or "未知")


def direction_label(value: object) -> str:
    return content_direction_label(str(value or ""))


def short_datetime(value: object) -> str:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    now = datetime.now().astimezone()
    local = parsed.astimezone() if parsed.tzinfo else parsed.replace(tzinfo=now.tzinfo)
    if local.date() == now.date():
        return local.strftime("今天 %H:%M")
    if local.year == now.year:
        return local.strftime("%m-%d %H:%M")
    return local.strftime("%Y-%m-%d %H:%M")


def is_cross_site_write(request: Request) -> bool:
    if request.method.upper() not in WRITE_METHODS:
        return False
    host = request.headers.get("host", "").lower()
    origin = request.headers.get("origin", "")
    fetch_site = request.headers.get("sec-fetch-site", "").lower()
    if fetch_site == "same-origin":
        return False
    if fetch_site in {"cross-site", "same-site"}:
        return True
    if origin:
        origin_host = urlsplit(origin).netloc.lower()
        if host and origin_host and origin_host != host:
            return True
    return False


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def _templates(request: Request) -> Jinja2Templates:
    return request.app.state.templates


def _worker(request: Request) -> ClipForgeScheduler:
    return request.app.state.worker


def system_health() -> dict[str, Any]:
    settings = get_settings()
    adb: dict[str, Any] = {
        "type": settings.publisher_type,
        "online": None,
        "battery": None,
        "model": "",
        "screen_on": None,
        "serial": settings.adb_serial,
    }
    if settings.publisher_type == "adb" and settings.adb_serial:
        adb.update(ADBDevice().status_snapshot())
    usage = shutil.disk_usage(settings.data_dir)
    gateway_online: bool | None = None
    if settings.llm_provider == "openai_compat" and settings.llm_api_key:
        try:
            response = httpx.get(
                f"{settings.llm_base_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                timeout=2,
                trust_env=False,
            )
            gateway_online = response.status_code < 400
        except httpx.HTTPError:
            gateway_online = False
    return {
        "gateway": {
            "provider": settings.llm_provider,
            "configured": settings.llm_provider == "mock" or bool(settings.llm_api_key),
            "online": gateway_online,
            "base_url": settings.llm_base_url,
        },
        "adb": adb,
        "quota": {
            "auto_jobs": count_auto_enqueued_today(),
            "auto_job_limit": settings.daily_auto_job_limit,
            "published": count_publish_today(),
            "publish_by_platform": {
                platform: count_publish_today(platform)
                for platform in settings.enabled_publish_platforms
            },
            "publish_limit_per_platform": settings.daily_publish_limit_per_platform,
        },
        "policy": {
            "automation_paused": settings.automation_paused,
            "discover_auto_enqueue": settings.discover_auto_enqueue,
            "auto_approve_green": settings.auto_approve_green,
            "publish_mode": settings.publish_mode,
            "publisher_type": settings.publisher_type,
            "publisher_type_label": "真实手机" if settings.publisher_type == "adb" else "模拟模式",
        },
        "phone_screen_url": settings.effective_phone_screen_url,
        "disk": {
            "total_gb": round(usage.total / 1024**3, 1),
            "used_gb": round(usage.used / 1024**3, 1),
            "free_gb": round(usage.free / 1024**3, 1),
        },
    }


ACTIVE_WORKFLOW_STATUSES = {
    "QUEUED",
    "INGESTED",
    "SHOTS_READY",
    "SCRIPT_READY",
    "TTS_READY",
    "RENDERING",
}
ATTENTION_PRIORITY = {
    "FAILED": 0,
    "WAIT_REVIEW": 1,
    "RENDERED": 2,
    "PUBLISHING": 3,
    "PARTIAL_PUBLISHED": 4,
}


def _tracked_workflow_jobs() -> list[dict[str, Any]]:
    tracked_jobs: list[dict[str, Any]] = []
    for status in sorted(ACTIVE_WORKFLOW_STATUSES | set(ATTENTION_PRIORITY)):
        tracked_jobs.extend(list_jobs_by_status(status))
    return tracked_jobs


def _attention_jobs(tracked_jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = sorted(
        (job for job in tracked_jobs if str(job["status"]) in ATTENTION_PRIORITY),
        key=lambda job: str(job["created_at"]),
        reverse=True,
    )
    priority_ordered = sorted(candidates, key=lambda job: ATTENTION_PRIORITY[str(job["status"])])
    by_status: dict[str, list[dict[str, Any]]] = {}
    for job in priority_ordered:
        by_status.setdefault(str(job["status"]), []).append(job)
    selected = []
    for status in sorted(ATTENTION_PRIORITY, key=lambda item: ATTENTION_PRIORITY[item]):
        if by_status.get(status):
            selected.append(by_status[status][0])
    selected_ids = {str(job["id"]) for job in selected}
    for job in priority_ordered:
        if len(selected) >= 5:
            break
        if str(job["id"]) not in selected_ids:
            selected.append(job)
            selected_ids.add(str(job["id"]))
    return selected


def index_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    publish_by_job: dict[str, list[dict[str, Any]]] = {}
    for record in list_publish_records():
        publish_by_job.setdefault(str(record["job_id"]), []).append(record)
    jobs = list_jobs()
    media_by_job = {}
    for job in jobs:
        job_dir = settings.jobs_dir / str(job["id"])
        horizontal = is_horizontal_job(job)
        video_name = "video_16x9.mp4" if horizontal else "video_9x16.mp4"
        cover_name = "cover_16x9.jpg" if horizontal else "cover_3x4.jpg"
        media_by_job[str(job["id"])] = {
            "is_longform": horizontal,
            "video_name": video_name,
            "cover_name": cover_name,
            "has_video": (job_dir / "output" / video_name).exists(),
            "has_cover": (job_dir / "output" / cover_name).exists(),
        }
    tracked_jobs = _tracked_workflow_jobs()
    workflow_counts = {
        "making": sum(1 for job in tracked_jobs if str(job["status"]) in ACTIVE_WORKFLOW_STATUSES),
        "review": sum(1 for job in tracked_jobs if str(job["status"]) == "WAIT_REVIEW"),
        "ready": sum(
            1 for job in tracked_jobs if str(job["status"]) in {"RENDERED", "PARTIAL_PUBLISHED"}
        ),
        "publishing": sum(1 for job in tracked_jobs if str(job["status"]) == "PUBLISHING"),
    }
    attention_jobs = _attention_jobs(tracked_jobs)
    action_by_job = {}
    for job in [*jobs, *tracked_jobs]:
        status = str(job["status"])
        if status == "FAILED":
            action = "看失败原因"
        elif status == "WAIT_REVIEW":
            action = "去审片"
            if str(job.get("pipeline_type") or "short") in {"longform", "curiosity"}:
                job_dir = settings.jobs_dir / str(job["id"])
                report = optional_longform_acceptance(job_dir) or optional_curiosity_acceptance(
                    job_dir
                )
                if report is not None and not report.green:
                    action = "处理验收红灯"
        elif status in {"RENDERED", "PARTIAL_PUBLISHED"}:
            action = "看成品/发布"
        elif status == "PUBLISHING":
            action = "看发布进度"
        elif status == "COMPLETED":
            action = "回看成品"
        else:
            action = "查看进度"
        action_by_job[str(job["id"])] = action
    return _templates(request).TemplateResponse(
        request,
        "index.html",
        {
            "jobs": jobs,
            "media_by_job": media_by_job,
            "health": system_health(),
            "publish_by_job": publish_by_job,
            "platform_names": PLATFORM_NAMES,
            "workflow_counts": workflow_counts,
            "attention_jobs": attention_jobs,
            "action_by_job": action_by_job,
            "nav_active": "jobs",
        },
    )


def submit_url(
    request: Request,
    video_url: Annotated[str, Form(...)],
    title: Annotated[str, Form()] = "",
) -> RedirectResponse:
    if not video_url.strip().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="请输入有效视频链接")
    job_id = create_job("url", video_url.strip(), title.strip())
    _worker(request).submit(job_id)
    return _redirect("/")


async def submit_upload(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    title: Annotated[str, Form()] = "",
) -> RedirectResponse:
    settings = get_settings()
    filename = file.filename or "upload.mp4"
    if not filename.lower().endswith(".mp4"):
        raise HTTPException(status_code=400, detail="只支持 MP4 文件")
    upload_dir = settings.data_dir / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    upload_path = upload_dir / f"{uuid.uuid4().hex}.mp4"
    max_bytes = settings.max_upload_mb * 1024 * 1024
    total_bytes = 0
    try:
        with upload_path.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"文件超过 {settings.max_upload_mb}MB 上传上限",
                    )
                output.write(chunk)
    except Exception:
        upload_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    if total_bytes == 0:
        upload_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="上传文件为空")
    job_id = create_job("upload", str(upload_path), title.strip() or filename)
    _worker(request).submit(job_id)
    return _redirect("/")


def api_jobs() -> list[dict[str, Any]]:
    return list_jobs()


def discover_page(request: Request) -> HTMLResponse:
    return _templates(request).TemplateResponse(
        request,
        "discover.html",
        {
            "sources": list_watch_sources(),
            "candidates": list_candidates(),
            "health": system_health(),
            "discovery_status": _worker(request).discovery_status(),
            "recommended_sources": RECOMMENDED_SOURCES,
            "publish_mode": get_settings().publish_mode,
            "nav_active": "discover",
        },
    )


def add_watch_source(
    name: Annotated[str, Form(...)],
    source_type: Annotated[str, Form(...)],
    url: Annotated[str, Form(...)],
    category_tag: Annotated[str, Form()] = "",
) -> RedirectResponse:
    try:
        create_watch_source(name.strip(), source_type, url.strip(), category_tag.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _redirect("/discover")


def toggle_watch_source(source_id: int) -> RedirectResponse:
    source = get_watch_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="监控源不存在")
    set_watch_source_enabled(source_id, not bool(source["enabled"]))
    return _redirect("/discover")


def edit_watch_source(
    source_id: int,
    name: Annotated[str, Form(...)],
    source_type: Annotated[str, Form(...)],
    url: Annotated[str, Form(...)],
    category_tag: Annotated[str, Form()] = "",
) -> RedirectResponse:
    try:
        update_watch_source(
            source_id,
            name=name.strip(),
            source_type=source_type,
            url=url.strip(),
            category_tag=category_tag.strip(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="监控源不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _redirect("/discover")


def remove_watch_source(source_id: int) -> RedirectResponse:
    try:
        delete_watch_source(source_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="监控源不存在") from exc
    return _redirect("/discover")


def import_recommended_sources_endpoint() -> RedirectResponse:
    import_recommended_sources()
    return _redirect("/discover")


def test_watch_source_endpoint(source_id: int) -> RedirectResponse:
    source = get_watch_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="监控源不存在")
    test_source_connectivity(source)
    return _redirect("/discover")


def run_watch_source_endpoint(request: Request, source_id: int) -> RedirectResponse:
    source = get_watch_source(source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="监控源不存在")
    try:
        process_source(source)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"抓取失败: {exc}") from exc
    _worker(request).requeue_unfinished_jobs()
    return _redirect("/discover")


def run_discovery_endpoint(request: Request) -> RedirectResponse:
    run_discovery_once()
    _worker(request).requeue_unfinished_jobs()
    return _redirect("/discover")


def make_candidate(request: Request, candidate_id: int) -> RedirectResponse:
    require_candidate(candidate_id)
    try:
        job_id = enqueue_candidate(candidate_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _worker(request).submit(job_id)
    return _redirect("/discover")


def ignore_candidate(candidate_id: int) -> RedirectResponse:
    require_candidate(candidate_id)
    update_candidate(candidate_id, status="IGNORED")
    return _redirect("/discover")


def optional_longform_acceptance(job_dir: Path) -> LongformAcceptance | None:
    path = job_dir / "longform_acceptance.json"
    if not path.exists():
        return None
    try:
        return load_longform_acceptance(path)
    except ValueError:
        return None


def optional_curiosity_acceptance(job_dir: Path) -> LongformAcceptance | None:
    path = job_dir / "curiosity_acceptance.json"
    if not path.exists():
        return None
    try:
        return load_longform_acceptance(path)
    except ValueError:
        return None


def require_publishable_longform(job_id: str, job: dict[str, Any]) -> None:
    if str(job.get("pipeline_type") or "short") != "longform":
        return
    report = optional_longform_acceptance(get_settings().jobs_dir / job_id)
    if report is not None and not report.green:
        raise HTTPException(status_code=409, detail="剧情独立验收未通过,请先重新生成或重新验收")


def review_page(request: Request, job_id: str) -> HTMLResponse:
    settings = get_settings()
    job = require_job(job_id)
    job_dir = settings.jobs_dir / job_id
    shots = load_shots(job_dir / "shots.json") if (job_dir / "shots.json").exists() else []
    storyboard = (
        load_storyboard(job_dir / "storyboard.json")
        if (job_dir / "storyboard.json").exists()
        else None
    )
    validation = None
    if shots and storyboard is not None:
        validation = validate_storyboard_timing(storyboard, shots)
    video_filename = (
        "video_16x9.mp4" if (job_dir / "output" / "video_16x9.mp4").exists() else "video_9x16.mp4"
    )
    cover_filename = (
        "cover_16x9.jpg" if (job_dir / "output" / "cover_16x9.jpg").exists() else "cover_3x4.jpg"
    )
    platform_covers = []
    for filename, label in (
        ("cover_9x16.jpg", "9:16 抖音/快手竖版封面"),
        ("cover_3x4.jpg", "3:4 小红书竖版封面"),
    ):
        if (job_dir / "output" / filename).exists():
            platform_covers.append({"filename": filename, "label": label})
    longform_plan = (
        load_longform_plan(job_dir / "longform_plan.json")
        if (job_dir / "longform_plan.json").exists()
        else None
    )
    curiosity_script = (
        load_curiosity_script(job_dir / "curiosity_script.json")
        if (job_dir / "curiosity_script.json").exists()
        else None
    )
    longform_acceptance = optional_longform_acceptance(job_dir)
    if longform_acceptance is None and (job_dir / "curiosity_acceptance.json").exists():
        try:
            longform_acceptance = load_longform_acceptance(job_dir / "curiosity_acceptance.json")
        except ValueError:
            longform_acceptance = None
    return _templates(request).TemplateResponse(
        request,
        "review.html",
        {
            "job": job,
            "job_id": job_id,
            "shots": shots,
            "storyboard": storyboard,
            "longform_plan": longform_plan,
            "curiosity_script": curiosity_script,
            "longform_acceptance": longform_acceptance,
            "validation": validation,
            "agent_logs": list_agent_logs(job_id),
            "publish_records": list_publish_records(job_id),
            "platform_names": PLATFORM_NAMES,
            "is_longform": is_horizontal_job(job),
            "video_filename": video_filename,
            "cover_filename": cover_filename,
            "platform_covers": platform_covers,
            "has_video": (job_dir / "output" / video_filename).exists(),
            "has_cover": (job_dir / "output" / cover_filename).exists(),
            "phone_screen_url": settings.effective_phone_screen_url,
            "has_raw_video": (job_dir / "raw.mp4").exists(),
            "nav_active": "jobs",
        },
    )


def retry_job_endpoint(request: Request, job_id: str) -> RedirectResponse:
    job = require_job(job_id)
    if job.get("failed_step") == "PUBLISHING":
        raise HTTPException(status_code=409, detail="发布失败请使用单平台重试按钮")
    prepare_retry(job_id)
    _worker(request).submit(job_id)
    return _redirect(f"/jobs/{job_id}")


def request_render_endpoint(request: Request, job_id: str) -> RedirectResponse:
    with REVIEW_EDIT_LOCK:
        job = require_job(job_id)
        status = str(job["status"])
        can_retry_render = status == "FAILED" and job.get("failed_step") == "RENDERING"
        if status not in {"WAIT_REVIEW", "RENDERED"} and not can_retry_render:
            raise HTTPException(status_code=409, detail="任务尚未进入人工审片阶段")
        require_publishable_longform(job_id, job)
        require_available_ab_source(job_id)
        update_job_status(job_id, "RENDERING")
        _worker(request).submit(job_id)
        return _redirect(f"/jobs/{job_id}")


def request_publish_endpoint(request: Request, job_id: str, platform: str) -> RedirectResponse:
    settings = get_settings()
    if platform not in PLATFORM_NAMES:
        raise HTTPException(status_code=404, detail="未知平台")
    job = require_job(job_id)
    allowed = {"RENDERED", "PUBLISHING", "COMPLETED", "PARTIAL_PUBLISHED", "FAILED"}
    if str(job["status"]) not in allowed:
        raise HTTPException(status_code=409, detail="任务尚未渲染完成")
    job_dir = settings.jobs_dir / job_id
    video_name = "video_16x9.mp4" if is_horizontal_job(job) else "video_9x16.mp4"
    if not (job_dir / "output" / video_name).exists():
        raise HTTPException(status_code=409, detail="成片不存在")
    require_publishable_longform(job_id, job)
    ensure_publish_records(job_id, [platform], settings.publish_mode)
    record = get_publish_record_for_platform(job_id, platform)
    if record is None:
        raise HTTPException(status_code=500, detail="发布记录创建失败")
    if str(record["status"]) in {"RUNNING", "DRAFT_SAVED", "PUBLISHED"}:
        raise HTTPException(status_code=409, detail="该平台已在执行或已成功,不能重复推送")
    mark_publish_record_manual(int(record["id"]))
    reset_publish_record(int(record["id"]))
    update_job_status(job_id, "PUBLISHING")
    _worker(request).submit(job_id, only_platform=platform)
    return _redirect(f"/jobs/{job_id}")


def publish_status_api(job_id: str) -> dict[str, Any]:
    job = require_job(job_id)
    records = []
    for record in list_publish_records(job_id):
        item = dict(record)
        item["status_label"] = publish_status_label(record["status"])
        item["platform_label"] = PLATFORM_NAMES.get(
            str(record["platform"]), str(record["platform"])
        )
        records.append(item)
    return {
        "job_status": job["status"],
        "job_status_label": status_label(job["status"]),
        "records": records,
        "phone_screen_url": get_settings().effective_phone_screen_url,
    }


def publish_all_endpoint(request: Request, job_id: str) -> RedirectResponse:
    settings = get_settings()
    job = require_job(job_id)
    allowed = {"RENDERED", "PUBLISHING", "COMPLETED", "PARTIAL_PUBLISHED", "FAILED"}
    if str(job["status"]) not in allowed:
        raise HTTPException(status_code=409, detail="任务尚未渲染完成")
    video_name = "video_16x9.mp4" if is_horizontal_job(job) else "video_9x16.mp4"
    if not (settings.jobs_dir / job_id / "output" / video_name).exists():
        raise HTTPException(status_code=409, detail="成片不存在")
    require_publishable_longform(job_id, job)
    platforms = settings.enabled_publish_platforms
    if not platforms:
        raise HTTPException(status_code=400, detail="未配置发布平台")
    ensure_publish_records(job_id, platforms, settings.publish_mode)
    for platform in platforms:
        record = get_publish_record_for_platform(job_id, platform)
        if record is None or str(record["status"]) in {"RUNNING", "DRAFT_SAVED", "PUBLISHED"}:
            continue
        mark_publish_record_manual(int(record["id"]))
        reset_publish_record(int(record["id"]))
    update_job_status(job_id, "PUBLISHING")
    _worker(request).submit(job_id)
    return _redirect(f"/jobs/{job_id}")


def rerun_longform_acceptance_endpoint(request: Request, job_id: str) -> RedirectResponse:
    job = require_job(job_id)
    if str(job.get("pipeline_type") or "short") != "longform":
        raise HTTPException(status_code=404, detail="不是长解说任务")
    job_dir = get_settings().jobs_dir / job_id
    plan_path = job_dir / "longform_plan.json"
    subtitle_path = job_dir / "raw.en.srt"
    meta_path = job_dir / "meta.json"
    if not plan_path.exists() or not subtitle_path.exists() or not meta_path.exists():
        raise HTTPException(status_code=409, detail="缺少验收所需的计划、字幕或素材元数据")
    import json

    from clipforge.pipeline.analyze import parse_srt_entries

    plan = load_longform_plan(plan_path)
    entries = parse_srt_entries(subtitle_path.read_text(encoding="utf-8", errors="replace"))
    duration = float(json.loads(meta_path.read_text(encoding="utf-8")).get("duration") or 0)
    report = accept_longform_plan(job_id, plan, duration, entries)
    dump_longform_acceptance(job_dir / "longform_acceptance.json", report)
    if report.green:
        ensure_longform_translations(job_id, job_dir, entries, plan)
    status = str(job["status"])
    if report.green and status == "WAIT_REVIEW":
        missing_audio = any(
            segment.mode == "narration" and not (job_dir / "audio" / f"{segment.id}.mp3").exists()
            for segment in plan.segments
        )
        if missing_audio:
            update_job_status(job_id, "SCRIPT_READY", failed_step=None, error_message=None)
            _worker(request).submit(job_id)
    elif not report.green:
        latest_job = get_job(job_id)
        if latest_job is not None and str(latest_job.get("status")) == "PUBLISHING":
            update_job_status(job_id, "WAIT_REVIEW", failed_step=None, error_message=None)
    return _redirect(f"/jobs/{job_id}")


def regenerate_longform_plan_endpoint(request: Request, job_id: str) -> RedirectResponse:
    job = require_job(job_id)
    if str(job.get("pipeline_type") or "short") != "longform":
        raise HTTPException(status_code=404, detail="不是长解说任务")
    if str(job["status"]) not in {"WAIT_REVIEW", "FAILED"}:
        raise HTTPException(status_code=409, detail="只有等待审片或失败的长解说任务可以重新规划")
    job_dir = get_settings().jobs_dir / job_id
    for dirname in ("audio", "moderation_frames", "longform_segments", "output"):
        target = job_dir / dirname
        if target.exists():
            shutil.rmtree(target)
    for filename in ("moderation_sheet.jpg", "longform_translations.json"):
        (job_dir / filename).unlink(missing_ok=True)
    update_job_status(job_id, "INGESTED", failed_step=None, error_message=None)
    _worker(request).submit(job_id)
    return _redirect(f"/jobs/{job_id}")


def update_publish_copy_endpoint(
    job_id: str,
    douyin_caption: Annotated[str, Form(...)],
    kuaishou_caption: Annotated[str, Form(...)],
    xhs_title: Annotated[str, Form(...)],
    xhs_body: Annotated[str, Form(...)],
    hashtags: Annotated[str, Form(...)],
) -> RedirectResponse:
    job = require_job(job_id)
    if str(job["status"]) not in {
        "RENDERED",
        "PUBLISHING",
        "COMPLETED",
        "PARTIAL_PUBLISHED",
        "FAILED",
    }:
        raise HTTPException(status_code=409, detail="只有渲染完成后才能编辑发布文案")
    tags = [
        item if item.startswith("#") else f"#{item}" for item in hashtags.replace(",", " ").split()
    ]
    if not 3 <= len(tags) <= 5:
        raise HTTPException(status_code=400, detail="标签需要 3-5 个,用空格或逗号分隔")
    values = {
        "douyin_caption": douyin_caption.strip(),
        "kuaishou_caption": kuaishou_caption.strip(),
        "xhs_title": xhs_title.strip(),
        "xhs_body": xhs_body.strip(),
        "hashtags": tags,
    }
    if any(not str(value).strip() for key, value in values.items() if key != "hashtags"):
        raise HTTPException(status_code=400, detail="发布文案不能为空")
    job_dir = get_settings().jobs_dir / job_id
    storyboard_path = job_dir / "storyboard.json"
    if not storyboard_path.exists():
        raise HTTPException(status_code=404, detail="分镜文案不存在")
    storyboard = load_storyboard(storyboard_path)
    payload = storyboard.model_dump()
    payload.update(values)
    updated = Storyboard.model_validate(payload)
    dump_storyboard(storyboard_path, updated)
    return _redirect(f"/jobs/{job_id}")


def acceptance_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    rows: list[dict[str, Any]] = []
    for job in list_jobs():
        pipeline_type = str(job.get("pipeline_type") or "short")
        if pipeline_type not in {"longform", "curiosity"}:
            continue
        job_dir = settings.jobs_dir / str(job["id"])
        report = (
            optional_curiosity_acceptance(job_dir)
            if pipeline_type == "curiosity"
            else optional_longform_acceptance(job_dir)
        )
        rows.append(
            {
                "job": job,
                "report": report,
                "type_label": "原创怪事图解" if pipeline_type == "curiosity" else "影视长解说",
                "can_reaccept": pipeline_type == "longform",
                "has_plan": (
                    job_dir
                    / (
                        "curiosity_script.json"
                        if pipeline_type == "curiosity"
                        else "longform_plan.json"
                    )
                ).exists(),
                "has_video": (job_dir / "output" / "video_16x9.mp4").exists(),
            }
        )
    counts = {
        "green": sum(1 for row in rows if row["report"] is not None and row["report"].green),
        "red": sum(1 for row in rows if row["report"] is not None and not row["report"].green),
        "missing": sum(1 for row in rows if row["report"] is None),
    }
    return _templates(request).TemplateResponse(
        request,
        "acceptance.html",
        {"rows": rows, "counts": counts, "nav_active": "acceptance"},
    )


def available_gateway_models() -> list[str]:
    settings = get_settings()
    if settings.llm_provider != "openai_compat" or not settings.llm_api_key:
        return []
    try:
        response = httpx.get(
            f"{settings.llm_base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            timeout=3,
            trust_env=False,
        )
        if response.status_code >= 400:
            return []
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return []
    values = payload.get("data", [])
    if not isinstance(values, list):
        return []
    models = [str(item.get("id") or "") for item in values if isinstance(item, dict)]
    return sorted(model for model in models if model)


def integrations_page(
    request: Request,
    notice: str = "",
    error: str = "",
) -> HTMLResponse:
    return _templates(request).TemplateResponse(
        request,
        "integrations.html",
        {
            "feishu": feishu_config_status(),
            "models": model_config_status(),
            "available_models": available_gateway_models(),
            "notice": notice,
            "error": error,
            "nav_active": "integrations",
        },
    )


def save_model_config(
    llm_text_model: Annotated[str, Form()] = "",
    llm_vision_model: Annotated[str, Form()] = "",
    llm_acceptance_model: Annotated[str, Form()] = "",
    llm_fallback_model: Annotated[str, Form()] = "",
) -> RedirectResponse:
    values = {
        TEXT_MODEL_KEY: llm_text_model,
        VISION_MODEL_KEY: llm_vision_model,
        ACCEPTANCE_MODEL_KEY: llm_acceptance_model,
        FALLBACK_MODEL_KEY: llm_fallback_model,
    }
    try:
        cleaned = {key: validate_model_name(value) for key, value in values.items()}
    except ValueError as exc:
        return _redirect(f"/integrations?error={quote(str(exc))}")
    for key, value in cleaned.items():
        write_integration_value(key, value)
    return _redirect(
        f"/integrations?notice={quote('模型配置已保存;留空会回退到环境变量,兜底默认 devin/swe-2-1')}"
    )


def save_feishu_webhook(feishu_webhook_url: Annotated[str, Form()] = "") -> RedirectResponse:
    if not feishu_webhook_url.strip():
        return _redirect(f"/integrations?notice={quote('未填写新地址,现有配置保持不变')}")
    try:
        url = validate_feishu_webhook_url(feishu_webhook_url)
    except ValueError as exc:
        return _redirect(f"/integrations?error={quote(str(exc))}")
    write_integration_value(FEISHU_WEBHOOK_KEY, url)
    return _redirect(f"/integrations?notice={quote('飞书 Webhook 已保存,可先发送测试消息验证')}")


def clear_feishu_webhook() -> RedirectResponse:
    write_integration_value(FEISHU_WEBHOOK_KEY, "")
    return _redirect(
        f"/integrations?notice={quote('网页保存的飞书 Webhook 已清除,环境变量配置不受影响')}"
    )


def test_feishu_webhook() -> RedirectResponse:
    if notify_feishu_test():
        return _redirect(f"/integrations?notice={quote('测试消息已发送,请到飞书群查看')}")
    return _redirect(
        f"/integrations?error={quote('测试消息未发出,请先保存有效 Webhook 或检查网络')}"
    )


def _series_file_view(path_text: str) -> dict[str, str]:
    if not path_text:
        return {}
    settings = get_settings()
    root = settings.series_download_dir.resolve()
    path = Path(path_text)
    if not path.exists():
        return {}
    try:
        relative = path.resolve().relative_to(root)
    except ValueError:
        return {}
    size = path.stat().st_size
    size_label = f"{size / 1024**3:.2f} GB" if size >= 1024**3 else f"{size / 1024**2:.1f} MB"
    return {
        "url": "/files/series/" + quote(relative.as_posix(), safe="/"),
        "size_label": size_label,
    }


def _series_download_views() -> list[dict[str, Any]]:
    rows = list_series_downloads(limit=100000)
    for item in rows:
        item["status_label"] = series_status_label(item.get("status"))
        if str(item.get("media_type") or "tv") == "movie":
            item["episode_label"] = "电影"
        else:
            item["episode_label"] = chinese_episode_label(int(item["season"]), int(item["episode"]))
        video = _series_file_view(str(item.get("file_path") or ""))
        item["file_url"] = video.get("url", "")
        item["size_label"] = video.get("size_label", "")
        subtitle = _series_file_view(str(item.get("subtitle_path") or ""))
        item["subtitle_url"] = subtitle.get("url", "")
        media_type = str(item.get("media_type") or "tv")
        batch = list_series_download_batch(
            int(item["tmdb_id"]), str(item["series_slug"]), media_type=media_type
        )
        incomplete_count = sum(1 for row in batch if str(row["status"]) != "COMPLETED")
        item["batch_incomplete_count"] = incomplete_count
        item["batch_ready"] = incomplete_count == 0
        due = parse_iso_datetime(str(item.get("scheduled_after") or ""))
        item["starts_after"] = due is not None and due > datetime.now().astimezone()
        settings = get_settings()
        item["waiting_night"] = str(item["status"]) == "QUEUED" and not series_download_window_open(
            settings.series_download_start_time, settings.series_download_end_time
        )
    return rows


def _series_batch_views(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (
            int(row["tmdb_id"]),
            str(row.get("media_type") or "tv"),
        )
        grouped.setdefault(key, []).append(row)
    batches: list[dict[str, Any]] = []
    for (tmdb_id, media_type), items in grouped.items():
        slug = str(items[0].get("series_slug") or "")
        items.sort(key=lambda item: (int(item.get("season") or 0), int(item.get("episode") or 0)))
        total = len(items)
        completed = sum(1 for item in items if item["status"] == "COMPLETED")
        running_rows = [item for item in items if item["status"] == "RUNNING"]
        queued = sum(1 for item in items if item["status"] == "QUEUED")
        failed = sum(1 for item in items if item["status"] == "FAILED")
        if running_rows:
            status = "RUNNING"
            progress = str(running_rows[0].get("progress_step") or "下载中")
        elif queued:
            status = "QUEUED"
            progress = (
                "白天仅候补\uff0c21:00 后自动下载"
                if any(item.get("waiting_night") for item in items)
                else "排队等待下载"
            )
        elif failed:
            status = "FAILED"
            progress = "有下载失败\uff0c可在明细中重试"
        elif completed == total:
            status = "COMPLETED"
            progress = "整批下载完成"
        else:
            status = "QUEUED"
            progress = "等待处理"
        batches.append(
            {
                "key": f"{media_type}-{tmdb_id}-{slug}",
                "tmdb_id": tmdb_id,
                "series_slug": slug,
                "media_type": media_type,
                "media_label": "电影" if media_type == "movie" else "电视剧",
                "title": str(items[0].get("series_title") or slug),
                "rows": items,
                "total": total,
                "completed": completed,
                "queued": queued,
                "failed": failed,
                "status": status,
                "status_label": series_status_label(status),
                "progress_step": progress,
                "batch_ready": completed == total,
                "representative_id": items[0]["id"],
                "priority": max(int(item.get("priority") or 0) for item in items),
                "queue_order": min(int(item.get("queue_order") or 0) for item in items),
                "updated_at": max(str(item.get("updated_at") or "") for item in items),
            }
        )
    return sorted(
        batches,
        key=lambda item: (-int(item["priority"]), int(item["queue_order"])),
    )


def curiosity_page(request: Request) -> HTMLResponse:
    jobs = [job for job in list_jobs() if str(job.get("pipeline_type") or "short") == "curiosity"]
    topics = [{"slug": slug, **topic} for slug, topic in CURIOSITY_TOPICS.items()]
    return _templates(request).TemplateResponse(
        request,
        "curiosity.html",
        {
            "jobs": jobs,
            "topics": topics,
            "notice": request.query_params.get("notice", ""),
            "error": request.query_params.get("error", ""),
            "nav_active": "curiosity",
        },
    )


def create_curiosity_job_endpoint(
    request: Request, topic_slug: Annotated[str, Form(...)]
) -> RedirectResponse:
    topic = CURIOSITY_TOPICS.get(topic_slug)
    if topic is None:
        raise HTTPException(status_code=404, detail="未知怪事选题")
    title = str(topic["title"])
    job_id = create_job(
        source_type="topic",
        source_value=f"curiosity://{topic_slug}",
        title=title,
        pipeline_type="curiosity",
        content_direction="curiosity",
    )
    _worker(request).submit(job_id)
    return _redirect(f"/jobs/{job_id}")


def series_page(request: Request) -> HTMLResponse:
    settings = get_settings()
    downloads = _series_download_views()
    query = request.query_params.get("q", "").strip()
    search_results = []
    search_error = ""
    if query:
        try:
            search_results = search_media(query, settings.tmdb_api_token, proxy=settings.tmdb_proxy)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            search_error = f"剧集搜索失败:{exc}"
    return _templates(request).TemplateResponse(
        request,
        "series.html",
        {
            "downloads": downloads,
            "batches": _series_batch_views(downloads),
            "active_count": sum(1 for item in downloads if item["status"] in {"QUEUED", "RUNNING"}),
            "notice": request.query_params.get("notice", ""),
            "error": request.query_params.get("error", ""),
            "query": query,
            "search_results": search_results,
            "search_error": search_error,
            "nav_active": "series",
        },
    )


def search_series_endpoint(q: Annotated[str, Form(...)]) -> RedirectResponse:
    return _redirect(f"/series?q={quote(q.strip())}")


def enqueue_series_downloads_endpoint(
    series_title: Annotated[str, Form()] = "",
    series_slug: Annotated[str, Form(...)] = "",
    tmdb_id: Annotated[int, Form(...)] = 0,
    season: Annotated[int, Form(...)] = 1,
    episodes: Annotated[str, Form(...)] = "",
    media_type: Annotated[str, Form()] = "tv",
    entire_series: Annotated[str, Form()] = "",
) -> RedirectResponse:
    settings = get_settings()
    try:
        if media_type == "movie":
            enqueue_series_download(
                tmdb_id,
                series_slug,
                0,
                1,
                series_title=series_title,
                media_type="movie",
            )
            count = 1
        elif entire_series == "1":
            plan = tv_series_episode_plan(
                tmdb_id, settings.tmdb_api_token, proxy=settings.tmdb_proxy
            )
            count = 0
            for season_number, episode_count in plan:
                for episode in range(1, episode_count + 1):
                    enqueue_series_download(
                        tmdb_id,
                        series_slug,
                        season_number,
                        episode,
                        series_title=series_title,
                        media_type="tv",
                    )
                    count += 1
        else:
            episode_numbers = parse_episode_ranges(episodes)
            for episode in episode_numbers:
                enqueue_series_download(
                    tmdb_id,
                    series_slug,
                    season,
                    episode,
                    series_title=series_title,
                    media_type="tv",
                )
            count = len(episode_numbers)
    except (TypeError, ValueError, RuntimeError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    label = "电影" if media_type == "movie" else "剧集"
    notice = quote(f"已加入 {count} 个{label}下载任务\uff0c21:00 后按队列自动下载")
    return _redirect(f"/series?notice={notice}")


def _has_earlier_incomplete_series_batch(item: dict[str, Any]) -> bool:
    current_order = min(
        int(row.get("queue_order") or 0)
        for row in list_series_download_batch(
            int(item["tmdb_id"]),
            str(item["series_slug"]),
            media_type=str(item.get("media_type") or "tv"),
        )
    )
    rows = sorted(
        list_series_downloads(limit=100000), key=lambda row: int(row.get("queue_order") or 0)
    )
    current_key = (
        int(item["tmdb_id"]),
        str(item.get("media_type") or "tv"),
    )
    batches: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (
            int(row["tmdb_id"]),
            str(row.get("media_type") or "tv"),
        )
        batches.setdefault(key, []).append(row)
    for key, batch in batches.items():
        if key == current_key:
            continue
        first_order = min(int(row.get("queue_order") or 0) for row in batch)
        if first_order < current_order and any(str(row["status"]) != "COMPLETED" for row in batch):
            return True
    return False


def import_series_download_endpoint(request: Request, download_id: str) -> RedirectResponse:
    item = require_series_download(download_id)
    if str(item["status"]) != "COMPLETED":
        raise HTTPException(status_code=409, detail="剧集尚未下载完成")
    file_path = str(item.get("file_path") or "")
    if not file_path or not Path(file_path).exists():
        raise HTTPException(status_code=404, detail="剧集文件不存在")
    batch = list_series_download_batch(
        int(item["tmdb_id"]),
        str(item["series_slug"]),
        media_type=str(item.get("media_type") or "tv"),
    )
    incomplete_count = sum(1 for row in batch if str(row["status"]) != "COMPLETED")
    if incomplete_count:
        raise HTTPException(
            status_code=409,
            detail=f"整部还有 {incomplete_count} 个文件未下载完成\uff0c整批完成后才能剪辑",
        )
    prioritized = max(int(row.get("priority") or 0) for row in batch) > 0
    if not prioritized and _has_earlier_incomplete_series_batch(item):
        raise HTTPException(
            status_code=409, detail="先加入队列的内容尚未下载完成\uff0c不能跳过剪辑顺序"
        )
    first_job_id = ""
    for row in batch:
        for job_id in import_series_download_jobs(row):
            if not first_job_id:
                first_job_id = job_id
            _worker(request).submit(job_id)
    if not first_job_id:
        raise HTTPException(status_code=404, detail="剧集文件不存在")
    return _redirect(f"/jobs/{first_job_id}")


def prioritize_series_download_endpoint(request: Request, download_id: str) -> RedirectResponse:
    item = require_series_download(download_id)
    media_type = str(item.get("media_type") or "tv")
    count = prioritize_series_download_batch(
        int(item["tmdb_id"]),
        str(item["series_slug"]),
        media_type,
    )
    batch = list_series_download_batch(
        int(item["tmdb_id"]), str(item["series_slug"]), media_type=media_type
    )
    batch_complete = bool(batch) and all(str(row["status"]) == "COMPLETED" for row in batch)
    first_job_id = ""
    job_ids: set[str] = set()
    for row in batch:
        row_job_ids = (
            import_series_download_jobs(row)
            if batch_complete and str(row["status"]) == "COMPLETED"
            else find_series_download_jobs(row)
        )
        for job_id in row_job_ids:
            if str(require_job(job_id)["status"]) in EDITING_PRIORITY_STATUSES:
                first_job_id = first_job_id or job_id
                job_ids.add(job_id)
                _worker(request).submit(job_id)
    if batch and job_ids:
        _worker(request).reprioritize_jobs(
            job_ids, max(int(row.get("priority") or 0) for row in batch)
        )
    if batch_complete and first_job_id:
        return _redirect(f"/jobs/{first_job_id}")
    notice = quote(f"已将 {count} 个下载任务插队到最前")
    return _redirect(f"/series?notice={notice}")


def retry_series_download_endpoint(download_id: str) -> RedirectResponse:
    requeue_series_download(download_id)
    return _redirect(f"/series?notice={quote('已重新加入下载队列')}")


def xianyu_page(request: Request) -> HTMLResponse:
    return _templates(request).TemplateResponse(
        request,
        "xianyu.html",
        {"nav_active": "xianyu"},
    )


def _content_test_views() -> list[dict[str, Any]]:
    settings = get_settings()
    tests = list_content_tests()
    for test in tests:
        for variant in test.get("variants", []):
            job_id = str(variant["job_id"])
            job_dir = settings.jobs_dir / job_id
            storyboard_path = job_dir / "storyboard.json"
            variant["has_video"] = (job_dir / "output" / "video_9x16.mp4").exists()
            variant["has_cover"] = (job_dir / "output" / "cover_3x4.jpg").exists()
            job_title = str(variant.get("job_title") or "").strip()
            placeholder_title = f"{variant['variant']} 组测试素材"
            if str(variant.get("title") or "").strip() in {
                "",
                placeholder_title,
            } and job_title not in {
                "",
                "未命名任务",
            }:
                variant["title"] = job_title
            variant["hook_title"] = ""
            if storyboard_path.exists():
                try:
                    storyboard = load_storyboard(storyboard_path)
                    variant["hook_title"] = (
                        f"{storyboard.hook_title_line1} / {storyboard.hook_title_line2}"
                    )
                except (ValueError, KeyError, TypeError):
                    pass
    return tests


def ab_page(request: Request) -> HTMLResponse:
    return _templates(request).TemplateResponse(
        request,
        "ab.html",
        {
            "tests": _content_test_views(),
            "directions": {
                key: value for key, value in CONTENT_DIRECTIONS.items() if key != "curiosity"
            },
            "nav_active": "ab",
        },
    )


def create_ab_test_endpoint(
    request: Request,
    test_name: Annotated[str, Form()] = "",
    direction_a: Annotated[str, Form()] = "drama",
    title_a: Annotated[str, Form()] = "",
    source_url_a: Annotated[str, Form()] = "",
    direction_b: Annotated[str, Form()] = "satisfying",
    title_b: Annotated[str, Form()] = "",
    source_url_b: Annotated[str, Form()] = "",
) -> RedirectResponse:
    try:
        _test_id, job_ids = create_content_test(
            test_name,
            [
                {"direction": direction_a, "title": title_a, "source_url": source_url_a},
                {"direction": direction_b, "title": title_b, "source_url": source_url_b},
            ],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    worker = _worker(request)
    for job_id in job_ids:
        worker.submit(job_id)
    return _redirect("/ab")


def set_ab_winner_endpoint(test_id: str, variant: Annotated[str, Form(...)]) -> RedirectResponse:
    try:
        set_content_test_winner(test_id, variant)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="A/B 测试或分组不存在") from exc
    return _redirect("/ab")


def phone_page(request: Request) -> HTMLResponse:
    return _templates(request).TemplateResponse(
        request,
        "phone.html",
        {
            "phone_screen_url": get_settings().effective_phone_screen_url,
            "nav_active": "phone",
        },
    )


def device_status_api() -> dict[str, Any]:
    settings = get_settings()
    if settings.publisher_type != "adb":
        return {
            "type": settings.publisher_type,
            "online": None,
            "state": "mock",
            "serial": settings.adb_serial,
            "model": "Mock 设备",
            "battery": None,
            "screen_on": None,
        }
    if not settings.adb_serial:
        return {
            "type": "adb",
            "online": False,
            "state": "unconfigured",
            "error": "未配置 ADB_SERIAL",
        }
    return {"type": "adb", **ADBDevice().status_snapshot()}


def device_wake_api() -> dict[str, Any]:
    settings = get_settings()
    if settings.publisher_type != "adb" or not settings.adb_serial:
        raise HTTPException(status_code=409, detail="当前不是真实 ADB 模式或未配置 ADB_SERIAL")
    return ADBDevice().wake()


def device_reconnect_api() -> dict[str, Any]:
    settings = get_settings()
    if settings.publisher_type != "adb" or not settings.adb_serial:
        raise HTTPException(status_code=409, detail="当前不是真实 ADB 模式或未配置 ADB_SERIAL")
    return ADBDevice().reconnect()


def require_editable_job(job_id: str) -> None:
    job = require_job(job_id)
    if str(job["status"]) not in {"WAIT_REVIEW", "RENDERED"}:
        raise HTTPException(status_code=409, detail="请等待任务进入人工审片阶段")
    require_available_ab_source(job_id)


def require_short_editable_job(job_id: str) -> None:
    require_editable_job(job_id)
    job = require_job(job_id)
    if str(job.get("pipeline_type") or "short") in {"longform", "curiosity"}:
        raise HTTPException(
            status_code=409, detail="长视频任务请在编辑计划中调整,不支持短视频单句重配"
        )


def require_available_ab_source(job_id: str) -> None:
    if not is_content_test_job(job_id):
        return
    job_dir = get_settings().jobs_dir / job_id
    if not (job_dir / "raw.mp4").exists() or not (job_dir / "audio").is_dir():
        raise HTTPException(
            status_code=409,
            detail="A/B 样片素材已过期清理\uff0c不能再编辑或重渲\uff1b当前成片仍可播放",
        )


def invalidate_render_output(job_id: str) -> None:
    settings = get_settings()
    output_dir = settings.jobs_dir / job_id / "output"
    if output_dir.exists():
        shutil.rmtree(output_dir)
    job = require_job(job_id)
    if str(job["status"]) == "RENDERED":
        update_job_status(job_id, "WAIT_REVIEW")


def update_line_shots_endpoint(
    job_id: str,
    line_id: str,
    shot_ids: Annotated[list[str], Form(...)],
) -> RedirectResponse:
    settings = get_settings()
    with REVIEW_EDIT_LOCK:
        require_short_editable_job(job_id)
        job_dir = settings.jobs_dir / job_id
        storyboard_path = job_dir / "storyboard.json"
        shots = load_shots(job_dir / "shots.json")
        shot_map = {shot.id: shot for shot in shots}
        shot_ids = [shot_id for shot_id in shot_ids if shot_id]
        if not 1 <= len(shot_ids) <= 2:
            raise HTTPException(status_code=400, detail="每行只能绑定 1-2 个镜头")
        invalid = [shot_id for shot_id in shot_ids if shot_id not in shot_map]
        if invalid:
            raise HTTPException(status_code=400, detail=f"无效镜头: {','.join(invalid)}")
        text_cards = [shot_id for shot_id in shot_ids if shot_map[shot_id].is_text_card]
        if text_cards:
            raise HTTPException(status_code=400, detail="字卡镜头不能绑定点读口播")
        storyboard = load_storyboard(storyboard_path)
        existing_line = next((line for line in storyboard.lines if line.id == line_id), None)
        if existing_line is None:
            raise HTTPException(status_code=404, detail="口播句不存在")
        if existing_line.shot_ids == shot_ids:
            return _redirect(f"/jobs/{job_id}")
        lines = [
            line.model_copy(update={"shot_ids": shot_ids}) if line.id == line_id else line
            for line in storyboard.lines
        ]
        invalidate_render_output(job_id)
        dump_storyboard(storyboard_path, storyboard.model_copy(update={"lines": lines}))
        return _redirect(f"/jobs/{job_id}")


def regenerate_line_tts_endpoint(
    job_id: str,
    line_id: str,
    text: Annotated[str, Form(...)],
) -> RedirectResponse:
    with REVIEW_EDIT_LOCK:
        require_short_editable_job(job_id)
        if not text.strip():
            raise HTTPException(status_code=400, detail="文案不能为空")
        regenerate_single_line_tts(job_id, line_id, text.strip())
        invalidate_render_output(job_id)
        return _redirect(f"/jobs/{job_id}")


def create_app(*, autostart_worker: bool = True) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db()
        worker = ClipForgeScheduler()
        series_worker = SeriesDownloadWorker(on_job_created=worker.submit)
        app.state.worker = worker
        app.state.series_worker = series_worker
        if autostart_worker:
            worker.start()
            series_worker.start()
        yield
        worker.stop()
        series_worker.stop()

    app = FastAPI(title="ClipForge", lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["short_datetime"] = short_datetime
    templates.env.filters["status_label"] = status_label
    templates.env.filters["candidate_status_label"] = candidate_status_label
    templates.env.filters["publish_status_label"] = publish_status_label
    templates.env.filters["series_status_label"] = series_status_label
    templates.env.filters["direction_label"] = direction_label
    app.state.templates = templates
    settings.ensure_directories()
    app.mount("/files/jobs", StaticFiles(directory=settings.jobs_dir), name="files")
    app.mount(
        "/files/series",
        StaticFiles(directory=settings.series_download_dir),
        name="series_files",
    )

    @app.middleware("http")
    async def basic_auth(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if settings.web_auth_user and settings.web_auth_pass:
            expected = (
                "Basic "
                + base64.b64encode(
                    f"{settings.web_auth_user}:{settings.web_auth_pass}".encode()
                ).decode()
            )
            provided = request.headers.get("authorization", "")
            if not secrets.compare_digest(provided, expected):
                return PlainTextResponse(
                    "Authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": "Basic"},
                )
        if is_cross_site_write(request):
            return PlainTextResponse("Cross-site write rejected", status_code=403)
        return await call_next(request)

    app.add_api_route("/", index_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/jobs/url", submit_url, methods=["POST"])
    app.add_api_route("/jobs/upload", submit_upload, methods=["POST"])
    app.add_api_route("/api/jobs", api_jobs, methods=["GET"])
    app.add_api_route("/discover", discover_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/discover/sources", add_watch_source, methods=["POST"])
    app.add_api_route("/discover/sources/{source_id}/toggle", toggle_watch_source, methods=["POST"])
    app.add_api_route("/discover/sources/{source_id}/edit", edit_watch_source, methods=["POST"])
    app.add_api_route("/discover/sources/{source_id}/delete", remove_watch_source, methods=["POST"])
    app.add_api_route("/discover/run", run_discovery_endpoint, methods=["POST"])
    app.add_api_route(
        "/discover/presets/import", import_recommended_sources_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/discover/sources/{source_id}/test", test_watch_source_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/discover/sources/{source_id}/run", run_watch_source_endpoint, methods=["POST"]
    )
    app.add_api_route("/candidates/{candidate_id}/enqueue", make_candidate, methods=["POST"])
    app.add_api_route("/candidates/{candidate_id}/ignore", ignore_candidate, methods=["POST"])
    app.add_api_route("/jobs/{job_id}", review_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/jobs/{job_id}/retry", retry_job_endpoint, methods=["POST"])
    app.add_api_route("/jobs/{job_id}/render", request_render_endpoint, methods=["POST"])
    app.add_api_route(
        "/jobs/{job_id}/longform/acceptance", rerun_longform_acceptance_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/jobs/{job_id}/longform/replan", regenerate_longform_plan_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/jobs/{job_id}/publish/{platform}", request_publish_endpoint, methods=["POST"]
    )
    app.add_api_route("/jobs/{job_id}/publish-all", publish_all_endpoint, methods=["POST"])
    app.add_api_route("/jobs/{job_id}/publish-copy", update_publish_copy_endpoint, methods=["POST"])
    app.add_api_route("/api/jobs/{job_id}/publish-status", publish_status_api, methods=["GET"])
    app.add_api_route("/acceptance", acceptance_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(
        "/integrations", integrations_page, methods=["GET"], response_class=HTMLResponse
    )
    app.add_api_route("/integrations/models", save_model_config, methods=["POST"])
    app.add_api_route("/integrations/feishu", save_feishu_webhook, methods=["POST"])
    app.add_api_route("/integrations/feishu/clear", clear_feishu_webhook, methods=["POST"])
    app.add_api_route("/integrations/feishu/test", test_feishu_webhook, methods=["POST"])
    app.add_api_route("/curiosity", curiosity_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/curiosity/jobs", create_curiosity_job_endpoint, methods=["POST"])
    app.add_api_route("/series", series_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/series/downloads", enqueue_series_downloads_endpoint, methods=["POST"])
    app.add_api_route("/series/search", search_series_endpoint, methods=["POST"])
    app.add_api_route(
        "/series/downloads/{download_id}/import", import_series_download_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/series/downloads/{download_id}/prioritize",
        prioritize_series_download_endpoint,
        methods=["POST"],
    )
    app.add_api_route(
        "/series/downloads/{download_id}/retry", retry_series_download_endpoint, methods=["POST"]
    )
    app.add_api_route("/xianyu", xianyu_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/ab", ab_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/ab/tests", create_ab_test_endpoint, methods=["POST"])
    app.add_api_route("/ab/tests/{test_id}/winner", set_ab_winner_endpoint, methods=["POST"])
    app.add_api_route("/phone", phone_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/api/device/status", device_status_api, methods=["GET"])
    app.add_api_route("/api/device/wake", device_wake_api, methods=["POST"])
    app.add_api_route("/api/device/reconnect", device_reconnect_api, methods=["POST"])
    app.add_api_route(
        "/jobs/{job_id}/lines/{line_id}/shots", update_line_shots_endpoint, methods=["POST"]
    )
    app.add_api_route(
        "/jobs/{job_id}/lines/{line_id}/tts", regenerate_line_tts_endpoint, methods=["POST"]
    )
    return app


def main() -> None:
    uvicorn.run("clipforge.web.app:create_app", factory=True, host="127.0.0.1", port=8000)
