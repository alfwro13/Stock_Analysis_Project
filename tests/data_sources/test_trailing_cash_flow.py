"""data_sources.trailing_cash_flow: when the cash flow statement is asked for and what the dump keeps."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from constants import FUNDAMENTALS_MAX_AGE_DAYS, FUNDAMENTALS_REFRESH_DAYS
from data_sources import trailing_cash_flow as tcf
from helpers.fundamentals_helpers import TRAILING_CASH_FLOW_KEY as KEY

TICKER = "ZZTCF"
INFO = {"quoteType": "EQUITY", "sector": "Technology", "mostRecentQuarter": 1000}
ANSWER = {"as_of": "2026-06-30", "Free Cash Flow": 80.0, "Operating Cash Flow": 100.0, "Capital Expenditure": -20.0, "Stock Based Compensation": 7.0}
FIGURES = ("free_cash_flow", "operating_cash_flow", "capital_expenditure", "stock_compensation")


@pytest.fixture(autouse=True)
def dump_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("config.FUNDAMENTALS_DIR", tmp_path)
    return tmp_path


def _stamp(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _block(days_ago=0, quarter=1000):
    return {"fetched_at": _stamp(days_ago), "quarter": quarter, "as_of": "2026-03-31",
            "free_cash_flow": 1.0, "operating_cash_flow": 2.0, "capital_expenditure": -1.0, "stock_compensation": None}


def _store(dump_dir, block):
    (dump_dir / f"{TICKER}.json").write_text(json.dumps({**INFO, KEY: block}))


def _stored(dump_dir):
    return json.loads((dump_dir / f"{TICKER}.json").read_text())


def _fetch(info=INFO, answer=ANSWER):
    with patch.object(tcf.yahoo_engine, "get_ticker_info", return_value=info), \
         patch.object(tcf.yahoo_engine, "get_trailing_cash_flow", return_value=answer) as call:
        return tcf.fetch_dump(TICKER), call


def test_stores_the_statement_without_touching_the_cached_info(dump_dir):
    info = dict(INFO)
    result, call = _fetch(info)
    block = result[KEY]
    assert (block["quarter"], block["as_of"]) == (1000, "2026-06-30")
    assert [block[name] for name in FIGURES] == [80.0, 100.0, -20.0, 7.0]
    assert _stored(dump_dir) == result
    assert info == INFO
    call.assert_called_once_with(TICKER, retry_rate_limit=False)
    assert tcf.missing(result) is False


def test_a_recent_block_of_the_same_quarter_is_reused_without_a_call(dump_dir):
    block = _block(FUNDAMENTALS_REFRESH_DAYS - 1)
    _store(dump_dir, block)
    result, call = _fetch()
    call.assert_not_called()
    assert result[KEY] == block == _stored(dump_dir)[KEY]


@pytest.mark.parametrize("block_args", [{"quarter": 999}, {"days_ago": FUNDAMENTALS_REFRESH_DAYS + 1}], ids=["new quarter", "aged block"])
def test_a_new_quarter_or_an_older_block_is_asked_for_again(dump_dir, block_args):
    _store(dump_dir, _block(**block_args))
    result, call = _fetch()
    call.assert_called_once()
    assert result[KEY]["free_cash_flow"] == 80.0


@pytest.mark.parametrize("answer", [None, {}], ids=["failed", "empty"])
def test_a_stored_block_outlives_a_call_without_figures(dump_dir, answer):
    block = _block(FUNDAMENTALS_MAX_AGE_DAYS - 1)
    _store(dump_dir, block)
    result, call = _fetch(answer=answer)
    call.assert_called_once()
    assert result[KEY] == block == _stored(dump_dir)[KEY]


@pytest.mark.parametrize("answer", [None, {}], ids=["failed", "empty"])
def test_an_over_age_block_is_not_kept(dump_dir, answer):
    _store(dump_dir, _block(FUNDAMENTALS_MAX_AGE_DAYS + 1))
    result, _ = _fetch(answer=answer)
    assert result == _stored(dump_dir)
    assert tcf.missing(result) is (answer is None)
    if answer is not None:
        assert [result[KEY][name] for name in FIGURES] == [None] * 4


def test_a_failed_call_with_nothing_stored_leaves_the_statement_missing(dump_dir):
    result, _ = _fetch(answer=None)
    assert result == INFO == _stored(dump_dir)
    assert tcf.missing(result) is True


def test_an_empty_answer_with_nothing_stored_writes_a_block_without_figures(dump_dir):
    result, _ = _fetch(answer={})
    assert [result[KEY][name] for name in FIGURES] == [None] * 4 and result[KEY]["as_of"] is None
    assert tcf.missing(_stored(dump_dir)) is False


@pytest.mark.parametrize("info", [{"quoteType": "ETF"}, {"quoteType": "EQUITY", "sector": "Financial Services"}], ids=["fund", "lender"])
def test_no_statement_is_asked_for_a_fund_or_a_lender(dump_dir, info):
    result, call = _fetch(info)
    call.assert_not_called()
    assert result == info == _stored(dump_dir) and tcf.missing(result) is False


@pytest.mark.parametrize("info", [None, {}, {"regularMarketPrice": 1}])
def test_an_unusable_info_answer_leaves_the_file(dump_dir, info):
    _store(dump_dir, _block())
    before = _stored(dump_dir)
    result, call = _fetch(info)
    assert result is None and _stored(dump_dir) == before
    call.assert_not_called()


def test_an_unreadable_dump_is_replaced(dump_dir):
    (dump_dir / f"{TICKER}.json").write_text("{not json")
    result, _ = _fetch()
    assert result[KEY]["free_cash_flow"] == 80.0 and _stored(dump_dir) == result
