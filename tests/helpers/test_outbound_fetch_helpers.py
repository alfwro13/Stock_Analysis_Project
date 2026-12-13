"""fetch_body response_headers and error_body, with requests.Session replaced so no socket is opened."""
import io
from unittest.mock import patch

import pytest
import requests

from helpers import outbound_fetch_helpers as fetch_helpers

PUBLIC_IP = "93.184.216.34"
URL = "https://api.example.test/v3/export?x=1"


def _response(status, body=b"", headers=None):
    resp = requests.Response()
    resp.status_code = status
    resp.headers.update(headers or {})
    resp.raw = io.BytesIO(body)
    resp.url = URL
    return resp


class _Session:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def mount(self, *args):
        pass

    def get(self, *args, **kwargs):
        return self.response


def _fetch(response, **kwargs):
    with patch.object(fetch_helpers, "_resolve", return_value=[PUBLIC_IP]), \
         patch.object(fetch_helpers.requests, "Session", return_value=_Session(response)):
        return fetch_helpers.fetch_body(URL, {}, **kwargs)


def test_response_headers_are_filled_with_lower_case_names():
    seen = {"stale": "x"}
    body = _fetch(_response(200, b"a,b\n", {"X-Export-Rows": "7", "Retry-After": "5"}), response_headers=seen)
    assert body == "a,b\n"
    assert seen == {"x-export-rows": "7", "retry-after": "5"}


def test_headers_are_optional():
    assert _fetch(_response(200, b"ok")) == "ok"


def test_an_http_error_fills_the_headers_and_carries_the_body_head():
    seen = {}
    payload = b'{"code": "key-unknown"}'
    with pytest.raises(requests.HTTPError) as caught:
        _fetch(_response(401, payload, {"Retry-After": "30"}), response_headers=seen)
    assert caught.value.error_body == payload
    assert seen == {"retry-after": "30"}
    assert caught.value.response.status_code == 401


def test_the_error_body_is_capped_at_4_kb():
    with pytest.raises(requests.HTTPError) as caught:
        _fetch(_response(500, b"x" * 20000))
    assert len(caught.value.error_body) == 4096


@pytest.mark.parametrize("text", [
    "Request unsuccessful. Incapsula incident ID: 577000450309695573-123",
    "  Request unsuccessful. Incapsula incident ID: 12-3\n",
])
def test_a_bot_protection_page_is_recognised(text):
    assert fetch_helpers.is_block_page(text)


@pytest.mark.parametrize("text", [
    None,
    "",
    "Request unsuccessful. Incapsula incident ID: abc",
    "Shares fell. Request unsuccessful. Incapsula incident ID: 1-2",
    "Request unsuccessful. Incapsula incident ID: 1-2 and a real article follows.",
])
def test_other_text_is_not_a_bot_protection_page(text):
    assert not fetch_helpers.is_block_page(text)
