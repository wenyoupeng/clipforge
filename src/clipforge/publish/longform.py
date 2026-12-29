import re
from pathlib import Path

from clipforge.pipeline.longform import load_longform_plan
from clipforge.schemas import Line, ShotAnnotation, Storyboard, dump_storyboard, load_storyboard

_EPISODE_PATTERN = re.compile(r"S\d{2}E\d{2}", re.IGNORECASE)


def _series_and_episode(series_title: str) -> tuple[str, str]:
    match = _EPISODE_PATTERN.search(series_title)
    if match is None:
        return series_title.strip() or "海外剧集", "本集"
    series = series_title[: match.start()].strip(" -_|") or series_title.strip()
    return series, match.group(0).upper()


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
    caption = f"{label} | {conflict}\n关键冲突保留原声,过渡剧情精剪解说。"
    body = f"{caption}\n按单集连续制作,主页可追更。"
    hashtags = ["#美剧解说", "#剧集精剪", "#长视频", "#下饭剧"]
    if "white lotus" in series.lower() or "白莲花" in series:
        hashtags.insert(0, "#白莲花度假村")
    elif series:
        hashtags.insert(0, f"#{series.replace(' ', '')}")
    storyboard = Storyboard(
        hook_title_line1=conflict[:10] or "连续剧",
        hook_title_line2="连续剧精剪",
        douyin_caption=caption,
        kuaishou_caption=caption,
        hashtags=hashtags[:5],
        xhs_title=f"{episode} | {conflict}"[:40],
        xhs_body=body,
        cover_shot_id="S01",
        shot_annotations=[ShotAnnotation(shot_id="S01", action="剧集高光")],
        lines=[Line(id="L01", text=caption, shot_ids=["S01"])],
    )
    dump_storyboard(storyboard_path, storyboard)
    return storyboard
