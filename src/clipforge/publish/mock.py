import json
from typing import Literal

from clipforge.publish.base import BasePublisher, PublishPayload
from clipforge.schemas import PublishResult, as_platform


class MockPublisher(BasePublisher):
    def publish(self, payload: PublishPayload, platform: str) -> PublishResult:
        if not payload.video_path.exists():
            raise FileNotFoundError(f"成片不存在: {payload.video_path}")
        if platform == "xiaohongshu" and not payload.cover_path.exists():
            raise FileNotFoundError(f"小红书封面不存在: {payload.cover_path}")
        evidence_dir = payload.video_path.parent / "publish_mock"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = evidence_dir / f"{platform}.json"
        evidence_path.write_text(
            json.dumps(
                {
                    "job_id": payload.job_id,
                    "platform": platform,
                    "mode": payload.mode,
                    "video": str(payload.video_path),
                    "cover": str(payload.cover_path) if platform == "xiaohongshu" else None,
                    "douyin_caption": payload.storyboard.douyin_caption,
                    "kuaishou_caption": payload.storyboard.kuaishou_caption,
                    "xhs_title": payload.storyboard.xhs_title,
                    "xhs_body": payload.storyboard.xhs_body,
                    "hashtags": payload.storyboard.hashtags,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        status: Literal["DRAFT_SAVED", "PUBLISHED"] = (
            "DRAFT_SAVED" if payload.mode == "draft" else "PUBLISHED"
        )
        return PublishResult(
            platform=as_platform(platform),
            status=status,
            message=f"mock 已{'存草稿' if payload.mode == 'draft' else '发布'}",
        )
