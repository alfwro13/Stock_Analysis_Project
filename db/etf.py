import json
import logging
from datetime import datetime
from typing import Optional

from db.database import get_connection
from utils import is_valid_ticker

logger = logging.getLogger(__name__)


def get_etf_predictor_configs(include_deleted: bool = False) -> list:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if include_deleted:
            cursor.execute("SELECT * FROM etf_predictor_configs ORDER BY created_at")
        else:
            cursor.execute(
                "SELECT * FROM etf_predictor_configs WHERE deleted_at IS NULL ORDER BY created_at"
            )
        rows = []
        for row in cursor.fetchall():
            r = dict(row)
            try:
                r["constituents"] = json.loads(r["constituents"])
            except Exception:
                r["constituents"] = []
            rows.append(r)
        return rows
    except Exception as e:
        logger.error("Failed to get ETF predictor configs: %s", e)
        return []
    finally:
        if conn:
            conn.close()


def get_etf_predictor_config_by_ticker(ticker: str) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id FROM etf_predictor_configs WHERE etf_ticker = ? AND deleted_at IS NULL "
            "ORDER BY created_at LIMIT 1",
            (ticker,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    except Exception as e:
        logger.error("Failed to get ETF predictor config for ticker %s: %s", ticker, e)
        return None
    finally:
        if conn:
            conn.close()


def get_etf_predictor_config(config_id: int) -> Optional[dict]:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM etf_predictor_configs WHERE id = ? AND deleted_at IS NULL",
            (config_id,)
        )
        row = cursor.fetchone()
        if row is None:
            return None
        r = dict(row)
        try:
            r["constituents"] = json.loads(r["constituents"])
        except Exception:
            r["constituents"] = []
        return r
    except Exception as e:
        logger.error("Failed to get ETF predictor config %s: %s", config_id, e)
        return None
    finally:
        if conn:
            conn.close()


def _invalid_etf_tickers(etf_ticker: Optional[str], constituents: Optional[list]) -> bool:
    tickers = ([etf_ticker] if etf_ticker is not None else []) + [c.get("ticker") for c in constituents or []]
    return not all(is_valid_ticker(t) for t in tickers)


def create_etf_predictor_config(
    name: str,
    etf_ticker: str,
    constituents: list,
    enabled: bool = True,
    auto_schedule: bool = False,
    pre_run_time: str = "13:30",
    post_run_time: str = "22:00",
) -> Optional[int]:
    if _invalid_etf_tickers(etf_ticker, constituents):
        logger.error("Refused ETF predictor config %r: invalid ticker", name)
        return None
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO etf_predictor_configs
                   (name, etf_ticker, constituents, enabled, auto_schedule, pre_run_time, post_run_time)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (name, etf_ticker, json.dumps(constituents),
             1 if enabled else 0, 1 if auto_schedule else 0,
             pre_run_time, post_run_time)
        )
        conn.commit()
        return cursor.lastrowid
    except Exception as e:
        logger.error("Failed to create ETF predictor config: %s", e)
        return None
    finally:
        if conn:
            conn.close()


_ALLOWED_ETF_CONFIG_COLUMNS = frozenset({
    "name", "etf_ticker", "constituents", "enabled", "auto_schedule",
    "pre_run_time", "post_run_time",
})


def update_etf_predictor_config(config_id: int, **fields) -> bool:
    if not fields:
        return True
    unknown = set(fields) - _ALLOWED_ETF_CONFIG_COLUMNS
    if unknown:
        logger.error("update_etf_predictor_config: unknown column(s) rejected: %s", unknown)
        return False
    if _invalid_etf_tickers(fields.get("etf_ticker"), fields.get("constituents")):
        logger.error("Refused update of ETF predictor config %s: invalid ticker", config_id)
        return False
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        if "constituents" in fields:
            fields["constituents"] = json.dumps(fields["constituents"])
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        if "auto_schedule" in fields:
            fields["auto_schedule"] = 1 if fields["auto_schedule"] else 0
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [config_id]
        cursor.execute(
            f"UPDATE etf_predictor_configs SET {set_clause} WHERE id = ? AND deleted_at IS NULL",
            values
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to update ETF predictor config %s: %s", config_id, e)
        return False
    finally:
        if conn:
            conn.close()


def soft_delete_etf_predictor_config(config_id: int) -> bool:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE etf_predictor_configs SET deleted_at = datetime('now') WHERE id = ? AND deleted_at IS NULL",
            (config_id,)
        )
        conn.commit()
        return cursor.rowcount > 0
    except Exception as e:
        logger.error("Failed to soft-delete ETF predictor config %s: %s", config_id, e)
        return False
    finally:
        if conn:
            conn.close()


def get_etf_forecast_time(config_id: int, target_date: str) -> Optional[datetime]:
    """When the stored next-open forecast for target_date was made (naive UTC), or None."""
    conn = None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT run_at FROM etf_predictor_predictions WHERE config_id = ? AND target_date = ? AND prediction_type = 'next_open'",
            (config_id, target_date),
        ).fetchone()
        return datetime.strptime(row["run_at"], "%Y-%m-%d %H:%M UTC") if row else None
    finally:
        if conn:
            conn.close()


