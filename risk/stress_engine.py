import datetime
import logging
from typing import Dict, List, Optional, Tuple

from accounts.treasury_bill_engine import parse_tbill_buy_txn_id
from config import load_config
from db.database import get_connection
from helpers.portfolio_service import risk_currency
from risk.current_risk import load_sector_betas
from risk.xray_engine import resolve_scope_holdings

logger = logging.getLogger(__name__)

SECTOR_RETURN_SOURCE = "Price change of a US sector fund without dividends (Yahoo Finance), between the S&P 500's highest and lowest close of the crash, in US dollars"

# recovery_months counts from the lowest close to the first close back at the old high.
SCENARIOS: Dict[str, Dict] = {
    "gfc_2008": {
        "name": "Global Financial Crisis (2007–09)",
        "market_drop": -0.5678,
        "start_date": "2007-10-09",
        "end_date": "2009-03-09",
        "recovery_months": 49,
        "sector_returns": {
            "Technology": {"return": -0.5219, "fund": "XLK"},
            "Financial Services": {"return": -0.8246, "fund": "XLF"},
            "Communication Services": {"return": -0.5653, "fund": "VOX"},
            "Consumer Cyclical": {"return": -0.5756, "fund": "XLY"},
            "Consumer Defensive": {"return": -0.3063, "fund": "XLP"},
            "Healthcare": {"return": -0.3972, "fund": "XLV"},
            "Industrials": {"return": -0.6334, "fund": "XLI"},
            "Basic Materials": {"return": -0.5821, "fund": "XLB"},
            "Energy": {"return": -0.4877, "fund": "XLE"},
            "Utilities": {"return": -0.4493, "fund": "XLU"},
            "Real Estate": {"return": -0.7155, "fund": "VGSIX"},
        },
        "description": "The worst financial crash since 1929, driven by the US subprime mortgage collapse.",
    },
    "covid_2020": {
        "name": "COVID-19 Crash (Feb–Mar 2020)",
        "market_drop": -0.3392,
        "start_date": "2020-02-19",
        "end_date": "2020-03-23",
        "recovery_months": 5,
        "sector_returns": {
            "Technology": {"return": -0.3151, "fund": "XLK"},
            "Financial Services": {"return": -0.4327, "fund": "XLF"},
            "Communication Services": {"return": -0.2998, "fund": "XLC"},
            "Consumer Cyclical": {"return": -0.3382, "fund": "XLY"},
            "Consumer Defensive": {"return": -0.2459, "fund": "XLP"},
            "Healthcare": {"return": -0.2828, "fund": "XLV"},
            "Industrials": {"return": -0.4203, "fund": "XLI"},
            "Basic Materials": {"return": -0.3663, "fund": "XLB"},
            "Energy": {"return": -0.5703, "fund": "XLE"},
            "Utilities": {"return": -0.3601, "fund": "XLU"},
            "Real Estate": {"return": -0.4188, "fund": "VGSIX"},
        },
        "description": "The fastest 30% decline in S&P 500 history, driven by pandemic lockdowns.",
    },
    "inflation_2022": {
        "name": "Inflation & Rate Shock (2022)",
        "market_drop": -0.2543,
        "start_date": "2022-01-03",
        "end_date": "2022-10-12",
        "recovery_months": 15,
        "sector_returns": {
            "Technology": {"return": -0.3359, "fund": "XLK"},
            "Financial Services": {"return": -0.2337, "fund": "XLF"},
            "Communication Services": {"return": -0.3911, "fund": "XLC"},
            "Consumer Cyclical": {"return": -0.3391, "fund": "XLY"},
            "Consumer Defensive": {"return": -0.1226, "fund": "XLP"},
            "Healthcare": {"return": -0.1258, "fund": "XLV"},
            "Industrials": {"return": -0.1922, "fund": "XLI"},
            "Basic Materials": {"return": -0.2335, "fund": "XLB"},
            "Energy": {"return": 0.4002, "fund": "XLE"},
            "Utilities": {"return": -0.1319, "fund": "XLU"},
            "Real Estate": {"return": -0.3337, "fund": "VGSIX"},
        },
        "description": "Aggressive Fed tightening crushed growth stocks while energy surged.",
    },
    "dotcom_2000": {
        "name": "Dot-com Crash (2000–02)",
        "market_drop": -0.4915,
        "start_date": "2000-03-24",
        "end_date": "2002-10-09",
        "recovery_months": 56,
        "sector_returns": {
            "Technology": {"return": -0.8190, "fund": "XLK"},
            "Financial Services": {"return": -0.2523, "fund": "XLF"},
            "Consumer Cyclical": {"return": -0.2472, "fund": "XLY"},
            "Consumer Defensive": {"return": -0.0223, "fund": "XLP"},
            "Healthcare": {"return": -0.1774, "fund": "XLV"},
            "Industrials": {"return": -0.3803, "fund": "XLI"},
            "Basic Materials": {"return": -0.2614, "fund": "XLB"},
            "Energy": {"return": -0.2705, "fund": "XLE"},
            "Utilities": {"return": -0.4128, "fund": "XLU"},
            "Real Estate": {"return": 0.1118, "fund": "VGSIX"},
        },
        "description": "The collapse of the internet bubble wiped 49% off the S&P and 78% off the NASDAQ over 2.5 years.",
    },
    "custom": {
        "name": "Custom Scenario",
        "market_drop": None,
        "start_date": None,
        "end_date": None,
        "recovery_months": None,
        "sector_returns": {},
        "description": "Define your own market shock: each holding falls by its beta alone.",
    },
}


