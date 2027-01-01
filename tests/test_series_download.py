from pathlib import Path

import pytest

from clipforge.pipeline.series_download import (
    EpisodeStreams,
    download_series_episode,
    embed_sources,
    episode_base_name,
    parse_episode_ranges,
)


def test_embed_sources_include_episode_in_all_urls() -> None:
    sources = embed_sources(111803, 3, 1)
    assert [source.source for source in sources] == ["vidrift"]
    assert all("/111803/3/1" in source.url for source in sources)


def test_series_slug_rejects_path_traversal() -> None:
    with pytest.raises(ValueError):
        episode_base_name("../escape", 3, 1)
    with pytest.raises(ValueError):
        episode_base_name("white_lotus", 3, 1)


def test_parse_episode_ranges() -> None:
    assert parse_episode_ranges("1,3-5, 8") == [1, 3, 4, 5, 8]
    with pytest.raises(ValueError):
        parse_episode_ranges("")
    with pytest.raises(ValueError, match="最多下载"):
        parse_episode_ranges("1-1000000")


def test_download_video_muxes_separate_audio(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int = 600) -> None:
        commands.append(command)
        if "-m" in command and "yt_dlp" in command:
            output = Path(command[-2])
            is_video = ".video." in output.name
            output.parent.mkdir(parents=True, exist_ok=True)
            output.with_suffix(".mp4").write_bytes(b"video" if is_video else b"audio")
            return None
        if command[0] == "ffmpeg":
            target = Path(command[-1])
            target.write_bytes(b"merged")
            return None
        return None

    def fake_stream(
        command: list[str],
        *,
        timeout: int,
        on_line: object = None,
    ) -> str:
        fake_run(command, timeout=timeout)
        return ""

    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    monkeypatch.setattr("clipforge.pipeline.series_download.run_command_stream", fake_stream)
    streams = EpisodeStreams(
        source="vidrift",
        embed_url="https://embed.vidrift.net/embed/tv/111803/3/1",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8=None,
    )
    from clipforge.pipeline.series_download import _download_video

    target = _download_video(streams, tmp_path, episode_base_name("white-lotus", 3, 1))
    assert target.name == "white-lotus.s03e01.mp4"
    assert target.read_bytes() == b"merged"
    yt_commands = [command for command in commands if "-m" in command]
    assert any("bv*/bestvideo" in command for command in yt_commands)
    assert any("ba[language=en]/bestaudio/ba" in command for command in yt_commands)
    for command in yt_commands:
        concurrent_index = command.index("--concurrent-fragments")
        assert command[concurrent_index + 1] == "8"


def test_parse_embed_meta_and_direct_stream_selection() -> None:
    from clipforge.pipeline.series_download import parse_embed_meta

    html = """<script>var embedMeta = {\"bigbangUrl\":\"https://cdn.example/index.m3u8\",\"bigbangFallback\":\"\",\"bigbangLast\":\"\",\"bigbangSubtitles\":[{\"lang\":\"en\",\"url\":\"https://cdn.example/en.vtt\"}]};</script>"""
    meta = parse_embed_meta(html)
    assert meta["bigbangUrl"] == "https://cdn.example/index.m3u8"
    assert meta["bigbangSubtitles"][0]["url"] == "https://cdn.example/en.vtt"


def test_validate_public_https_url_rejects_embedded_credentials() -> None:
    from clipforge.pipeline.series_download import validate_public_https_url

    with pytest.raises(ValueError, match="无凭据"):
        validate_public_https_url("https://user:pass@example.com/video.m3u8", label="视频流地址")


def test_validate_public_https_url_rejects_private_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipforge.pipeline.series_download import validate_public_https_url

    monkeypatch.setattr(
        "clipforge.pipeline.series_download.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("192.168.1.10", 443))],
    )
    with pytest.raises(ValueError, match="内网"):
        validate_public_https_url("https://cdn.example/video.m3u8", label="视频流地址")


