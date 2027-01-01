import json
import logging
from pathlib import Path
from typing import Any, Literal, cast

import httpx
from openai import OpenAIError
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field, model_validator

from clipforge.config import get_settings
from clipforge.llm_client import LLMClient
from clipforge.pipeline.analyze import _extract_json
from clipforge.pipeline.common import load_font, media_duration, run_command
from clipforge.pipeline.longform_acceptance import (
    AcceptanceIssue,
    LongformAcceptance,
    acceptance_feedback,
    dump_longform_acceptance,
)
from clipforge.pipeline.tts import synthesize_text, trim_silence
from clipforge.schemas import Line, ShotAnnotation, Storyboard, dump_storyboard, load_storyboard

logger = logging.getLogger(__name__)

CANVAS_WIDTH = 2200
CANVAS_HEIGHT = 1238
OUTPUT_WIDTH = 1920
OUTPUT_HEIGHT = 1080

VisualKind = Literal[
    "map_hook",
    "nested_map",
    "border_house",
    "history_timeline",
    "daily_life",
    "rule_comparison",
    "cause_map",
    "insight",
    "next_hook",
]


class CuriosityScene(BaseModel):
    id: str
    heading: str
    narration: str
    visual: VisualKind = "map_hook"
    caption: str = ""
    viewpoint: bool = False
    audio_path: str | None = None
    audio_duration: float | None = None

    @model_validator(mode="after")
    def validate_scene(self) -> "CuriosityScene":
        if not self.heading.strip():
            raise ValueError(f"{self.id} 缺少画面标题")
        if len(self.narration.strip()) < 20:
            raise ValueError(f"{self.id} 解说太短,无法承载完整信息")
        return self


class CuriosityScript(BaseModel):
    topic_slug: str
    title: str
    hook: str
    cover_title: str
    category: str = "地理不对劲"
    scenes: list[CuriosityScene]
    key_facts: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_script(self) -> "CuriosityScript":
        if len(self.scenes) < 4:
            raise ValueError("怪事图解至少需要 4 个场景")
        for index, scene in enumerate(self.scenes, start=1):
            scene.id = f"C{index:02d}"
        return self


CURIOSITY_TOPICS: dict[str, dict[str, Any]] = {
    "baarle-border-town": {
        "title": "被国界切碎的小镇",
        "hook": "一栋房子可能同时属于两个国家",
        "cover_title": "房子里有一条国界",
        "category": "地理不对劲",
        "key_facts": [
            "比利时巴勒海托赫由多块散落在荷兰境内的土地组成,荷兰巴勒拿骚又在其中嵌套小块土地。",
            "欧盟地区资料记载,巴勒海托赫由 22 块比利时土地组成,荷兰领土又在两块最大的比利时地块内形成 7 块反飞地。",
            "边界会穿过街道、商店、房屋,个别情况下甚至穿过卧室;欧盟资料还记载,某栋公寓楼出现一层属于荷兰、另一层属于比利时的水平国界。",
            "这种格局源于中世纪领主分封和土地 parcel 归属,而不是现代城市规划。",
            "1648 年《明斯特条约》后,南北荷兰分治让这些土地归属获得国界意义。",
            "比利时独立后,1843 年边界协议无法在这里画出一条连续线,只能逐块土地登记归属。",
            "当地长期用前门位置判断一栋房子属于哪个市政辖区。",
            "直到 1995 年,最后一批飞地边界才被正式确定并承认为国界。",
            "两地共用市政厅,会议室被国界分开,比利时和荷兰警察在其中并肩工作。",
            "污水处理和生活垃圾收集等事务依赖两地深度合作;欧盟资料指出,这种合作耗时,最严格的规则往往占优,规模效应受限。",
        ],
        "sources": [
            "https://en.visitbaarle.com/informatie/geschiedenis",
            "https://ec.europa.eu/newsroom/regio/items/768646/en",
        ],
    }
}


def dump_curiosity_script(path: Path, script: CuriosityScript) -> None:
    path.write_text(script.model_dump_json(indent=2), encoding="utf-8")


def load_curiosity_script(path: Path) -> CuriosityScript:
    return CuriosityScript.model_validate_json(path.read_text(encoding="utf-8"))


