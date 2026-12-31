# GUI name: "Portfolio Heat Index". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from accounts.treasury_bill_engine import parse_tbill_buy_txn_id
from config import DEFAULT_CONFIG, load_config
from constants import HEAT_INDEX_METHOD_NOTE_DAYS, HEAT_INDEX_METHOD_VERSION, RISK_DIGEST_TALK_TOP_MOVERS
from db.change_history import upsert_heat_index_history
from db.database import get_connection, get_portfolio_watchlist_tickers
from helpers.price_history_helpers import pct_from_anchor
from time_engine import home_exchange_local_date
from risk.current_risk import Z_95
from risk.xray_engine import LOOKBACK_DAYS, assemble_xray_report, resolve_scope_holdings, risky_weights, scope_risk_inputs
from utils import normalize_ticker

logger = logging.getLogger(__name__)

TIER_GREEN = "GREEN"
TIER_YELLOW = "YELLOW"
TIER_RED = "RED"

SCOPE_ALL = "all"
COOLER_SCANS = 3
RISK_SHARE_YELLOW_TIMES = 1.5   # a ticker's share of the portfolio's risk against the equal share of all measured holdings
RISK_SHARE_RED_TIMES = 3.0
MAX_EQUAL_SHARE_PCT = 10.0      # with few holdings, multiples of the equal share put Red at or above 100%


def _sub_score(value: Optional[float], yellow: float, red: float) -> float:
    """Normalize a raw metric to 0-100: 0-50 below `yellow`, 50-100 between `yellow` and `red`, clamped at 100 beyond and at 0 for a negative value."""
    if value is None:
        return 0.0
    value = max(value, 0.0)
    if red <= yellow:
        return 100.0 if value >= yellow else 0.0
    if value <= yellow:
        return 50.0 * (value / yellow) if yellow > 0 else 0.0
    if value >= red:
        return 100.0
    return 50.0 + 50.0 * (value - yellow) / (red - yellow)


def _tier_for(sub_score: float, yellow: float = 40.0, red: float = 75.0) -> str:
    if sub_score >= red:
        return TIER_RED
    if sub_score >= yellow:
        return TIER_YELLOW
    return TIER_GREEN


_TIER_RANK = {TIER_GREEN: 0, TIER_YELLOW: 1, TIER_RED: 2}


def _thresholds(config: dict) -> dict:
    """The saved limits over the defaults: a saved config holds only the keys that existed when it was written."""
    saved = config.get("SCHEDULING", {}).get("RISK_ORCHESTRATOR", {}).get("THRESHOLDS", {})
    return {**DEFAULT_CONFIG["SCHEDULING"]["RISK_ORCHESTRATOR"]["THRESHOLDS"], **saved}


def _weights(config: dict) -> dict:
    return config.get("SCHEDULING", {}).get("RISK_ORCHESTRATOR", {}).get("WEIGHTS", {
        "VAR": 0.4, "CORRELATION": 0.3, "DRAWDOWN": 0.3,
    })


def _unavailable_inputs(*labelled_values: tuple) -> list:
    return [label for label, value in labelled_values if value is None]


def _phi_and_tier(var_sub: float, corr_sub: float, dd_sub: float, weights: dict, thresholds: dict) -> tuple:
    phi_score = round(weights["VAR"] * var_sub + weights["CORRELATION"] * corr_sub + weights["DRAWDOWN"] * dd_sub, 2)
    phi_score = max(0.0, min(phi_score, 100.0))
    return phi_score, _tier_for(phi_score, thresholds["PHI_YELLOW"], thresholds["PHI_RED"])


def _var_forces_red(var_pct: Optional[float], thresholds: dict) -> bool:
    """A high VaR makes the whole index Red: weighed at 40%, no rise in VaR alone could otherwise get there."""
    return var_pct is not None and var_pct >= thresholds["VAR_PCT_INDEX_RED"]


