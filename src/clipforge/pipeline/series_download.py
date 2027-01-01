import argparse
import asyncio
import ipaddress
import json
import re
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
from curl_cffi import requests as curl_requests

from clipforge.config import get_settings
from clipforge.pipeline.common import (
    CommandTimeoutError,
    _run_coro_in_thread,
    run_command,
    video_info,
)

ProgressCallback = Callable[[str], None]

MAX_EPISODES_PER_REQUEST = 200


class DownloadWindowPaused(RuntimeError):
    pass


def _deadline_timeout(default: float, deadline_ts: float | None) -> tuple[float, bool]:
    if deadline_ts is None:
        return default, False
    remaining = max(0.1, deadline_ts - time.time())
    return min(default, remaining), remaining < default


def _raise_if_deadline_reached(deadline_ts: float | None) -> None:
    if deadline_ts is not None and time.time() >= deadline_ts:
        raise DownloadWindowPaused("已到达下载时段结束时间")


def _run_command_stream_with_deadline(
    command: list[str],
    *,
    default_timeout: float,
    deadline_ts: float | None,
    on_line: ProgressCallback | None = None,
) -> str:
    timeout, capped = _deadline_timeout(default_timeout, deadline_ts)
    try:
        return run_command_stream(command, timeout=timeout, on_line=on_line)
    except CommandTimeoutError as exc:
        if capped:
            raise DownloadWindowPaused("下载时段结束\uff0c任务暂停到下一时段继续") from exc
        raise


def _run_command_with_deadline(
    command: list[str], *, default_timeout: float, deadline_ts: float | None
) -> None:
    timeout, capped = _deadline_timeout(default_timeout, deadline_ts)
    try:
        run_command(command, timeout=timeout)
    except CommandTimeoutError as exc:
        if capped:
            raise DownloadWindowPaused("下载时段结束\uff0c任务暂停到下一时段继续") from exc
        raise


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


async def _exec_stream(
    command: list[str], timeout: float, on_line: ProgressCallback | None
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
        raise CommandTimeoutError(f"command timed out after {timeout}s: {command[0]}") from exc
    await reader
    return process.returncode or 0, "\n".join(tail)


def run_command_stream(
    command: list[str],
    *,
    timeout: float,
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


def embed_sources(
    tmdb_id: int, season: int, episode: int, *, media_type: str = "tv"
) -> list[EmbedSource]:
    if media_type == "movie":
        url = f"https://embed.vidrift.net/embed/movie/{tmdb_id}?title=true"
    else:
        url = (
            f"https://embed.vidrift.net/embed/tv/{tmdb_id}/{season}/{episode}"
            "?title=true&hide=next%2Cepisodes%2Ccast"
        )
    return [EmbedSource(source="vidrift", url=url)]


def validate_series_slug(series_slug: str) -> str:
    slug = series_slug.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise ValueError("series_slug 只能包含小写字母、数字和连字符")
    return slug


def episode_base_name(series_slug: str, season: int, episode: int) -> str:
    slug = validate_series_slug(series_slug)
    return f"{slug}.s{season:02d}e{episode:02d}"


def media_base_name(series_slug: str, season: int, episode: int, media_type: str) -> str:
    if media_type == "movie":
        return f"{validate_series_slug(series_slug)}.movie"
    return episode_base_name(series_slug, season, episode)


def episode_output_dir(root: Path, series_slug: str, season: int) -> Path:
    slug = validate_series_slug(series_slug)
    return root / slug / f"S{season:02d}"


def media_output_dir(root: Path, series_slug: str, season: int, media_type: str) -> Path:
    if media_type == "movie":
        return root / validate_series_slug(series_slug) / "movie"
    return episode_output_dir(root, series_slug, season)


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
        "allow_redirects": True,
    }
    if proxy:
        request_kwargs["proxy"] = proxy
    with curl_requests.Session(impersonate="chrome131", trust_env=False) as session:
        response = session.get(embed.url, **request_kwargs)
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


def _doh_addresses(hostname: str, *, proxy: str = "") -> set[str]:
    addresses: set[str] = set()
    for query_type in ("A", "AAAA"):
        try:
            request_kwargs: dict[str, Any] = {
                "params": {"name": hostname, "type": query_type},
                "headers": {"accept": "application/dns-json"},
                "timeout": 10,
                "trust_env": False,
            }
            if proxy:
                request_kwargs["proxy"] = proxy
            response = httpx.get("https://cloudflare-dns.com/dns-query", **request_kwargs)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError, OSError):
            continue
        answers = payload.get("Answer", []) if isinstance(payload, dict) else []
        for answer in answers:
            if isinstance(answer, dict) and answer.get("type") in {1, 28}:
                with suppress(ValueError):
                    addresses.add(str(ipaddress.ip_address(str(answer.get("data") or ""))))
    return addresses


