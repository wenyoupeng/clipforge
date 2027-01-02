import json
from pathlib import Path
from typing import Any, Literal

import httpx
from openai import OpenAIError
from pydantic import BaseModel, Field

from clipforge.llm_client import LLMClient
from clipforge.pipeline.analyze import _extract_json
from clipforge.pipeline.longform import (
    LongformPlan,
    LongformSegment,
    compact_transcript,
    valid_cold_open_duration,
)


class AcceptanceIssue(BaseModel):
    severity: Literal["red", "yellow"] = "yellow"
    check: str
    segment_id: str = ""
    message: str
    suggestion: str = ""


class LongformAcceptance(BaseModel):
    green: bool
    score: int = Field(ge=0, le=100)
    summary: str
    issues: list[AcceptanceIssue] = []
    source: str = "deterministic+llm"


def dump_longform_acceptance(path: Path, report: LongformAcceptance) -> None:
    path.write_text(report.model_dump_json(indent=2), encoding="utf-8")


def load_longform_acceptance(path: Path) -> LongformAcceptance:
    return LongformAcceptance.model_validate_json(path.read_text(encoding="utf-8"))


def acceptance_feedback(report: LongformAcceptance, limit: int = 4) -> str:
    lines = []
    for issue in report.issues[:limit]:
        location = f"{issue.segment_id}: " if issue.segment_id else ""
        lines.append(f"- {location}{issue.message}; 建议:{issue.suggestion or '重新规划这一段'}")
    return "\n".join(lines)


def _story_segments(plan: LongformPlan) -> list[LongformSegment]:
    return [segment for segment in plan.segments if segment.kind != "cold_open"]


def _cold_open_issues(plan: LongformPlan) -> list[AcceptanceIssue]:
    first = plan.segments[0] if plan.segments else None
    if first is None or first.kind != "cold_open":
        return [
            AcceptanceIssue(
                severity="red",
                check="cold_open",
                segment_id=first.id if first else "",
                message="缺少 4-10 秒原声冷开场,长视频开头无法先抓住观众",
                suggestion="从本集后段挑选一个不泄底的高张力原声瞬间作为 LF01,再从头讲正片",
            )
        ]
    issues: list[AcceptanceIssue] = []
    if first.mode != "original":
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="cold_open_original",
                segment_id=first.id,
                message="冷开场没有保留原声,冲击力和真实感不足",
                suggestion="冷开场必须直接使用原片画面和音频",
            )
        )
    if not valid_cold_open_duration(first.duration):
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="cold_open_length",
                segment_id=first.id,
                message="冷开场不在 4-10 秒范围内,要么抓不住观众,要么拖延进入正片",
                suggestion="压到 4-10 秒,只保留最有张力的一瞬",
            )
        )
    return issues


def _alias_issues(plan: LongformPlan) -> list[AcceptanceIssue]:
    if plan.character_aliases:
        return []
    return [
        AcceptanceIssue(
            severity="yellow",
            check="character_aliases",
            message="没有给重要人物建立中文代称,观众可能记不住英文长名",
            suggestion="为主要角色使用稳定的职业、关系或外形代称,并在整季复用",
        )
    ]


OPINION_MARKERS = (
    "真正的问题",
    "关键不在",
    "关键不是",
    "这说明",
    "讽刺的是",
    "本质上",
    "意味着",
    "值得注意",
    "看似",
    "其实",
    "更像是",
)


def has_independent_viewpoint(segment: LongformSegment) -> bool:
    compact = " ".join(segment.narration.split())
    return len(compact) >= 35 and (
        segment.viewpoint or any(marker in compact for marker in OPINION_MARKERS)
    )


