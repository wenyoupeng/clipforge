import yt_dlp

from clipforge.pipeline.ingest import YTDLP_FORMAT_SELECTOR


def test_ytdlp_selector_supports_split_audio_video_tracks() -> None:
    formats = [
        {
            "format_id": "video",
            "url": "https://example.com/video",
            "vcodec": "h264",
            "acodec": "none",
            "height": 1080,
            "ext": "mp4",
        },
        {
            "format_id": "audio",
            "url": "https://example.com/audio",
            "vcodec": "none",
            "acodec": "aac",
            "ext": "m4a",
        },
    ]
    ydl = yt_dlp.YoutubeDL()
    selector = ydl.build_format_selector(YTDLP_FORMAT_SELECTOR)

    selected = ydl._select_formats(formats, selector)

    assert selected[0]["format_id"] == "video+audio"
    assert [item["format_id"] for item in selected[0]["requested_formats"]] == [
        "video",
        "audio",
    ]
