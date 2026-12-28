import hashlib
import json
import logging
import re
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from defusedxml import ElementTree as SafeET

from clipforge.config import get_settings
from clipforge.db import (
    count_auto_enqueued_today,
    create_job,
    get_candidate,
    list_candidates,
    list_watch_sources,
    require_candidate,
    update_candidate,
    update_watch_source_fetch,
    upsert_candidate,
)
from clipforge.llm_client import LLMClient
from clipforge.pipeline.common import run_command
from clipforge.schemas import DiscoveredItem

logger = logging.getLogger(__name__)

RECOMMENDED_SOURCES: list[dict[str, str]] = [
    {
        "name": "Courtroom Reality 庭审现场",
        "source_type": "dailymotion_api",
        "url": "https://api.dailymotion.com/videos?owners=x6uzvte&sort=recent&limit=10&fields=id,title,description,url,duration,thumbnail_url,created_time",
        "category_tag": "法庭调解",
    },
    {
        "name": "CourtCaseUSA 法庭冲突",
        "source_type": "dailymotion_api",
        "url": "https://api.dailymotion.com/videos?owners=x31nm3c&sort=recent&limit=10&fields=id,title,description,url,duration,thumbnail_url,created_time",
        "category_tag": "法庭冲突",
    },
    {
        "name": "Policecam Justice 执法纪实",
        "source_type": "dailymotion_api",
        "url": "https://api.dailymotion.com/videos?owners=x3l0ryg&sort=recent&limit=10&fields=id,title,description,url,duration,thumbnail_url,created_time",
        "category_tag": "执法纪实",
    },
    {
        "name": "Legal Oddities 法律奇闻",
        "source_type": "dailymotion_api",
        "url": "https://api.dailymotion.com/videos?owners=x6fscaq&sort=recent&limit=10&fields=id,title,description,url,duration,thumbnail_url,created_time",
        "category_tag": "法律奇闻",
    },
]


def import_recommended_sources() -> int:
    existing = {str(source["url"]) for source in list_watch_sources()}
    imported = 0
    for preset in RECOMMENDED_SOURCES:
        if preset["url"] in existing:
            continue
        from clipforge.db import create_watch_source

        create_watch_source(
            preset["name"], preset["source_type"], preset["url"], preset["category_tag"], True
        )
        imported += 1
    return imported


def test_source_connectivity(source: dict[str, Any]) -> tuple[bool, str]:
    try:
        items = fetch_source_items(source)
    except Exception as exc:
        update_watch_source_fetch(int(source["id"]), str(exc), touch=False)
        return False, str(exc)
    update_watch_source_fetch(int(source["id"]), touch=False)
    return True, f"连通成功,抓取到 {len(items)} 条"


def normalize_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.startswith("utm_") or key in {"feature", "si", "fbclid", "gclid"}:
            continue
        query.append((key, value))
    netloc = parsed.netloc.lower()
    scheme = parsed.scheme.lower() or "https"
    path = parsed.path.rstrip("/") or "/"
    youtube_id = ""
    if netloc == "youtu.be":
        youtube_id = path.strip("/").split("/", 1)[0]
    elif netloc.endswith("youtube.com"):
        query_map = dict(query)
        if path == "/watch":
            youtube_id = query_map.get("v", "")
        elif path.startswith("/shorts/"):
            youtube_id = path.split("/", 2)[2].split("/", 1)[0]
    if youtube_id:
        return f"https://www.youtube.com/watch?v={youtube_id}"
    return urlunsplit((scheme, netloc, path, urlencode(query), ""))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(element: ET.Element, names: set[str]) -> str:
    for child in element:
        if _local_name(child.tag) in names:
            return (child.text or "").strip()
    return ""


