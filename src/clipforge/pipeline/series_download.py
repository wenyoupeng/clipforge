import argparse
import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from clipforge.pipeline.common import _run_coro_in_thread, run_command, video_info

ProgressCallback = Callable[[str], None]

MAX_EPISODES_PER_REQUEST = 200

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


async def _exec_stream(
    command: list[str], timeout: int, on_line: ProgressCallback | None
) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    tail: deque[str] = deque(maxlen=200)

    async def read_output() -> None:
        if process.stdout is None:
            return
        while True:
            raw = await process.stdout.readline()
            if not raw:
                return
            clean = raw.decode("utf-8", errors="replace").rstrip()
            tail.append(clean)
            if on_line is not None and clean:
                on_line(clean)

    reader = asyncio.create_task(read_output())
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        await reader
        raise RuntimeError(f"command timed out after {timeout}s: {command[0]}") from exc
    await reader
    return process.returncode or 0, "\n".join(tail)


def run_command_stream(
    command: list[str],
    *,
    timeout: int,
    on_line: ProgressCallback | None = None,
) -> str:
    coro = _exec_stream(command, timeout, on_line)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        returncode, output = asyncio.run(coro)
    else:
        returncode, output = _run_coro_in_thread(coro)
    if returncode != 0:
        raise RuntimeError(f"command failed ({returncode}): {command[0]}\n{output[-2000:]}")
    return output


def progress_lines(
    progress_callback: ProgressCallback | None, stage: str
) -> ProgressCallback | None:
    if progress_callback is None:
        return None

    def handle(line: str) -> None:
        if "[download]" not in line:
            return
        percent = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
        fragment = re.search(r"frag\s+(\d+/\d+)", line)
        parts = [stage]
        if percent:
            parts.append(f"{float(percent.group(1)):.0f}%")
        if fragment:
            parts.append(f"分片 {fragment.group(1)}")
        if len(parts) > 1:
            progress_callback(" ".join(parts))

    return handle


@dataclass(frozen=True)
class EmbedSource:
    source: str
    url: str


@dataclass(frozen=True)
class EpisodeStreams:
    source: str
    embed_url: str
    video_m3u8: str
    subtitle_m3u8: str | None


@dataclass(frozen=True)
class EpisodeDownloadResult:
    series_slug: str
    season: int
    episode: int
    file_path: str
    subtitle_path: str | None
    duration: float
    width: int
    height: int
    has_audio: bool
    source: str


def embed_sources(tmdb_id: int, season: int, episode: int) -> list[EmbedSource]:
    return [
        EmbedSource(
            source="vidrift",
            url=(
                f"https://embed.vidrift.net/embed/tv/{tmdb_id}/{season}/{episode}"
                "?title=true&hide=next%2Cepisodes%2Ccast"
            ),
        ),
        EmbedSource(
            source="vidfast",
            url=(
                f"https://vidfast.vc/tv/{tmdb_id}/{season}/{episode}"
                "?autoPlay=true&poster=true&title=true&pip=hide"
            ),
        ),
        EmbedSource(
            source="vidsrc",
            url=f"https://vsembed.su/embed/tv/{tmdb_id}/{season}/{episode}?autoplay=1",
        ),
    ]


def validate_series_slug(series_slug: str) -> str:
    slug = series_slug.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise ValueError("series_slug 只能包含小写字母、数字和连字符")
    return slug


def episode_base_name(series_slug: str, season: int, episode: int) -> str:
    slug = validate_series_slug(series_slug)
    return f"{slug}.s{season:02d}e{episode:02d}"


def episode_output_dir(root: Path, series_slug: str, season: int) -> Path:
    slug = validate_series_slug(series_slug)
    return root / slug / f"S{season:02d}"


def _chromium_executable() -> str:
    configured = os.environ.get("CHROMIUM_PATH", "").strip()
    if configured:
        return configured
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("未找到 Chromium/Chrome 可执行文件")


def _close_popup(popup: Any) -> None:
    with suppress(Exception):
        popup.close()


def _try_start_player(page: Any) -> None:
    with suppress(Exception):
        page.mouse.click(682, 384)
    for frame in page.frames:
        with suppress(Exception):
            video = frame.query_selector("video")
            if video is not None:
                video.evaluate("v => { v.muted = true; v.play().catch(() => {}); }")
            button = frame.query_selector("button,.play,.jw-icon-playback,.vjs-big-play-button")
            if button is not None:
                button.click(timeout=800)


