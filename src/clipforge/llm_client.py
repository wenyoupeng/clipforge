import json
import logging
import time
from typing import Any, cast

import httpx
from openai import OpenAI

from clipforge.config import get_settings
from clipforge.db import count_llm_calls, record_llm_usage
from clipforge.model_config import ModelKind, model_chain

logger = logging.getLogger(__name__)


class LLMBudgetExceeded(RuntimeError):
    pass


class LLMClient:
    def __init__(self, job_id: str | None = None) -> None:
        self.job_id = job_id

    def _check_budget(self, stage: str) -> None:
        settings = get_settings()
        if stage == "longform_translate":
            used = count_llm_calls(self.job_id, stage=stage)
            limit = settings.max_llm_translation_calls_per_job
            setting_name = "MAX_LLM_TRANSLATION_CALLS_PER_JOB"
        elif stage == "popup_rescue":
            used = count_llm_calls(self.job_id, stage=stage)
            limit = settings.max_llm_popup_calls_per_job
            setting_name = "MAX_LLM_POPUP_CALLS_PER_JOB"
        else:
            used = (
                count_llm_calls(self.job_id)
                - count_llm_calls(self.job_id, stage="longform_translate")
                - count_llm_calls(self.job_id, stage="popup_rescue")
            )
            limit = settings.max_llm_calls_per_job
            setting_name = "MAX_LLM_CALLS_PER_JOB"
        if used >= limit:
            raise LLMBudgetExceeded(
                f"任务 {self.job_id or '-'} 已达到 {setting_name} " f"单任务 LLM 调用上限 {limit}"
            )

    def _chat_once(
        self,
        messages: list[dict[str, Any]],
        *,
        stage: str,
        model: str,
        json_response: bool,
    ) -> str:
        settings = get_settings()
        started = time.perf_counter()
        success = False
        prompt_tokens = 0
        completion_tokens = 0
        try:
            if settings.llm_provider == "mock":
                text = self._mock_response(stage)
                prompt_tokens = (
                    sum(len(str(message.get("content", ""))) for message in messages) // 4
                )
                completion_tokens = len(text) // 4
            else:
                if not settings.llm_api_key:
                    raise ValueError("LLM_PROVIDER=openai_compat 需要配置 LLM_API_KEY")
                with httpx.Client(trust_env=False, timeout=180) as http_client:
                    client = OpenAI(
                        api_key=settings.llm_api_key,
                        base_url=settings.llm_base_url,
                        http_client=http_client,
                    )
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "messages": cast(Any, messages),
                        "temperature": 0.2,
                    }
                    if json_response:
                        kwargs["response_format"] = {"type": "json_object"}
                    response = client.chat.completions.create(**kwargs)
                text = response.choices[0].message.content or ""
                usage = response.usage
                if usage is not None:
                    prompt_tokens = int(usage.prompt_tokens or 0)
                    completion_tokens = int(usage.completion_tokens or 0)
            success = True
            return text
        finally:
            record_llm_usage(
                job_id=self.job_id,
                stage=stage,
                model=model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=round((time.perf_counter() - started) * 1000),
                success=success,
            )

    def chat_text(
        self,
        messages: list[dict[str, Any]],
        *,
        stage: str,
        model_kind: ModelKind = "text",
        json_response: bool = False,
    ) -> str:
        settings = get_settings()
        self._check_budget(stage)
        chain = model_chain(model_kind)
        last_error: Exception | None = None
        for index, model in enumerate(chain):
            try:
                self._check_budget(stage)
                return self._chat_once(
                    messages,
                    stage=stage,
                    model=model,
                    json_response=json_response,
                )
            except Exception as exc:
                last_error = exc
                if settings.llm_provider == "mock" or index == len(chain) - 1:
                    raise
                logger.warning(
                    "llm model failed, falling back from %s to %s for stage %s: %s",
                    model,
                    chain[index + 1],
                    stage,
                    exc,
                )
        if last_error is not None:
            raise last_error
        raise RuntimeError("未配置可用 LLM 模型")

    @staticmethod
    def _mock_response(stage: str) -> str:
        if stage == "popup_rescue":
            return json.dumps(
                {
                    "action": "CLOSE_POPUP",
                    "tap_x": 0.5,
                    "tap_y": 0.12,
                    "reason": "mock 关闭普通弹窗",
                },
                ensure_ascii=False,
            )
        if stage == "discover_score":
            return json.dumps(
                {"score": 8, "reason": "mock:功能直观且适合短视频种草"}, ensure_ascii=False
            )
        if stage == "heal":
            return json.dumps({"tool_calls": []}, ensure_ascii=False)
        if stage == "longform_acceptance":
            return json.dumps(
                {"green": True, "score": 88, "summary": "mock 剧情连贯", "issues": []},
                ensure_ascii=False,
            )
        if stage == "curiosity_acceptance":
            return json.dumps(
                {"green": True, "score": 88, "summary": "mock 原创图解验收通过", "issues": []},
                ensure_ascii=False,
            )
        return "{}"