def log_etf_prediction(config_id: int, result: dict) -> None:
    """The last next-open forecast before the open replaces earlier ones; of the intraday impact forecasts the day's first one stays."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        reg = result.get("regression_engine") or {}
        hold = result.get("holdings_engine") or {}
        # prediction_type computed in run_prediction (knows both exchanges); fall back to signal heuristic
        prediction_type = result.get("prediction_type") or (
            "us_open_impact"
            if result.get("signal_source", "") in ("intraday_premarket", "intraday_live")
            else "next_open"
        )
        run_at = result.get("as_of_utc", "")
        cursor.execute(
            """INSERT INTO etf_predictor_predictions (
                   config_id, run_at, prediction_date, target_date, prediction_type,
                   predicted_price, predicted_change_pct, last_etf_close,
                   holdings_predicted_price, regression_predicted_price,
                   bias_corrected_price, bias_corrected_change_pct,
                   blended_price, blended_change_pct,
                   signal_source, data_source, fx_rate, r_squared, constituent_snapshot
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(config_id, target_date, prediction_type) DO UPDATE SET
                   run_at = excluded.run_at, prediction_date = excluded.prediction_date,
                   predicted_price = excluded.predicted_price, predicted_change_pct = excluded.predicted_change_pct,
                   last_etf_close = excluded.last_etf_close,
                   holdings_predicted_price = excluded.holdings_predicted_price,
                   regression_predicted_price = excluded.regression_predicted_price,
                   bias_corrected_price = excluded.bias_corrected_price, bias_corrected_change_pct = excluded.bias_corrected_change_pct,
                   blended_price = excluded.blended_price, blended_change_pct = excluded.blended_change_pct,
                   signal_source = excluded.signal_source, data_source = excluded.data_source, fx_rate = excluded.fx_rate,
                   r_squared = excluded.r_squared, constituent_snapshot = excluded.constituent_snapshot, wrong_base = 0
               WHERE prediction_type = 'next_open' AND actual_open IS NULL""",
            (
                config_id,
                run_at,
                run_at[:10] if run_at else "",
                result.get("next_open_date"),
                prediction_type,
                result.get("predicted_price"),
                result.get("predicted_change_pct"),
                result.get("last_etf_close"),
                hold.get("predicted_price"),
                reg.get("predicted_price"),
                result.get("bias_corrected_price"),
                result.get("bias_corrected_change_pct"),
                result.get("blended_price"),
                result.get("blended_change_pct"),
                result.get("signal_source"),
                result.get("data_source"),
                result.get("fx_rate"),
                reg.get("r_squared"),
                result.get("constituent_snapshot"),
            )
        )
        conn.commit()
    except Exception as e:
        logger.error("Failed to log ETF prediction for config %s: %s", config_id, e, exc_info=True)
        raise
    finally:
        if conn:
            conn.close()


def fill_etf_actual(
    config_id: int,
    target_date: str,
    actual_price: float,
    prediction_type: str = "next_open",
) -> None:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT predicted_price, last_etf_close FROM etf_predictor_predictions
               WHERE config_id = ? AND target_date = ? AND prediction_type = ?
                 AND actual_open IS NULL""",
            (config_id, target_date, prediction_type)
        )
        row = cursor.fetchone()
        if row is None:
            return
        predicted = row["predicted_price"]
        last_close = row["last_etf_close"]
        absolute_error = round(abs(predicted - actual_price), 4) if predicted is not None else None
        pct_error = round(abs(predicted - actual_price) / actual_price * 100, 4) if predicted and actual_price else None
        actual_change_pct = round((actual_price - last_close) / last_close * 100, 4) if last_close else None
        predicted_change_sign = predicted - last_close if predicted and last_close else None
        actual_change_sign = actual_price - last_close if last_close else None
        direction_correct = None
        if predicted_change_sign is not None and actual_change_sign is not None:
            direction_correct = 1 if (predicted_change_sign >= 0) == (actual_change_sign >= 0) else 0
        cursor.execute(
            """UPDATE etf_predictor_predictions SET
                   actual_open = ?, actual_change_pct = ?,
                   absolute_error = ?, pct_error = ?, direction_correct = ?
               WHERE config_id = ? AND target_date = ? AND prediction_type = ?""",
            (actual_price, actual_change_pct, absolute_error, pct_error, direction_correct,
             config_id, target_date, prediction_type)
        )
        conn.commit()
    except Exception as e:
        logger.error("Failed to fill ETF actual for config %s, %s (%s): %s",
                     config_id, target_date, prediction_type, e)
    finally:
        if conn:
            conn.close()


