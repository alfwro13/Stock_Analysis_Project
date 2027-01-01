# GUI name: "Market Reports". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Any, Optional
from constants import FUNDAMENTALS_MAX_AGE_DAYS
from db.database import get_connection
import time_engine
from data_sources import outage
from db.helpers import apply_report_liquidity_floor, ml_fresh_since, report_quant_fresh_since, var_fresh_since, sentiment_fresh_since
from utils import normalize_currency_bucket, upcoming_iso_date, utc_today_iso
from helpers.fundamentals_helpers import (
    compute_quality_grade, get_earnings_days,
    QUALITY_COMPOUNDER_MIN_ROE, QUALITY_COMPOUNDER_MAX_DEBT_TO_EQUITY, QUALITY_COMPOUNDER_MIN_MARGIN,
    QUALITY_COMPOUNDER_MIN_GROWTH, QUALITY_COMPOUNDER_MIN_CURRENT_RATIO, QUALITY_COMPOUNDER_MIN_SCORE,
    QUALITY_COMPOUNDER_MIN_PE, QUALITY_COMPOUNDER_MAX_PE,
    QUALITY_ON_SALE_MAX_PRICE_VS_52W_LOW, QUALITY_ON_SALE_MIN_ROE, QUALITY_ON_SALE_MAX_DEBT_TO_EQUITY,
    QUALITY_ON_SALE_MIN_MARGIN, QUALITY_ON_SALE_MAX_PE, QUALITY_ON_SALE_MIN_SCORE,
    GARP_MAX_PEG, GARP_MIN_GROWTH, GARP_MIN_ROE, GARP_MIN_FORWARD_PE, GARP_MAX_FORWARD_PE, GARP_MIN_MARKET_CAP,
    MEAN_REVERSION_DEFAULT_MAX_RSI, DIVIDEND_HARVEST_DEFAULT_MIN_YIELD, DIVIDEND_HARVEST_DEFAULT_MIN_SCORE,
)

logger = logging.getLogger(__name__)

_quant_signals_marked_at = None


REPORT_MAX_ROWS = 500  # a reader that filters the rows itself (the MCP scope argument) passes max_rows=None


def exchange_label_sql(ticker_column: str) -> str:
    """The exchange label every report shows (market_universe `m` before asset_profiles `p`, Yahoo codes named); SQL needs both aliases joined."""
    return f"""CASE
                WHEN UPPER(COALESCE(m.exchange, p.exchange)) = 'NMS' THEN 'NASDAQ'
                WHEN UPPER(COALESCE(m.exchange, p.exchange)) = 'NYQ' THEN 'NYSE/AMEX'
                WHEN COALESCE(m.exchange, p.exchange) IS NOT NULL THEN UPPER(COALESCE(m.exchange, p.exchange))
                WHEN UPPER({ticker_column}) LIKE '%.L' THEN 'LSE'
                ELSE 'US'
            END"""


def quote_currency_sql(ticker_column: str) -> str:
    """The quote currency (asset_profiles `p` before stock_signals `s`; SQL needs both aliases joined); unknown is USD only for a ticker without a dot, so a non-US listing never counts as US dollars."""
    return f"COALESCE(p.currency, s.currency, CASE WHEN {ticker_column} NOT LIKE '%.%' THEN 'USD' END)"


def get_listing_labels(tickers: List[str]) -> Dict[str, Dict[str, Any]]:
    """{ticker: {company_name, sector, currency, exchange}} for tickers with a stock_signals row: the quote currency as stored (GBp stays pence) and the report exchange label."""
    if not tickers:
        return {}
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"""
            SELECT s.ticker, s.company_name, s.sector, s.currency, {exchange_label_sql('s.ticker')} AS exchange
            FROM stock_signals s
            LEFT JOIN market_universe m ON s.ticker = m.ticker
            LEFT JOIN asset_profiles p ON s.ticker = p.ticker
            WHERE s.ticker IN ({placeholders})
            """,
            tickers,
        ).fetchall()
        return {r["ticker"]: {"company_name": r["company_name"] or None, "sector": r["sector"] or None, "currency": r["currency"], "exchange": r["exchange"]} for r in rows}
    finally:
        if conn:
            conn.close()


def mark_quant_signals_written() -> None:
    """Called by Repair Data and the price scale repair, whose quant_signals writes move no job run time in a report cache key."""
    global _quant_signals_marked_at
    _quant_signals_marked_at = time.monotonic_ns()


