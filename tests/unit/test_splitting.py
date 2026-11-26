import itertools

import pytest

from dehydrater.domain.splitting import plan_cuts

_FRAME = 0.1


def _energy(seconds: float, quiet: list[tuple[float, float]]) -> list[float]:
    """全程有声，只有 quiet 中列出的区间安静。"""
    frames = round(seconds / _FRAME)
    return [0.0 if any(lo <= i * _FRAME < hi for lo, hi in quiet) else 1.0 for i in range(frames)]


def test_short_audio_is_not_cut() -> None:
    assert plan_cuts(_energy(3600, []), _FRAME, max_seconds=3600) == []


def test_cuts_into_equal_pieces_at_nearby_silence() -> None:
    # 3 小时切成 3 段，目标切点 3600、7200；附近各有一段安静
    energy = _energy(10800, [(3570, 3575), (7230, 7236)])

    cuts = plan_cuts(energy, _FRAME, max_seconds=4000)

    assert cuts[0] == pytest.approx(3572.5, abs=0.6)
    assert cuts[1] == pytest.approx(7233, abs=0.6)


def test_balances_piece_length() -> None:
    # 61 分钟按 60 分钟上限切成两段时，应各约 30 分钟，而不是 60 + 1
    cuts = plan_cuts(_energy(3660, []), _FRAME, max_seconds=3600)

    assert cuts == [pytest.approx(1830, abs=0.2)]


def test_never_exceeds_limit_even_if_silence_is_farther() -> None:
    # 目标切点 3000；唯一的安静在 3050，但上限是 3020，切点不能越过
    energy = _energy(6000, [(3050, 3055)])

    cuts = plan_cuts(energy, _FRAME, max_seconds=3020, search_seconds=10)

    assert len(cuts) == 1
    assert cuts[0] <= 3020
    assert 6000 - cuts[0] <= 3020


@pytest.mark.parametrize("seconds", [3601, 7199, 10761, 14500])
def test_every_piece_fits(seconds: float) -> None:
    cuts = plan_cuts(_energy(seconds, []), _FRAME, max_seconds=3600)

    bounds = [0.0, *cuts, seconds]
    lengths = [b - a for a, b in itertools.pairwise(bounds)]
    assert all(0 < length <= 3600 + _FRAME for length in lengths)


def test_prefers_silence_closest_to_target() -> None:
    # 目标切点 3600；3560 和 3620 两处同样安静，后者更近
    energy = _energy(7200, [(3558, 3562), (3618, 3622)])

    assert plan_cuts(energy, _FRAME, max_seconds=4000) == [pytest.approx(3620, abs=0.6)]


def test_three_hours_leaves_room_to_find_silence() -> None:
    # 恰好 3 小时、上限 60 分钟：若切成 3 段，切点只能落在 60:00 处，避不开 59:30 的说话
    energy = _energy(10800, [(2680, 2684), (5378, 5382), (8098, 8102)])

    cuts = plan_cuts(energy, _FRAME, max_seconds=3600)

    assert cuts == [
        pytest.approx(2682, abs=0.6),
        pytest.approx(5380, abs=0.6),
        pytest.approx(8100, abs=0.6),
    ]
