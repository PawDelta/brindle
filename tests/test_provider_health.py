"""brindle.provider_health: one answer to "can this provider and model take
work now", on a fixed clock (NOW), never the wall clock.

provider_health is imported inside the tests, so the caller tests run (and
fail on their assertions) against a tree without the module."""

import json
import shutil
import subprocess
import time

import pytest
from datetime import datetime, timezone


from brindle import agents, autopilot, claude_auth, policy, providers, quota, workspaces
from brindle.config import RepoConfig
from brindle.db import Agent

NOW = 1_800_000_000.0
HOUR = 3600.0
DAY = 24 * HOUR


@pytest.fixture
def clock(monkeypatch):
    """The fake clock quota, provider_health and the hooks all read."""
    monkeypatch.setattr(time, "time", lambda: NOW)


@pytest.fixture
def available(monkeypatch):
    monkeypatch.setattr("brindle.local_setup.memory_problem", lambda profile: None)
    monkeypatch.setattr("shutil.which", lambda cli: f"/usr/bin/{cli}")
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.setattr(policy, "check_assign", lambda *a, **k: policy.Decision(allowed=True))


def _profile(repo, name, text):
    (repo / ".brindle" / "agents").mkdir(parents=True, exist_ok=True)
    (repo / ".brindle" / "agents" / f"{name}.md").write_text(text)


def test_claude_api_key_profile_has_its_own_quota_with_sign_in_saved(db, repo, clock, available, monkeypatch):
    from brindle import config, connections, limit_report, preflight, provider_health, provider_switch, subscription_usage

    config.user_config_path().write_text(json.dumps({connections.KEY: {"claude": {"method": "sign_in"}},
                                                     "quota_switch": "ask"}))
    monkeypatch.setattr(claude_auth, "_stored_key", lambda name: name == "ANTHROPIC_API_KEY")
    monkeypatch.setattr(subscription_usage, "identity", lambda: "subscriber")
    monkeypatch.setattr(preflight, "check", lambda provider, repo_root: [] if provider == "codex" else ["unavailable"])
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    _profile(repo, "claude-key", "---\nprovider: claude\nauth: api_key\n---\n")
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("key-worker", ws.id, "claude-key", "claude", None,
                       "assign", "processing", "@1", None, NOW))
    db.add_agent(Agent("key-supervisor", ws.id, "claude-key", "claude", None,
                       "interactive", "running", "@2", None, NOW))

    quota.record("claude", [quota.Window(100, NOW + HOUR, 300)], source="status line")
    assert provider_health.limit("claude").state == provider_health.LIMITED
    assert limit_report.health_of(db, db.get_agent("key-worker")).ok
    assert autopilot._unavailable("claude-key", RepoConfig(), ws.repo_root) is None

    assert quota.record_claude({"rate_limits": {"five_hour": {"used_percentage": 20}}})
    agents.handle_hook(db, "key-worker", "stop-failure", {
        "error": "rate_limit_error",
        "error_details": "You've hit your organization usage limit",
    })
    assert limit_report.health_of(db, db.get_agent("key-worker")).state == provider_health.LIMITED
    assert provider_health.limit("claude").ok
    offer = provider_switch.open_offer(db, "key-supervisor")
    assert offer is not None and offer.to_provider == "codex"
    assert provider_switch.out_of_quota(db, "key-supervisor", NOW) == offer.limited_until

    monkeypatch.setattr(time, "time", lambda: NOW + 2)
    db.update_agent("key-worker", status="processing", status_since=NOW + 1)
    agents.handle_hook(db, "key-worker", "stop", {})
    assert limit_report.health_of(db, db.get_agent("key-worker")).ok


@pytest.mark.variant("explicit auth must win over a saved cloud connection for the quota route")
def test_supervisor_quota_ignores_saved_cloud_env_with_explicit_auth(db, repo, monkeypatch):
    from brindle import config, connections, provider_switch

    config.set_user(connections.KEY, {"claude": {
        "method": "cloud", "cloud": "bedrock", "env": {"AWS_REGION": "us-east-1"},
    }})
    monkeypatch.setattr(claude_auth, "_stored_key", lambda name: name == "ANTHROPIC_API_KEY")
    _profile(repo, "claude-key", "---\nprovider: claude\nauth: api_key\n---\n")
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("key-supervisor", ws.id, "claude-key", "claude", None,
                       "interactive", "running", "@1", None, NOW))
    until = quota.record_limit("claude", now=NOW, until=NOW + HOUR, repo_root=ws.repo_root, auth="api_key")

    assert provider_switch.out_of_quota(db, "key-supervisor", NOW) == until


