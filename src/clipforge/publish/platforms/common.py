import time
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
StepAction = str | Callable[[PopupRescueAgent], None] | None
PreflightCallback = Callable[[UiDevice], None] | None


STEP_LABELS = {
    "plus_tab": "打开发布入口",
    "album": "刷新相册",
    "latest_video": "选择刚推送的视频",
    "next": "进入编辑页",
    "next_editor": "进入发布页",
    "caption_input": "填写文案",
    "input_done": "完成输入",
    "remove_template_tag": "移除无关模板标签",
    "declare_repost_external": "添加转载信息站外声明",
    "declare_ai": "添加 AI 生成声明",
    "publish_confirm": "确认声明后发布",
    "title_input": "填写标题",
    "body_input": "填写正文",
    "cover": "设置封面",
    "camera_permissions": "处理相机麦克风权限",
    "media_permissions": "处理相册权限",
    "album_next": "进入视频编辑页",
    "editor_next": "进入发布页",
    "dismiss_keyboard": "收起输入法",
    "save_draft": "保存草稿",
    "publish": "确认发布",
}


def _try_fallback_tap(device: UiDevice, selector: dict[str, Any]) -> bool:
    tap = selector.get("_fallback_tap")
    if not isinstance(tap, list | tuple) or len(tap) != 2:
        return False
    required = selector.get("_fallback_requires", ())
    if isinstance(required, str):
        required = (required,)
    if not all(device.text_exists(str(text), timeout=0.25) for text in required):
        return False
    device.tap_normalized(float(tap[0]), float(tap[1]))
    return True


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
    timeout = float(selector.get("_timeout", 8.0))
    restart_package = selector.get("_restart_package")
    if restart_package:
        device.launch_app(str(restart_package))
    delay_before = float(selector.get("_delay_before", 0.0))
    if delay_before > 0:
        time.sleep(delay_before)
    while True:
        try:
            device.click(selector, timeout=timeout)
            return
        except ElementNotFoundError as exc:
            if selector.get("_optional"):
                return
            if _try_fallback_tap(device, selector):
                return
            missing_error = selector.get("_missing_error")
            if missing_error:
                raise RuntimeError(str(missing_error)) from exc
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
    timeout = float(selector.get("_timeout", 8.0))
    while True:
        try:
            device.input_text(selector, text, timeout=timeout)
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
    steps: list[tuple[str, StepAction]],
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
        elif isinstance(input_text, str):
            input_with_rescue(device, selectors, key, input_text, popup_agent, progress_callback)
        else:
            input_text(popup_agent)
