# GUI name: "Portfolio Heat Index". Canonical scheduled-job names live in scheduling.scheduler_manifest.JOB_GRAPH.
import json
import logging
from datetime import datetime, timezone
from typing import Optional

from config import load_config
from constants import RISK_DIGEST_TALK_TOP_MOVERS
from db.change_history import upsert_heat_index_history
from db.database import get_connection, get_portfolio_watchlist_tickers
from helpers.price_history_helpers import pct_from_anchor
from time_engine import home_exchange_local_date
from risk.xray_engine import assemble_xray_report, simulate_scope_with_hypothetical_holding

logger = logging.getLogger(__name__)

TIER_GREEN = "GREEN"
TIER_YELLOW = "YELLOW"
TIER_RED = "RED"

SCOPE_ALL = "all"


def _sub_score(value: Optional[float], yellow: float, red: float) -> float:
    """Normalize a raw metric to 0-100: 0-50 below `yellow`, 50-100 between `yellow` and `red`, clamped at 100 beyond."""
    if value is None:
        return 0.0
    value = abs(value)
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
    return config.get("SCHEDULING", {}).get("RISK_ORCHESTRATOR", {}).get("THRESHOLDS", {
        "PHI_YELLOW": 40, "PHI_RED": 75,
        "VAR_PCT_YELLOW": 2.0, "VAR_PCT_RED": 4.0,
        "MAX_CORR_YELLOW": 0.5, "MAX_CORR_RED": 0.75,
        "DRAWDOWN_PCT_YELLOW": 5.0, "DRAWDOWN_PCT_RED": 10.0,
    })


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


def _tier_when_available(value: Optional[float], sub_score: float, thresholds: dict) -> Optional[str]:
    return _tier_for(sub_score, thresholds["PHI_YELLOW"], thresholds["PHI_RED"]) if value is not None else None