def _viewpoint_issues(plan: LongformPlan, duration: float) -> list[AcceptanceIssue]:
    narration_count = sum(
        1 for segment in plan.segments if segment.mode == "narration" and segment.narration.strip()
    )
    if narration_count == 0:
        return []
    viewpoint_segments = [
        segment
        for segment in plan.segments
        if segment.mode == "narration" and has_independent_viewpoint(segment)
    ]
    viewpoint_texts = {" ".join(segment.narration.split()) for segment in viewpoint_segments}
    required = min(2, narration_count)
    if len(viewpoint_texts) < required:
        return [
            AcceptanceIssue(
                severity="red",
                check="independent_viewpoint",
                message="解说缺少足够的独立观点输出,成品容易只是剧情复述",
                suggestion="至少在开场后和中后段各加入一段基于剧情的明确判断,并在编辑计划中标记 viewpoint",
            )
        ]
    if required >= 2 and not any(segment.start >= duration * 0.4 for segment in viewpoint_segments):
        return [
            AcceptanceIssue(
                severity="red",
                check="viewpoint_distribution",
                message="独立观点都集中在开头,中后段缺少重点剪辑后的判断输出",
                suggestion="把至少一段 viewpoint 解说放到原片 40% 进度之后,围绕人物动机、矛盾本质或行为代价展开",
            )
        ]
    return []


def _coverage_issues(plan: LongformPlan, duration: float) -> list[AcceptanceIssue]:
    zone_count = 5
    covered = set()
    for segment in _story_segments(plan):
        for zone in range(zone_count):
            zone_start = duration * zone / zone_count
            zone_end = duration * (zone + 1) / zone_count
            if segment.end > zone_start and segment.start < zone_end:
                covered.add(zone)
    missing_zones = [zone + 1 for zone in range(zone_count) if zone not in covered]
    if len(missing_zones) >= 2:
        return [
            AcceptanceIssue(
                severity="red",
                check="coverage",
                message=f"原片有 {len(missing_zones)} 个连续阶段完全没有覆盖,剧情容易跳脱",
                suggestion="每个关键剧情阶段至少保留原声或用解说明确补齐",
            )
        ]
    if missing_zones:
        return [
            AcceptanceIssue(
                severity="yellow",
                check="coverage",
                message=f"第 {missing_zones[0]} 阶段没有覆盖,需要确认是否有解说承接",
                suggestion="如果该阶段有因果变化,用一段简短解说补桥",
            )
        ]
    return []


def _narration_issues(plan: LongformPlan) -> list[AcceptanceIssue]:
    issues: list[AcceptanceIssue] = []
    narration_run = 0
    for segment in plan.segments:
        if segment.mode != "narration":
            narration_run = 0
            continue
        narration_run += 1
        if narration_run >= 3:
            issues.append(
                AcceptanceIssue(
                    severity="yellow",
                    check="narration_run",
                    segment_id=segment.id,
                    message="连续多段都是解说,容易变成流水账并丢失真实感",
                    suggestion="穿插关键原声片段,让观众看到情绪和冲突",
                )
            )
            narration_run = 0
    seen_narration: set[str] = set()
    for segment in plan.segments:
        text = " ".join(segment.narration.split())
        if not text:
            continue
        if text in seen_narration:
            issues.append(
                AcceptanceIssue(
                    severity="yellow",
                    check="repeated_narration",
                    segment_id=segment.id,
                    message="解说词重复,无法有效承接剧情",
                    suggestion="改写为具体的人物行动、原因或后果",
                )
            )
        seen_narration.add(text)
        generic_markers = ("这一段先交代", "正片马上开始", "事情变得复杂")
        if any(marker in text for marker in generic_markers) and len(text) < 45:
            issues.append(
                AcceptanceIssue(
                    severity="yellow",
                    check="generic_narration",
                    segment_id=segment.id,
                    message="解说过于泛化,观众无法理解跳过剧情之间的因果",
                    suggestion="写清谁做了什么、为什么、导致什么后果",
                )
            )
    return issues