def report_data_stamp() -> tuple:
    """Newest write time of each table the screener and reports read beside quant_signals (which has no date index, so its jobs' run times and the last write marked by mark_quant_signals_written() stand in for it): a change means cached report results are out of date."""
    conn = None
    try:
        conn = get_connection()
        return tuple(conn.execute(
            "SELECT (SELECT MAX(last_updated) FROM stock_signals), (SELECT MAX(computed_at) FROM reverse_dcf), "
            "(SELECT MAX(last_updated) FROM market_universe), (SELECT MAX(market_cap_at) FROM market_universe), (SELECT MAX(last_verified_date) FROM asset_profiles)"
        ).fetchone()) + (_quant_signals_marked_at,)
    finally:
        if conn:
            conn.close()


def get_screener_rows(freetrade_only: bool = False) -> List[Dict[str, Any]]:
    """The Market Screener dataset: the newest quant_signals row of every universe ticker scored within REPORT_QUANT_MAX_AGE_TRADING_DAYS (a sentiment-only row has no price and is left out), with its latest VaR up to VAR_MAX_AGE_DAYS old, fundamentals, quality grade and days to earnings."""
    conn = None
    try:
        conn = get_connection()
        query = f"""
        WITH latest_quant AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE date >= ?
            GROUP BY ticker
        ),
        latest_sentiment AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE sentiment_score IS NOT NULL AND sentiment_scored_at >= ?
            GROUP BY ticker
        )
        SELECT
            q.ticker,
            COALESCE(p.company_name, s.company_name, m.company_name, q.ticker) as company_name,
            COALESCE(p.sector, s.sector, 'Unclassified') as sector,
            {exchange_label_sql('q.ticker')} as exchange,
            {quote_currency_sql('q.ticker')} as currency,
            q.date, q.close_price,
            q.volume, q.rsi_14, q.macd_hist, q.sma_50, q.sma_200,
            q.volume_surge, q.bullish_cross,
            CASE WHEN q.ml_scored_at >= ? THEN q.ml_confidence_score END AS ml_confidence_score,
            q_var.var_95, q_var.cvar_95, q.atr_pct,
            q.week52_pct,
            qs_sent.sentiment_score,
            s.composite_score, s.overall_signal,
            s.roe, s.peter_lynch_peg, s.trailing_pe, s.debt_to_equity, s.expense_ratio,
            CASE WHEN m.market_cap_at >= ? THEN m.market_cap ELSE s.market_cap END AS market_cap,
            CASE WHEN m.market_cap_at >= ? THEN m.market_cap_currency ELSE {quote_currency_sql('q.ticker')} END AS market_cap_currency,
            s.next_earnings_date,
            rd.implied_fcf_cagr, rd.expectation_gap, rd.verdict AS dcf_verdict, rd.implied_revenue_cagr, rd.na_reason AS dcf_na_reason,
            m.is_freetrade, m.freetrade_subtitle, m.freetrade_url,
            COALESCE(p.quote_type, s.quote_type, m.quote_type, 'EQUITY') as quote_type
        FROM quant_signals q
        INNER JOIN latest_quant lq ON q.ticker = lq.ticker AND q.date = lq.max_date
        INNER JOIN market_universe m ON q.ticker = m.ticker
        LEFT JOIN asset_profiles p ON q.ticker = p.ticker
        LEFT JOIN stock_signals s ON q.ticker = s.ticker
        LEFT JOIN reverse_dcf rd ON q.ticker = rd.ticker
        LEFT JOIN latest_sentiment ls ON q.ticker = ls.ticker
        LEFT JOIN quant_signals qs_sent
            ON qs_sent.ticker = ls.ticker
            AND qs_sent.date = ls.max_date
            AND qs_sent.sentiment_score IS NOT NULL
        LEFT JOIN quant_signals q_var
            ON q_var.ticker = q.ticker
            AND q_var.date = (
                SELECT date FROM quant_signals
                WHERE ticker = q.ticker AND var_95 IS NOT NULL AND date >= ?
                ORDER BY date DESC LIMIT 1
            )
        WHERE q.close_price IS NOT NULL
        """
        if freetrade_only:
            query += " AND m.is_freetrade = 1"

        caps_since = (datetime.now(timezone.utc) - timedelta(days=FUNDAMENTALS_MAX_AGE_DAYS)).strftime('%Y-%m-%d %H:%M:%S')
        rows = conn.execute(query, (report_quant_fresh_since(), sentiment_fresh_since(), ml_fresh_since(), caps_since, caps_since, var_fresh_since())).fetchall()
        today_str = time_engine.now_local().strftime('%Y-%m-%d')
        data = []
        for row in rows:
            r = dict(row)
            r['quality_grade'] = compute_quality_grade(r)
            r['market_cap_currency'] = normalize_currency_bucket(r['market_cap_currency']) if r['market_cap'] is not None else None
            r['next_earnings_date'] = upcoming_iso_date(r['next_earnings_date'])
            r['earnings_days'] = get_earnings_days(r, today_str)
            data.append(r)
        return data
    finally:
        if conn:
            conn.close()


