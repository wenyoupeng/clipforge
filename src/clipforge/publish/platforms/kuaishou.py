import json
import time
from typing import Any

from clipforge.db import append_agent_log
from clipforge.publish.base import PublishPayload, UiDevice, caption_with_hashtags
from clipforge.publish.device import ElementNotFoundError
from clipforge.publish.platforms.common import (
    PopupFactory,
    ProgressCallback,
    StepAction,
    click_with_rescue,
    default_popup_factory,
    input_with_rescue,
    publish_with_flow,
)
from clipforge.publish.popup_agent import PopupRescueAgent

PACKAGE = "com.smile.gifmaker"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {
        "resourceId": "com.smile.gifmaker:id/shoot_container",
        "description": "拍摄",
        "_timeout": 4.0,
    },
    "album": {"text": "相册", "_timeout": 4.0},
    "latest_video": {
        "resourceId": "com.smile.gifmaker:id/media_pick_num_area",
        "_timeout": 3.0,
        "_fallback_tap": (0.276, 0.172),
        "_fallback_requires": ("下一步", "多选"),
    },
    "album_next": {"resourceId": "com.smile.gifmaker:id/next_step", "_timeout": 4.0},
    "edit_cover": {"text": "封面", "_timeout": 45.0},
    "cover_import": {"resourceId": "com.smile.gifmaker:id/import_cover_root_rl", "_timeout": 4.0},
    "cover_notice": {
        "resourceId": "com.smile.gifmaker:id/positive",
        "_timeout": 1.0,
        "_optional": True,
    },
    "cover_first_image": {
        "resourceId": "com.smile.gifmaker:id/media_preview",
        "_timeout": 4.0,
        "_fallback_tap": (0.166, 0.169),
        "_fallback_requires": ("所有照片",),
    },
    "cover_confirm": {"resourceId": "com.smile.gifmaker:id/right_btn", "_timeout": 4.0},
    "editor_next": {"resourceId": "com.smile.gifmaker:id/next_step_button", "_timeout": 8.0},
    "caption_input": {"resourceId": "com.smile.gifmaker:id/editor", "_timeout": 180.0},
    "topic_confirm": {
        "resourceId": "com.smile.gifmaker:id/right_btn_v2",
        "text": "确定",
        "_timeout": 1.5,
    },
    "save_draft": {"text": "存草稿", "_timeout": 4.0},
    "publish": {"resourceId": "com.smile.gifmaker:id/publish_button", "_timeout": 5.0},
}

_PERMISSION_ALLOW_LABELS = ("仅在使用中允许", "本次使用允许", "始终允许", "允许")


def _click_if_visible(device: UiDevice, text: str) -> bool:
    if not device.text_exists(text, timeout=0.5):
        return False
    try:
        device.click({"text": text}, timeout=1.5)
    except ElementNotFoundError:
        return False
    time.sleep(1.0)
    return True


def _allow_permission_prompts(device: UiDevice) -> None:
    for _ in range(5):
        clicked = False
        for label in _PERMISSION_ALLOW_LABELS:
            if _click_if_visible(device, label):
                clicked = True
                break
        if not clicked:
            return


def ensure_kuaishou_ready(device: UiDevice) -> None:
    if device.text_exists("现在就开始拍摄", timeout=0.8):
        try:
            device.click({"text": "一键开启"}, timeout=2.0)
        except ElementNotFoundError as exc:
            raise RuntimeError("快手相机权限页存在,但未能点击一键开启") from exc
        time.sleep(1.0)
    _allow_permission_prompts(device)


def _media_permission_step(device: UiDevice) -> None:
    _allow_permission_prompts(device)


def _set_custom_cover(
    payload: PublishPayload,
    device: UiDevice,
    popup_agent: PopupRescueAgent,
    progress_callback: ProgressCallback,
) -> None:
    if not payload.cover_path.exists():
        append_agent_log(
            payload.job_id,
            0,
            "kuaishou_cover_fallback",
            json.dumps({"platform": "kuaishou"}, ensure_ascii=False),
            "竖版封面文件不存在,降级使用视频帧封面",
            agent_type="platform",
        )
        return
    if progress_callback is not None:
        progress_callback("上传竖版封面")
    device.push_media(payload.cover_path, f"clipforge_{payload.job_id}_cover.jpg")
    click_with_rescue(device, SELECTORS, "edit_cover", popup_agent, progress_callback)
    time.sleep(1.0)
    click_with_rescue(device, SELECTORS, "cover_import", popup_agent, progress_callback)
    time.sleep(1.0)
    click_with_rescue(device, SELECTORS, "cover_notice", popup_agent, progress_callback)
    click_with_rescue(device, SELECTORS, "cover_first_image", popup_agent, progress_callback)
    time.sleep(1.5)
    click_with_rescue(device, SELECTORS, "cover_confirm", popup_agent, progress_callback)
    time.sleep(1.5)


