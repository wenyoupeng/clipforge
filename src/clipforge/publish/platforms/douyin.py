from typing import Any

from clipforge.publish.base import PublishPayload, UiDevice, caption_with_hashtags
from clipforge.publish.platforms.common import (
    PopupFactory,
    ProgressCallback,
    default_popup_factory,
    publish_with_flow,
)

PACKAGE = "com.ss.android.ugc.aweme"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {"description": "拍摄\uff0c按钮"},
    "album": {"text": "相册"},
    "latest_video": {"resourceId": "com.ss.android.ugc.aweme:id/first_video"},
    "next": {"text": "下一步"},
    "caption_input": {"className": "android.widget.EditText"},
    "save_draft": {"text": "存草稿"},
    "publish": {"text": "发布"},
}


def ensure_douyin_logged_in(device: UiDevice) -> None:
    if device.text_exists("登录后即可拍摄视频", timeout=1.5):
        raise RuntimeError("抖音未登录,请先在手机实时屏幕中登录账号后重试")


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
            ("caption_input", caption),
            (final_key, None),
        ],
        device,
        popup_factory,
        progress_callback,
        preflight=ensure_douyin_logged_in,
    )
