import json
import re
import shutil
from pathlib import Path
from typing import Any, Literal

import httpx
from openai import OpenAIError
from pydantic import BaseModel, Field, field_validator, model_validator

from clipforge.config import get_settings
from clipforge.db import get_job
from clipforge.llm_client import LLMBudgetExceeded, LLMClient
from clipforge.pipeline.analyze import _extract_json, parse_srt_entries
from clipforge.pipeline.common import media_duration
from clipforge.pipeline.tts import synthesize_text

SegmentMode = Literal["original", "narration"]
SegmentKind = Literal["story", "cold_open"]
COLD_OPEN_MIN_SECONDS = 4.0
COLD_OPEN_MAX_SECONDS = 10.0
COLD_OPEN_DURATION_EPSILON = 0.01


def valid_cold_open_duration(duration: float) -> bool:
    return (
        COLD_OPEN_MIN_SECONDS - COLD_OPEN_DURATION_EPSILON
        <= duration
        <= COLD_OPEN_MAX_SECONDS + COLD_OPEN_DURATION_EPSILON
    )


class LongformSegment(BaseModel):
    id: str
    start: float = Field(ge=0)
    end: float
    mode: SegmentMode
    kind: SegmentKind = "story"
    narration: str = ""
    viewpoint: bool = False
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
    publish_title: str = ""
    publish_body: str = ""
    publish_hashtags: list[str] = Field(default_factory=list)
    target_minutes: int = Field(default=20, ge=3, le=60)
    character_aliases: dict[str, str] = Field(default_factory=dict)
    segments: list[LongformSegment]

    @field_validator("publish_hashtags", mode="before")
    @classmethod
    def normalize_publish_hashtags(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in re.split(r"[,\uff0c\s]+", value) if item.strip()]
        return value

    @model_validator(mode="after")
    def validate_plan(self) -> "LongformPlan":
        if not self.segments:
            raise ValueError("长解说编辑计划为空")
        if not any(segment.mode == "original" for segment in self.segments):
            raise ValueError("长解说编辑计划缺少原声片段")
        story_segments = self.segments
        if self.segments[0].kind == "cold_open":
            cold_open = self.segments[0]
            if cold_open.mode != "original":
                raise ValueError("冷开场必须保留原声")
            if not valid_cold_open_duration(cold_open.duration):
                raise ValueError("冷开场必须为 4-10 秒")
            story_segments = self.segments[1:]
            if not story_segments:
                raise ValueError("冷开场后缺少正片分段")
        if any(segment.kind == "cold_open" for segment in story_segments):
            raise ValueError("冷开场只能是第一个分段")
        previous_end = -1.0
        for index, segment in enumerate(self.segments, start=1):
            if segment.kind != "cold_open":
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
    insight_templates = (
        "真正的问题不是表面争吵\uff0c而是每个人都在逃避代价;这段先交代人物关系和冲突起因\uff0c后面所有选择都有因果。",
        "关键不在谁先发火\uff0c而在谁掌握秘密;这段把被跳过的人物动机补齐\uff0c观众才能看懂后面的反转。",
    )
    narration_index = 0
    while cursor < duration - 8 and len(segments) < 12:
        narration_end = min(cursor + 90, duration)
        if narration_end - cursor >= 8:
            segments.append(
                LongformSegment(
                    id=f"LF{index:02d}",
                    start=round(cursor, 3),
                    end=round(narration_end, 3),
                    mode="narration",
                    narration=insight_templates[narration_index % len(insight_templates)],
                    viewpoint=True,
                    reason="mock 过渡解说",
                )
            )
            narration_index += 1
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
    first_original = next(segment for segment in segments if segment.mode == "original")
    cold_open = first_original.model_copy(
        update={
            "id": "LF00",
            "kind": "cold_open",
            "end": min(first_original.start + 8, first_original.end),
            "reason": "mock 冷开场",
        }
    )
    target = max(3, min(24, round(duration * 0.35 / 60)))
    return LongformPlan(
        series_title=series_title or "海外剧集",
        cover_title="本集关系彻底失控",
        target_minutes=target,
        segments=[cold_open, *segments],
    )


def _series_alias_path(job_id: str) -> Path | None:
    job = get_job(job_id) or {}
    source_value = str(job.get("source_value") or "")
    if not source_value:
        return None
    source_path = Path(source_value)
    season_dir = source_path.parent
    if not season_dir.name.upper().startswith("S"):
        return None
    series_dir = season_dir.parent
    if not series_dir.name:
        return None
    return series_dir / "character_aliases.json"