def validate_public_https_url(url: str, *, label: str, proxy: str = "") -> None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"{label} 必须是无凭据的 HTTPS 地址")
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
        addresses = {str(info[4][0]) for info in infos}
    except OSError as exc:
        addresses = _doh_addresses(parsed.hostname, proxy=proxy)
        if not addresses:
            raise ValueError(f"{label} 域名无法解析") from exc
    if not addresses:
        raise ValueError(f"{label} 域名无法解析")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError(f"{label} 不能指向内网或保留地址")


def validate_episode_streams(streams: EpisodeStreams, *, proxy: str = "") -> EpisodeStreams:
    validate_public_https_url(streams.video_m3u8, label="视频流地址", proxy=proxy)
    if streams.subtitle_m3u8:
        try:
            validate_public_https_url(streams.subtitle_m3u8, label="字幕地址", proxy=proxy)
        except ValueError:
            return replace(streams, subtitle_m3u8=None)
    return streams


def capture_episode_streams(
    tmdb_id: int,
    season: int,
    episode: int,
    *,
    proxy: str = "",
    media_type: str = "tv",
) -> EpisodeStreams:
    sources = embed_sources(tmdb_id, season, episode, media_type=media_type)
    vidrift = sources[0]
    try:
        return validate_episode_streams(sniff_vidrift_direct(vidrift, proxy=proxy), proxy=proxy)
    except Exception as exc:
        raise RuntimeError(f"vidrift 未解析出播放地址: {exc}") from exc


def _download_video(
    streams: EpisodeStreams,
    out_dir: Path,
    base: str,
    *,
    proxy: str = "",
    progress_callback: ProgressCallback | None = None,
    deadline_ts: float | None = None,
) -> Path:
    origin = "/".join(streams.embed_url.split("/", 3)[:3]) + "/"
    video_template = str(out_dir / f"{base}.video.%(ext)s")
    audio_template = str(out_dir / f"{base}.audio.%(ext)s")
    concurrent_fragments = max(1, get_settings().series_download_concurrent_fragments)
    common_args = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--force-ipv4",
        "--newline",
        "--concurrent-fragments",
        str(concurrent_fragments),
        "--referer",
        origin,
    ]
    if proxy:
        common_args.extend(["--proxy", proxy])
    _run_command_stream_with_deadline(
        [
            *common_args,
            "-f",
            "bv*/bestvideo",
            "-o",
            video_template,
            streams.video_m3u8,
        ],
        default_timeout=6 * 3600,
        deadline_ts=deadline_ts,
        on_line=progress_lines(progress_callback, "下载视频流"),
    )
    audio_error: RuntimeError | None = None
    try:
        _run_command_stream_with_deadline(
            [
                *common_args,
                "-f",
                "ba[language=en]/bestaudio/ba",
                "-o",
                audio_template,
                streams.video_m3u8,
            ],
            default_timeout=1800,
            deadline_ts=deadline_ts,
            on_line=progress_lines(progress_callback, "下载英文音轨"),
        )
    except DownloadWindowPaused:
        raise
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
        merge_target = target.with_name(f"{target.name}.merge.mp4")
        merge_target.unlink(missing_ok=True)
        _run_command_with_deadline(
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
                str(merge_target),
            ],
            default_timeout=1800,
            deadline_ts=deadline_ts,
        )
        if not merge_target.exists():
            raise FileNotFoundError("ffmpeg 未产出整理后的剧集 mp4")
        merge_target.replace(target)
        video_part.unlink(missing_ok=True)
        return target
    if progress_callback is not None:
        progress_callback("合并音视频")
    merge_target = target.with_name(f"{target.name}.merge.mp4")
    merge_target.unlink(missing_ok=True)
    _run_command_with_deadline(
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
            str(merge_target),
        ],
        default_timeout=1800,
        deadline_ts=deadline_ts,
    )
    if not merge_target.exists():
        raise FileNotFoundError("ffmpeg 未产出合并后的剧集 mp4")
    merge_target.replace(target)
    video_part.unlink(missing_ok=True)
    audio_part.unlink(missing_ok=True)
    return target