def test_review_choice_passes_over_a_limited_providers_reviewer(db, repo, clock, available):
    _profile(repo, "review.claude-sonnet.high", "---\nextends: reviewer\nprovider: codex\n---\n")
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("writer", ws.id, "dev.claude-opus", "claude", None,
                       "assign", "done", "@0", "done", NOW))
    quota.record_limit("codex", now=NOW)

    chosen, note = agents._review_choice(db, ws, None, RepoConfig(review_sizing=False))

    assert chosen == "reviewer"
    assert note is not None and "review.claude-sonnet.high" in note


def test_a_later_usage_reading_with_room_lifts_a_recorded_limit_once(brindle_home, monkeypatch):
    """Regression 2026-12-06: a limit error recorded with a reset days away kept every Claude worker
    out ("Claude limit reached") while the status line read 40% used."""
    from brindle import subscription_usage

    monkeypatch.setattr(subscription_usage, "identity", lambda: "someone")
    at = [NOW]
    monkeypatch.setattr(time, "time", lambda: at[0])
    room = [quota.Window(40, NOW + 4 * DAY, 10080)]
    reading = lambda windows: quota.record("claude", windows, source="status line", keep_limit=True)  # noqa: E731

    quota.record_limit("claude", now=NOW, until=NOW + 3 * DAY)
    at[0] = NOW + 60            # a reading this close may be from before the refusal
    reading(room)
    assert quota.get("claude").limited_until == NOW + 3 * DAY
    at[0] = NOW + HOUR
    reading([quota.Window(100, NOW + 4 * DAY, 10080)])      # a full window agrees with the refusal
    assert quota.get("claude").limited_until == NOW + 3 * DAY
    reading(room)
    assert quota.get("claude").limited_until is None

    # Refused again after a reading said there was room: readings don't speak for this limit.
    quota.record_limit("claude", now=at[0], until=NOW + 3 * DAY)
    at[0] += HOUR
    reading(room)
    assert quota.get("claude").limited_until == NOW + 3 * DAY


def test_routing_checks_the_cap_on_the_effective_model(repo, brindle_home, clock, available, monkeypatch):
    # No model field: the model comes from the profile's GEMINI_MODEL.
    for name, model in (("gemini-pro", "gemini-3-pro"), ("gemini-flash", "gemini-3-flash")):
        _profile(repo, name, f"---\nextends: developer\nprovider: antigravity\nenv.GEMINI_MODEL: {model}\n---\n")
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    quota.record("antigravity", [quota.Window(100, NOW + HOUR, 300, "Gemini Pro 5h")])

    assert "limit reached" in autopilot._unavailable("gemini-pro", RepoConfig(), str(repo))
    assert autopilot._unavailable("gemini-flash", RepoConfig(), str(repo)) is None


@pytest.mark.variant("regression 2026-11-17: status-line jitter made routing refuse Claude workers at 50%")
def test_routing_staffs_claude_at_half_its_week_despite_status_line_jitter(repo, brindle_home, clock, available,
                                                                          monkeypatch):
    """Regression 2026-11-17: "Claude close to its limit (50%), skipped
    developer-heavy". Two panes' status lines a second apart (49%, then 50%)
    projected 100% within minutes, and routing stopped staffing Claude."""
    from brindle import subscription_usage

    _profile(repo, "dev-claude", "---\nextends: developer\nprovider: claude\n---\n")
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    monkeypatch.setattr(subscription_usage, "identity", lambda: "someone")
    monkeypatch.setattr(quota, "_key_billed", lambda provider, *, auth=None: False)
    monkeypatch.setattr(time, "time", lambda: NOW - 1)
    quota.record("claude", [quota.Window(49, NOW + 4 * DAY, 10080)])
    monkeypatch.setattr(time, "time", lambda: NOW)
    quota.record("claude", [quota.Window(50, NOW + 4 * DAY, 10080)])   # read at NOW

    assert autopilot._unavailable("dev-claude", RepoConfig(), str(repo), weight="heavy") is None


