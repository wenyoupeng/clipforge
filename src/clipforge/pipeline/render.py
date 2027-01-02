import json
from pathlib import Path

from PIL import Image, ImageDraw

from clipforge.config import get_settings
from clipforge.content_directions import content_direction_cover_label
from clipforge.db import require_job
from clipforge.pipeline.common import (
    ass_time,
    ffmpeg_escape_path,
    load_font,
    media_duration,
    run_command,
)
from clipforge.schemas import Line, Shot, Storyboard, load_shots, load_storyboard

GAP_SECONDS = 0.08
OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920


def _line_visual_duration(line: Line, shot_map: dict[str, Shot]) -> float:
    return sum(shot_map[shot_id].duration for shot_id in line.shot_ids if shot_id in shot_map)


def _render_line_segment(
    raw_video: Path,
    line: Line,
    shot_map: dict[str, Shot],
    target: Path,
    pad_end: bool = True,
) -> None:
    shot_ids = list(line.shot_ids)
    if not shot_ids:
        raise ValueError(f"{line.id} 没有绑定镜头")
    audio_duration = float(line.audio_duration or 0)
    if audio_duration <= 0:
        raise ValueError(f"{line.id} 缺少音频时长")
    visual_duration = _line_visual_duration(line, shot_map)
    if visual_duration <= 0:
        raise ValueError(f"{line.id} 没有有效画面时长")
    speed_ratio = visual_duration / audio_duration

    trim_labels: list[str] = []
    filters: list[str] = []
    if len(shot_ids) > 1:
        split_labels = "".join(f"[split{index}]" for index in range(len(shot_ids)))
        filters.append(f"[0:v]split={len(shot_ids)}{split_labels}")
    for index, shot_id in enumerate(shot_ids):
        shot = shot_map[shot_id]
        input_label = "0:v" if len(shot_ids) == 1 else f"split{index}"
        label = f"trim{index}"
        filters.append(
            f"[{input_label}]trim=start={shot.start:.3f}:end={shot.end:.3f},"
            f"setpts=PTS-STARTPTS[{label}]"
        )
        trim_labels.append(f"[{label}]")

    concat_inputs = "".join(trim_labels)
    filters.append(f"{concat_inputs}concat=n={len(shot_ids)}:v=1:a=0[cat]")
    pad_filter = f",tpad=stop_mode=clone:stop_duration={GAP_SECONDS:.2f}" if pad_end else ""
    filters.append(
        f"[cat]setpts=PTS/{speed_ratio:.6f},scale=1080:-2:flags=lanczos,fps=30,"
        f"format=yuv420p{pad_filter}[vout]"
    )

    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(raw_video),
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        timeout=600,
    )