def _sector_mix(holding: Dict) -> List[Tuple[str, float]]:
    """(sector, weight) summing to 1; the part a fund does not report is "Unknown"."""
    mix = [(s.get("name") or "Unknown", float(s.get("weight") or 0)) for s in holding.get("sectors") or []]
    mix = [(name, weight) for name, weight in mix if weight > 0]
    total = sum(weight for _, weight in mix)
    if total > 1:
        return [(name, weight / total) for name, weight in mix]
    return mix + [("Unknown", 1 - total)] if total < 1 - 1e-6 else mix


def _get_betas(tickers: List[str], conn) -> Dict[str, Optional[float]]:
    if not tickers:
        return {}
    placeholders = ",".join("?" * len(tickers))
    rows = conn.execute(
        f"SELECT ticker, beta FROM xray_risk_cache WHERE base_currency = ? AND ticker IN ({placeholders})",
        [risk_currency()] + tickers,
    ).fetchall()
    return {row["ticker"]: row["beta"] for row in rows}


def _crash_growth(sector_growth: float, sector_beta: float, beta: float, market_drop: float) -> float:
    """What 1.00 in the holding is worth after the crash: its sectors' own fall, moved by how far its beta is from theirs. Kept between that fall and the beta-only one, because today's sector beta can be far from the sector's beta in the crash."""
    beta_only = (1 + market_drop) ** beta
    moved = sector_growth * (1 + market_drop) ** (beta - sector_beta)
    return min(max(moved, min(sector_growth, beta_only)), max(sector_growth, beta_only))


