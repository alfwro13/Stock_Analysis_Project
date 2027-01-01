"""SQL accessors for figure_gaps: one row per figure, source, version and group of companies at each weekly measurement."""
from db.database import get_connection


def save(measured_on: str, rows: list[tuple]) -> None:
    """(figure, source, version, companies, n, typical, p90, over) rows; a second run on the same day replaces the first."""
    conn = None
    try:
        conn = get_connection()
        conn.execute("DELETE FROM figure_gaps WHERE measured_on = ?", (measured_on,))
        conn.executemany("INSERT INTO figure_gaps (measured_on, figure, source, version, companies, n, typical, p90, over) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [(measured_on, *row[:-1], int(row[-1])) for row in rows])
        conn.commit()
    finally:
        if conn:
            conn.close()


def over_at_last_measurement(before: str) -> set[tuple]:
    """(figure, source, version, companies) further from Yahoo than recorded at the newest measurement before that day."""
    conn = None
    try:
        conn = get_connection()
        return {tuple(row) for row in conn.execute(
            "SELECT figure, source, version, companies FROM figure_gaps WHERE over = 1 AND measured_on = (SELECT MAX(measured_on) FROM figure_gaps WHERE measured_on < ?)", (before,))}
    finally:
        if conn:
            conn.close()


def newest_check_values() -> list[dict]:
    """{source, field, value, yahoo_value} of the newest finished Data Source Check run, without the pairs that could not be compared."""
    conn = None
    try:
        conn = get_connection()
        return [dict(row) for row in conn.execute(
            "SELECT source, field, value, yahoo_value FROM data_source_checks WHERE verdict != 'not_compared' "
            "AND run_id = (SELECT MAX(run_id) FROM data_source_check_runs WHERE finished_at IS NOT NULL)")]
    finally:
        if conn:
            conn.close()
