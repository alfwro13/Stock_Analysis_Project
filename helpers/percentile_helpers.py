from bisect import bisect_left, insort
from typing import List, Optional, Sequence


def expanding_percentiles(values: Sequence[float], min_earlier: int) -> List[Optional[float]]:
    """For each value in time order, the share (0-1) of the values before it that are lower; None with fewer than min_earlier of them."""
    earlier: List[float] = []
    result: List[Optional[float]] = []
    for value in values:
        result.append(bisect_left(earlier, value) / len(earlier) if len(earlier) >= min_earlier else None)
        insort(earlier, value)
    return result


def whole_percent(share: float) -> int:
    """A 0-1 share as a whole percentage, rounded down so that only a share of exactly 1 shows as 100; 0.57 * 100 is a hair under 57 in floating point."""
    return int(share * 100 + 1e-9)
