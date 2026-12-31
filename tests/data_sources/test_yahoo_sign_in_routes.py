"""POST /api/data-sources/yahoo-sign-in and /yahoo-sign-in/test."""
import os
from unittest.mock import MagicMock

import pytest

from data_sources import yahoo_account

ROUTE = "/api/data-sources/yahoo-sign-in"


@pytest.fixture(autouse=True)
def env_file(monkeypatch, tmp_path):
    monkeypatch.setattr("api.routes_auth.BASE_DIR", tmp_path)
    monkeypatch.setenv("YAHOO_COOKIE_T", "old-t")
    monkeypatch.setenv("YAHOO_COOKIE_Y", "old-y")
    monkeypatch.setattr(yahoo_account, "cookies_changed", MagicMock())
    return tmp_path / ".env"


def _cookies():
    return os.environ["YAHOO_COOKIE_T"], os.environ["YAHOO_COOKIE_Y"]


def test_both_cookies_are_saved_and_never_sent_back(client, step_up_headers, env_file):
    answer = client.post(ROUTE, json={"cookie_t": "z=abc&d=1", "cookie_y": "v=1&n=xyz"}, headers=step_up_headers)
    assert answer.status_code == 200 and "abc" not in answer.text
    assert _cookies() == ("z=abc&d=1", "v=1&n=xyz") and "z=abc&d=1" in env_file.read_text()
    yahoo_account.cookies_changed.assert_called_once()
    page = client.get("/settings")
    assert page.status_code == 200 and "z=abc" not in page.text and "n=xyz" not in page.text


def test_clear_removes_both(client, step_up_headers):
    assert client.post(ROUTE, json={"clear": True}, headers=step_up_headers).status_code == 200
    assert _cookies() == ("", "")


@pytest.mark.parametrize("body, status", [
    ({"cookie_t": "a"}, 400), ({"cookie_y": "a"}, 400), ({}, 200), ({"cookie_t": "a; b", "cookie_y": "c"}, 422), ({"cookie_t": "a\nb", "cookie_y": "c"}, 422)])
def test_a_body_that_is_not_one_sign_in_changes_nothing(client, step_up_headers, body, status):
    assert client.post(ROUTE, json=body, headers=step_up_headers).status_code == status
    assert _cookies() == ("old-t", "old-y")


@pytest.mark.parametrize("problem, works, status, text", [
    (None, True, 200, "works"), ("sign-in expired", True, 200, "works"), (None, False, 400, "signed out"),
    ("no cookies", True, 400, "no cookies"), (None, RuntimeError("secret detail"), 400, "Try again")])
def test_the_test_button_says_what_yahoo_answered(client, step_up_headers, monkeypatch, problem, works, status, text):
    monkeypatch.setattr(yahoo_account, "unavailable", lambda even_when_off=False: problem)
    monkeypatch.setattr(yahoo_account, "signed_in_chart_has_bars", MagicMock(side_effect=[works]))
    answer = client.post(ROUTE + "/test", headers=step_up_headers)
    assert answer.status_code == status and text in answer.text and "secret detail" not in answer.text
    assert yahoo_account.cookies_changed.called == (problem == "sign-in expired")


@pytest.mark.parametrize("cookie, status, text", [("a", 200, "Switch it on"), ("", 400, "no cookies")])
def test_the_sign_in_can_be_tested_before_it_is_switched_on(client, step_up_headers, monkeypatch, cookie, status, text):
    monkeypatch.setattr(yahoo_account, "_settings", lambda: {"enabled": False, "requests_per_day": 0})
    monkeypatch.setattr(yahoo_account, "_lapsed", bool(cookie))
    monkeypatch.setenv("YAHOO_COOKIE_T", cookie)
    chart = MagicMock(return_value=True)
    monkeypatch.setattr(yahoo_account, "signed_in_chart_has_bars", chart)
    answer = client.post(ROUTE + "/test", headers=step_up_headers)
    assert answer.status_code == status and text in answer.text
    assert chart.called == yahoo_account.cookies_changed.called == bool(cookie)