def get_sector_trends() -> List[Dict[str, Any]]:
    """Aggregates RSI/SMA momentum by sector and exchange; EQUITY filter prevents NAV-priced funds from skewing averages."""
    logger.info("Generating Sector Trends Report...")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        # Yahoo outage: an average over shares whose prices stopped on different days mixes sessions, so only an exchange's newest session counts.
        query = f"""
        WITH latest AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE date >= ?
            GROUP BY ticker
        ), labelled AS (
            SELECT {exchange_label_sql('q.ticker')} AS exchange,
                COALESCE(p.sector, s.sector, m.sector, 'Unclassified') AS sector,
                q.ticker, q.date, q.rsi_14, q.close_price, q.sma_50, q.bullish_cross
            FROM quant_signals q
            INNER JOIN latest l ON q.ticker = l.ticker AND q.date = l.max_date
            INNER JOIN market_universe m ON q.ticker = m.ticker
            LEFT JOIN asset_profiles p ON q.ticker = p.ticker
            LEFT JOIN stock_signals s ON q.ticker = s.ticker
            WHERE COALESCE(p.quote_type, s.quote_type, 'EQUITY') = 'EQUITY'
              AND q.close_price IS NOT NULL
        )
        SELECT
            exchange,
            sector,
            COUNT(ticker) as total_stocks,
            ROUND(AVG(rsi_14), 2) as avg_rsi,
            ROUND(SUM(CASE WHEN close_price > sma_50 THEN 1 ELSE 0 END) * 100.0 / COUNT(ticker), 2) as pct_above_50d,
            ROUND(SUM(CASE WHEN bullish_cross = 1 THEN 1 ELSE 0 END) * 100.0 /
                  NULLIF(SUM(CASE WHEN bullish_cross IS NOT NULL THEN 1 ELSE 0 END), 0), 2) as pct_bullish_cross
        FROM labelled
        WHERE sector NOT IN ('None', '')
          {"AND (exchange, date) IN (SELECT n.exchange, MAX(n.date) FROM labelled n GROUP BY n.exchange)" if outage.current() else ""}
        GROUP BY exchange, sector
        ORDER BY exchange ASC, avg_rsi DESC
        """
        cursor.execute(query, (report_quant_fresh_since(),))
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        if conn:
            conn.close()