def parse_feed(xml_text: str) -> list[DiscoveredItem]:
    root = SafeET.fromstring(xml_text)
    nodes = [element for element in root.iter() if _local_name(element.tag) in {"entry", "item"}]
    items: list[DiscoveredItem] = []
    for node in nodes:
        title = _child_text(node, {"title"})
        description = _child_text(node, {"description", "summary", "subtitle"})
        published = _child_text(node, {"published", "updated", "pubdate"})
        link = ""
        thumbnail = ""
        video_url = ""
        for child in node.iter():
            name = _local_name(child.tag)
            if name == "link":
                rel = child.attrib.get("rel", "alternate")
                href = child.attrib.get("href", "") or (child.text or "").strip()
                if href and (rel == "alternate" or not link):
                    link = href
            elif name == "thumbnail" and not thumbnail:
                thumbnail = child.attrib.get("url", "")
            elif name == "enclosure":
                enclosure_url = child.attrib.get("url", "")
                enclosure_type = child.attrib.get("type", "")
                if enclosure_url and enclosure_type.startswith("video/"):
                    video_url = enclosure_url
            elif name == "content":
                media_url = child.attrib.get("url", "")
                media_type = child.attrib.get("type", "")
                if media_url and (
                    media_type.startswith("video/") or child.attrib.get("medium") == "video"
                ):
                    video_url = media_url
                if not description:
                    description = (child.text or "").strip()
        source_url = video_url or link
        if source_url and title:
            items.append(
                DiscoveredItem(
                    source_url=normalize_url(source_url),
                    title=title.strip(),
                    description=description.strip(),
                    thumbnail_url=thumbnail,
                    published_at=published or None,
                )
            )
    return items


def fetch_youtube_rss(url: str) -> list[DiscoveredItem]:
    settings = get_settings()
    response = httpx.get(url, proxy=settings.ingest_proxy or None, timeout=30, trust_env=False)
    response.raise_for_status()
    return parse_feed(response.text)


def fetch_generic_rss(url: str) -> list[DiscoveredItem]:
    return fetch_youtube_rss(url)


def _plain_text(value: object) -> str:
    text = re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.IGNORECASE)
    return re.sub(r"<[^>]+>", "", text).strip()


def _url_with_page(url: str, page: int) -> str:
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["page"] = str(page)
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
    )


def _watermark_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    # 留 10 分钟重叠,避免上一页抓取期间刚发布的视频被水位线永久跳过
    return parsed.timestamp() - 600


def fetch_dailymotion_api(
    url: str, since: str | None = None, max_pages: int = 20
) -> list[DiscoveredItem]:
    settings = get_settings()
    watermark = _watermark_timestamp(since)
    query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    paginate_to_watermark = watermark is not None and query.get("sort") == "recent"
    try:
        start_page = max(1, int(query.get("page", "1")))
    except ValueError:
        start_page = 1
    items: list[DiscoveredItem] = []
    for page in range(start_page, start_page + max_pages):
        response = httpx.get(
            _url_with_page(url, page),
            proxy=settings.ingest_proxy or None,
            timeout=30,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
        rows = [row for row in payload.get("list", []) if isinstance(row, dict)]
        created_times: list[float] = []
        for row in rows:
            video_id = str(row.get("id") or "")
            video_url = str(row.get("url") or "")
            if not video_url and video_id:
                video_url = f"https://www.dailymotion.com/video/{video_id}"
            title = str(row.get("title") or "").strip()
            if not video_url or not title:
                continue
            created_time = row.get("created_time")
            published_at = None
            if created_time is not None:
                created_timestamp = float(created_time)
                created_times.append(created_timestamp)
                published_at = datetime.fromtimestamp(created_timestamp, UTC).isoformat()
            duration = row.get("duration")
            items.append(
                DiscoveredItem(
                    source_url=normalize_url(video_url),
                    title=title,
                    description=_plain_text(row.get("description")),
                    thumbnail_url=str(row.get("thumbnail_url") or ""),
                    duration_sec=float(duration) if duration is not None else None,
                    published_at=published_at,
                )
            )
        if not paginate_to_watermark or not payload.get("has_more"):
            break
        if watermark is None or not created_times or min(created_times) <= watermark:
            break
    return items


def fetch_ytdlp_playlist(url: str) -> list[DiscoveredItem]:
    settings = get_settings()
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--flat-playlist",
        "--dump-json",
        "--playlist-end",
        "15",
        "--no-warnings",
    ]
    if settings.ingest_proxy:
        command.extend(["--proxy", settings.ingest_proxy])
    command.extend(["--", url])
    result = run_command(command, timeout=180)
    items: list[DiscoveredItem] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        item_url = payload.get("webpage_url") or payload.get("url") or ""
        if item_url and not item_url.startswith(("http://", "https://")):
            item_url = f"https://www.youtube.com/watch?v={item_url}"
        if not item_url:
            continue
        items.append(
            DiscoveredItem(
                source_url=normalize_url(item_url),
                title=str(payload.get("title") or "未命名视频"),
                description=str(payload.get("description") or ""),
                thumbnail_url=str(payload.get("thumbnail") or ""),
                duration_sec=(
                    float(payload["duration"]) if payload.get("duration") is not None else None
                ),
                published_at=payload.get("upload_date"),
            )
        )
    return items


