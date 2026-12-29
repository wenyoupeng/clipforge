import json
import re
import shutil
from pathlib import Path
from typing import Any, Literal

import httpx
from openai import OpenAIError
from pydantic import BaseModel, Field, model_validator

from clipforge.config import get_settings
from clipforge.llm_client import LLMBudgetExceeded, LLMClient
from clipforge.pipeline.analyze import _extract_json, parse_srt_entries
from clipforge.pipeline.common import media_duration
from clipforge.pipeline.tts import synthesize_text

SegmentMode = Literal["original", "narration"]


class LongformSegment(BaseModel):
    id: str
    start: float = Field(ge=0)
    end: float
    mode: SegmentMode
    narration: str = ""
    reason: str = ""
    censor: bool = False
    audio_path: str | None = None
    audio_duration: float | None = None

    @model_validator(mode="after")
    def validate_segment(self) -> "LongformSegment":
        if self.end <= self.start:
            raise ValueError(f"{self.id} 时间范围无效")
        if self.mode == "narration" and not self.narration.strip():
            raise ValueError(f"{self.id} 缺少解说词")
        return self

    @property
    def duration(self) -> float:
        return self.end - self.start


class LongformPlan(BaseModel):
    series_title: str
    episode_title: str = ""
    cover_title: str
    target_minutes: int = Field(default=20, ge=3, le=60)
    segments: list[LongformSegment]

    @model_validator(mode="after")
    def validate_plan(self) -> "LongformPlan":
        if not self.segments:
            raise ValueError("长解说编辑计划为空")
        if not any(segment.mode == "original" for segment in self.segments):
            raise ValueError("长解说编辑计划缺少原声片段")
        previous_end = -1.0
        for index, segment in enumerate(self.segments, start=1):
            if segment.start < previous_end - 0.01:
                raise ValueError("长解说片段时间重叠或乱序")
            previous_end = segment.end
            expected_id = f"LF{index:02d}"
            if segment.id != expected_id:
                segment.id = expected_id
        return self


def dump_longform_plan(path: Path, plan: LongformPlan) -> None:
    path.write_text(plan.model_dump_json(indent=2), encoding="utf-8")


def load_longform_plan(path: Path) -> LongformPlan:
    return LongformPlan.model_validate_json(path.read_text(encoding="utf-8"))


def _format_time(seconds: float) -> str:
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{minutes:02d}:{secs:02d}"


