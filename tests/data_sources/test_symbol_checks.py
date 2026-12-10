"""names_agree and prices_agree: the checks every adapter uses to confirm a source symbol names the local listing."""
import pandas as pd

from data_sources import symbol_checks


class TestNamesAndPrices:
    def test_names_agree(self):
        assert symbol_checks.names_agree("BP p.l.c.", "BP PLC")
        assert symbol_checks.names_agree("Lloyds Banking Group plc", "Lloyds Banking Group PLC")
        assert not symbol_checks.names_agree("Vodafone Group plc", "Barclays PLC")
        assert symbol_checks.names_agree("Vodafone Group plc", None)
        assert symbol_checks.names_agree(None, "Barclays PLC")

    def _local(self, closes, start="2031-01-01"):
        return pd.Series(closes, index=pd.date_range(start, periods=len(closes), tz="UTC"))

    def test_prices_agree_within_tolerance(self):
        vendor_closes = pd.Series([100.0, 101.0, 102.0], index=pd.date_range("2031-01-01", periods=3))
        assert symbol_checks.prices_agree(vendor_closes, self._local([100.5, 100.5, 102.5])) is True
        assert symbol_checks.prices_agree(vendor_closes, self._local([200.0, 202.0, 204.0])) is False

    def test_prices_agree_none_when_too_little_overlap(self):
        vendor_closes = pd.Series([100.0, 101.0], index=pd.date_range("2031-01-01", periods=2))
        assert symbol_checks.prices_agree(vendor_closes, self._local([100.0, 101.0])) is None
        assert symbol_checks.prices_agree(vendor_closes, None) is None
        assert symbol_checks.prices_agree(vendor_closes.iloc[0:0], self._local([1.0, 2.0, 3.0])) is None
