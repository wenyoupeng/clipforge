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