def parse_embed_meta(html: str) -> dict[str, Any]:
    match = re.search(r"var\s+embedMeta\s*=\s*(\{.*?\})\s*;\s*</script>", html, re.S)
    if match is None:
        raise ValueError("播放页缺少 embedMeta")
    data = json.loads(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("embedMeta 格式无效")
    return data


def sniff_vidrift_direct(embed: EmbedSource, *, proxy: str = "") -> EpisodeStreams:
    if embed.source != "vidrift":
        raise ValueError("direct sniff only supports vidrift")
    request_kwargs: dict[str, Any] = {
        "headers": {"User-Agent": USER_AGENT},
        "timeout": 30,
        "follow_redirects": True,
        "trust_env": False,
    }
    if proxy:
        request_kwargs["proxy"] = proxy
    response = httpx.get(embed.url, **request_kwargs)
    response.raise_for_status()
    meta = parse_embed_meta(response.text)
    video = next(
        (
            str(meta[key])
            for key in ("bigbangUrl", "bigbangFallback", "bigbangLast")
            if str(meta.get(key) or "").startswith("https://")
        ),
        "",
    )
    if not video:
        raise ValueError("vidrift 播放页没有直出 BigBang m3u8")
    subtitles = meta.get("bigbangSubtitles")
    subtitle = ""
    if isinstance(subtitles, list):
        subtitle = next(
            (
                str(item.get("url") or "")
                for item in subtitles
                if isinstance(item, dict)
                and str(item.get("lang") or "").lower() == "en"
                and str(item.get("url") or "").startswith("https://")
            ),
            "",
        )
    return EpisodeStreams(
        source="vidrift-direct",
        embed_url=embed.url,
        video_m3u8=video,
        subtitle_m3u8=subtitle or None,
    )


def sniff_embed_source(
    embed: EmbedSource,
    *,
    timeout_ms: int = 35000,
    proxy: str = "",
) -> list[str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("缺少 playwright 依赖\uff0c无法解析剧集播放地址") from exc

    found: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        if ".m3u8" in url and url not in seen:
            seen.add(url)
            found.append(url)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=_chromium_executable(),
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            proxy={"server": proxy} if proxy else None,
        )
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                viewport={"width": 1365, "height": 768},
                locale="en-US",
            )
            context.on("request", lambda request: add(str(request.url)))
            context.on("response", lambda response: add(str(response.url)))
            page = context.new_page()
            page.on("popup", _close_popup)
            with suppress(Exception):
                page.goto(embed.url, wait_until="domcontentloaded", timeout=30000)
            deadline = time.monotonic() + timeout_ms / 1000
            clicked = False
            while time.monotonic() < deadline and not found:
                if not clicked:
                    clicked = True
                    _try_start_player(page)
                page.wait_for_timeout(1000)
        finally:
            browser.close()
    return found


def choose_streams(source: EmbedSource, urls: list[str]) -> EpisodeStreams:
    if not urls:
        raise ValueError(f"{source.source} 未捕获到 m3u8")
    master = next((url for url in urls if "/master.m3u8" in url), None)
    video = master or next((url for url in urls if "/subs/" not in url), urls[0])
    subtitle = next((url for url in urls if "/subs/en" in url), None)
    return EpisodeStreams(
        source=source.source,
        embed_url=source.url,
        video_m3u8=video,
        subtitle_m3u8=subtitle,
    )


def validate_public_https_url(url: str, *, label: str, allow_unresolved: bool = False) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"{label} 必须是无凭据的 HTTPS 地址")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        if allow_unresolved:
            return
        raise ValueError(f"{label} 域名无法解析") from exc
    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise ValueError(f"{label} 域名无法解析")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError(f"{label} 不能指向内网或保留地址")


def validate_episode_streams(
    streams: EpisodeStreams, *, allow_unresolved: bool = False
) -> EpisodeStreams:
    validate_public_https_url(
        streams.video_m3u8, label="视频流地址", allow_unresolved=allow_unresolved
    )
    if streams.subtitle_m3u8:
        try:
            validate_public_https_url(
                streams.subtitle_m3u8, label="字幕地址", allow_unresolved=allow_unresolved
            )
        except ValueError:
            return replace(streams, subtitle_m3u8=None)
    return streams


