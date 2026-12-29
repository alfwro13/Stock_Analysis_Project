from config import BASE_CURRENCY, load_config
from utils import normalize_ticker, measure_request_stage, upcoming_iso_date
from db.helpers import report_liquid_tickers, report_quant_fresh_since
from helpers.fundamentals_helpers import compute_quality_grade
from helpers.portfolio_service import get_rate_to_base
from helpers.price_history_helpers import pct_from_anchor
from helpers import table_columns_helpers
from pages.page_helpers import compute_badge_tags, get_pattern_tags_by_ticker
from risk.position_sizing import SizingAccount, default_account


def portfolio_scope_tickers(portfolio_json, account_id, ignored_tickers):
    tickers = []
    for data in portfolio_json.values():
        if "ticker" not in data:
            continue
        if account_id == "all" or any(acc["id"] == account_id for acc in data.get("accounts", [])):
            tickers.append(data["ticker"])
    return list(dict.fromkeys(t for t in tickers if normalize_ticker(t) not in ignored_tickers))


def portfolio_account_options(config_data):
    from db.database import get_accounts

    active_accounts = config_data.get("GHOSTFOLIO_ACCOUNTS", {}).get("active", [])
    discovered_accounts = config_data.get("GHOSTFOLIO_ACCOUNTS", {}).get("discovered", [])
    account_options = [{"id": "all", "name": "Global (All Accounts)"}]
    for acc in discovered_accounts:
        if acc["id"] in active_accounts:
            account_options.append({"id": acc["id"], "name": acc["name"]})
    for acc in get_accounts():
        if acc["account_type"] == "Trading":
            account_options.append({"id": f"acct:{acc['id']}", "name": acc["name"]})
    return account_options


def load_signal_enrichments(tickers):
    from quant.sector_relative_momentum_engine import get_column_values as get_sector_momentum_values
    from backtesting.stable_shortlist_reads import get_column_values as get_shortlist_values
    from universe.reverse_dcf_engine import get_column_values as get_reverse_dcf_values

    with measure_request_stage("enrichment"):
        return {
            "pattern_tags": get_pattern_tags_by_ticker(tickers),
            "sector_momentum": get_sector_momentum_values(sorted(tickers)),
            "shortlist": get_shortlist_values(sorted(tickers)),
            "reverse_dcf": get_reverse_dcf_values(sorted(tickers)),
        }


def liquid_ticker_set(db_rows, ticker_set):
    return report_liquid_tickers(
        [{"ticker": r["ticker"], "close_price": r["quant_close_price"], "currency": r["currency"]} for r in db_rows if r["ticker"] in ticker_set],
        report_quant_fresh_since(),
    )


def enrich_signal_row(row_dict, enrichments):
    ticker = row_dict['ticker']
    # Mutual funds often have no shortName from yfinance; the query already fell back through asset_profiles → market_universe
    row_dict['company_name'] = (
        row_dict.get('resolved_company_name')
        or row_dict.get('company_name')
        or ticker
    )
    row_dict['next_earnings_date'] = upcoming_iso_date(row_dict.get('next_earnings_date'))
    row_dict['pattern_detections'] = enrichments["pattern_tags"].get(ticker, [])
    row_dict['report_liquid'] = ticker in enrichments["report_liquid"]
    row_dict.update(compute_badge_tags(row_dict))
    row_dict.update(enrichments["sector_momentum"].get(ticker, {}))
    row_dict.update(enrichments["shortlist"].get(ticker, {}))
    row_dict.update(enrichments["reverse_dcf"].get(ticker, {}))


def apply_change_period(row_dict, pulse_row, anchors, change_period):
    row_dict['period_anchors'] = anchors
    if change_period == "1d":
        row_dict['change_pct'] = pulse_row['change_pct'] if pulse_row else None
        row_dict['change_is_positive'] = pulse_row['is_positive'] if pulse_row else None
    else:
        display_price = pulse_row['price'] if pulse_row and pulse_row.get('price') is not None else row_dict['current_price']
        pct = pct_from_anchor(display_price, anchors.get(change_period))
        row_dict['change_pct'] = pct
        row_dict['change_is_positive'] = (pct >= 0) if pct is not None else None


def build_portfolio_rows(db_rows, portfolio_tickers):
    enrichments = load_signal_enrichments(portfolio_tickers)
    ticker_set = set(portfolio_tickers)
    enrichments["report_liquid"] = liquid_ticker_set(db_rows, ticker_set)
    rows = []
    with measure_request_stage("row_build"):
        for row in db_rows:
            row_dict = dict(row)
            if row_dict['ticker'] in ticker_set:
                enrich_signal_row(row_dict, enrichments)
                row_dict['heat_index'] = (row_dict.get('heat_index_tier') or '').capitalize() or None
                rows.append(row_dict)
        rows.sort(key=lambda x: x['ticker'])
    return rows