def _shown_tier(raw_tier: str, earlier: List[dict]) -> str:
    """The colour shown for a score: a hotter one at once, a cooler one only after scans on COOLER_SCANS days in a row below the colour shown so far. `earlier` is the scope's previous scored scans of the same method, newest first."""
    if not earlier or _TIER_RANK[raw_tier] >= _TIER_RANK[earlier[0]["tier"]]:
        return raw_tier
    held = earlier[0]["tier"]
    streak = [raw_tier] + [row["raw_tier"] for row in earlier[:COOLER_SCANS - 1]]
    hottest = max(streak, key=_TIER_RANK.get)
    return hottest if len(streak) == COOLER_SCANS and _TIER_RANK[hottest] < _TIER_RANK[held] else held


def _earlier_scans(scope: str) -> List[dict]:
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """SELECT tier, raw_tier FROM portfolio_heat_index_history
               WHERE scope = ? AND snapshot_date < ? AND method_version = ? AND phi_score IS NOT NULL
               ORDER BY snapshot_date DESC LIMIT ?""",
            (scope, home_exchange_local_date().isoformat(), HEAT_INDEX_METHOD_VERSION, COOLER_SCANS - 1),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    return [dict(r) for r in rows]


def method_change_note() -> Optional[str]:
    """Said for HEAT_INDEX_METHOD_NOTE_DAYS after the first scan of the current method, when scores of an earlier one exist."""
    conn = None
    try:
        conn = get_connection()
        first = conn.execute(
            """SELECT MIN(snapshot_date) FROM portfolio_heat_index_history WHERE method_version = ?
               AND EXISTS (SELECT 1 FROM portfolio_heat_index_history WHERE COALESCE(method_version, 1) < ?)""",
            (HEAT_INDEX_METHOD_VERSION, HEAT_INDEX_METHOD_VERSION),
        ).fetchone()[0]
    finally:
        if conn:
            conn.close()
    if first is None or home_exchange_local_date() - datetime.strptime(first, "%Y-%m-%d").date() > timedelta(days=HEAT_INDEX_METHOD_NOTE_DAYS):
        return None
    return f"The Heat Index has been worked out by a new method since {first}. Scores from before that date are not comparable: a lower score does not mean the risk fell."


def _tier_when_available(value: Optional[float], sub_score: float, thresholds: dict) -> Optional[str]:
    return _tier_for(sub_score, thresholds["PHI_YELLOW"], thresholds["PHI_RED"]) if value is not None else None


def _heat_inputs(report: dict) -> tuple:
    """(VaR % of equity, risk-weighted correlation, max drawdown %) of an X-ray report: the Portfolio Heat Index inputs."""
    risk_metrics = report.get("risk_metrics", {})
    total_value = report.get("portfolio_total_value") or 0.0
    var_95_1d = risk_metrics.get("var_95_1d")
    var_pct_of_equity = round(var_95_1d / total_value * 100, 3) if var_95_1d and total_value else None
    drawdown_raw = risk_metrics.get("max_drawdown")
    drawdown_pct = round(abs(drawdown_raw) * 100, 3) if drawdown_raw is not None else None
    return var_pct_of_equity, risk_metrics.get("weighted_correlation"), drawdown_pct


