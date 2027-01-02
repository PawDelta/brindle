"""A model the person names in the app (the sentence rules are in test_routing)."""
import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from brindle import agents, company_identity, company_login, config, identity_lock, mcp_server, signin_pause, tmux
from brindle import visual_offers as offers
from brindle.daemon.routes_actions import chat_enqueue, chat_send, message_agent
from test_routing import boss, choose, config as repo_config  # noqa: F401 - boss is a fixture


@pytest.mark.parametrize("send", [
    pytest.param(message_agent, marks=pytest.mark.variant("words typed to a busy supervisor were delivered but never recorded")),
    pytest.param(chat_enqueue, marks=pytest.mark.variant("the message box's busy route is its own path")),
])
def test_named_model_in_a_busy_session(db, repo, boss, monkeypatch, send):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    asked = "use fable"

    def assign():
        return asyncio.run(mcp_server.assign("dev.claude-fable", "do A", asked=asked, dry_run=True))

    assert send(db, {"id": "boss"}, {"text": asked})["status"] == "queued"
    assert "leave agent_profile out" in assign()
    assert send(db, {"id": "boss"}, {"text": asked, "typed": True})["status"] == "queued"
    assert assign().startswith("Dry run")


def test_message_box_words_count_at_the_paste(db, repo, boss, monkeypatch):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    db.update_agent("boss", status="idle")
    seen = []

    def paste(*args, **kwargs):      # the supervisor can act on it from here
        seen.append(asyncio.run(mcp_server.assign("dev.claude-fable", "do A", asked="use fable", dry_run=True)))

    monkeypatch.setattr(tmux, "paste", paste)
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)
    chat_send(db, {"id": "boss"}, {"text": "use fable", "typed": True})
    assert seen[0].startswith("Dry run")


def test_standing_model_choice(db, repo, boss, monkeypatch, distinct_clock):
    from brindle import model_choice, providers, session_switch

    first = db.get_agent("boss")
    second = dataclasses.replace(first, id="second")
    db.add_agent(second)
    profile = "dev.claude-fable"

    # Unless every session is asked for, a named model is for the one it was said in.
    offers.person_spoke(db, first, "Fix the login bug, use Fable", typed=True)
    assert model_choice.check(db, first.id, str(repo), profile, None)
    assert model_choice.standing_fable(db, str(repo), "heavy", first.id)
    with pytest.raises(model_choice.ModelChoiceError):
        model_choice.check(db, second.id, str(repo), profile, None)
    offers.person_spoke(db, first, "Always use Fable", typed=True)
    monkeypatch.setenv("BRINDLE_AGENT_ID", second.id)
    monkeypatch.setattr(providers, "unusable", lambda *args: None)
    assert asyncio.run(mcp_server.assign(profile, "do A", dry_run=True)).startswith("Dry run")
    assert f"{profile} (claude) [standing choice]" in mcp_server.list_agent_profiles()
    repo_config(repo, exclude_providers=["claude"])
    assert asyncio.run(mcp_server.assign(profile, "do A", dry_run=True)).startswith("Not started:")
    # A switch from before the exclusion doesn't override it; the person choosing the excluded provider does.
    db.conn.execute("INSERT INTO session_provider_pins VALUES (?, 'claude')", (second.id,))
    assert asyncio.run(mcp_server.assign(profile, "do A", dry_run=True)).startswith("Not started:")
    db.set_mark(second.id, session_switch.EXCLUDED_CHOICE, json.dumps([str(repo)]))
    assert asyncio.run(mcp_server.assign(profile, "do A", dry_run=True)).startswith("Dry run")
    assert f"{profile} (claude) [standing choice]" in mcp_server.list_agent_profiles()
    db.conn.execute("DELETE FROM session_provider_pins")
    repo_config(repo, exclude_providers=[])
    with pytest.raises(model_choice.ModelChoiceError):
        model_choice.check(db, second.id, str(repo / "other"), profile, None)
    offers.person_spoke(db, second, "Stop using Fable", typed=True)
    with pytest.raises(model_choice.ModelChoiceError):
        model_choice.check(db, first.id, str(repo), profile, None)
    assert f"{profile} (claude) [standing choice]" not in mcp_server.list_agent_profiles()


@pytest.mark.variant("only repos attached at the time of the typed instruction receive its grant")
def test_standing_model_choice_attached_repos(db, repo, boss, distinct_clock):
    from brindle import model_choice

    root = db.get_agent("boss")
    attached = str(repo / "attached")
    later = str(repo / "later")
    profile = "dev.claude-fable"
    db.add_session_repo(root.id, "attached", attached)
    offers.person_spoke(db, root, "Always use Fable", typed=True)
    db.add_session_repo(root.id, "later", later)
    assert model_choice.check(db, root.id, attached, profile)
    assert not model_choice.standing(db, later, profile)
    offers.person_spoke(db, root, "Stop using Fable", typed=True)
    assert not model_choice.standing(db, attached, profile)


