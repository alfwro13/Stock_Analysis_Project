from ..server import server
from .shared import ACCOUNT_ARGUMENT_TEXT, DATA_GAPS_SECTION, DIP_RADAR_RULES, policy_step


@server.prompt(
    name="dip_radar_follow_up", title="Follow up on Dip Radar",
    description="Reports on every Dip Radar monitor: which tickers show a bottom and whether it is a good time to buy, wait or drop them, and extends or stops monitors as needed. No arguments, so a scheduled task can run it.",
)
def dip_radar_follow_up() -> str:
    return (
        "Follow up on the Dip Radar monitors: is it a good time to buy any of them?\n\n"
        f"{DIP_RADAR_RULES}\n\n"
        "Dip Radar alerts when an intraday capitulation bottom forms: a timing signal, never a reason to own a ticker.\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        "2. Call get_dip_radar(). Take the monitors started over MCP first (started_by mcp), then mine (started_by operator), then those that ended "
        "in the last two days.\n"
        "3. For each ticker whose alert fired (last_fired_at set) or whose scan shows bottoming, call get_alerts(ticker=<ticker>), "
        "get_ticker_snapshot(ticker=<ticker>), get_news(ticker=<ticker>) and get_market_regime(). Judge it:\n"
        "   - good time to buy: the story is intact, the valuation still supports owning it, the price now is at "
        "or above the alert's price (the @ figure in the alert text), and the market backdrop is not getting worse;\n"
        "   - wait: the price has since fallen below the alert's price, or the market is still falling hard;\n"
        "   - drop it: the news since the start broke the story. Never average down into a broken story.\n"
        f"4. For each good time to buy, size it within the policy and call pretrade_check(ticker=<ticker>, side=\"buy\", amount=<amount>) ({ACCOUNT_ARGUMENT_TEXT}). If I have not given "
        "an amount, use the policy's normal position size and say so. Prefer a staged entry: part now, the rest once the bounce holds.\n"
        "5. For each monitor that has not fired, call get_news(ticker=<ticker>) and take its price and score from its scan: if it is still falling and the story holds, extend it with "
        "change_dip_radar(action=\"start\", ticker=<ticker>, days=<days>) within days_max; if the story broke or the price "
        "recovered without a bottom signal, stop it with change_dip_radar(action=\"stop\", ticker=<ticker>).\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Verdict: which tickers are a good time to buy now, if any.\n"
        "2. Monitors: one row each: ticker, who started it, fired at or latest score and its reasons, good time to buy, wait "
        "or drop it and why, the pretrade_check result.\n"
        "3. Monitor changes: each monitor you extended or stopped, with its change_id and whether I had started it.\n"
        "4. Policy and principle checks, and your confidence.\n"
        f"5. {DATA_GAPS_SECTION}"
    )