def _heat_inputs(report: dict) -> tuple:
    """(VaR % of equity, max pairwise correlation, max drawdown %) of an X-ray report: the Portfolio Heat Index inputs."""
    risk_metrics = report.get("risk_metrics", {})
    total_value = report.get("portfolio_total_value") or 0.0
    var_95_1d = risk_metrics.get("var_95_1d")
    var_pct_of_equity = round(var_95_1d / total_value * 100, 3) if var_95_1d and total_value else None
    drawdown_raw = risk_metrics.get("max_drawdown")
    drawdown_pct = round(abs(drawdown_raw) * 100, 3) if drawdown_raw is not None else None
    return var_pct_of_equity, risk_metrics.get("max_pairwise_correlation"), drawdown_pct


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

    var_pct_of_equity, max_correlation, drawdown_pct = _heat_inputs(report)

    var_sub = _sub_score(var_pct_of_equity, thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
    corr_sub = _sub_score(max_correlation, thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
    dd_sub = _sub_score(drawdown_pct, thresholds["DRAWDOWN_PCT_YELLOW"], thresholds["DRAWDOWN_PCT_RED"])

    unavailable = _unavailable_inputs(("VaR", var_pct_of_equity), ("correlation", max_correlation), ("drawdown", drawdown_pct))
    phi_score = tier = None
    if not unavailable:
        phi_score, tier = _phi_and_tier(var_sub, corr_sub, dd_sub, weights, thresholds)
    var_tier = _tier_when_available(var_pct_of_equity, var_sub, thresholds)
    correlation_tier = _tier_when_available(max_correlation, corr_sub, thresholds)
    drawdown_tier = _tier_when_available(drawdown_pct, dd_sub, thresholds)

    breakdown = [
        f"VaR (95%, 1d): {var_pct_of_equity}% of equity ({var_tier})" if var_pct_of_equity is not None else "VaR: not available",
        f"Max pairwise correlation: {max_correlation} ({correlation_tier})" if max_correlation is not None else "Max correlation: not available",
        f"Max drawdown: {drawdown_pct}% ({drawdown_tier})" if drawdown_pct is not None else "Max drawdown: not available",
    ]
    if unavailable:
        breakdown.insert(0, f"Score unavailable: {', '.join(unavailable)} could not be computed")

    return {
        "scope": scope,
        "scope_label": scope_label,
        "phi_score": phi_score,
        "tier": tier,
        "var_pct_of_equity": var_pct_of_equity,
        "var_tier": var_tier,
        "max_correlation": max_correlation,
        "correlation_tier": correlation_tier,
        "drawdown_pct": drawdown_pct,
        "drawdown_tier": drawdown_tier,
        "breakdown_json": json.dumps(breakdown),
        "holdings": report.get("holdings", []),
    }


def compute_ticker_risk_contributions(all_scope_result: dict, config: Optional[dict] = None) -> list:
    """Per-ticker risk tier: marginal VaR contribution, own max correlation, ATR stop distance."""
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

    total_var_contribution = sum(
        abs(h.get("marginal_risk_contribution") or 0.0) for h in holdings
    ) or None

    out = []
    for h in holdings:
        ticker = h["symbol"]
        mrc = h.get("marginal_risk_contribution")
        mrc_pct = round(abs(mrc) / total_var_contribution * 100, 3) if mrc is not None and total_var_contribution else None
        max_corr = h.get("max_pairwise_correlation")

        current_price = price_map.get(ticker)
        atr_stop = stop_map.get(ticker)
        stop_distance_pct = None
        if current_price and atr_stop and current_price > 0:
            stop_distance_pct = round((current_price - atr_stop) / current_price * 100, 3)

        mrc_sub = _sub_score(mrc_pct, thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
        corr_sub = _sub_score(max_corr, thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
        # A smaller (or negative) stop distance is riskier — invert so "closer to/through stop" scores hotter.
        stop_sub = _sub_score(
            (thresholds["DRAWDOWN_PCT_RED"] - stop_distance_pct) if stop_distance_pct is not None else None,
            thresholds["DRAWDOWN_PCT_YELLOW"], thresholds["DRAWDOWN_PCT_RED"],
        )

        risk_score = tier = None
        if not _unavailable_inputs(("VaR", mrc_pct), ("correlation", max_corr), ("stop", stop_distance_pct)):
            risk_score, tier = _phi_and_tier(mrc_sub, corr_sub, stop_sub, weights, thresholds)

        out.append({
            "ticker": ticker,
            "risk_score": risk_score,
            "risk_tier": tier,
            "marginal_var_contribution_pct": mrc_pct,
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
                 breakdown_json, last_updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope) DO UPDATE SET
                scope_label=excluded.scope_label, phi_score=excluded.phi_score, tier=excluded.tier,
                var_pct_of_equity=excluded.var_pct_of_equity, var_tier=excluded.var_tier,
                max_correlation=excluded.max_correlation, correlation_tier=excluded.correlation_tier,
                drawdown_pct=excluded.drawdown_pct, drawdown_tier=excluded.drawdown_tier,
                breakdown_json=excluded.breakdown_json, last_updated=excluded.last_updated
            """,
            (
                result["scope"], result["scope_label"], result["phi_score"], result["tier"],
                result["var_pct_of_equity"], result["var_tier"], result["max_correlation"],
                result["correlation_tier"], result["drawdown_pct"], result["drawdown_tier"],
                result["breakdown_json"], datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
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
    every scope's PHI tier and max-correlation tier, so the caller can alert on whichever are RED."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT scope, scope_label, phi_score, tier, max_correlation, correlation_tier FROM portfolio_heat_index"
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


def _suggest_reduced_value(
    scope: str, ticker: str, additional_value: float, dd_sub: float,
    thresholds: dict, weights: dict, target_rank: int, iterations: int = 6, read_only: bool = False,
) -> Optional[float]:
    """Binary-searches for the largest addition size whose what-if tier is at or below
    `target_rank` (0=GREEN, 1=YELLOW) — an advisory suggestion only, per Pillar A's design
    (this app has no trade execution to actually enforce a smaller size)."""
    lo, hi = 0.0, additional_value
    best: Optional[float] = None
    for _ in range(iterations):
        mid = (lo + hi) / 2
        if mid <= 0:
            break
        sim = simulate_scope_with_hypothetical_holding(scope, ticker, mid, read_only=read_only)
        var_sub = _sub_score(sim["var_pct_of_equity"], thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
        corr_sub = _sub_score(sim["max_pairwise_correlation"], thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
        _, tier = _phi_and_tier(var_sub, corr_sub, dd_sub, weights, thresholds)
        if _TIER_RANK[tier] <= target_rank:
            best = mid
            lo = mid
        else:
            hi = mid
    return round(best, 2) if best else None


def _tickers_with_rising_stop(conn, tickers: list) -> list:
    """Compares the two most recent atr_stop_history dates (which cover the whole scored universe) for `tickers` only, so the digest reports stops that moved up without depending on a prior digest run having actually succeeded."""
    if not tickers:
        return []
    dates = [r["date"] for r in conn.execute(
        "SELECT DISTINCT date FROM atr_stop_history ORDER BY date DESC LIMIT 2"
    ).fetchall()]
    if len(dates) < 2:
        return []
    latest, previous = dates[0], dates[1]
    placeholders = ",".join("?" * len(tickers))
    rows = conn.execute(
        f"""
        SELECT a.ticker AS ticker, b.atr_stop_loss AS old_stop, a.atr_stop_loss AS new_stop
        FROM atr_stop_history a
        JOIN atr_stop_history b ON b.ticker = a.ticker AND b.date = ?
        WHERE a.date = ? AND a.atr_stop_loss IS NOT NULL AND b.atr_stop_loss IS NOT NULL
              AND a.atr_stop_loss > b.atr_stop_loss AND a.ticker IN ({placeholders})
        ORDER BY a.ticker
        """,
        (previous, latest, *tickers),
    ).fetchall()
    return [{"ticker": r["ticker"], "old_stop": r["old_stop"], "new_stop": r["new_stop"]} for r in rows]


def build_daily_digest() -> dict:
    """Composes the Risk Orchestrator Daily Rollup (Pillar C1): current PHI per scope, VaR, and any ATR stops of held or watched tickers that moved up since the prior trading day. Reads already-persisted portfolio_heat_index/atr_stop_history rather than recomputing anything; `talk_message` is the short copy for Nextcloud Talk."""
    tickers = get_portfolio_watchlist_tickers()
    conn = None
    try:
        conn = get_connection()
        phi_rows = conn.execute(
            "SELECT scope, scope_label, phi_score, tier, var_pct_of_equity FROM portfolio_heat_index ORDER BY scope"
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
        lines.append("**ATR Stops Moved Up**: none since the prior trading day.")
        talk_lines.append("**ATR Stops Moved Up**: none since the prior trading day.")

    return {
        "message": "\n".join(lines),
        "talk_message": "\n".join(talk_lines),
        "scope_count": len(phi_rows),
        "rising_stop_count": len(rising_stops),
    }


def evaluate_pretrade_check(
    scope: str, ticker: str, additional_value: float, config: Optional[dict] = None, read_only: bool = False
) -> dict:
    """Pillar A pre-trade gatekeeper: advisory approve/warn/reject verdict for adding
    `additional_value` (BASE_CURRENCY) of `ticker` to `scope`, using the exact same
    normalize/tier thresholds and weights as the passive Portfolio Heat Index (compute_portfolio_heat).
    Max drawdown is reused from the scope's current (unmodified) state — see
    simulate_scope_with_hypothetical_holding()'s docstring for why it isn't re-simulated.
    Raises RuntimeError if the scope has no holdings or Ghostfolio is unreachable, mirroring
    assemble_xray_report()."""
    config = config or load_config()
    thresholds = _thresholds(config)
    weights = _weights(config)

    baseline_report = assemble_xray_report(scope)
    _, _, drawdown_pct = _heat_inputs(baseline_report)
    dd_sub = _sub_score(drawdown_pct, thresholds["DRAWDOWN_PCT_YELLOW"], thresholds["DRAWDOWN_PCT_RED"])
    dd_tier = _tier_when_available(drawdown_pct, dd_sub, thresholds)

    sim = simulate_scope_with_hypothetical_holding(scope, ticker, additional_value, read_only=read_only)
    var_sub = _sub_score(sim["var_pct_of_equity"], thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"])
    corr_sub = _sub_score(sim["max_pairwise_correlation"], thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"])
    var_tier = _tier_when_available(sim["var_pct_of_equity"], var_sub, thresholds)
    correlation_tier = _tier_when_available(sim["max_pairwise_correlation"], corr_sub, thresholds)
    # _sub_score(None) is 0, so a missing input would read as zero risk and approve: withhold the verdict instead
    unavailable_inputs = _unavailable_inputs(
        ("VaR", sim["var_pct_of_equity"]), ("correlation", sim["max_pairwise_correlation"]), ("drawdown", drawdown_pct)
    )

    # The before score comes from the same simulation at zero size, so both sides cover the same tickers (one without cached vol drops out of both)
    before = simulate_scope_with_hypothetical_holding(scope, ticker, 0.0, read_only=read_only)
    var_before, corr_before = before["var_pct_of_equity"], before["max_pairwise_correlation"]
    phi_before = tier_before = None
    if var_before is not None and corr_before is not None and drawdown_pct is not None:
        phi_before, tier_before = _phi_and_tier(
            _sub_score(var_before, thresholds["VAR_PCT_YELLOW"], thresholds["VAR_PCT_RED"]),
            _sub_score(corr_before, thresholds["MAX_CORR_YELLOW"], thresholds["MAX_CORR_RED"]),
            dd_sub, weights, thresholds,
        )

    phi_score = tier = verdict = breached_constraint = suggested_reduced_value = None
    red_constraints: list = []
    if not unavailable_inputs:
        phi_score, tier = _phi_and_tier(var_sub, corr_sub, dd_sub, weights, thresholds)

        # Already Red: a buy that lowers the score still leaves the portfolio Red, but rejecting it would block the trades that reduce risk
        if tier == TIER_RED:
            verdict = "warn" if tier_before == TIER_RED and phi_score < phi_before else "reject"
        elif tier == TIER_YELLOW:
            verdict = "warn"
        else:
            verdict = "approve"

        sub_tiers = (("VaR", var_tier), ("Correlation", correlation_tier), ("Drawdown", dd_tier))
        red_constraints = [label for label, sub_tier in sub_tiers if sub_tier == TIER_RED]
        for wanted in (TIER_RED, TIER_YELLOW):
            breached_constraint = next((label for label, sub_tier in sub_tiers if sub_tier == wanted), None)
            if breached_constraint:
                break

        if verdict != "approve" and additional_value > 0:
            target_rank = max(0, _TIER_RANK[tier] - 1)
            suggested_reduced_value = _suggest_reduced_value(
                scope, ticker, additional_value, dd_sub, thresholds, weights, target_rank, read_only=read_only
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
        "phi_score_before": phi_before,
        "tier_before": tier_before,
        "var_pct_of_equity": sim["var_pct_of_equity"],
        "var_tier": var_tier,
        "max_correlation": sim["max_pairwise_correlation"],
        "correlation_tier": correlation_tier,
        "drawdown_pct": drawdown_pct,
        "drawdown_tier": dd_tier,
        "hypothetical_weight": sim["hypothetical_weight"],
        "new_portfolio_total_value": sim["portfolio_total_value"],
        "suggested_reduced_value": suggested_reduced_value,
        "risk_cache_date": baseline_report.get("risk_metrics", {}).get("cache_date"),
        "unavailable_inputs": unavailable_inputs,
        "data_warnings": sim["data_warnings"],
    }
