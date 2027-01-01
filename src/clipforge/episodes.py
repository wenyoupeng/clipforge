import re

_DIGITS = "零一二三四五六七八九"


def chinese_number(value: int) -> str:
    if value <= 0:
        return str(value)
    if value < 10:
        return _DIGITS[value]
    if value < 20:
        return "十" + (_DIGITS[value % 10] if value % 10 else "")
    if value < 100:
        tens, ones = divmod(value, 10)
        return _DIGITS[tens] + "十" + (_DIGITS[ones] if ones else "")
    return str(value)


def chinese_episode_label(season: int, episode: int) -> str:
    return f"第{chinese_number(season)}季第{chinese_number(episode)}集"


def strip_episode_suffix(title: str) -> str:
    value = re.sub(r"[\s_-]*s\d{1,2}e\d{1,3}\s*$", "", title.strip(), flags=re.IGNORECASE)
    value = re.sub(
        r"[\s_-]*第[零一二三四五六七八九十百\d]+季第[零一二三四五六七八九十百\d]+集\s*$", "", value
    )
    value = re.sub(r"[\s_-]*(上|中|下)\s*$", "", value)
    value = re.sub(r"[\s_-]*电影解说\s*$", "", value)
    return value.strip() or title.strip()
