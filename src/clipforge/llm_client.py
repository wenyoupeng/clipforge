import json
import time
from typing import Any, Literal, cast

import httpx
from openai import OpenAI

from clipforge.config import get_settings
from clipforge.db import count_llm_calls, record_llm_usage


class LLMBudgetExceeded(RuntimeError):
    pass


class LLMClient:
    def __init__(self, job_id: str | None = None) -> None:
        self.job_id = job_id

    def _check_budget(self) -> None:
        settings = get_settings()
        if count_llm_calls(self.job_id) >= settings.max_llm_calls_per_job:
            raise LLMBudgetExceeded(
                f"任务 {self.job_id or '-'} 已达到 MAX_LLM_CALLS_PER_JOB "
                f"单任务 LLM 调用上限 {settings.max_llm_calls_per_job}"
            )

    def chat_text(
        self,
        messages: list[dict[str, Any]],
        *,
        stage: str,
        model_kind: Literal["text", "vision"] = "text",
        json_response: bool = False,
    ) -> str:
        settings = get_settings()
        self._check_budget()
        model = settings.vision_model if model_kind == "vision" else settings.text_model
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
        return "{}"