@pytest.mark.variant("double negations and words naming no model leave a prior grant in place")
@pytest.mark.parametrize("text", [
    "Don't stop using Fable",
    "I told you not to stop using Fable",
    "Don't merge that yet",
    "The config defaults are wrong",
    "Use defaults ‘for this task’\nOpus is expensive",
])
def test_standing_model_choice_requires_withdrawal(db, repo, boss, text, distinct_clock):
    from brindle import model_choice

    root = db.get_agent("boss")
    offers.person_spoke(db, root, "Always use Fable", typed=True)
    offers.person_spoke(db, root, text, typed=True)
    assert model_choice.standing(db, str(repo), "dev.claude-fable")


@pytest.mark.variant("a grant given under one identity must not apply after the sign-in changes")
def test_standing_model_choice_after_identity_change(db, repo, boss, monkeypatch, distinct_clock):
    from brindle import model_choice, providers

    current = signin_pause.Check("ok", ident="claude org first")
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (current, False))
    monkeypatch.setattr(providers, "unusable", lambda *args: None)   # the fallback's CLI needn't be installed
    profile = "dev.claude-fable"
    fallback = "dev.gpt-sol"
    repo_config(repo, routing={tier: [profile, fallback] for tier in ("heavy", "advanced")})
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    assert model_choice.check(db, "boss", str(repo), profile)
    assert choose(db, repo, weight="heavy")[0] == profile
    current = signin_pause.Check("ok", ident="claude org second")
    db.add_agent(dataclasses.replace(db.get_agent("boss"), id="fresh"))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "fresh")
    with pytest.raises(model_choice.ModelChoiceError):
        model_choice.check(db, "fresh", str(repo), profile)
    for tier in ("heavy", "advanced"):
        assert choose(db, repo, weight=tier)[0] == fallback
    offers.person_spoke(db, db.get_agent("fresh"), "Stop using Fable", typed=True)
    current = signin_pause.Check("undetermined")
    assert not model_choice.standing(db, str(repo), profile)
    current = signin_pause.Check("ok", ident="claude org Renamed (first)")
    assert not model_choice.standing_fable(db, str(repo), "heavy")   # the withdrawal ends every owner's grant


@pytest.mark.variant("a local grant is usable only while no identity is signed in")
def test_standing_model_choice_signed_out(db, repo, boss, monkeypatch, distinct_clock):
    from brindle import model_choice

    current = signin_pause.Check("signed_out")
    monkeypatch.setattr(company_login, "which", lambda name: name)
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (current, False))
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    assert model_choice.standing_fable(db, str(repo), "heavy")
    current = signin_pause.Check("undetermined")
    assert not model_choice.standing_fable(db, str(repo), "heavy")
    current = signin_pause.Check("ok", ident="claude org company")
    assert not model_choice.standing_fable(db, str(repo), "heavy")


@pytest.mark.variant("identity probing must happen before the database write lock is acquired")
def test_standing_model_choice_probes_before_write(db, repo, boss, monkeypatch):
    from brindle import model_choice

    def check(provider, cache=False):
        assert not db.conn.in_transaction
        return signin_pause.Check("ok", ident="claude org company"), False

    monkeypatch.setattr(signin_pause, "check", check)
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    assert model_choice.standing_fable(db, str(repo), "heavy")


@pytest.mark.variant("the identity probe can outlast a timely terminal input's deadline")
def test_standing_model_choice_terminal_input_deadline(db, repo, boss, monkeypatch):
    from brindle import model_choice

    now = offers.time.time()
    expires_at = now + 0.25

    def clock():
        return now

    def check(provider, cache=False):
        nonlocal now
        now += 0.5
        return signin_pause.Check("ok", ident="claude org company"), False

    monkeypatch.setattr(offers, "time", SimpleNamespace(time=clock, monotonic=clock))
    monkeypatch.setattr(signin_pause, "check", check)
    offers.person_spoke(db, db.get_agent("boss"), "Always use Sol", typed=True, expires_at=expires_at)
    assert model_choice.check(db, "boss", str(repo), "dev.gpt-sol")


@pytest.mark.variant("a sign-in change between preparation and the write invalidates the prepared grant")
def test_standing_model_choice_rechecks_signin_at_write(db, repo, boss, monkeypatch):
    from brindle import model_choice
    from brindle.pro import auth

    generation = "before"
    recipient = type(db).live_recipient_tx

    def switch(cls, c, agent_id):
        nonlocal generation
        generation = "after"
        return recipient(c, agent_id)

    monkeypatch.setattr(auth, "signin_generation_or_none", lambda: generation)
    monkeypatch.setattr(type(db), "live_recipient_tx", classmethod(switch))
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    assert not model_choice.standing_fable(db, str(repo), "heavy")


