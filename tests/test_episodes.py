from clipforge.episodes import chinese_episode_label, chinese_number, strip_episode_suffix


def test_chinese_episode_label_uses_chinese_season_episode() -> None:
    assert chinese_episode_label(3, 1) == "第三季第一集"
    assert chinese_episode_label(1, 12) == "第一季第十二集"
    assert chinese_episode_label(10, 20) == "第十季第二十集"


def test_chinese_number_fallback_for_large_values() -> None:
    assert chinese_number(99) == "九十九"
    assert chinese_number(100) == "100"


def test_strip_episode_suffix_removes_visible_episode_labels() -> None:
    assert strip_episode_suffix("The White Lotus S03E01") == "The White Lotus"
    assert strip_episode_suffix("The White Lotus 第三季第一集") == "The White Lotus"
    assert strip_episode_suffix("白莲花度假村") == "白莲花度假村"
