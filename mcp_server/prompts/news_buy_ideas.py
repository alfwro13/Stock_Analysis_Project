from ..server import server
from .shared import DATA_GAPS_SECTION, NEWS_IDEA_RULES, policy_step


@server.prompt(
    name="news_buy_ideas", title="Buy ideas from the news",
    description="Reads the market-wide and Portfolio, Watchlist and Markets news, finds the companies with a concrete story, researches them and judges each as supported by the data, priced in, hype or worth watching first; nothing is added to the Watchlist unless I ask in chat.",
)
def news_buy_ideas() -> str:
    return (
        "Find buy ideas in the news and check them against the data.\n\n"
        f"{NEWS_IDEA_RULES}\n\n"
        "Do these steps in this order:\n"
        f"1. {policy_step()}\n"
        '2. Call get_news(ticker="MARKET") for the market-wide stories, then get_news() without a ticker for the Portfolio, Watchlist and Markets index stories.\n'
        "3. Keep stories that name a company and a concrete, checkable cause: results ahead of expectations with raised guidance, a large contract or approval, "
        "an analyst change with a stated reason, a new product with numbers. Skip generic \"stocks to buy now\" pieces, price-move stories with no cause and promotional pieces. "
        "Read the two or three strongest with get_article(article_id=<id from get_news>).\n"
        "4. Call find_ticker(query=<company>) for every company named in a kept story, the market-wide stories included; never judge a company from its headline alone. Drop the ones I already hold (a news note on a holding belongs in the answer, not in the ideas) "
        "and flag the ones already on my Watchlist. If a name is ambiguous, keep the listing on the exchange the story is about.\n"
        "5. I asked for new buys, so ideas outside my Portfolio and Watchlist come first: take at least one from the market-wide stories through find_ticker(query=<company>) and research_tickers(tickers=[...]) before judging my Watchlist names. "
        "If no kept story names a company outside them, say so in the verdict and under \"Data I wanted but did not get\", rather than answering from my Watchlist alone.\n"
        "6. Call research_tickers(tickers=[...]) with the ideas whose data is missing or behind, no more than the per-call limit set in Settings (the call is refused above it); a ticker researched recently is skipped. "
        "If the client tracks the call as a task, wait for it; otherwise check each ticker's research part in get_ticker_snapshot. "
        "If research is not enabled, carry on with the data there is and say which data was missing.\n"
        "7. Call get_ticker_snapshot(ticker=<ticker>) for each idea: valuation and Reverse DCF, fundamentals, quality, ML Confidence, signals, trend, 52-week position "
        "and the move since the story. Ask whether the price already moved on the news and whether the numbers support the story's claim.\n"
        "8. Call get_market_regime() and get_heat_index(); they set the size and pace, not whether to answer.\n"
        "9. For each idea the data supports, ask me for the amount if I have not said, propose an account and amount within the caps and call "
        "pretrade_check(ticker=<ticker>, side=\"buy\", amount=<amount>). A warn or reject is part of the answer, not a reason to hide the idea.\n\n"
        "Give each idea exactly one verdict: supported by the data (the numbers back the story and the valuation leaves room); priced in (the story holds but the price "
        "already moved and the valuation is stretched); hype (no numbers behind the story, or the data contradicts it); or watch first (worth owning but still falling; "
        "suggest watching it with Dip Radar before buying).\n\n"
        "Then answer with these sections, in this order:\n"
        "1. Verdict: which news ideas, if any, are worth buying now.\n"
        "2. Ideas: one row per idea: ticker, the story and its date, on the Watchlist or not, the verdict, the figures behind it, the pretrade_check result, "
        "the case against and what would change your mind.\n"
        "3. Headlines left out: one line each on why.\n"
        "4. Confidence (low, medium, high).\n"
        "5. What to approve: ask me which ideas to add to the Watchlist. Only after I name them, call change_watchlist for each and show me its summary and change_id. "
        "Buying stays with me.\n"
        f"6. {DATA_GAPS_SECTION}"
    )