def test_cached_download_without_audio_is_redownloaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out_dir = tmp_path / "white-lotus" / "S03"
    out_dir.mkdir(parents=True)
    cached = out_dir / "white-lotus.s03e01.mp4"
    cached.write_bytes(b"x" * (101 * 1024 * 1024))
    calls: list[tuple[int, str, int, int]] = []

    monkeypatch.setattr(
        "clipforge.pipeline.series_download.video_info",
        lambda path: (60.0, 1920, 1080, False),
    )

    def fake_capture(tmdb_id: int, season: int, episode: int, *, proxy: str = "") -> EpisodeStreams:
        calls.append((tmdb_id, proxy, season, episode))
        raise RuntimeError("stop after cache validation")

    monkeypatch.setattr("clipforge.pipeline.series_download.capture_episode_streams", fake_capture)
    with pytest.raises(RuntimeError, match="stop after cache validation"):
        download_series_episode(111803, "white-lotus", 3, 1, root=tmp_path)
    assert calls == [(111803, "", 3, 1)]
    assert not cached.exists()


def test_local_vtt_subtitle_command_omits_http_headers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from clipforge.pipeline.series_download import _download_subtitle

    commands: list[list[str]] = []

    class FakeResponse:
        content = b"WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n"

        def raise_for_status(self) -> None:
            return None

    def fake_httpx_get(url: str, **kwargs: object) -> FakeResponse:
        return FakeResponse()

    def fake_run(command: list[str], *, timeout: int = 600) -> None:
        commands.append(command)
        Path(command[-1]).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n" + "hello\n" * 30, encoding="utf-8"
        )

    monkeypatch.setattr("clipforge.pipeline.series_download.httpx.get", fake_httpx_get)
    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    streams = EpisodeStreams(
        source="vidrift-direct",
        embed_url="https://embed.vidrift.net/embed/tv/111803/3/1",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8="https://cdn.example/en.vtt",
    )

    result = _download_subtitle(streams, tmp_path, "white-lotus.s03e01")

    assert result is not None
    assert "-headers" not in commands[0]


def test_download_video_accepts_combined_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from clipforge.pipeline.series_download import _download_video

    base = "show.s01e01"

    def fake_stream(command: list[str], **kwargs: object) -> str:
        if "bv*/bestvideo" in command:
            (tmp_path / f"{base}.video.mp4").write_bytes(b"combined")
            return "video"
        raise RuntimeError("no audio-only format")

    def fake_run(command: list[str], *, timeout: int = 600) -> None:
        Path(command[-1]).write_bytes(b"mp4")

    monkeypatch.setattr("clipforge.pipeline.series_download.run_command_stream", fake_stream)
    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    monkeypatch.setattr(
        "clipforge.pipeline.series_download.video_info", lambda path: (10.0, 1920, 1080, True)
    )
    streams = EpisodeStreams(
        source="test",
        embed_url="https://embed.example/player",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8=None,
    )

    result = _download_video(streams, tmp_path, base)

    assert result == tmp_path / f"{base}.mp4"
    assert result.exists()


def test_corrupt_cached_episode_is_removed_and_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out_dir = tmp_path / "show" / "S01"
    out_dir.mkdir(parents=True)
    target = out_dir / "show.s01e01.mp4"
    target.write_bytes(b"x" * (100 * 1024 * 1024 + 1))

    def fake_video_info(path: Path) -> tuple[float, int, int, bool]:
        if path == target:
            raise RuntimeError("invalid mp4")
        return (10.0, 1920, 1080, True)

    monkeypatch.setattr("clipforge.pipeline.series_download.video_info", fake_video_info)
    monkeypatch.setattr(
        "clipforge.pipeline.series_download.capture_episode_streams",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("stop before download")),
    )

    with pytest.raises(RuntimeError, match="stop before download"):
        download_series_episode(1, "show", 1, 1, root=tmp_path)
    assert not target.exists()


