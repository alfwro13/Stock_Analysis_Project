# GUI name: "Dash Menu". Prompt builder for the Dash Menu panel's AI button (GET /api/mcp-dash-menu/ai-prompt).
from accounts.accounts_engine import get_combined_holdings
from constants import ACCOUNT_NAME_MAX_CHARS, MCP_DASH_MENU_MAX_ITEMS, MCP_DASH_MENU_QUESTION_MAX_CHARS, MCP_DISCOVERY_NAME_MAX_CHARS
from db.database import get_watchlist_tickers
from mcp_server.dash_menu import menu_text, playbooks, stored_menu
from utils import clean_display_text


def _portfolio_lines() -> list:
    by_account: dict = {}
    for holding in get_combined_holdings().values():
        name = clean_display_text(holding.get("company_name") or holding["ticker"], MCP_DISCOVERY_NAME_MAX_CHARS)
        for account in holding.get("accounts") or [{}]:
            account_name = clean_display_text(account.get("name") or "Unnamed account", ACCOUNT_NAME_MAX_CHARS)
            by_account.setdefault(account_name, []).append(f"{holding['ticker']} ({name})")
    lines = [f"- {account}: {len(rows)} positions: " + ", ".join(sorted(rows)) for account, rows in sorted(by_account.items())]
    return lines or ["- No open positions."]


def generate_prompt() -> str:
    entries = stored_menu()
    catalogue = playbooks()
    playbook_lines = [f"- {name} ({entry['kind']}): {entry['title']}. {entry['description']}" for name, entry in sorted(catalogue.items())]
    return "\n".join([
        "You are helping me tune the Dash menu of my self-hosted portfolio dashboard. My AI assistant reaches the dashboard through its MCP Server; "
        "when I say \"Dash menu\" it shows these questions, and each picked question runs with its playbook (a skill the assistant loads, or a prompt whose steps it follows).",
        "",
        "## My current menu (one line each: Question | playbook)",
        menu_text(entries) or "(empty)",
        "",
        "## Playbooks available (name (kind): title. purpose)",
        *playbook_lines,
        "",
        "## My portfolio (accounts and holdings)",
        *_portfolio_lines(),
        f"- Watchlist: {len(get_watchlist_tickers())} tickers.",
        "",
        "## What I want",
        f"Suggest a better menu of at most {MCP_DASH_MENU_MAX_ITEMS} questions that I would actually ask often, given these holdings and accounts. "
        "Pair each question with the playbook that answers it best, or no playbook when none fits. "
        "Keep questions short and in my voice.",
        "",
        "## Format rules",
        "- One line per question, written as: Question | playbook. The playbook part is optional; leave it out (and the |) when none fits.",
        f"- At most {MCP_DASH_MENU_MAX_ITEMS} lines; each question at most {MCP_DASH_MENU_QUESTION_MAX_CHARS} characters.",
        "- Use only playbook names from the list above, spelled exactly.",
        "",
        "Answer with the new menu first, in a single code block I can paste straight back into the Settings textarea, "
        "then one short line per change explaining why.",
    ])