def fetch_source_items(source: dict[str, Any]) -> list[DiscoveredItem]:
    source_type = str(source["source_type"])
    url = str(source["url"])
    if source_type == "ytdlp_playlist":
        return fetch_ytdlp_playlist(url)
    if source_type == "dailymotion_api":
        since = str(source.get("last_fetched_at") or "") or None
        return fetch_dailymotion_api(url, since=since)
    if source_type == "youtube_rss":
        return fetch_youtube_rss(url)
    return fetch_generic_rss(url)


def passes_deterministic_filters(item: DiscoveredItem) -> bool:
    if urlsplit(item.source_url).scheme not in {"http", "https"}:
        return False
    text = f"{item.title} {item.description}".casefold()
    strong_noise_pattern = re.compile(
        r"courses2day|\bfull\s+(?:movie|series|drama)\b|\bshort\s+drama\b"
        r"|\bcomplete\s+series\b|\bofficial\s+trailer\b|\bpodcast\b"
    )
    title_noise_pattern = re.compile(r"\bgameplay\b|\btrailer\b")
    live_title_pattern = re.compile(r"\blivestream\b|\blive\s+stream\b|\bfull\s+stream\b")
    live_broadcast_pattern = re.compile(r"^(?:LIVE(?:\s|[:\-|])|\[LIVE\])")
    title_text = item.title.casefold()
    if (
        live_broadcast_pattern.search(item.title)
        or live_title_pattern.search(title_text)
        or strong_noise_pattern.search(text)
        or title_noise_pattern.search(title_text)
    ):
        return False
    settings = get_settings()
    return item.duration_sec is None or 30 <= item.duration_sec <= settings.max_video_seconds


def _mock_score(item: DiscoveredItem) -> tuple[int, str]:
    digest = hashlib.sha256(item.source_url.encode()).hexdigest()
    score = 6 + int(digest[:2], 16) % 4
    return score, "mock:按标题与链接确定性评估种草潜力"