@pytest.fixture
def health(brindle_home, clock):
    from brindle import provider_health

    return provider_health


def _hook(event, payload):
    return lambda db: agents.handle_hook(db, "w", event, payload)


def _agy_done_with_mail(db):
    # agy's own turn end with a message queued: it types the message in as a
    # new turn and never runs the Stop hook.
    from brindle import antigravity

    db.enqueue("w", "next", "brindle")
    antigravity.end_turn(db, db.get_agent("w"), {}, "")


FAIL = _hook("stop-failure", {"error": "api_error 500"})


@pytest.mark.parametrize("steps,expected", [
    pytest.param([_hook("stop-failure", {"error": "rate_limit_error: 429"})], "rate_limited", id="429",
                 marks=pytest.mark.variant("a 429 stop-failure hook maps to rate_limited, not erroring")),
    pytest.param([FAIL] * 3, "erroring", id="three failed turns",
                 marks=pytest.mark.variant("the threshold of failed turns that makes a provider erroring")),
    pytest.param([FAIL, FAIL, _hook("stop", {}), FAIL], "ok", id="a finished turn breaks the run",
                 marks=pytest.mark.variant("the Claude stop hook is the success that resets the run")),
    pytest.param([FAIL, FAIL, _agy_done_with_mail, FAIL], "ok",
                 id="a finished agy turn with queued mail breaks the run",
                 marks=pytest.mark.variant("agy's turn end with queued mail is a different hook path")),
    pytest.param([FAIL, FAIL, _hook("codex-notify", {"type": "agent-turn-complete"}), FAIL], "ok",
                 id="a finished Codex turn breaks the run",
                 marks=pytest.mark.variant("Codex reports a finished turn through its notify hook")),
])
def test_hooks_record_provider_health(db, repo, health, monkeypatch, steps, expected):
    from brindle import antigravity

    monkeypatch.setattr(antigravity, "_flush_soon", lambda agent_id: None)
    quota.record("antigravity", [quota.Window(50, NOW + DAY, 10080)])
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("w", ws.id, "developer-gemini", "antigravity", None,
                       "interactive", "processing", "@1", None, NOW))
    for step in steps:
        step(db)
    assert health.limit("antigravity").state == expected


def _windows(*windows):
    return lambda ph: quota.record("antigravity", list(windows))


def _errors(*times, success_after=None):
    def setup(ph):
        for t in times:
            ph.record_error("antigravity", now=t)
            if t == success_after:
                ph.record_success("antigravity", now=t)
    return setup


def _status_line_jitter(ph):
    # Two panes' status lines at a restart: one a point behind, half a second apart.
    quota.record("antigravity", [quota.Window(49, NOW + DAY, 10080)])
    ph._save({ph._key("antigravity"): {"readings": [[NOW - 1, 47, NOW + DAY], [NOW - 0.5, 49, NOW + DAY]]}})


