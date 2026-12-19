import pytest

from data_sources import finviz, health


@pytest.fixture(autouse=True)
def _fresh_health_state(monkeypatch):
    """Data Source Health keeps its open warnings and parse-failure counters per process; every test starts without any."""
    monkeypatch.setattr(health, "_open", None)
    monkeypatch.setattr(health, "_parse_failures", {})
    monkeypatch.setattr(health, "_redirects", {})
    monkeypatch.setattr(finviz, "_symbol_redirect_streak", 0)
