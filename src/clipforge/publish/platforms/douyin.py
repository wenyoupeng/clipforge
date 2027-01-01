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
    publish_with_flow,
)
from clipforge.publish.popup_agent import PopupRescueAgent

PACKAGE = "com.ss.android.ugc.aweme"
SELECTORS: dict[str, dict[str, Any]] = {
    "plus_tab": {
        "description": "拍摄\uff0c按钮",
        "_timeout": 5.0,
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
    "title_input": {"text": "添加标题", "_timeout": 30.0},
    "body_input": {"text": "添加作品描述..", "_timeout": 30.0},
    "edit_cover": {"text": "编辑封面", "_timeout": 60.0},
    "cover_guide_close": {"description": "关闭", "_timeout": 0.8, "_optional": True},
    "cover_album": {"text": "相册", "_timeout": 3.0},
    "cover_save": {"text": "保存", "_timeout": 5.0},
    "cover_next": {"text": "下一步", "_timeout": 3.0},
    "input_done": {"text": "完成", "_timeout": 2.0, "_optional": True},
    "declare_entry": {"text": "添加自主声明", "_timeout": 4.0},
    "declare_repost": {"text": "内容为转载信息", "_timeout": 4.0},
    "declare_external": {"text": "内容取材站外", "_timeout": 5.0},
    "declare_ai": {"text": "内容由AI生成", "_timeout": 1.5, "_optional": True},
    "publish_confirm": {"text": "发作品", "_timeout": 2.0, "_delay_before": 0.5},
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
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if device.text_exists("登录后即可拍摄视频", timeout=0.8):
            raise RuntimeError("抖音未登录,请先在手机实时屏幕中登录账号后重试")
        if device.text_exists("继续编辑作品吗", timeout=0.5):
            try:
                device.click({"text": "存草稿"}, timeout=1.5)
            except ElementNotFoundError:
                device.tap_normalized(0.32, 0.463)
            time.sleep(1.0)
            continue
        if device.element_exists({"description": "拍摄\uff0c按钮"}, timeout=0.2):
            return
        time.sleep(0.5)
    if device.text_exists("继续编辑作品吗", timeout=0.5):
        raise RuntimeError("抖音继续编辑提示未关闭,已停止发布避免误入旧草稿")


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
            "douyin_cover_fallback",
            json.dumps({"platform": "douyin"}, ensure_ascii=False),
            "竖版封面文件不存在,降级使用视频帧封面",
            agent_type="platform",
        )
        return
    if progress_callback is not None:
        progress_callback("上传竖版封面")
    device.push_media(payload.cover_path, f"clipforge_{payload.job_id}_cover.jpg")
    cover_editor_opened = False
    try:
        click_with_rescue(device, SELECTORS, "edit_cover", popup_agent, progress_callback)
        cover_editor_opened = True
        click_with_rescue(device, SELECTORS, "cover_guide_close", popup_agent, progress_callback)
        click_with_rescue(device, SELECTORS, "cover_album", popup_agent, progress_callback)
        time.sleep(1.0)
        device.tap_normalized(0.166, 0.175)
        time.sleep(1.2)
        # 封面编辑器右上角的“保存/下一步”不总是暴露给无障碍树。
        for _ in range(3):
            device.tap_normalized(0.875, 0.044)
            publish_page_visible = False
            for _ in range(6):
                if device.text_exists("添加标题", timeout=0.2) or device.text_exists(
                    "添加作品描述..", timeout=0.2
                ):
                    publish_page_visible = True
                    break
                time.sleep(0.5)
            if publish_page_visible:
                break
    except ElementNotFoundError as exc:
        if cover_editor_opened:
            device.press_back()
        append_agent_log(
            payload.job_id,
            0,
            "douyin_cover_fallback",
            json.dumps({"platform": "douyin", "error": str(exc)}, ensure_ascii=False),
            "未找到抖音自定义封面入口,降级使用视频帧封面",
            agent_type="platform",
        )


def _remove_template_tag(payload: PublishPayload, device: UiDevice) -> None:
    if device.text_exists("拍同款", timeout=0.4):
        device.tap_normalized(0.94, 0.756)
        time.sleep(0.5)
        append_agent_log(
            payload.job_id,
            0,
            "douyin_template_tag_removed",
            json.dumps({"platform": "douyin"}, ensure_ascii=False),
            "已移除发布页自动带入的无关拍同款模板标签",
            agent_type="platform",
        )


def _set_repost_declaration(
    payload: PublishPayload,
    device: UiDevice,
    popup_agent: PopupRescueAgent,
    progress_callback: ProgressCallback,
) -> None:
    selected_text = "内容为转载信息 · 站外"
    if device.text_exists(selected_text, timeout=0.5):
        return
    for _ in range(5):
        if device.text_exists("添加自主声明", timeout=0.5):
            break
        device.swipe_normalized(0.5, 0.79, 0.5, 0.28, duration_ms=500)
        time.sleep(0.8)
    click_with_rescue(device, SELECTORS, "declare_entry", popup_agent, progress_callback)
    time.sleep(1.0)
    click_with_rescue(device, SELECTORS, "declare_repost", popup_agent, progress_callback)
    time.sleep(1.2)
    click_with_rescue(device, SELECTORS, "declare_external", popup_agent, progress_callback)
    time.sleep(1.2)
    for _ in range(3):
        if device.text_exists(selected_text, timeout=0.5):
            append_agent_log(
                payload.job_id,
                0,
                "douyin_repost_declaration",
                json.dumps(
                    {"platform": "douyin", "declaration": selected_text}, ensure_ascii=False
                ),
                "已选择抖音作者声明:内容为转载信息 · 站外",
                agent_type="platform",
            )
            return
        device.swipe_normalized(0.5, 0.62, 0.5, 0.42, duration_ms=350)
        time.sleep(0.6)
    raise RuntimeError("抖音转载信息/站外声明未确认,已停止发布避免缺少声明")


def publish_douyin(
    payload: PublishPayload,
    device: UiDevice,
    popup_factory: PopupFactory = default_popup_factory,
    progress_callback: ProgressCallback = None,
) -> None:
    caption = caption_with_hashtags(payload.storyboard.douyin_caption, payload.storyboard.hashtags)
    final_key = "save_draft" if payload.mode == "draft" else "publish"
    is_horizontal = payload.pipeline_type in {"longform", "curiosity"}

    def cover_step(popup_agent: PopupRescueAgent) -> None:
        _set_custom_cover(payload, device, popup_agent, progress_callback)

    def remove_template_step(_popup_agent: PopupRescueAgent) -> None:
        _remove_template_tag(payload, device)

    def repost_declaration_step(popup_agent: PopupRescueAgent) -> None:
        _set_repost_declaration(payload, device, popup_agent, progress_callback)

    def direct_submit_step(popup_agent: PopupRescueAgent) -> None:
        click_with_rescue(device, SELECTORS, "publish", popup_agent, progress_callback)
        time.sleep(1.2)
        if device.text_exists("内容由AI生成", timeout=1.5):
            click_with_rescue(device, SELECTORS, "declare_ai", popup_agent, progress_callback)
            time.sleep(0.5)
            click_with_rescue(device, SELECTORS, "publish_confirm", popup_agent, progress_callback)
        time.sleep(2.0)
        if device.text_exists("发作品", timeout=1.0):
            raise RuntimeError("抖音发布按钮仍存在,未能确认作品已提交")

    steps: list[tuple[str, StepAction]] = [
        ("plus_tab", None),
        ("album", None),
        ("latest_video", None),
        ("next", None),
        ("next_editor", None),
    ]
    if is_horizontal:
        steps.extend(
            [
                ("cover", cover_step),
                ("title_input", payload.storyboard.xhs_title),
                ("body_input", caption),
                ("input_done", None),
                ("remove_template_tag", remove_template_step),
            ]
        )
        if payload.pipeline_type == "longform":
            steps.append(("declare_repost_external", repost_declaration_step))
    else:
        steps.append(("caption_input", caption))
    if final_key == "publish":
        steps.append((final_key, direct_submit_step))
    else:
        steps.append((final_key, None))
    publish_with_flow(
        payload,
        "douyin",
        PACKAGE,
        SELECTORS,
        steps,
        device,
        popup_factory,
        progress_callback,
        preflight=ensure_douyin_logged_in,
    )
