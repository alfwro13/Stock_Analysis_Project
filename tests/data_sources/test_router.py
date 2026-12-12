import pytest

from data_sources import router
from data_sources.types import Dataset, Market

D = Dataset.QUOTE_SNAPSHOT


def test_none_goes_to_the_next_source(fake_sources):
    a, b = fake_sources.add("a"), fake_sources.add("b")
    a.fail(D)
    b.answer(D, {"regular_price": 1.0})
    got = router.get(D, "VOD.L", purpose="display")
    assert got.source == "b" and got.value == {"regular_price": 1.0}
    assert len(a.calls) == 1 and len(b.calls) == 1


def test_an_empty_answer_is_authoritative_and_stops_the_walk(fake_sources):
    a, b = fake_sources.add("a"), fake_sources.add("b")
    a.answer(Dataset.NEWS, [])
    b.answer(Dataset.NEWS, [{"title": "x"}])
    got = router.get(Dataset.NEWS, "VOD.L", purpose="store")
    assert got is not None and got.value == [] and got.source == "a"
    assert b.calls == []


def test_every_source_failing_gives_none(fake_sources):
    a = fake_sources.add("a")
    a.fail(D)
    assert router.get(D, "VOD.L", purpose="store") is None


def test_an_excluded_ticker_never_reaches_an_adapter(fake_sources):
    a = fake_sources.add("a")
    a.answer(D, {})
    assert router.get(D, "UK10YG", purpose="display") is None
    assert router.get_many(D, ["UK10YG"], purpose="display") == {}
    assert fake_sources.calls() == []


def test_an_unsupported_dataset_and_market_never_reaches_an_adapter(fake_sources):
    a = fake_sources.add("a", routed=False)
    a.answer(D, {})
    fake_sources.route(D, Market.UK, "a")
    assert router.get(D, "GBPUSD=X", purpose="display") is None
    assert router.get(Dataset.NEWS, "VOD.L", purpose="display") is None
    assert router.get_many(Dataset.NEWS, ["VOD.L"], purpose="display") == {}
    assert a.calls == []


def test_a_source_that_does_not_declare_the_dataset_is_never_called(fake_sources):
    a, b = fake_sources.add("a"), fake_sources.add("b")
    a.capabilities = {}
    b.answer(D, {"regular_price": 2.0})
    assert router.get(D, "VOD.L", purpose="display").source == "b"
    assert a.calls == []


def test_an_unavailable_source_is_skipped(fake_sources):
    a, b = fake_sources.add("a"), fake_sources.add("b")
    a.unavailable_reason = "cooling down"
    a.answer(D, {"regular_price": 1.0})
    b.answer(D, {"regular_price": 2.0})
    assert router.get(D, "VOD.L", purpose="display").source == "b"
    assert a.calls == []


def test_params_reach_the_adapter(fake_sources):
    a = fake_sources.add("a")
    a.answer(Dataset.EARNINGS_DATES, [])
    router.get(Dataset.EARNINGS_DATES, "VOD.L", purpose="store", limit=4)
    assert a.calls == [("fetch", Dataset.EARNINGS_DATES, "VOD.L", {"limit": 4})]


@pytest.mark.parametrize("purpose", ["", "live", "STORE", None])
def test_an_unknown_purpose_is_rejected(fake_sources, purpose):
    a = fake_sources.add("a")
    with pytest.raises(ValueError):
        router.get(D, "VOD.L", purpose=purpose)
    with pytest.raises(ValueError):
        router.get_many(D, ["VOD.L"], purpose=purpose)
    assert a.calls == []


@pytest.mark.parametrize("purpose", ["store", "display", "check"])
def test_the_three_purposes_are_accepted(fake_sources, purpose):
    fake_sources.add("a").answer(D, {})
    assert router.get(D, "VOD.L", purpose=purpose) is not None


def test_get_many_makes_one_bulk_call_and_falls_back_per_ticker_for_misses(fake_sources):
    bulk = fake_sources.add("bulk", bulk=True)
    slow = fake_sources.add("slow")
    bulk.answer(Dataset.DAILY_BARS, "bars-A", "AAA.L")
    bulk.fail(Dataset.DAILY_BARS, "BBB.L")
    slow.answer(Dataset.DAILY_BARS, "bars-B", "BBB.L")
    got = router.get_many(Dataset.DAILY_BARS, ["AAA.L", "BBB.L", "CCC.L"], purpose="store", period="1y")
    assert {t: f.value for t, f in got.items()} == {"AAA.L": "bars-A", "BBB.L": "bars-B"}
    assert bulk.calls == [("fetch_many", Dataset.DAILY_BARS, ["AAA.L", "BBB.L", "CCC.L"], {"period": "1y"})]
    assert [c[2] for c in slow.calls] == ["BBB.L", "CCC.L"]


def test_get_many_without_a_bulk_source_goes_per_ticker(fake_sources):
    a = fake_sources.add("a")
    a.answer(Dataset.DAILY_BARS, "bars")
    got = router.get_many(Dataset.DAILY_BARS, ["AAA.L", "BBB.L"], purpose="store")
    assert set(got) == {"AAA.L", "BBB.L"}
    assert [c[0] for c in a.calls] == ["fetch", "fetch"]


def test_get_many_drops_excluded_tickers_and_keeps_the_rest(fake_sources):
    bulk = fake_sources.add("bulk", bulk=True)
    bulk.answer(Dataset.DAILY_BARS, "bars")
    got = router.get_many(Dataset.DAILY_BARS, ["AAA.L", "UK10YG"], purpose="store")
    assert set(got) == {"AAA.L"}
    assert bulk.calls[0][2] == ["AAA.L"]


class TestBackgroundFallback:
    """Sources in registry.BACKGROUND_FALLBACKS are asked only through get_background(), never by get() or get_many()."""

    @pytest.fixture
    def slow(self, fake_sources, monkeypatch):
        source = fake_sources.add("slow", bulk=True, routed=False)
        monkeypatch.setattr(router.registry, "BACKGROUND_FALLBACKS", {(D, Market.US): ("slow",)})
        source.answer(D, {"regular_price": 3.0}, ticker="AAPL")
        return source

    def test_get_never_asks_a_background_source(self, fake_sources, slow):
        fake_sources.route(D, Market.US, "main")
        fake_sources.add("main").fail(D)
        assert router.get(D, "AAPL", purpose="store") is None
        assert router.get_many(D, ["AAPL"], purpose="store") == {}
        assert slow.calls == []

    def test_only_markets_with_a_background_source_are_asked(self, slow):
        assert router.background_tickers(D, ["AAPL", "VOD.L", "^GSPC", "UK10YG", "AAPL"]) == ["AAPL"]
        assert {t: f.source for t, f in router.get_background(D, ["AAPL", "MSFT", "VOD.L"]).items()} == {"AAPL": "slow"}
        assert [c[2] for c in slow.calls] == [["AAPL", "MSFT"]]

    def test_an_unavailable_background_source_gets_nothing(self, slow):
        slow.unavailable_reason = "disabled"
        assert router.background_tickers(D, ["AAPL"]) == [] and router.get_background(D, ["AAPL"]) == {}
        assert slow.calls == []