def fallback_curiosity_script(topic_slug: str) -> CuriosityScript:
    topic = CURIOSITY_TOPICS.get(topic_slug)
    if topic is None:
        raise ValueError(f"未知怪事选题: {topic_slug}")
    scene_data = [
        (
            "房子里有一条国界",
            "这条线不是马路标线,而是真正的国界。它穿过街道、商店,甚至穿过居民卧室。更麻烦的是,房子是一整栋,它到底归哪个市政辖区?",
            "border_house",
            "一条线切开生活",
            False,
        ),
        (
            "前门决定归哪边",
            "当地长期用前门的位置,判断一栋房子归哪个市政辖区。这个办法解决的是市政归属,穿过建筑的国界仍然存在。",
            "border_house",
            "前门就是判断标准",
            False,
        ),
        (
            "两大地块内嵌七块",
            "比利时的巴勒海托赫,是散落在荷兰巴勒拿骚境内的多块土地。其中有二十二块比利时土地;两块最大地块里,又嵌着七块荷兰反飞地。",
            "nested_map",
            "二十二块套七块",
            False,
        ),
        (
            "答案在中世纪地块",
            "这些碎块不是现代城市规划的结果,而是源于中世纪领主分封和一块块土地归属。要理解今天,先得承认它本来就不是按国家边界设计的。",
            "history_timeline",
            "中世纪留下的碎片",
            False,
        ),
        (
            "地块有了国界意义",
            "一六四八年明斯特条约后,南北荷兰分治,原本这些土地归属开始获得国界意义。注意,这还不是说每条细碎边界都在当年被最终画完。",
            "history_timeline",
            "1648 年后意义改变",
            False,
        ),
        (
            "国界只能逐块登记",
            "比利时独立后,一八四三年的边界协议发现这里画不出一条连续线,只能逐块登记土地归属。也就是说,被处理的不是一条线,而是一堆碎片。",
            "cause_map",
            "只能逐块登记",
            False,
        ),
        (
            "最后一刻到一九九五",
            "这套确认过程并未停在一八四三年。最后一批飞地边界直到一九九五年才被正式确定并承认为国界,细碎格局由此被完整确认下来。",
            "history_timeline",
            "1995 年最终确认",
            False,
        ),
        (
            "会议室也被切开",
            "这种碎片没有停在地图上。两地共用市政厅,会议室被国界分开,比利时和荷兰警察在里面并肩工作,日常治理必须先跨过这条线。",
            "daily_life",
            "警察在国界两边协作",
            False,
        ),
        (
            "方便是靠协作买的",
            "居民住的是完整房子,也需要垃圾收走、污水处理;这些日常服务都依赖两个辖区持续协调。欧盟资料说,这种协作耗时,最严格规则往往占优,规模效应受限。",
            "rule_comparison",
            "协作本身就有成本",
            True,
        ),
        (
            "复杂也能被使用",
            "材料没有交代为什么没有人改成连续边界,但逐块确认、前门规则和跨境协作说明它已有运行办法。我认为真正值得注意的是:复杂边界不是免费奇观,成本由长期协调承担。",
            "insight",
            "成本由协作承担",
            True,
        ),
    ]
    scenes = [
        CuriosityScene(
            id=f"C{index:02d}",
            heading=heading,
            narration=narration,
            visual=cast(VisualKind, visual),
            caption=caption,
            viewpoint=viewpoint,
        )
        for index, (heading, narration, visual, caption, viewpoint) in enumerate(scene_data, 1)
    ]
    return CuriosityScript(
        topic_slug=topic_slug,
        title=str(topic["title"]),
        hook=str(topic["hook"]),
        cover_title=str(topic["cover_title"]),
        category=str(topic["category"]),
        scenes=scenes,
        key_facts=list(topic["key_facts"]),
        sources=list(topic["sources"]),
    )


def _curiosity_prompt(topic_slug: str) -> str:
    topic = CURIOSITY_TOPICS[topic_slug]
    facts = "\n".join(f"- {fact}" for fact in topic["key_facts"])
    return f"""
你是服务国内长视频观众的原创图解编导。把给定真实怪事做成“这个世界哪里不对劲”系列的一集,画面全部用自制地图/图解,不得建议引用影视或他人视频素材。
选题:{topic['title']}
核心钩子:{topic['hook']}
必须使用且不得超出这些事实:
{facts}
编辑原则:
- 输出 8-10 个场景;第一场景直接给视觉谜题,不先讲背景。
- 结构优先形成“视觉谜题→可执行规则或核心矛盾→空间/事实结构→历史来源→现实服务成本→独立判断→证据边界内结论”。
- 每段 narration 45-90 字,口语化,必须讲清因果;不要为了短而牺牲理解。
- 至少 2 个场景标记 viewpoint=true,输出基于事实的独立判断;至少 1 个观点场景必须在后半段,不能全堆开头。
- 历史场景必须按时间顺序推进;观点段不要打断 1648 到 1843 这类连续历史解释。
- 只能使用给定事实描写人的处境;不得编造税务、医疗、教育、救援、办事成本或居民态度。
- 如果事实只能解释它如何形成、登记和沿用,结尾就明确说出证据边界,不要冒充解释了为什么没有重划。
- heading 不超过 12 字,caption 不超过 14 字。
- visual 只能选: map_hook,nested_map,border_house,history_timeline,daily_life,rule_comparison,cause_map,insight,next_hook。
只返回 JSON,不要 Markdown:
{{
  "title":"{topic['title']}",
  "hook":"{topic['hook']}",
  "cover_title":"12 字内封面标题",
  "category":"{topic['category']}",
  "scenes":[{{"id":"C01","heading":"画面标题","narration":"中文解说","visual":"map_hook","caption":"画面短标签","viewpoint":false}}]
}}
""".strip()