def test_validate_public_https_url_uses_doh_when_local_dns_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipforge.pipeline.series_download import validate_public_https_url

    def fail_dns(*args: object, **kwargs: object) -> list[object]:
        raise OSError("temporary failure")

    class FakeDohResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"Answer": [{"type": 1, "data": "93.184.216.34"}]}

    monkeypatch.setattr("clipforge.pipeline.series_download.socket.getaddrinfo", fail_dns)
    monkeypatch.setattr(
        "clipforge.pipeline.series_download.httpx.get",
        lambda *args, **kwargs: FakeDohResponse(),
    )
    validate_public_https_url(
        "https://cdn.example/video.m3u8", label="视频流地址", proxy="http://squid:3128"
    )


def test_validate_public_https_url_rejects_when_no_dns_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clipforge.pipeline.series_download import validate_public_https_url

    def fail_dns(*args: object, **kwargs: object) -> list[object]:
        raise OSError("temporary failure")

    def fail_http(*args: object, **kwargs: object) -> object:
        raise OSError("network unreachable")

    monkeypatch.setattr("clipforge.pipeline.series_download.socket.getaddrinfo", fail_dns)
    monkeypatch.setattr("clipforge.pipeline.series_download.httpx.get", fail_http)
    with pytest.raises(ValueError, match="无法解析"):
        validate_public_https_url("https://cdn.example/video.m3u8", label="视频流地址")


def test_invalid_subtitle_url_is_dropped_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipforge.pipeline.series_download import validate_episode_streams

    def fake_dns(host: str, *args: object, **kwargs: object) -> list[tuple[object, ...]]:
        address = "192.168.1.10" if "subtitles" in host else "8.8.8.8"
        return [(None, None, None, None, (address, 443))]

    monkeypatch.setattr("clipforge.pipeline.series_download.socket.getaddrinfo", fake_dns)
    streams = EpisodeStreams(
        source="test",
        embed_url="https://embed.example/player",
        video_m3u8="https://video.example/master.m3u8",
        subtitle_m3u8="https://subtitles.example/sub.vtt",
    )

    validated = validate_episode_streams(streams)

    assert validated.video_m3u8 == streams.video_m3u8
    assert validated.subtitle_m3u8 is None


def test_remote_hls_subtitle_command_uses_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from clipforge.pipeline.series_download import _download_subtitle

    commands: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int = 600) -> None:
        commands.append(command)
        Path(command[-1]).write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n" + "hello\n" * 30, encoding="utf-8"
        )

    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    streams = EpisodeStreams(
        source="vidrift-direct",
        embed_url="https://embed.vidrift.net/embed/tv/111803/3/1",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8="https://cdn.example/hls/subtitles_eng/index.m3u8",
    )

    result = _download_subtitle(streams, tmp_path, "white-lotus.s03e01", proxy="http://squid:3128")

    assert result is not None
    assert "-http_proxy" in commands[0]
    assert "http://squid:3128" in commands[0]


def test_vidrift_direct_uses_browser_tls_impersonation(monkeypatch: pytest.MonkeyPatch) -> None:
    from clipforge.pipeline.series_download import EmbedSource, sniff_vidrift_direct

    html = """<script>var embedMeta = {\"bigbangUrl\":\"https://cdn.example/index.m3u8\",\"bigbangSubtitles\":[{\"lang\":\"en\",\"url\":\"https://cdn.example/en.m3u8\"}]};</script>"""
    calls: list[dict[str, object]] = []

    class FakeResponse:
        text = html

        def raise_for_status(self) -> None:
            return None

    session_kwargs: list[dict[str, object]] = []

    class FakeSession:
        def __init__(self, **kwargs: object) -> None:
            session_kwargs.append(kwargs)

        def __enter__(self) -> "FakeSession":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> FakeResponse:
            calls.append({"url": url, **kwargs})
            return FakeResponse()

    monkeypatch.setattr("clipforge.pipeline.series_download.curl_requests.Session", FakeSession)

    streams = sniff_vidrift_direct(
        EmbedSource(source="vidrift", url="https://embed.example/tv/1/1/1"), proxy="http://proxy"
    )

    assert streams.video_m3u8 == "https://cdn.example/index.m3u8"
    assert session_kwargs[0]["impersonate"] == "chrome131"
    assert session_kwargs[0]["trust_env"] is False
    assert calls[0]["proxy"] == "http://proxy"
    assert calls[0]["allow_redirects"] is True


