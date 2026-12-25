---
name: sell-or-trim
description: Load this before the first Stock Dashboard tool call when the operator asks whether to sell or trim anything, which holding to cut, how to take profits, how to get back within a cap, or where to raise cash from. It is the playbook from policy and holdings to sized sell, trim or hold actions with the tax wrapper and where the proceeds go.
---

# Sell or trim

Load the investing-principles skill as well; this playbook applies it. Use only the steps below, in order, and say which tool each figure came from. A sale needs a reason that holds today: a broken cap, a broken story, a target reached or a risk the operator does not want. A rise alone is not a reason to sell, and a loss alone is not a reason to hold.

## Steps

1. **Policy.** Call `get_investment_policy`. Note each account's goal and horizon, the caps (single holding, sector, country, individual shares), the tax and wrapper rules, the cash buffer and the never-do list. An account the policy treats as long-term only (for example a Junior ISA) is judged against its own goal.
2. **Accounts.** Call `get_accounts` for each account's name, type, value and cash. `get_accounts` has no wrapper field: only the account name tells it (ISA, Junior ISA, SIPP or pension, or a taxable account). When the name does not say, ask the operator, or mark the wrapper unknown and give no tax note for that account.
3. **Holdings.** Call `get_holdings` for each position's weight, gain, System Verdict and composite score, week change and Position Targets. Mark every position whose price has crossed its high or low target, or is within 5% of one.
4. **Concentration.** Call `get_xray` for all accounts, then for each account with a breach. List every cap that is broken or close to full, with the figure and the limit.
5. **Risk.** Call `get_heat_index` for the tier and the five holdings that add most to it (`top_risk_contributors`: share of the portfolio's risk, highest correlation with another holding, distance to the ATR stop). Drawdown is a portfolio figure only; there is none per holding.
6. **Warnings.** Call `get_alerts` for Trap Monitor phases, selloff flags and forensic flags on the holdings (Trap Monitor rows marked held true come first; with a ticker for the full rows of one holding). A forensic flag is a statistical signal to check, not a finding.
7. **Backdrop.** Call `get_market_regime`. It sets how urgent a trim is, not whether to answer. Its open seasonal windows can bear on when to trim, never on whether to (investing-principles, section 9).
8. **Candidates.** Take the positions from steps 3 to 6: a crossed or near target, a broken cap, a top Heat Index contributor, a bearish System Verdict or composite score, or an alert. For each call `get_ticker_snapshot` (valuation and Reverse DCF, fundamentals, ML Confidence and price band, trend, ATR stop, signals, analyst changes and EPS surprises) and `get_news` for the recent events. Decide whether the reason for owning it still holds.
9. **Size.** For each action give the amount or share count to sell and the weight after it. To fix a cap, sell the least needed to get back within it, and trim the position that fixes the most caps at once. Say which `top_risk_contributors` from step 5 the trim removes. Only when the operator names an account, call `pretrade_check` with side `sell` once, with account set to its scope_id from get_accounts and any ticker held there, for that account's own Heat Index: a sell check gives the same answer for every ticker, and for all accounts step 5 already has it.
10. **Wrapper and tax.** Prefer trimming inside an ISA, Junior ISA or pension, where a sale carries no capital gains tax, when it fixes the same cap. In a taxable account, weigh the capital gains allowance, offsetting a gain against a loss, and selling to rebuy inside the ISA (bed-and-ISA). Follow the policy's tax rules exactly; give no tax figure the tools do not show.
11. **Proceeds.** Say where the money goes: kept as the cash buffer, parked in UK Treasury Bills while waiting for a decision, or moved into a named buy that fills a gap (the what-to-buy skill sizes it; test that buy with `pretrade_check` side `buy`, passing account when the operator names one).
12. **Instead of selling.** For a winner the operator wants to keep, a raised low Position Target works as a trailing stop: suggest a level from the ATR stop, the ML price band or a recent swing low, never below a low target already set.

## Answer

- **Verdict first**: sell, trim or nothing today, in the format the policy asks for.
- **Actions**: one row per position: ticker, account and wrapper, action (sell, trim, hold or set a stop), amount or shares, weight before and after, the reason with its figure, the case against, the tax note and where the proceeds go.
- **Caps**: each cap, broken or within, before and after the actions.
- **Holdings checked and kept**, one line each on why no action.
- **Confidence** (low, medium, high), **what would change your mind**, and **Data I wanted but did not get**.

The playbook proposes; the operator decides and trades. A Position Target is set or cleared only if the operator's own message asks for it, through `change_position_target`; report its summary and `change_id`.