def run_stress_test(
    account_id: str,
    scenario_id: str,
    custom_drop: Optional[float] = None,
) -> Dict:
    if scenario_id not in SCENARIOS:
        raise ValueError(f"Unknown scenario: {scenario_id!r}")

    scenario = dict(SCENARIOS[scenario_id])

    if scenario_id == "custom":
        if custom_drop is None:
            raise ValueError("custom_drop is required for the custom scenario.")
        if custom_drop <= -1:
            raise ValueError("custom_drop must be above -1 (a market fall of less than 100%).")
        scenario["market_drop"] = float(custom_drop)
        scenario["name"] = f"Custom Scenario ({custom_drop * 100:+.1f}%)"

    market_drop: float = scenario["market_drop"]
    holdings, total_value = resolve_scope_holdings(account_id)
    conn = None
    try:
        conn = get_connection()
        beta_map = _get_betas([h["symbol"] for h in holdings], conn)
    finally:
        if conn:
            conn.close()
    sector_betas = load_sector_betas()
    # A sector needs both its fall in this crash and its beta; without either it moves with the market.
    usable = {name: 1 + r["return"] for name, r in scenario["sector_returns"].items() if name in sector_betas}

    missing_beta: List[str] = []
    unmeasured_sectors: set = set()
    market_only: set = set()
    holding_rows: List[Dict] = []
    sector_impact_map: Dict[str, Dict] = {}

    for h in holdings:
        symbol = h["symbol"]
        is_cash = parse_tbill_buy_txn_id(symbol) is not None
        mix = _sector_mix(h)
        parts = [(name, weight, usable.get(name, 1 + market_drop), sector_betas[name] if name in usable else 1.0) for name, weight in mix]
        sector_growth = sum(weight * growth for _, weight, growth, _ in parts)
        sector_beta = sum(weight * b for _, weight, _, b in parts)
        beta = 0.0 if is_cash else beta_map.get(symbol)
        if beta is None:
            missing_beta.append(symbol)
        if is_cash:
            parts = [(name, weight, 1.0, 0.0) for name, weight in mix]
            sector_growth = growth = 1.0
        else:
            growth = sector_growth if beta is None else _crash_growth(sector_growth, sector_beta, beta, market_drop)
            unmeasured_sectors.update(name for name, _ in mix if name in scenario["sector_returns"] and name not in sector_betas)
            if scenario["sector_returns"]:
                market_only.update(name for name, _ in mix if name in sector_betas and name not in scenario["sector_returns"])

        for name, weight, part_growth, _ in parts:
            impact = sector_impact_map.setdefault(name, {"weight": 0.0, "estimated_loss": 0.0})
            impact["weight"] += h["weight"] * weight
            impact["estimated_loss"] += h["value"] * weight * (part_growth * growth / sector_growth - 1)

        main_sector, main_weight = max(mix, key=lambda part: part[1])
        holding_rows.append({
            "symbol": symbol,
            "name": h["name"],
            "weight": round(h["weight"], 4),
            "value": round(h["value"], 2),
            "beta": None if beta is None else round(beta, 3),
            "sector": main_sector,
            "sector_weight": round(main_weight, 4),
            "sector_drop_pct": round((sector_growth - 1) * 100, 2) if is_cash or any(name in usable for name, _ in mix) else None,
            "estimated_drop_pct": round((growth - 1) * 100, 2),
            "estimated_loss": round(h["value"] * (growth - 1), 2),
        })

    holding_rows.sort(key=lambda r: r["estimated_loss"])
    total_loss = sum(r["estimated_loss"] for r in holding_rows)
    sector_impact = sorted(
        (
            {"sector": name, "weight": round(v["weight"], 4), "estimated_loss": round(v["estimated_loss"], 2)}
            for name, v in sector_impact_map.items()
        ),
        key=lambda x: x["estimated_loss"],
    )

    data_warnings: List[str] = []
    if missing_beta:
        suffix = f" +{len(missing_beta) - 5} more" if len(missing_beta) > 5 else ""
        data_warnings.append(
            f"No measured beta for {len(missing_beta)} holding(s) ({', '.join(missing_beta[:5])}{suffix}): "
            "each is assumed to fall as its sector did, or as the market did where its sector has no figure. A volatile share could lose more; a bond fund would lose far less."
        )
    if unmeasured_sectors:
        data_warnings.append(
            f"No measured sector beta yet for {', '.join(sorted(unmeasured_sectors))}: holdings there fall by their beta alone. "
            "The Portfolio X-ray Risk Cache job measures it."
        )
    if market_only:
        data_warnings.append(
            f"No fund tracked {', '.join(sorted(market_only))} in this crash: holdings there fall by their beta alone, which can be far too mild."
        )

    return {
        "scenario": {k: v for k, v in scenario.items() if v is not None},
        "scenario_id": scenario_id,
        "account_id": account_id,
        "portfolio_value": round(total_value, 2),
        "portfolio_currency": load_config().get("BASE_CURRENCY", "GBP"),
        "estimated_loss": round(total_loss, 2),
        "estimated_loss_pct": round(total_loss / total_value * 100, 2) if total_value > 0 else 0.0,
        "holdings": holding_rows,
        "sector_impact": sector_impact,
        "sector_return_source": SECTOR_RETURN_SOURCE if scenario["sector_returns"] else None,
        "data_warnings": data_warnings,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