def generate_curiosity_script(job_id: str, topic_slug: str) -> CuriosityScript:
    if topic_slug not in CURIOSITY_TOPICS:
        raise ValueError(f"未知怪事选题: {topic_slug}")
    try:
        text = LLMClient(job_id).chat_text(
            [{"role": "user", "content": _curiosity_prompt(topic_slug)}],
            stage="curiosity_plan",
            json_response=True,
        )
        payload = _extract_json(text)
        payload["topic_slug"] = topic_slug
        payload["key_facts"] = list(CURIOSITY_TOPICS[topic_slug]["key_facts"])
        payload["sources"] = list(CURIOSITY_TOPICS[topic_slug]["sources"])
        return CuriosityScript.model_validate(payload)
    except (
        OpenAIError,
        httpx.HTTPError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        logger.warning(
            "curiosity llm planning failed for %s, using curated fallback: %s", job_id, exc
        )
        return fallback_curiosity_script(topic_slug)


def validate_curiosity_script(script: CuriosityScript) -> LongformAcceptance:
    issues: list[AcceptanceIssue] = []
    if len(script.sources) < 2:
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="sources",
                message="选题可靠来源不足两个,无法达到精品事实核查要求",
                suggestion="补充官方、学术或权威媒体来源",
            )
        )
    viewpoint_indexes = [
        index
        for index, scene in enumerate(script.scenes)
        if scene.viewpoint and scene.narration.strip()
    ]
    if len(viewpoint_indexes) < min(2, len(script.scenes)):
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="independent_viewpoint",
                message="图解解说缺少足够独立观点,容易只是冷知识复述",
                suggestion="在矛盾揭示和结尾处加入对现实成本、人性或制度惯性的判断",
            )
        )
    elif len(script.scenes) >= 4 and max(viewpoint_indexes) < len(script.scenes) // 2:
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="viewpoint_distribution",
                message="独立观点都集中在开头,后半段缺少重点判断",
                suggestion="把至少一个观点放到中后段或结尾",
            )
        )
    if not script.scenes[0].narration.strip():
        issues.append(
            AcceptanceIssue(
                severity="red",
                check="hook",
                message="开头没有钩子解说",
                suggestion="第一场景直接提出视觉谜题",
            )
        )
    green = not any(issue.severity == "red" for issue in issues)
    return LongformAcceptance(
        green=green,
        score=88 if green else 45,
        summary="原创怪事图解验收通过" if green else "原创怪事图解验收未通过",
        issues=issues,
        source="deterministic",
    )


def _curiosity_acceptance_prompt(
    script: CuriosityScript, structural_issues: list[AcceptanceIssue]
) -> str:
    facts = "\n".join(f"- {fact}" for fact in script.key_facts)
    scenes = "\n".join(
        f"{scene.id} [{scene.visual}] viewpoint={scene.viewpoint}: {scene.heading} / {scene.narration}"
        for scene in script.scenes
    )
    structural = "\n".join(
        f"- {issue.severity}/{issue.check}: {issue.message}" for issue in structural_issues
    )
    return f"""
你是独立内容验收官,不是这条视频的编导。你只负责验收“世界怪事原创图解”脚本是否准确、连贯、有钩子、有人的处境和独立观点,不要夸它。
选题:{script.title}
允许使用的事实:
{facts or '无'}
脚本场景:
{scenes}
结构化检查提示:
{structural or '无'}
验收重点:
- 是否超出给定事实编造具体数字、地点、制度或历史因果。
- 开头是否先给视觉谜题,而不是百科式背景介绍。
- 场景顺序是否能形成“反常现象→具体影响→历史原因→现实代价→独立判断”的因果链。
- 是否落到人的真实处境,而不是只讲地图或冷知识。
- 是否至少有后半段独立观点;观点必须基于事实,不能空泛喊口号。
- 结尾是否解释它如何形成、确认并延续;若事实不足以回答“为什么没有重划”,应明确证据边界而不是编造。
- 不要把合理的视觉抽象误判为侵权;该流水线使用自制地图/图解,不需要外部视频素材。
评分 0-100;green 只有观众能看懂且内容不只是冷知识复述时才为 true。
只返回 JSON,不要 Markdown:
{{"green":true,"score":88,"summary":"一句话结论","issues":[{{"severity":"yellow","check":"causality","segment_id":"C01","message":"具体问题","suggestion":"具体改法"}}]}}
""".strip()


def _curiosity_issues_from_payload(payload: dict[str, Any]) -> list[AcceptanceIssue]:
    values = payload.get("issues", [])
    issues: list[AcceptanceIssue] = []
    if not isinstance(values, list):
        return issues
    for item in values:
        if not isinstance(item, dict):
            continue
        issues.append(
            AcceptanceIssue(
                severity="red" if str(item.get("severity")) == "red" else "yellow",
                check=str(item.get("check") or "llm"),
                segment_id=str(item.get("segment_id") or ""),
                message=str(item.get("message") or "原创图解质量存疑"),
                suggestion=str(item.get("suggestion") or ""),
            )
        )
    return issues


def _payload_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    return False


