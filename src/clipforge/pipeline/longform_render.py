import json
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFilter

from clipforge.config import Settings, get_settings
from clipforge.db import find_series_download_by_file, require_job
from clipforge.episodes import chinese_episode_label, strip_episode_suffix
from clipforge.movie_parts import movie_part_label, parse_movie_part_source
from clipforge.pipeline.analyze import parse_srt_entries
from clipforge.pipeline.common import (
    ass_time,
    ffmpeg_escape_path,
    load_font,
    media_duration,
    run_command,
)
from clipforge.pipeline.longform import (
    LongformPlan,
    LongformSegment,
    load_longform_plan,
    original_cue_indexes,
)
from clipforge.tmdb import ensure_series_poster

OUTPUT_WIDTH = 1920
OUTPUT_HEIGHT = 1080


def _ass_escape(text: str) -> str:
    escaped = text.replace("\\", "\\\\")
    escaped = escaped.replace("\r\n", r"\N").replace("\n", r"\N").replace("\r", r"\N")
    return escaped.replace("{", r"\{").replace("}", r"\}")


def _chunks(text: str, size: int = 20) -> list[str]:
    clean = " ".join(text.split())
    if len(clean) <= size:
        return [clean] if clean else []
    return [clean[index : index + size] for index in range(0, len(clean), size)]