def capture_episode_streams(
    tmdb_id: int,
    season: int,
    episode: int,
    *,
    proxy: str = "",
) -> EpisodeStreams:
    errors: list[str] = []
    sources = embed_sources(tmdb_id, season, episode)
    vidrift = sources[0]
    try:
        return validate_episode_streams(
            sniff_vidrift_direct(vidrift, proxy=proxy), allow_unresolved=bool(proxy)
        )
    except Exception as exc:
        errors.append(f"vidrift-direct: {exc}")
    for source in sources:
        try:
            urls = sniff_embed_source(source, proxy=proxy)
            return validate_episode_streams(
                choose_streams(source, urls), allow_unresolved=bool(proxy)
            )
        except Exception as exc:
            errors.append(f"{source.source}: {exc}")
    raise RuntimeError("所有剧集源都未解析出播放地址;" + ";".join(errors))


def _download_video(
    streams: EpisodeStreams,
    out_dir: Path,
    base: str,
    *,
    proxy: str = "",
    progress_callback: ProgressCallback | None = None,
) -> Path:
    origin = "/".join(streams.embed_url.split("/", 3)[:3]) + "/"
    video_template = str(out_dir / f"{base}.video.%(ext)s")
    audio_template = str(out_dir / f"{base}.audio.%(ext)s")
    common_args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--force-ipv4",
        "--newline",
        "--referer",
        origin,
    ]
    if proxy:
        common_args.extend(["--proxy", proxy])
    run_command_stream(
        [
            *common_args,
            "-f",
            "bv*/bestvideo",
            "-o",
            video_template,
            streams.video_m3u8,
        ],
        timeout=6 * 3600,
        on_line=progress_lines(progress_callback, "下载视频流"),
    )
    audio_error: RuntimeError | None = None
    try:
        run_command_stream(
            [
                *common_args,
                "-f",
                "ba[language=en]/bestaudio/ba",
                "-o",
                audio_template,
                streams.video_m3u8,
            ],
            timeout=1800,
            on_line=progress_lines(progress_callback, "下载英文音轨"),
        )
    except RuntimeError as exc:
        audio_error = exc
    video_parts = sorted(out_dir.glob(f"{base}.video.*"))
    audio_parts = sorted(out_dir.glob(f"{base}.audio.*"))
    media_suffixes = {".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".aac"}
    video_part = next((path for path in video_parts if path.suffix in media_suffixes), None)
    audio_part = next((path for path in audio_parts if path.suffix in media_suffixes), None)
    if video_part is None:
        raise FileNotFoundError("yt-dlp 未产出剧集视频流")
    target = out_dir / f"{base}.mp4"
    if audio_part is None:
        _, _, _, has_audio = video_info(video_part)
        if not has_audio:
            raise FileNotFoundError("yt-dlp 未产出剧集音频流") from audio_error
        if progress_callback is not None:
            progress_callback("整理合并流视频")
        run_command(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_part),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(target),
            ],
            timeout=1800,
        )
        video_part.unlink(missing_ok=True)
        if not target.exists():
            raise FileNotFoundError("ffmpeg 未产出整理后的剧集 mp4")
        return target
    if progress_callback is not None:
        progress_callback("合并音视频")
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_part),
            "-i",
            str(audio_part),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(target),
        ],
        timeout=1800,
    )
    video_part.unlink(missing_ok=True)
    audio_part.unlink(missing_ok=True)
    if not target.exists():
        raise FileNotFoundError("ffmpeg 未产出合并后的剧集 mp4")
    return target


def _download_subtitle(
    streams: EpisodeStreams, out_dir: Path, base: str, *, proxy: str = ""
) -> Path | None:
    if not streams.subtitle_m3u8:
        return None
    target = out_dir / f"{base}.en.srt"
    origin = "/".join(streams.embed_url.split("/", 3)[:3]) + "/"
    subtitle_input = streams.subtitle_m3u8
    temp_vtt: Path | None = None
    if subtitle_input.lower().split("?", 1)[0].endswith(".vtt"):
        temp_vtt = out_dir / f"{base}.en.vtt"
        try:
            request_kwargs: dict[str, Any] = {
                "headers": {"User-Agent": USER_AGENT, "Referer": origin},
                "timeout": 120,
                "follow_redirects": True,
                "trust_env": False,
            }
            if proxy:
                request_kwargs["proxy"] = proxy
            response = httpx.get(subtitle_input, **request_kwargs)
            response.raise_for_status()
            temp_vtt.write_bytes(response.content)
            subtitle_input = str(temp_vtt)
        except (httpx.HTTPError, OSError):
            return None
    try:
        command = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        if subtitle_input.startswith(("http://", "https://")):
            command.extend(["-headers", f"Referer: {origin}\r\n"])
        command.extend(
            [
                "-i",
                subtitle_input,
                "-c:s",
                "srt",
                str(target),
            ]
        )
        run_command(command, timeout=900)
    except RuntimeError:
        return None
    finally:
        if temp_vtt is not None:
            temp_vtt.unlink(missing_ok=True)
    return target if target.exists() and target.stat().st_size > 100 else None