@pytest.mark.parametrize("setup,model,expected", [
    pytest.param(_windows(quota.Window(100, NOW + HOUR, 300, "Gemini Pro 5h")), "gemini-3-pro",
                 "limited", id="one-model cap limits its model",
                 marks=pytest.mark.variant("a full one-model window limits that model")),
    pytest.param(_windows(quota.Window(100, NOW + HOUR, 300, "Gemini Pro 5h")), "gemini-3-flash",
                 "ok", id="one-model cap leaves other models",
                 marks=pytest.mark.variant("a one-model cap must not limit a different model")),
    pytest.param(_windows(quota.Window(97, NOW + HOUR, 300)), None,
                 "closing", id="97 percent with the reset far off",
                 marks=pytest.mark.variant("closing threshold with a far reset")),
    pytest.param(_windows(quota.Window(98, NOW + 600, 300)), None,
                 "ok", id="reset within 20 minutes is waited for",
                 marks=pytest.mark.variant("a near reset is waited for, not closing")),
    pytest.param(_windows(quota.Window(99, NOW + 600, 300), quota.Window(98, NOW + DAY, 10080)), None,
                 "closing", id="a near reset does not hide another closing window",
                 marks=pytest.mark.variant("one window's near reset must not mask another window")),
    pytest.param(_windows(quota.Window(97, None, 300)), None,
                 "ok", id="an unknown reset is not closing",
                 marks=pytest.mark.variant("a window with no reset time is not treated as closing")),
    pytest.param(_windows(quota.Window(100, None, 300)), None,
                 "limited", id="a full plan window with no reset",
                 marks=pytest.mark.variant("a full serving window blocks routing even without a reset time")),
    pytest.param(_status_line_jitter, None, "ok", id="readings a second apart project nothing",
                 marks=pytest.mark.variant("regression 2026-11-17: 47% then 49% half a second apart read "
                                           "as closing at 49% and offered every supervisor a switch")),
    pytest.param(lambda ph: ph.record_rate_limited("antigravity", now=NOW - 60), None,
                 "rate_limited", id="429",
                 marks=pytest.mark.variant("a recorded 429 makes the provider rate_limited")),
    pytest.param(_errors(NOW - 500, NOW - 300, NOW - 100), None,
                 "erroring", id="three errors in ten minutes",
                 marks=pytest.mark.variant("three errors inside the window make it erroring")),
    pytest.param(_errors(NOW - 500, NOW - 300, NOW - 100, success_after=NOW - 300), None,
                 "ok", id="a success breaks the error run",
                 marks=pytest.mark.variant("a success amid errors resets the run")),
])
def test_limit_states(health, setup, model, expected):
    setup(health)
    assert health.limit("antigravity", model).state == expected


def _agy_profiles(repo):
    for name, model in (("gemini-pro", "gemini-3-pro"), ("gemini-flash", "gemini-3-flash")):
        _profile(repo, name, f"---\nextends: developer\nprovider: antigravity\nenv.GEMINI_MODEL: {model}\n---\n")
    _profile(repo, "gemini-default", "---\nextends: developer\nprovider: antigravity\n---\n")
    _profile(repo, "gpt-mini", "---\nextends: developer\nprovider: antigravity\nenv.GEMINI_MODEL: gpt-5-mini\n---\n")


@pytest.mark.parametrize("limit_model,profile,began,pro,flash,default,other", [
    pytest.param("gemini-3-pro", "gemini-pro", NOW - HOUR / 2, "ok", "ok", "ok", None,
                 id="same model after the limit lifts it",
                 marks=pytest.mark.variant("regression 2026-12-06: a named model's later success must lift "
                                           "the limit that model hit")),
    pytest.param("gemini-3-pro", "gemini-flash", NOW - HOUR / 2, "limited", "ok", "ok", None,
                 id="another model after the limit holds only the limit's model",
                 marks=pytest.mark.variant("the Stop hook's success on another model, from a limit the "
                                           "stop-failure hook recorded")),
    pytest.param("gemini-3-pro", "gemini-pro", NOW - 2 * HOUR, "limited", "limited", "limited", None,
                 id="a turn begun before the limit proves nothing",
                 marks=pytest.mark.variant("a success from a turn begun before the limit must not lift it")),
    pytest.param(None, "gemini-flash", NOW - HOUR / 2, "limited", "limited", "limited", None,
                 id="unknown_model limit outlasts a named model's success",
                 marks=pytest.mark.variant("the CLI's default may be another model than the one that "
                                           "succeeded")),
    pytest.param("gemini-3-pro", "gemini-default", NOW - HOUR / 2, "limited", "limited", "limited", None,
                 id="unknown_model success leaves a named limit whole",
                 marks=pytest.mark.variant("the CLI's default may be the limit's own model, so its "
                                           "success neither lifts nor narrows the limit")),
    pytest.param(None, "gemini-default", NOW - HOUR / 2, "ok", "ok", "ok", None,
                 id="unknown_model success lifts an unknown_model limit",
                 marks=pytest.mark.variant("the same default model's success lifts its limit")),
    pytest.param("gpt-5", "gpt-mini", NOW - HOUR / 2, "ok", "ok", "ok", ("gpt-5", "limited"),
                 id="similar_named_model success leaves the limit's model held",
                 marks=pytest.mark.variant("PR 644 review: a gpt-5-mini success read as gpt-5's (cap-name "
                                           "match) and lifted gpt-5's limit with no hold")),
    pytest.param("gemini-3-pro", "gemini-flash", NOW - HOUR / 2, "limited", "ok", "ok",
                 ("gemini-3-pro-preview", "ok"),
                 id="similar_named_model is not limited by another model's hold",
                 marks=pytest.mark.variant("PR 644 review: a hold on gemini-3-pro limited "
                                           "gemini-3-pro-preview (cap-name match)")),
])
def test_quota_cooldown_lifts_on_a_later_successful_turn(db, repo, health, limit_model, profile, began,
                                                         pro, flash, default, other):
    """Regression 2026-12-06: a limit recorded with no reset time held every
    model of the provider for five hours after credits were added, though
    turns were completing again. ``other``: one more (model, state) to check."""
    _agy_profiles(repo)
    quota.record_limit("antigravity", now=NOW - HOUR, model=limit_model)
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("w", ws.id, profile, "antigravity", None,
                       "interactive", "processing", "@1", None, NOW - DAY, status_since=began))

    agents.handle_hook(db, "w", "stop", {})

    assert (health.limit("antigravity", "gemini-3-pro").state,
            health.limit("antigravity", "gemini-3-flash").state,
            health.limit("antigravity", None).state) == (pro, flash, default)
    if other is not None:
        assert health.limit("antigravity", other[0]).state == other[1]


