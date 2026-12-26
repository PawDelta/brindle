"""When a limit counts: only an account-wide one, measured at 97% or more, through the normal supervisor sweep."""

import pytest

from brindle import bus, config, provider_health, provider_switch as ps, quota
from test_provider_switch import HOUR, NOW, _order, _session, spawned, world


def _low(provider, used=75):
    return quota.Quota(provider, [quota.Window(used, NOW + HOUR, 120)], updated_at=NOW)


@pytest.mark.parametrize("early", [
    pytest.param("forecast", marks=pytest.mark.variant("a window on course to run out is no limit yet")),
    pytest.param("one_model", marks=pytest.mark.variant("one model's full cap leaves the account's plan usable")),
])
@pytest.mark.parametrize("setting", ["ask", pytest.param("auto", marks=pytest.mark.variant(
    "consent to switch at the limit is no consent to switch before it"))])
def test_nothing_is_offered_or_moved_before_97_percent_of_the_account(db, repo, world, spawned, monkeypatch,
                                                                     setting, early):
    monkeypatch.setattr(ps, "_supervisor_model", lambda *args: "fable")
    _session(db, repo)
    _order(repo, "claude", "codex")
    config.set_user("quota_switch", setting)

    def sweep(tick, used):
        world["quotas"]["claude"] = _low("claude", used)
        if early == "one_model":
            world["quotas"]["claude"].windows.append(quota.Window(100, NOW + 2 * HOUR, 10080, "Fable"))
        quota.path().touch()
        ps.sweep(db, NOW + tick)

    for tick, used in enumerate((40, 96) if early == "one_model" else (75, 96)):
        sweep(tick, used)
        assert spawned == [] and ps.inbox_items(db, None, now=NOW + tick) == []
        assert bus.tail(db, kinds=("provider_switch.waiting",), root_id="root") == []
    sweep(2, 97)
    [card] = ps.inbox_items(db, None, now=NOW + 2)
    assert (len(spawned), card.kind) == ((1, ps.KIND_BACK) if setting == "auto" else (0, ps.KIND_OFFER))


@pytest.mark.variant("a target as full as the provider left would only send the session on again")
def test_a_backup_at_97_percent_is_passed_over(db, repo, world, spawned):
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    _order(repo, "claude", "codex", "antigravity")
    world["quotas"] = {p: _low(p, 97) for p in ("claude", "codex")}
    ps.sweep(db, NOW)
    ps.sweep(db, NOW + 1)
    assert [call["provider_name"] for call in spawned] == ["antigravity"]


@pytest.mark.variant("A missing reset must neither hide source exhaustion nor make a full destination eligible.")
def test_full_window_without_reset_switches_to_provider_with_room(db, repo, world, spawned, monkeypatch):
    from brindle import agents

    monkeypatch.setattr(agents, "pause", lambda db, root_id, **kw: db.update_agent(root_id, status="paused"))
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    _order(repo, "claude", "codex", "antigravity")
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


@pytest.mark.variant("a session still working near its limit isn't waiting, and a wait ends with its limit or its session's turn")
@pytest.mark.parametrize("ends", ["quota", pytest.param("paused", marks=pytest.mark.variant(
    "a paused session is skipped by the sweep, which must still end its wait"))])
def test_a_wait_is_kept_on_the_session_until_it_is_over(db, repo, world, spawned, ends):
    _session(db, repo)
    world["installed"] = {"claude"}

    def told(tick, used, resets_at=None):
        world["quotas"]["claude"] = quota.Quota("claude", [quota.Window(used, resets_at)], updated_at=NOW + tick)
        quota.path().touch()
        ps.sweep(db, NOW + tick)
        kinds = [event["kind"] for event in bus.tail(db, root_id="root")]
        return ps.quota_wait(db, "root"), kinds.count("provider_switch.waiting"), kinds.count("provider_switch.wait_over")

    reset = NOW + 3600
    assert told(0, 98, reset) == (None, 0, 0)
    assert [told(tick, 100) for tick in (1, 2)] == [({"reset": 0.0, "stays": False}, 1, 0)] * 2
    assert told(3, 100, reset) == ({"reset": reset, "stays": False}, 2, 0)
    with db.tx() as c:
        c.execute("DELETE FROM events")     # pruned, as after a day
    if ends == "paused":
        db.update_agent("root", status="paused")
    assert [told(tick, 100 if ends == "paused" else 20) for tick in (4, 5)] == [(None, 0, 1)] * 2


@pytest.mark.variant("A 429 with a ready target must stay put, and a later confirmed limit must survive waiting for a target.")
def test_rate_limit_alone_waits_for_confirmation_and_eligible_target(db, repo, world, spawned):
    _session(db, repo)
    config.set_user("quota_switch", "auto")
    _order(repo, "claude", "codex")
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