def get_mean_reversion_setups(max_rsi: float = MEAN_REVERSION_DEFAULT_MAX_RSI, min_sma_distance: float = 0.0, max_rows: Optional[int] = REPORT_MAX_ROWS) -> List[Dict[str, Any]]:
    """Stocks above 200D SMA with RSI < max_rsi; EQUITY filter and the shared liquidity floor keep funds, thin or penny stocks and unadjusted splits out."""
    logger.info("Generating Mean Reversion Report (Max RSI: %s)...", max_rsi)
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE date >= ?
            GROUP BY ticker
        )
        SELECT
            q.ticker,
            COALESCE(p.company_name, m.company_name, q.ticker) as company_name,
            COALESCE(m.country, p.country, 'US') as country,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            {quote_currency_sql('q.ticker')} as currency,
            q.close_price,
            ROUND(q.rsi_14, 2) as rsi_14,
            ROUND(q.sma_200, 2) as sma_200,
            ROUND(((q.close_price - q.sma_200) / q.sma_200) * 100.0, 2) as distance_from_200d_pct
        FROM quant_signals q
        INNER JOIN latest l ON q.ticker = l.ticker AND q.date = l.max_date
        INNER JOIN market_universe m ON q.ticker = m.ticker
        LEFT JOIN asset_profiles p ON q.ticker = p.ticker
        LEFT JOIN stock_signals s ON q.ticker = s.ticker
        WHERE q.rsi_14 <= ?
          AND q.close_price > q.sma_200
          AND COALESCE(p.quote_type, s.quote_type, 'EQUITY') = 'EQUITY'
        ORDER BY q.rsi_14 ASC
        """
        since = report_quant_fresh_since()
        cursor.execute(query, (since, max_rsi))
        rows = [dict(row) for row in cursor.fetchall() if row['distance_from_200d_pct'] >= min_sma_distance]
        return apply_report_liquidity_floor(rows, since)[:max_rows]
    finally:
        if conn:
            conn.close()

def get_leaders_laggards(max_rows: Optional[int] = REPORT_MAX_ROWS) -> List[Dict[str, Any]]:
    """Momentum leaders above 50D SMA sorted by RSI/MACD; EQUITY filter and the shared liquidity floor keep ETFs, funds, thin or penny stocks and unadjusted splits off the leaderboard."""
    logger.info("Generating Momentum Leaders Report...")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE date >= ?
            GROUP BY ticker
        )
        SELECT
            q.ticker,
            COALESCE(p.company_name, m.company_name, q.ticker) as company_name,
            COALESCE(m.country, p.country, 'US') as country,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            {exchange_label_sql('q.ticker')} as exchange,
            {quote_currency_sql('q.ticker')} as currency,
            q.close_price,
            ROUND(q.rsi_14, 2) as rsi_14,
            ROUND(q.macd_hist, 3) as macd_hist,
            q.volume_surge
        FROM quant_signals q
        INNER JOIN latest l ON q.ticker = l.ticker AND q.date = l.max_date
        INNER JOIN market_universe m ON q.ticker = m.ticker
        LEFT JOIN asset_profiles p ON q.ticker = p.ticker
        LEFT JOIN stock_signals s ON q.ticker = s.ticker
        WHERE q.close_price > q.sma_50
          AND q.rsi_14 IS NOT NULL
          AND COALESCE(p.quote_type, s.quote_type, 'EQUITY') = 'EQUITY'
        ORDER BY q.rsi_14 DESC, q.macd_hist DESC
        """
        since = report_quant_fresh_since()
        cursor.execute(query, (since,))
        return apply_report_liquidity_floor([dict(row) for row in cursor.fetchall()], since)[:max_rows]
    finally:
        if conn:
            conn.close()