def accept_curiosity_script(
    job_id: str, script: CuriosityScript, *, use_llm: bool = True
) -> LongformAcceptance:
    deterministic = validate_curiosity_script(script)
    if not deterministic.green or not use_llm:
        return deterministic
    try:
        response = LLMClient(job_id).chat_text(
            [
                {
                    "role": "user",
                    "content": _curiosity_acceptance_prompt(script, deterministic.issues),
                }
            ],
            stage="curiosity_acceptance",
            model_kind="acceptance",
            json_response=True,
        )
        payload = _extract_json(response)
        if "green" not in payload:
            raise ValueError("curiosity acceptance response missing green")
        issues = _curiosity_issues_from_payload(payload)
        try:
            score = int(float(str(payload.get("score") or 0)))
        except (TypeError, ValueError):
            score = 0
        green = _payload_bool(payload.get("green")) and not any(
            issue.severity == "red" for issue in issues
        )
        return LongformAcceptance(
            green=green,
            score=max(0, min(100, score)),
            summary=str(payload.get("summary") or "原创怪事图解独立验收完成"),
            issues=issues,
        )
    except (
        OpenAIError,
        httpx.HTTPError,
        RuntimeError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        logger.warning(
            "curiosity llm acceptance failed for %s, using deterministic report: %s", job_id, exc
        )
        return deterministic


def _curiosity_revision_prompt(script: CuriosityScript, report: LongformAcceptance) -> str:
    facts = "\n".join(f"- {fact}" for fact in script.key_facts)
    feedback = acceptance_feedback(report, limit=8)
    return f"""
你是“世界怪事原创图解”的编导。独立验收已经驳回了上一版脚本,请根据验收意见重写成完整新版本。
选题:{script.title}
允许使用的事实:
{facts}
验收问题与修改建议:
{feedback or '无'}
上一版 JSON:
{script.model_dump_json()}
重写要求:
-- 必须逐条吸收验收建议,但只能使用允许事实,不能为了补上人的处境而编造税务、医疗、教育、救援或具体损失。
-- 场景顺序优先形成“视觉谜题→地图结构→历史来源→当下房屋/前门规则→独立判断→有限结论”。
-- 如果没有证据证明“为什么不重划”,结尾只解释它如何被登记、确认并沿用,不要冒充完整回答。
-- 输出 8-10 个场景,每段 narration 45-90 字,至少 2 个 viewpoint=true 且至少 1 个在后半段。
-- heading 不超过 12 字,caption 不超过 14 字;visual 只能沿用上一版出现过的枚举值。
只返回完整 JSON,不要 Markdown,字段结构与上一版一致,但不得包含 key_facts 和 sources 字段。
""".strip()


def revise_curiosity_script(
    job_id: str, script: CuriosityScript, report: LongformAcceptance
) -> CuriosityScript:
    text = LLMClient(job_id).chat_text(
        [{"role": "user", "content": _curiosity_revision_prompt(script, report)}],
        stage="curiosity_revision",
        json_response=True,
    )
    payload = _extract_json(text)
    payload["topic_slug"] = script.topic_slug
    payload["key_facts"] = list(script.key_facts)
    payload["sources"] = list(script.sources)
    return CuriosityScript.model_validate(payload)


def _can_use_report_after_rejection(
    report: LongformAcceptance, independent_rejection: bool
) -> bool:
    return not report.green or not independent_rejection or report.source != "deterministic"


def curiosity_plan_job(job_id: str) -> CuriosityScript:
    from clipforge.db import require_job

    job = require_job(job_id)
    topic_slug = str(job.get("source_value") or "").replace("curiosity://", "").strip()
    script = generate_curiosity_script(job_id, topic_slug)
    report = accept_curiosity_script(job_id, script)
    independent_rejection = not report.green and report.source != "deterministic"
    if not report.green:
        try:
            revised = revise_curiosity_script(job_id, script, report)
            revised_report = accept_curiosity_script(job_id, revised)
            if (
                revised_report.green or revised_report.score >= report.score
            ) and _can_use_report_after_rejection(revised_report, independent_rejection):
                script = revised
                report = revised_report
        except (
            OpenAIError,
            httpx.HTTPError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            logger.warning("curiosity revision failed for %s: %s", job_id, exc)
    if not report.green:
        fallback = fallback_curiosity_script(topic_slug)
        fallback_report = accept_curiosity_script(job_id, fallback)
        if (
            fallback_report.green or fallback_report.score >= report.score
        ) and _can_use_report_after_rejection(fallback_report, independent_rejection):
            script = fallback
            report = fallback_report
    job_dir = get_settings().jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    dump_curiosity_script(job_dir / "curiosity_script.json", script)
    dump_longform_acceptance(job_dir / "curiosity_acceptance.json", report)
    if not report.green:
        raise ValueError(
            "怪事图解验收未通过: " + "; ".join(issue.message for issue in report.issues)
        )
    return script


def curiosity_tts_job(job_id: str) -> CuriosityScript:
    job_dir = get_settings().jobs_dir / job_id
    script = load_curiosity_script(job_dir / "curiosity_script.json")
    audio_dir = job_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    scenes: list[CuriosityScene] = []
    for index, scene in enumerate(script.scenes, start=1):
        raw_path = audio_dir / f"{scene.id}.raw.mp3"
        audio_path = audio_dir / f"{scene.id}.mp3"
        synthesize_text(scene.narration, raw_path, index)
        trim_silence(raw_path, audio_path)
        duration = media_duration(audio_path)
        scenes.append(
            scene.model_copy(
                update={
                    "audio_path": str(audio_path.relative_to(job_dir)),
                    "audio_duration": duration,
                }
            )
        )
    updated = script.model_copy(update={"scenes": scenes})
    dump_curiosity_script(job_dir / "curiosity_script.json", updated)
    return updated


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: Any) -> tuple[int, int]:
    box = draw.textbbox((0, 0), text, font=font)
    return round(box[2] - box[0]), round(box[3] - box[1])


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for char in "".join(text.split()):
        candidate = current + char
        if current and _text_size(draw, candidate, font)[0] > max_width:
            lines.append(current)
            current = char
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _draw_centered(
    draw: ImageDraw.ImageDraw,
    xy_y: int,
    text: str,
    font: Any,
    fill: str,
    center_x: int = CANVAS_WIDTH // 2,
) -> None:
    width, _height = _text_size(draw, text, font)
    draw.text((center_x - width // 2, xy_y), text, font=font, fill=fill)


def _draw_map_visual(draw: ImageDraw.ImageDraw, scene: CuriosityScene) -> None:
    accent = "#f25f5c"
    belgium = "#2dd4bf"
    netherlands = "#5aa7ff"
    draw.rounded_rectangle(
        (500, 250, 1700, 830), radius=46, fill="#0e2238", outline="#28445f", width=4
    )
    outer = [(660, 350), (980, 260), (1320, 310), (1540, 520), (1390, 740), (940, 770), (650, 650)]
    inner_left = [(800, 420), (990, 350), (1110, 420), (1020, 590), (840, 570)]
    inner_right = [(1125, 425), (1325, 395), (1425, 520), (1265, 635), (1085, 580)]
    draw.polygon(outer, fill=netherlands, outline="#a9d1ff")
    draw.polygon(inner_left, fill=belgium, outline="#b5fff2")
    draw.polygon(inner_right, fill=belgium, outline="#b5fff2")
    if scene.visual == "nested_map":
        counter_centers = [
            (920, 470),
            (990, 490),
            (950, 540),
            (1180, 480),
            (1250, 470),
            (1300, 520),
            (1230, 550),
        ]
        for x, y in counter_centers:
            draw.rounded_rectangle(
                (x - 24, y - 17, x + 24, y + 17),
                radius=8,
                fill=netherlands,
                outline="#e1f0ff",
                width=3,
            )
    elif scene.visual == "map_hook":
        counter = [(900, 450), (1010, 430), (1040, 520), (920, 540)]
        draw.polygon(counter, fill=netherlands, outline="#e1f0ff")
    border_points = [
        (620, 540),
        (800, 500),
        (940, 540),
        (1080, 500),
        (1240, 540),
        (1400, 510),
        (1550, 560),
    ]
    if scene.visual == "map_hook":
        draw.line(border_points, fill=accent, width=13, joint="curve")
        for x, y in border_points:
            draw.ellipse((x - 13, y - 13, x + 13, y + 13), fill="#fff3f3", outline=accent, width=5)
    label_font = load_font(42)
    draw.text((760, 690), "荷兰", font=label_font, fill="#eaf5ff")
    if scene.visual == "nested_map":
        draw.rounded_rectangle(
            (1280, 285, 1660, 430), radius=22, fill="#071426", outline="#35516f", width=3
        )
        draw.text((1315, 305), "飞地里还有飞地", font=label_font, fill="#ffd166")
        small = load_font(30)
        draw.rounded_rectangle((1320, 365, 1352, 397), radius=8, fill=belgium)
        draw.text((1364, 362), "比利时地块", font=small, fill="#dffff7")
        draw.rounded_rectangle(
            (1320, 400, 1352, 424), radius=8, fill=netherlands, outline="#e1f0ff"
        )
        draw.text((1364, 394), "荷兰反飞地", font=small, fill="#eaf5ff")
    else:
        draw.text((1150, 450), "比利时", font=label_font, fill="#dffff7")
    if scene.visual == "cause_map":
        draw.line((760, 350, 1450, 720), fill="#ffd166", width=8)
        draw.text((1340, 700), "产权碎片", font=label_font, fill="#ffd166")


def _draw_house_visual(draw: ImageDraw.ImageDraw) -> None:
    draw.rounded_rectangle(
        (650, 290, 1550, 790), radius=40, fill="#0e2238", outline="#28445f", width=4
    )
    draw.rectangle((850, 450, 1350, 760), fill="#d9e7f5")
    draw.polygon([(820, 450), (1100, 280), (1380, 450)], fill="#ef8354")
    draw.line((1100, 280, 1100, 760), fill="#f25f5c", width=14)
    draw.rectangle((1025, 610, 1092, 760), fill="#31567d")
    draw.rectangle((1170, 520, 1280, 620), fill="#7cc6ff")
    font = load_font(42)
    draw.text((850, 790), "前门在这边", font=font, fill="#ffd166")
    draw.text((1180, 790), "另一边就是国外", font=font, fill="#eaf5ff")
    draw.line((1040, 795, 1090, 755), fill="#ffd166", width=5)


def _draw_timeline_visual(draw: ImageDraw.ImageDraw) -> None:
    y = 565
    draw.line((500, y, 1700, y), fill="#5aa7ff", width=10)
    events = [
        ("12世纪", "领主分封", 560),
        ("1648", "变成边界", 870),
        ("1843", "逐块登记", 1190),
        ("1995", "最终确认", 1510),
    ]
    font = load_font(42)
    small = load_font(34)
    for year, label, x in events:
        draw.ellipse((x - 20, y - 20, x + 20, y + 20), fill="#ffd166")
        _draw_centered(draw, y - 110, year, font, "#ffffff", x)
        _draw_centered(draw, y + 45, label, small, "#b9cbe0", x)


def _draw_daily_visual(draw: ImageDraw.ImageDraw, scene: CuriosityScene) -> None:
    font = load_font(42)
    if "市政厅" in scene.narration or "警察" in scene.narration:
        small = load_font(32)
        draw.rounded_rectangle(
            (610, 310, 1590, 770), radius=36, fill="#102b42", outline="#45617f", width=4
        )
        draw.rectangle((1098, 320, 1102, 760), fill="#f25f5c")
        draw.polygon([(1090, 320), (1110, 320), (1100, 300)], fill="#f25f5c")
        draw.rounded_rectangle(
            (760, 440, 970, 620), radius=24, fill="#123827", outline="#2dd4bf", width=4
        )
        draw.rounded_rectangle(
            (1230, 440, 1440, 620), radius=24, fill="#132d46", outline="#5aa7ff", width=4
        )
        _draw_centered(draw, 475, "比利时警察", font, "#dffff7", 865)
        _draw_centered(draw, 475, "荷兰警察", font, "#d9ecff", 1335)
        draw.rounded_rectangle(
            (910, 650, 1290, 720), radius=24, fill="#071426", outline="#ffd166", width=3
        )
        _draw_centered(draw, 666, "共用市政厅会议室", small, "#ffd166", 1100)
        draw.text((1050, 745), "国界穿过会议室", font=small, fill="#ffb4b0")
        return
    items = [
        ("居民", 670, 390),
        ("商店", 970, 390),
        ("街道", 1270, 390),
        ("房屋", 820, 650),
        ("卧室", 1120, 650),
    ]
    for label, x, y in items:
        draw.rounded_rectangle(
            (x, y, x + 180, y + 105), radius=22, fill="#132d46", outline="#45617f", width=3
        )
        _draw_centered(draw, y + 24, label, font, "#ffffff", x + 90)
    border = [(620, 550), (790, 500), (980, 590), (1160, 520), (1370, 590), (1530, 535)]
    draw.line(border, fill="#f25f5c", width=12)
    draw.text((1420, 620), "国界", font=font, fill="#ffb4b0")


def _draw_comparison_visual(draw: ImageDraw.ImageDraw, scene: CuriosityScene) -> None:
    font = load_font(44)
    small = load_font(35)
    service_cost = "污水" in scene.narration or "垃圾" in scene.narration
    front_door = "前门" in scene.narration
    if service_cost:
        left_title = "荷兰辖区"
        right_title = "比利时辖区"
        rows = ["垃圾收走", "污水处理"]
    elif front_door:
        left_title = "国界位置"
        right_title = "市政归属"
        rows = ["穿过建筑", "看前门判断"]
    else:
        left_title = "一层事实"
        right_title = "另一层规则"
        rows = ["位置", "归属", "执行"]
    draw.rounded_rectangle(
        (540, 310, 1040, 760), radius=32, fill="#102b42", outline="#5aa7ff", width=4
    )
    draw.rounded_rectangle(
        (1160, 310, 1660, 760), radius=32, fill="#123827", outline="#2dd4bf", width=4
    )
    _draw_centered(draw, 350, left_title, font, "#d9ecff", 790)
    _draw_centered(draw, 350, right_title, font, "#dffff7", 1410)
    if front_door and not service_cost:
        row_pairs = [("穿过建筑", "需要归属"), ("仍然存在", "看前门判断")]
    else:
        row_pairs = [(text, text) for text in rows]
    for index, (left_text, right_text) in enumerate(row_pairs):
        _draw_centered(draw, 460 + index * 90, left_text, small, "#ffffff", 790)
        _draw_centered(draw, 460 + index * 90, right_text, small, "#ffffff", 1410)
    draw.line((1100, 300, 1100, 780), fill="#f25f5c", width=10)
    if service_cost:
        draw.rounded_rectangle(
            (930, 775, 1270, 840), radius=24, fill="#071426", outline="#ffd166", width=3
        )
        _draw_centered(draw, 788, "持续协调才有服务", load_font(30), "#ffd166", 1100)
        for x, label in [(620, "耗时"), (950, "严格规则占优"), (1340, "规模受限")]:
            draw.rounded_rectangle((x, 805, x + 210, 865), radius=20, fill="#132d46")
            _draw_centered(draw, 818, label, load_font(26), "#eaf5ff", x + 105)


def _draw_insight_visual(draw: ImageDraw.ImageDraw, scene: CuriosityScene) -> None:
    font = load_font(150)
    small = load_font(48)
    draw.ellipse((820, 280, 1350, 810), fill="#102b42", outline="#ffd166", width=8)
    _draw_centered(draw, 385, "?", font, "#ffd166")
    _draw_centered(draw, 650, scene.caption or "为什么存在?", small, "#ffffff")


def draw_curiosity_scene(script: CuriosityScript, scene: CuriosityScene, target: Path) -> None:
    image = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), "#07111f")
    draw = ImageDraw.Draw(image)
    for y in range(CANVAS_HEIGHT):
        ratio = y / CANVAS_HEIGHT
        red = int(7 + 8 * ratio)
        green = int(17 + 9 * ratio)
        blue = int(31 + 22 * ratio)
        draw.line((0, y, CANVAS_WIDTH, y), fill=(red, green, blue))
    draw.ellipse((-260, -280, 620, 520), fill="#0d2842")
    draw.ellipse((1730, 690, 2380, 1360), fill="#10263c")
    category_font = load_font(34)
    heading_font = load_font(74)
    caption_font = load_font(38)
    subtitle_font = load_font(40)
    draw.rounded_rectangle((150, 82, 490, 142), radius=28, fill="#f5c84c")
    draw.text((180, 94), script.category, font=category_font, fill="#111a27")
    draw.text((2000, 88), scene.id, font=category_font, fill="#61748d")
    heading_lines = _wrap_text(draw, scene.heading, heading_font, 1180)
    y = 150
    for line in heading_lines[:2]:
        draw.text((150, y), line, font=heading_font, fill="#ffffff")
        y += 84
    if scene.visual in {"border_house"}:
        _draw_house_visual(draw)
    elif scene.visual == "history_timeline":
        _draw_timeline_visual(draw)
    elif scene.visual == "daily_life":
        _draw_daily_visual(draw, scene)
    elif scene.visual == "rule_comparison":
        _draw_comparison_visual(draw, scene)
    elif scene.visual == "insight":
        _draw_insight_visual(draw, scene)
    else:
        _draw_map_visual(draw, scene)
    if scene.caption:
        draw.rounded_rectangle(
            (150, 900, 650, 970), radius=24, fill="#132d46", outline="#35516f", width=2
        )
        draw.text((180, 915), scene.caption, font=caption_font, fill="#ffd166")
    narration_lines = _wrap_text(draw, scene.narration, subtitle_font, 1760)
    panel_height = 80 + len(narration_lines[:3]) * 52
    top = CANVAS_HEIGHT - panel_height - 34
    draw.rounded_rectangle(
        (120, top, CANVAS_WIDTH - 120, CANVAS_HEIGHT - 42), radius=28, fill="#07101cdd"
    )
    for index, line in enumerate(narration_lines[:3]):
        draw.text((170, top + 28 + index * 52), line, font=subtitle_font, fill="#f5f7fb")
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, quality=94)


