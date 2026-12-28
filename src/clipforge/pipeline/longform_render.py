import json
from pathlib import Path

from PIL import Image, ImageDraw

from clipforge.config import get_settings
from clipforge.pipeline.analyze import parse_srt_entries
from clipforge.pipeline.common import (
    ass_time,
    ffmpeg_escape_path,
    load_font,
    media_duration,
    run_command,
)
from clipforge.pipeline.longform import LongformPlan, LongformSegment, load_longform_plan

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


def _base_video_filter(subtitle_path: Path, *, censor: bool = False) -> str:
    base = (
        f"scale={OUTPUT_WIDTH}:{OUTPUT_HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={OUTPUT_WIDTH}:{OUTPUT_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    if censor:
        base += ",scale=160:90,scale=1920:1080:flags=neighbor"
    return (
        base
        + ",fps=30,format=yuv420p,"
        + f"subtitles=filename='{ffmpeg_escape_path(subtitle_path)}'"
    )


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
    video_label = "cat"
    if visual_duration > source_duration:
        filters.append(
            f"[cat]tpad=stop_mode=clone:stop_duration={visual_duration - source_duration:.3f}[padded]"
        )
        video_label = "padded"
    filters.append(
        f"[{video_label}]{_base_video_filter(subtitle_path, censor=segment.censor)}[vout]"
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


def _concat_segments(segment_paths: list[Path], output_path: Path) -> None:
    command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for path in segment_paths:
        command.extend(["-i", str(path)])
    concat_inputs = "".join(f"[{index}:v][{index}:a]" for index in range(len(segment_paths)))
    filters = [
        f"{concat_inputs}concat=n={len(segment_paths)}:v=1:a=1[catv][cata]",
        "[cata]aresample=44100,loudnorm=I=-14:TP=-1.5:LRA=11,"
        "aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100[aout]",
    ]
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


def make_longform_cover(
    raw_video: Path,
    plan: LongformPlan,
    target: Path,
    *,
    episode_label: str = "",
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    cover_segment = _cover_source_segment(plan)
    at = cover_segment.start + cover_segment.duration / 2
    frame_path = target.parent / "longform_cover_source.jpg"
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
    if cover_segment.censor:
        source = _pixelate_cover_image(source)
    scale = max(OUTPUT_WIDTH / source.width, OUTPUT_HEIGHT / source.height)
    resized = source.resize((round(source.width * scale), round(source.height * scale)))
    left = max(0, (resized.width - OUTPUT_WIDTH) // 2)
    top = max(0, (resized.height - OUTPUT_HEIGHT) // 2)
    canvas = resized.crop((left, top, left + OUTPUT_WIDTH, top + OUTPUT_HEIGHT)).convert("RGBA")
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
    draw.text((108, 1018), plan.series_title, fill="#ffd94a", font=series_font)
    canvas.save(target, quality=93)
    frame_path.unlink(missing_ok=True)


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
    segments_dir = job_dir / "longform_segments"
    output_dir = job_dir / "output"
    segments_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    segment_paths: list[Path] = []
    for segment in plan.segments:
        segment_path = segments_dir / f"{segment.id}.mp4"
        ass_path = segments_dir / f"{segment.id}.ass"
        expected = expected_segment_duration(segment)
        if not segment_path.exists() or abs(media_duration(segment_path) - expected) > 1.5:
            write_segment_subtitles(entries, translations, segment, ass_path)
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
        raise RuntimeError(f"长解说成片时长异常:实际 {duration:.1f}s,预期 {expected_total:.1f}s")
    cover_path = output_dir / "cover_16x9.jpg"
    make_longform_cover(
        raw_video, plan, cover_path, episode_label=plan.episode_title or "连续剧精剪"
    )
    (output_dir / "longform_render_meta.json").write_text(
        json.dumps(
            {
                "video": "output/video_16x9.mp4",
                "cover": "output/cover_16x9.jpg",
                "duration": round(duration, 3),
                "segments": len(plan.segments),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"video": str(video_path), "cover": str(cover_path)}