def _holding_targets(asset, ticker, account_id, all_holding_limits):
    acct_ids = []
    if asset:
        for acc in asset.get('accounts', []):
            raw_id = acc.get('id', '')
            if isinstance(raw_id, str) and raw_id.startswith('acct:') and (account_id == "all" or raw_id == account_id):
                try:
                    acct_ids.append(int(raw_id[len('acct:'):]))
                except ValueError:
                    pass
    lows = {all_holding_limits.get((aid, ticker), {}).get('low_limit') for aid in acct_ids}
    lows.discard(None)
    highs = {all_holding_limits.get((aid, ticker), {}).get('high_limit') for aid in acct_ids}
    highs.discard(None)
    return (next(iter(lows)) if len(lows) == 1 else None,
            next(iter(highs)) if len(highs) == 1 else None)


def _rate_to_base(currency, fx_rates):
    with measure_request_stage("fx_rate"):
        rate = fx_rates.get(currency)
        return get_rate_to_base(currency, cache_only=True) if rate is None else rate


def _value_position(row_dict, asset, account_id, current_price, exchange_rate, totals):
    shares = 0
    buy_price_base = 0
    if account_id == "all":
        shares = asset.get('global_shares', 0)
        buy_price_base = asset.get('global_buy_price', 0)
    else:
        for acc in asset.get('accounts', []):
            if acc['id'] == account_id:
                shares = acc.get('shares', 0)
                buy_price_base = acc.get('buy_price', 0)
                break

    cost_in_base = shares * buy_price_base
    row_dict["live_shares"] = shares
    row_dict["live_cost_base"] = cost_in_base
    totals["cost"] += cost_in_base
    if exchange_rate is None:
        totals["missing_fx"] = True
        return

    val_in_base = (shares * current_price) * exchange_rate
    row_dict['market_value_base'] = round(val_in_base, 2)
    row_dict['global_market_value'] = round(val_in_base, 2)
    row_dict['live_fx_rate'] = exchange_rate
    totals["value"] += val_in_base

    pnl_in_base = val_in_base - cost_in_base
    row_dict['global_unrealized_pnl'] = round(pnl_in_base, 2)
    row_dict['global_unrealized_pnl_pct'] = round((pnl_in_base / cost_in_base) * 100, 2) if cost_in_base else None


def finalize_portfolio_rows(rows, *, portfolio_json, account_id, price_map, live_pulse, anchor_closes,
                            change_period, position_sizing_context, all_holding_limits, sizing_account):
    totals = {"value": 0.0, "cost": 0.0, "missing_fx": False, "unknown_currency": []}
    optional_columns = table_columns_helpers.columns_for_page("portfolio")
    asset_by_ticker = {}
    for data in portfolio_json.values():
        if data.get("ticker"):
            asset_by_ticker.setdefault(data["ticker"], data)

    for row_dict in rows:
        ticker = row_dict['ticker']
        for key in ('market_value_base', 'global_market_value', 'global_unrealized_pnl',
                    'global_unrealized_pnl_pct', 'live_shares', 'live_cost_base', 'live_fx_rate'):
            row_dict[key] = None
        asset = asset_by_ticker.get(ticker)
        priced = price_map.get(ticker)
        current_price = priced[0] if priced and priced[0] else row_dict['current_price']

        apply_change_period(row_dict, live_pulse.get(ticker), anchor_closes.get(ticker, {}), change_period)

        currency = row_dict['currency'] = (priced[1] if priced else None) or row_dict['currency']
        exchange_rate = _rate_to_base(currency, position_sizing_context["fx_rates"])
        if asset and current_price:
            _value_position(row_dict, asset, account_id, current_price, exchange_rate, totals)
            if not currency and row_dict["live_shares"]:
                totals["unknown_currency"].append(ticker)
        sizing_account.add_to_row(row_dict, current_price, exchange_rate)

        row_dict['quality_grade'] = compute_quality_grade(row_dict)
        row_dict['low_target'], row_dict['high_target'] = _holding_targets(asset, ticker, account_id, all_holding_limits)
        row_dict['optional_cols'] = table_columns_helpers.build_optional_column_cells(row_dict, "portfolio", optional_columns)
    return totals


def format_portfolio_summary(totals):
    if totals["missing_fx"]:
        unknown = sorted(totals.get("unknown_currency", ()))
        return {
            "value": f"Unavailable — currency of {', '.join(unknown)} is not known" if unknown else "Unavailable — missing FX",
            "cost": f"{totals['cost']:,.2f} {BASE_CURRENCY}",
            "pnl": "Unavailable",
            "pnl_pct": "—",
            "is_positive": False,
        }
    if totals["cost"] > 0:
        pnl = totals["value"] - totals["cost"]
        return {
            "value": f"{totals['value']:,.2f} {BASE_CURRENCY}",
            "cost": f"{totals['cost']:,.2f} {BASE_CURRENCY}",
            "pnl": f"{'+' if pnl > 0 else ''}{pnl:,.2f} {BASE_CURRENCY}",
            "pnl_pct": f"{(pnl / totals['cost']) * 100:.2f}",
            "is_positive": pnl > 0,
        }
    return None