def make_hook_overlay(storyboard: Storyboard, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGBA", (OUTPUT_WIDTH, OUTPUT_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    title_font = load_font(74)
    draw.text((8, 116), "●", fill=(255, 210, 63, 255), font=load_font(48))
    draw.text(
        (60, 118),
        storyboard.hook_title_line1,
        fill=(255, 255, 255, 255),
        font=title_font,
        stroke_width=4,
        stroke_fill=(0, 0, 0, 220),
    )
    draw.text(
        (60, 226),
        storyboard.hook_title_line2,
        fill=(255, 218, 74, 255),
        font=title_font,
        stroke_width=4,
        stroke_fill=(0, 0, 0, 220),
    )
    image.save(target)


def _ass_escape(text: str) -> str:
    escaped = text.replace("\\", "\\\\")
    escaped = escaped.replace("\r\n", r"\N").replace("\n", r"\N").replace("\r", r"\N")
    return escaped.replace("{", r"\{").replace("}", r"\}")


def _highlight_text(text: str, keywords: list[str]) -> str:
    rendered = _ass_escape(text)
    for keyword in keywords:
        escaped = _ass_escape(keyword)
        rendered = rendered.replace(
            escaped,
            r"{\1c&H0000FFFF&}" + escaped + r"{\1c&H00FFFFFF&}",
            1,
        )
    return rendered


def _chunks(text: str, size: int = 12, protected: list[str] | None = None) -> list[str]:
    if len(text) <= size:
        return [text]
    keyword_spans: list[tuple[int, int]] = []
    for keyword in protected or []:
        start = text.find(keyword)
        while start >= 0:
            keyword_spans.append((start, start + len(keyword)))
            start = text.find(keyword, start + 1)

    chunks: list[str] = []
    cursor = 0
    while cursor < len(text):
        end = min(len(text), cursor + size)
        for keyword_start, keyword_end in keyword_spans:
            if keyword_start < end < keyword_end and keyword_start > cursor:
                end = keyword_start
        if end <= cursor:
            end = min(len(text), cursor + size)
        chunks.append(text[cursor:end])
        cursor = end
    return chunks


def write_subtitles(storyboard: Storyboard, target: Path) -> None:
    format_fields = [
        "Name",
        "Fontname",
        "Fontsize",
        "PrimaryColour",
        "SecondaryColour",
        "OutlineColour",
        "BackColour",
        "Bold",
        "Italic",
        "Underline",
        "StrikeOut",
        "ScaleX",
        "ScaleY",
        "Spacing",
        "Angle",
        "BorderStyle",
        "Outline",
        "Shadow",
        "Alignment",
        "MarginL",
        "MarginR",
        "MarginV",
        "Encoding",
    ]
    style_values = [
        "Default",
        "Noto Sans CJK SC",
        "54",
        "&H00FFFFFF",
        "&H00FFFFFF",
        "&H00000000",
        "&H00000000",
        "-1",
        "0",
        "0",
        "0",
        "100",
        "100",
        "0",
        "0",
        "1",
        "4",
        "0",
        "2",
        "80",
        "180",
        "500",
        "1",
    ]
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        f"Format: {', '.join(format_fields)}\n"
        f"Style: {','.join(style_values)}\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    cursor = 0.0
    for line in storyboard.lines:
        duration = float(line.audio_duration or 0)
        if duration <= 0:
            continue
        chunks = _chunks(line.text, protected=line.highlight_keywords)
        total_chars = sum(len(chunk) for chunk in chunks)
        chunk_cursor = cursor
        for chunk in chunks:
            chunk_duration = duration * len(chunk) / max(1, total_chars)
            text = _highlight_text(chunk, line.highlight_keywords)
            events.append(
                "Dialogue: 0,"
                f"{ass_time(chunk_cursor)},{ass_time(chunk_cursor + chunk_duration)},"
                f"Default,,0,0,0,,{text}"
            )
            chunk_cursor += chunk_duration
        cursor += duration + GAP_SECONDS
    target.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


def _find_bgm() -> Path | None:
    bgm_dir = get_settings().assets_dir / "bgm"
    for suffix in ("*.mp3", "*.wav", "*.m4a", "*.aac"):
        matches = sorted(bgm_dir.glob(suffix))
        if matches:
            return matches[0]
    return None


def _concat_final(
    line_videos: list[Path],
    line_audios: list[Path],
    hook_overlay: Path,
    subtitle_path: Path,
    output_path: Path,
) -> None:
    bgm = _find_bgm()
    command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for path in line_videos:
        command.extend(["-i", str(path)])
    for path in line_audios:
        command.extend(["-i", str(path)])
    hook_index = len(line_videos) + len(line_audios)
    command.extend(["-loop", "1", "-i", str(hook_overlay)])
    bgm_index: int | None = None
    if bgm is not None:
        bgm_index = hook_index + 1
        command.extend(["-stream_loop", "-1", "-i", str(bgm)])

    count = len(line_videos)
    total_duration = sum(media_duration(path) for path in line_videos)
    video_inputs = "".join(f"[{index}:v]" for index in range(count))
    filters = [
        f"{video_inputs}concat=n={count}:v=1:a=0[mainv]",
        f"color=c=0x101318:s=1080x1920:r=30:d={total_duration:.3f}[bg]",
        "[bg][mainv]overlay=x=(W-w)/2:y=420+(720-h)/2:shortest=1[base]",
        f"[base][{hook_index}:v]overlay=0:0:shortest=1[hooked]",
        f"[hooked]subtitles=filename='{ffmpeg_escape_path(subtitle_path)}'[vout]",
    ]

    audio_labels: list[str] = []
    for index in range(count):
        input_index = count + index
        label = f"a{index}"
        filters.append(
            f"[{input_index}:a]aresample=44100,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100,"
            "loudnorm=I=-14:TP=-1.5:LRA=11,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo:sample_rates=44100"
            f"[{label}]"
        )
        audio_labels.append(f"[{label}]")

    concat_inputs: list[str] = []
    for index, label in enumerate(audio_labels):
        concat_inputs.append(label)
        if index < count - 1:
            silence_label = f"sil{index}"
            filters.append(f"anullsrc=r=44100:cl=stereo:d={GAP_SECONDS:.2f}[{silence_label}]")
            concat_inputs.append(f"[{silence_label}]")
    filters.append(f"{''.join(concat_inputs)}concat=n={len(concat_inputs)}:v=0:a=1[voice]")
    if bgm_index is None:
        filters.append("[voice]anull[aout]")
    else:
        filters.append(f"[{bgm_index}:a]volume=-26dB[bgma]")
        filters.append(
            "[voice][bgma]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            "alimiter=limit=0.9[aout]"
        )

    command.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-t",
            f"{total_duration:.3f}",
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
            "128k",
            "-ar",
            "44100",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    )
    run_command(command, timeout=1800)


