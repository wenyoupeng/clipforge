from clipforge.pipeline.scene import cap_shot_ranges, split_long_ranges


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
