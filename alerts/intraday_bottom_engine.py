import json
import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import time_engine

import numpy as np
import pandas as pd
from config import HISTORICAL_DIR
from db.database import get_connection, get_mutual_fund_tickers, replaying_deferred_write, write_or_defer
from markets.market_pulse_write import upsert_live_price
from markets.market_session_helpers import is_exchange_open, is_quote_settled
from data_sources.yahoo_engine import yahoo_engine
from utils import is_daily_bar_still_forming, safe_ticker_filename

logger = logging.getLogger(__name__)

# GUI name: "Dip Radar — Intraday Bottom Finder". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.

# Score threshold — at or above this, an alert fires and the session is flagged as bottoming.
_BOTTOMING_THRESHOLD = 65
USER_ACTIVATED_BY = "user"
MCP_ACTIVATED_BY = "mcp"
ALERT_PREFIX = "🎯 Dip Radar | "
MCP_ALERT_MARKER = " | MCP monitor"
ALERT_SOURCE = "dip_radar_alert"
ALERT_SOURCE_MCP = "dip_radar_mcp_alert"
_RESULT_COLUMNS = (
    "scan_ts", "current_price", "reversal_score", "is_bottoming", "reasons_json", "rsi", "bb_lower", "vwap", "vwap_lower",
    "vwap_deviation", "vol_climax",
)
_RESULT_UPSERT = """INSERT INTO intraday_monitor_results
   (ticker, scan_ts, current_price, reversal_score, is_bottoming,
    reasons_json, rsi, bb_lower, vwap, vwap_lower, vwap_deviation, vol_climax)
   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
   ON CONFLICT(ticker) DO UPDATE SET
       scan_ts        = excluded.scan_ts,
       current_price  = excluded.current_price,
       reversal_score = excluded.reversal_score,
       is_bottoming   = excluded.is_bottoming,
       reasons_json   = excluded.reasons_json,
       rsi            = excluded.rsi,
       bb_lower       = excluded.bb_lower,
       vwap           = excluded.vwap,
       vwap_lower     = excluded.vwap_lower,
       vwap_deviation = excluded.vwap_deviation,
       vol_climax     = excluded.vol_climax"""
# scan_ts is 'YYYY-MM-DD HH:MM <zone>' in the ticker's own market time, so a text compare orders one ticker's scans.
_RESULT_NEWER_ONLY = " WHERE excluded.scan_ts > intraday_monitor_results.scan_ts"
_prior_session_logged: Dict[str, object] = {}


def alert_ticker(text: str) -> Optional[Tuple[str, str]]:
    """(ticker, started_by) of a stored Dip Radar alert text, started_by 'mcp' when the MCP monitor marker is present, else 'operator'; None when the text is not one."""
    if not (text or "").startswith(ALERT_PREFIX):
        return None
    ticker = text[len(ALERT_PREFIX):].split(" @ ", 1)[0]
    if not ticker or " " in ticker:
        return None
    return ticker, "mcp" if MCP_ALERT_MARKER in text else "operator"


def _is_prior_session(ticker: str, data: pd.DataFrame, exchange: str) -> bool:
    """True when the newest bar falls on an exchange-local date before today's: Yahoo answers with the last session's bars until the new one has traded."""
    newest = data.index[-1]
    newest = newest.tz_localize(timezone.utc) if newest.tzinfo is None else newest
    session_date = newest.tz_convert(time_engine.exchange_tz(exchange)).date()
    today = time_engine.exchange_local_date(exchange)
    if session_date >= today:
        return False
    if _prior_session_logged.get(ticker) != today:
        _prior_session_logged[ticker] = today
        logger.debug("DipRadar: %s newest 1m bar is from %s, before today's session (%s) — not scanned.", ticker, session_date, today)
    return True


