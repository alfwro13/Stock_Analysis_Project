"""Rejected tool arguments: the client gets per-field text built from the tool's input schema, never the caller's value or pydantic's wording (rule 23)."""
import pytest

from mcp_server.server import argument_error_text

from .helpers import call, error_text

SECRET = "SECRET-ARG-VALUE"


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("get_news", {"limit": SECRET}, "Invalid arguments: limit must be a whole number from 1 to 50."),
        ("get_news", {"limit": 51}, "Invalid arguments: limit must be a whole number from 1 to 50."),
        ("get_ticker_snapshot", {}, "Invalid arguments: ticker is required."),
        ("get_ticker_snapshot", {"ticker": {"ticker": SECRET}}, "Invalid arguments: ticker must be text of at most 64 characters."),
        ("get_ticker_snapshot", {"ticker": SECRET * 10}, "Invalid arguments: ticker must be text of at most 64 characters."),
        ("change_watchlist", {"action": SECRET}, "Invalid arguments: action must be one of add, remove; ticker is required."),
        ("find_ticker", {"query": ""}, "Invalid arguments: query must be text of 1 to 100 characters."),
        ("pretrade_check", {"ticker": "KO", "side": "buy", "amount": -1}, "Invalid arguments: amount must be a number above 0 and at most 1000000000000."),
        ("research_tickers", {"tickers": [SECRET * 10]}, "Invalid arguments: tickers must be a list of 1 to 10 items, each text of at most 64 characters."),
        ("get_watchlist", {"only_buy_recommended": SECRET}, "Invalid arguments: only_buy_recommended must be true or false."),
    ],
)
def test_rejected_arguments_get_per_field_text(mcp_client, tool, arguments, expected):
    response = call(mcp_client, tool, arguments)
    assert error_text(response) == expected
    body = response.text
    assert SECRET not in body and "input_value" not in body and "pydantic" not in body


def test_the_text_keeps_the_tool_name_prefix_of_other_tool_errors(mcp_client):
    text = call(mcp_client, "get_news", {"limit": 0}).json()["result"]["content"][0]["text"]
    assert text == "Error executing tool get_news: Invalid arguments: limit must be a whole number from 1 to 50."


def test_a_curated_tool_error_is_not_rewritten(mcp_client):
    assert error_text(call(mcp_client, "get_holdings", {"account": "no-such-account"})).startswith("Unknown account")


class TestArgumentErrorText:
    @staticmethod
    def _error(errors):
        class Fake:
            def errors(self):
                return errors
        return Fake()

    def test_a_field_outside_the_schema_is_never_named(self):
        schema = {"properties": {"days": {"type": "integer", "minimum": 1}}}
        errors = [{"loc": (SECRET,), "type": "extra_forbidden"}, {"loc": (), "type": "model_type"}]
        assert argument_error_text(schema, self._error(errors)) == "Invalid arguments."

    def test_a_union_of_two_real_types_names_no_type(self):
        schema = {"properties": {"x": {"anyOf": [{"type": "integer"}, {"type": "string"}]}}}
        assert argument_error_text(schema, self._error([{"loc": ("x",), "type": "int_type"}])) == (
            "Invalid arguments: x must be a value of the type in the tool's input schema."
        )

    def test_one_line_per_field_however_many_errors_it_has(self):
        schema = {"properties": {"x": {"anyOf": [{"type": "integer", "maximum": 5}, {"type": "null"}]}}}
        errors = [{"loc": ("x", "int"), "type": "less_than_equal"}, {"loc": ("x", "none"), "type": "none_required"}]
        assert argument_error_text(schema, self._error(errors)) == "Invalid arguments: x must be a whole number at most 5."
