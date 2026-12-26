import json
import time

import pytest

from brindle import (agents, autopilot, budget, cascade, limit_report, policy, profiles, provider_health, providers,
                     quota, subscription_usage, workspaces)
from brindle.config import RepoConfig, load_repo_config
from brindle.db import Agent

NOW = 1_800_000_000.0
RESET = NOW + 3600
WORKER = "dev.claude-sonnet"
REVIEWER = "review.claude-sonnet.high"


@pytest.fixture
def claude(db, repo, monkeypatch):
    now = [NOW]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(subscription_usage, "identity", lambda: "subscriber")
    monkeypatch.setattr(quota, "_key_billed", lambda provider, *, auth=None: False)

    def unavailable(provider, env=None):
        return None if provider == "claude" else "not installed"

    monkeypatch.setattr(agents, "unusable", unavailable)
    monkeypatch.setattr(providers, "unusable", unavailable)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr("brindle.local_setup.memory_problem", lambda profile: None)
    (repo / ".brindle").mkdir(exist_ok=True)
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("worker", ws.id, WORKER, "claude", None,
                       "assign", "processing", "@1", None, NOW))
    return ws, now


def _route(ws):
    cfg = RepoConfig(routing={"heavy": [WORKER, "dev.gpt"]}, routing_locked={"heavy": True},
                     routing_rules=False)
    return cascade.workers(cfg, ws.repo_root, "heavy")


def _review(ws):
    agents._reviewer_can_run(REVIEWER, ws, RepoConfig())


def _usage(used, *caps):
    quota.record("claude", [quota.Window(used, RESET, 300), *caps], source="status line")


@pytest.mark.variant("worker routing, not only review, must keep Claude at 92% with usage_limit 90 set")
def test_workers_route_near_limit_with_only_claude_available(claude, repo):
    ws, _ = claude
    (repo / ".brindle" / "config.json").write_text(json.dumps({
        "routing": {"heavy": [WORKER, "dev.gpt"]}, "routing_locked": {"heavy": True},
        "usage_limit": 90, "limit_headroom": 10,
    }))
    _usage(92, quota.Window(100, RESET, 10080, "Opus"))
    assert quota.fullest(quota.get("claude")).used == 92
    _review(ws)
    found = cascade.workers(load_repo_config(repo), ws.repo_root, "heavy")
    assert found.first == WORKER, found.skipped


@pytest.mark.parametrize("signal", [
    pytest.param("projection", marks=pytest.mark.variant("the removed projection rule must not come back and block at 90%")),
    pytest.param("notice", marks=pytest.mark.variant("the CLI notice used a separate closing trigger")),
    pytest.param("expired-429", marks=pytest.mark.variant("the 90% throttle rule outlasted the 429 cooldown")),
])
def test_reviewer_can_run_before_the_actual_cutoff(claude, db, signal):
    ws, now = claude
    if signal == "projection":
        now[0] -= 120
        _usage(82)
        now[0] = NOW
    _usage(92)
    if signal == "notice":
        agents.handle_hook(db, "worker", "notification", {"message": "Approaching usage limit"})
    elif signal == "expired-429":
        until = provider_health.record_rate_limited("claude")
        assert provider_health.check("claude").state == provider_health.RATE_LIMITED
        now[0] = until

    _review(ws)
    assert provider_health.closing("claude") is None
    assert provider_health.check("claude").ok
    found = _route(ws)
    assert found.first == WORKER, found.skipped


def test_quota_block_names_the_waiting_work_and_reset(claude):
    ws, _ = claude
    _usage(97)
    assert provider_health.closing("claude").until == RESET
    _review(ws)
    found = _route(ws)
    assert found.first == WORKER, found.skipped

    def assert_waiting(until):
        with pytest.raises(agents.AgentError) as blocked:
            _review(ws)
        found = _route(ws)
        assert found.first is None
        assert REVIEWER in str(blocked.value) and limit_report.when(until) in str(blocked.value)
        assert limit_report.when(until) in dict(found.skipped)[WORKER]

    assert_waiting(provider_health.record_rate_limited("claude"))
    quota.record_limit("claude", until=RESET)
    assert provider_health.check("claude").state == provider_health.LIMITED
    assert_waiting(RESET)


@pytest.mark.parametrize("preferred_block", [
    pytest.param("unavailable", marks=pytest.mark.variant("a signed-out fallback must still report the Claude reset")),
    pytest.param("policy", marks=pytest.mark.variant("the audited policy refusal has its own error return")),
    pytest.param("budget", marks=pytest.mark.variant("the budget refusal also creates an autopilot block")),
])
def test_exhausted_worker_routing_reports_the_fallback_reset(claude, db, repo, monkeypatch, preferred_block):
    ws, _ = claude
    settings = {
        "routing": {"heavy": ["dev.gpt"], "medium": [WORKER]}, "exclude_providers": ["native"],
    }
    if preferred_block != "unavailable":
        monkeypatch.setattr(providers, "unusable", lambda provider, env=None:
                            None if provider in ("codex", "claude") else "not installed")
    if preferred_block == "policy":
        class RefuseCodex(policy.PolicyPlugin):
            def check_assign(self, info):
                return policy.deny(f"{info.profile} is disallowed") if info.provider == "codex" else policy.allow()

            def check_merge(self, info):
                return policy.allow()

        monkeypatch.setattr(policy, "plugin", lambda *args: RefuseCodex())
    if preferred_block == "budget":
        settings["budget"] = {"task_usd": 1}
        monkeypatch.setattr(budget, "entitled", lambda: True)
        monkeypatch.setattr(budget, "estimate", lambda db, root, name, *args:
                            2 if profiles.load_profile(name, root).provider == "codex" else 0.5)
        db.add_autopilot("worker")
    (repo / ".brindle" / "config.json").write_text(json.dumps(settings))
    quota.record_limit("claude", until=RESET)

    with pytest.raises(autopilot.AutopilotError) as blocked:
        autopilot.choose_profile(db, "worker", ws.repo_root, task="Implement feature", weight="heavy")

    reason = str(blocked.value)
    if preferred_block == "policy":
        assert "dev.gpt is disallowed" in reason
    if preferred_block == "budget":
        ap = db.get_autopilot("worker")
        assert ap.state == "blocked"
        assert limit_report.when(RESET) in ap.note
    assert "dev.gpt" in reason and WORKER in reason and limit_report.when(RESET) in reason


def test_exhausted_reviewer_routing_reports_the_fallback_reset(claude, db):
    ws, _ = claude
    cfg = RepoConfig(review_profile="review.gpt", reviewer_fallbacks=[REVIEWER], routing_locked={"reviewer": True})
    quota.record_limit("claude", until=RESET)

    with pytest.raises(agents.AgentError) as blocked:
        agents._review_choice(db, ws, None, cfg)

    reason = str(blocked.value)
    assert "review.gpt" in reason and REVIEWER in reason and limit_report.when(RESET) in reason
