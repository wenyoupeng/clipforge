import time
from typing import Any

from clipforge.publish.base import PublishPayload, UiDevice, caption_with_hashtags
from clipforge.publish.device import ElementNotFoundError
from clipforge.publish.platforms.common import (
    PopupFactory,
    ProgressCallback,
    default_popup_factory,
    publish_with_flow,
)

PACKAGE = "com.ss.android.ugc.aweme"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {
        "description": "拍摄\uff0c按钮",
        "_timeout": 2.0,
        "_fallback_tap": (0.5, 0.948),
        "_fallback_requires": ("首页", "朋友", "消息", "我"),
    },
    "album": {"text": "相册"},
    "latest_video": {
        "resourceId": "com.ss.android.ugc.aweme:id/first_video",
        "_timeout": 2.0,
        "_fallback_tap": (0.166, 0.218),
        "_fallback_requires": ("所有照片", "视频"),
    },
    "next": {"text": "下一步"},
    "next_editor": {"text": "下一步", "_timeout": 3.0, "_optional": True, "_delay_before": 2.0},
    "caption_input": {"className": "android.widget.EditText"},
    "save_draft": {
        "text": "存草稿",
        "_restart_package": PACKAGE,
        "_delay_before": 2.0,
        "_timeout": 5.0,
        "_missing_error": "抖音草稿恢复入口未出现,已在发布确认页安全停止,请用手机实时屏幕人工接管",
    },
    "publish": {"text": "发作品"},
}


def ensure_douyin_logged_in(device: UiDevice) -> None:
    if device.text_exists("登录后即可拍摄视频", timeout=1.5):
        raise RuntimeError("抖音未登录,请先在手机实时屏幕中登录账号后重试")
    if device.text_exists("继续编辑作品吗", timeout=0.8):
        try:
            device.click({"text": "存草稿"}, timeout=1.5)
        except ElementNotFoundError:
            device.tap_normalized(0.32, 0.463)
        time.sleep(1.0)


def publish_douyin(
    payload: PublishPayload,
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
) -> None:
    caption = caption_with_hashtags(payload.storyboard.douyin_caption, payload.storyboard.hashtags)
    final_key = "save_draft" if payload.mode == "draft" else "publish"
    publish_with_flow(
        payload,
        "douyin",
        PACKAGE,
        SELECTORS,
        [
            ("plus_tab", None),
            ("album", None),
            ("latest_video", None),
            ("next", None),
            ("next_editor", None),
            ("caption_input", caption),
            (final_key, None),
        ],
        device,
        popup_factory,
        progress_callback,
        preflight=ensure_douyin_logged_in,
    )