@pytest.mark.variant("a newer limit recorded at another time while a lift is under way: the same-time "
                     "lift_evidence test runs these lines with equal times")
def test_quota_cooldown_concurrent_limit_survives_a_lift(health, monkeypatch):
    """A limit another agent records while a success is lifting an older one
    is kept: the lift applies only to the limit it judged."""
    quota.record_limit("antigravity", now=NOW - HOUR)
    load, armed = quota._load, [True]

    def load_then_newer_limit():
        data = load()
        if armed:
            armed.clear()
            quota.record_limit("antigravity", now=NOW - 60)
        return data

    monkeypatch.setattr(quota, "_load", load_then_newer_limit)

    quota.note_success("antigravity", began_at=NOW - HOUR / 2)

    assert health.limit("antigravity", None).state == "limited"


@pytest.mark.variant("the limit comes from agy's own turn end, not the stop-failure hook: another model's "
                     "success must leave it held")
def test_quota_cooldown_keeps_an_agy_limit_on_its_model(db, repo, health, monkeypatch):
    """A limit agy's own turn end records (a 429 the stop-failure hook doesn't
    read as a limit) keeps the model that hit it, so another model's success
    leaves that model held."""
    from brindle import antigravity, config

    config.set_user("quota_switch", "ask")     # both sessions stay on agy
    monkeypatch.setattr(antigravity, "_flush_soon", lambda agent_id: None)
    monkeypatch.setattr(antigravity, "_tell_parent_stopped_on_error", lambda *a: None)
    _agy_profiles(repo)
    ws = workspaces.adopt_root(db, str(repo))
    for agent_id, profile in (("pro", "gemini-pro"), ("flash", "gemini-flash")):
        db.add_agent(Agent(agent_id, ws.id, profile, "antigravity", None,
                           "interactive", "processing", f"@{agent_id}", None, NOW - DAY, status_since=NOW - DAY))
    antigravity.end_turn(db, db.get_agent("pro"), {}, "429 Too Many Requests")
    later = NOW + HOUR
    monkeypatch.setattr(time, "time", lambda: later)
    db.update_agent("flash", status_since=later - 60)

    antigravity.end_turn(db, db.get_agent("flash"), {}, "")

    assert (health.limit("antigravity", "gemini-3-pro", now=later).state,
            health.limit("antigravity", "gemini-3-flash", now=later).state) == ("limited", "ok")


@pytest.mark.variant("PR 644 review: a replacement limit with the same limited_at was lifted, its identity "
                     "being the time alone")