def load_series_character_aliases(job_id: str) -> dict[str, str]:
    path = _series_alias_path(job_id)
    if path is None or not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(name).strip(): str(alias).strip()
        for name, alias in payload.items()
        if str(name).strip() and str(alias).strip()
    }


def save_series_character_aliases(job_id: str, aliases: dict[str, str]) -> None:
    path = _series_alias_path(job_id)
    if path is None or not aliases:
        return
    existing = load_series_character_aliases(job_id)
    merged = {**aliases, **existing}
    if merged == existing and path.exists():
        return
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")


def _plan_prompt(
    series_title: str,
    duration: float,
    transcript: str,
    error_feedback: str = "",
    existing_aliases: dict[str, str] | None = None,
) -> str:
    feedback = f"上一次错误:{error_feedback}\n" if error_feedback else ""
    alias_text = json.dumps(existing_aliases or {}, ensure_ascii=False)
    return f"""
你是服务国内长视频观众的美剧精剪编导。请把一集海外剧剪成 16:9 横屏连续剧情解说\uff0c观众主要下饭观看\uff0c第一优先级是看懂剧情\uff0c同时要有专业影视解说号的抓人节奏\uff0c不能变成整部原片搬运。
剧名:{series_title}
原片时长:{duration:.1f} 秒
英文字幕时间线:
{transcript or '无字幕'}
{feedback}
编辑原则:
- 成片目标 18-28 分钟;如果原片不足 30 分钟,目标为原片 40%-65%。宁可稍长,也不能压缩到观众看不懂因果。
- 第一个分段必须是 kind="cold_open" 的 original 冷开场:从本集后段挑 4-10 秒最有张力的画面/台词,前 2 秒内必须出现异常、冲突、威胁或强问题,前 5 秒必须让没看过原片的观众知道“有什么不对劲”;不得泄露最终真凶、死亡对象或最大谜底;它可复制后文片段。LF02 起才是正片 story 分段。
- LF02 起的 story 片段必须按原片时间升序、不能重叠;可以跳过拖沓情节,但每跳过一段影响理解的因果必须用解说补齐;开头必须建立人物和本集冲突,中段持续升级,结尾必须收束本集结果,并用一句话引出后续悬念;没看过原片或前几集的新观众也必须不靠弹幕/评论区就能看懂。
- original 片段保留原片真实音频,只选重要对白、冲突、反转、情绪高潮、核心金句、强音效动作戏和结局;原声时长占成片约 45%-65%。情绪爆发、毒舌金句、反转揭晓和动作音效必须优先原声,不要用解说盖住。
- narration 片段只在过渡情节使用中文解说,解说要短、具体、口语化,每段 35-90 字,负责交代人物关系、心理动机和因果,不复述观众能直接看懂的台词;连续解说不能超过 2 段,关键反转前后要给原声留 2-3 秒呼吸感。解说过密会像流水账,过少又会断片,必须恰到好处。
- 解说必须有自己的独立见解,不能只是剧情复读:至少 2 段 narration 要输出明确观点并标记 "viewpoint":true;若全片只有 1 段 narration,这一段也必须是观点输出。观点要基于已发生剧情,分布在开场后和中后段,至少 1 段必须出现在原片 40% 进度之后,不要堆在开头。可以使用“真正的问题不是…而是…”“关键不在…而在…”“这说明…”等自然表达,但不要机械重复模板。
- 每段 narration 要么是必要因果桥,要么是重点剪辑后的观点输出;删掉没信息量的过渡句。original 片段的 reason 必须说清为什么这是重点戏(冲突升级、人物揭露、伏笔、反转或结局)。
- 人物不要反复念英文长名。为重要角色建立 2-4 字中文代称(职业、关系或外形特征,如“落魄老爸”“毒舌闺蜜”“酒店经理”),解说里首次可写“原名(代称)”,之后统一用代称。已有代称必须原样复用:{alias_text}
- 血腥暴力、性行为、裸露和露骨黄色内容尽量直接跳过;如果对主线不可跳过,把 censor 设为 true,不要描写刺激性细节。仅出现枪声、武器、争吵、拥抱或亲吻时不得标记 censor。
- 不要使用“震惊”“离谱”“家人们”等短视频套话,不要编造字幕里没有的人物动机和事实。
只返回一个 JSON 对象,不要 Markdown:
{{
  "episode_title":"本集一句话标题",
  "cover_title":"12 字内封面冲突标题",
  "publish_title":"20 字内平台标题,明确集数和冲突,不标题党",
  "publish_body":"45-80 字发布正文,告诉新观众剧名/集数、这一集从哪里讲起、核心冲突是什么、为什么值得看,不写话题标签",
  "publish_hashtags":["剧名","美剧解说","剧集精剪","长视频"],
  "target_minutes":22,
  "character_aliases":{{"英文或中文原名":"中文代称"}},
  "segments":[
    {{"id":"LF01","start":1800,"end":1807,"mode":"original","kind":"cold_open","narration":"","reason":"本集最强悬念画面,不泄底","censor":false}},
    {{
      "id":"LF02",
      "start":0,
      "end":120,
      "mode":"narration",
      "kind":"story",
      "narration":"中文解说词",
      "viewpoint":true,
      "reason":"为什么保留/压缩这段",
      "censor":false
    }},
    {{"id":"LF03","start":120,"end":260,"mode":"original","kind":"story","narration":"","reason":"关键对白","censor":false}}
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
        if end <= start + 2 or (
            segment.kind == "cold_open" and not valid_cold_open_duration(end - start)
        ):
            start = segment.start
            end = segment.end
        if segment.kind == "cold_open" and (start, end) != (segment.start, segment.end):
            overlap = min(end, segment.end) - max(start, segment.start)
            if overlap < segment.duration * 0.5:
                start = segment.start
                end = segment.end
        if segment.kind == "cold_open":
            snapped.append(segment.model_copy(update={"start": start, "end": end}))
        else:
            snapped.append(
                segment.model_copy(update={"start": round(start, 3), "end": round(end, 3)})
            )
    previous_end = -1.0
    for segment in snapped:
        if segment.kind == "cold_open":
            continue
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
    existing_aliases: dict[str, str] | None = None,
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
                            existing_aliases=existing_aliases,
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
    required_indexes: list[int] | None = None,
) -> dict[int, str]:
    if get_settings().llm_provider == "mock":
        return {}
    indexes = (
        required_indexes if required_indexes is not None else original_cue_indexes(entries, plan)
    )
    if not indexes:
        return {}
    index_set = set(indexes)
    client = LLMClient(job_id)
    translations: dict[int, str] = {}
    chunk_size = 80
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
        except LLMBudgetExceeded:
            break
        except (
            OpenAIError,
            httpx.HTTPError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ):
            continue
        values = payload.get("translations", [])
        if not isinstance(values, list):
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            raw_index = item.get("index")
            if raw_index is None:
                continue
            try:
                index = int(str(raw_index))
                text = str(item.get("text") or "").strip()
            except (TypeError, ValueError):
                continue
            if index in index_set and text:
                translations[index] = text
    return translations


def _generate_accepted_llm_plan(
    job_id: str,
    series_title: str,
    duration: float,
    entries: list[tuple[float, float, str]],
    initial_feedback: str,
    job_dir: Path,
) -> tuple[LongformPlan, Any]:
    from clipforge.pipeline.longform_acceptance import accept_longform_plan, acceptance_feedback
    from clipforge.pipeline.longform_moderation import moderate_longform_plan

    feedback = initial_feedback
    report = None
    plan = fallback_longform_plan(duration, series_title)
    existing_aliases = load_series_character_aliases(job_id)
    for attempt in range(2):
        plan = generate_plan_with_llm(
            job_id,
            series_title,
            duration,
            entries,
            acceptance_feedback=feedback,
            existing_aliases=existing_aliases,
        )
        if attempt:
            shutil.rmtree(job_dir / "moderation_frames", ignore_errors=True)
            (job_dir / "moderation_sheet.jpg").unlink(missing_ok=True)
            (job_dir / "longform_moderation.json").unlink(missing_ok=True)
        plan = moderate_longform_plan(job_id, plan)
        report = accept_longform_plan(job_id, plan, duration, entries)
        if report.green or attempt == 1:
            break
        feedback = acceptance_feedback(report)
    if plan.character_aliases:
        save_series_character_aliases(job_id, plan.character_aliases)
    return plan, report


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
            acceptance_feedback,
            dump_longform_acceptance,
            load_longform_acceptance,
        )

        feedback = ""
        acceptance_path = job_dir / "longform_acceptance.json"
        if acceptance_path.exists():
            try:
                feedback = acceptance_feedback(load_longform_acceptance(acceptance_path))
            except ValueError:
                feedback = ""
        plan, report = _generate_accepted_llm_plan(
            job_id, series_title, duration, entries, feedback, job_dir
        )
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
    missing_indexes = sorted(required_indexes - set(existing))
    if not missing_indexes:
        return
    recovered = translate_original_cues(job_id, entries, plan, missing_indexes)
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