def _render_scene_video(
    image_path: Path, audio_path: Path, duration: float, target: Path, index: int
) -> None:
    direction = 1 if index % 2 else -1
    start_x = (CANVAS_WIDTH - OUTPUT_WIDTH) / 2 - direction * 24
    rate = direction * 48 / max(duration, 0.1)
    start_y = (CANVAS_HEIGHT - OUTPUT_HEIGHT) / 2
    filter_complex = (
        f"[0:v]crop={OUTPUT_WIDTH}:{OUTPUT_HEIGHT}:x={start_x:.3f}+{rate:.5f}*t:y={start_y:.3f},"
        "fps=30,format=yuv420p[v]"
    )
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-loop",
            "1",
            "-framerate",
            "30",
            "-i",
            str(image_path),
            "-i",
            str(audio_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "[v]",
            "-map",
            "1:a",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(target),
        ],
        timeout=900,
    )


def _concat_videos(segment_paths: list[Path], output_path: Path) -> None:
    concat_path = output_path.parent / "curiosity_concat.txt"
    concat_path.write_text(
        "".join(f"file '{path.resolve()}'\n" for path in segment_paths), encoding="utf-8"
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-c",
            "copy",
            str(output_path),
        ],
        timeout=600,
    )


def _cover_lines(text: str, width: int = 9) -> list[str]:
    clean = "".join(text.split())
    return [clean[index : index + width] for index in range(0, len(clean), width)] or ["世界怪事"]