def scan_epoch(ticker: str, currency: str, scan_ts: Optional[str]) -> Optional[float]:
    """UTC epoch of a stored scan_ts ('YYYY-MM-DD HH:MM <market tz abbreviation>', the bar time in the ticker's market-local time); None when unparsable."""
    if not scan_ts or scan_ts[16:17] != " ":
        return None
    try:
        local = datetime.strptime(scan_ts[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return time_engine.localize_naive_to_utc(local, time_engine.ticker_exchange(ticker, currency)).timestamp()


def monitor_overview(recent_since_date: str) -> List[dict]:
    """Every running monitor, plus MCP-started stopped or expired ones that expire or fired on/after recent_since_date (YYYY-MM-DD), each with its latest scan and alert state; active ones first."""
    today = datetime.now(timezone.utc).date().isoformat()
    columns = ", ".join(f"r.{c} AS {c}" for c in _RESULT_COLUMNS)
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            f"""SELECT m.ticker, m.date_added, m.expire_date, m.is_active, m.activated_by, a.armed, a.last_fired_utc, {columns}
                FROM intraday_monitors m
                LEFT JOIN intraday_monitor_results r ON r.ticker = m.ticker
                LEFT JOIN alert_state a ON a.engine = 'dip_radar' AND a.ticker = m.ticker
                WHERE (m.is_active = 1 AND m.expire_date >= :today)
                   OR (m.activated_by = :mcp AND (m.expire_date >= :since OR a.last_fired_utc >= :since))""",
            {"today": today, "since": recent_since_date, "mcp": MCP_ACTIVATED_BY},
        ).fetchall()
    finally:
        if conn:
            conn.close()
    overview = []
    for row in rows:
        reasons = json.loads(row["reasons_json"]) if row["reasons_json"] else []
        overview.append({
            "ticker": row["ticker"], "date_added": row["date_added"], "expire_date": row["expire_date"],
            "is_active": bool(row["is_active"]) and row["expire_date"] >= today, "activated_by": row["activated_by"],
            "armed": None if row["armed"] is None else bool(row["armed"]), "last_fired_utc": row["last_fired_utc"],
            "scan_ts": row["scan_ts"], "current_price": row["current_price"], "reversal_score": row["reversal_score"],
            "is_bottoming": None if row["is_bottoming"] is None else bool(row["is_bottoming"]), "reasons": reasons,
            "rsi": row["rsi"], "bb_lower": row["bb_lower"], "vwap": row["vwap"], "vwap_lower": row["vwap_lower"],
            "vwap_deviation": row["vwap_deviation"], "vol_climax": None if row["vol_climax"] is None else bool(row["vol_climax"]),
        })
    return sorted(overview, key=lambda m: (not m["is_active"], m["ticker"]))


class IntradayBottomEngine:
    """Dip Radar: scores intraday capitulation bottoms 0–100 via RSI/BB/VWAP/volume-climax conditions; fires alert at ≥65."""

    def __init__(self):
        from config import load_config
        from db.database import get_connection
        self._get_connection = get_connection
        self.config = load_config()

    def get_active_monitors(self) -> List[str]:
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            rows = conn.execute(
                "SELECT ticker FROM intraday_monitors WHERE is_active = 1 AND expire_date >= ?",
                (today,),
            ).fetchall()
            return [r["ticker"] for r in rows]
        except Exception as e:
            logger.error("DipRadar: failed to fetch active monitors: %s", e)
            return []
        finally:
            if conn:
                conn.close()

    def _persist_result(self, result: dict) -> None:
        params = (
            result["ticker"],
            result["scan_ts"],
            result["current_price"],
            result["reversal_score"],
            1 if result["is_bottoming"] else 0,
            json.dumps(result["reasons"]),
            result.get("rsi"),
            result.get("bb_lower"),
            result.get("vwap"),
            result.get("vwap_lower"),
            result.get("vwap_deviation"),
            1 if result.get("vol_climax") else 0,
        )

        def write() -> None:
            conn = None
            try:
                conn = self._get_connection()
                conn.execute(_RESULT_UPSERT + (_RESULT_NEWER_ONLY if replaying_deferred_write() else ""), params)
                conn.commit()
            finally:
                if conn:
                    conn.close()

        try:
            write_or_defer(f"Dip Radar scan result for {result['ticker']}", write)
        except Exception as e:
            logger.error("DipRadar: failed to persist result for %s: %s", result["ticker"], e)

    def _should_alert(self, ticker: str) -> bool:
        """Returns True if alert_state says this ticker is still armed for a dip alert."""
        conn = None
        try:
            conn = self._get_connection()
            row = conn.execute(
                "SELECT armed FROM alert_state WHERE engine = 'dip_radar' AND ticker = ?",
                (ticker,),
            ).fetchone()
            return row is not None and bool(row["armed"])
        except Exception as e:
            logger.error("DipRadar: alert_state read failed for %s: %s", ticker, e)
            return False
        finally:
            if conn:
                conn.close()

    def _disarm_alert(self, ticker: str) -> None:
        """After firing, disarm so we don't repeat-alert on the same dip."""
        conn = None
        try:
            conn = self._get_connection()
            conn.execute(
                """INSERT INTO alert_state (engine, ticker, armed, last_fired_utc, fire_count, state_date)
                   VALUES ('dip_radar', ?, 0, ?, 1, ?)
                   ON CONFLICT(engine, ticker) DO UPDATE SET
                       armed          = 0,
                       last_fired_utc = excluded.last_fired_utc,
                       fire_count     = alert_state.fire_count + 1,
                       state_date     = excluded.state_date""",
                (ticker, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), datetime.now(timezone.utc).date().isoformat()),
            )
            conn.commit()
        except Exception as e:
            logger.error("DipRadar: failed to disarm alert_state for %s: %s", ticker, e)
        finally:
            if conn:
                conn.close()

    def arm_alert(self, ticker: str) -> None:
        """Arm or re-arm alert_state when user enables monitoring for a ticker."""
        conn = None
        try:
            conn = self._get_connection()
            conn.execute(
                """INSERT INTO alert_state (engine, ticker, armed, state_date)
                   VALUES ('dip_radar', ?, 1, ?)
                   ON CONFLICT(engine, ticker) DO UPDATE SET
                       armed      = 1,
                       state_date = excluded.state_date""",
                (ticker, datetime.now(timezone.utc).date().isoformat()),
            )
            conn.commit()
        except Exception as e:
            logger.error("DipRadar: failed to arm alert_state for %s: %s", ticker, e)
        finally:
            if conn:
                conn.close()

    def monitor_state(self, ticker: str) -> dict:
        """{active, expire_date, activated_by} of one ticker's monitor; active only while unexpired."""
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            row = conn.execute(
                "SELECT is_active, expire_date, activated_by FROM intraday_monitors WHERE ticker = ?", (ticker,)
            ).fetchone()
        finally:
            if conn:
                conn.close()
        if row is None or not row["is_active"] or row["expire_date"] < today:
            return {"active": False, "expire_date": None, "activated_by": None}
        return {"active": True, "expire_date": row["expire_date"], "activated_by": row["activated_by"]}

    def start_monitor(self, ticker: str, expire_date: str, activated_by: str, arm: bool = True, resume: bool = False) -> None:
        """The one write that switches a ticker's monitor on (or moves its expiry); arms its alert unless told not to. A running monitor keeps its start date and last scan, and so does a stopped one with *resume* (the undo of a stop); a new one starts without the previous monitor's scan."""
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            if not resume:
                conn.execute(
                    "DELETE FROM intraday_monitor_results WHERE ticker = ? AND NOT EXISTS "
                    "(SELECT 1 FROM intraday_monitors m WHERE m.ticker = ? AND m.is_active = 1 AND m.expire_date >= ?)",
                    (ticker, ticker, today),
                )
            conn.execute(
                """INSERT INTO intraday_monitors (ticker, date_added, expire_date, is_active, activated_by)
                   VALUES (?, ?, ?, 1, ?)
                   ON CONFLICT(ticker) DO UPDATE SET
                       date_added   = CASE WHEN ? OR (intraday_monitors.is_active = 1 AND intraday_monitors.expire_date >= excluded.date_added)
                                           THEN intraday_monitors.date_added ELSE excluded.date_added END,
                       expire_date  = excluded.expire_date,
                       is_active    = 1,
                       activated_by = excluded.activated_by""",
                (ticker, today, expire_date, activated_by, resume),
            )
            conn.commit()
        finally:
            if conn:
                conn.close()
        if arm:
            self.arm_alert(ticker)

    def stop_monitor(self, ticker: str) -> None:
        conn = None
        try:
            conn = self._get_connection()
            conn.execute("UPDATE intraday_monitors SET is_active = 0 WHERE ticker = ?", (ticker,))
            conn.commit()
        finally:
            if conn:
                conn.close()

    def count_active(self, activated_by: str) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            return conn.execute(
                "SELECT COUNT(*) FROM intraday_monitors WHERE is_active = 1 AND expire_date >= ? AND activated_by = ?",
                (today, activated_by),
            ).fetchone()[0]
        finally:
            if conn:
                conn.close()

    def rearm_continuing(self, exchange: str, activated_by: str) -> None:
        """Re-arms the alert of *activated_by* monitors on *exchange* that run past today, so each can fire again next session."""
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            rows = conn.execute(
                "SELECT m.ticker, s.currency FROM intraday_monitors m LEFT JOIN stock_signals s ON s.ticker = m.ticker "
                "WHERE m.is_active = 1 AND m.expire_date > ? AND m.activated_by = ?",
                (today, activated_by),
            ).fetchall()
        finally:
            if conn:
                conn.close()
        for row in rows:
            if time_engine.ticker_exchange(row["ticker"], row["currency"] or "") == exchange:
                self.arm_alert(row["ticker"])

    @staticmethod
    def _calculate_vwap(df: pd.DataFrame) -> pd.Series:
        typical = (df["High"] + df["Low"] + df["Close"]) / 3
        return (typical * df["Volume"]).cumsum() / df["Volume"].cumsum()

    def analyze_ticker(self, ticker: str, data: Optional[pd.DataFrame] = None, currency: str = "") -> Optional[Dict]:
        try:
            if data is None:
                if ticker in get_mutual_fund_tickers([ticker]):
                    return None
                _result = yahoo_engine.get_intraday([ticker], period="1d", interval="1m")
                data = _result.get(ticker, pd.DataFrame())
            if data.empty or len(data) < 32:
                logger.warning("DipRadar: insufficient 1m data for %s (%d bars)", ticker, len(data))
                return None
            if _is_prior_session(ticker, data, time_engine.ticker_exchange(ticker, currency)):
                return None

            df = data.copy()
            df["VWAP"] = self._calculate_vwap(df)
            df["VWAP_Std"] = df["VWAP"].rolling(window=30).std()
            df["VWAP_Lower"] = df["VWAP"] - (2.5 * df["VWAP_Std"])

            # RSI (14-period, manual for no extra deps)
            delta = df["Close"].diff()
            gain = delta.clip(lower=0).rolling(14).mean()
            loss = (-delta.clip(upper=0)).rolling(14).mean()
            rs = gain / loss.replace(0, np.nan)
            df["RSI"] = 100 - (100 / (1 + rs))

            # Bollinger Bands (20-period, 2.5σ)
            df["BB_Mid"] = df["Close"].rolling(20).mean()
            df["BB_Std"] = df["Close"].rolling(20).std()
            df["BB_Lower"] = df["BB_Mid"] - (2.5 * df["BB_Std"])

            # Volume climax
            df["Vol_SMA"] = df["Volume"].rolling(20).mean()
            df["Vol_Std"] = df["Volume"].rolling(20).std()
            df["Vol_Climax"] = df["Volume"] > (df["Vol_SMA"] + 3 * df["Vol_Std"])

            # Last bar within 2 min is still forming during live hours — use iloc[-2] to avoid partial data.
            try:
                last_ts = df.index[-1]
                now_utc = pd.Timestamp.now(tz=timezone.utc)
                last_ts_utc = last_ts.tz_convert("UTC") if last_ts.tzinfo is not None else last_ts.tz_localize("UTC")
                still_forming = (now_utc - last_ts_utc) < pd.Timedelta(minutes=2)
            except Exception:
                still_forming = True  # safe default during market hours
            candle_idx = -2 if still_forming else -1
            cur = df.iloc[candle_idx]
            prev_close = float(df.iloc[candle_idx - 1]["Close"])

            # Skip if all rolling indicators are NaN — session data is still too short
            if pd.isna(cur["RSI"]) and pd.isna(cur["BB_Lower"]) and pd.isna(cur["VWAP_Lower"]):
                logger.warning("DipRadar: all indicators NaN for %s — insufficient session data", ticker)
                return None

            score = 0
            reasons = []

            rsi_val = float(cur["RSI"]) if not pd.isna(cur["RSI"]) else None
            if rsi_val is not None:
                if rsi_val < 25:
                    score += 30
                    reasons.append(f"Heavily oversold — stock dropped too far, too fast (momentum: {rsi_val:.0f}/100)")
                elif rsi_val < 30:
                    score += 15
                    reasons.append(f"Oversold — strong selling pressure building (momentum: {rsi_val:.0f}/100)")

            close = float(cur["Close"])
            bb_lower = float(cur["BB_Lower"]) if not pd.isna(cur["BB_Lower"]) else None
            if bb_lower is not None and close < bb_lower:
                score += 25
                reasons.append("Price far below its normal range — unusually deep sell-off vs. recent history")

            vwap = float(cur["VWAP"]) if not pd.isna(cur["VWAP"]) else None
            vwap_lower = float(cur["VWAP_Lower"]) if not pd.isna(cur["VWAP_Lower"]) else None
            vwap_dev = (close - vwap) if vwap else None
            if vwap_lower is not None and close < vwap_lower:
                score += 20
                reasons.append("Trading far below today's average price — most buyers today are sitting on losses")

            if bool(cur["Vol_Climax"]) and close < prev_close:
                score += 25
                reasons.append("Panic selling spike — unusually heavy volume on a down move, sellers may be exhausted")

            is_bottoming = score >= _BOTTOMING_THRESHOLD

            try:
                exchange = time_engine.ticker_exchange(ticker, currency)
                mkt_tz = time_engine.exchange_tz(exchange)
                ts = cur.name
                # yfinance returns tz-aware; parquet strips TZ (naive UTC) — localize only if naive.
                if ts.tzinfo is None:
                    ts = ts.tz_localize(timezone.utc)
                ts_local = ts.tz_convert(mkt_tz)
                scan_ts = ts_local.strftime("%Y-%m-%d %H:%M %Z")
            except Exception:
                scan_ts = str(cur.name)

            result = {
                "ticker": ticker,
                "scan_ts": scan_ts,
                "current_price": round(close, 4),
                "reversal_score": score,
                "is_bottoming": is_bottoming,
                "reasons": reasons,
                "rsi": round(rsi_val, 2) if rsi_val is not None else None,
                "bb_lower": round(bb_lower, 4) if bb_lower is not None else None,
                "vwap": round(vwap, 4) if vwap is not None else None,
                "vwap_lower": round(vwap_lower, 4) if vwap_lower is not None else None,
                "vwap_deviation": round(vwap_dev, 4) if vwap_dev is not None else None,
                "vol_climax": bool(cur["Vol_Climax"]),
            }
            self._persist_result(result)

            try:
                safe_ticker = safe_ticker_filename(ticker)
                hist_path = HISTORICAL_DIR / f"{safe_ticker}.parquet" if safe_ticker else None
                if hist_path is not None and hist_path.exists():
                    df_hist = pd.read_parquet(hist_path)
                    df_hist = df_hist[df_hist['Close'].notna()]
                    if not df_hist.empty:
                        last_hist_close = df_hist['Close'].iloc[-1]
                        # A mid-session refresh can leave today's own still-forming bar as the parquet's last row.
                        if is_daily_bar_still_forming(df_hist.index[-1].date(), cur.name.date()) and len(df_hist) >= 2:
                            last_hist_close = df_hist['Close'].iloc[-2]
                        upsert_live_price(ticker, ticker, close, float(last_hist_close))
            except Exception:
                logger.warning("DipRadar: failed to share live price for %s", ticker, exc_info=True)

            return result

        except Exception as e:
            logger.error("DipRadar: analysis failed for %s: %s", ticker, e)
            return None

    def _log_notification(self, msg_type: str, msg_text: str) -> None:
        from db.database import log_notification
        log_notification(msg_type, msg_text)

    @staticmethod
    def _mcp_marker(ticker: str) -> str:
        """' | MCP monitor (<connection>)' from the credential on the ticker's start row, else ' | MCP monitor'."""
        from db.mcp_write_log import dip_radar_start
        from mcp_server import keys

        start = dip_radar_start(ticker, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        if start is None or start["credential_kind"] not in ("key", "oauth"):
            return MCP_ALERT_MARKER
        credential = (start["credential_kind"], start["credential_id"])
        return f"{MCP_ALERT_MARKER} ({keys.connection_labels([credential])[credential]})"

    def _fire_alert(self, result: dict) -> None:
        from notifications.notification_engine import notify
        ticker = result["ticker"]
        price = result["current_price"]
        score = result["reversal_score"]
        reasons = result["reasons"]

        try:
            mcp = self.monitor_state(ticker)["activated_by"] == MCP_ACTIVATED_BY
        except Exception:
            logger.warning("DipRadar: monitor lookup failed for %s; sending as a user-started alert", ticker, exc_info=True)
            mcp = False
        summary = f"{ALERT_PREFIX}{ticker} @ {price} | Score: {score}/100"
        detail = " | ".join(reasons) if reasons else "Multiple conditions met"
        marker = ""
        if mcp:
            try:
                marker = self._mcp_marker(ticker)
            except Exception:
                logger.warning("DipRadar: MCP connection lookup failed for %s", ticker, exc_info=True)
                marker = MCP_ALERT_MARKER
        nextcloud_msg = f"{summary}\n" + (f"{marker.lstrip(' |')}\n" if marker else "") + "\n".join(f"• {r}" for r in reasons)
        notify(ALERT_SOURCE_MCP if mcp else ALERT_SOURCE, "DipRadar", f"{summary}{marker} — {detail}", nextcloud_text=nextcloud_msg)

        self._disarm_alert(ticker)

    def _get_currency_map(self, tickers: List[str]) -> dict:
        """Batch-fetch currency from stock_signals so ticker_exchange() can resolve plain US tickers correctly."""
        if not tickers:
            return {}
        conn = None
        try:
            conn = self._get_connection()
            placeholders = ",".join("?" * len(tickers))
            rows = conn.execute(
                f"SELECT ticker, currency FROM stock_signals WHERE ticker IN ({placeholders})",
                tickers,
            ).fetchall()
            return {r["ticker"]: r["currency"] for r in rows}
        except Exception as e:
            logger.error("DipRadar: currency lookup failed: %s", e)
            return {}
        finally:
            if conn:
                conn.close()

    def run_scan(self) -> List[Dict]:
        tickers = self.get_active_monitors()
        if not tickers:
            return []

        currency_map = self._get_currency_map(tickers)

        open_tickers = []
        for ticker in tickers:
            currency = currency_map.get(ticker, "")
            exchange = time_engine.ticker_exchange(ticker, currency)
            if not is_exchange_open(exchange):
                logger.debug("DipRadar: %s — %s market closed, skipping.", ticker, exchange)
            elif not is_quote_settled(exchange):
                logger.debug("DipRadar: %s — %s quote not yet settled since open, skipping.", ticker, exchange)
            else:
                open_tickers.append(ticker)

        if not open_tickers:
            return []

        mutual_funds = get_mutual_fund_tickers(open_tickers)
        fetch_tickers = [t for t in open_tickers if t not in mutual_funds]

        # Batch-fetch 1m data for all open tickers in one yfinance call to avoid per-ticker rate limits
        batch_data: dict = {}
        if fetch_tickers:
            try:
                batch_data = yahoo_engine.get_intraday(fetch_tickers, period="1d", interval="1m")
            except Exception as e:
                logger.error("DipRadar: batch 1m fetch failed: %s", e)

        hits = []
        for ticker in open_tickers:
            df = batch_data.get(ticker)
            result = self.analyze_ticker(ticker, data=df, currency=currency_map.get(ticker, ""))
            if result and result["is_bottoming"]:
                if self._should_alert(ticker):
                    self._fire_alert(result)
                hits.append(result)
        return hits

    def deactivate_all_today(self) -> None:
        """Deactivate monitors whose monitoring period has ended (expire_date <= today)."""
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            conn.execute(
                "UPDATE intraday_monitors SET is_active = 0 WHERE is_active = 1 AND expire_date <= ?",
                (today,),
            )
            conn.commit()
            self._log_notification("DipRadar", "Session ended — expired Dip Radar monitors deactivated.")
        except Exception as e:
            logger.error("DipRadar: failed to deactivate monitors: %s", e)
        finally:
            if conn:
                conn.close()

    def deactivate_exchange_today(self, exchange: str) -> None:
        """Deactivate monitors for *exchange* whose monitoring period ends today, leaving multi-day monitors running."""
        today = datetime.now(timezone.utc).date().isoformat()
        conn = None
        try:
            conn = self._get_connection()
            rows = conn.execute(
                "SELECT ticker FROM intraday_monitors WHERE is_active = 1 AND expire_date <= ?",
                (today,),
            ).fetchall()
            tickers = [r["ticker"] for r in rows]
            if not tickers:
                return
            placeholders = ",".join("?" * len(tickers))
            currency_rows = conn.execute(
                f"SELECT ticker, currency FROM stock_signals WHERE ticker IN ({placeholders})",
                tickers,
            ).fetchall()
            currency_map = {r["ticker"]: r["currency"] for r in currency_rows}
            to_deactivate = [t for t in tickers
                             if time_engine.ticker_exchange(t, currency_map.get(t, "")) == exchange]
            if not to_deactivate:
                return
            placeholders = ",".join("?" * len(to_deactivate))
            conn.execute(
                f"UPDATE intraday_monitors SET is_active = 0 WHERE ticker IN ({placeholders})",
                to_deactivate,
            )
            conn.commit()
            self._log_notification(
                "DipRadar",
                f"{exchange} session ended — {len(to_deactivate)} Dip Radar monitor(s) completed.",
            )
        except Exception as e:
            logger.error("DipRadar: failed to deactivate %s monitors: %s", exchange, e)
        finally:
            if conn:
                conn.close()
