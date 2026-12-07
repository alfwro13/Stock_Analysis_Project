from typing import Any

from ..envelope import envelope, split_units
from ..resources import investment_policy as policy_resource
from ..server import READ_ONLY, server

_POLICY_UNITS = {
    "policy": f"Markdown written by the operator in Settings, the same text as the resource {policy_resource.POLICY_URI}",
    "as_of": "UTC time the operator last saved the policy",
}


_DESCRIPTION_TEXT = "The operator's investment policy (goals and horizon per account, risk tolerance, position, sector, country and currency limits, tax wrappers, never-do list, profit-taking style, preferred response format). Read-only."
_DESCRIPTION, _INLINE_UNITS = split_units(_DESCRIPTION_TEXT, _POLICY_UNITS)


@server.tool(name="get_investment_policy", annotations=READ_ONLY, description=_DESCRIPTION)
def get_investment_policy() -> dict[str, Any]:
    text, missing_line = policy_resource.policy_text()
    try:
        saved_at = policy_resource.POLICY_PATH.stat().st_mtime if missing_line is None else None
    except OSError:
        saved_at = None
    return envelope({"policy": text}, as_of=saved_at, units=_INLINE_UNITS, missing=[missing_line] if missing_line else [], behind=False)
