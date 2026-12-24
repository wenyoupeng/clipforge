import base64
import json
import re
from pathlib import Path

from openai.types.chat import ChatCompletionContentPartParam, ChatCompletionUserMessageParam

from clipforge.config import get_settings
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
    "先别急着划走\uff0c这个细节很多人第一眼就会心动。",
    "它不是花哨摆设\uff0c真正厉害的地方是每天用都很顺手。",
    "你仔细看材质和做工\uff0c边角处理得干净\uff0c没有什么廉价感。",
    "装在包里不占地方\uff0c出门带着也完全不会增加负担。",
    "最打动我的是这个小设计\uff0c关键时刻真的能省不少事。",
    "同价位里能把细节做到这个程度\uff0c其实真的不算多。",
    "用起来没有学习成本\uff0c拿上手就知道每一步该怎么做。",
    "如果你最近正好需要\uff0c这款真的可以放进购物清单。",
]

MOCK_KEYWORDS = ["心动", "顺手", "做工", "不占地方", "省事", "细节", "简单", "清单"]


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
        hook_title_line1="海外好物",
        hook_title_line2="一眼心动",
        douyin_caption="这个海外小物把实用细节做得很到位\uff0c日常用起来真的省心。",
        kuaishou_caption="上手就知道有多顺手\uff0c细节做工和便携性都很适合日常用。",
        hashtags=["#海外好物", "#好物分享", "#实用好物", "#开箱"],
        xhs_title="这个海外小物也太懂日常需求了",
        xhs_body="材质、便携性和细节设计都在线。\n\n适合想提升日常效率、又不喜欢复杂操作的人。",
        cover_shot_id=usable[0].id,
        shot_annotations=[
            ShotAnnotation(
                shot_id=shot.id,
                action=f"展示产品细节与使用场景\uff0c镜头时长约 {shot.duration:.1f} 秒",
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


def _prompt(error_feedback: str = "") -> str:
    feedback_line = f"上一次错误\uff1a{error_feedback}" if error_feedback else ""
    return f"""
你是短视频编导。请根据输入的镜头编号拼图\uff0c为海外好物视频生成中文口播分镜。
必须只返回一个 JSON 对象,不要输出 Markdown。字段要求:
- hook_title_line1、hook_title_line2:每行最多 10 个汉字
- douyin_caption、kuaishou_caption、hashtags(3-5 个标签)、xhs_title、xhs_body(清晰分段)、cover_shot_id
- shot_annotations:数组,每项包含 shot_id、action、is_text_card(纯英文字卡为 true)
- lines:有序口播数组;总字数 180-250 字;口语化\uff0c不使用书面连接词;第一句是 3 秒钩子;
  每项包含 id(L01 起)、text、highlight_keywords(0-2 个)、shot_ids(1-2 个有效且非字卡镜头)
镜头编号只能使用拼图中出现的 S01、S02 等编号。
{feedback_line}
""".strip()


def openai_compat_storyboard(job_id: str, job_dir: Path, shots: list[Shot]) -> Storyboard:
    sheets = sorted((job_dir / "sheets").glob("sheet_*.jpg"))
    if not sheets:
        raise FileNotFoundError("缺少镜头拼图")

    client = LLMClient(job_id)
    error_feedback = ""
    last_error: Exception | None = None
    for _attempt in range(3):
        content: list[ChatCompletionContentPartParam] = [
            {"type": "text", "text": _prompt(error_feedback)}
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
        storyboard = openai_compat_storyboard(job_id, job_dir, shots)
        corrected = apply_text_card_annotations(shots, storyboard)
    dump_shots(job_dir / "shots.json", corrected)
    dump_storyboard(job_dir / "storyboard.json", storyboard)
    return storyboard