def test_lift_evidence_a_limit_recorded_at_the_same_time_survives_a_lift(health, monkeypatch):
    """PR 644 review: a limit another agent records while a success is lifting an older one,
    stamped with the same time (a coarse clock), is kept: the lift applies only to the limit
    it judged, compared whole, not by its time alone."""
    quota.record_limit("antigravity", now=NOW - HOUR)
    load, armed = quota._load, [True]

    def load_then_replacement():
        data = load()
        if armed:
            armed.clear()
            quota.record_limit("antigravity", now=NOW - HOUR, until=NOW + DAY)
        return data

    monkeypatch.setattr(quota, "_load", load_then_replacement)

    quota.note_success("antigravity", began_at=NOW - HOUR / 2)

    assert health.limit("antigravity", None).until == NOW + DAY


def _opencode_turn(db, repo, monkeypatch, during: str) -> None:
    """One OpenCode turn replayed through the real plugin into brindle's hooks: a prompt, the
    ``during`` events (JavaScript). OpenCode goes idle only once aborted, or as ``during`` says."""
    from brindle import antigravity, opencode

    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the OpenCode plugin")
    program = """
import { EventEmitter } from 'node:events';
const sent = [];
globalThis.fakeSpawn = (cmd, args) => { const p = new EventEmitter(); p.stdout = new EventEmitter();
  p.stdin = {end(body) { sent.push([args[args.indexOf('_hook') + 1], JSON.parse(body)]);
                         queueMicrotask(() => p.emit('close', 0, null)) }}; return p; };
process.env.BRINDLE_AGENT_ID = 'w';
let source = ''; for await (const chunk of process.stdin) source += chunk;
const {Brindle} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
const hooks = await Brindle({client: {session: {abort: async ({path}) => {
  await hooks.event({event: {type: 'session.error', properties: {sessionID: path.id,
    error: {name: 'MessageAbortedError', data: {message: 'The operation was aborted.'}}}}});
  await hooks.event({event: {type: 'session.idle', properties: {sessionID: path.id}}}); }}}});
await hooks['chat.message']({sessionID: 's'}, {parts: [{type: 'text', text: 'go on'}]});
__DURING__
console.log(JSON.stringify(sent));
""".replace("__DURING__", during)
    source = opencode.PLUGIN.replace('import { spawn } from "node:child_process"',
                                     'const spawn = globalThis.fakeSpawn').replace("__BRINDLE__", '["fake"]')
    sent = json.loads(subprocess.run([node, "--input-type=module", "-e", program], input=source, text=True,
                                     capture_output=True, check=True).stdout)
    monkeypatch.setattr(antigravity, "_flush_soon", lambda agent_id: None)
    _profile(repo, "oc-default", "---\nextends: developer\nprovider: opencode\n---\n")
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("w", ws.id, "oc-default", "opencode", None, "interactive", "idle", "@1", None, NOW - DAY))
    for event, payload in sent:
        opencode.hook_main(db, "w", event, json.dumps(payload))


def test_lift_evidence_a_cancelled_opencode_prompt_lifts_no_limit(db, repo, health, monkeypatch):
    """PR 644 review: a prompt cancelled in OpenCode (MessageAbortedError) ended its turn as a
    success, though no model request was made, and lifted the provider's limit."""
    quota.record_limit("opencode", now=NOW - HOUR)

    _opencode_turn(db, repo, monkeypatch, """await hooks.event({event: {type: 'session.error', properties: {
      sessionID: 's', error: {name: 'MessageAbortedError', data: {message: 'The operation was aborted.'}}}}});
      await hooks.event({event: {type: 'session.idle', properties: {sessionID: 's'}}});""")

    assert health.limit("opencode", None).state == "limited"


@pytest.mark.variant("the plugin's JavaScript, which coverage doesn't see, names the upstream whose call failed")
def test_a_refused_opencode_turn_records_the_upstream_that_refused_it(db, repo, health, monkeypatch):
    _opencode_turn(db, repo, monkeypatch, """
      const answer = (sessionID, providerID) => hooks.event({event: {type: 'message.updated', properties: {
        info: {id: 'm', sessionID, role: 'assistant', providerID, modelID: 'x'}}}});
      await hooks.event({event: {type: 'session.created', properties: {info: {id: 'child', parentID: 's'}}}});
      await answer('s', 'anthropic');
      await answer('child', 'openai');
      await hooks.event({event: {type: 'session.error', properties: {
        sessionID: 's', error: {name: 'APIError', data: {message: '401 Unauthorized'}}}}});
      await hooks.event({event: {type: 'session.idle', properties: {sessionID: 's'}}});""")

    (refusal,) = health._refusals(health._load()["opencode"]).values()
    assert list(refusal["upstreams"]) == ["anthropic"]


