import json
import time
from typing import Any

from clipforge.db import append_agent_log
from clipforge.publish.base import PublishPayload, UiDevice, caption_with_hashtags
from clipforge.publish.device import ElementNotFoundError
from clipforge.publish.platforms.common import (
    STEP_LABELS,
    PopupFactory,
    ProgressCallback,
    click_with_rescue,
    default_popup_factory,
    input_with_rescue,
)

PACKAGE = "com.xingin.xhs"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {"resourceId": "com.xingin.xhs:id/plus", "description": "底部加号"},
    "album": {"text": "相册"},
    "latest_video": {"resourceId": "com.xingin.xhs:id/first_video"},
    "next": {"text": "下一步"},
    "edit_cover": {"text": "编辑封面"},
    "cover_image": {"resourceId": "com.xingin.xhs:id/first_image"},
    "cover_confirm": {"text": "完成"},
    "title_input": {"resourceId": "com.xingin.xhs:id/title_input"},
    "body_input": {"resourceId": "com.xingin.xhs:id/body_input"},
    "save_draft": {"text": "存草稿"},
    "publish": {"text": "发布"},
}


def publish_xiaohongshu(
    payload: PublishPayload,
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
) -> None:
    popup_agent = popup_factory(payload.job_id, "xiaohongshu", device)
    if progress_callback is not None:
        progress_callback("打开 App")
    device.launch_app(PACKAGE)
    for key in ("plus_tab", "album", "latest_video", "next"):
        if progress_callback is not None:
            progress_callback(STEP_LABELS.get(key, f"执行 {key}"))
        click_with_rescue(device, SELECTORS, key, popup_agent, progress_callback)

    try:
        if progress_callback is not None:
            progress_callback("设置封面")
        device.push_media(payload.cover_path, f"clipforge_{payload.job_id}_cover.jpg")
        time.sleep(0.3)
        device.click(SELECTORS["edit_cover"], timeout=3.0)
        device.click(SELECTORS["cover_image"], timeout=5.0)
        device.click(SELECTORS["cover_confirm"], timeout=5.0)
    except ElementNotFoundError:
        append_agent_log(
            payload.job_id,
            0,
            "xiaohongshu_cover_fallback",
            json.dumps({"platform": "xiaohongshu"}, ensure_ascii=False),
            "未找到封面编辑入口,降级保留视频首帧",
            agent_type="platform",
        )

    body = caption_with_hashtags(payload.storyboard.xhs_body, payload.storyboard.hashtags)
    if progress_callback is not None:
        progress_callback("填写标题")
    input_with_rescue(
        device,
        SELECTORS,
        "title_input",
        payload.storyboard.xhs_title,
        popup_agent,
        progress_callback,
    )
    if progress_callback is not None:
        progress_callback("填写正文")
    input_with_rescue(device, SELECTORS, "body_input", body, popup_agent, progress_callback)
    final_key = "save_draft" if payload.mode == "draft" else "publish"
    if progress_callback is not None:
        progress_callback(STEP_LABELS.get(final_key, "提交发布"))
    click_with_rescue(device, SELECTORS, final_key, popup_agent, progress_callback)
