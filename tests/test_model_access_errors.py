"""Model-access errors: a cloud account that can't call a model is named
(cause and one-line fix), routing moves to the next profile of the tier and
says so, and Claude Code's own alias fallback is surfaced."""

import json
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from brindle import agents, autopilot, ci_adapters, ci_client, cull, model_access, quota, tmux, workspaces
from brindle.ci_adapters import ClaudeAdapter
from brindle.config import load_repo_config
from brindle.db import Agent, Task

from test_ci_adapters import PROMPT, _launch_showing

# (error text, cause key, words the cause names, words the fix names)
ERRORS = [
    ("API Error: 403 Access denied: model anthropic.claude-opus-5-5 is not available for this account",
     "bedrock_quota", "quota", "AWS support case"),
    ("API Error: 400 Model use case details have not been submitted for this account",
     "bedrock_use_case", "use-case form", "15 minutes"),
    ("API Error: 404 The model 'claude-opus-5-5' does not exist",
     "bedrock_endpoint", "endpoint or model ID", "`us.` or `global.`"),
    ("API Error: 429 Quota exceeded for aiplatform.googleapis.com/online_prediction_requests_per_base_model",
     "vertex_quota", "no Claude quota", "48 hours"),
    ("API Error: 403 Model requires data sharing to be enabled for publisher 'anthropic'",
     "vertex_data_sharing", "data sharing", "publisher 'anthropic'"),
    ("API Error: 429 InsufficientQuota: no quota for this deployment",
     "foundry_quota", "InsufficientQuota", "Foundry portal"),
    ("API Error: 400 InvalidModelProviderData: missing organization",
     "foundry_provider_data", "InvalidModelProviderData", "organization, industry and country"),
]


@pytest.mark.parametrize("text, key, cause_words, fix_words", [
    pytest.param(*ERRORS[1], marks=pytest.mark.variant("Bedrock use-case denial needs classification distinct from quota or provider-data errors")),
    ERRORS[5], ERRORS[6]],
                         ids=["bedrock_use_case", "foundry_quota", "foundry_provider_data"])
def test_each_error_is_classified_with_a_cause_and_a_fix(text, key, cause_words, fix_words):
    cause = model_access.classify(text)
    assert cause is not None and cause.key == key
    assert cause_words in cause.cause and fix_words in cause.fix
    assert cause.line() == f"{cause.cause}. Fix: {cause.fix}"


def screen(error):
    return (f"● {error}\n✻ Cooked for 1s · done 8:19 PM\n" + "─" * 80 + "\n❯\n" + "─" * 80 + "\n")


def test_a_refused_profile_is_skipped_for_the_next_in_its_tier(db, repo, monkeypatch):
    (repo / ".brindle").mkdir(exist_ok=True)
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, time.time()))
    monkeypatch.setattr("shutil.which", lambda cli: f"/usr/bin/{cli}")
    monkeypatch.setattr(quota, "headroom", lambda provider, cfg=None, repo_root=None: 100.0)
    why = []
    assert autopilot.choose_profile(db, "boss", str(repo), weight="heavy", why=why)[0] == "dev.claude-opus"
    swap = model_access.swap(load_repo_config(repo).routing, "heavy", "developer-heavy", ERRORS[3][0])
    assert swap[0].key == "vertex_quota" and swap[1] == "dev.gemini"
    why = []
    name, _ = autopilot.choose_profile(db, "boss", str(repo), weight="heavy", why=why)
    assert name == "dev.gemini"
    assert "model refused for this account" in why[0] and "skipped dev.claude-opus" in why[0]
    # and the swap is in the run notes, with its fix
    note = model_access.notes()[0]
    assert "developer-heavy" in note and "tasks moved to dev.gemini" in note and "Fix:" in note


@pytest.mark.brindle_ci
def test_a_refusal_recorded_in_the_run_path_shows_in_session_notes(db, repo, monkeypatch):
    """The run path and the doctor check fingerprint under the repo root, like session_event reads."""
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "agents").mkdir(exist_ok=True)
    (repo / ".brindle" / "agents" / "developer.md").write_text(
        "---\nname: developer\nprovider: claude\nenv.AWS_REGION: repo-only-region\n---\nDo the work.\n")
    assert "repo-only-region" in model_access.fingerprint("developer", str(repo))
    assert model_access.fingerprint("developer") != model_access.fingerprint("developer", str(repo))
    _, root, _ = _launch_showing(monkeypatch, db, repo, [screen(ERRORS[2][0])])
    root.profile = "developer"
    db.add_agent(root)
    monkeypatch.setattr(ClaudeAdapter, "alive", lambda self, db_, r: True)
    monkeypatch.setattr(ClaudeAdapter, "provider_error", lambda self, db_, rid: None)
    ci_client.session_event(db, root.id, ClaudeAdapter(), cwd=str(repo))
    assert model_access.refused("developer", str(repo)).key == "bedrock_endpoint"
    event = ci_client.session_event(db, root.id, ClaudeAdapter(), cwd=str(repo))
    assert "model refused for developer" in event["note"]






