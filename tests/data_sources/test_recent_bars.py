"""The app's own copy of the newest Yahoo bars, through write_daily_history() over several nights."""
from unittest.mock import patch

import pandas as pd
import pytest

import daily_history_writer as writer
from data_sources import recent_bars
from ops import price_repair_engine

pytestmark = pytest.mark.restore_tables("daily_bar_fills", "daily_history_cuts", "data_provenance")


def _bars(closes, start="2026-01-05"):
    index = pd.bdate_range(start, periods=len(closes))
    return pd.DataFrame({**{c: [float(v) for v in closes] for c in ("Open", "High", "Low", "Close")}, "Volume": 1000.0}, index=index)


def _day(frame, position):
    return str(frame.index[position].date())


@pytest.fixture
def path(tmp_path):
    return tmp_path / "KO.parquet"


def _held():
    return recent_bars.load("KO")["Close"].tolist()


def test_an_official_newest_bar_returns_after_a_far_rebuilt_one_took_its_place(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week.iloc[:4], path)
    rebuilt = _bars([10, 11, 12, 16])
    assert writer.write_daily_history(rebuilt, path, (_day(week, 3),))["Close"].iloc[-1] == 16.0
    assert _held() == [10.0, 11.0, 12.0, 13.0]

    written = writer.write_daily_history(_bars([10, 11, 12, 16, 14]), path, (_day(week, 3),))
    assert written["Close"].tolist() == [10.0, 11.0, 12.0, 13.0, 14.0]


def test_a_day_the_history_file_lost_returns_on_the_basis_of_the_answer(path):
    week = _bars([100, 100, 100, 100, 98])
    writer.write_daily_history(week.iloc[:4], path)
    week.iloc[[0, 1, 2]].to_parquet(path)
    answer = _bars([98, 98, 98, 98, 98]).drop(week.index[3])
    written = writer.write_daily_history(answer, path)
    assert written["Close"].tolist() == pytest.approx([98.0] * 5)
    assert _held() == pytest.approx([98.0] * 5)


def test_a_deleted_history_file_gets_its_missing_day_back(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week, path)
    path.unlink()
    assert writer.write_daily_history(week.drop(week.index[3]), path)["Close"].tolist() == week["Close"].tolist()


@pytest.mark.parametrize("file_bars", [[10, 11, 12, 13, 14, 15], [10, 11, 12, 13, 14.4, 15.4], None])
def test_every_rebuilt_day_in_a_row_gives_way_to_the_official_bar_of_the_copy(path, file_bars):
    week = _bars([10, 11, 12, 13, 14, 15, 16])
    writer.write_daily_history(week.iloc[:6], path)
    path.unlink()
    if file_bars:
        _bars(file_bars).to_parquet(path)
    answer = _bars([10, 11, 12, 13.1, 14.1, 15.1, 16])
    written = writer.write_daily_history(answer, path, tuple(_day(week, i) for i in (3, 4, 5)))
    assert written["Close"].tolist() == week["Close"].tolist()
    assert _held() == week["Close"].tolist()


def test_the_copy_wins_over_the_file_when_its_close_equals_the_rebuilt_one(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week, path)
    _bars([10, 11, 12, 13.2, 14]).to_parquet(path)
    assert writer.write_daily_history(week, path, (_day(week, 3),))["Close"].iloc[3] == 13.0


def test_a_long_repaired_run_is_a_correction_of_yahoos_own_bars(path):
    old = _bars([10.0] * 12)
    writer.write_daily_history(old, path)
    corrected = _bars([10.0] * 3 + [9.8] * 8 + [10.0])
    written = writer.write_daily_history(corrected, path, tuple(_day(old, i) for i in range(3, 11)))
    assert written["Close"].tolist() == corrected["Close"].tolist()


def test_a_new_listing_that_loses_its_first_sessions_keeps_an_updated_copy(path):
    bars = _bars(range(10, 30))
    writer.write_daily_history(bars.iloc[:8], path)
    writer.write_daily_history(bars.iloc[3:], path)
    assert _held()[-1] == 29.0


def test_a_rebuilt_bar_never_enters_the_copy_and_a_corrected_run_from_the_first_bar_does(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week, path, (_day(week, 3),))
    assert _held() == [10.0, 11.0, 12.0, 14.0]
    writer.write_daily_history(week, path, tuple(_day(week, i) for i in range(4)))
    assert _held() == week["Close"].tolist()


def test_a_filled_day_never_enters_the_copy(path):
    week = _bars([10, 11, 12, 13, 14, 15])
    week.iloc[:5].to_parquet(path)
    with patch("daily_history_writer.bar_fills.open_fills", return_value={_day(week, 4): None}):
        written = writer.write_daily_history(week.drop(week.index[4]), path)
    assert len(written) == 6
    assert _held() == [10.0, 11.0, 12.0, 13.0, 15.0]


def test_a_day_the_operator_removed_stays_removed(path, tmp_path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week, path)
    kept = week.drop(week.index[2])
    kept.to_parquet(path)
    repairs = tmp_path / "repairs.json"
    repairs.write_text('{"KO": {"_removed_dates": ["%s"]}}' % _day(week, 2))
    with patch.object(price_repair_engine, "REPAIRS_PATH", repairs):
        assert len(writer.write_daily_history(kept, path)) == 4
    assert _held() == kept["Close"].tolist()


def test_bars_before_a_history_cut_stay_out(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week, path)
    path.unlink()
    with patch("daily_history_writer.bar_fills.history_cut", return_value=_day(week, 2)):
        written = writer.write_daily_history(week.drop(week.index[1]), path)
    assert written["Close"].tolist() == [12.0, 13.0, 14.0]


def test_a_one_bar_answer_leaves_the_copy_alone(path):
    week = _bars([10, 11, 12, 13, 14])
    writer.write_daily_history(week.iloc[:4], path)
    writer.write_daily_history(week.iloc[4:], path)
    assert _held() == [10.0, 11.0, 12.0, 13.0]


def test_only_the_newest_sessions_are_kept(path):
    writer.write_daily_history(_bars(range(10, 40)), path)
    assert _held() == [float(v) for v in range(30, 40)]


@pytest.mark.parametrize("target", ["_own_recent_bars", "_store_recent_bars"])
def test_a_fault_in_the_copy_never_stops_the_history_write(path, target):
    week = _bars([10, 11, 12])
    with patch.object(writer, target, side_effect=KeyError("Close")):
        writer.write_daily_history(week, path)
    assert len(pd.read_parquet(path)) == 3


def test_an_unreadable_copy_is_replaced(path):
    recent_bars.RECENT_BARS_DIR.mkdir()
    (recent_bars.RECENT_BARS_DIR / "KO.parquet").write_text("broken")
    writer.write_daily_history(_bars([10, 11, 12]), path)
    assert _held() == [10.0, 11.0, 12.0]


def test_a_malformed_copy_never_stops_the_history_write(path):
    week = _bars([10, 11, 12, 13])
    recent_bars.save("KO", week[["Close"]].tz_localize("UTC"))
    writer.write_daily_history(week.drop(week.index[2]), path)
    assert len(pd.read_parquet(path)) == 3
