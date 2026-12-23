"""Early consent and confirmed exhaustion through the normal supervisor sweep."""

import pytest

from brindle import bus, config, provider_health, provider_switch as ps, quota
from brindle.db import DB
from test_provider_switch import HOUR, NOW, _session, spawned, world


def _low(provider, used=75):
    return quota.Quota(provider, [quota.Window(used, NOW + HOUR, 120)], updated_at=NOW)


@pytest.mark.variant("a dismissed Stay must survive a forecast refresh and a reopened DB until the window is full")
def test_stay_survives_refresh_then_full_window_switches(db, repo, world, spawned):
    _session(db, repo)     # quota_switch isn't set: only an explicit "ask" stops the switch at the limit
    world["quotas"]["claude"] = _low("claude")
    ps.sweep(db, NOW)
    [card] = ps.inbox_items(db, str(repo), now=NOW)
    assert {c.id for c in card.choices} == {"switch", "stay"}
    assert spawned == []
    ps.dismiss(db, card.request_id, NOW)
    world["quotas"]["claude"] = _low("claude", 80)
    quota.path().touch()
    reopened = DB(db.path)
    try:
        ps.sweep(reopened, NOW + 1)
        assert ps.inbox_items(reopened, None, now=NOW + 1) == [] and spawned == []
    finally:
        reopened.conn.close()
    world["quotas"]["claude"] = _low("claude", 100)
    quota.path().touch()
    ps.sweep(db, NOW + 2)
    assert [call["provider_name"] for call in spawned] == ["codex"]


def test_early_switch_to_low_target_does_not_bounce(db, repo, world, spawned):
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    world["installed"] = {"claude", "codex"}
    world["quotas"] = {p: _low(p) for p in world["installed"]}
    [offer] = ps.sweep(db, NOW)
    new = ps.switch(db, offer.id, NOW)
    ps.sweep(db, NOW + 1)
    assert new.provider == "codex" and ps.open_offer(db, new.id) is None
    assert len(spawned) == 1


@pytest.mark.variant("A missing reset must neither hide source exhaustion nor make a full destination eligible.")
def test_full_window_without_reset_switches_to_provider_with_room(db, repo, world, spawned, monkeypatch):
    from brindle import agents

    monkeypatch.setattr(agents, "pause", lambda db, root_id, **kw: db.update_agent(root_id, status="paused"))
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    world["quotas"] = {p: quota.Quota(p, [quota.Window(100, None)], updated_at=NOW)
                       for p in ("claude", "codex")}
    ps.sweep(db, NOW)
    assert [call["provider_name"] for call in spawned] == ["antigravity"]
    [notice] = ps.inbox_items(db, None, now=NOW)
    assert "reset unknown" in notice.detail
    reading = world["quotas"]["claude"]
    for tick, used in enumerate((10, 100), start=1):
        reading.windows[0].used = used
        reading.updated_at = NOW + tick
        quota.path().touch()
        ps.sweep(db, NOW + tick)
    assert [call["provider_name"] for call in spawned] == ["antigravity", "claude", "antigravity"]


@pytest.mark.variant("a forecast's wait must not swallow the confirmed limit at the same reset, nor a wait the session worked past")
def test_wait_says_whether_it_is_only_forecast(db, repo, world, spawned):
    _session(db, repo)
    world["installed"] = {"claude"}

    def waits(tick, used):
        world["quotas"]["claude"] = _low("claude", used)
        quota.path().touch()
        ps.sweep(db, NOW + tick)
        return [e["payload"]["forecast"] for e in bus.tail(db, kinds=("provider_switch.waiting",), root_id="root")]

    assert waits(0, 75) == [True]
    # Same reset: the real limit must not be taken for the forecast already told.
    assert waits(1, 100) == [True, False]
    assert waits(2, 100) == [True, False]
    db.set_status("root", "processing")
    db.set_status("root", "idle")
    assert waits(3, 100) == [True, False, False]


@pytest.mark.variant("A 429 with a ready target must stay put, and a later confirmed limit must survive waiting for a target.")
def test_rate_limit_alone_waits_for_confirmation_and_eligible_target(db, repo, world, spawned):
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    provider_health.record_rate_limited("claude", now=NOW)
    ps.sweep(db, NOW)
    assert spawned == [] and ps.inbox_items(db, None, now=NOW) == []
    world["installed"] = {"claude"}
    world["quotas"]["claude"] = quota.Quota("claude", limited_until=NOW + HOUR)
    quota.path().touch()
    ps.sweep(db, NOW + 1)
    [waiting] = bus.tail(db, kinds=("provider_switch.waiting",), root_id="root")
    assert waiting["payload"]["reset"] == NOW + HOUR and spawned == []
    world["installed"].add("codex")
    quota.path().touch()
    ps.sweep(db, NOW + 2)
    assert [call["provider_name"] for call in spawned] == ["codex"]
