from typing import Literal

from clipforge.config import get_settings
from clipforge.integrations import read_integration_settings

ModelKind = Literal["text", "vision", "acceptance"]

DEFAULT_FALLBACK_MODEL = "devin/swe-2-1"
TEXT_MODEL_KEY = "llm_text_model"
VISION_MODEL_KEY = "llm_vision_model"
ACCEPTANCE_MODEL_KEY = "llm_acceptance_model"
FALLBACK_MODEL_KEY = "llm_fallback_model"

_MODEL_KEY_BY_KIND: dict[ModelKind, str] = {
    "text": TEXT_MODEL_KEY,
    "vision": VISION_MODEL_KEY,
    "acceptance": ACCEPTANCE_MODEL_KEY,
}


def _clean(value: str) -> str:
    return " ".join(value.strip().split())


def validate_model_name(value: str) -> str:
    model = _clean(value)
    if not model:
        return ""
    if len(model) > 120 or any(char.isspace() for char in model):
        raise ValueError("模型名称不能包含空白字符")
    return model


def configured_fallback_model() -> str:
    override = validate_model_name(read_integration_settings().get(FALLBACK_MODEL_KEY, ""))
    return override or DEFAULT_FALLBACK_MODEL


def primary_model(kind: ModelKind) -> str:
    settings = get_settings()
    override = validate_model_name(read_integration_settings().get(_MODEL_KEY_BY_KIND[kind], ""))
    if override:
        return override
    if kind == "vision":
        return settings.vision_model
    if kind == "acceptance":
        return settings.text_model
    return settings.text_model


def model_chain(kind: ModelKind) -> list[str]:
    primary = primary_model(kind)
    fallback = configured_fallback_model()
    chain = [primary or fallback]
    if fallback not in chain:
        chain.append(fallback)
    return chain


def model_config_status() -> dict[str, dict[str, str]]:
    settings = get_settings()
    overrides = read_integration_settings()
    rows: dict[str, dict[str, str]] = {}
    kinds: tuple[tuple[ModelKind, str], ...] = (
        ("text", "文本模型"),
        ("vision", "视觉模型"),
        ("acceptance", "验收模型"),
    )
    for kind, label in kinds:
        key = _MODEL_KEY_BY_KIND[kind]
        override = validate_model_name(overrides.get(key, ""))
        env_value = settings.vision_model if kind == "vision" else settings.text_model
        rows[kind] = {
            "label": label,
            "value": primary_model(kind),
            "override": override,
            "env_value": env_value,
            "source": "网页配置" if override else ("环境变量/默认" if env_value else "SWE2.1 兜底"),
        }
    rows["fallback"] = {
        "label": "兜底模型",
        "value": configured_fallback_model(),
        "override": validate_model_name(overrides.get(FALLBACK_MODEL_KEY, "")),
        "env_value": "",
        "source": "网页配置"
        if validate_model_name(overrides.get(FALLBACK_MODEL_KEY, ""))
        else "默认 SWE2.1",
    }
    return rows