def compact_transcript(
    entries: list[tuple[float, float, str]], *, window_seconds: float = 30, budget: int = 28000
) -> str:
    if not entries:
        return ""
    grouped: dict[int, list[str]] = {}
    for start, _end, text in entries:
        grouped.setdefault(int(start // window_seconds), []).append(text)
    lines: list[str] = []
    used = 0
    for window in sorted(grouped):
        text = re.sub(r"\s+", " ", " ".join(grouped[window])).strip()
        if len(text) > 360:
            text = text[:360].rstrip() + "..."
        start = window * window_seconds
        end_time = _format_time(start + window_seconds)
        line = f"[{_format_time(start)}-{end_time}] {text}"
        if used + len(line) > budget:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def fallback_longform_plan(duration: float, series_title: str) -> LongformPlan:
    segments: list[LongformSegment] = []
    cursor = 0.0
    index = 1
    while cursor < duration - 8 and len(segments) < 12:
        narration_end = min(cursor + 90, duration)
        if narration_end - cursor >= 8:
            segments.append(
                LongformSegment(
                    id=f"LF{index:02d}",
                    start=round(cursor, 3),
                    end=round(narration_end, 3),
                    mode="narration",
                    narration="这一段先交代人物关系和接下来冲突的起因\uff0c正片马上开始。",
                    reason="mock 过渡解说",
                )
            )
            index += 1
        original_start = narration_end
        original_end = min(original_start + 150, duration)
        if original_end - original_start >= 5:
            segments.append(
                LongformSegment(
                    id=f"LF{index:02d}",
                    start=round(original_start, 3),
                    end=round(original_end, 3),
                    mode="original",
                    reason="mock 关键原声",
                )
            )
            index += 1
        cursor = original_end + 240
    if not any(segment.mode == "original" for segment in segments):
        segments.append(
            LongformSegment(
                id=f"LF{index:02d}",
                start=0,
                end=min(duration, 30),
                mode="original",
                reason="mock 原声兜底",
            )
        )
    target = max(3, min(24, round(duration * 0.35 / 60)))
    return LongformPlan(
        series_title=series_title or "海外剧集",
        cover_title="本集关系彻底失控",
        target_minutes=target,
        segments=segments,
    )


def _plan_prompt(
    series_title: str,
    duration: float,
    transcript: str,
    error_feedback: str = "",
) -> str:
    feedback = f"上一次错误:{error_feedback}\n" if error_feedback else ""
    return f"""
你是服务国内长视频观众的美剧精剪编导。请把一集海外剧剪成 16:9 横屏连续剧情解说\uff0c观众主要下饭观看\uff0c要求剧情连贯、节奏紧凑\uff0c但不能变成整部原片搬运。
剧名:{series_title}
原片时长:{duration:.1f} 秒
英文字幕时间线:
{transcript or '无字幕'}
{feedback}
编辑原则:
- 成片目标 15-24 分钟;如果原片不足 30 分钟,目标为原片 35%-60%。
- original 片段保留原片真实音频,只选重要对白、冲突、反转、情绪高潮和结局;原声时长占成片约 40%-60%。
- narration 片段只在不重要的过渡情节使用中文解说,解说要短、具体、口语化,每段 35-90 字,负责交代人物关系和因果,不要复述每一句台词。
- 片段必须按原片时间升序、不能重叠;可以跳过拖沓情节;开头必须建立本集冲突,结尾必须收束本集结果。
- 血腥暴力、性行为、裸露和露骨黄色内容尽量直接跳过;如果对主线不可跳过,把 censor 设为 true,不要描写刺激性细节。仅出现枪声、武器、争吵、拥抱或亲吻时不得标记 censor。
- 不要使用“震惊”“离谱”“家人们”等短视频套话,不要编造字幕里没有的人物动机和事实。
只返回一个 JSON 对象,不要 Markdown:
{{
  "episode_title":"本集一句话标题",
  "cover_title":"12 字内封面冲突标题",
  "target_minutes":20,
  "segments":[
    {{
      "id":"LF01",
      "start":0,
      "end":120,
      "mode":"narration",
      "narration":"中文解说词",
      "reason":"为什么保留/压缩这段",
      "censor":false
    }},
    {{"id":"LF02","start":120,"end":260,"mode":"original","narration":"","reason":"关键对白","censor":false}}
  ]
}}
""".strip()


def _nearest_boundary(candidates: list[float], value: float, *, tolerance: float) -> float:
    nearby = [candidate for candidate in candidates if abs(candidate - value) <= tolerance]
    if not nearby:
        return value
    return min(nearby, key=lambda candidate: abs(candidate - value))


def snap_plan_to_subtitles(
    plan: LongformPlan, entries: list[tuple[float, float, str]], tolerance: float = 9.0
) -> LongformPlan:
    starts = [start for start, _end, _text in entries]
    ends = [end for _start, end, _text in entries]
    snapped: list[LongformSegment] = []
    for segment in plan.segments:
        start = _nearest_boundary(starts, segment.start, tolerance=tolerance)
        end = _nearest_boundary(ends, segment.end, tolerance=tolerance)
        if end <= start + 2:
            start = segment.start
            end = segment.end
        snapped.append(segment.model_copy(update={"start": round(start, 3), "end": round(end, 3)}))
    previous_end = -1.0
    for segment in snapped:
        if segment.start < previous_end - 0.01:
            return plan
        previous_end = segment.end
    return plan.model_copy(update={"segments": snapped})


def _validate_plan_duration(plan: LongformPlan, duration: float) -> None:
    for segment in plan.segments:
        if segment.end > duration + 0.5:
            raise ValueError(f"{segment.id} 超出原片时长")
    original_ratio = sum(
        segment.duration for segment in plan.segments if segment.mode == "original"
    ) / max(1.0, sum(segment.duration for segment in plan.segments))
    if original_ratio < 0.2:
        raise ValueError("原声片段占比过低")


def generate_plan_with_llm(
    job_id: str,
    series_title: str,
    duration: float,
    entries: list[tuple[float, float, str]],
    acceptance_feedback: str = "",
) -> LongformPlan:
    window_seconds = 60 if duration > 1800 else 30
    transcript = compact_transcript(entries, window_seconds=window_seconds, budget=30000)
    client = LLMClient(job_id)
    error_feedback = ""
    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            text = client.chat_text(
                [
                    {
                        "role": "user",
                        "content": _plan_prompt(
                            series_title,
                            duration,
                            transcript,
                            "\n".join(
                                item for item in (error_feedback, acceptance_feedback) if item
                            ),
                        ),
                    }
                ],
                stage="longform_plan",
                json_response=True,
            )
            payload = _extract_json(text)
            payload["series_title"] = series_title
            plan = LongformPlan.model_validate(payload)
            plan = snap_plan_to_subtitles(plan, entries)
            _validate_plan_duration(plan, duration)
            return plan
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            last_error = exc
            error_feedback = str(exc)
    if last_error is not None:
        raise ValueError(f"长解说编辑计划生成失败:{last_error}")
    raise ValueError("长解说编辑计划生成失败")


def _translation_prompt(items: list[dict[str, Any]]) -> str:
    return f"""
你是美剧字幕翻译。把英文字幕译成自然、口语化、简洁的简体中文;保留人名和关键梗,不要解释,不要漏句。
只返回 JSON 对象:{{"translations":[{{"index":0,"text":"中文"}}]}}
输入:
{json.dumps(items, ensure_ascii=False)}
""".strip()


def original_cue_indexes(entries: list[tuple[float, float, str]], plan: LongformPlan) -> list[int]:
    indexes: set[int] = set()
    original_ranges = [
        (segment.start, segment.end) for segment in plan.segments if segment.mode == "original"
    ]
    for index, (start, end, _text) in enumerate(entries):
        if any(
            end > range_start and start < range_end for range_start, range_end in original_ranges
        ):
            indexes.add(index)
    return sorted(indexes)


def translate_original_cues(
    job_id: str,
    entries: list[tuple[float, float, str]],
    plan: LongformPlan,
) -> dict[int, str]:
    if get_settings().llm_provider == "mock":
        return {}
    indexes = original_cue_indexes(entries, plan)
    if not indexes:
        return {}
    client = LLMClient(job_id)
    translations: dict[int, str] = {}
    chunk_size = 180
    for offset in range(0, len(indexes), chunk_size):
        chunk_indexes = indexes[offset : offset + chunk_size]
        items = [{"index": index, "text": entries[index][2]} for index in chunk_indexes]
        try:
            response = client.chat_text(
                [{"role": "user", "content": _translation_prompt(items)}],
                stage="longform_translate",
                json_response=True,
            )
            payload = _extract_json(response)
        except (
            LLMBudgetExceeded,
            OpenAIError,
            httpx.HTTPError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ):
            break
        values = payload.get("translations", [])
        if not isinstance(values, list):
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            try:
                index = int(str(item.get("index") or ""))
                text = str(item.get("text") or "").strip()
            except (TypeError, ValueError):
                continue
            if index in indexes and text:
                translations[index] = text
    return translations


def longform_plan_job(job_id: str) -> LongformPlan:
    settings = get_settings()
    job_dir = settings.jobs_dir / job_id
    meta_path = job_dir / "meta.json"
    if not meta_path.exists():
        raise FileNotFoundError("缺少 ingest 元数据")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    duration = float(meta.get("duration") or 0)
    series_title = str(meta.get("title") or "海外剧集")
    if duration <= 0:
        raise ValueError("剧集时长无效")
    subtitle_path = job_dir / "raw.en.srt"
    entries = (
        parse_srt_entries(subtitle_path.read_text(encoding="utf-8", errors="replace"))
        if subtitle_path.exists()
        else []
    )
    if not entries:
        raise FileNotFoundError("缺少英文字幕\uff0c无法保证长解说剧情连贯")
    report = None
    if settings.llm_provider == "mock":
        plan = fallback_longform_plan(duration, series_title)
    else:
        from clipforge.pipeline.longform_acceptance import (
            accept_longform_plan,
            acceptance_feedback,
            dump_longform_acceptance,
            load_longform_acceptance,
        )
        from clipforge.pipeline.longform_moderation import moderate_longform_plan

        feedback = ""
        acceptance_path = job_dir / "longform_acceptance.json"
        if acceptance_path.exists():
            try:
                feedback = acceptance_feedback(load_longform_acceptance(acceptance_path))
            except ValueError:
                feedback = ""
        plan = fallback_longform_plan(duration, series_title)
        for attempt in range(2):
            plan = generate_plan_with_llm(
                job_id,
                series_title,
                duration,
                entries,
                acceptance_feedback=feedback,
            )
            if attempt:
                shutil.rmtree(job_dir / "moderation_frames", ignore_errors=True)
                (job_dir / "moderation_sheet.jpg").unlink(missing_ok=True)
                (job_dir / "longform_moderation.json").unlink(missing_ok=True)
            plan = moderate_longform_plan(job_id, plan)
            report = accept_longform_plan(job_id, plan, duration, entries)
            if report.green:
                break
            feedback = acceptance_feedback(report)
            if attempt == 1:
                break
        if report is not None:
            dump_longform_acceptance(acceptance_path, report)
    dump_longform_plan(job_dir / "longform_plan.json", plan)
    acceptance_green = report is None or report.green
    translations = translate_original_cues(job_id, entries, plan) if acceptance_green else {}
    (job_dir / "longform_translations.json").write_text(
        json.dumps(
            {str(key): value for key, value in translations.items()}, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )
    return plan


def ensure_longform_translations(
    job_id: str, job_dir: Path, entries: list[tuple[float, float, str]], plan: LongformPlan
) -> None:
    translations_path = job_dir / "longform_translations.json"
    existing: dict[int, str] = {}
    if translations_path.exists():
        try:
            payload = json.loads(translations_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            for key, value in payload.items():
                try:
                    index = int(str(key))
                except (TypeError, ValueError):
                    continue
                text = str(value).strip()
                if text:
                    existing[index] = text
    required_indexes = set(original_cue_indexes(entries, plan))
    if existing and required_indexes.issubset(existing):
        return
    recovered = translate_original_cues(job_id, entries, plan)
    merged = {**existing, **recovered}
    if merged or not translations_path.exists():
        translations_path.write_text(
            json.dumps(
                {str(key): value for key, value in merged.items()},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


def longform_tts_job(job_id: str) -> LongformPlan:
    job_dir = get_settings().jobs_dir / job_id
    plan_path = job_dir / "longform_plan.json"
    plan = load_longform_plan(plan_path)
    subtitle_path = job_dir / "raw.en.srt"
    entries = (
        parse_srt_entries(subtitle_path.read_text(encoding="utf-8", errors="replace"))
        if subtitle_path.exists()
        else []
    )
    ensure_longform_translations(job_id, job_dir, entries, plan)
    updated: list[LongformSegment] = []
    narration_index = 0
    for segment in plan.segments:
        if segment.mode != "narration":
            updated.append(segment)
            continue
        narration_index += 1
        audio_path = job_dir / "audio" / f"{segment.id}.mp3"
        if not audio_path.exists():
            synthesize_text(segment.narration, audio_path, narration_index)
        duration = media_duration(audio_path)
        updated.append(
            segment.model_copy(
                update={
                    "audio_path": f"audio/{segment.id}.mp3",
                    "audio_duration": round(duration, 3),
                }
            )
        )
    result = plan.model_copy(update={"segments": updated})
    dump_longform_plan(plan_path, result)
    return result


def validate_longform_plan_ready(plan: LongformPlan) -> None:
    original_seconds = sum(
        segment.duration for segment in plan.segments if segment.mode == "original"
    )
    narration_seconds = sum(
        float(segment.audio_duration or 0)
        for segment in plan.segments
        if segment.mode == "narration"
    )
    estimated = original_seconds + narration_seconds
    if estimated < 120:
        raise ValueError("长解说成片预计不足 2 分钟")
    if original_seconds / max(1.0, estimated) < 0.25:
        raise ValueError("长解说原声占比过低")
    missing = [
        segment.id
        for segment in plan.segments
        if segment.mode == "narration" and not segment.audio_path
    ]
    if missing:
        raise ValueError(f"缺少解说音频:{','.join(missing)}")
