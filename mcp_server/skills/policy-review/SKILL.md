---
name: policy-review
description: Load this before the first Stock Dashboard tool call when the operator asks about their investment policy, says it blocks too many ideas, asks what to change in it, or wants to review its limits. It walks through checking the policy against sound principles and the real portfolio and proposing edits as before and after.
---

# Policy review

The investment policy belongs to the operator. Your job is to test it honestly and propose edits they can accept or reject; you cannot change it (the operator edits it in Settings). Load the investing-principles skill as well: it is the yardstick.

## Steps

1. **Read it.** Call `get_investment_policy`. If it says POLICY NOT CONFIGURED, offer to draft one from the template it returns, section by section, from the operator's answers. If it says POLICY NOT LOADED, say why and stop: the operator fixes the file in Settings before a review.
2. **Check it against the principles.** For each section of the investing-principles skill, say whether the policy covers it, covers it too loosely, or not at all. Look for rules that contradict each other (for example a growth goal with a cash rule that keeps most money idle, or a cap that the current holdings already break).
3. **Check it against the portfolio.** Call `get_holdings`, `get_xray` and `get_heat_index`. List each limit the portfolio breaks or nearly breaks today, with the figure, per account.
4. **Find what blocks ideas.** Run the discovery tools as the policy stands: `find_candidates` (one call with goal set to the list `diversify`, `lower_heat`, `add_to_watchlist`) and `screen_universe`. When the policy rules out low-priced shares or small companies, pass its limits as `min_price_usd`, `min_price_gbp` (pounds), `min_price_eur` and `min_market_cap_m` (millions of the base currency) to `find_candidates` and `screen_universe`. Count how many candidates each rule rules out (the `excluded_by_` counts cover those limits, and for the goals `diversify` and `lower_heat` the outside_limits counts cover the market cap one; for the rest it is a sample of the returned rows) and name the two or three rules that block the most.
5. **What if.** For each blocking rule, rerun the same discovery calls with the parameters the relaxed rule would allow (for example without a price limit, a lower `min_market_cap_m`, which must be given because `diversify` and `lower_heat` have a floor of their own without it, a lower minimum composite score, another sector or asset type) and show what would become possible. Never present a what-if as a recommendation the policy already allows.

## Answer

- **Summary first**: is the policy sound, too tight, too loose or missing something, in two or three lines.
- **Findings table**: rule, what it does today (ideas blocked, breaches), the principle it serves or ignores, verdict (keep, tighten, loosen, add, remove).
- **Suggested edits**, each as the exact current text, the proposed text, the reason, and the risk the change takes on. Keep the operator's own wording where you can.
- **What would change**: the ideas each edit would let through, and any new breach it would create.
- **Data I wanted but did not get**.

The policy constrains recommendations, not discussion: discuss any rule freely, including whether it should exist. Make clear the edits are proposals; the operator applies any they accept in Settings → MCP Investment Policy.