def _ass_header() -> str:
    return """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans CJK SC,46,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,0,2,80,80,48,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _append_timed_text_events(
    events: list[str], text: str, start: float, duration: float, *, chunk_size: int
) -> None:
    chunks = _chunks(text, chunk_size)
    if not chunks or duration <= 0:
        return
    total_chars = sum(len(chunk) for chunk in chunks)
    cursor = start
    for chunk in chunks:
        chunk_duration = duration * len(chunk) / max(1, total_chars)
        events.append(
            "Dialogue: 0,"
            f"{ass_time(cursor)},{ass_time(cursor + chunk_duration)},"
            f"Default,,0,0,0,,{_ass_escape(chunk)}"
        )
        cursor += chunk_duration


def write_segment_subtitles(
    entries: list[tuple[float, float, str]],
    translations: dict[int, str],
    segment: LongformSegment,
    target: Path,
) -> None:
    events: list[str] = []
    if segment.mode == "narration":
        _append_timed_text_events(
            events,
            segment.narration,
            0.0,
            float(segment.audio_duration or segment.duration),
            chunk_size=20,
        )
    else:
        for index, (start, end, original_text) in enumerate(entries):
            if end <= segment.start or start >= segment.end:
                continue
            local_start = max(start, segment.start) - segment.start
            local_end = min(end, segment.end) - segment.start
            if local_end - local_start < 0.2:
                continue
            text = translations.get(index, original_text)
            _append_timed_text_events(
                events,
                text,
                local_start,
                local_end - local_start,
                chunk_size=22,
            )
    target.write_text(_ass_header() + "\n".join(events) + "\n", encoding="utf-8")


def _base_video_filter(
    subtitle_path: Path, *, censor: bool = False, pad_duration: float = 0.0
) -> str:
    base = (
        f"scale={OUTPUT_WIDTH}:{OUTPUT_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={OUTPUT_WIDTH}:{OUTPUT_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    if censor:
        base += ",scale=160:90,scale=1920:1080:flags=neighbor"
    base += ",fps=30"
    if pad_duration > 0:
        base += f",tpad=stop_mode=clone:stop_duration={pad_duration:.3f}"
    return base + ",format=yuv420p," + f"subtitles=filename='{ffmpeg_escape_path(subtitle_path)}'"


def _run_segment_ffmpeg(
    raw_video: Path,
    segment: LongformSegment,
    subtitle_path: Path,
    target: Path,
    *,
    filter_complex: str,
    audio_input: Path | None = None,
    duration: float,
) -> None:
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{segment.start:.3f}",
        "-t",
        f"{segment.duration:.3f}",
        "-i",
        str(raw_video),
    ]
    if audio_input is not None:
        command.extend(["-i", str(audio_input)])
    command.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            "1:a" if audio_input is not None else "0:a",
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            str(target),
        ]
    )
    run_command(command, timeout=3600)


def render_original_segment(
    raw_video: Path,
    segment: LongformSegment,
    subtitle_path: Path,
    target: Path,
) -> None:
    video_filter = _base_video_filter(subtitle_path, censor=segment.censor)
    filter_complex = f"[0:v]{video_filter}[vout]"
    _run_segment_ffmpeg(
        raw_video,
        segment,
        subtitle_path,
        target,
        filter_complex=filter_complex,
        duration=segment.duration,
    )


def render_narration_segment(
    raw_video: Path,
    segment: LongformSegment,
    subtitle_path: Path,
    target: Path,
) -> None:
    if not segment.audio_path or not segment.audio_duration:
        raise ValueError(f"{segment.id} 缺少解说音频")
    audio_input = target.parent.parent / segment.audio_path
    if not audio_input.exists():
        raise FileNotFoundError(f"解说音频不存在:{audio_input}")
    visual_duration = float(segment.audio_duration)
    source_duration = segment.duration
    chunk_count = max(1, min(4, int(source_duration // 35) + 1))
    chunk_duration = max(1.2, visual_duration / chunk_count)
    while chunk_count > 1 and chunk_duration * chunk_count > source_duration:
        chunk_count -= 1
        chunk_duration = max(1.2, visual_duration / chunk_count)
    filters: list[str] = []
    labels: list[str] = []
    if chunk_count > 1:
        split_labels = "".join(f"[split{index}]" for index in range(chunk_count))
        filters.append(f"[0:v]split={chunk_count}{split_labels}")
    usable_span = max(0.0, source_duration - chunk_duration)
    for index in range(chunk_count):
        relative_start = 0.0 if chunk_count == 1 else usable_span * index / (chunk_count - 1)
        input_label = "0:v" if chunk_count == 1 else f"split{index}"
        label = f"trim{index}"
        filters.append(
            f"[{input_label}]trim=start={relative_start:.3f}:"
            f"end={relative_start + chunk_duration:.3f},setpts=PTS-STARTPTS[{label}]"
        )
        labels.append(f"[{label}]")
    filters.append("".join(labels) + f"concat=n={chunk_count}:v=1:a=0[cat]")
    pad_duration = max(0.0, visual_duration - source_duration)
    filters.append(
        f"[cat]{_base_video_filter(subtitle_path, censor=segment.censor, pad_duration=pad_duration)}[vout]"
    )
    _run_segment_ffmpeg(
        raw_video,
        segment,
        subtitle_path,
        target,
        filter_complex=";".join(filters),
        audio_input=audio_input,
        duration=visual_duration,
    )


def _find_bgm() -> Path | None:
    bgm_dir = get_settings().assets_dir / "bgm"
    for suffix in ("*.mp3", "*.wav", "*.m4a", "*.aac"):
        matches = sorted(bgm_dir.glob(suffix))
        if matches:
            return matches[0]
    return None


def _concat_segments(segment_paths: list[Path], output_path: Path) -> None:
    bgm = _find_bgm()
    command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for path in segment_paths:
        command.extend(["-i", str(path)])
    bgm_index: int | None = None
    if bgm is not None:
        bgm_index = len(segment_paths)
        command.extend(["-stream_loop", "-1", "-i", str(bgm)])
    concat_inputs = "".join(f"[{index}:v][{index}:a]" for index in range(len(segment_paths)))
    filters = [
        f"{concat_inputs}concat=n={len(segment_paths)}:v=1:a=1[catv][cata]",
        "[cata]aresample=44100,loudnorm=I=-14:TP=-1.5:LRA=11,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100[voice]",
    ]
    if bgm_index is None:
        filters.append("[voice]anull[aout]")
    else:
        filters.append(
            f"[{bgm_index}:a]aresample=44100,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100,"
            "volume=-26dB[bgma]"
        )
        filters.append(
            "[voice][bgma]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.9[aout]"
        )
    command.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[catv]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-r",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    run_command(command, timeout=4 * 3600)


def _cover_text_lines(text: str, width: int = 13, limit: int = 2) -> list[str]:
    return [text[index : index + width] for index in range(0, len(text), width)][:limit]


def _cover_source_segment(plan: LongformPlan) -> LongformSegment:
    originals = [segment for segment in plan.segments if segment.mode == "original"]
    return next((segment for segment in originals if not segment.censor), originals[0])


def _pixelate_cover_image(image: Image.Image) -> Image.Image:
    small = image.resize((160, 90), Image.Resampling.BILINEAR)
    return small.resize(image.size, Image.Resampling.NEAREST)


def _fit_fill(image: Image.Image, width: int, height: int) -> Image.Image:
    scale = max(width / image.width, height / image.height)
    resized = image.resize((round(image.width * scale), round(image.height * scale)))
    left = max(0, (resized.width - width) // 2)
    top = max(0, (resized.height - height) // 2)
    return resized.crop((left, top, left + width, top + height))


def _fit_inside(image: Image.Image, width: int, height: int) -> Image.Image:
    scale = min(width / image.width, height / image.height)
    return image.resize((round(image.width * scale), round(image.height * scale)))


def _make_poster_cover(
    poster_path: Path,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str,
) -> bool:
    try:
        with Image.open(poster_path) as poster_image:
            poster = poster_image.convert("RGB")
    except OSError:
        return False
    background = _fit_fill(poster, OUTPUT_WIDTH, OUTPUT_HEIGHT).filter(ImageFilter.GaussianBlur(22))
    canvas = background.convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 172))
    canvas = Image.alpha_composite(canvas, overlay)

    draw = ImageDraw.Draw(canvas)
    label_font = load_font(34)
    episode_font = load_font(104)
    title_font = load_font(76)
    series_font = load_font(42)

    card = _fit_inside(poster, 500, 750)
    card_x = OUTPUT_WIDTH - card.width - 104
    card_y = 132
    draw.rounded_rectangle(
        (card_x - 14, card_y - 14, card_x + card.width + 14, card_y + card.height + 14),
        radius=18,
        fill=(0, 0, 0, 145),
        outline=(255, 255, 255, 80),
        width=2,
    )
    canvas.paste(card, (card_x, card_y))

    draw.rectangle((82, 94, 94, 1000), fill=(255, 210, 63, 255))
    badge = "连续剧精剪"
    draw.rounded_rectangle((112, 96, 112 + len(badge) * 36 + 34, 158), radius=8, fill="#d64b35")
    draw.text((130, 108), badge, fill="#ffffff", font=label_font)
    draw.text(
        (112, 190),
        episode_label or "第一季第一集",
        fill="#ffd94a",
        font=episode_font,
        stroke_width=5,
        stroke_fill="#000000",
    )
    y = 370
    for line in _cover_text_lines(plan.cover_title, width=12):
        draw.text(
            (114, y), line, fill="#ffffff", font=title_font, stroke_width=4, stroke_fill="#000000"
        )
        y += 92
    draw.text(
        (114, 986),
        strip_episode_suffix(plan.series_title),
        fill="#ffd94a",
        font=series_font,
        stroke_width=2,
        stroke_fill="#000000",
    )
    canvas.convert("RGB").save(target, quality=93)
    return True


def _extract_cover_frame(raw_video: Path, plan: LongformPlan, work_dir: Path) -> Image.Image:
    cover_segment = _cover_source_segment(plan)
    at = cover_segment.start + cover_segment.duration / 2
    frame_path = work_dir / "longform_cover_source.jpg"
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{at:.3f}",
            "-i",
            str(raw_video),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(frame_path),
        ]
    )
    with Image.open(frame_path) as source_image:
        source = source_image.convert("RGB")
    frame_path.unlink(missing_ok=True)
    if cover_segment.censor:
        return _pixelate_cover_image(source)
    return source


def _make_frame_cover(
    raw_video: Path,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str,
) -> None:
    source = _extract_cover_frame(raw_video, plan, target.parent)
    canvas = _fit_fill(source, OUTPUT_WIDTH, OUTPUT_HEIGHT).convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    overlay_draw = ImageDraw.Draw(overlay)
    overlay_draw.rectangle((0, 710, OUTPUT_WIDTH, OUTPUT_HEIGHT), fill=(0, 0, 0, 165))
    overlay_draw.rectangle((72, 760, 82, 1010), fill=(255, 210, 63, 255))
    canvas = Image.alpha_composite(canvas, overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    label_font = load_font(34)
    title_font = load_font(70)
    series_font = load_font(40)
    label = episode_label or "连续剧精剪"
    draw.rounded_rectangle((104, 748, 104 + len(label) * 36 + 34, 810), radius=8, fill="#d64b35")
    draw.text((122, 760), label, fill="#ffffff", font=label_font)
    y = 836
    for line in _cover_text_lines(plan.cover_title):
        draw.text(
            (106, y), line, fill="#ffffff", font=title_font, stroke_width=4, stroke_fill="#000000"
        )
        y += 82
    draw.text(
        (108, 1018), strip_episode_suffix(plan.series_title), fill="#ffd94a", font=series_font
    )
    canvas.save(target, quality=93)


def _draw_vertical_cover_text(
    canvas: Image.Image,
    plan: LongformPlan,
    *,
    episode_label: str,
    width: int,
    height: int,
    card_x: int,
    card_y: int,
    card_width: int,
    card_height: int,
    show_series_title: bool,
) -> None:
    draw = ImageDraw.Draw(canvas)
    label_font = load_font(30)
    episode_font = load_font(max(70, round(height * 0.043)))
    title_font = load_font(max(44, round(height * 0.027)))
    series_font = load_font(34)
    left = 78
    draw.rectangle((48, 48, 58, height - 54), fill=(255, 210, 63, 255))
    badge = "连续剧精剪"
    draw.rounded_rectangle((left, 52, left + len(badge) * 32 + 28, 108), radius=8, fill="#d64b35")
    draw.text((left + 14, 63), badge, fill="#ffffff", font=label_font)

    title_lines = _cover_text_lines(plan.cover_title, width=9)
    title_line_height = title_font.size + 10
    panel_x = card_x + 22
    panel_y = max(card_y + round(card_height * 0.07), round(height * 0.125) + 18)
    panel_width = card_width - 44
    panel_height = 30 + episode_font.size + 18 + len(title_lines) * title_line_height + 24
    draw.rounded_rectangle(
        (panel_x, panel_y, panel_x + panel_width, panel_y + panel_height),
        radius=16,
        fill=(4, 6, 10, 232),
        outline=(255, 210, 63, 170),
        width=2,
    )
    text_x = panel_x + 24
    text_y = panel_y + 22
    draw.text(
        (text_x, text_y),
        episode_label or "第一季第一集",
        fill="#ffd94a",
        font=episode_font,
        stroke_width=4,
        stroke_fill="#000000",
    )
    y = text_y + episode_font.size + 18
    for line in title_lines:
        draw.text(
            (text_x, y),
            line,
            fill="#ffffff",
            font=title_font,
            stroke_width=4,
            stroke_fill="#000000",
        )
        y += title_line_height
    if show_series_title:
        draw.text(
            (left, height - 82),
            strip_episode_suffix(plan.series_title),
            fill="#ffd94a",
            font=series_font,
            stroke_width=2,
            stroke_fill="#000000",
        )


def _finish_vertical_cover(
    source: Image.Image,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str,
    width: int,
    height: int,
    show_series_title: bool,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    background = _fit_fill(source, width, height).filter(ImageFilter.GaussianBlur(24))
    canvas = background.convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 118))
    canvas = Image.alpha_composite(canvas, overlay)

    card = _fit_inside(source, width - 132, round(height * 0.66))
    card_x = (width - card.width) // 2
    card_y = round(height * 0.075)
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (card_x - 12, card_y - 12, card_x + card.width + 12, card_y + card.height + 12),
        radius=16,
        fill=(0, 0, 0, 150),
        outline=(255, 255, 255, 86),
        width=2,
    )
    canvas.paste(card, (card_x, card_y))
    _draw_vertical_cover_text(
        canvas,
        plan,
        episode_label=episode_label,
        width=width,
        height=height,
        card_x=card_x,
        card_y=card_y,
        card_width=card.width,
        card_height=card.height,
        show_series_title=show_series_title,
    )
    canvas.convert("RGB").save(target, quality=93)


def _make_vertical_poster_cover(
    poster_path: Path,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str,
    width: int,
    height: int,
) -> bool:
    try:
        with Image.open(poster_path) as poster_image:
            poster = poster_image.convert("RGB")
    except OSError:
        return False
    _finish_vertical_cover(
        poster,
        plan,
        target,
        episode_label=episode_label,
        width=width,
        height=height,
        show_series_title=False,
    )
    return True


def make_longform_platform_covers(
    raw_video: Path,
    plan: LongformPlan,
    output_dir: Path,
    *,
    episode_label: str = "",
    poster_path: Path | None = None,
) -> dict[str, Path]:
    variants = {
        "portrait_9x16": ("cover_9x16.jpg", 1080, 1920),
        "xiaohongshu_3x4": ("cover_3x4.jpg", 1080, 1440),
    }
    results: dict[str, Path] = {}
    frame: Image.Image | None = None
    for key, (filename, width, height) in variants.items():
        target = output_dir / filename
        if poster_path is not None and _make_vertical_poster_cover(
            poster_path,
            plan,
            target,
            episode_label=episode_label,
            width=width,
            height=height,
        ):
            results[key] = target
            continue
        if frame is None:
            frame = _extract_cover_frame(raw_video, plan, output_dir)
        _finish_vertical_cover(
            frame,
            plan,
            target,
            episode_label=episode_label,
            width=width,
            height=height,
            show_series_title=True,
        )
        results[key] = target
    return results


def make_longform_cover(
    raw_video: Path,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str = "",
    poster_path: Path | None = None,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if poster_path is not None and _make_poster_cover(
        poster_path, plan, target, episode_label=episode_label
    ):
        return
    _make_frame_cover(raw_video, plan, target, episode_label=episode_label)


def _series_cover_context(job_id: str, settings: Settings) -> tuple[Path | None, str]:
    try:
        job = require_job(job_id)
    except KeyError:
        return None, "连续剧精剪"
    item = find_series_download_by_file(str(job.get("source_value") or ""))
    if item is None:
        return None, "连续剧精剪"
    media_type = str(item.get("media_type") or "tv")
    movie_part = parse_movie_part_source(str(job.get("source_value") or ""))
    if media_type == "movie" and movie_part is not None:
        episode_label = f"电影解说·{movie_part_label(movie_part[1])}"
    elif media_type == "movie":
        episode_label = "电影解说"
    else:
        episode_label = chinese_episode_label(int(item["season"]), int(item["episode"]))
    try:
        poster = ensure_series_poster(
            int(item["tmdb_id"]),
            settings.tmdb_api_token,
            settings.data_dir / "series-posters",
            proxy=settings.tmdb_proxy,
            media_type=media_type,
        )
    except (httpx.HTTPError, RuntimeError, OSError):
        poster = None
    return poster, episode_label


def load_translations(job_dir: Path) -> dict[int, str]:
    path = job_dir / "longform_translations.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    translations: dict[int, str] = {}
    if isinstance(payload, dict):
        for key, value in payload.items():
            try:
                translations[int(str(key))] = str(value)
            except (TypeError, ValueError):
                continue
    return translations


def expected_segment_duration(segment: LongformSegment) -> float:
    if segment.mode == "original":
        return segment.duration
    return float(segment.audio_duration or segment.duration)


def cached_segment_video_valid(segment_path: Path, expected: float) -> bool:
    try:
        return abs(media_duration(segment_path) - expected) <= 1.5
    except RuntimeError:
        return False


def render_longform_job(job_id: str) -> dict[str, str]:
    settings = get_settings()
    job_dir = settings.jobs_dir / job_id
    raw_video = job_dir / "raw.mp4"
    if not raw_video.exists():
        raise FileNotFoundError("缺少剧集原片 raw.mp4")
    plan = load_longform_plan(job_dir / "longform_plan.json")
    subtitle_path = job_dir / "raw.en.srt"
    entries = (
        parse_srt_entries(subtitle_path.read_text(encoding="utf-8", errors="replace"))
        if subtitle_path.exists()
        else []
    )
    translations = load_translations(job_dir)
    if entries and settings.llm_provider != "mock":
        missing_indexes = [
            index for index in original_cue_indexes(entries, plan) if index not in translations
        ]
        if missing_indexes:
            raise RuntimeError(
                "原声字幕中文翻译缺失 " f"{len(missing_indexes)} 条,已停止渲染避免成片出现英文字幕"
            )
    segments_dir = job_dir / "longform_segments"
    output_dir = job_dir / "output"
    segments_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    segment_paths: list[Path] = []
    for segment in plan.segments:
        segment_path = segments_dir / f"{segment.id}.mp4"
        ass_path = segments_dir / f"{segment.id}.ass"
        expected = expected_segment_duration(segment)
        previous_ass = ass_path.read_text(encoding="utf-8") if ass_path.exists() else None
        write_segment_subtitles(entries, translations, segment, ass_path)
        subtitles_changed = ass_path.read_text(encoding="utf-8") != previous_ass
        needs_render = not segment_path.exists() or subtitles_changed
        if not needs_render and not cached_segment_video_valid(segment_path, expected):
            needs_render = True
        if needs_render:
            if segment.mode == "original":
                render_original_segment(raw_video, segment, ass_path, segment_path)
            else:
                render_narration_segment(raw_video, segment, ass_path, segment_path)
        segment_paths.append(segment_path)
    video_path = output_dir / "video_16x9.mp4"
    _concat_segments(segment_paths, video_path)
    duration = media_duration(video_path)
    expected_total = sum(expected_segment_duration(segment) for segment in plan.segments)
    if abs(duration - expected_total) > max(4.0, expected_total * 0.08):
        video_path.unlink(missing_ok=True)
        raise RuntimeError(f"长解说成片时长异常:实际 {duration:.1f}s,预期 {expected_total:.1f}s")
    cover_path = output_dir / "cover_16x9.jpg"
    poster_path, episode_label = _series_cover_context(job_id, settings)
    make_longform_cover(
        raw_video,
        plan,
        cover_path,
        episode_label=episode_label,
        poster_path=poster_path,
    )
    platform_covers = make_longform_platform_covers(
        raw_video,
        plan,
        output_dir,
        episode_label=episode_label,
        poster_path=poster_path,
    )
    (output_dir / "longform_render_meta.json").write_text(
        json.dumps(
            {
                "video": "output/video_16x9.mp4",
                "cover": "output/cover_16x9.jpg",
                "platform_covers": {
                    key: f"output/{path.name}" for key, path in platform_covers.items()
                },
                "duration": round(duration, 3),
                "segments": len(plan.segments),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    result = {"video": str(video_path), "cover": str(cover_path)}
    for key, path in platform_covers.items():
        result[f"platform_cover_{key}"] = str(path)
    return result
