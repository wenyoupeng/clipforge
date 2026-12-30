from collections.abc import Iterator

import pytest

from clipforge.config import Settings, reset_settings_cache
from clipforge.db import init_db
from clipforge.schemas import Line, Shot, ShotAnnotation, Storyboard


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch) -> Iterator[Settings]:
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ASSETS_DIR", str(tmp_path / "assets"))
    monkeypatch.setenv("SERIES_DOWNLOAD_DIR", str(tmp_path / "series"))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("TTS_PROVIDER", "mock")
    monkeypatch.setenv("MIN_VIDEO_SECONDS", "1")
    monkeypatch.setenv("MAX_VIDEO_SECONDS", "900")
    monkeypatch.setenv("PUBLISHER_TYPE", "mock")
    monkeypatch.setenv("PUBLISH_COOLDOWN_MIN_SEC", "0")
    monkeypatch.setenv("PUBLISH_COOLDOWN_MAX_SEC", "0")
    monkeypatch.setenv("PUBLISH_WINDOW_START", "00:00")
    monkeypatch.setenv("PUBLISH_WINDOW_END", "23:59")
    monkeypatch.setenv("AUTO_APPROVE_GREEN", "false")
    reset_settings_cache()
    from clipforge.config import get_settings

    settings = get_settings()
    init_db()
    yield settings
    reset_settings_cache()


def make_shots(count: int = 4, duration: float = 3.0) -> list[Shot]:
    return [
        Shot(
            id=f"S{index:02d}",
            start=(index - 1) * duration,
            end=index * duration,
            duration=duration,
        )
        for index in range(1, count + 1)
    ]


def make_storyboard(
    text: str = "这句口播用来测试节奏。",
    shot_ids: list[str] | None = None,
    audio_duration: float | None = 3.0,
) -> Storyboard:
    shots = shot_ids or ["S01"]
    return Storyboard(
        hook_title_line1="海外好物",
        hook_title_line2="一眼心动",
        douyin_caption="测试文案",
        kuaishou_caption="快手测试文案",
        hashtags=["#测试", "#好物", "#开箱"],
        xhs_title="测试封面标题",
        xhs_body="测试正文",
        cover_shot_id="S01",
        shot_annotations=[ShotAnnotation(shot_id="S01", action="展示产品")],
        lines=[
            Line(
                id="L01",
                text=text,
                highlight_keywords=[],
                shot_ids=shots,
                audio_duration=audio_duration,
                audio_path="audio/L01.mp3" if audio_duration else None,
            )
        ],
    )