def _download_subtitle(
    streams: EpisodeStreams,
    out_dir: Path,
    base: str,
    *,
    proxy: str = "",
    deadline_ts: float | None = None,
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
            timeout, capped = _deadline_timeout(120, deadline_ts)
            request_kwargs: dict[str, Any] = {
                "headers": {"User-Agent": USER_AGENT, "Referer": origin},
                "timeout": timeout,
                "follow_redirects": True,
                "trust_env": False,
            }
            if proxy:
                request_kwargs["proxy"] = proxy
            response = httpx.get(subtitle_input, **request_kwargs)
            response.raise_for_status()
            temp_vtt.write_bytes(response.content)
            subtitle_input = str(temp_vtt)
        except httpx.TimeoutException as exc:
            if capped:
                raise DownloadWindowPaused("下载时段结束\uff0c字幕下载暂停到下一时段继续") from exc
            return None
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
            if proxy:
                command.extend(["-http_proxy", proxy])
        command.extend(
            [
                "-i",
                subtitle_input,
                "-c:s",
                "srt",
                str(target),
            ]
        )
        _run_command_with_deadline(command, default_timeout=900, deadline_ts=deadline_ts)
    except DownloadWindowPaused:
        raise
    except RuntimeError:
        return None
    finally:
        if temp_vtt is not None:
            temp_vtt.unlink(missing_ok=True)
    return target if target.exists() and target.stat().st_size > 100 else None


def _cached_episode_result(
    series_slug: str,
    season: int,
    episode: int,
    target: Path,
    out_dir: Path,
    base: str,
    *,
    proxy: str,
    deadline_ts: float | None,
) -> EpisodeDownloadResult | None:
    if not target.exists() or target.stat().st_size <= 100 * 1024 * 1024:
        return None
    try:
        duration, width, height, has_audio = video_info(target)
    except (RuntimeError, OSError, ValueError):
        target.unlink()
        return None
    if not has_audio:
        target.unlink()
        return None
    subtitle = out_dir / f"{base}.en.srt"
    metadata_path = out_dir / f"{base}.source.json"
    if not subtitle.exists() and metadata_path.exists():
        cached_streams: EpisodeStreams | None
        try:
            cached_streams = validate_episode_streams(
                EpisodeStreams(**json.loads(metadata_path.read_text(encoding="utf-8"))),
                proxy=proxy,
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            cached_streams = None
        if cached_streams is not None and cached_streams.subtitle_m3u8:
            _raise_if_deadline_reached(deadline_ts)
            downloaded_subtitle = _download_subtitle(
                cached_streams,
                out_dir,
                base,
                proxy=proxy,
                deadline_ts=deadline_ts,
            )
            if downloaded_subtitle is not None:
                subtitle = downloaded_subtitle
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


def download_series_episode(
    tmdb_id: int,
    series_slug: str,
    season: int,
    episode: int,
    *,
    root: Path,
    proxy: str = "",
    progress_callback: ProgressCallback | None = None,
    media_type: str = "tv",
    deadline_ts: float | None = None,
) -> EpisodeDownloadResult:
    out_dir = media_output_dir(root, series_slug, season, media_type)
    out_dir.mkdir(parents=True, exist_ok=True)
    base = media_base_name(series_slug, season, episode, media_type)
    target = out_dir / f"{base}.mp4"
    media_suffixes = {".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".aac"}
    leftover_parts = [
        path
        for pattern in (f"{base}.video.*", f"{base}.audio.*")
        for path in out_dir.glob(pattern)
        if path.suffix in media_suffixes
    ]
    if target.exists() and leftover_parts:
        target.unlink()
    cached_result = _cached_episode_result(
        series_slug,
        season,
        episode,
        target,
        out_dir,
        base,
        proxy=proxy,
        deadline_ts=deadline_ts,
    )
    if cached_result is not None:
        return cached_result

    _raise_if_deadline_reached(deadline_ts)
    if progress_callback is not None:
        progress_callback("解析播放地址")
    if media_type == "tv":
        streams = capture_episode_streams(tmdb_id, season, episode, proxy=proxy)
    else:
        streams = capture_episode_streams(
            tmdb_id, season, episode, proxy=proxy, media_type=media_type
        )
    metadata_path = out_dir / f"{base}.source.json"
    metadata_path.write_text(
        json.dumps(asdict(streams), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _raise_if_deadline_reached(deadline_ts)
    video_path = _download_video(
        streams,
        out_dir,
        base,
        proxy=proxy,
        progress_callback=progress_callback,
        deadline_ts=deadline_ts,
    )
    _raise_if_deadline_reached(deadline_ts)
    if progress_callback is not None:
        progress_callback("下载英文字幕")
    subtitle_path = _download_subtitle(streams, out_dir, base, proxy=proxy, deadline_ts=deadline_ts)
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