def get_recent_prediction_errors(config_id: int, prediction_type: str, limit: int = 10) -> list:
    """Resolved predictions only, most recent first — feeds bias-correction and engine-blend weighting."""
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute(
            """SELECT predicted_change_pct, actual_change_pct, holdings_predicted_price,
                      regression_predicted_price, last_etf_close, actual_open
               FROM etf_predictor_predictions
               WHERE config_id = ? AND prediction_type = ? AND actual_open IS NOT NULL AND wrong_base = 0
               ORDER BY target_date DESC LIMIT ?""",
            (config_id, prediction_type, limit)
        )
        return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logger.error("Failed to get recent prediction errors for config %s (%s): %s",
                     config_id, prediction_type, e)
        return []
    finally:
        if conn:
            conn.close()


def _variant_summary(rows: list, price_col: str) -> dict:
    """Direction accuracy / MAE / MAPE for an alternate predicted-price column, derived from already-fetched rows."""
    directions, abs_errors, pct_errors = [], [], []
    for r in rows:
        if r["wrong_base"]:
            continue
        pred = r.get(price_col)
        actual = r.get("actual_open")
        last_close = r.get("last_etf_close")
        if pred is None or actual is None or not last_close:
            continue
        abs_err = abs(pred - actual)
        abs_errors.append(abs_err)
        if actual:
            pct_errors.append(abs_err / actual * 100)
        directions.append(1 if (pred - last_close >= 0) == (actual - last_close >= 0) else 0)
    return {
        "resolved_count": len(directions),
        "direction_accuracy_pct": round(sum(directions) / len(directions) * 100, 1) if directions else None,
        "mae": round(sum(abs_errors) / len(abs_errors), 4) if abs_errors else None,
        "mape_pct": round(sum(pct_errors) / len(pct_errors), 2) if pct_errors else None,
    }


def get_etf_accuracy(config_id: int) -> dict:
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        def _type_stats(ptype: str) -> dict:
            cursor.execute(
                """SELECT * FROM etf_predictor_predictions
                   WHERE config_id = ? AND prediction_type = ?
                   ORDER BY target_date DESC LIMIT 60""",
                (config_id, ptype)
            )
            rows = [dict(r) for r in cursor.fetchall()]
            cursor.execute(
                """SELECT COUNT(*) as total,
                          (SELECT COUNT(*) FROM etf_predictor_predictions WHERE config_id = ? AND prediction_type = ? AND wrong_base = 1) as wrong_base,
                          SUM(CASE WHEN actual_open IS NOT NULL THEN 1 ELSE 0 END) as resolved,
                          AVG(CASE WHEN direction_correct IS NOT NULL THEN direction_correct END) as dir_acc,
                          AVG(CASE WHEN absolute_error IS NOT NULL THEN absolute_error END) as mae,
                          AVG(CASE WHEN pct_error IS NOT NULL THEN pct_error END) as mape
                   FROM etf_predictor_predictions WHERE config_id = ? AND prediction_type = ? AND wrong_base = 0""",
                (config_id, ptype, config_id, ptype)
            )
            agg = dict(cursor.fetchone())

            def _window_dir(n: int) -> Optional[float]:
                cursor.execute(
                    """SELECT AVG(direction_correct) FROM (
                           SELECT direction_correct FROM etf_predictor_predictions
                           WHERE config_id = ? AND prediction_type = ? AND direction_correct IS NOT NULL AND wrong_base = 0
                           ORDER BY target_date DESC LIMIT ?
                       )""",
                    (config_id, ptype, n)
                )
                val = cursor.fetchone()[0]
                return round(val * 100, 1) if val is not None else None

            return {
                "rows": rows,
                "summary": {
                    "total_predictions": agg["total"] or 0,
                    "wrong_base_count": agg["wrong_base"],
                    "resolved_count": agg["resolved"] or 0,
                    "direction_accuracy_pct": round(agg["dir_acc"] * 100, 1) if agg["dir_acc"] is not None else None,
                    "mae": round(agg["mae"], 4) if agg["mae"] is not None else None,
                    "mape_pct": round(agg["mape"], 2) if agg["mape"] is not None else None,
                    "last_10_direction_pct": _window_dir(10),
                    "last_30_direction_pct": _window_dir(30),
                    "bias_corrected": _variant_summary(rows, "bias_corrected_price"),
                    "blended": _variant_summary(rows, "blended_price"),
                },
            }

        return {
            "next_open": _type_stats("next_open"),
            "us_open_impact": _type_stats("us_open_impact"),
        }
    except Exception as e:
        logger.error("Failed to get ETF accuracy for config %s: %s", config_id, e)
        def _empty():
            empty_variant = {"resolved_count": 0, "direction_accuracy_pct": None, "mae": None, "mape_pct": None}
            return {"rows": [], "summary": {
                "total_predictions": 0, "wrong_base_count": 0, "resolved_count": 0,
                "direction_accuracy_pct": None, "mae": None, "mape_pct": None,
                "last_10_direction_pct": None, "last_30_direction_pct": None,
                "bias_corrected": empty_variant, "blended": empty_variant,
            }}
        return {"next_open": _empty(), "us_open_impact": _empty()}
    finally:
        if conn:
            conn.close()
