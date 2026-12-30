from fastapi.testclient import TestClient

from clipforge.config import Settings
from clipforge.integrations import write_integration_value
from clipforge.llm_client import LLMClient
from clipforge.model_config import TEXT_MODEL_KEY, model_chain, model_config_status
from clipforge.web.app import create_app


def test_web_model_override_precedes_env_and_fallback_is_swe(isolated_settings: Settings) -> None:
    isolated_settings.llm_text_model = "env/text-model"
    write_integration_value(TEXT_MODEL_KEY, "web/text-model")

    assert model_chain("text") == ["web/text-model", "devin/swe-2-1"]
    status = model_config_status()
    assert status["text"]["source"] == "网页配置"
    assert status["fallback"]["value"] == "devin/swe-2-1"


def test_llm_client_retries_fallback_model(isolated_settings: Settings, monkeypatch) -> None:
    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "test-key"
    isolated_settings.llm_text_model = "broken/model"
    calls: list[str] = []

    def fake_chat_once(
        self: LLMClient,
        messages: list[dict[str, object]],
        *,
        stage: str,
        model: str,
        json_response: bool,
    ) -> str:
        calls.append(model)
        if model == "broken/model":
            raise RuntimeError("model unavailable")
        return "ok"

    monkeypatch.setattr(LLMClient, "_chat_once", fake_chat_once)

    assert LLMClient().chat_text([{"role": "user", "content": "test"}], stage="heal") == "ok"
    assert calls == ["broken/model", "devin/swe-2-1"]


def test_integrations_page_saves_model_overrides() -> None:
    app = create_app(autostart_worker=False)
    with TestClient(app) as client:
        page = client.get("/integrations")
        assert page.status_code == 200
        assert "模型平台配置" in page.text
        assert "devin/swe-2-1" in page.text

        response = client.post(
            "/integrations/models",
            data={
                "llm_text_model": "web/text",
                "llm_vision_model": "web/vision",
                "llm_acceptance_model": "web/acceptance",
                "llm_fallback_model": "web/fallback",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    assert model_chain("text") == ["web/text", "web/fallback"]
    assert model_chain("vision") == ["web/vision", "web/fallback"]
    assert model_chain("acceptance") == ["web/acceptance", "web/fallback"]


def test_fallback_does_not_exceed_llm_call_budget(isolated_settings: Settings, monkeypatch) -> None:
    import pytest

    from clipforge.db import count_llm_calls, create_job, record_llm_usage
    from clipforge.llm_client import LLMBudgetExceeded

    isolated_settings.llm_provider = "openai_compat"
    isolated_settings.llm_api_key = "test-key"
    isolated_settings.llm_text_model = "broken/model"
    isolated_settings.max_llm_calls_per_job = 1
    job_id = create_job("upload", "episode.mp4", "预算测试")
    calls: list[str] = []

    def fake_chat_once(
        self: LLMClient,
        messages: list[dict[str, object]],
        *,
        stage: str,
        model: str,
        json_response: bool,
    ) -> str:
        calls.append(model)
        record_llm_usage(
            job_id=job_id,
            stage=stage,
            model=model,
            prompt_tokens=1,
            completion_tokens=0,
            latency_ms=1,
            success=False,
        )
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(LLMClient, "_chat_once", fake_chat_once)

    with pytest.raises(LLMBudgetExceeded):
        LLMClient(job_id).chat_text([{"role": "user", "content": "test"}], stage="heal")

    assert calls == ["broken/model"]
    assert count_llm_calls(job_id) == 1
