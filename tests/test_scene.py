from pathlib import Path

import clipforge.pipeline.scene as scene
from clipforge.pipeline.scene import build_shot_ranges, cap_shot_ranges, split_long_ranges


def test_cap_shot_ranges_uniformly_samples_long_compilations() -> None:
    ranges = [(float(index), float(index) + 1.5) for index in range(100)]

    capped = cap_shot_ranges(ranges, 48)

    assert len(capped) == 48
    assert capped[0] == ranges[0]
    assert capped[-1] == ranges[-1]
    assert [item[0] for item in capped] == sorted(item[0] for item in capped)
    assert len(set(capped)) == 48


def test_cap_shot_ranges_keeps_short_sources_untouched() -> None:
    ranges = [(0.0, 2.0), (2.0, 4.0)]

    assert cap_shot_ranges(ranges, 48) == ranges


def test_cap_shot_ranges_preserves_adjacent_pairs_in_alternating_compilations() -> None:
    ranges = [(float(index), float(index) + 1.0) for index in range(95)]

    capped = cap_shot_ranges(ranges, 48)
    selected_indices = [int(item[0]) for item in capped]

    assert any(index % 2 == 0 for index in selected_indices)
    assert any(index % 2 == 1 for index in selected_indices)
    assert any(
        index + 1 in selected_indices for index in selected_indices if index + 1 < len(ranges)
    )


def test_cap_shot_ranges_with_two_slots_samples_both_ends() -> None:
    ranges = [(float(index), float(index) + 1.0) for index in range(20)]

    assert cap_shot_ranges(ranges, 2) == [ranges[0], ranges[-1]]


def test_split_long_ranges_makes_static_courtroom_footage_editable() -> None:
    split = split_long_ranges([(0.0, 25.0), (25.0, 30.0)], max_seconds=8.0)

    assert len(split) == 5
    assert all(end - start <= 8.0 for start, end in split)
    assert split[0][0] == 0.0
    assert split[-1][1] == 30.0
    assert all(split[index][1] == split[index + 1][0] for index in range(len(split) - 1))


def test_static_fallback_uses_three_second_slots_for_short_hooks(monkeypatch) -> None:
    monkeypatch.setattr(scene, "video_info", lambda _path: (12.0, 1920, 1080, True))
    monkeypatch.setattr(scene, "_detect_with_pyscenedetect", lambda _path: [])

    ranges = build_shot_ranges(Path("static.mp4"))

    assert ranges[:2] == [(0.0, 3.0), (3.0, 6.0)]
    assert all(end - start <= 3.0 for start, end in ranges)


def test_detected_long_static_range_is_split_into_hook_compatible_units() -> None:
    split = split_long_ranges([(0.0, 10.0)])

    assert len(split) == 4
    assert all(end - start <= 3.0 for start, end in split)
