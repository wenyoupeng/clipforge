from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path("data")
    assets_dir: Path = Path("assets")

    llm_provider: Literal["openai_compat", "mock"] = "mock"
    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    llm_api_key: str = ""
    llm_model: str = "qwen-vl-plus"

    tts_provider: Literal["edge_tts", "dashscope_cosyvoice", "openai_tts", "mock"] = "edge_tts"
    tts_voice: str = "zh-CN-YunxiNeural"
    tts_base_url: str = "https://api.openai.com/v1"
    tts_api_key: str = ""
    dashscope_api_key: str = ""

    ingest_proxy: str = ""
    ytdlp_cookies_path: str = ""
    min_video_seconds: float = 10.0
    max_video_seconds: float = 900.0
    max_upload_mb: int = 1024

    web_auth_user: str = ""
    web_auth_pass: str = ""

    @field_validator("data_dir", "assets_dir", mode="after")
    @classmethod
    def expand_path(cls, value: Path) -> Path:
        return value.expanduser()

    @property
    def database_path(self) -> Path:
        return self.data_dir / "clipforge.db"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    def ensure_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.assets_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings


def reset_settings_cache() -> None:
    get_settings.cache_clear()
