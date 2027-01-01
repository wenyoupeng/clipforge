from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    assets_dir: Path = Path("assets")
    docker_external_network: str = "devpilot"

    llm_provider: Literal["openai_compat", "mock"] = "mock"
    llm_base_url: str = "https://api.aipilot.wiki/v1"
    llm_api_key: str = ""
    llm_model: str = "devin/claude-opus-5-6-fast"
    llm_vision_model: str = ""
    llm_text_model: str = ""
    max_llm_calls_per_job: int = 12
    max_llm_translation_calls_per_job: int = 10
    max_llm_popup_calls_per_job: int = 20

    tts_provider: Literal["edge_tts", "dashscope_cosyvoice", "openai_tts", "mock"] = "edge_tts"
    tts_voice: str = "zh-CN-YunxiNeural"
    tts_base_url: str = "https://api.aipilot.wiki/v1"
    tts_api_key: str = ""
    dashscope_api_key: str = ""

    ingest_proxy: str = ""
    stream_ingest_proxy: str = ""
    tmdb_proxy: str = ""
    tmdb_api_token: str = ""
    series_download_dir: Path = Path("data/series")
    series_auto_import: bool = True
    series_download_start_time: str = "21:00"
    series_download_end_time: str = "09:00"
    series_download_concurrent_fragments: int = 8
    ytdlp_cookies_path: str = ""
    min_video_seconds: float = 10.0
    max_video_seconds: float = 1500.0
    longform_max_video_seconds: float = 3 * 3600.0
    max_scene_shots: int = 48
    max_upload_mb: int = 1024

    automation_paused: bool = False
    discover_auto_enqueue: bool = False
    discover_min_score: int = 7
    daily_auto_job_limit: int = 2
    discover_interval_minutes: int = 60
    auto_approve_green: bool = False

    publisher_type: Literal["mock", "adb"] = "mock"
    publish_platforms: str = "douyin,kuaishou,xiaohongshu"
    publish_mode: Literal["draft", "direct"] = "draft"
    allow_unreviewed_direct_publish: bool = False
    publish_window_start: str = "09:00"
    publish_window_end: str = "22:30"
    publish_draft_ignore_window: bool = True
    publish_cooldown_min_sec: int = 900
    publish_cooldown_max_sec: int = 1800
    daily_publish_limit_per_platform: int = 2
    series_hourly_publish_episode_count: int = 0
    series_hourly_publish_platforms: str = "douyin,kuaishou"
    series_hourly_publish_platform_gap_minutes: int = 10
    adb_serial: str = ""
    ws_scrcpy_url: str = ""
    phone_screen_url: str = ""

    feishu_webhook_url: str = ""
    public_base_url: str = ""
    retention_days: int = 7
    scheduler_tick_seconds: float = 60.0

    web_auth_user: str = ""
    web_auth_pass: str = ""

    @field_validator("data_dir", "assets_dir", "series_download_dir", mode="after")
    @classmethod
    def expand_path(cls, value: Path) -> Path:
        return value.expanduser()

    @field_validator(
        "publish_window_start",
        "publish_window_end",
        "series_download_start_time",
        "series_download_end_time",
        mode="after",
    )
    @classmethod
    def validate_clock_time(cls, value: str) -> str:
        try:
            hour_text, minute_text = value.split(":", 1)
            hour = int(hour_text)
            minute = int(minute_text)
        except ValueError as exc:
            raise ValueError("时间格式必须为 HH:MM") from exc
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("时间格式必须为 HH:MM")
        return f"{hour:02d}:{minute:02d}"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "clipforge.db"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def vision_model(self) -> str:
        return self.llm_vision_model or self.llm_model

    @property
    def text_model(self) -> str:
        return self.llm_text_model or self.llm_model

    @property
    def enabled_publish_platforms(self) -> list[str]:
        aliases = {"xhs": "xiaohongshu"}
        platforms: list[str] = []
        for raw in self.publish_platforms.split(","):
            platform = aliases.get(raw.strip().lower(), raw.strip().lower())
            if platform in {"douyin", "kuaishou", "xiaohongshu"} and platform not in platforms:
                platforms.append(platform)
        return platforms

    @property
    def enabled_series_hourly_publish_platforms(self) -> list[str]:
        aliases = {"xhs": "xiaohongshu"}
        platforms: list[str] = []
        for raw in self.series_hourly_publish_platforms.split(","):
            platform = aliases.get(raw.strip().lower(), raw.strip().lower())
            if platform in {"douyin", "kuaishou", "xiaohongshu"} and platform not in platforms:
                platforms.append(platform)
        return platforms

    @property
    def effective_phone_screen_url(self) -> str:
        return self.phone_screen_url or self.ws_scrcpy_url

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.series_download_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings


def reset_settings_cache() -> None:
    get_settings.cache_clear()
