---
name: what-to-buy
description: Load this before the first Stock Dashboard tool call when the operator asks what to buy, where to put spare cash, for new investment ideas or for the best opportunity right now. It is the step-by-step playbook from policy and cash to a ranked, sized and checked shortlist.
---

# What to buy

Load the investing-principles skill as well; this playbook applies it. Use only the steps below, in order, and say which tool each figure came from.

## Steps

1. **Policy.** Call `get_investment_policy`. Note each account's goal, horizon, caps, wrapper rules and never-do list.
2. **Backdrop.** Call `get_market_regime` for the regime, the VIX percentile, Fear & Greed, Treasury auction health and the seasonal windows open now. This sets how cautious to be, not whether to answer.
3. **Cash.** Call `get_accounts` for the cash in each Trading account. If no account has meaningful cash, say so and ask whether the operator wants to add money or to switch out of an existing holding before going on.
4. **What is held.** Call `get_holdings` and `get_xray` for the weights per account, the sector, currency and country exposure and the clusters of correlated holdings. List the gaps the X-ray shows and the caps that are close to full.
5. **Risk now.** Call `get_heat_index`. If it is Red, favour buys that lower it (the `lower_heat` candidates, defensive sectors) and smaller sizes.
6. **Candidates.** When the policy rules out low-priced shares or small companies, pass its limits as `min_price_usd`, `min_price_gbp` (pounds), `min_price_eur` and `min_market_cap_m` (millions of the base currency) to `find_candidates` and `screen_universe`. Gather ideas from several angles, all of them:
   - `find_candidates` once with goal set to the list `diversify`, `lower_heat`, `add_to_watchlist` (default scope finds tickers neither held nor watched), then once with goal `add_to_watchlist` and scope "watchlist" for watched tickers;
   - `screen_universe` with scope "watchlist", min_quality_grade "B" and sort_by "expectation_gap" for good-quality companies already watched, those priced for modest growth first; for watched funds, `find_candidates` with goal `add_to_watchlist`, scope "watchlist", asset_type "ETF" and min_composite_score -100;
   - `screen_universe` with a minimum composite score and quality grade, filtered to the sectors that fill a gap;
   - two or three `get_market_report` reports that suit the backdrop: `quality_on_sale` and `quality_compounders` in most markets, `dividend_harvest` for income goals, `relative_strength_leaders` in a rising market, `mean_reversion` after a sharp fall; `sector_performance` shows whether a gap you want to fill is in a leading or lagging sector, `insider_buying` which US stocks insiders buy.
7. **Shortlist.** No dashboard field is a buy verdict: scores, grades and report matches only narrow the search, and ML Confidence is not proven, so it neither adds nor drops a name. Leave out a ticker marked split_suspect. Pick at most five names that appear from more than one angle or fill a clear gap. Drop anything the never-do list rules out (a stock without `market_cap_m` was not checked for size: read its market cap in the snapshot of step 9, or say it is unknown), and say why each survivor made the cut.
8. **Research.** Call `research_tickers` for the shortlisted names whose data is missing or behind: a ticker outside the Portfolio, Watchlist and market universe, or one whose snapshot shows stale signals, no ML Confidence, no Reverse DCF or old fundamentals. A ticker researched recently is skipped and served as it is. If the client tracks the call as a task, wait for it; otherwise check each ticker's `research` part in `get_ticker_snapshot`. If research is not enabled, carry on and list the missing data under "Data I wanted".
9. **Check each name.** Call `get_ticker_snapshot` for each: valuation (Reverse DCF), fundamentals, ML Confidence, signals, trend, recent move, insider trades, analyst changes and EPS surprises; the quality grade comes from the discovery rows. Call `get_news` for the two or three you rank highest. Separate a dip from a broken story. A name worth owning whose price is still falling is a candidate to watch, not to buy today: recommend Dip Radar for it and follow the watch-for-a-bottom skill (start the monitor yourself if the name is on the Portfolio or Watchlist, otherwise ask before adding it).
10. **Size and test.** Ask the operator for the amount they want to invest if they have not said. Propose an amount and account per name within the caps, then call `pretrade_check` with that amount for each finalist (pass account (a scope_id from get_accounts) when the operator names one; otherwise say the check covers all accounts). A warn or reject is part of the answer, not a reason to hide the name. When a Significant seasonal window bears on a finalist's market, say whether it argues for buying in stages (investing-principles, section 9).

## Answer

- **Verdict first**, in the format the policy asks for.
- **Ranked options** (at most five): ticker, account, amount and resulting weight, why it fits (gap filled, valuation, quality, momentum), the `pretrade_check` result, risks, the case against, and what would change your mind.
- **Watch first**: names worth owning that are still falling, with the Dip Radar monitor you started or suggest.
- **If nothing qualifies**, that is a valid answer: say so plainly, name the closest candidates and the level or event that would make each a buy, and suggest parking cash in Treasury Bills meanwhile.
- **Policy and principle checks**: each cap and rule, passed or broken, with the figure.
- **Confidence** (low, medium, high), and **Data I wanted but did not get**.

The playbook proposes; the operator decides. A Watchlist add is made only if the operator's own message asks for it, through `change_watchlist`; report its summary and `change_id`.