def _compact_text(text: str) -> str:
    return "".join(text.split())


def _caption_written(device: UiDevice, caption: str) -> bool:
    actual = device.element_text(SELECTORS["caption_input"], timeout=0.8)
    if not actual or actual.startswith("添加合适的话题和描述"):
        return False
    return _compact_text(actual) == _compact_text(caption)


def _confirm_topic_entry(device: UiDevice) -> None:
    if not device.text_exists("退出话题", timeout=0.3):
        return
    try:
        device.click(SELECTORS["topic_confirm"], timeout=1.5)
    except ElementNotFoundError:
        return
    time.sleep(0.8)


def _write_caption_with_verification(
    device: UiDevice,
    caption: str,
    popup_agent: PopupRescueAgent,
    progress_callback: ProgressCallback,
) -> None:
    input_with_rescue(device, SELECTORS, "caption_input", caption, popup_agent, progress_callback)
    if not _caption_written(device, caption):
        input_with_rescue(
            device, SELECTORS, "caption_input", caption, popup_agent, progress_callback
        )
    if not _caption_written(device, caption):
        raise RuntimeError("快手文案写入后未保留,已停止避免发布无标题话题的裸视频")
    _confirm_topic_entry(device)


def _dismiss_keyboard(device: UiDevice) -> None:
    publish_selector = SELECTORS["publish"]
    for _ in range(3):
        if device.element_exists(publish_selector, timeout=0.5):
            return
        device.press_back()
    if not device.element_exists(publish_selector, timeout=1.0):
        raise RuntimeError("快手键盘收起后发布按钮未恢复,已停止避免误触返回")


def _dismiss_keyboard_with_caption_check(device: UiDevice, caption: str) -> None:
    _dismiss_keyboard(device)
    if not _caption_written(device, caption):
        raise RuntimeError("快手文案在收起键盘后丢失,已停止避免发布无标题话题的裸视频")


def publish_kuaishou(
    payload: PublishPayload,
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
) -> None:
    caption = caption_with_hashtags(
        payload.storyboard.kuaishou_caption, payload.storyboard.hashtags[:4]
    )

    def camera_permission_step(_popup_agent: PopupRescueAgent) -> None:
        ensure_kuaishou_ready(device)

    def media_permission_step(_popup_agent: PopupRescueAgent) -> None:
        _media_permission_step(device)

    def album_step(popup_agent: PopupRescueAgent) -> None:
        try:
            click_with_rescue(device, SELECTORS, "album", popup_agent, progress_callback)
            return
        except ElementNotFoundError:
            pass
        if device.text_exists("取消", timeout=0.5):
            device.click({"text": "取消"}, timeout=1.5)
            time.sleep(0.8)
        click_with_rescue(device, SELECTORS, "plus_tab", popup_agent, progress_callback)
        ensure_kuaishou_ready(device)
        click_with_rescue(device, SELECTORS, "album", popup_agent, progress_callback)

    def cover_step(popup_agent: PopupRescueAgent) -> None:
        _set_custom_cover(payload, device, popup_agent, progress_callback)

    def caption_input_step(popup_agent: PopupRescueAgent) -> None:
        _write_caption_with_verification(device, caption, popup_agent, progress_callback)

    def dismiss_keyboard_step(_popup_agent: PopupRescueAgent) -> None:
        _dismiss_keyboard_with_caption_check(device, caption)

    def direct_submit_step(popup_agent: PopupRescueAgent) -> None:
        click_with_rescue(device, SELECTORS, "publish", popup_agent, progress_callback)
        time.sleep(8.0)
        if device.text_exists("发布", timeout=1.0):
            raise RuntimeError("快手发布按钮仍存在,未能确认作品已提交")

    final_action: StepAction = direct_submit_step if payload.mode == "direct" else None
    final_key = "publish" if payload.mode == "direct" else "save_draft"
    publish_with_flow(
        payload,
        "kuaishou",
        PACKAGE,
        SELECTORS,
        [
            ("plus_tab", None),
            ("camera_permissions", camera_permission_step),
            ("album", album_step),
            ("media_permissions", media_permission_step),
            ("latest_video", None),
            ("album_next", None),
            ("cover", cover_step),
            ("editor_next", None),
            ("caption_input", caption_input_step),
            ("dismiss_keyboard", dismiss_keyboard_step),
            (final_key, final_action),
        ],
        device,
        popup_factory,
        progress_callback,
        preflight=ensure_kuaishou_ready,
    )
