import pytest

from helpers.percentile_helpers import expanding_percentiles, whole_percent


@pytest.mark.parametrize("values, min_earlier, expected", [
    ([1, 2, 3], 3, [None, None, None]),
    ([1, 2, 3], 2, [None, None, 1.0]),
    ([2, 2, 2], 1, [None, 0.0, 0.0]),
    ([1, 3, 3, 2], 1, [None, 1.0, 0.5, pytest.approx(1 / 3)]),
    ([], 1, []),
])
def test_share_of_earlier_values_that_are_lower(values, min_earlier, expected):
    assert expanding_percentiles(values, min_earlier) == expected


@pytest.mark.parametrize("later", [-100, 100])
def test_a_later_value_never_changes_an_earlier_result(later):
    values = [5, 1, 4, 2, 3]
    assert expanding_percentiles(values + [later], 2)[:-1] == expanding_percentiles(values, 2)


@pytest.mark.parametrize("share, percent", [(0.57, 57), (0.29, 29), (0.9799, 97), (0.9999, 99), (1.0, 100), (0.0, 0)])
def test_a_whole_percent_rounds_down_but_not_below_an_exact_one(share, percent):
    assert whole_percent(share) == percent