@pytest.mark.variant("a Codex-only setup has no Claude CLI to verify")
def test_standing_model_choice_without_claude(db, repo, boss, monkeypatch):
    from brindle import model_choice

    monkeypatch.setattr(company_login, "which", lambda name: None)
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (signin_pause.Check("undetermined"), False))
    offers.person_spoke(db, db.get_agent("boss"), "Always use Sol", typed=True)
    assert model_choice.check(db, "boss", str(repo), "dev.gpt-sol")
    monkeypatch.setattr(company_identity, "_setup", lambda: ("company", object()))
    assert not model_choice.standing(db, str(repo), "dev.gpt-sol")


@pytest.mark.variant("a Codex-only brindle sign-in with no Claude CLI owns its grant per user, not per org")
def test_standing_model_choice_codex_account(db, repo, boss, monkeypatch, distinct_clock):
    from brindle import model_choice

    monkeypatch.setattr(company_login, "which", lambda name: None)
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (signin_pause.Check("undetermined"), False))
    monkeypatch.setattr(signin_pause, "_brindle_signed_in", lambda: True)
    monkeypatch.setattr(model_choice, "_brindle_account", lambda: "user-a")
    offers.person_spoke(db, db.get_agent("boss"), "Always use Sol", typed=True)
    assert model_choice.standing(db, str(repo), "dev.gpt-sol")
    monkeypatch.setattr(model_choice, "_brindle_account", lambda: "user-b")
    assert not model_choice.standing(db, str(repo), "dev.gpt-sol")


@pytest.mark.parametrize("unverified", ["undetermined", "mismatch"])
@pytest.mark.variant("a withdrawal needs no verified owner, and survives a recorded-identity mismatch")
def test_withdrawal_without_a_verified_owner(db, repo, boss, monkeypatch, distinct_clock, unverified):
    from brindle import model_choice

    current = signin_pause.Check("ok", ident="claude org company")
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (current, False))
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    assert model_choice.standing_fable(db, str(repo), "heavy")
    if unverified == "undetermined":
        current = signin_pause.Check("undetermined")
    else:
        monkeypatch.setattr(signin_pause, "recorded_identity", lambda agent_id: "claude org other")
    offers.person_spoke(db, db.get_agent("boss"), "Stop using Fable", typed=True)
    current = signin_pause.Check("ok", ident="claude org company")
    assert not model_choice.standing_fable(db, str(repo), "heavy")


@pytest.mark.parametrize(("words", "every"), [
    ("Use Fable from now on", True),
    ("Use Fable", False),
    ("Always use Fable for this task", False),
    ("Always use Fable. Just for this task.", False),
])
@pytest.mark.variant("a choice lasts past its session only when asked outright, with nothing limiting it")
def test_a_model_choice_is_for_its_session_unless_asked_for_all(db, repo, boss, words, every, distinct_clock):
    from brindle import model_choice

    offers.person_spoke(db, db.get_agent("boss"), words, typed=True)
    assert model_choice.standing(db, str(repo), "dev.claude-fable", "boss")
    assert model_choice.standing(db, str(repo), "dev.claude-fable") is every


@pytest.mark.variant("a choice follows a session that is handed over, and so does its withdrawal")
def test_a_successor_session_can_withdraw_a_choice(db, repo, boss, distinct_clock):
    from brindle import model_choice

    db.add_agent(dataclasses.replace(db.get_agent("boss"), id="successor"))
    offers.person_spoke(db, db.get_agent("boss"), "Use Fable", typed=True)
    db.set_mark("boss", "session-transferred-to", "successor")
    assert model_choice.standing(db, str(repo), "dev.claude-fable", "successor")
    offers.person_spoke(db, db.get_agent("successor"), "Stop using Fable", typed=True)
    assert not model_choice.standing(db, str(repo), "dev.claude-fable", "successor")


def test_withdrawal_precedes_commit_of_an_older_grant(db, repo, boss, monkeypatch):
    from brindle import model_choice
    from brindle.pro import auth

    owner = model_choice._GrantOwner("org:company", "claude org company", "same")
    current = owner
    monkeypatch.setattr(model_choice, "_current_owner", lambda **kwargs: current)
    monkeypatch.setattr(auth, "signin_generation_or_none", lambda: owner.generation)
    older = model_choice.prepare_person_words("Always use Fable", 1)
    current = None
    withdrawal = model_choice.prepare_person_words("Stop using Fable", 2)
    with db.tx() as c:
        model_choice.note_person_words(c, "boss", withdrawal)
    current = owner
    with db.tx() as c:
        model_choice.note_person_words(c, "boss", older)
    assert not model_choice.standing_fable(db, str(repo), "heavy")

    newer = model_choice.prepare_person_words("Always use Fable", 3)
    with db.tx() as c:
        model_choice.note_person_words(c, "boss", newer)
    assert model_choice.standing_fable(db, str(repo), "heavy")