def test_no_next_profile_when_the_tier_is_used_up():
    model_access.refuse("developer-heavy", model_access.VERTEX_DATA_SHARING)
    cause, to = model_access.swap({"heavy": ["developer", "developer-heavy"]}, "heavy", "developer",
                                  ERRORS[0][0])
    assert to is None




def test_a_worker_left_processing_on_an_api_error_screen_is_reported(db, repo, tmp_path, monkeypatch):
    """No StopFailure hook ran: the pane shows the turn ended on a 529 and
    nothing since, while the status still says 'processing'."""
    (repo / ".brindle").mkdir(exist_ok=True)
    ws = workspaces.adopt_root(db, str(repo))
    now = time.time()
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, now))
    for w in ("w1", "w2", "w3", "w4"):
        db.add_agent(Agent(w, ws.id, "developer", "claude", "boss", "assign", "processing", "@" + w[1], None, now))
    error = screen('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}')
    screens = {"@1": error, "@2": screen("Done with the first file."), "@3": error, "@4": error}
    monkeypatch.setattr(tmux, "capture", lambda target, **kw: screens[target])
    monkeypatch.setattr(tmux, "window_activity", lambda target, **kw: now - 120)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None: {})
    for name in ("runs_process", "same_server", "is_alive", "owns_pane"):
        monkeypatch.setattr(agents, name, lambda *a, **kw: True)
    monkeypatch.setattr(agents, "command_running", lambda db_, a: False)
    monkeypatch.setattr(cull, "_last_edit", lambda ws_: 0.0)
    # The dashboard's one-read reconcile has already moved w3 to idle; w4 has
    # been idle past the idle reminder's threshold (a sweep missed it: a restart).
    assert agents.screen_status(db, db.get_agent("w3"), samples=1) == "idle"
    db.update_agent("w4", status="idle", status_since=now - cull.IDLE_UNREPORTED_AFTER - 60)
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, sender_id=None: sent.append((to, body)))
    # A caller holding w3 as it was, after w3 ran another turn and stopped again:
    # an older stop is neither told nor marked over the newer one.
    stale = db.get_agent("w3")
    db.update_agent("w3", status_since=stale.status_since + 1)
    assert not agents.tell_parent_api_error(db, stale, "API Error: 529") and sent == []
    # The generic reminder, even sent first, doesn't stand in for the error's kind.
    assert cull.note_idle_unreported(db, now, {}) == ["told boss that worker w4 is idle without reporting"]
    assert cull.note_api_errors(db, now, {}) == [f"told boss that worker {w} stopped on an API error"
                                                 for w in ("w1", "w3", "w4")]
    assert [db.get_agent(w).status for w in ("w1", "w2", "w3")] == ["idle", "processing", "idle"]
    assert all(to == "boss" and "overloaded (529)" in body for to, body in sent[1:])
    assert cull.note_api_errors(db, now, {}) == []   # once per stop
    assert cull.note_idle_unreported(db, now + cull.IDLE_UNREPORTED_AFTER, {}) == []   # stands in for it

    # Codex can record a failed first turn before a hook has named its session.
    monkeypatch.setattr(tmux, "window_activity", lambda target, **kw: now - 1)
    codex_home = tmp_path / "codex"
    provider_error = "This content was flagged for possible cybersecurity risk."
    failure = {"type": "task_complete", "last_agent_message": None, "error": {"message": provider_error}}
    started_at = int(now) - 20
    ended_at = now - 10
    rollouts = codex_home / "sessions" / datetime.fromtimestamp(started_at).strftime("%Y/%m/%d")
    rollouts.mkdir(parents=True)
    for w, later in (("w5", None), ("w6", {"type": "task_started"}),
                     ("w7", {"type": "task_complete", "last_agent_message": "Done"})):
        path = tmp_path / w
        path.mkdir()
        worker_ws = replace(ws, id=w, name=w, path=str(path), kind="worktree", branch=w)
        db.add_workspace(worker_ws)
        db.add_agent(Agent(w, worker_ws.id, "developer", "codex", "boss", "assign", "processing",
                           "@" + w[1], None, started_at, session_ref=w if later else None,
                           config_home=str(codex_home)))
        rollout = rollouts / f"rollout-test-{w}.jsonl"
        stamp = datetime.fromtimestamp(started_at, timezone.utc).isoformat()
        entries = [{"type": "session_meta", "payload": {"cwd": str(path), "timestamp": stamp}}]
        events = [(ended_at, failure)]
        if later:
            events.append((now - 5, later))
        entries.extend({"type": "event_msg", "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(),
                        "payload": payload} for at, payload in events)
        rollout.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    sent.clear()
    cull.note_api_errors(db, now, {})
    assert [db.get_agent(w).status for w in ("w5", "w6", "w7")] == ["idle", "processing", "processing"]
    assert len(sent) == 1 and sent[0][0] == "boss" and provider_error in sent[0][1]
    assert cull.note_api_errors(db, now, {}) == []
    assert len(sent) == 1

    # A second failure can arrive while the row still says idle from the first.
    db.update_agent("w5", session_ref="w5")
    second_error = "Provider stream closed unexpectedly."
    second = {"type": "event_msg", "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
              "payload": {**failure, "error": {"message": second_error}}}
    with (rollouts / "rollout-test-w5.jsonl").open("a") as f:
        f.write(json.dumps(second) + "\n")
    cull.note_api_errors(db, now, {})
    assert len(sent) == 2 and second_error in sent[-1][1]
    assert cull.note_api_errors(db, now, {}) == []


