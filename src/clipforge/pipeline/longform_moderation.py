import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from clipforge.config import get_settings
from clipforge.llm_client import LLMClient
from clipforge.pipeline.analyze import _extract_json, _image_data_url
from clipforge.pipeline.common import load_font, run_command
from clipforge.pipeline.longform import LongformPlan, LongformSegment


def extract_segment_frame(raw_video: Path, segment: LongformSegment, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    at = segment.start + segment.duration / 2
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{at:.3f}",
            "-i",
            str(raw_video),
            "-frames:v",
            "1",
            "-vf",
            "scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2",
            str(target),
        ],
        timeout=120,
    )


def make_moderation_sheet(frame_paths: list[tuple[str, Path]], target: Path) -> None:
    columns = 4
    cell_width = 340
    cell_height = 214
    rows = (len(frame_paths) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * cell_width, rows * cell_height), "#111111")
    draw = ImageDraw.Draw(sheet)
    font = load_font(24)
    for index, (label, path) in enumerate(frame_paths):
        column = index % columns
        row = index // columns
        x = column * cell_width + 10
        y = row * cell_height + 28
        with Image.open(path) as frame:
            image = frame.convert("RGB").resize((320, 180))
        sheet.paste(image, (x, y))
        draw.text((x, y - 25), label, fill="#ffd94a", font=font)
    target.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(target, quality=88)


def _moderation_prompt() -> str:
    return """
你是美剧长视频内容安全剪辑助手。请检查拼图里每个带 LF 编号的中途画面\uff0c只依据画面可见内容判断\uff0c不要凭剧名或剧情猜测。
对每个片段给出 action:
- keep:普通人物、对白、风景、无露骨画面;仅有枪声、拿枪、争吵、拥抱或亲吻但没有血腥伤情/性行为/裸露时也必须 keep。
- censor:画面可见明显血腥伤口、暴力伤害过程、性行为、裸露或强烈性暗示\uff0c但片段可能承载关键剧情\uff0c应保留并马赛克。
- skip:片段主体就是露骨性行为、裸露或血腥暴力\uff0c删除也不影响主线理解。
只返回 JSON:{"assessments":[{"id":"LF01","action":"keep","reason":"简短原因"}]}
必须覆盖拼图中出现的每个 LF 编号。
""".strip()


def _assessments_from_response(text: str) -> dict[str, dict[str, str]]:
    payload = _extract_json(text)
    values = payload.get("assessments", [])
    result: dict[str, dict[str, str]] = {}
    if not isinstance(values, list):
        return result
    for item in values:
        if not isinstance(item, dict):
            continue
        segment_id = str(item.get("id") or "")
        action = str(item.get("action") or "")
        if segment_id and action in {"keep", "censor", "skip"}:
            result[segment_id] = {"action": action, "reason": str(item.get("reason") or "")}
    return result


def _collect_segment_frames(
    raw_video: Path, segments: list[LongformSegment], frames_dir: Path
) -> list[tuple[str, Path]]:
    frame_paths: list[tuple[str, Path]] = []
    for segment in segments:
        frame_path = frames_dir / f"{segment.id}.jpg"
        if not frame_path.exists():
            try:
                extract_segment_frame(raw_video, segment, frame_path)
            except RuntimeError:
                continue
        if frame_path.exists():
            frame_paths.append((segment.id, frame_path))
    return frame_paths


def _request_assessments(job_id: str, sheet_path: Path) -> dict[str, dict[str, str]]:
    client = LLMClient(job_id)
    content: list[dict[str, Any]] = [
        {"type": "text", "text": _moderation_prompt()},
        {"type": "image_url", "image_url": {"url": _image_data_url(sheet_path)}},
    ]
    try:
        response = client.chat_text(
            [{"role": "user", "content": content}],
            stage="longform_moderation",
            model_kind="vision",
            json_response=True,
        )
        return _assessments_from_response(response)
    except (RuntimeError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return {}


def _apply_assessments(plan: LongformPlan, assessments: dict[str, dict[str, str]]) -> LongformPlan:
    moderated: list[LongformSegment] = []
    for segment in plan.segments:
        assessment = assessments.get(segment.id)
        if assessment is None:
            moderated.append(segment)
            continue
        action = assessment["action"]
        if action == "skip":
            continue
        moderated.append(segment.model_copy(update={"censor": action == "censor"}))
    if not any(segment.mode == "original" for segment in moderated):
        raise ValueError("视觉安全审核删除了全部原声片段,需要重新规划编辑计划")
    return LongformPlan(
        series_title=plan.series_title,
        episode_title=plan.episode_title,
        cover_title=plan.cover_title,
        target_minutes=plan.target_minutes,
        character_aliases=plan.character_aliases,
        segments=moderated,
    )


def moderate_longform_plan(job_id: str, plan: LongformPlan) -> LongformPlan:
    settings = get_settings()
    if settings.llm_provider == "mock":
        return plan
    job_dir = settings.jobs_dir / job_id
    raw_video = job_dir / "raw.mp4"
    if not raw_video.exists():
        return plan
    frame_paths = _collect_segment_frames(raw_video, plan.segments, job_dir / "moderation_frames")
    if not frame_paths:
        return plan
    sheet_path = job_dir / "moderation_sheet.jpg"
    make_moderation_sheet(frame_paths, sheet_path)
    assessments = _request_assessments(job_id, sheet_path)
    if not assessments:
        return plan
    (job_dir / "longform_moderation.json").write_text(
        json.dumps(assessments, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return _apply_assessments(plan, assessments)