def get_dividend_harvest_setups(
    min_yield: float = DIVIDEND_HARVEST_DEFAULT_MIN_YIELD, min_score: int = DIVIDEND_HARVEST_DEFAULT_MIN_SCORE,
) -> List[Dict[str, Any]]:
    """High-yield dividend stocks filtered for yield traps, upcoming ex-dividend dates only (a past date is the last one, not the next); LEFT JOIN on market_universe keeps portfolio-only OTC/ETF holdings."""
    logger.info("Generating Dividend Harvest Report (Min Yield: %s, Min Score: %s)...", min_yield, min_score)
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest AS (
            SELECT ticker, MAX(date) AS max_date
            FROM quant_signals
            WHERE date >= ?
            GROUP BY ticker
        )
        SELECT
            q.ticker,
            COALESCE(p.company_name, m.company_name, q.ticker) as company_name,
            COALESCE(p.country, m.country, 'US') as country,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            {exchange_label_sql('q.ticker')} as exchange,
            {quote_currency_sql('q.ticker')} as currency,
            q.close_price,
            s.dividend_yield,
            s.ex_dividend_date,
            s.composite_score,
            CASE WHEN q.ml_scored_at >= ? THEN q.ml_confidence_score END AS ml_confidence_score
        FROM quant_signals q
        INNER JOIN latest l ON q.ticker = l.ticker AND q.date = l.max_date
        LEFT JOIN market_universe m ON q.ticker = m.ticker
        LEFT JOIN asset_profiles p ON q.ticker = p.ticker
        LEFT JOIN stock_signals s ON q.ticker = s.ticker
        WHERE s.dividend_yield >= ?
          AND s.composite_score >= ?
          AND s.ex_dividend_date >= ?
          AND q.close_price IS NOT NULL
        ORDER BY s.composite_score DESC
        LIMIT 500
        """

        cursor.execute(query, (report_quant_fresh_since(), ml_fresh_since(), min_yield, min_score, utc_today_iso()))
        rows = cursor.fetchall()

        results = [dict(row) for row in rows if upcoming_iso_date(row['ex_dividend_date'])]

        # Sort ascending so the soonest ex-div date is first (most actionable)
        return sorted(results, key=lambda x: x['ex_dividend_date'])

    finally:
        if conn:
            conn.close()

def fundamentals_coverage_sentence() -> str:
    """What the two quality reports can judge: of the equities they read, those with at least one core ratio (the others are stocks without fundamentals)."""
    conn = None
    try:
        conn = get_connection()
        total, covered = conn.execute(
            "SELECT COUNT(*), COUNT(COALESCE(roe, profit_margin, debt_to_equity, trailing_pe)) FROM stock_signals WHERE quote_type = 'EQUITY' AND ticker NOT LIKE '^%' AND ticker NOT LIKE '%=%' AND last_updated >= ?",
            (report_quant_fresh_since(),),
        ).fetchone()
    finally:
        if conn:
            conn.close()
    return f"This report covers only stocks with fundamentals: {covered:,} of {total:,} stocks."


def get_quality_compounders() -> List[Dict[str, Any]]:
    """High-ROCE, low-debt quality compounders: ROE>15%, margin>10%, D/E<100, growth>5%, PE 10-35, score>=60."""
    logger.info("Generating Quality Compounders Report...")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest_price AS (
            SELECT q.ticker, q.close_price
            FROM quant_signals q
            INNER JOIN (SELECT ticker, MAX(date) AS max_date FROM quant_signals WHERE date >= ? GROUP BY ticker) l
                ON q.ticker = l.ticker AND q.date = l.max_date
        )
        SELECT
            s.ticker,
            COALESCE(p.company_name, m.company_name, s.ticker) as company_name,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            COALESCE(p.country, m.country, 'US') as country,
            {exchange_label_sql('s.ticker')} as exchange,
            {quote_currency_sql('s.ticker')} as currency,
            lp.close_price,
            ROUND(s.roe * 100.0, 2) as roe_pct,
            ROUND(s.profit_margin * 100.0, 2) as margin_pct,
            ROUND(s.debt_to_equity, 2) as debt_to_equity,
            ROUND(s.trailing_pe, 2) as trailing_pe,
            s.composite_score
        FROM stock_signals s
        LEFT JOIN market_universe m ON s.ticker = m.ticker
        LEFT JOIN asset_profiles p ON s.ticker = p.ticker
        LEFT JOIN latest_price lp ON s.ticker = lp.ticker
        WHERE s.quote_type = 'EQUITY'
          AND s.roe > ?
          AND s.debt_to_equity < ?
          AND s.profit_margin > ?
          AND s.revenue_growth > ?
          AND s.current_ratio > ?
          AND s.composite_score >= ?
          AND s.trailing_pe BETWEEN ? AND ?
          AND s.last_updated >= ?
        ORDER BY s.composite_score DESC, s.roe DESC
        LIMIT 500
        """
        cursor.execute(query, (
            report_quant_fresh_since(), QUALITY_COMPOUNDER_MIN_ROE, QUALITY_COMPOUNDER_MAX_DEBT_TO_EQUITY, QUALITY_COMPOUNDER_MIN_MARGIN,
            QUALITY_COMPOUNDER_MIN_GROWTH, QUALITY_COMPOUNDER_MIN_CURRENT_RATIO, QUALITY_COMPOUNDER_MIN_SCORE,
            QUALITY_COMPOUNDER_MIN_PE, QUALITY_COMPOUNDER_MAX_PE, report_quant_fresh_since(),
        ))
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    finally:
        if conn:
            conn.close()

