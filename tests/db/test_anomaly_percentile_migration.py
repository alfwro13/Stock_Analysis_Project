"""One-time migrations of the Anomaly Score to a percentile and of the unused market stress model file."""
from datetime import date, timedelta

import pytest

from db import schema as db_schema
from db.database import get_connection

pytestmark = pytest.mark.restore_tables("quant_signals", "data_migrations")

_DAYS = [(date(2030, 1, 1) + timedelta(days=i)).isoformat() for i in range(70)]


def _migrate_twice(conn, name):
    conn.execute("DELETE FROM data_migrations WHERE name = ?", (name,))
    conn.commit()
    db_schema.migrate_db(conn, conn.cursor())
    yield
    db_schema.migrate_db(conn, conn.cursor())
    yield


def test_stored_scores_become_percentiles_of_earlier_days_once():
    # Old-scale scores with ties: 0.5 repeats, so an equal earlier day never counts as lower.
    scores = [0.5] * 60 + [0.5, 0.9, 0.7, 0.1, 0.9, 0.6, 0.5, 1.0, 0.0, 0.8]
    conn = get_connection()
    try:
        conn.executemany(
            "INSERT INTO quant_signals (ticker, date, anomaly_score) VALUES (?, ?, ?)",
            [(t, d, s) for t in ("ZZMIGA", "ZZMIGB") for d, s in zip(_DAYS, scores)],
        )
        conn.execute("INSERT INTO quant_signals (ticker, date) VALUES ('ZZMIGA', '2029-12-31')")

        def read():
            return [r[0] for r in conn.execute("SELECT anomaly_score FROM quant_signals WHERE ticker = 'ZZMIGA' ORDER BY date")]

        runs = _migrate_twice(conn, "anomaly_score_percentiles")
        next(runs)
        expected = [None] * 61 + [sum(e < s for e in scores[:i]) / i for i, s in enumerate(scores) if i >= 60]
        assert read() == expected
        assert expected[61] == 0.0 and expected[62] == pytest.approx(61 / 61)
        next(runs)
        assert read() == expected
        assert conn.execute("SELECT COUNT(*) FROM data_migrations WHERE name = 'anomaly_score_percentiles'").fetchone()[0] == 1
    finally:
        conn.close()


def test_the_market_stress_model_file_is_removed():
    db_schema.HISTORICAL_DIR.mkdir(parents=True, exist_ok=True)
    model = db_schema.HISTORICAL_DIR / "market_stress_if.joblib"
    marker = model.with_name(f"{model.name}.sklearn-version")
    model.write_bytes(b"x")
    marker.write_text("1.0")
    conn = get_connection()
    try:
        runs = _migrate_twice(conn, "market_stress_model_removed")
        next(runs)
        assert not model.exists() and not marker.exists()
    finally:
        conn.close()
