"""get_earnings_moves returns the stored Earnings Volatility row of the upcoming report only."""
from unittest.mock import patch

import pytest

from db.database import get_connection
from db.helpers import get_earnings_moves

pytestmark = pytest.mark.restore_tables("stock_signals", "earnings_volatility")

_TODAY = "2026-07-19"


@pytest.mark.parametrize("scanned_report, upcoming_report, found", [
    ("2026-07-25", "2026-07-25", True),
    ("2026-07-19", "2026-07-19", True),
    ("2026-07-10", "2026-07-10", False),
    ("2026-04-25", "2026-07-25", False),
    ("2026-07-25", None, False),
])
def test_only_the_upcoming_reports_row(scanned_report, upcoming_report, found):
    conn = get_connection()
    try:
        conn.execute("INSERT INTO stock_signals (ticker, next_earnings_date) VALUES ('ZZMOVES', ?)", (upcoming_report,))
        conn.execute(
            "INSERT INTO earnings_volatility (ticker, next_earnings_date, implied_move_pct, past_move_min_pct, past_move_max_pct, past_move_count, move_sessions, last_updated) "
            "VALUES ('ZZMOVES', ?, 6.5, 2.0, 9.0, 4, 1, '2026-07-18 06:00:00')", (scanned_report,),
        )
        conn.commit()
    finally:
        conn.close()

    with patch("db.helpers.earnings_vol_cutoff", return_value=_TODAY):
        moves = get_earnings_moves("ZZMOVES")

    expected = {
        "implied_move_pct": 6.5, "implied_move_reason": None, "past_move_min_pct": 2.0, "past_move_max_pct": 9.0,
        "past_move_count": 4, "move_sessions": 1, "last_updated": "2026-07-18 06:00:00",
    }
    assert moves == (expected if found else None)