def make_cover(
    raw_video: Path,
    storyboard: Storyboard,
    shots: list[Shot],
    target: Path,
    cover_label: str | None = None,
) -> None:
    cover_label = cover_label or content_direction_cover_label(None)
    shot_map = {shot.id: shot for shot in shots}
    cover_shot = shot_map.get(storyboard.cover_shot_id) or shots[0]
    frame_path = target.parent / "cover_source.jpg"
    at = cover_shot.start + cover_shot.duration / 2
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
    source_ratio = source.width / source.height
    target_ratio = 3 / 4
    if source_ratio > target_ratio:
        resized_height = 1440
        resized_width = round(source.width * 1440 / source.height)
    else:
        resized_width = 1080
        resized_height = round(source.height * 1080 / source.width)
    resized = source.resize((resized_width, resized_height))
    left = max(0, (resized_width - 1080) // 2)
    top = max(0, (resized_height - 1440) // 2)
    canvas = resized.crop((left, top, left + 1080, top + 1440)).convert("RGB")

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw_overlay = ImageDraw.Draw(overlay)
    draw_overlay.rectangle((0, 920, 1080, 1440), fill=(0, 0, 0, 150))
    canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    font = load_font(70)
    small_font = load_font(38)
    title = storyboard.xhs_title
    lines = [title[index : index + 12] for index in range(0, len(title), 12)][:3]
    y = 1000
    for text in lines:
        draw.text((58, y), text, fill="#ffffff", font=font, stroke_width=4, stroke_fill="#000000")
        y += 88
    draw.text((60, 1360), cover_label, fill="#ffd94a", font=small_font)
    canvas.save(target, quality=93)
    frame_path.unlink(missing_ok=True)


def render_job(job_id: str) -> dict[str, str]:
    settings = get_settings()
    job_dir = settings.jobs_dir / job_id
    output_dir = job_dir / "output"
    segments_dir = job_dir / "segments"
    output_dir.mkdir(parents=True, exist_ok=True)
    segments_dir.mkdir(parents=True, exist_ok=True)

    raw_video = job_dir / "raw.mp4"
    shots = load_shots(job_dir / "shots.json")
    storyboard = load_storyboard(job_dir / "storyboard.json")
    shot_map = {shot.id: shot for shot in shots}

    line_videos: list[Path] = []
    line_audios: list[Path] = []
    for line_index, line in enumerate(storyboard.lines):
        if line.audio_path is None:
            raise ValueError(f"{line.id} 缺少配音文件")
        audio_path = job_dir / line.audio_path
        if not audio_path.exists():
            raise FileNotFoundError(f"配音文件不存在: {audio_path}")
        segment_path = segments_dir / f"{line.id}.mp4"
        _render_line_segment(
            raw_video,
            line,
            shot_map,
            segment_path,
            pad_end=line_index < len(storyboard.lines) - 1,
        )
        line_videos.append(segment_path)
        line_audios.append(audio_path)

    hook_overlay = output_dir / "hook_overlay.png"
    subtitle_path = output_dir / "subtitles.ass"
    make_hook_overlay(storyboard, hook_overlay)
    write_subtitles(storyboard, subtitle_path)
    video_path = output_dir / "video_9x16.mp4"
    _concat_final(line_videos, line_audios, hook_overlay, subtitle_path, video_path)

    cover_path = output_dir / "cover_3x4.jpg"
    job = require_job(job_id)
    cover_label = content_direction_cover_label(str(job.get("content_direction") or ""))
    make_cover(raw_video, storyboard, shots, cover_path, cover_label)
    (output_dir / "render_meta.json").write_text(
        json.dumps({"video": "output/video_9x16.mp4", "cover": "output/cover_3x4.jpg"}, indent=2),
        encoding="utf-8",
    )
    return {"video": str(video_path), "cover": str(cover_path)}