def _draw_cover_house(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    *,
    center_x: int | None = None,
    width_ratio: float = 0.58,
    base_ratio: float = 0.64,
) -> None:
    center_x = center_x or width // 2
    house_width = int(width * width_ratio)
    house_height = int(house_width * 0.58)
    roof_height = int(house_width * 0.34)
    left = center_x - house_width // 2
    right = center_x + house_width // 2
    base_y = int(height * base_ratio)
    top_y = base_y - house_height
    roof_top = top_y - roof_height
    draw.polygon([(left - 30, top_y), (center_x, roof_top), (right + 30, top_y)], fill="#ef8354")
    draw.rectangle((left, top_y, right, base_y), fill="#d9e7f5")
    draw.line((center_x, roof_top, center_x, base_y), fill="#f25f5c", width=max(8, width // 100))
    door_width = int(house_width * 0.14)
    door_left = center_x - int(house_width * 0.18)
    draw.rectangle(
        (door_left, base_y - int(house_height * 0.46), door_left + door_width, base_y),
        fill="#31567d",
    )
    window = int(house_width * 0.18)
    window_left = center_x + int(house_width * 0.16)
    window_top = top_y + int(house_height * 0.25)
    draw.rectangle(
        (window_left, window_top, window_left + window, window_top + window), fill="#7cc6ff"
    )
    label_font = load_font(max(24, int(house_width * 0.075)))
    draw.text((left, base_y + 22), "前门在这边", font=label_font, fill="#ffd166")
    right_label = "另一边就是国外"
    label_width, _label_height = _text_size(draw, right_label, label_font)
    draw.text((right - label_width, base_y + 22), right_label, font=label_font, fill="#eaf5ff")


def make_curiosity_cover(script: CuriosityScript, target: Path, width: int, height: int) -> None:
    image = Image.new("RGB", (width, height), "#07111f")
    draw = ImageDraw.Draw(image)
    draw.ellipse((-width // 3, -height // 5, width, height // 3), fill="#0d2842")
    draw.ellipse((width // 3, height // 2, width * 4 // 3, height * 5 // 4), fill="#10263c")
    center_x = width // 2
    landscape = width > height
    category_font = load_font(max(28, width // (40 if landscape else 28)))
    title_font = load_font(max(64, width // (15 if landscape else 9)))
    hook_font = load_font(max(32, width // (34 if landscape else 24)))
    draw.rounded_rectangle((width // 2 - 190, 60, width // 2 + 190, 126), radius=30, fill="#f5c84c")
    _draw_centered(draw, 72, script.category, category_font, "#111a27", center_x)
    lines = _cover_lines(script.cover_title, width=4)
    start_y = int(height * (0.18 if landscape else 0.14))
    for index, line in enumerate(lines[:3]):
        line_y = start_y + index * int(title_font.size * 1.2)
        if landscape:
            draw.text((110, line_y), line, font=title_font, fill="#ffffff")
        else:
            _draw_centered(draw, line_y, line, title_font, "#ffffff", center_x)
    if landscape:
        _draw_cover_house(
            draw,
            width,
            height,
            center_x=int(width * 0.72),
            width_ratio=0.27,
            base_ratio=0.68,
        )
    else:
        _draw_cover_house(draw, width, height)
    box_top = int(height * 0.74)
    box_right = width * (0.67 if landscape else 0.91)
    draw.rounded_rectangle(
        (width * 0.06 if landscape else width * 0.09, box_top, box_right, box_top + 110),
        radius=28,
        fill="#132d46",
        outline="#f25f5c",
        width=4,
    )
    if landscape:
        hook_center = int((width * 0.06 + box_right) / 2)
        _draw_centered(draw, box_top + 26, script.hook[:28], hook_font, "#ffd166", hook_center)
    else:
        _draw_centered(draw, box_top + 26, script.hook[:28], hook_font, "#ffd166", center_x)
    footer_font = load_font(max(24, width // 36))
    _draw_centered(
        draw, height - 92, "自制地图图解 · 这个世界哪里不对劲", footer_font, "#9fb2c8", center_x
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    image.save(target, quality=94)


def make_curiosity_covers(script: CuriosityScript, output_dir: Path) -> dict[str, Path]:
    covers = {
        "landscape_16x9": (output_dir / "cover_16x9.jpg", 1920, 1080),
        "portrait_9x16": (output_dir / "cover_9x16.jpg", 1080, 1920),
        "xiaohongshu_3x4": (output_dir / "cover_3x4.jpg", 1080, 1440),
    }
    result: dict[str, Path] = {}
    for key, (path, width, height) in covers.items():
        make_curiosity_cover(script, path, width, height)
        result[key] = path
    return result


def build_curiosity_storyboard(job_dir: Path) -> Storyboard:
    storyboard_path = job_dir / "storyboard.json"
    if storyboard_path.exists():
        return load_storyboard(storyboard_path)
    script = load_curiosity_script(job_dir / "curiosity_script.json")
    caption = f"{script.title}|{script.hook}\n自制地图图解,讲清这个世界为什么不对劲。"
    body = caption + "\n资料经多来源核对,画面为原创图解。"
    storyboard = Storyboard(
        hook_title_line1=script.cover_title[:10] or "世界怪事",
        hook_title_line2="原创图解",
        douyin_caption=caption,
        kuaishou_caption=caption,
        hashtags=["#世界冷知识", "#地理奇闻", "#原创图解", "#涨知识"],
        xhs_title=f"{script.title}|{script.cover_title}"[:40],
        xhs_body=body,
        cover_shot_id="C01",
        shot_annotations=[ShotAnnotation(shot_id="C01", action="自制地图视觉钩子")],
        lines=[Line(id="L01", text=script.hook, shot_ids=["C01"])],
    )
    dump_storyboard(storyboard_path, storyboard)
    return storyboard


def render_curiosity_job(job_id: str) -> dict[str, str]:
    settings = get_settings()
    job_dir = settings.jobs_dir / job_id
    script = load_curiosity_script(job_dir / "curiosity_script.json")
    scene_dir = job_dir / "curiosity_scenes"
    segment_dir = job_dir / "curiosity_segments"
    output_dir = job_dir / "output"
    for directory in (scene_dir, segment_dir, output_dir):
        directory.mkdir(parents=True, exist_ok=True)
    segment_paths: list[Path] = []
    for index, scene in enumerate(script.scenes, start=1):
        if not scene.audio_path:
            raise ValueError(f"{scene.id} 缺少配音,无法渲染怪事图解")
        image_path = scene_dir / f"{scene.id}.png"
        audio_path = job_dir / scene.audio_path
        segment_path = segment_dir / f"{scene.id}.mp4"
        duration = max(3.0, float(scene.audio_duration or media_duration(audio_path)) + 0.25)
        draw_curiosity_scene(script, scene, image_path)
        existing_duration = 0.0
        if segment_path.exists():
            try:
                existing_duration = media_duration(segment_path)
            except (RuntimeError, ValueError, json.JSONDecodeError):
                existing_duration = 0.0
        if existing_duration < duration - 0.5:
            _render_scene_video(image_path, audio_path, duration, segment_path, index)
        segment_paths.append(segment_path)
    video_path = output_dir / "video_16x9.mp4"
    _concat_videos(segment_paths, video_path)
    covers = make_curiosity_covers(script, output_dir)
    build_curiosity_storyboard(job_dir)
    result = {"video": str(video_path), "cover": str(covers["landscape_16x9"])}
    for key, path in covers.items():
        result[f"platform_cover_{key}"] = str(path)
    (output_dir / "curiosity_render_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