@pytest.mark.variant("the fix is in the OpenCode plugin's JavaScript, which coverage doesn't see: a worker held at its "
                     "limit looked busy for hours (2026-12-26)")
def test_an_opencode_turn_held_at_a_usage_limit_ends_and_records_it(db, repo, health, monkeypatch):
    """At a usage limit OpenCode holds the turn open and sends a status, never an error, so the
    worker showed as working and the limit was never recorded."""
    lifts = NOW + 2 * DAY

    _opencode_turn(db, repo, monkeypatch, f"""await hooks.event({{event: {{type: 'session.status', properties: {{
      sessionID: 's', status: {{attempt: 1, message: 'Free usage exceeded, subscribe to Go', next: {lifts * 1000},
                                action: {{reason: 'free_tier_limit'}}}}}}}}}});""")

    assert health.limit("opencode", None).until == lifts
    assert db.get_agent("w").status != "processing"


@pytest.mark.variant("PR 644 review: a stored entry with limited_at but no limit_source (an earlier build's "
                     "rollout limit) was lifted by a default-model success")
def test_lift_evidence_an_older_builds_codex_rollout_limit_outlasts_a_default_success(health):
    """PR 644 review: the Codex rollout's own limit, as the earlier build stored it (with
    limited_at, no model), was lifted by a later turn on the CLI's default model."""
    key, _ = quota._limit_store_key("codex")
    quota.record("codex", None, limited_until=NOW + HOUR, source="codex rollout", identity_key=key,
                 limit_meta={"limited_at": NOW - HOUR})

    quota.note_success("codex", began_at=NOW - HOUR / 2)

    assert health.limit("codex", None).state == "limited"


def _codex_reading(home, at: float, *, reached: bool) -> None:
    """A Codex rollout whose newest event, dated ``at``, reads the plan full and its limit
    reached, or with room."""
    d = home / "sessions" / "2027" / "01" / "15"
    d.mkdir(parents=True, exist_ok=True)
    event = {"timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(), "type": "event_msg",
             "payload": {"type": "token_count", "rate_limits": {
                 "limit_id": "codex",
                 "primary": {"used_percent": 100.0 if reached else 10.0, "window_minutes": 300,
                             "resets_at": NOW + 5 * HOUR},
                 "rate_limit_reached_type": "rate_limit_reached" if reached else None}}}
    (d / "rollout-2027-01-15T08-00-00-x.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")


@pytest.fixture
def codex_clock(health, monkeypatch):
    """A clock the test moves, over ``health``'s fixed one."""
    cur = [NOW]
    monkeypatch.setattr(time, "time", lambda: cur[0])
    return cur


@pytest.mark.variant("PR 644 review: limit, room, limit, room: the second rollout limit was made firm "
                     "(limit_overruled) and the last reading couldn't withdraw it")
def test_lift_evidence_a_second_codex_rollout_limit_is_withdrawn_by_a_newer_reading(
        tmp_path, health, codex_clock):
    """PR 644 review: limit, room, limit, room in the rollout: the last reading with room was
    refused (the second limit was taken as one readings can't see) and the hold stood."""
    home = tmp_path / "codex-home"
    for step, reached in enumerate((True, False, True, False)):
        codex_clock[0] = NOW + 300 * step
        _codex_reading(home, codex_clock[0], reached=reached)
        quota.refresh_codex(home)

    assert health.limit("codex", None, now=codex_clock[0]).ok


def test_lift_evidence_an_older_codex_reading_with_room_keeps_a_newer_limit(tmp_path, health, codex_clock):
    """PR 644 review: a rollout read later (a newer file, or a refresh that finished late) whose
    event is older than the rollout's limit withdrew that limit."""
    home = tmp_path / "codex-home"
    codex_clock[0] = NOW + 600
    _codex_reading(home, NOW + 600, reached=True)
    quota.refresh_codex(home)
    codex_clock[0] = NOW + 900
    _codex_reading(home, NOW + 300, reached=False)

    quota.refresh_codex(home)

    assert health.limit("codex", None, now=codex_clock[0]).state == "limited"