def structural_acceptance(plan: LongformPlan, duration: float) -> list[AcceptanceIssue]:
    issues: list[AcceptanceIssue] = []
    if duration <= 0:
        return [
            AcceptanceIssue(
                severity="red",
                check="duration",
                message="原片时长无效,无法验收剧情完整性",
                suggestion="重新导入并检查视频元数据",
            )
        ]
    if not plan.segments:
        return [
            AcceptanceIssue(
                severity="red",
                check="segments",
                message="编辑计划没有任何分段,无法形成连续故事",
                suggestion="重新生成完整编辑计划",
            )
        ]
    story_segments = _story_segments(plan)
    if not story_segments:
        return [
            AcceptanceIssue(
                severity="red",
                check="segments",
                message="冷开场后没有正片分段,无法形成连续故事",
                suggestion="补充完整的正片 story 分段",
            )
        ]
    issues.extend(_cold_open_issues(plan))
    issues.extend(_alias_issues(plan))
    first = story_segments[0]
    last = story_segments[-1]
    if first.start > duration * 0.12:
        issues.append(
            AcceptanceIssue(
                severity="yellow",
                check="opening",
                segment_id=first.id,
                message="开头跳过过多原片,观众可能缺少人物和背景铺垫",
                suggestion="保留开场建立人物关系的片段,或在第一段解说明确交代背景",
            )
        )
    if last.end < duration * 0.78:
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="ending",
                segment_id=last.id,
                message="编辑计划没有覆盖原片后段,故事结果缺失,成品会像半路截断",
                suggestion="补充结尾冲突、反转或结果收束片段",
            )
        )
    previous_end = first.end
    for segment in story_segments[1:]:
        gap = max(0.0, segment.start - previous_end)
        if gap >= duration * 0.2:
            issues.append(
                AcceptanceIssue(
                    severity="red",
                    check="continuity_hole",
                    segment_id=segment.id,
                    message=f"第 {previous_end/60:.1f} 到 {segment.start/60:.1f} 分钟完全跳过,前后剧情可能断裂",
                    suggestion="用原声片段或具体解说补齐这段因果变化,不要直接硬跳",
                )
            )
        elif gap >= duration * 0.08:
            issues.append(
                AcceptanceIssue(
                    severity="yellow",
                    check="continuity_gap",
                    segment_id=segment.id,
                    message=f"第 {previous_end/60:.1f} 到 {segment.start/60:.1f} 分钟存在较大跳过,需要确认解说承接",
                    suggestion="如果这段有人物关系或冲突变化,补一句具体因果解说",
                )
            )
        previous_end = max(previous_end, segment.end)
    issues.extend(_coverage_issues(plan, duration))
    issues.extend(_narration_issues(plan))
    issues.extend(_viewpoint_issues(plan, duration))
    return issues


def _acceptance_prompt(
    plan: LongformPlan,
    duration: float,
    entries: list[tuple[float, float, str]],
    structural_issues: list[AcceptanceIssue],
) -> str:
    window = 60 if duration > 1800 else 30
    transcript = compact_transcript(entries, window_seconds=window, budget=30000)
    segment_lines = []
    for segment in plan.segments:
        narration = segment.narration or "-"
        segment_lines.append(
            f"{segment.id} [{segment.start:.0f}-{segment.end:.0f}] {segment.kind}/{segment.mode}: {narration} ({segment.reason})"
        )
    structural_text = (
        "\n".join(
            f"- {issue.severity}/{issue.check}: {issue.message}" for issue in structural_issues
        )
        or "无"
    )
    return f"""
你是独立剧情验收官,不是剪辑编导。你只负责验收一集美剧精剪计划是否会让观众觉得故事不连贯、剧情跳脱或结局缺失,不要夸它。
剧名:{plan.series_title}
原片时长:{duration:.1f} 秒
完整字幕压缩时间线:
{transcript or '无字幕'}
发布标题:{plan.publish_title or plan.cover_title}
发布正文:{plan.publish_body or '未生成'}
发布话题:{', '.join(plan.publish_hashtags) if plan.publish_hashtags else '未生成'}
编辑计划:
{chr(10).join(segment_lines)}
结构性检查提示:
{structural_text}
验收重点:
- 跳过的人物关系、冲突起因或关键转折是否被解说明确补齐。
- original/narration 排列是否能形成“铺垫→冲突→反转→结果”的连续因果链。
- 是否存在只讲前半集、漏掉结尾、突然跳场景/跳人物、解说重复空泛的问题。
- 必须代入一个完全没看过原片、也没看过前几集的新观众:人物是谁、为什么冲突、每个转折怎么发生,是否需要额外背景才能懂。
- 前 5 秒是否足够抓人:冷开场第一瞬是否出现异常、冲突、威胁、强疑问或高情绪;若开头只是缓慢铺垫、空镜或听不清对白,应明确扣分。
- 成片是否有清晰层次感:冷开场钩子→背景/人物→冲突升级→反转/高潮→结果和后续悬念;若只是时间线流水账或原片拼接,应扣分。
- 解说是否恰到好处:是否补齐新观众必需的背景、心理动机和因果,又不盖住关键原声、不把每一句台词复述一遍、不过度灌观点。
- 发布标题、正文和话题是否齐整且有运营价值:标题要交代剧名/集数/核心冲突但不能标题党,正文要帮助新观众入戏,话题要包含剧名和精准内容分类。
- LF01 是否是不泄底的高张力原声冷开场;正片是否从 LF02 起重新按时间线讲清楚。
- 人物是否使用稳定、好记的中文代称,而不是反复念英文长名。
- 情绪爆发、核心金句、反转揭晓和动作音效是否保留原声;解说是否盖住这些关键瞬间。
- 是否为了压缩时长删掉理解主线必需的因果;宁可稍长,也不能让观众看不懂。
- 解说是否只有剧情复述而缺少独立观点;重点剪辑后是否讲清人物动机、矛盾本质或行为代价;观点是否分布在开头之后和中后段,而不是全部堆在开场。
- 不要把正常删减拖沓情节误判为跳脱;只有影响理解时才报 red。
评分 0-100;green 只有“没看过前情的新观众不按暂停也能理解主线,且前 5 秒有明确吸引力、结构有层次、解说密度合适”时才为 true。
只返回 JSON,不要 Markdown:
{{"green":true,"score":88,"summary":"一句话结论","issues":[{{"severity":"yellow","check":"causality","segment_id":"LF01","message":"具体问题","suggestion":"具体改法"}}]}}
""".strip()


