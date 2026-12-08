from scheduling.scheduler_jobs import market_stress_alert_text


def test_the_ten_year_change_is_shown_in_basis_points():
    text = market_stress_alert_text({
        "score": 0.81, "date": "2026-12-04",
        "features": {"vix_level": 21.3, "spy_return": -1.2, "hyg_return": -0.4, "tnx_change": -0.054},
    })
    assert "10Y Δ: -5.4 bp | 2026-12-04" in text