def test_standing_model_choice_migrates_legacy_grants(db, repo, boss):
    from brindle import model_choice
    from brindle.db import _columns, _declared_columns

    with db.tx() as c:
        # v0.6.24 uses this table even after a newer engine opens the database.
        c.execute(
            "CREATE TABLE IF NOT EXISTS person_model_grants ("
            "root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE, "
            "profile TEXT NOT NULL, words TEXT NOT NULL, said_at REAL NOT NULL, "
            "PRIMARY KEY (root_id, profile))"
        )
        c.execute("INSERT INTO person_model_grants VALUES ('boss', 'dev.claude-opus', 'Use Opus', 1)")
        compatible_columns = _columns(c)
        del compatible_columns["repo_model_grants"]
        c.execute("DROP TABLE repo_model_grants")
        c.execute("CREATE TABLE repo_model_grants (repo_root TEXT, profile TEXT, granted INTEGER, said_at REAL)")
        c.execute("INSERT INTO repo_model_grants VALUES (?, 'dev.claude-fable', 1, 1)", (str(repo),))
    db._migrate()
    migrated_columns = _columns(db.conn)
    assert {table: columns - migrated_columns.get(table, frozenset())
            for table, columns in compatible_columns.items()
            if not columns <= migrated_columns.get(table, frozenset())} == {}
    assert _declared_columns()["person_model_grants"] == compatible_columns["person_model_grants"]
    assert not model_choice.standing(db, str(repo), "dev.claude-fable")
    assert not model_choice.standing(db, str(repo), "dev.claude-opus")
    offers.person_spoke(db, db.get_agent("boss"), "Always use Fable", typed=True)
    db._migrate()
    assert model_choice.standing(db, str(repo), "dev.claude-fable")


@pytest.mark.variant("Windows repo spellings share one grant and withdrawal")
def test_standing_model_choice_windows_repo_spelling(db, boss, monkeypatch):
    from brindle import model_choice, paths

    monkeypatch.setattr(paths, "windows", lambda: True)
    grant = model_choice.prepare_person_words("Always use Fable", 1)
    withdrawal = model_choice.prepare_person_words("Stop using Fable", 2)
    with db.tx() as c:
        c.execute("UPDATE workspaces SET repo_root=? WHERE id=?", ("C:/Projects/Repo", boss.id))
        model_choice.note_person_words(c, "boss", grant)
        assert model_choice.standing(db, r"c:\projects\repo", "dev.claude-fable")
        c.execute("UPDATE workspaces SET repo_root=? WHERE id=?", (r"c:\projects\repo", boss.id))
        model_choice.note_person_words(c, "boss", withdrawal)
        assert not model_choice.standing(db, "C:/Projects/Repo", "dev.claude-fable")


@pytest.mark.parametrize("send", [
    chat_send,
    pytest.param(message_agent, marks=pytest.mark.variant("the queued send path records on its own")),
])
def test_grant_follows_a_supervisor_replaced_during_the_send(db, repo, boss, monkeypatch, send):
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    db.update_agent("boss", provider="native", headless=True)
    db.add_agent(dataclasses.replace(db.get_agent("boss"), id="next"))
    check = identity_lock.ensure

    def replaced(agent):             # after the send looked the agent up
        monkeypatch.setattr(identity_lock, "ensure", check)      # once
        check(agent)
        db.update_agent("boss", status="paused")
        db.set_mark("boss", "session-transferred-to", "next")
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO session_switches (root_id, to_provider, state, created_at) "
                      "VALUES ('boss', 'native', 'handed_over', 0)")

    monkeypatch.setattr(identity_lock, "ensure", replaced)
    send(db, {"id": "boss"}, {"text": "use fable", "typed": True})
    monkeypatch.setenv("BRINDLE_AGENT_ID", "next")
    assert asyncio.run(mcp_server.assign("dev.claude-fable", "do A", dry_run=True)).startswith("Dry run")


@pytest.mark.variant("recording a queued message's words must not also answer an open offer")
def test_queued_draft_answers_no_visual_offer(db, repo, boss, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    config.set_user("visuals", "on")
    offered = offers.offer(db, db.get_agent("boss"), "Which layout?", "layout")["id"]
    chat_enqueue(db, {"id": "boss"}, {"text": "use fable", "typed": True})
    assert offers.current(db, "boss")["id"] == offered
