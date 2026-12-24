import base64
import json
import time
from collections.abc import Callable
from pathlib import Path

from clipforge.config import get_settings
from clipforge.db import append_agent_log
from clipforge.llm_client import LLMBudgetExceeded, LLMClient
from clipforge.publish.base import UiDevice
from clipforge.schemas import PopupAction


def _image_data_url(path: Path) -> str:
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _extract_json(text: str) -> dict[str, object]:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("弹窗 Agent 响应缺少 JSON")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("弹窗 Agent 响应不是对象")
    return value


class PopupRescueAgent:
    def __init__(
        self,
        job_id: str,
        platform: str,
        device: UiDevice,
        *,
        max_rounds: int = 2,
        sleep_func: Callable[[float], None] = time.sleep,
    ) -> None:
        self.job_id = job_id
        self.platform = platform
        self.device = device
        self.max_rounds = max_rounds
        self.used_rounds = 0
        self.sleep_func = sleep_func
        self.llm = LLMClient(job_id)

    def decide(self, screenshot_path: Path) -> PopupAction:
        prompt = (
            "你是手机发布流程的弹窗救火 Agent。根据截图判断是否有普通弹窗、滑块验证码、"
            "图形验证、登录过期、账号限流或封禁。只返回 JSON:action 为 CLOSE_POPUP、"
            "ABORT_RISK、RETRY_WAIT、UNKNOWN 之一;tap_x/tap_y 为 0.0-1.0 归一化点击坐标;"
            "reason 用一句中文说明。看到验证码、登录失效、限流或封禁必须返回 ABORT_RISK。"
        )
        text = self.llm.chat_text(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": _image_data_url(screenshot_path)},
                        },
                    ],
                }
            ],
            stage="popup_rescue",
            model_kind="vision",
            json_response=True,
        )
        return PopupAction.model_validate(_extract_json(text))

    def rescue(self, step: str, error: Exception) -> PopupAction:
        last_action = PopupAction(action="UNKNOWN", reason="未执行救火")
        while self.used_rounds < self.max_rounds:
            self.used_rounds += 1
            round_num = self.used_rounds
            relative_path = Path("publish_screenshots") / (
                f"{self.platform}_{step.replace(' ', '_')}_{round_num}.png"
            )
            target = Path(
                self.device.screenshot(get_settings().jobs_dir / self.job_id / relative_path)
            )
            try:
                action = self.decide(target)
            except LLMBudgetExceeded:
                raise
            except Exception as exc:
                action = PopupAction(action="UNKNOWN", reason=f"视觉判断失败: {exc}")
            action = action.model_copy(update={"screenshot_path": str(relative_path)})
            last_action = action
            append_agent_log(
                self.job_id,
                round_num,
                "popup_rescue",
                json.dumps(
                    {"platform": self.platform, "step": step, "error": str(error)},
                    ensure_ascii=False,
                ),
                f"{action.action}: {action.reason}",
                screenshot_path=str(relative_path),
                agent_type="popup",
            )
            if action.action == "ABORT_RISK":
                return action
            if action.action == "CLOSE_POPUP":
                if action.tap_x is not None and action.tap_y is not None:
                    self.device.tap_normalized(action.tap_x, action.tap_y)
                return action
            if action.action == "RETRY_WAIT":
                self.sleep_func(2.0)
        return last_action