def get_quality_on_sale() -> List[Dict[str, Any]]:
    """Quality-on-sale: within 15% of 52W low + ROE>10%, margin>5%, PE<25, score>=50. Distinct from mean-reversion (RSI-based) — this is structural value."""
    logger.info("Generating Quality on Sale Report...")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest_price AS (
            SELECT q.ticker, q.close_price
            FROM quant_signals q
            INNER JOIN (SELECT ticker, MAX(date) AS max_date FROM quant_signals WHERE date >= ? GROUP BY ticker) l
                ON q.ticker = l.ticker AND q.date = l.max_date
        )
        SELECT
            s.ticker,
            COALESCE(p.company_name, m.company_name, s.ticker) as company_name,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            COALESCE(p.country, m.country, 'US') as country,
            {exchange_label_sql('s.ticker')} as exchange,
            {quote_currency_sql('s.ticker')} as currency,
            lp.close_price,
            ROUND(s.fifty_two_week_low, 4) as fifty_two_week_low,
            ROUND((lp.close_price / s.fifty_two_week_low - 1.0) * 100.0, 2) as pct_above_52w_low,
            ROUND(s.roe * 100.0, 2) as roe_pct,
            ROUND(s.debt_to_equity, 2) as debt_to_equity,
            ROUND(s.profit_margin * 100.0, 2) as margin_pct,
            ROUND(s.trailing_pe, 2) as trailing_pe,
            s.composite_score
        FROM stock_signals s
        LEFT JOIN market_universe m ON s.ticker = m.ticker
        LEFT JOIN asset_profiles p ON s.ticker = p.ticker
        INNER JOIN latest_price lp ON s.ticker = lp.ticker
        WHERE s.quote_type = 'EQUITY'
          AND s.fifty_two_week_low IS NOT NULL AND s.fifty_two_week_low > 0
          AND lp.close_price > 0
          AND lp.close_price <= s.fifty_two_week_low * ?
          AND s.roe > ?
          AND (s.debt_to_equity IS NULL OR s.debt_to_equity < ?)
          AND s.profit_margin > ?
          AND s.trailing_pe > 0 AND s.trailing_pe < ?
          AND s.composite_score >= ?
        ORDER BY s.composite_score DESC, pct_above_52w_low ASC
        LIMIT 500
        """
        cursor.execute(query, (
            report_quant_fresh_since(), QUALITY_ON_SALE_MAX_PRICE_VS_52W_LOW, QUALITY_ON_SALE_MIN_ROE, QUALITY_ON_SALE_MAX_DEBT_TO_EQUITY,
            QUALITY_ON_SALE_MIN_MARGIN, QUALITY_ON_SALE_MAX_PE, QUALITY_ON_SALE_MIN_SCORE,
        ))
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    finally:
        if conn:
            conn.close()


def get_garp_tenbaggers() -> List[Dict[str, Any]]:
    """GARP/Peter Lynch screener: PEG<=1.0, growth>15%, ROE>10%, fwd_PE 10-40, mktcap>$500M; ML confidence is returned as context and may be null."""
    logger.info("Generating GARP Tenbaggers Report...")
    conn = None
    try:
        conn = get_connection()
        cursor = conn.cursor()

        query = f"""
        WITH latest_quant AS (
            SELECT q.ticker, q.close_price,
                   CASE WHEN q.ml_scored_at >= ? THEN q.ml_confidence_score END AS ml_confidence_score
            FROM quant_signals q
            INNER JOIN (SELECT ticker, MAX(date) AS max_date FROM quant_signals WHERE date >= ? GROUP BY ticker) l
                ON q.ticker = l.ticker AND q.date = l.max_date
        )
        SELECT
            s.ticker,
            COALESCE(p.company_name, m.company_name, s.ticker) as company_name,
            COALESCE(p.sector, s.sector, m.sector, 'Unclassified') as sector,
            COALESCE(p.country, m.country, 'US') as country,
            {exchange_label_sql('s.ticker')} as exchange,
            {quote_currency_sql('s.ticker')} as currency,
            lq.close_price,
            ROUND(s.peter_lynch_peg, 3) as peter_lynch_peg,
            ROUND(s.revenue_growth * 100.0, 2) as revenue_growth_pct,
            ROUND(s.roe * 100.0, 2) as roe_pct,
            ROUND(s.forward_pe, 2) as forward_pe,
            s.market_cap,
            ROUND(lq.ml_confidence_score, 1) as ml_confidence_score
        FROM stock_signals s
        INNER JOIN market_universe m ON s.ticker = m.ticker
        LEFT JOIN asset_profiles p ON s.ticker = p.ticker
        LEFT JOIN latest_quant lq ON s.ticker = lq.ticker
        WHERE m.is_index = 1
          AND COALESCE(p.quote_type, s.quote_type, 'EQUITY') = 'EQUITY'
          AND s.peter_lynch_peg > 0
          AND s.peter_lynch_peg <= ?
          AND s.revenue_growth > ?
          AND s.roe > ?
          AND s.forward_pe BETWEEN ? AND ?
          AND s.market_cap > ?
          AND s.last_updated >= ?
        ORDER BY s.peter_lynch_peg ASC, s.ticker ASC
        LIMIT 500
        """
        cursor.execute(query, (
            ml_fresh_since(), report_quant_fresh_since(), GARP_MAX_PEG, GARP_MIN_GROWTH, GARP_MIN_ROE, GARP_MIN_FORWARD_PE, GARP_MAX_FORWARD_PE, GARP_MIN_MARKET_CAP, report_quant_fresh_since(),
        ))
        rows = cursor.fetchall()
        return [dict(row) for row in rows]

    finally:
        if conn:
            conn.close()
