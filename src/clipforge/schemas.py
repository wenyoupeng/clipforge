import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator

PlatformName = Literal["douyin", "kuaishou", "xiaohongshu"]


def as_platform(value: str) -> PlatformName:
    if value not in {"douyin", "kuaishou", "xiaohongshu"}:
        raise ValueError(f"unknown platform: {value}")
    return cast(PlatformName, value)


class Shot(BaseModel):
    id: str = Field(pattern=r"^S\d{2,}$")
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    duration: float = Field(gt=0)
    is_text_card: bool = False
    thumb: str = ""
    preview: str = ""

    @field_validator("end")
    @classmethod
    def end_after_start(cls, value: float, info: Any) -> float:
        start = info.data.get("start")
        if start is not None and value <= start:
            raise ValueError("end must be greater than start")
        return value


class ShotAnnotation(BaseModel):
    shot_id: str
    action: str
    is_text_card: bool = False


class Line(BaseModel):
    id: str = Field(pattern=r"^L\d{2,}$")
    text: str = Field(min_length=1)
    highlight_keywords: list[str] = Field(default_factory=list, max_length=2)
    shot_ids: list[str] = Field(min_length=1, max_length=2)
    audio_path: str | None = None
    audio_duration: float | None = Field(default=None, ge=0)

    @field_validator("highlight_keywords")
    @classmethod
    def no_empty_keywords(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("highlight keywords cannot be empty")
        return value


class Storyboard(BaseModel):
    hook_title_line1: str = Field(min_length=1, max_length=10)
    hook_title_line2: str = Field(min_length=1, max_length=10)
    douyin_caption: str = Field(min_length=1)
    kuaishou_caption: str = Field(min_length=1)
    hashtags: list[str] = Field(min_length=3, max_length=5)
    xhs_title: str = Field(min_length=1)
    xhs_body: str = Field(min_length=1)
    cover_shot_id: str
    shot_annotations: list[ShotAnnotation] = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)

    @property
    def total_text_length(self) -> int:
        return sum(len(line.text) for line in self.lines)


class ValidationIssue(BaseModel):
    line_id: str
    reason: str
    suggestion: str
    speed_ratio: float | None = None


class LineValidation(BaseModel):
    line_id: str
    visual_duration: float
    audio_duration: float
    speed_ratio: float
    green: bool
    issues: list[ValidationIssue] = Field(default_factory=list)


class ValidationReport(BaseModel):
    green: bool
    lines: list[LineValidation]

    @property
    def red_issues(self) -> list[ValidationIssue]:
        return [issue for line in self.lines for issue in line.issues]


class PopupAction(BaseModel):
    action: Literal["CLOSE_POPUP", "ABORT_RISK", "RETRY_WAIT", "UNKNOWN"]
    tap_x: float | None = Field(default=None, ge=0.0, le=1.0)
    tap_y: float | None = Field(default=None, ge=0.0, le=1.0)
    reason: str = ""
    screenshot_path: str | None = None


class PublishResult(BaseModel):
    platform: PlatformName
    status: Literal["DRAFT_SAVED", "PUBLISHED", "FAILED", "ABORTED_RISK"]
    message: str = ""
    screenshot_path: str | None = None


class DiscoveredItem(BaseModel):
    source_url: str
    title: str
    description: str = ""
    thumbnail_url: str = ""
    duration_sec: float | None = None
    published_at: str | None = None


def validate_storyboard_references(storyboard: Storyboard, shots: list[Shot]) -> None:
    shot_map = {shot.id: shot for shot in shots}
    errors: list[str] = []
    if storyboard.cover_shot_id not in shot_map:
        errors.append(f"cover_shot_id 不存在: {storyboard.cover_shot_id}")
    annotation_ids = {annotation.shot_id for annotation in storyboard.shot_annotations}
    missing_annotations = sorted(set(shot_map) - annotation_ids)
    if missing_annotations:
        errors.append(f"缺少镜头标注: {','.join(missing_annotations)}")
    for annotation in storyboard.shot_annotations:
        if annotation.shot_id not in shot_map:
            errors.append(f"shot_annotation 引用不存在: {annotation.shot_id}")
    expected_line_ids = [f"L{index:02d}" for index in range(1, len(storyboard.lines) + 1)]
    actual_line_ids = [line.id for line in storyboard.lines]
    if actual_line_ids != expected_line_ids:
        errors.append("lines 必须从 L01 开始连续编号")
    for line in storyboard.lines:
        for shot_id in line.shot_ids:
            shot = shot_map.get(shot_id)
            if shot is None:
                errors.append(f"{line.id} 引用不存在镜头: {shot_id}")
            elif shot.is_text_card:
                errors.append(f"{line.id} 绑定了纯文字卡镜头: {shot_id}")
    if not 180 <= storyboard.total_text_length <= 250:
        errors.append(f"口播总字数应为 180-250,当前为 {storyboard.total_text_length}")
    if errors:
        raise ValueError(";".join(errors))


def load_shots(path: Path) -> list[Shot]:
    return [Shot.model_validate(item) for item in json.loads(path.read_text(encoding="utf-8"))]


def atomic_write_text(path: Path, content: str) -> None:
    temp_name = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temp_file:
            temp_name = temp_file.name
            temp_file.write(content)
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def dump_shots(path: Path, shots: list[Shot]) -> None:
    atomic_write_text(
        path,
        json.dumps([shot.model_dump() for shot in shots], ensure_ascii=False, indent=2),
    )


def load_storyboard(path: Path) -> Storyboard:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        isinstance(payload, dict)
        and "kuaishou_caption" not in payload
        and payload.get("douyin_caption")
    ):
        payload["kuaishou_caption"] = payload["douyin_caption"]
    return Storyboard.model_validate(payload)


def dump_storyboard(path: Path, storyboard: Storyboard) -> None:
    atomic_write_text(path, json.dumps(storyboard.model_dump(), ensure_ascii=False, indent=2))