def score_candidates(items: list[DiscoveredItem]) -> list[tuple[int, str]]:
    settings = get_settings()
    if not items:
        return []
    prompt_payload = [item.model_dump() for item in items]
    client = LLMClient(None)
    if settings.llm_provider == "mock":
        client.chat_text(
            [{"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)}],
            stage="discover_score",
            json_response=True,
        )
        return [_mock_score(item) for item in items]

    prompt = (
        "你是服务国内短视频用户的海外纪实内容选品编辑,主方向是法庭、执法、调解节目,"
        "次要方向是自动化农业/工厂和国内少见的奇闻异物。请给每个候选视频打 1-10 分并给出一句话理由。"
        "最高优先级评估:是否有真实的人际冲突、执法过程、庭审问答、调解反转或明确处罚结果;"
        "标题是否提供足够事实锚点;画面是否能剪出 20-60 秒的完整小故事;国内观众是否会因为好奇、"
        "争议、情绪或结果反差而停下来。法庭/执法/调解内容优先级明显高于普通产品、新闻和生活视频。"
        "严格降分:电影、短剧、连续剧、游戏、体育、课程广告、普通新闻播报、无冲突闲聊、单纯产品介绍、"
        "音乐/影视剪辑、内容标题无法判断具体事件的素材。包含血腥重伤、露骨伤亡、儿童受侵害细节或"
        "过度暴力展示的素材也要严格降分,优先选择能看到冲突升级和结果、但不依赖血腥画面的内容。"
        "合集不是缺点,可以按其中最有传播潜力的一个真实事件评估;标题里直接写出人物行为、法官/警察反应"
        "或结果反转的候选应加分。只有能写出具体中文封面标题、并具备清楚冲突和结果的候选才能给 8-10 分,"
        "7 分仅用于事实锚点较弱但仍可观察的内容,普通新闻或无法判断事件的视频最多 5 分。"
        '只返回 JSON:{"scores":[{"index":0,"score":8,"reason":"..."}]}。\n'
        + json.dumps(prompt_payload, ensure_ascii=False)
    )
    text = client.chat_text(
        [{"role": "user", "content": prompt}], stage="discover_score", json_response=True
    )
    payload = json.loads(text[text.find("{") : text.rfind("}") + 1])
    scores = payload.get("scores", [])
    by_index = {
        int(item.get("index", -1)): (int(item.get("score", 1)), str(item.get("reason", "")))
        for item in scores
        if isinstance(item, dict)
    }
    return [by_index.get(index, (1, "模型未返回有效评分")) for index in range(len(items))]


def enqueue_candidate(candidate_id: int) -> str:
    candidate = require_candidate(candidate_id)
    if candidate["status"] == "QUEUED" and candidate.get("job_id"):
        return str(candidate["job_id"])
    if candidate["status"] in {"IGNORED", "FILTERED"}:
        raise ValueError("已忽略或已过滤的候选不能制作")
    job_id = create_job("url", str(candidate["source_url"]), str(candidate["title"]))
    update_candidate(candidate_id, status="QUEUED", job_id=job_id)
    return job_id


def process_source(source: dict[str, Any]) -> dict[str, int]:
    settings = get_settings()
    stats = {"fetched": 0, "new": 0, "filtered": 0, "queued": 0}
    try:
        items = fetch_source_items(source)
    except Exception as exc:
        update_watch_source_fetch(int(source["id"]), str(exc), touch=False)
        raise
    update_watch_source_fetch(int(source["id"]))
    stats["fetched"] = len(items)
    existing_by_url = {str(candidate["source_url"]): candidate for candidate in list_candidates()}
    new_items: list[tuple[int, DiscoveredItem]] = []
    for item in items:
        normalized = item.model_copy(update={"source_url": normalize_url(item.source_url)})
        if not passes_deterministic_filters(normalized):
            continue
        candidate_id = upsert_candidate(
            source_id=int(source["id"]),
            source_url=normalized.source_url,
            title=normalized.title,
            description=normalized.description,
            thumbnail_url=normalized.thumbnail_url,
            duration_sec=normalized.duration_sec,
            published_at=normalized.published_at,
        )
        if candidate_id is not None:
            stats["new"] += 1
            new_items.append((candidate_id, normalized))
        else:
            existing = existing_by_url.get(normalized.source_url)
            if (
                existing is not None
                and existing.get("ai_score") is None
                and str(existing.get("status")) == "NEW"
            ):
                new_items.append((int(existing["id"]), normalized))

    scored = score_candidates([item for _, item in new_items])
    scored_rows = sorted(
        zip(new_items, scored, strict=True),
        key=lambda pair: (-pair[1][0], pair[0][0]),
    )
    for (candidate_id, _), (score, reason) in scored_rows:
        if score < settings.discover_min_score:
            update_candidate(candidate_id, ai_score=score, ai_reason=reason, status="FILTERED")
            stats["filtered"] += 1
            continue
        update_candidate(candidate_id, ai_score=score, ai_reason=reason, status="NEW")
        if (
            settings.discover_auto_enqueue
            and count_auto_enqueued_today() < settings.daily_auto_job_limit
        ):
            enqueue_candidate(candidate_id)
            stats["queued"] += 1
    return stats


def run_discovery_once() -> list[dict[str, int]]:
    results = []
    for source in list_watch_sources(enabled_only=True):
        try:
            results.append(process_source(source))
        except Exception:
            logger.exception("discover source failed: %s", source.get("id"))
            continue
    return results


def new_candidates() -> list[dict[str, Any]]:
    return [
        candidate
        for candidate in list_candidates(status="NEW")
        if get_candidate(int(candidate["id"]))
    ]
