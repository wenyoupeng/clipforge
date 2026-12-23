import base64
import secrets
import shutil
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from clipforge.config import get_settings
from clipforge.db import (
    init_db,
    list_agent_logs,
    list_jobs,
    prepare_retry,
    require_job,
    update_job_status,
)
from clipforge.pipeline.tts import regenerate_single_line_tts
from clipforge.pipeline.validator import validate_storyboard_timing
from clipforge.schemas import dump_storyboard, load_shots, load_storyboard
from clipforge.worker import JobWorker

TEMPLATE_DIR = Path(__file__).parent / "templates"
REVIEW_EDIT_LOCK = threading.Lock()


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


def create_app(*, autostart_worker: bool = True) -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db()
        worker = JobWorker()
        app.state.worker = worker
        if autostart_worker:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="ClipForge", lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    settings.ensure_directories()
    app.mount("/files/jobs", StaticFiles(directory=settings.jobs_dir), name="files")

    @app.middleware("http")
    async def basic_auth(request: Request, call_next: Any) -> Any:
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
        return await call_next(request)

    def worker(request: Request) -> JobWorker:
        return request.app.state.worker

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "index.html",
            {"jobs": list_jobs()},
        )

    @app.post("/jobs/url")
    async def submit_url(
        request: Request,
        video_url: Annotated[str, Form(...)],
        title: Annotated[str, Form()] = "",
    ) -> RedirectResponse:
        if not video_url.strip().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="请输入有效视频链接")
        from clipforge.db import create_job

        job_id = create_job("url", video_url.strip(), title.strip())
        worker(request).submit(job_id)
        return _redirect("/")

    @app.post("/jobs/upload")
    async def submit_upload(
        request: Request,
        file: Annotated[UploadFile, File(...)],
        title: Annotated[str, Form()] = "",
    ) -> RedirectResponse:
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
        from clipforge.db import create_job

        job_id = create_job("upload", str(upload_path), title.strip() or filename)
        worker(request).submit(job_id)
        return _redirect("/")

    @app.get("/api/jobs")
    async def api_jobs() -> list[dict[str, Any]]:
        return list_jobs()

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    async def review(request: Request, job_id: str) -> HTMLResponse:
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
        return templates.TemplateResponse(
            request,
            "review.html",
            {
                "job": job,
                "job_id": job_id,
                "shots": shots,
                "storyboard": storyboard,
                "validation": validation,
                "agent_logs": list_agent_logs(job_id),
                "has_video": (job_dir / "output" / "video_9x16.mp4").exists(),
                "has_cover": (job_dir / "output" / "cover_3x4.jpg").exists(),
            },
        )

    @app.post("/jobs/{job_id}/retry")
    async def retry_job(request: Request, job_id: str) -> RedirectResponse:
        prepare_retry(job_id)
        worker(request).submit(job_id)
        return _redirect(f"/jobs/{job_id}")

    @app.post("/jobs/{job_id}/render")
    def request_render(request: Request, job_id: str) -> RedirectResponse:
        with REVIEW_EDIT_LOCK:
            job = require_job(job_id)
            status = str(job["status"])
            can_retry_render = status == "FAILED" and job.get("failed_step") == "RENDERING"
            if status not in {"WAIT_REVIEW", "RENDERED"} and not can_retry_render:
                raise HTTPException(status_code=409, detail="任务尚未进入人工审片阶段")
            update_job_status(job_id, "RENDERING")
            worker(request).submit(job_id)
            return _redirect(f"/jobs/{job_id}")

    def require_editable_job(job_id: str) -> None:
        job = require_job(job_id)
        if str(job["status"]) not in {"WAIT_REVIEW", "RENDERED"}:
            raise HTTPException(status_code=409, detail="请等待任务进入人工审片阶段")

    def invalidate_render_output(job_id: str) -> None:
        output_dir = settings.jobs_dir / job_id / "output"
        if output_dir.exists():
            shutil.rmtree(output_dir)
        job = require_job(job_id)
        if str(job["status"]) == "RENDERED":
            update_job_status(job_id, "WAIT_REVIEW")

    @app.post("/jobs/{job_id}/lines/{line_id}/shots")
    def update_line_shots(
        job_id: str,
        line_id: str,
        shot_ids: Annotated[list[str], Form(...)],
    ) -> RedirectResponse:
        with REVIEW_EDIT_LOCK:
            require_editable_job(job_id)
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

    @app.post("/jobs/{job_id}/lines/{line_id}/tts")
    def regenerate_line_tts(
        job_id: str,
        line_id: str,
        text: Annotated[str, Form(...)],
    ) -> RedirectResponse:
        with REVIEW_EDIT_LOCK:
            require_editable_job(job_id)
            if not text.strip():
                raise HTTPException(status_code=400, detail="文案不能为空")
            regenerate_single_line_tts(job_id, line_id, text.strip())
            invalidate_render_output(job_id)
            return _redirect(f"/jobs/{job_id}")

    return app


def main() -> None:
    uvicorn.run("clipforge.web.app:create_app", factory=True, host="0.0.0.0", port=8000)
