import pytest

from brindle import quota


DAY = 86400
OBSERVED = 1_800_000_000


def test_weekly_budget_orders_eligible_models(monkeypatch):
    monkeypatch.setattr(quota.time, "time", lambda: OBSERVED + 300)
    claude = quota.Quota("claude", [quota.Window(84, OBSERVED + 2.03 * DAY, 10080)], updated_at=OBSERVED)
    codex = quota.Quota("codex", [quota.Window(75, OBSERVED + 2.8 * DAY, 10080)], updated_at=OBSERVED)
    forecasts = {"sonnet": quota.forecast(claude), "gpt": quota.forecast(codex)}
    window, = forecasts["sonnet"].windows
    assert window.projected_percent == pytest.approx(84 / .71)
    assert window.remaining_per_day == pytest.approx(16 / 2.03)
    assert window.exhausts_at == pytest.approx(OBSERVED + (.71 * 7 * DAY) * 16 / 84, abs=.001, rel=0)
    assert forecasts["sonnet"].next_expiry == OBSERVED + 900
    order = ["sonnet", "local", "gpt"]
    assert quota.forecast_order(order, forecasts, {}) == ["gpt", "local", "sonnet"]
    codex.windows[0].used = 80
    forecasts["gpt"] = quota.forecast(codex)
    assert quota.forecast_order(order[::-1], forecasts, {}) == order
    forecasts["haiku"] = forecasts["sonnet"]
    assert quota.forecast_order(["sonnet", "haiku"], forecasts, {"sonnet": 2, "haiku": 1}) == ["haiku", "sonnet"]
    codex.windows = [quota.Window(57, OBSERVED + (300 - 171) * 60, 300)]
    forecasts["gpt"] = quota.forecast(codex)
    assert forecasts["gpt"].state == "on_track"
    assert forecasts["gpt"].windows[0].projected_percent == 100
    assert quota.forecast_order(order, forecasts, {}) == ["gpt", "local", "sonnet"]
    codex.windows[0].used += .001
    assert quota.forecast(codex).state == "shortfall"


def test_early_and_stale_observations_do_not_act(monkeypatch, tmp_path):
    now = OBSERVED
    monkeypatch.setattr(quota.time, "time", lambda: now)
    monkeypatch.setattr(quota, "path", lambda: tmp_path / "quota.json")
    early = quota.Window(20, now + 295 * 60, 300)
    quota.record("claude", [early], identity_key="account")
    reading = quota.get("claude", identity_key="account")
    assert quota.forecast(reading).state == "unknown"
    quota.record("claude", [quota.Window(70, now + 150 * 60, 300)], identity_key="account")
    assert quota.forecast(quota.get("claude", identity_key="account")).state == "shortfall"
    now += 1200
    # A limit-only store update preserves the original observation.
    quota.record("claude", None, identity_key="account")
    reading = quota.get("claude", identity_key="account")
    result = quota.forecast(reading)
    assert result.state == "unknown"
    window, = result.windows
    assert window.observed_at == OBSERVED
    assert window.projected_percent is None


def test_confirmed_limit_wins_over_shortfall():
    reading = quota.Quota("codex", [
        quota.Window(84, OBSERVED + 2.03 * DAY, 10080),
        quota.Window(100, OBSERVED + 3600, 300, "mini"),
    ], updated_at=OBSERVED)
    assert quota.forecast(reading, model="gpt", now=OBSERVED).state == "shortfall"
    limited = quota.forecast(reading, model="gpt-mini", now=OBSERVED)
    assert limited.state == "limited"
    assert limited.governing_window == "mini"
    reading.limited_until = OBSERVED + 60
    assert quota.forecast(reading, model="gpt", now=OBSERVED).state == "limited"
