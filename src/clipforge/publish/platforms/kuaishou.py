from typing import Any

from clipforge.publish.base import PublishPayload, UiDevice, caption_with_hashtags
from clipforge.publish.platforms.common import (
    PopupFactory,
    ProgressCallback,
    default_popup_factory,
    publish_with_flow,
)

PACKAGE = "com.smile.gifmaker"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {"resourceId": "com.smile.gifmaker:id/plus", "description": "底部加号"},
    "album": {"text": "相册"},
    "latest_video": {"resourceId": "com.smile.gifmaker:id/first_video"},
    "next": {"text": "下一步"},
    "caption_input": {"className": "android.widget.EditText"},
    "save_draft": {"text": "存草稿"},
    "publish": {"text": "发布"},
}


def publish_kuaishou(
    payload: PublishPayload,
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
) -> None:
    caption = caption_with_hashtags(
        payload.storyboard.kuaishou_caption, payload.storyboard.hashtags
    )
    final_key = "save_draft" if payload.mode == "draft" else "publish"
    publish_with_flow(
        payload,
        "kuaishou",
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
    )