def compute_portfolio_heat(scope: str, scope_label: str, config: Optional[dict] = None) -> Optional[dict]:
    """Derives a 0-100 Portfolio Heat Index for `scope` from its X-ray VaR/correlation/drawdown."""
    config = config or load_config()
    thresholds = _thresholds(config)
    weights = _weights(config)

    try:
        report = assemble_xray_report(scope)
    except RuntimeError as e:
        logger.warning("Risk Orchestrator: skipping scope %s (%s)", scope, e)
        return None

    var_pct_of_equity, weighted_correlation, drawdown_pct = _heat_inputs(report)
    risk_metrics = report.get("risk_metrics", {})
    max_correlation = risk_metrics.get("max_pairwise_correlation")
    contents_unknown = risk_metrics.get("fund_contents_unknown") or []

    var_sub = _sub_score(var_pct_of_equity, thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
    corr_sub = _sub_score(weighted_correlation, thresholds["WEIGHTED_CORR_YELLOW"], thresholds["WEIGHTED_CORR_RED"])
    dd_sub = _sub_score(drawdown_pct, thresholds["PORTFOLIO_DRAWDOWN_PCT_YELLOW"], thresholds["PORTFOLIO_DRAWDOWN_PCT_RED"])
    var_tier = _tier_when_available(var_pct_of_equity, var_sub, thresholds)

    unavailable = _unavailable_inputs(("VaR", var_pct_of_equity), ("correlation", weighted_correlation), ("drawdown", drawdown_pct))
    phi_score = tier = raw_tier = None
    if not unavailable:
        phi_score, score_tier = _phi_and_tier(var_sub, corr_sub, dd_sub, weights, thresholds)
        raw_tier = TIER_RED if _var_forces_red(var_pct_of_equity, thresholds) else score_tier
        tier = _shown_tier(raw_tier, _earlier_scans(scope))
    correlation_tier = _tier_when_available(weighted_correlation, corr_sub, thresholds)
    drawdown_tier = _tier_when_available(drawdown_pct, dd_sub, thresholds)

    breakdown = [
        f"VaR (95%, 1-day, recent volatility): {var_pct_of_equity}% of equity ({var_tier})" if var_pct_of_equity is not None else "VaR: not available",
        f"Risk-Weighted Correlation: {weighted_correlation} ({correlation_tier})" + (f"; highest single pair {max_correlation}" if max_correlation is not None else "")
        if weighted_correlation is not None else "Risk-Weighted Correlation: not available",
        f"Max drawdown (current mix, last {LOOKBACK_DAYS} days): {drawdown_pct}% ({drawdown_tier})" if drawdown_pct is not None else "Max drawdown: not available",
    ]
    if unavailable:
        breakdown.insert(0, f"Score unavailable: {', '.join(unavailable)} could not be computed")
    elif raw_tier != tier:
        breakdown.insert(0, f"This scan alone would be {raw_tier}; the colour steps down after cooler scans on {COOLER_SCANS} days in a row")
    elif raw_tier != score_tier:
        breakdown.insert(0, f"Red because VaR alone is at or above {thresholds['VAR_PCT_INDEX_RED']}% of equity, whatever the score")
    breakdown.extend(risk_metrics.get("risk_input_warnings") or [])

    return {
        "scope": scope,
        "scope_label": scope_label,
        "phi_score": phi_score,
        "tier": tier,
        "raw_tier": raw_tier,
        "fund_contents_unknown": ", ".join(contents_unknown) or None,
        "var_pct_of_equity": var_pct_of_equity,
        "var_tier": var_tier,
        "weighted_correlation": weighted_correlation,
        "max_correlation": max_correlation,
        "correlation_tier": correlation_tier,
        "drawdown_pct": drawdown_pct,
        "drawdown_tier": drawdown_tier,
        "breakdown_json": json.dumps(breakdown),
        "holdings": report.get("holdings", []),
    }


def compute_ticker_risk_contributions(all_scope_result: dict, config: Optional[dict] = None) -> list:
    """Per-ticker risk tier: share of the portfolio's risk (negative when the holding offsets others), own max correlation, ATR stop distance."""
    config = config or load_config()
    thresholds = _thresholds(config)
    holdings = all_scope_result.get("holdings", [])
    if not holdings:
        return []

    weights = _weights(config)
    tickers = [h["symbol"] for h in holdings]
    conn = None
    price_map = {}
    stop_map = {}
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(tickers))
        rows = conn.execute(
            f"SELECT ticker, current_price, atr_stop_loss FROM stock_signals WHERE ticker IN ({placeholders})",
            tickers,
        ).fetchall()
        for row in rows:
            price_map[row["ticker"]] = row["current_price"]
            stop_map[row["ticker"]] = row["atr_stop_loss"]
    finally:
        if conn:
            conn.close()

    measured = [h for h in holdings if h.get("risk_share") is not None and parse_tbill_buy_txn_id(h["symbol"]) is None]
    equal_share = min(100.0 / len(measured), MAX_EQUAL_SHARE_PCT) if measured else MAX_EQUAL_SHARE_PCT

    out = []
    for h in holdings:
        ticker = h["symbol"]
        share = h.get("risk_share")
        share_pct = round(share * 100, 3) if share is not None else None
        max_corr = h.get("max_pairwise_correlation")

        current_price = price_map.get(ticker)
        atr_stop = stop_map.get(ticker)
        stop_distance_pct = None
        if current_price and atr_stop and current_price > 0:
            stop_distance_pct = round((current_price - atr_stop) / current_price * 100, 3)

        share_sub = _sub_score(share_pct, RISK_SHARE_YELLOW_TIMES * equal_share, RISK_SHARE_RED_TIMES * equal_share)
        corr_sub = _sub_score(max_corr, thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
        # A smaller (or negative) stop distance is riskier — invert so "closer to/through stop" scores hotter.
        stop_sub = _sub_score(
            (thresholds["DRAWDOWN_PCT_RED"] - stop_distance_pct) if stop_distance_pct is not None else None,
            thresholds["DRAWDOWN_PCT_YELLOW"], thresholds["DRAWDOWN_PCT_RED"],
        )

        risk_score = tier = None
        if not _unavailable_inputs(("Risk Share", share_pct), ("correlation", max_corr), ("stop", stop_distance_pct)):
            risk_score, tier = _phi_and_tier(share_sub, corr_sub, stop_sub, weights, thresholds)

        out.append({
            "ticker": ticker,
            "risk_score": risk_score,
            "risk_tier": tier,
            "marginal_var_contribution_pct": share_pct,
            "max_pairwise_correlation": max_corr,
            "stop_distance_pct": stop_distance_pct,
        })
    return out


def persist_heat_index(result: dict) -> None:
    conn = None
    try:
        conn = get_connection()
        conn.execute(
            """
            INSERT INTO portfolio_heat_index
                (scope, scope_label, phi_score, tier, var_pct_of_equity, var_tier,
                 max_correlation, correlation_tier, drawdown_pct, drawdown_tier,
                 breakdown_json, weighted_correlation, raw_tier, fund_contents_unknown, method_version, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope) DO UPDATE SET
                scope_label=excluded.scope_label, phi_score=excluded.phi_score, tier=excluded.tier,
                var_pct_of_equity=excluded.var_pct_of_equity, var_tier=excluded.var_tier,
                max_correlation=excluded.max_correlation, correlation_tier=excluded.correlation_tier,
                drawdown_pct=excluded.drawdown_pct, drawdown_tier=excluded.drawdown_tier,
                breakdown_json=excluded.breakdown_json, weighted_correlation=excluded.weighted_correlation,
                raw_tier=excluded.raw_tier, fund_contents_unknown=excluded.fund_contents_unknown, method_version=excluded.method_version, last_updated=excluded.last_updated
            """,
            (
                result["scope"], result["scope_label"], result["phi_score"], result["tier"],
                result["var_pct_of_equity"], result["var_tier"], result["max_correlation"],
                result["correlation_tier"], result["drawdown_pct"], result["drawdown_tier"],
                result["breakdown_json"], result["weighted_correlation"], result["raw_tier"], result["fund_contents_unknown"], HEAT_INDEX_METHOD_VERSION, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        upsert_heat_index_history(conn, result, home_exchange_local_date().isoformat())
        conn.commit()
    finally:
        if conn:
            conn.close()


def persist_ticker_contributions(rows: list) -> None:
    conn = None
    try:
        conn = get_connection()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("DELETE FROM ticker_risk_contribution")
        conn.executemany(
            """
            INSERT INTO ticker_risk_contribution
                (ticker, risk_score, risk_tier, marginal_var_contribution_pct,
                 max_pairwise_correlation, stop_distance_pct, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (r["ticker"], r["risk_score"], r["risk_tier"], r["marginal_var_contribution_pct"],
                 r["max_pairwise_correlation"], r["stop_distance_pct"], now)
                for r in rows
            ],
        )
        conn.commit()
    finally:
        if conn:
            conn.close()


def run_scan() -> dict:
    """Computes and persists the "all" scope PHI, one PHI per Trading account, and ticker tiers."""
    from accounts.accounts_engine import list_scope_accounts_with_values

    config = load_config()
    scopes_computed = 0
    scopes_skipped = 0
    scopes_unavailable = 0

    all_result = compute_portfolio_heat(SCOPE_ALL, "All Accounts", config)
    if all_result:
        persist_heat_index(all_result)
        scopes_computed += 1
        scopes_unavailable += all_result["phi_score"] is None
        contributions = compute_ticker_risk_contributions(all_result, config)
        persist_ticker_contributions(contributions)
    else:
        scopes_skipped += 1
        contributions = []

    accounts, _ = list_scope_accounts_with_values()
    for acc in accounts:
        result = compute_portfolio_heat(acc["id"], acc["name"], config)
        if result:
            persist_heat_index(result)
            scopes_computed += 1
            scopes_unavailable += result["phi_score"] is None
        else:
            scopes_skipped += 1

    return {
        "scopes_computed": scopes_computed, "scopes_skipped": scopes_skipped, "scopes_unavailable": scopes_unavailable,
        "tickers_scored": sum(c["risk_score"] is not None for c in contributions),
    }


def get_critical_scopes() -> list:
    """Reads back the just-persisted portfolio_heat_index for Pillar C2's critical escalations —
    every scope's PHI tier and correlation tier, so the caller can alert on whichever are RED. The PHI tier is the scan's own, not the one held by the step-down delay."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT scope, scope_label, phi_score, raw_tier, var_pct_of_equity, weighted_correlation, correlation_tier, fund_contents_unknown "
            "FROM portfolio_heat_index WHERE method_version = ?", (HEAT_INDEX_METHOD_VERSION,)
        ).fetchall()
    finally:
        if conn:
            conn.close()
    return [dict(r) for r in rows]


def get_ticker_risk_contributions(limit: Optional[int] = None) -> list:
    """Latest per-ticker Risk Contribution rows, highest risk_score first; every row unless `limit` is given."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT * FROM ticker_risk_contribution ORDER BY risk_score DESC, ticker LIMIT ?",
            (-1 if limit is None else limit,),
        ).fetchall()
    finally:
        if conn:
            conn.close()
    return [dict(r) for r in rows]


class _PreTradeScope:
    """A scope with `ticker` joined to its return matrix: every size is measured on the same days with the same holdings, so only the weights differ."""

    def __init__(self, scope: str, ticker: str, read_only: bool, thresholds: dict, weights: dict):
        self.ticker, self.thresholds, self.score_weights = ticker, thresholds, weights
        self.holdings, self.total_value = resolve_scope_holdings(scope)
        self.inputs, self.warnings = scope_risk_inputs(self.holdings, ticker, read_only)
        self.warnings = self.warnings + self.inputs.warnings({**risky_weights(self.holdings), ticker: 1.0})
        self.ticker_has_var = ticker in self.inputs.daily.columns
        self.ticker_has_correlation = ticker in self.inputs.multi_day.columns

    def at(self, additional_value: float, dd_sub: float, drawdown_pct: Optional[float]) -> dict:
        """The Heat Index inputs, score and tier with `additional_value` of the ticker added; without the ticker's own history there is no figure rather than one that ignores it."""
        t = self.thresholds
        new_total = self.total_value + additional_value
        held: Dict[str, float] = {symbol: w * self.total_value / new_total for symbol, w in risky_weights(self.holdings).items()}
        held[self.ticker] = held.get(self.ticker, 0.0) + additional_value / new_total
        volatility = self.inputs.volatility(held) if self.ticker_has_var else None
        correlation = self.inputs.weighted_correlation(held) if self.ticker_has_correlation else None
        var_pct = round(volatility * Z_95 * 100, 3) if volatility else None
        correlation = round(correlation, 3) if correlation is not None else None
        var_sub = _sub_score(var_pct, t["VAR_PCT_YELLOW"], t["VAR_PCT_RED"])
        corr_sub = _sub_score(correlation, t["WEIGHTED_CORR_YELLOW"], t["WEIGHTED_CORR_RED"])
        out = {
            "var_pct_of_equity": var_pct, "var_tier": _tier_when_available(var_pct, var_sub, t),
            "weighted_correlation": correlation, "correlation_tier": _tier_when_available(correlation, corr_sub, t),
            "weight": held[self.ticker], "total": new_total, "phi_score": None, "tier": None,
            # _sub_score(None) is 0, so a missing input would read as zero risk and approve: withhold the score instead
            "unavailable": _unavailable_inputs(("VaR", var_pct), ("correlation", correlation), ("drawdown", drawdown_pct)),
        }
        if not out["unavailable"]:
            out["phi_score"], tier = _phi_and_tier(var_sub, corr_sub, dd_sub, self.score_weights, t)
            out["tier"] = TIER_RED if _var_forces_red(var_pct, t) else tier
        return out


def _suggest_reduced_value(simulate, additional_value: float, target_rank: int, iterations: int = 6) -> Optional[float]:
    """Binary-searches for the largest addition whose what-if tier is at or below `target_rank` (0=GREEN, 1=YELLOW); advisory only, there is no trade execution to enforce it."""
    lo, hi = 0.0, additional_value
    best: Optional[float] = None
    for _ in range(iterations):
        mid = (lo + hi) / 2
        tier = simulate(mid)["tier"]
        if tier is not None and _TIER_RANK[tier] <= target_rank:
            best = lo = mid
        else:
            hi = mid
    return round(best, 2) if best else None


def _tickers_with_rising_stop(conn, tickers: list) -> Optional[list]:
    """Compares each ticker's own two newest atr_stop_history rows, so the digest reports stops that moved up without depending on a prior digest run having succeeded; None when no stop of `tickers` was written since yesterday, because the two newest rows would then repeat an earlier digest."""
    if not tickers:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    placeholders = ",".join("?" * len(tickers))
    rows = conn.execute(
        f"""
        SELECT ticker, date, atr_stop_loss,
               ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC) AS age
        FROM atr_stop_history WHERE atr_stop_loss IS NOT NULL AND ticker IN ({placeholders})
        """,
        tuple(tickers),
    ).fetchall()
    newest = {r["ticker"]: r["atr_stop_loss"] for r in rows if r["age"] == 1 and r["date"] >= since}
    previous = {r["ticker"]: r["atr_stop_loss"] for r in rows if r["age"] == 2}
    if rows and not newest:
        return None
    return [{"ticker": t, "old_stop": previous[t], "new_stop": newest[t]} for t in sorted(newest) if t in previous and newest[t] > previous[t]]


def build_daily_digest() -> dict:
    """Composes the Risk Orchestrator Daily Rollup (Pillar C1): current PHI per scope, VaR, and any ATR stops of held or watched tickers that moved up since the prior trading day. Reads already-persisted portfolio_heat_index/atr_stop_history rather than recomputing anything; `talk_message` is the short copy for Nextcloud Talk."""
    tickers = get_portfolio_watchlist_tickers()
    conn = None
    try:
        conn = get_connection()
        phi_rows = conn.execute(
            "SELECT scope, scope_label, phi_score, tier, var_pct_of_equity FROM portfolio_heat_index WHERE method_version = ? ORDER BY scope",
            (HEAT_INDEX_METHOD_VERSION,),
        ).fetchall()
        rising_stops = _tickers_with_rising_stop(conn, tickers)
    finally:
        if conn:
            conn.close()

    if not phi_rows:
        return {"message": None, "talk_message": None, "scope_count": 0, "rising_stop_count": 0}

    lines = ["**Risk Orchestrator — Daily Rollup**", "", "**Portfolio Heat Index**"]
    for row in phi_rows:
        var_part = f", VaR {row['var_pct_of_equity']}% of equity" if row["var_pct_of_equity"] is not None else ""
        score_part = f"{row['phi_score']} ({row['tier']})" if row["phi_score"] is not None else "unavailable (an input is missing)"
        lines.append(f"- {row['scope_label']}: {score_part}{var_part}")

    talk_lines = list(lines)
    lines.append("")
    talk_lines.append("")
    if rising_stops:
        lines.append("**ATR Stops Moved Up**")
        for s in rising_stops:
            lines.append(f"- {s['ticker']}: {s['old_stop']} → {s['new_stop']}")
            s["rise_pct"] = pct_from_anchor(s["new_stop"], s["old_stop"])
        top = sorted(rising_stops, key=lambda s: s["rise_pct"], reverse=True)[:RISK_DIGEST_TALK_TOP_MOVERS]
        talk_lines.append(f"**ATR Stops Moved Up**: {len(rising_stops)} (largest {len(top)} by % rise)")
        for s in top:
            talk_lines.append(f"- {s['ticker']}: {s['old_stop']} → {s['new_stop']} (+{s['rise_pct']:.1f}%)")
    else:
        none = "not known, no stop was calculated from a new price since yesterday." if rising_stops is None else "none since the prior trading day."
        lines.append(f"**ATR Stops Moved Up**: {none}")
        talk_lines.append(f"**ATR Stops Moved Up**: {none}")

    return {
        "message": "\n".join(lines),
        "talk_message": "\n".join(talk_lines),
        "scope_count": len(phi_rows),
        "rising_stop_count": len(rising_stops or []),
    }


def evaluate_pretrade_check(
    scope: str, ticker: str, additional_value: float, config: Optional[dict] = None, read_only: bool = False
) -> dict:
    """Pre-trade gatekeeper: advisory approve/warn/reject verdict for adding `additional_value` (BASE_CURRENCY) of
    `ticker` to `scope`, with the measures, limits and weights of the Portfolio Heat Index. The colours are those of the
    figures themselves, without the index's step-down delay. Max drawdown is the scope's current one, not re-simulated.
    Raises RuntimeError if the scope has no holdings or Ghostfolio is unreachable, mirroring assemble_xray_report()."""
    config = config or load_config()
    thresholds = _thresholds(config)
    ticker = normalize_ticker(ticker)

    baseline_report = assemble_xray_report(scope)
    _, _, drawdown_pct = _heat_inputs(baseline_report)
    dd_sub = _sub_score(drawdown_pct, thresholds["PORTFOLIO_DRAWDOWN_PCT_YELLOW"], thresholds["PORTFOLIO_DRAWDOWN_PCT_RED"])
    dd_tier = _tier_when_available(drawdown_pct, dd_sub, thresholds)

    what_if = _PreTradeScope(scope, ticker, read_only, thresholds, _weights(config))
    before = what_if.at(0.0, dd_sub, drawdown_pct)
    after = what_if.at(additional_value, dd_sub, drawdown_pct)
    tier, phi_score = after["tier"], after["phi_score"]

    verdict = breached_constraint = suggested_reduced_value = None
    red_constraints: list = []
    if not after["unavailable"]:
        # Already Red: a buy that lowers the score still leaves the portfolio Red, but rejecting it would block the trades that reduce risk
        if tier == TIER_RED:
            lowers_risk = before["tier"] == TIER_RED and phi_score < before["phi_score"] and (
                not _var_forces_red(after["var_pct_of_equity"], thresholds) or after["var_pct_of_equity"] <= before["var_pct_of_equity"]
            )
            verdict = "warn" if lowers_risk else "reject"
        elif tier == TIER_YELLOW:
            verdict = "warn"
        else:
            verdict = "approve"

        sub_tiers = (("VaR", after["var_tier"]), ("Correlation", after["correlation_tier"]), ("Drawdown", dd_tier))
        red_constraints = [label for label, sub_tier in sub_tiers if sub_tier == TIER_RED]
        for wanted in (TIER_RED, TIER_YELLOW):
            breached_constraint = next((label for label, sub_tier in sub_tiers if sub_tier == wanted), None)
            if breached_constraint:
                break

        if verdict != "approve" and additional_value > 0:
            suggested_reduced_value = _suggest_reduced_value(
                lambda value: what_if.at(value, dd_sub, drawdown_pct), additional_value, max(0, _TIER_RANK[tier] - 1)
            )

    return {
        "scope": scope,
        "ticker": ticker,
        "proposed_value": round(additional_value, 2),
        "verdict": verdict,
        "breached_constraint": breached_constraint,
        "red_constraints": red_constraints,
        "phi_score": phi_score,
        "tier": tier,
        "phi_score_before": before["phi_score"],
        "tier_before": before["tier"],
        "var_pct_of_equity": after["var_pct_of_equity"],
        "var_tier": after["var_tier"],
        "weighted_correlation": after["weighted_correlation"],
        "correlation_tier": after["correlation_tier"],
        "drawdown_pct": drawdown_pct,
        "drawdown_tier": dd_tier,
        "hypothetical_weight": round(after["weight"], 4),
        "new_portfolio_total_value": round(after["total"], 2),
        "suggested_reduced_value": suggested_reduced_value,
        "risk_cache_date": baseline_report.get("risk_metrics", {}).get("cache_date"),
        "unavailable_inputs": after["unavailable"],
        "data_warnings": what_if.warnings,
        "price_note": baseline_report.get("price_note"),
    }
