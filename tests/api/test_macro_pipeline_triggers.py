"""The macro data routes' background bodies: Initialize and Run Now refresh the calendar, indicators and regimes."""
from unittest.mock import patch

import pytest

from api import routes_triggers


def _run(body, calls, fail=False):
    def step(name):
        def record():
            calls.append(name)
            if fail and name == "indicators":
                raise ValueError("boom")
        return record

    with patch.object(routes_triggers, "update_macro_calendar", side_effect=step("calendar")), \
         patch.object(routes_triggers, "update_macro_indicators", side_effect=step("indicators")), \
         patch.object(routes_triggers, "update_config_atomic") as config, \
         patch.object(routes_triggers, "log_notification") as notify, \
         patch("macro.regime_engine.calculate_systemic_macro_threat", side_effect=step("threat")), \
         patch("macro.regime_engine.calculate_market_regime", side_effect=step("regime")):
        body()
    return config, notify


@pytest.mark.parametrize("body", [routes_triggers.bg_run_macro_pipeline, routes_triggers.bg_init_macro_pipeline])
def test_the_pipeline_refreshes_calendar_indicators_and_regimes_in_order(body):
    calls = []
    config, notify = _run(body, calls)
    assert calls == ["calendar", "indicators", "threat", "regime"]
    assert notify.call_args.args[0] == "Success"
    assert config.called is (body is routes_triggers.bg_init_macro_pipeline)


@pytest.mark.parametrize("body", [routes_triggers.bg_run_macro_pipeline, routes_triggers.bg_init_macro_pipeline])
def test_a_failed_step_is_notified_and_leaves_the_engine_uninitialised(body):
    calls = []
    config, notify = _run(body, calls, fail=True)
    assert calls == ["calendar", "indicators"]
    assert notify.call_args.args[0] == "Error"
    config.assert_not_called()
