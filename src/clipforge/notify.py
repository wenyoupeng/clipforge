from typing import Any

import httpx

from clipforge.config import get_settings
from clipforge.integrations import effective_feishu_webhook_url


def send_feishu_card(title: str, lines: list[str], *, color: str = "blue") -> bool:
    webhook_url = effective_feishu_webhook_url()
    if not webhook_url:
        return False
    content = "\n".join(f"- {line}" for line in lines)
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": color,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
        },
    }
    try:
        response = httpx.post(webhook_url, json=payload, timeout=10, trust_env=False)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        return False
    if isinstance(body, dict):
        if "code" in body and body["code"] != 0:
            return False
        if "StatusCode" in body and body["StatusCode"] != 0:
            return False
    return True


def notify_wait_review(job_id: str, review_url: str) -> bool:
    return send_feishu_card(
        "ClipForge 待人工审片",
        [f"任务:{job_id}", f"[打开审片台]({review_url})"],
        color="yellow",
    )


def notify_render_completed(job_id: str, job_url: str) -> bool:
    return send_feishu_card(
        "ClipForge 审核通过,成片已完成",
        [f"任务:{job_id}", f"[打开成品与发布台]({job_url})"],
        color="green",
    )


def notify_feishu_test() -> bool:
    return send_feishu_card(
        "ClipForge 飞书连接测试",
        ["Webhook 配置成功,后续审片、成片、发布与风控消息会发到这里"],
        color="blue",
    )


def notify_publish_completed(job_id: str, platform_lines: list[str]) -> bool:
    return send_feishu_card(
        "ClipForge 发布流程结束",
        [f"任务:{job_id}", *platform_lines],
        color="green",
    )


def notify_risk(
    job_id: str, platform: str, reason: str, screenshot_path: str | None = None
) -> bool:
    settings = get_settings()
    lines = [f"任务:{job_id}", f"平台:{platform}", f"原因:{reason}"]
    if screenshot_path:
        lines.append(f"现场截图:{screenshot_path}")
    if settings.effective_phone_screen_url:
        lines.append(f"[立即接管手机]({settings.effective_phone_screen_url})")
    return send_feishu_card("ClipForge 发布风控中止", lines, color="red")


def notify_failure(job_id: str, step: str, reason: str) -> bool:
    return send_feishu_card(
        "ClipForge 任务失败",
        [f"任务:{job_id}", f"阶段:{step}", f"原因:{reason}"],
        color="red",
    )


def notify_low_battery(serial: str, percent: int) -> bool:
    return send_feishu_card(
        "ClipForge 手机电量提醒",
        [f"设备:{serial}", f"当前电量:{percent}%,低于 20%"],
        color="orange",
    )