def test_movie_embed_uses_movie_endpoint_and_output_name() -> None:
    from clipforge.pipeline.series_download import embed_sources, media_base_name, media_output_dir

    assert embed_sources(1400940, 0, 1, media_type="movie")[0].url.startswith(
        "https://embed.vidrift.net/embed/movie/1400940"
    )
    assert media_base_name("clayface", 0, 1, "movie") == "clayface.movie"
    assert media_output_dir(Path("data/series"), "clayface", 0, "movie") == Path(
        "data/series/clayface/movie"
    )


def test_subtitle_timeout_at_deadline_pauses_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time

    from clipforge.pipeline.common import CommandTimeoutError
    from clipforge.pipeline.series_download import DownloadWindowPaused, _download_subtitle

    def fake_run(command: list[str], *, timeout: float = 600) -> None:
        raise CommandTimeoutError(f"command timed out after {timeout}s: ffmpeg")

    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    streams = EpisodeStreams(
        source="test",
        embed_url="https://embed.example/player",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8="https://cdn.example/subs.m3u8",
    )

    with pytest.raises(DownloadWindowPaused):
        _download_subtitle(
            streams,
            tmp_path,
            "show.s01e01",
            deadline_ts=time.time() + 1,
        )


def test_cached_episode_resumes_missing_subtitle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    out_dir = tmp_path / "show" / "S01"
    out_dir.mkdir(parents=True)
    target = out_dir / "show.s01e01.mp4"
    with target.open("wb") as handle:
        handle.truncate(101 * 1024 * 1024)
    subtitle = out_dir / "show.s01e01.en.srt"
    metadata = {
        "source": "test",
        "embed_url": "https://embed.example/player",
        "video_m3u8": "https://cdn.example/master.m3u8",
        "subtitle_m3u8": "https://cdn.example/subs.m3u8",
    }
    (out_dir / "show.s01e01.source.json").write_text(json.dumps(metadata), encoding="utf-8")

    monkeypatch.setattr(
        "clipforge.pipeline.series_download.video_info",
        lambda path: (60.0, 1920, 1080, True),
    )
    monkeypatch.setattr(
        "clipforge.pipeline.series_download.validate_episode_streams",
        lambda streams, *, proxy="": streams,
    )

    def fake_subtitle(*args: object, **kwargs: object) -> Path:
        subtitle.write_text("subtitle", encoding="utf-8")
        return subtitle

    monkeypatch.setattr("clipforge.pipeline.series_download._download_subtitle", fake_subtitle)

    result = download_series_episode(1, "show", 1, 1, root=tmp_path)

    assert result.source == "cached"
    assert result.subtitle_path == str(subtitle)


def test_subtitle_upstream_error_text_is_not_window_pause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time

    from clipforge.pipeline.series_download import _download_subtitle

    def fake_run(command: list[str], *, timeout: float = 600) -> None:
        raise RuntimeError("command failed (1): ffmpeg\nupstream connection timed out")

    monkeypatch.setattr("clipforge.pipeline.series_download.run_command", fake_run)
    streams = EpisodeStreams(
        source="test",
        embed_url="https://embed.example/player",
        video_m3u8="https://cdn.example/master.m3u8",
        subtitle_m3u8="https://cdn.example/subs.m3u8",
    )

    result = _download_subtitle(
        streams,
        tmp_path,
        "show.s01e01",
        deadline_ts=time.time() + 1,
    )

    assert result is None
