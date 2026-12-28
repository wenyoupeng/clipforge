import base64
import json
import re
from pathlib import Path

from openai.types.chat import ChatCompletionContentPartParam, ChatCompletionUserMessageParam

from clipforge.config import get_settings
from clipforge.content_directions import CONTENT_DIRECTIONS, normalize_content_direction
from clipforge.db import require_job
from clipforge.llm_client import LLMBudgetExceeded, LLMClient
from clipforge.schemas import (
    Line,
    Shot,
    ShotAnnotation,
    Storyboard,
    dump_shots,
    dump_storyboard,
    load_shots,
    load_storyboard,
    validate_storyboard_references,
)

MOCK_LINE_TEXTS = [
    "她坚持说自己没说谎\uff0c下一份证据却直接摆在眼前。",
    "这不是影视剧\uff0c而是海外庭审里真实发生的一幕。",
    "一开始\uff0c当事人还在坚持自己的说法\uff0c语气看起来非常肯定。",
    "法官没有马上打断\uff0c而是让她把关键细节再重复一遍。",
    "问题就出在这里\uff0c前后说法开始对不上\uff0c现场记录也不站在她这边。",
    "真正让局面反转的\uff0c是随后被放出来的那段画面。",
    "原本还在辩解的人\uff0c看到证据后明显愣住了\uff0c态度也变了。",
    "最后法官当场作出处理\uff0c这个结果你觉得是轻了还是重了\uff1f",
]

MOCK_KEYWORDS = ["证据", "庭审", "说法", "细节", "反转", "画面", "愣住", "结果"]


def mock_storyboard(shots: list[Shot]) -> Storyboard:
    if not shots:
        raise ValueError("没有可用镜头")
    usable = [shot for shot in shots if not shot.is_text_card] or shots
    lines = []
    for index, text in enumerate(MOCK_LINE_TEXTS, start=1):
        lines.append(
            Line(
                id=f"L{index:02d}",
                text=text,
                highlight_keywords=[MOCK_KEYWORDS[index - 1]],
                shot_ids=[usable[(index - 1) % len(usable)].id],
            )
        )
    return Storyboard(
        hook_title_line1="谎言被拆穿",
        hook_title_line2="当庭反转",
        douyin_caption="海外庭审现场\uff0c当事人坚持的说法被证据当场拆穿\uff0c反转来得很快。",
        kuaishou_caption="一开始还很笃定\uff0c证据出现后态度立刻变了\uff0c这个结果你怎么看\uff1f",
        hashtags=["#海外庭审", "#执法纪实", "#法庭现场", "#真实案件"],
        xhs_title="她坚持没说谎\uff0c直到证据被放出来",
        xhs_body="海外庭审中\uff0c当事人的前后说法出现矛盾。\n\n关键证据出现后\uff0c现场态度发生明显变化。",
        cover_shot_id=usable[0].id,
        shot_annotations=[
            ShotAnnotation(
                shot_id=shot.id,
                action=f"呈现庭审人物、证据或执法现场\uff0c镜头时长约 {shot.duration:.1f} 秒",
                is_text_card=False,
            )
            for shot in shots
        ],
        lines=lines,
    )


