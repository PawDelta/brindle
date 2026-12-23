"""The provider-switch sweep only loads routes when its inputs change."""

import sys
from collections import Counter
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from brindle import (
    autopilot, config, keystore, preflight, provider_health, provider_switch, providers, quota, sessions, tmux,
)
from brindle.db import Agent, Workspace


@pytest.fixture(autouse=True)
def asks_first(brindle_home):
    """These tests read the sweep's offers, which it makes for a person who chose to be asked."""
    config.set_user("quota_switch", "ask")


def _install(bin_dir, *names):
    """Programs on ``bin_dir``: the multiplexer brindle runs (psmux on Windows) and ``names``,
    each as the platform finds it on PATH (an .exe on Windows)."""
    for name in (tmux._bin(), *names):
        (bin_dir / (name + (".exe" if sys.platform == "win32" else ""))).touch(mode=0o755)


def _workspace(db, repo, now):
    db.add_workspace(Workspace("ws", str(repo), "repo", "root", "main", None,
                               str(repo), None, "repo", now))


def _root(db, root_id, now, *, provider="claude", status="running", parent=None):
    db.add_agent(Agent(root_id, "ws", "supervisor", provider, parent,
                       "interactive", status, f"@{root_id}", None, now))


@pytest.mark.parametrize("source", [
    pytest.param("recorded_limit", marks=pytest.mark.variant(
        "an explicit limit with no usage windows must wake an unchanged sweep at its recorded reset")),
    pytest.param("usage_window", marks=pytest.mark.variant(
        "a stale usage sample lifts a limit before the window's reported reset")),
])
def test_sweep_skips_unchanged_inputs(db, monkeypatch, source):
    now = 1_800_000_000.0
    until = now + 3600
    updated_at = now
    calls = Counter()
    _workspace(db, "/repo", now)

    def add_root(root_id, *, status="running", parent=None):
        _root(db, root_id, now, status=status, parent=parent)

    add_root("root")
    add_root("peer")
    add_root("paused", status="paused")
    add_root("done", status="done")
    add_root("worker", parent="root")

    def load_model(provider, repo_root, profile=None):
        calls["model"] += 1
        return "sonnet"

    def load_route(provider, repo_root, profile=None):
        calls["route"] += 1
        return None, None

    def targets(*args, **kwargs):
        calls["targets"] += 1
        return {"codex": False}

    settings = config.user_settings

    def load_settings():
        calls["settings"] += 1
        return settings()

    monkeypatch.setattr(config, "user_settings", load_settings)
    monkeypatch.setattr(provider_switch, "_supervisor_model", load_model)
    monkeypatch.setattr(provider_switch, "_supervisor_route", load_route)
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
    assert first == {"model": 1, "route": 1, "settings": 1}

    quota.path().touch()
    assert {offer.root_id for offer in provider_switch.sweep(db, now)} == {"root", "peer"}
    assert calls["model"] == calls["route"] == calls["targets"] == 1

    calls.clear()
    now += 30
    assert provider_switch.sweep(db, now) == []
    assert calls == {}
    add_root("new")
    assert [offer.root_id for offer in provider_switch.sweep(db, now)] == ["new"]
    assert calls["model"] == calls["route"] == 1

    calls.clear()
    provider_health.path().touch()
    provider_switch.sweep(db, now)
    assert calls["model"] == calls["route"] == 1

    calls.clear()
    peer = provider_switch.open_offer(db, "peer")
    provider_switch.dismiss(db, peer.id, now)
    provider_switch.sweep(db, now)
    assert calls["model"] == calls["route"] == 1
    assert provider_switch.open_offer(db, "peer") is None

    calls.clear()
    next_check = until if source == "recorded_limit" else updated_at + quota.CLAUDE_FRESH_SECONDS + 1
    provider_switch.sweep(db, next_check)
    assert provider_switch.open_offer(db, "root") is None
    assert calls["model"] == calls["route"] == 1


