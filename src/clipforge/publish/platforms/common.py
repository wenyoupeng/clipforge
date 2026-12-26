from collections.abc import Callable
from typing import Any

from clipforge.publish.base import PublishPayload, UiDevice
from clipforge.publish.device import ElementNotFoundError
from clipforge.publish.popup_agent import PopupRescueAgent
from clipforge.schemas import PopupAction


class PopupRiskAbort(RuntimeError):
    def __init__(self, action: PopupAction) -> None:
        super().__init__(action.reason)
        self.action = action


PopupFactory = Callable[[str, str, UiDevice], PopupRescueAgent]
ProgressCallback = Callable[[str], None] | None
PreflightCallback = Callable[[UiDevice], None] | None


STEP_LABELS = {
    "plus_tab": "打开发布入口",
    "album": "刷新相册",
    "latest_video": "选择刚推送的视频",
    "next": "进入编辑页",
    "caption_input": "填写文案",
    "title_input": "填写标题",
    "body_input": "填写正文",
    "cover": "设置封面",
    "save_draft": "保存草稿",
    "publish": "确认发布",
}


def default_popup_factory(job_id: str, platform: str, device: UiDevice) -> PopupRescueAgent:
    return PopupRescueAgent(job_id, platform, device)


def click_with_rescue(
    device: UiDevice,
    selectors: dict[str, dict[str, Any]],
    key: str,
    popup_agent: PopupRescueAgent,
    progress_callback: ProgressCallback = None,
) -> None:
    selector = selectors[key]
    while True:
        try:
            device.click(selector)
            return
        except ElementNotFoundError as exc:
            if progress_callback is not None:
                progress_callback("弹窗救火中")
            action = popup_agent.rescue(key, exc)
            if action.action == "ABORT_RISK":
                raise PopupRiskAbort(action) from exc
            if action.action not in {"CLOSE_POPUP", "RETRY_WAIT"}:
                raise


def input_with_rescue(
    device: UiDevice,
    selectors: dict[str, dict[str, Any]],
    key: str,
    text: str,
    popup_agent: PopupRescueAgent,
    progress_callback: ProgressCallback = None,
) -> None:
    selector = selectors[key]
    while True:
        try:
            device.input_text(selector, text)
            return
        except ElementNotFoundError as exc:
            if progress_callback is not None:
                progress_callback("弹窗救火中")
            action = popup_agent.rescue(key, exc)
            if action.action == "ABORT_RISK":
                raise PopupRiskAbort(action) from exc
            if action.action not in {"CLOSE_POPUP", "RETRY_WAIT"}:
                raise


def publish_with_flow(
    payload: PublishPayload,
    platform: str,
    package: str,
    selectors: dict[str, dict[str, Any]],
    steps: list[tuple[str, str | None]],
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
    preflight: PreflightCallback = None,
) -> None:
    popup_agent = popup_factory(payload.job_id, platform, device)
    if progress_callback is not None:
        progress_callback("打开 App")
    device.launch_app(package)
    if preflight is not None:
        preflight(device)
    for key, input_text in steps:
        if progress_callback is not None:
            progress_callback(STEP_LABELS.get(key, f"执行 {key}"))
        if input_text is None:
            click_with_rescue(device, selectors, key, popup_agent, progress_callback)
        else:
            input_with_rescue(device, selectors, key, input_text, popup_agent, progress_callback)
