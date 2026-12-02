"""The provider-switch sweep only loads routes when its inputs change."""

from collections import Counter

import pytest

from brindle import config, provider_health, provider_switch, quota
from brindle.db import Agent, Workspace


@pytest.mark.parametrize("source", [
    "recorded_limit",
    pytest.param("usage_window", marks=pytest.mark.variant(
        "a stale usage sample lifts a limit before the window's reported reset")),
])
def test_sweep_skips_unchanged_inputs(db, monkeypatch, source):
    now = 1_800_000_000.0
    until = now + 3600
    updated_at = now
    calls = Counter()
    db.add_workspace(Workspace("ws", "/repo", "repo", "root", "main", None,
                               "/repo", None, "repo", now))

    def add_root(root_id, *, status="running", parent=None):
        db.add_agent(Agent(root_id, "ws", "supervisor", "claude", parent,
                           "interactive", status, f"@{root_id}", None, now))

    add_root("root")
    add_root("peer")
    add_root("paused", status="paused")
    add_root("done", status="done")
    add_root("worker", parent="root")

    def load_model(provider, repo_root, profile=None):
        calls["model"] += 1
        return "sonnet"

    def load_env(provider, repo_root, profile=None):
        calls["env"] += 1
        return None

    def targets(*args, **kwargs):
        calls["targets"] += 1
        return ["codex"]

    settings = config.user_settings

    def load_settings():
        calls["settings"] += 1
        return settings()

    monkeypatch.setattr(config, "user_settings", load_settings)
    monkeypatch.setattr(provider_switch, "_supervisor_model", load_model)
    monkeypatch.setattr(provider_switch, "_supervisor_env", load_env)
    monkeypatch.setattr(provider_switch, "_targets", targets)

    def get_quota(provider, **kwargs):
        if provider != "claude" or not quota.path().exists():
            return None
        if source == "recorded_limit":
            return quota.Quota(provider, [], limited_until=until)
        if kwargs["now"] - updated_at <= quota.CLAUDE_FRESH_SECONDS:
            return quota.Quota(provider, [quota.Window(100, until)], updated_at=updated_at)
        return None

    monkeypatch.setattr(quota, "get", get_quota)
    monkeypatch.setattr(quota, "_non_subscription_route", lambda *args, **kw: False)

    provider_switch.sweep(db, now)
    first = calls.copy()
    now += 30
    calls.clear()
    assert provider_switch.sweep(db, now) == []
    assert calls == {}
    assert first == {"model": 1, "env": 1, "settings": 1}

    quota.path().touch()
    assert {offer.root_id for offer in provider_switch.sweep(db, now)} == {"root", "peer"}
    assert calls["model"] == calls["env"] == calls["targets"] == 1

    calls.clear()
    now += 30
    assert provider_switch.sweep(db, now) == []
    assert calls == {}
    add_root("new")
    assert [offer.root_id for offer in provider_switch.sweep(db, now)] == ["new"]
    assert calls["model"] == calls["env"] == 1

    calls.clear()
    provider_health.path().touch()
    provider_switch.sweep(db, now)
    assert calls["model"] == calls["env"] == 1

    calls.clear()
    peer = provider_switch.open_offer(db, "peer")
    provider_switch.dismiss(db, peer.id, now)
    provider_switch.sweep(db, now)
    assert calls["model"] == calls["env"] == 1
    assert provider_switch.open_offer(db, "peer") is None

    calls.clear()
    next_check = until if source == "recorded_limit" else updated_at + quota.CLAUDE_FRESH_SECONDS + 1
    provider_switch.sweep(db, next_check)
    assert provider_switch.open_offer(db, "root") is None
    assert calls["model"] == calls["env"] == 1