def download_series_episode(
    tmdb_id: int,
    series_slug: str,
    season: int,
    episode: int,
    *,
    root: Path,
    proxy: str = "",
    progress_callback: ProgressCallback | None = None,
) -> EpisodeDownloadResult:
    out_dir = episode_output_dir(root, series_slug, season)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = episode_base_name(series_slug, season, episode)
    target = out_dir / f"{base}.mp4"
    if target.exists() and target.stat().st_size > 100 * 1024 * 1024:
        try:
            duration, width, height, has_audio = video_info(target)
        except (RuntimeError, OSError, ValueError):
            target.unlink()
        else:
            if has_audio:
                subtitle = out_dir / f"{base}.en.srt"
                return EpisodeDownloadResult(
                    series_slug=series_slug,
                    season=season,
                    episode=episode,
                    file_path=str(target),
                    subtitle_path=str(subtitle) if subtitle.exists() else None,
                    duration=duration,
                    width=width,
                    height=height,
                    has_audio=True,
                    source="cached",
                )
            target.unlink()

    if progress_callback is not None:
        progress_callback("解析播放地址")
    streams = capture_episode_streams(tmdb_id, season, episode, proxy=proxy)
    metadata_path = out_dir / f"{base}.source.json"
    metadata_path.write_text(
        json.dumps(asdict(streams), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    video_path = _download_video(
        streams, out_dir, base, proxy=proxy, progress_callback=progress_callback
    )
    if progress_callback is not None:
        progress_callback("下载英文字幕")
    subtitle_path = _download_subtitle(streams, out_dir, base, proxy=proxy)
    if progress_callback is not None:
        progress_callback("验证音视频轨")
    duration, width, height, has_audio = video_info(video_path)
    if not has_audio:
        raise RuntimeError("下载完成的视频没有音频轨\uff0c需检查 yt-dlp 格式选择")
    return EpisodeDownloadResult(
        series_slug=series_slug,
        season=season,
        episode=episode,
        file_path=str(video_path),
        subtitle_path=str(subtitle_path) if subtitle_path else None,
        duration=duration,
        width=width,
        height=height,
        has_audio=has_audio,
        source=streams.source,
    )


def parse_episode_ranges(value: str) -> list[int]:
    episodes: set[int] = set()
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        if "-" in item:
            start_text, end_text = item.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if end < start:
                raise ValueError(f"集数范围无效: {item}")
            if end - start + 1 > MAX_EPISODES_PER_REQUEST:
                raise ValueError(f"单次最多下载 {MAX_EPISODES_PER_REQUEST} 集")
            episodes.update(range(start, end + 1))
        else:
            episodes.add(int(item))
    if not episodes:
        raise ValueError("至少需要一个集数")
    if len(episodes) > MAX_EPISODES_PER_REQUEST:
        raise ValueError(f"单次最多下载 {MAX_EPISODES_PER_REQUEST} 集")
    return sorted(episodes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解析并下载海外剧集单集")
    parser.add_argument("tmdb_id", type=int)
    parser.add_argument("series_slug")
    parser.add_argument("season", type=int)
    parser.add_argument("episodes", help="例如 1 或 1-8 或 1,2,5")
    parser.add_argument("--root", type=Path, default=Path("data/series"))
    parser.add_argument("--proxy", default="")
    args = parser.parse_args(argv)

    results: list[dict[str, object]] = []
    for episode in parse_episode_ranges(args.episodes):
        print(f"=== {args.series_slug} S{args.season}E{episode} ===", flush=True)
        try:
            result = download_series_episode(
                args.tmdb_id,
                args.series_slug,
                args.season,
                episode,
                root=args.root,
                proxy=args.proxy,
            )
            results.append({"episode": episode, **asdict(result)})
            print(f"OK {result.file_path}", flush=True)
        except Exception as exc:
            results.append({"episode": episode, "error": str(exc)})
            print(f"ERROR {exc}", file=sys.stderr, flush=True)
    output_path = args.root / args.series_slug / f"s{args.season:02d}-download-results.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    failed = [item for item in results if "error" in item]
    print(f"DONE total={len(results)} failed={len(failed)}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