def portfolio_present_tags(rows):
    present_tags = set()
    present_pattern_tags = set()
    for row_dict in rows:
        if row_dict.get('trap_phase_label'):
            present_tags.add(row_dict['trap_phase_label'])
        if row_dict.get('bubble_flag_label'):
            present_tags.add(row_dict['bubble_flag_label'])
        for tag in row_dict.get('pattern_tags', []):
            present_tags.add(tag['label'])
            present_pattern_tags.add(tag['label'])
    return present_tags, sorted(present_pattern_tags)


def _enriched_watchlist_rows(db_rows, watchlist_tickers):
    enrichments = load_signal_enrichments(watchlist_tickers)
    ticker_set = set(watchlist_tickers)
    enrichments["report_liquid"] = liquid_ticker_set(db_rows, ticker_set)
    for row in db_rows:
        row_dict = dict(row)
        if row_dict['ticker'] not in ticker_set:
            continue
        enrich_signal_row(row_dict, enrichments)
        yield row_dict


def _watchlist_sizing_account(columns):
    """The Default Account, or None when no column to fill needs it."""
    if not any(c["key"] in table_columns_helpers.SIZING_KEYS for c in columns):
        return None
    config_data = load_config()
    return SizingAccount(default_account(config_data), config_data)


def _live_prices(tickers):
    from accounts.accounts_engine import current_price_map
    return current_price_map(list(tickers))


def _add_watchlist_sizing(row_dict, sizing_account, prices):
    if sizing_account is not None:
        price, currency = prices.get(row_dict['ticker']) or (None, None)
        sizing_account.add_to_row(row_dict, price, get_rate_to_base(currency, cache_only=True) if currency else None)


def watchlist_column_cells(db_rows, watchlist_tickers, columns):
    """{ticker: [cell, ...]} for optional `columns`, the same cells build_watchlist_rows() renders."""
    sizing_account = _watchlist_sizing_account(columns)
    prices = _live_prices(watchlist_tickers) if sizing_account else {}
    cells = {}
    for row_dict in _enriched_watchlist_rows(db_rows, watchlist_tickers):
        _add_watchlist_sizing(row_dict, sizing_account, prices)
        cells[row_dict['ticker']] = table_columns_helpers.build_optional_column_cells(row_dict, "watchlist", columns)
    return cells


def build_watchlist_rows(db_rows, watchlist_tickers, *, watchlist_account_id, all_holding_limits,
                         cached_pulse, anchor_closes, change_period, deferred_columns=frozenset()):
    optional_columns = table_columns_helpers.columns_for_page("watchlist")
    sizing_account = _watchlist_sizing_account([c for c in optional_columns if c["key"] not in deferred_columns])
    prices = _live_prices(watchlist_tickers) if sizing_account else {}
    rows = []
    for row_dict in _enriched_watchlist_rows(db_rows, watchlist_tickers):
        ticker = row_dict['ticker']
        limits = all_holding_limits.get((watchlist_account_id, ticker), {})
        row_dict['low_target'] = limits.get('low_limit')
        row_dict['high_target'] = limits.get('high_limit')
        _add_watchlist_sizing(row_dict, sizing_account, prices)
        row_dict['optional_cols'] = table_columns_helpers.build_optional_column_cells(row_dict, "watchlist", optional_columns, deferred_columns)

        apply_change_period(row_dict, cached_pulse.get(ticker), anchor_closes.get(ticker, {}), change_period)
        rows.append(row_dict)
    rows.sort(key=lambda x: x['ticker'])
    return rows


def watchlist_present_tags(rows):
    present_tags = set()
    present_pattern_tags = set()
    for row in rows:
        for tag in row.get('setup_tags_list') or []:
            present_tags.add(tag['name'])
        for tag in row.get('report_tags') or []:
            present_tags.add(tag['name'])
        if row.get('trap_phase_label'):
            present_tags.add(row['trap_phase_label'])
        if row.get('bubble_flag_label'):
            present_tags.add(row['bubble_flag_label'])
        for tag in row.get('pattern_tags', []):
            present_tags.add(tag['label'])
            present_pattern_tags.add(tag['label'])
        if row.get('quality_grade'):
            present_tags.add('Grade ' + row['quality_grade'])
    return present_tags, sorted(present_pattern_tags)


def watchlist_score_buckets(rows):
    buckets = set()
    for row in rows:
        score = row.get('composite_score')
        if score is None:
            continue
        if score >= 75:
            buckets.add('75')
        elif score >= 60:
            buckets.add('60')
        elif score >= 40:
            buckets.add('40')
        else:
            buckets.add('0')
    return buckets
