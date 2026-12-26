"""The one-time migrations that rename the stored score labels and clear the Earnings Edge Score figures."""
import pytest

import db.database as _db_module
import db.schema as _db_schema

pytestmark = pytest.mark.restore_tables(
    "stock_signals", "quant_signals", "score_history", "earnings_volatility", "earnings_volatility_history", "data_provenance", "data_migrations",
)

_LABELS = {
    "STRONG BUY": "HIGH TECHNICAL SCORE",
    "BULLISH / HOLD": "MODERATE TECHNICAL SCORE",
    "NEUTRAL": "LOW TECHNICAL SCORE",
    "BEARISH / CAUTION": "NEGATIVE TECHNICAL SCORE",
    "STRONG SELL": "NEGATIVE TECHNICAL SCORE",
    "TOXIC / AVOID": "NEGATIVE TECHNICAL SCORE",
    "INSUFFICIENT DATA": "INSUFFICIENT DATA",
    None: None,
}
_TICKERS = {label: f"ZZLBL{index}" for index, label in enumerate(_LABELS)}
_DAY = "2025-03-03"


def _migrate(conn, *unmarked):
    for name in unmarked:
        conn.execute("DELETE FROM data_migrations WHERE name = ?", (name,))
    conn.commit()
    _db_schema.migrate_db(conn, conn.cursor())


def _stored(conn, table, columns):
    rows = conn.execute(f"SELECT {columns} FROM {table} WHERE ticker LIKE 'ZZLBL%' ORDER BY ticker").fetchall()
    return [tuple(row) for row in rows]


def test_converts_every_old_label_and_keeps_the_rest_of_each_row():
    tables = (
        ("score_history", "signal", "ticker, date, score, close_price"),
        ("quant_signals", "overall_signal", "ticker, date, composite_score, close_price"),
        ("stock_signals", "overall_signal", "ticker, composite_score, current_price"),
    )
    conn = _db_module.get_connection()
    try:
        for label, ticker in _TICKERS.items():
            if label is not None:  # score_history.signal is NOT NULL
                conn.execute("INSERT INTO score_history (ticker, date, score, close_price, signal) VALUES (?, ?, 33, 10.5, ?)", (ticker, _DAY, label))
            conn.execute("INSERT INTO quant_signals (ticker, date, composite_score, close_price, overall_signal) VALUES (?, ?, 33, 10.5, ?)", (ticker, _DAY, label))
            conn.execute("INSERT INTO stock_signals (ticker, composite_score, current_price, overall_signal) VALUES (?, 33, 10.5, ?)", (ticker, label))
        conn.commit()
        before = {table: _stored(conn, table, columns) for table, _, columns in tables}
        counts = {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table, _, _ in tables}

        _migrate(conn, "quant_score_band_labels")

        for table, signal, columns in tables:
            expected = {ticker: _LABELS[label] for label, ticker in _TICKERS.items() if label is not None or table != "score_history"}
            assert dict(_stored(conn, table, f"ticker, {signal}")) == expected, table
            assert _stored(conn, table, columns) == before[table], table
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == counts[table], table

        conn.execute("UPDATE stock_signals SET overall_signal = 'NEUTRAL' WHERE ticker = 'ZZLBL0'")
        _migrate(conn)
        assert conn.execute("SELECT overall_signal FROM stock_signals WHERE ticker = 'ZZLBL0'").fetchone()[0] == "NEUTRAL"
    finally:
        conn.close()


def test_clears_edge_scores_and_implied_moves_once_and_keeps_the_drift():
    conn = _db_module.get_connection()
    try:
        conn.execute(
            "INSERT INTO earnings_volatility (ticker, next_earnings_date, implied_move_pct, historical_avg_move_pct, edge_score, options_volume, drift_avg_pct_5d) "
            "VALUES ('ZZEDGE', ?, 6.0, 4.0, -2.0, 500, 1.5)", (_DAY,),
        )
        conn.execute("INSERT INTO earnings_volatility_history (ticker, scan_date, edge_score, drift_avg_pct_5d) VALUES ('ZZEDGE', ?, -2.0, 1.5)", (_DAY,))
        for field in ("implied_move_pct", "options_volume"):
            conn.execute("INSERT INTO data_provenance (dataset, key, field, source, fetched_at) VALUES ('options_chain', 'ZZEDGE', ?, 'finviz', '2025-03-03 00:00:00')", (field,))

        _migrate(conn, "earnings_edge_score_cleared")

        row = conn.execute("SELECT * FROM earnings_volatility WHERE ticker = 'ZZEDGE'").fetchone()
        assert [row[c] for c in ("implied_move_pct", "historical_avg_move_pct", "edge_score", "options_volume")] == [None] * 4
        assert (row["implied_move_reason"], row["drift_avg_pct_5d"]) == ("pending", 1.5)
        history = conn.execute("SELECT edge_score, drift_avg_pct_5d FROM earnings_volatility_history WHERE ticker = 'ZZEDGE'").fetchone()
        assert tuple(history) == (None, 1.5)
        assert conn.execute("SELECT COUNT(*) FROM data_provenance WHERE key = 'ZZEDGE'").fetchone()[0] == 0

        conn.execute("UPDATE earnings_volatility SET implied_move_pct = 7.2, implied_move_reason = NULL WHERE ticker = 'ZZEDGE'")
        _migrate(conn)
        assert tuple(conn.execute("SELECT implied_move_pct, implied_move_reason FROM earnings_volatility WHERE ticker = 'ZZEDGE'").fetchone()) == (7.2, None)
    finally:
        conn.close()
