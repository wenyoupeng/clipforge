import pytest

from clipforge.db import count_llm_calls, create_job, list_llm_usage
from clipforge.llm_client import LLMBudgetExceeded, LLMClient


def test_llm_calls_are_recorded_and_hard_capped(isolated_settings) -> None:
    isolated_settings.max_llm_calls_per_job = 2
    job_id = create_job("upload", "dummy.mp4", "熔断测试")
    client = LLMClient(job_id)

    first = client.chat_text([{"role": "user", "content": "评分"}], stage="discover_score")
    second = client.chat_text(
        [{"role": "user", "content": "看图"}], stage="heal", json_response=True
    )

    assert first
    assert second
    assert count_llm_calls(job_id) == 2
    with pytest.raises(LLMBudgetExceeded, match="MAX_LLM_CALLS_PER_JOB"):
        client.chat_text([{"role": "user", "content": "第三次"}], stage="heal")
    assert count_llm_calls(job_id) == 2

    usage = list_llm_usage(job_id)
    assert len(usage) == 2
    assert {row["stage"] for row in usage} == {"discover_score", "heal"}
    assert all(row["success"] == 1 for row in usage)
