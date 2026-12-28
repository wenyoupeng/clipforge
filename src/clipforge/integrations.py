import json
import os
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from clipforge.config import get_settings

INTEGRATION_SETTINGS_FILE = "integration_settings.json"
FEISHU_WEBHOOK_KEY = "feishu_webhook_url"
FEISHU_HOSTS = {"open.feishu.cn", "open.larksuite.com"}
INTEGRATION_WRITE_LOCK = threading.Lock()


def integration_settings_path() -> Path:
    return get_settings().data_dir / INTEGRATION_SETTINGS_FILE


def read_integration_settings() -> dict[str, str]:
    path = integration_settings_path()
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): str(value) for key, value in payload.items() if isinstance(value, str)}


def write_integration_value(key: str, value: str) -> None:
    path = integration_settings_path()
    value = value.strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.tmp")
    with INTEGRATION_WRITE_LOCK:
        payload = read_integration_settings()
        if value:
            payload[key] = value
        else:
            payload.pop(key, None)
        descriptor = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2)
        temp_path.replace(path)


def validate_feishu_webhook_url(value: str) -> str:
    url = value.strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in FEISHU_HOSTS:
        raise ValueError("飞书 Webhook 必须是 open.feishu.cn 或 open.larksuite.com 的 HTTPS 地址")
    if not parsed.path.startswith("/open-apis/bot/v2/hook/"):
        raise ValueError("飞书 Webhook 路径应类似 /open-apis/bot/v2/hook/xxx")
    return url


def runtime_feishu_webhook_url() -> str:
    return read_integration_settings().get(FEISHU_WEBHOOK_KEY, "")


def effective_feishu_webhook_url() -> str:
    return runtime_feishu_webhook_url() or get_settings().feishu_webhook_url


def mask_secret_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url)
    tail = parsed.path.rsplit("/", 1)[-1]
    masked_tail = f"…{tail[-6:]}" if len(tail) > 6 else "…"
    return f"{parsed.scheme}://{parsed.netloc}/open-apis/bot/v2/hook/{masked_tail}"


def feishu_config_status() -> dict[str, object]:
    runtime = runtime_feishu_webhook_url()
    env_value = get_settings().feishu_webhook_url
    url = runtime or env_value
    return {
        "configured": bool(url),
        "source": "网页配置" if runtime else ("环境变量" if env_value else "未配置"),
        "masked_url": mask_secret_url(url),
    }