def test_a_supervisor_is_told_about_a_refused_worker_and_about_an_alias_fallback(db, repo, monkeypatch):
    (repo / ".brindle").mkdir(exist_ok=True)
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, time.time()))
    db.add_agent(Agent("w1", ws.id, "developer-heavy", "claude", "boss", "assign", "idle", "@1", None, time.time()))
    db.add_agent(Agent("w2", ws.id, "developer", "claude", "boss", "assign", "idle", "@2", None,
                       time.time()))
    db.add_task(Task("t1", str(repo), "w1", "boss", ws.id, "developer-heavy", "do it", "assign", 1, None, None,
                     None, None, "started", time.time(), weight="heavy"))
    screens = {"@1": screen(ERRORS[2][0]),
               "@2": "⚠ Opus 5.5 not available — using Opus 4.6 for this session\n" + PROMPT}
    monkeypatch.setattr(tmux, "capture", lambda target, **kw: screens[target])
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None: {})
    for name in ("runs_process", "same_server", "is_alive", "owns_pane"):
        monkeypatch.setattr(agents, name, lambda *a, **kw: True)
    sent = []
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, sender_id=None: sent.append((to, body)))
    from brindle.pro import route_health
    monkeypatch.setattr(agents, "route_context", lambda db_, a, ws_: ("bedrock", "claude-opus-5-5"))
    monkeypatch.setattr(route_health, "reporting", lambda: True)
    route_health.reset()
    done = cull.note_model_refused(db, time.time(), {})
    assert len(done) == 2
    refused_msg = next(b for _t, b in sent if "w1" in b)
    assert "can't call its model" in refused_msg and "use the `us.`" in refused_msg
    assert "dev.gemini" in refused_msg    # the next profile in its tier
    assert "fell back to Opus 4.6" in next(b for _t, b in sent if "w2" in b)
    assert model_access.refused("developer-heavy").key == "bedrock_endpoint"
    sent.clear()
    assert cull.note_model_refused(db, time.time(), {}) == [] and sent == []   # told once
    # ... and the 404 counts toward route health once, as a code, not the error line
    assert route_health.pending() == {(ws.repo_root, "claude", "bedrock", "claude-opus-5-5", "provider_404"): 1}
    route_health.reset()


@pytest.mark.variant("security: model-access cooldown fingerprints track account changes without storing secret keys")
def test_the_fingerprint_names_the_account_never_a_key(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3cret")
    fp = model_access.fingerprint("developer")
    assert "AWS_REGION=us-east-1" in fp and "s3cret" not in fp
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert model_access.fingerprint("developer") != fp


def test_refusal_from_another_account_is_not_in_this_sessions_notes(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    model_access.refuse("developer", model_access.BEDROCK_QUOTA)
    assert model_access.notes(["developer"])
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert model_access.notes(["developer"]) == []       # same profile, another account
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assert model_access.notes(["reviewer"]) == []        # not this session's profile