@pytest.mark.variant("install, sign-in and repository policy changes must refresh offers without a quota change")
def test_sweep_refreshes_targets_after_install_signin_and_policy_changes(db, tmp_path, monkeypatch):
    now = 1_800_000_000.0
    repo = tmp_path / "repo"
    repo.mkdir()
    _workspace(db, repo, now)
    _root(db, "root", now)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install(bin_dir)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(preflight, "_binary", lambda provider: "codex" if provider == "codex"
                        else str(bin_dir / provider))
    signed_in = True
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None if signed_in else "signed out")
    monkeypatch.setattr(quota, "get", lambda provider, **kwargs: (
        quota.Quota(provider, [], limited_until=now + 3600) if provider == "claude" else None
    ))

    assert provider_switch.sweep(db, now) == []
    _install(bin_dir, "codex")
    [offer] = provider_switch.sweep(db, now + 30)
    assert offer.to_provider == "codex"
    assert [item.request_id for item in provider_switch.inbox_items(db, str(repo), now=now + 30)] == [offer.id]

    signed_in = False
    providers.invalidate_signed_in("codex")
    provider_switch.sweep(db, now + 60)
    assert provider_switch.inbox_items(db, str(repo), now=now + 60) == []

    signed_in = True
    providers.invalidate_signed_in("codex")
    provider_switch.sweep(db, now + 90)
    assert [item.request_id for item in provider_switch.inbox_items(db, str(repo), now=now + 90)] == [offer.id]

    config.set_repo(str(repo), "exclude_providers", ["codex"])
    provider_switch.sweep(db, now + 120)
    assert provider_switch.inbox_items(db, str(repo), now=now + 120) == []


@pytest.mark.variant("a replacement setting its own goal must wake the settled sweep and unblock a back offer")
def test_sweep_offers_to_return_after_replacement_sets_a_goal(db, repo, monkeypatch):
    now = 1_800_000_000.0
    _workspace(db, repo, now)
    _root(db, "old", now, status="paused")
    _root(db, "replacement", now, provider="codex")
    db.add_autopilot("replacement")
    db.update_autopilot("replacement", state="blocked", note=sessions.HANDED_AWAY + "another")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO provider_switches (id, root_id, kind, from_provider, to_provider, state, "
            "limited_until, new_root_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("original", "old", "switch", "claude", "codex", "done", now - 1, "replacement", now, now),
        )
    monkeypatch.setattr(provider_switch, "_targets", lambda *args, **kwargs: {"claude": False})
    monkeypatch.setattr(quota, "get", lambda *args, **kwargs: None)

    assert provider_switch.sweep(db, now) == []
    autopilot.set_goal(db, "replacement", "An independent goal", [("check", "true", None)])
    [back] = provider_switch.sweep(db, now + 30)
    assert (back.root_id, back.back_of) == ("replacement", "original")


@pytest.mark.variant("adding and removing a Gemini key in another process must invalidate cached target eligibility")
def test_sweep_refreshes_gemini_target_after_stored_key_changes(db, tmp_path, monkeypatch):
    now = 1_800_000_000.0
    _workspace(db, tmp_path, now)
    _root(db, "root", now)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _install(bin_dir, "agy")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(preflight, "_binary", lambda provider: "agy" if provider == "antigravity"
                        else str(bin_dir / provider))
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("BRINDLE_AGY_SETTINGS", str(tmp_path / "agy-settings.json"))
    providers.set_agy_gemini()
    monkeypatch.setattr(quota, "get", lambda provider, **kwargs: (
        quota.Quota(provider, [], limited_until=now + 3600) if provider == "claude" else None
    ))

    key = "GEMINI_API_KEY"
    stored = None

    def security(store, args, stdin=None):
        nonlocal stored
        if (store.service, store.account) != (keystore.KEYS_SERVICE, key):
            return CompletedProcess(args, 44, "", "")
        if args[0] == "-i":
            stored = stdin.rsplit('"', 2)[1]
        elif args[0] == "delete-generic-password":
            stored = None
        elif stored is None:
            return CompletedProcess(args, 44, "", "")
        return CompletedProcess(args, 0, stored or "", "")

    monkeypatch.setenv(keystore.FORCE_ENV, "keychain")
    monkeypatch.setattr(keystore.KeychainStore, "_run", security)
    monkeypatch.setattr(keystore, "_keychain_reads", {})
    # Keep cached reads live in the daemon while the CLI process changes the key.
    monkeypatch.setattr(keystore, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: 0.0))

    assert provider_switch.sweep(db, now) == []
    with monkeypatch.context() as cli:
        cli.setattr(keystore, "_keychain_reads", {})
        keystore.set_key(key, "fake-gemini-key")
    [offer] = provider_switch.sweep(db, now + 30)
    assert offer.to_provider == "antigravity"
    assert [item.request_id for item in provider_switch.inbox_items(db, str(tmp_path), now=now + 30)] == [offer.id]

    with monkeypatch.context() as cli:
        cli.setattr(keystore, "_keychain_reads", {})
        keystore.unset_key(key)
    provider_switch.sweep(db, now + 60)
    assert provider_switch.inbox_items(db, str(tmp_path), now=now + 60) == []