def _issues_from_llm_payload(payload: dict[str, Any]) -> list[AcceptanceIssue]:
    values = payload.get("issues", [])
    issues: list[AcceptanceIssue] = []
    if not isinstance(values, list):
        return issues
    for item in values:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "yellow")
        issues.append(
            AcceptanceIssue(
                severity="red" if severity == "red" else "yellow",
                check=str(item.get("check") or "llm"),
                segment_id=str(item.get("segment_id") or ""),
                message=str(item.get("message") or "剧情连贯性存疑"),
                suggestion=str(item.get("suggestion") or ""),
            )
        )
    return issues


def request_llm_acceptance(
    job_id: str,
    plan: LongformPlan,
    duration: float,
    entries: list[tuple[float, float, str]],
    structural_issues: list[AcceptanceIssue],
) -> LongformAcceptance:
    response = LLMClient(job_id).chat_text(
        [
            {
                "role": "user",
                "content": _acceptance_prompt(plan, duration, entries, structural_issues),
            }
        ],
        stage="longform_acceptance",
        model_kind="acceptance",
        json_response=True,
    )
    payload = _extract_json(response)
    issues = _issues_from_llm_payload(payload)
    try:
        score = int(float(str(payload.get("score") or 0)))
    except (TypeError, ValueError):
        score = 0
    return LongformAcceptance(
        green=bool(payload.get("green")),
        score=max(0, min(100, score)),
        summary=str(payload.get("summary") or "LLM 验收完成"),
        issues=issues,
    )


def accept_longform_plan(
    job_id: str,
    plan: LongformPlan,
    duration: float,
    entries: list[tuple[float, float, str]],
    *,
    use_llm: bool = True,
) -> LongformAcceptance:
    structural_issues = structural_acceptance(plan, duration)
    llm_report: LongformAcceptance | None = None
    llm_error = ""
    if use_llm:
        try:
            llm_report = request_llm_acceptance(job_id, plan, duration, entries, structural_issues)
        except (
            OpenAIError,
            httpx.HTTPError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            llm_error = str(exc)
    issues = structural_issues + (llm_report.issues if llm_report else [])
    if llm_error:
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="acceptance_unavailable",
                message="独立验收模型调用失败,无法确认剧情连贯",
                suggestion="检查模型网关或稍后重新验收",
            )
        )
    score = llm_report.score if llm_report else 70
    if any(issue.severity == "red" for issue in issues):
        score = min(score, 55)
    green = not any(issue.severity == "red" for issue in issues) and score >= 70
    if llm_report is not None:
        green = green and llm_report.green
    summary = llm_report.summary if llm_report else "仅完成结构性验收"
    if structural_issues and not llm_report:
        summary = structural_issues[0].message
    return LongformAcceptance(
        green=green,
        score=score,
        summary=summary,
        issues=issues,
        source="deterministic+llm" if llm_report else "deterministic",
    )
