import re
from pathlib import Path

from clipforge.pipeline.analyze import parse_srt_entries

MOVIE_PART_COUNT = 3
MOVIE_PART_LABELS = {1: "上", 2: "中", 3: "下"}
MOVIE_PART_SOURCE_RE = re.compile(r"^(?P<path>.+)#part=(?P<part>[123])$")


def movie_part_source_value(file_path: str, part_index: int) -> str:
    if part_index not in MOVIE_PART_LABELS:
        raise ValueError("电影分集序号必须是 1/2/3")
    return f"{file_path}#part={part_index}"


def parse_movie_part_source(source_value: str) -> tuple[Path, int] | None:
    match = MOVIE_PART_SOURCE_RE.fullmatch(source_value)
    if match is None:
        return None
    return Path(match.group("path")), int(match.group("part"))


def movie_part_label(part_index: int) -> str:
    try:
        return MOVIE_PART_LABELS[part_index]
    except KeyError as exc:
        raise ValueError("电影分集序号必须是 1/2/3") from exc


def movie_part_bounds(duration: float, part_index: int) -> tuple[float, float]:
    if duration <= 0:
        raise ValueError("电影时长无效")
    if part_index not in MOVIE_PART_LABELS:
        raise ValueError("电影分集序号必须是 1/2/3")
    start = duration * (part_index - 1) / MOVIE_PART_COUNT
    end = duration * part_index / MOVIE_PART_COUNT
    return start, end


def format_srt_timestamp(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def rebased_srt(content: str, start: float, end: float) -> str:
    blocks: list[str] = []
    index = 1
    for cue_start, cue_end, text in parse_srt_entries(content):
        clipped_start = max(cue_start, start)
        clipped_end = min(cue_end, end)
        if clipped_end - clipped_start < 0.12:
            continue
        blocks.append(
            "\n".join(
                [
                    str(index),
                    f"{format_srt_timestamp(clipped_start - start)} --> "
                    f"{format_srt_timestamp(clipped_end - start)}",
                    text,
                ]
            )
        )
        index += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")
