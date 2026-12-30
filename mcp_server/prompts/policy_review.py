from ..server import server
from .shared import DATA_GAPS_SECTION, GROUND_RULES, POLICY_FLOORS_TEXT, policy_step


@server.prompt(
    name="policy_review", title="Review my policy",
    description="Tests the investment policy against sound investing principles and the current portfolio, finds the rules that block the most ideas, and proposes edits as before and after. Read-only analysis; I apply any edit in Settings.",
)
def policy_review() -> str:
    return (
        "Review my investment policy and tell me what to change.\n\n"
        f"{GROUND_RULES}\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()} If it is not configured, offer to draft one section by section from my answers instead of the steps below; if it is not loaded, say why and stop, because I fix the file in Settings first.\n"
        "2. Check each section against mainstream investing principles (diversification and concentration caps, position sizing, "
        "time horizon and cash buffer, valuation discipline, dip versus broken story, no news chasing, costs and tax wrappers, "
        "behavioural checks). Say for each whether the policy covers it, covers it too loosely, or not at all, and name rules that contradict each other.\n"
        "3. Call get_holdings() and get_xray() for every limit the portfolio breaks or nearly breaks today, per account, with the figure.\n"
        "4. Call get_heat_index() for the Portfolio Heat Index and its top risk contributors.\n"
        '5. Call find_candidates(goal=["diversify", "lower_heat", "add_to_watchlist"]), '
        f"then screen_universe(). {POLICY_FLOORS_TEXT} Count how many candidates each policy rule rules out among the returned rows, with the excluded_by counts for the limits you passed (for diversify and lower_heat, outside_limits counts the market cap one). Name the two or three rules that block the most.\n"
        "6. For each blocking rule, call the same tools again with the parameters the relaxed rule would allow and show what would become possible; give a relaxed market cap limit as a lower min_market_cap_m, because diversify and lower_heat have a floor of their own without it. "
        "A what-if is never a recommendation the policy already allows.\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Summary: sound, too tight, too loose or missing something, in two or three lines.\n"
        "2. Findings: one row per rule: what it does today (ideas blocked, breaches), the principle it serves or ignores, and keep, tighten, loosen, add or remove.\n"
        "3. Suggested edits: the exact current text, the proposed text, the reason and the risk the change takes on, keeping my wording where you can.\n"
        "4. What would change: the ideas each edit would let through and any new breach it would create.\n"
        f"5. {DATA_GAPS_SECTION}"
    )