def _extract_json(text: str) -> dict[str, object]:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型响应中没有 JSON 对象")
    value = json.loads(stripped[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("模型响应不是 JSON 对象")
    return value


def _image_data_url(path: Path) -> str:
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{payload}"


def _parse_srt_timestamp(value: str) -> float:
    hours_text, minutes_text, rest = value.strip().split(":", 2)
    seconds_text, milliseconds_text = rest.split(",", 1)
    return (
        int(hours_text) * 3600
        + int(minutes_text) * 60
        + int(seconds_text)
        + int(milliseconds_text) / 1000
    )


def parse_srt_entries(content: str) -> list[tuple[float, float, str]]:
    entries: list[tuple[float, float, str]] = []
    for block in re.split(r"\n\s*\n", content.replace("\r\n", "\n")):
        lines = [line.strip() for line in block.strip().splitlines() if line.strip()]
        if len(lines) < 2:
            continue
        timing_index = next((index for index, line in enumerate(lines) if "-->" in line), -1)
        if timing_index < 0 or timing_index + 1 >= len(lines):
            continue
        start_text, end_text = lines[timing_index].split("-->", 1)
        end_text = end_text.strip().split(" ", 1)[0]
        try:
            start = _parse_srt_timestamp(start_text)
            end = _parse_srt_timestamp(end_text)
        except (ValueError, IndexError):
            continue
        text = re.sub(r"<[^>]+>", "", " ".join(lines[timing_index + 1 :])).strip()
        text = re.sub(r"\s+", " ", text)
        if end > start and text:
            entries.append((start, end, text))
    return entries


def load_subtitle_entries(job_dir: Path) -> list[tuple[float, float, str]]:
    for subtitle_path in sorted(job_dir.glob("raw*.srt")):
        entries = parse_srt_entries(subtitle_path.read_text(encoding="utf-8", errors="replace"))
        if entries:
            return entries
    return []


def transcript_context_for_shots(
    entries: list[tuple[float, float, str]], shots: list[Shot], total_budget: int = 6000
) -> str:
    lines: list[str] = []
    used_chars = 0
    for shot in shots:
        fragments = [text for start, end, text in entries if end > shot.start and start < shot.end]
        if not fragments:
            continue
        fragment = re.sub(r"\s+", " ", " ".join(fragments)).strip()[:220]
        line = f"{shot.id} [{shot.start:.1f}-{shot.end:.1f}s]: {fragment}"
        if used_chars + len(line) > total_budget:
            break
        lines.append(line)
        used_chars += len(line)
    return "\n".join(lines)


def load_source_description(job_dir: Path, max_chars: int = 3200) -> str:
    for info_path in sorted(job_dir.glob("raw*.info.json")):
        try:
            info = json.loads(info_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        description = info.get("description")
        if isinstance(description, str) and description.strip():
            return re.sub(r"\s+", " ", description).strip()[:max_chars]
    return ""


def _prompt(
    job_title: str,
    transcript_context: str = "",
    error_feedback: str = "",
    source_description: str = "",
    content_direction: str = "court",
) -> str:
    feedback_line = f"上一次错误\uff1a{error_feedback}" if error_feedback else ""
    description_block = source_description or "无可用素材描述。"
    subtitle_block = (
        transcript_context or "无可用字幕\uff0c只能使用素材标题、素材描述和画面可见信息。"
    )
    direction = CONTENT_DIRECTIONS[normalize_content_direction(content_direction)]
    return f"""
你是服务国内短视频用户的海外纪实二创编导,{direction['audience']}。请根据输入的镜头编号拼图\uff0c把海外素材重写成一条让国内用户愿意看完的中文口播分镜。不要做逐句翻译\uff0c不要写泛泛的解说腔。
素材标题(最高优先级事实锚点):{job_title}
内容方向:{direction['label']}
方向创作要求:{direction['guidance']}
素材描述(辅助事实\uff0c可能包含时间戳、作者总结或宣传内容):
{description_block}
原声字幕参考(按镜头编号\uff0c可能缺失或识别有误\uff0c只能作为事实辅助):
{subtitle_block}
创作要求:
- 先围绕素材标题确定唯一核心事件或人物冲突;如果是合集\uff0c只选画面里最清楚、最有冲突的一个事件\uff0c不要贪多。
- 第一句必须在 3 秒内说出具体冲突、证据或结果\uff0c例如“她刚否认\uff0c执法记录仪就出场”“法官只给两个选择”;禁止使用“海外好物”“太会玩了”“震惊”“奇葩”“家人们”“先别划走”“你绝对没见过”等空泛套话。
- 只把素材标题、素材描述、原声字幕和画面可见信息当事实;不能编造罪名、判决结果、罚款金额、人物身份、日期地点、购买信息或未出现的动作。看不清时只能描述可见状态\uff0c如“当事人仍在辩解”“法官继续追问”。
- 本土化不是硬扯商品\uff0c而是解释清楚冲突、反差或结果\uff1a谁做了什么、关键证据或过程是什么、最后怎么处理、这个结果为什么值得讨论。
- 口播节奏为冲突/反差钩子、事情起因、关键问答或动作、证据/过程/反转、处理结果、评论互动;多用短句、具体动作和反差\uff0c少堆砌形容词。
- 血腥重伤、露骨伤亡和儿童受侵害细节不要渲染;遇到这类画面只概括事件\uff0c不写刺激性细节。
必须只返回一个 JSON 对象,不要输出 Markdown。字段要求:
- hook_title_line1、hook_title_line2:每行最多 10 个汉字\uff0c必须具体点名冲突、证据或结果\uff0c不能写“海外好物”
- douyin_caption、kuaishou_caption、hashtags(3-5 个标签)、xhs_title、xhs_body(清晰分段)、cover_shot_id(选最能体现人物反应、证据或冲突的真实镜头\uff0c不能选字卡)
- shot_annotations:数组,每项包含 shot_id、action、is_text_card(纯英文字卡为 true)
- lines:有序口播数组;总字数 180-250 字;口语化\uff0c不使用书面连接词;第一句是 3 秒钩子;
  每项包含 id(L01 起)、text、highlight_keywords(0-2 个)、shot_ids(1-2 个有效且非字卡镜头)
镜头编号只能使用拼图中出现的 S01、S02 等编号。
{feedback_line}
""".strip()


def openai_compat_storyboard(
    job_id: str,
    job_dir: Path,
    shots: list[Shot],
    job_title: str,
    content_direction: str = "court",
) -> Storyboard:
    sheets = sorted((job_dir / "sheets").glob("sheet_*.jpg"))
    if not sheets:
        raise FileNotFoundError("缺少镜头拼图")
    transcript_context = transcript_context_for_shots(load_subtitle_entries(job_dir), shots)
    source_description = load_source_description(job_dir)

    client = LLMClient(job_id)
    error_feedback = ""
    last_error: Exception | None = None
    for _attempt in range(3):
        content: list[ChatCompletionContentPartParam] = [
            {
                "type": "text",
                "text": _prompt(
                    job_title,
                    transcript_context,
                    error_feedback,
                    source_description,
                    content_direction,
                ),
            }
        ]
        content.extend(
            {
                "type": "image_url",
                "image_url": {"url": _image_data_url(sheet)},
            }
            for sheet in sheets
        )
        try:
            message: ChatCompletionUserMessageParam = {"role": "user", "content": content}
            text = client.chat_text(
                [dict(message)],
                stage="analyze_storyboard",
                model_kind="vision",
                json_response=True,
            )
            storyboard = Storyboard.model_validate(_extract_json(text))
            corrected = apply_text_card_annotations(shots, storyboard)
            validate_storyboard_references(storyboard, corrected)
            return storyboard
        except LLMBudgetExceeded:
            raise
        except Exception as exc:  # 模型输出和远程接口都需要进入有界重试
            last_error = exc
            error_feedback = str(exc)
    raise ValueError(f"多模态分镜生成失败: {last_error}")


def apply_text_card_annotations(shots: list[Shot], storyboard: Storyboard) -> list[Shot]:
    text_cards = {item.shot_id for item in storyboard.shot_annotations if item.is_text_card}
    return [shot.model_copy(update={"is_text_card": shot.id in text_cards}) for shot in shots]


def source_title_from_meta(job_dir: Path) -> str:
    meta_path = job_dir / "meta.json"
    if not meta_path.exists():
        return ""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    title = meta.get("title")
    if isinstance(title, str) and title.strip() and title.strip() != "未命名视频":
        return title.strip()
    return ""


def analyze_job(job_id: str) -> Storyboard:
    settings = get_settings()
    job_dir = settings.jobs_dir / job_id
    shots = load_shots(job_dir / "shots.json")
    storyboard_path = job_dir / "storyboard.json"
    if storyboard_path.exists():
        try:
            existing = load_storyboard(storyboard_path)
            corrected_existing = apply_text_card_annotations(shots, existing)
            validate_storyboard_references(existing, corrected_existing)
            dump_shots(job_dir / "shots.json", corrected_existing)
            return existing
        except (ValueError, KeyError, TypeError):
            pass
    if settings.llm_provider == "mock":
        storyboard = mock_storyboard(shots)
        corrected = apply_text_card_annotations(shots, storyboard)
        validate_storyboard_references(storyboard, corrected)
    else:
        job = require_job(job_id)
        job_title = source_title_from_meta(job_dir) or str(job["title"])
        storyboard = openai_compat_storyboard(
            job_id,
            job_dir,
            shots,
            job_title,
            str(job.get("content_direction") or "court"),
        )
        corrected = apply_text_card_annotations(shots, storyboard)
    dump_shots(job_dir / "shots.json", corrected)
    dump_storyboard(job_dir / "storyboard.json", storyboard)
    return storyboard
