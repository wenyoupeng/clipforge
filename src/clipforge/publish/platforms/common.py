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


def default_popup_factory(job_id: str, platform: str, device: UiDevice) -> PopupRescueAgent:
    return PopupRescueAgent(job_id, platform, device)


def click_with_rescue(
    device: UiDevice,
    selectors: dict[str, dict[str, Any]],
    key: str,
    popup_agent: PopupRescueAgent,
) -> None:
    selector = selectors[key]
    while True:
        try:
            device.click(selector)
            return
        except ElementNotFoundError as exc:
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
) -> None:
    selector = selectors[key]
    while True:
        try:
            device.input_text(selector, text)
            return
        except ElementNotFoundError as exc:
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
) -> None:
    popup_agent = popup_factory(payload.job_id, platform, device)
    device.launch_app(package)
    for key, input_text in steps:
        if input_text is None:
            click_with_rescue(device, selectors, key, popup_agent)
        else:
            input_with_rescue(device, selectors, key, input_text, popup_agent)
