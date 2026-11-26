"""长录音切段：在静音处选切点，让每段都不超过语音识别的单次上限。"""

import math
from collections.abc import Sequence

from dehydrater.domain.base import Seconds

_SMOOTH_SECONDS = 1.0
"""能量先按这个时长做滑动平均：切点要落在一段持续的安静里，而不是两个字之间的瞬间停顿。"""


def plan_cuts(
    energy: Sequence[float],
    frame_seconds: Seconds,
    max_seconds: Seconds,
    search_seconds: Seconds = 60.0,
) -> list[Seconds]:
    """返回切点（秒，升序）。不需要切时返回空列表。

    energy 是逐帧的短时能量，每帧 frame_seconds 秒。段数取留出搜索余量后的最少段数，
    各段的目标长度相等（避免切出一段很短的尾巴）；每个切点在目标位置前后
    search_seconds 内取能量最低处，同时保证每一段都不超过 max_seconds。
    """
    total = len(energy) * frame_seconds
    if total <= max_seconds:
        return []
    # 每段留出 search_seconds 的余量，切点才有前后移动、找静音的空间；
    # 否则 3 小时按 60 分钟切时，切点只能落在整 60、120 分钟处，可能切在句子中间
    room = max_seconds - search_seconds if max_seconds > 2 * search_seconds else max_seconds
    count = math.ceil(total / room)
    smoothed = _moving_average(energy, max(1, round(_SMOOTH_SECONDS / frame_seconds)))

    cuts: list[Seconds] = []
    previous = 0.0
    for k in range(1, count):
        target = k * total / count
        # 下限：切点之后剩下的部分还要能装进剩余的段数；上限：这一段不能超过 max_seconds
        low = max(
            target - search_seconds,
            previous + frame_seconds,
            total - (count - k) * max_seconds,
        )
        high = min(target + search_seconds, previous + max_seconds)
        first = math.ceil(low / frame_seconds)
        last = max(first, math.floor(high / frame_seconds))
        best = _middle_of_quietest(
            smoothed, first, min(last, len(smoothed) - 1), target / frame_seconds
        )
        previous = best * frame_seconds
        cuts.append(previous)
    return cuts


def _middle_of_quietest(energy: Sequence[float], first: int, last: int, target: float) -> int:
    """[first, last] 中能量最低的连续区间取中点；有多处时取离 target（帧号）最近的一处。

    取中点而不是边缘：切点离两边的说话声都尽量远。
    """
    quietest = min(energy[first : last + 1])
    runs: list[tuple[int, int]] = []
    for i in range(first, last + 1):
        if energy[i] <= quietest:
            if runs and runs[-1][1] == i - 1:
                runs[-1] = (runs[-1][0], i)
            else:
                runs.append((i, i))
    middles = [(lo + hi) // 2 for lo, hi in runs]
    return min(middles, key=lambda i: abs(i - target))


def _moving_average(values: Sequence[float], window: int) -> list[float]:
    """以每个位置为中心、宽 window 帧的平均值；两端窗口截短。"""
    prefix = [0.0]
    for value in values:
        prefix.append(prefix[-1] + value)
    half = window // 2
    result: list[float] = []
    for i in range(len(values)):
        lo, hi = max(0, i - half), min(len(values), i + half + 1)
        result.append((prefix[hi] - prefix[lo]) / (hi - lo))
    return result
