import math
import shutil
from pathlib import Path

from PIL import Image, ImageDraw

from clipforge.config import get_settings
from clipforge.pipeline.common import load_font, run_command, video_info
from clipforge.schemas import Shot, dump_shots


def _detect_with_pyscenedetect(video_path: Path) -> list[tuple[float, float]]:
    try:
        from scenedetect import ContentDetector, SceneManager, open_video

        video = open_video(str(video_path))
        manager = SceneManager()
        manager.add_detector(ContentDetector(threshold=27.0, min_scene_len=15))
        manager.detect_scenes(video)
        return [(start.get_seconds(), end.get_seconds()) for start, end in manager.get_scene_list()]
    except Exception:
        return []


def split_long_ranges(
    ranges: list[tuple[float, float]], max_seconds: float = 3.0
) -> list[tuple[float, float]]:
    split_ranges: list[tuple[float, float]] = []
    for start, end in ranges:
        duration = end - start
        if duration <= max_seconds:
            split_ranges.append((start, end))
            continue
        pieces = math.ceil(duration / max_seconds)
        piece_duration = duration / pieces
        for index in range(pieces):
            piece_start = start + index * piece_duration
            piece_end = end if index == pieces - 1 else start + (index + 1) * piece_duration
            split_ranges.append((piece_start, piece_end))
    return split_ranges


def build_shot_ranges(video_path: Path) -> list[tuple[float, float]]:
    duration, _, _, _ = video_info(video_path)
    ranges = split_long_ranges(
        [
            (start, end)
            for start, end in _detect_with_pyscenedetect(video_path)
            if end - start >= 1.0
        ]
    )
    if len(ranges) >= 4:
        return ranges

    # 兜底均匀切片:优先 3 秒一段,让短钩子也能配平;素材较短时仍保证至少 4 个可用镜头。
    step = min(3.0, max(1.0, duration / 4.0))
    fallback: list[tuple[float, float]] = []
    start = 0.0
    while start < duration - 0.05:
        end = min(duration, start + step)
        if end - start >= 0.5:
            fallback.append((start, end))
        start = end
    return fallback


def cap_shot_ranges(ranges: list[tuple[float, float]], max_count: int) -> list[tuple[float, float]]:
    if max_count < 2:
        return ranges[:1]
    if len(ranges) <= max_count:
        return ranges
    if max_count == 2:
        return [ranges[0], ranges[-1]]

    pair_count = max(1, max_count // 2)
    max_start = len(ranges) - 2
    if pair_count == 1:
        starts = [0]
    else:
        starts = [math.floor(index * max_start / (pair_count - 1)) for index in range(pair_count)]

    selected_indices: set[int] = set()
    for start in starts:
        selected_indices.update((start, start + 1))

    if max_count % 2 == 1:
        for index in range(len(ranges) - 1, -1, -1):
            if index not in selected_indices:
                selected_indices.add(index)
                break

    return [ranges[index] for index in sorted(selected_indices)[:max_count]]


def _extract_frame(video_path: Path, at: float, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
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
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(target),
        ]
    )


def _render_preview(video_path: Path, start: float, duration: float, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    run_command(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{duration:.3f}",
            "-i",
            str(video_path),
            "-an",
            "-vf",
            "scale=360:-2,fps=15",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "31",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        timeout=300,
    )


def _make_sheets(job_dir: Path, shots: list[Shot]) -> None:
    sheet_dir = job_dir / "sheets"
    sheet_dir.mkdir(parents=True, exist_ok=True)
    font = load_font(26)
    row_height = 210
    frame_size = (300, 169)
    positions = (190, 500, 810)

    for sheet_index in range(0, len(shots), 8):
        chunk = shots[sheet_index : sheet_index + 8]
        canvas = Image.new("RGB", (1120, row_height * len(chunk)), "#17191f")
        draw = ImageDraw.Draw(canvas)
        for row, shot in enumerate(chunk):
            y0 = row * row_height
            draw.rectangle((0, y0, 1120, y0 + row_height - 2), fill="#17191f")
            label = f"{shot.id} [{shot.duration:.1f}s]"
            draw.text((18, y0 + 82), label, fill="#ffffff", font=font, stroke_width=1)
            for column in range(3):
                frame_path = job_dir / "frames" / f"{shot.id}_{column + 1}.jpg"
                if not frame_path.exists():
                    continue
                with Image.open(frame_path) as image:
                    frame = image.convert("RGB").resize(frame_size)
                x = positions[column]
                canvas.paste(frame, (x, y0 + 20))
        canvas.save(sheet_dir / f"sheet_{sheet_index // 8 + 1:02d}.jpg", quality=88)


def generate_scene_assets(job_id: str) -> list[Shot]:
    job_dir = get_settings().jobs_dir / job_id
    video_path = job_dir / "raw.mp4"
    for generated_dir in ("frames", "thumbs", "previews", "sheets"):
        target = job_dir / generated_dir
        if target.exists():
            shutil.rmtree(target)
    settings = get_settings()
    ranges = cap_shot_ranges(build_shot_ranges(video_path), settings.max_scene_shots)
    shots: list[Shot] = []

    for index, (start, end) in enumerate(ranges, start=1):
        shot_id = f"S{index:02d}"
        duration = end - start
        frame_paths: list[Path] = []
        for frame_index, ratio in enumerate((0.2, 0.5, 0.8), start=1):
            at = min(end - 0.04, start + duration * ratio)
            frame_path = job_dir / "frames" / f"{shot_id}_{frame_index}.jpg"
            _extract_frame(video_path, max(start, at), frame_path)
            frame_paths.append(frame_path)

        thumb_path = job_dir / "thumbs" / f"{shot_id}.jpg"
        thumb_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(frame_paths[1], thumb_path)

        preview_path = job_dir / "previews" / f"{shot_id}.mp4"
        _render_preview(video_path, start, duration, preview_path)

        shots.append(
            Shot(
                id=shot_id,
                start=round(start, 3),
                end=round(end, 3),
                duration=round(duration, 3),
                is_text_card=False,
                thumb=f"thumbs/{shot_id}.jpg",
                preview=f"previews/{shot_id}.mp4",
            )
        )

    _make_sheets(job_dir, shots)
    dump_shots(job_dir / "shots.json", shots)
    return shots


def scene_job(job_id: str) -> list[Shot]:
    return generate_scene_assets(job_id)
