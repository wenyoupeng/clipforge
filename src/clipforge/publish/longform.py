import re
from pathlib import Path

from clipforge.episodes import chinese_episode_label
from clipforge.pipeline.longform import load_longform_plan
from clipforge.schemas import Line, ShotAnnotation, Storyboard, dump_storyboard, load_storyboard

_EPISODE_PATTERN = re.compile(r"S(\d{1,2})E(\d{1,3})", re.IGNORECASE)
_CHINESE_EPISODE_PATTERN = re.compile(
    r"第[零一二三四五六七八九十百\d]+季第[零一二三四五六七八九十百\d]+集"
)
_MOVIE_PART_PATTERN = re.compile(r"\s+(上|中|下)\s*$")


def _series_and_episode(series_title: str) -> tuple[str, str]:
    movie_part_match = _MOVIE_PART_PATTERN.search(series_title)
    if movie_part_match is not None:
        series = series_title[: movie_part_match.start()].strip()
        series = re.sub(r"\s*电影解说\s*$", "", series).strip() or series_title.strip()
        return series, f"电影解说·{movie_part_match.group(1)}"
    match = _EPISODE_PATTERN.search(series_title)
    if match is not None:
        series = series_title[: match.start()].strip(" -_|") or series_title.strip()
        return series, chinese_episode_label(int(match.group(1)), int(match.group(2)))
    chinese_match = _CHINESE_EPISODE_PATTERN.search(series_title)
    if chinese_match is None:
        return series_title.strip() or "海外剧集", "本集"
    series = series_title[: chinese_match.start()].strip(" -_|") or series_title.strip()
    return series, chinese_match.group(0)


def _publish_title(series: str, episode: str, conflict: str, preferred: str) -> str:
    seed = preferred.strip() or conflict
    if episode != "本集" and episode not in seed:
        seed = f"{episode} | {seed}"
    episode_first = seed[:40]
    if series and series not in seed:
        full_title = f"{series} {seed}"
        if len(full_title) <= 40:
            return full_title
    elif len(seed) <= 40:
        return seed
    return episode_first


def _publish_hashtags(raw_tags: list[str], series: str) -> list[str]:
    defaults = ["美剧解说", "剧集精剪", "长视频", "下饭剧"]
    tags: list[str] = []
    series_tag = re.sub(r"\s+", "", series).strip("#")
    if series_tag:
        tags.append(series_tag)
    for tag in [*raw_tags, *defaults]:
        cleaned = re.sub(r"\s+", "", tag).strip("#")
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
    return tags[:5]


def build_longform_storyboard(job_dir: Path) -> Storyboard:
    storyboard_path = job_dir / "storyboard.json"
    if storyboard_path.exists():
        return load_storyboard(storyboard_path)
    plan = load_longform_plan(job_dir / "longform_plan.json")
    series, episode = _series_and_episode(plan.series_title)
    aliases = {
        "the white lotus": "白莲花度假村",
        "severance": "人生切割术",
        "shameless": "无耻之徒",
    }
    series = aliases.get(series.lower(), series)
    label = f"{series} {episode}" if episode != "本集" else series
    conflict = plan.cover_title.strip() or "剧情连续精剪"
    title = _publish_title(series, episode, conflict, plan.publish_title)
    body = plan.publish_body.strip() or (
        f"没看过前情也能跟上:本集围绕“{conflict}”展开,关键冲突保留原声,过渡剧情用解说补齐。"
    )
    if series not in body:
        body = f"{label}, {body}"
    elif episode != "本集" and episode not in body:
        body = f"{episode}, {body}"
    kuaishou_caption = f"{title}\n{body}"
    xhs_body = f"{kuaishou_caption}\n按单集连续制作,主页可追更。"
    hashtags = [f"#{tag}" for tag in _publish_hashtags(plan.publish_hashtags, series)]
    storyboard = Storyboard(
        hook_title_line1=conflict[:10] or "连续剧",
        hook_title_line2="连续剧精剪",
        douyin_caption=body,
        kuaishou_caption=kuaishou_caption,
        hashtags=hashtags[:5],
        xhs_title=title,
        xhs_body=xhs_body,
        cover_shot_id="S01",
        shot_annotations=[ShotAnnotation(shot_id="S01", action="剧集高光")],
        lines=[Line(id="L01", text=body, shot_ids=["S01"])],
    )
    dump_storyboard(storyboard_path, storyboard)
    return storyboard
