from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from clipforge.schemas import PublishResult, Storyboard

PLATFORMS = ("douyin", "kuaishou", "xiaohongshu")


@dataclass(frozen=True)
class PublishPayload:
    job_id: str
    video_path: Path
    cover_path: Path
    storyboard: Storyboard
    mode: str
    pipeline_type: str = "short"


class UiDevice(Protocol):
    serial: str

    def ensure_ready(self) -> int: ...

    def push_media(self, local_path: Path, remote_name: str) -> str: ...

    def refresh_media(self, remote_path: str) -> None: ...

    def cleanup_old_files(self, days: int = 3) -> None: ...

    def lock_screen(self) -> None: ...

    def launch_app(self, package: str) -> None: ...

    def click(self, selector: dict[str, Any], timeout: float = 8.0) -> None: ...

    def input_text(self, selector: dict[str, Any], text: str, timeout: float = 8.0) -> None: ...

    def element_text(self, selector: dict[str, Any], timeout: float = 1.0) -> str: ...

    def press_back(self) -> None: ...

    def element_exists(self, selector: dict[str, Any], timeout: float = 1.0) -> bool: ...

    def text_exists(self, text: str, timeout: float = 1.0) -> bool: ...

    def tap_normalized(self, x: float, y: float) -> None: ...

    def swipe_normalized(
        self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 500
    ) -> None: ...

    def screenshot(self, target: Path) -> Path: ...


class BasePublisher(ABC):
    @abstractmethod
    def publish(self, payload: PublishPayload, platform: str) -> PublishResult:
        raise NotImplementedError


def caption_with_hashtags(caption: str, hashtags: list[str]) -> str:
    tags = " ".join(tag if tag.startswith("#") else f"#{tag}" for tag in hashtags)
    return f"{caption}\n{tags}".strip()
