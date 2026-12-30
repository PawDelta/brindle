"""What keeps an earlier answer from being sent to the judging model, or reused."""

from types import SimpleNamespace

import pytest

import pro_fixtures
from conftest import sh
from brindle import agents, airgap, answer_reuse, keystore, knowledge, mcp_server, spawn
from brindle.native import supervisor
from brindle.pro import auth, credentials
from brindle.service import inbox
from pro_fixtures import signing_key  # noqa: F401 -- fixture
from test_answer_memory import QUESTION, RELATED, SECRET, judge, session  # noqa: F401 -- fixtures


@pytest.mark.parametrize("config", [
    pytest.param('{"airgap": true}', id="air-gapped",
                 marks=pytest.mark.variant("a declared air gap itself, which the unreadable rows only stand in for")),
    pytest.param("{", id="unreadable", marks=pytest.mark.variant("a config that can't be read may say air gap")),
    pytest.param(None, id="committed-unreadable",
                 marks=pytest.mark.variant("git can't read the branch's config, and the checkout's says nothing")),
])
def test_a_repos_air_gap_applies_before_the_first_answer_is_judged(db, repo, monkeypatch, session, judge, config):
    monkeypatch.setattr(airgap, "_armed", False)   # loading a config arms the whole process: put back after
    shared = repo / ".brindle" / "config.json"
    shared.parent.mkdir(exist_ok=True)
    if config is None:
        shared.write_text('{"airgap": true}', encoding="utf-8")
        sh("git add -f .brindle/config.json && git commit -qm airgap", repo)
    boss = session("boss")
    knowledge.remember_answer(db, knowledge.repo_key(repo), QUESTION, "SQLite", choice=True, whole=True, airgap=False)
    if config is None:
        shared.unlink()
        read = spawn.read

        def failing(argv, **kwargs):
            if "show" in argv:
                raise OSError("git show failed")
            return read(argv, **kwargs)

        monkeypatch.setattr(spawn, "read", failing)
        monkeypatch.setattr("brindle.config._COMMITTED", {})   # nothing read before the failure
    else:
        (shared.parent / "config.local.json").write_text(config, encoding="utf-8")
    monkeypatch.setattr(airgap, "_armed", False)   # not by the setup above

    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert judge.read == []
    assert db.get_autopilot(boss.id).question == RELATED   # the person is asked


@pytest.mark.parametrize("when", [
    pytest.param("question", marks=pytest.mark.variant("the air gap is lifted before the Inbox reply")),
    pytest.param("reply", marks=pytest.mark.variant("the air gap starts while the Inbox question is open")),
    pytest.param("chat", marks=pytest.mark.variant("only the chat reply is air-gapped, not its later confirmation")),
])
def test_private_answers_replace_older_answers_without_leaving_the_repo(db, repo, monkeypatch, session, judge, when):
    monkeypatch.setattr(airgap, "_armed", False)
    boss = session("boss")
    mcp_server.need_user(QUESTION, choice=True)
    inbox.answer_question(db, boss.id, "SQLite")
    config = repo / ".brindle" / "config.local.json"
    config.parent.mkdir(exist_ok=True)
    if when == "question":
        config.write_text('{"airgap": true}', encoding="utf-8")
    mcp_server.need_user(RELATED, choice=True, why_ask_again="Changed requirements")
    if when != "question":
        config.write_text('{"airgap": true}', encoding="utf-8")
    else:
        config.unlink()
    monkeypatch.setattr(airgap, "_armed", False)
    if when == "chat":
        agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "Private database"})
        config.unlink()
        monkeypatch.setattr(airgap, "_armed", False)
        mcp_server.need_user(answered=True)
    else:
        inbox.answer_question(db, boss.id, "Private database")

    monkeypatch.setattr(airgap, "_armed", False)   # another repo's process
    judge.read.clear()
    judge.verdict = {"kind": "standing"}
    assert answer_reuse.settled(db, "other", RELATED) is None
    assert judge.read == []
    key = knowledge.repo_key(repo)
    # Nor in its own repo, with the air gap since lifted: not the private answer, nor the one it replaced.
    assert answer_reuse.settled(db, key, RELATED) is None
    assert judge.read == []
    knowledge.remember_answer(db, key, RELATED, "Redis", choice=True, whole=True, airgap=False)
    assert answer_reuse.settled(db, "other", RELATED) is None   # the hidden answer could show variation
    knowledge.remember_answer(db, "other", RELATED, "DuckDB", choice=True, whole=True, airgap=False)
    assert answer_reuse.settled(db, "other", RELATED)["answer"] == "DuckDB"
    assert "Private database" not in str(judge.read)


def test_a_committed_only_air_gap_holds_for_later_asks_in_the_process(db, repo, monkeypatch, session, judge):
    monkeypatch.setattr(airgap, "_armed", False)   # loading a config arms the whole process: put back after
    shared = repo / ".brindle" / "config.json"
    shared.parent.mkdir(exist_ok=True)
    shared.write_text('{"airgap": true}', encoding="utf-8")
    sh("git add -f .brindle/config.json && git commit -qm airgap", repo)
    session("boss")   # its branch keeps the setting, which the checkout then drops
    sh("git rm -q .brindle/config.json && git commit -qm off", repo)
    knowledge.remember_answer(db, knowledge.repo_key(repo), QUESTION, "SQLite", choice=True, whole=True, airgap=False)
    monkeypatch.setattr(airgap, "_armed", False)   # not by the setup above

    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    session("later")   # a workspace whose own config has no air gap
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert judge.read == []


def test_a_question_with_a_part_left_out_is_not_judged(db, repo, session, judge):
    """The hidden part isn't sent to the judge, and it could be what limits the question."""
    session("boss")
    key = knowledge.repo_key(repo)
    knowledge.remember_answer(db, key, QUESTION, "SQLite", choice=True, whole=True, airgap=False)
    assert answer_reuse.settled(db, key, QUESTION)["answer"] == "SQLite"
    judge.read.clear()

    # Long enough to be read in parts, so that only the one with hidden text is left out.
    asked = f"{QUESTION}\n\n## Context\n{'The cache is rebuilt nightly. ' * 150}\n\n## Limit\nOnly for the demo\u200b."
    assert answer_reuse.settled(db, key, asked) is None
    assert judge.read == []


def signin_record(signing_key, who: str) -> dict:
    return {"refresh_token": "r", "base_url": pro_fixtures.BASE,
            "entitlement": pro_fixtures.sign(signing_key, pro_fixtures.claims(sub=who))}


@pytest.mark.variant("a stale cached read runs the same lines as a fresh one: only the account it names differs")
def test_the_account_is_not_read_from_a_cached_keychain_read(monkeypatch, signing_key):
    """A sign-in in another process doesn't drop this one's cached keychain read."""
    record = signin_record(signing_key, "alice")
    monkeypatch.setattr(keystore, "_keychain_reads", {})
    monkeypatch.setattr(keystore.KeychainStore, "_run", lambda self, args, stdin=None: SimpleNamespace(
        returncode=0, stdout=keystore._encode(record), stderr=""))
    monkeypatch.setattr(credentials, "default_store", credentials.KeychainStore)
    credentials.default_store().load()   # cached

    record = signin_record(signing_key, "bob")
    assert knowledge.account_principal() == "org_1/bob"


def test_an_answer_stays_with_the_brindle_account_that_gave_it(db, repo, session, judge, signing_key):
    """On Codex there is no Claude identity to tell two people on one installation apart."""
    def sign_in(who):
        credentials.default_store().save(signin_record(signing_key, who))
        auth._note_signin()   # as a login does

    boss = session("boss", "codex")
    sign_in("alice")
    mcp_server.need_user(QUESTION, choice=True)
    inbox.answer_question(db, boss.id, "SQLite, one file is simpler")
    assert "one file is simpler" in mcp_server.need_user(RELATED, choice=True)

    sign_in("bob")
    judge.read.clear()
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert judge.read == []
    inbox.answer_question(db, boss.id, "Redis")
    reply = mcp_server.need_user(QUESTION, choice=True)
    assert "Redis" in reply.split("they answered")[1] and "one file is simpler" not in reply
    assert [a["answer"] for a in judge.read[-1]["answers"]] == ["Redis"]   # alice's never leaves the machine

    # The person replies as bob and the agent confirms as alice: it is neither's, and replaces older ones.
    sign_in("alice")
    mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints")
    sign_in("bob")
    agents.handle_hook(db, boss.id, "prompt-submit", {"prompt": "DuckDB"})
    sign_in("alice")
    mcp_server.need_user(answered=True)
    judge.read.clear()
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert judge.read == []

    # alice answers out of band, and the question is reopened under bob before the agent reports it:
    # only the agent saw the answer, so it isn't bob's, and his older one no longer stands.
    mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints")
    sign_in("bob")
    mcp_server.need_user(RELATED, choice=True, why_ask_again="Reopened")
    mcp_server.need_user(answered=True, answer="Postgres")
    judge.read.clear()
    assert mcp_server.need_user(RELATED, choice=True).startswith("Noted")
    assert judge.read == []

    credentials.default_store().save({"refresh_token": "r", "entitlement": "garbled"})   # whose, can't be told
    assert knowledge.related_answers(db, knowledge.repo_key(repo), RELATED) == []


@pytest.mark.parametrize("how", [
    pytest.param("inbox", marks=pytest.mark.variant("masked while being kept, after the Inbox delivered it whole")),
    pytest.param("native", marks=pytest.mark.variant("native mail is masked when queued, before it is kept")),
])
def test_a_masked_answer_replaces_the_earlier_one_and_is_never_reused(db, repo, session, how):
    boss = session("boss", "native" if how == "native" else "claude")
    key = knowledge.repo_key(repo)
    knowledge.remember_answer(db, key, QUESTION, "Redis", choice=True, whole=True, airgap=False)
    mcp_server.need_user(QUESTION, choice=True, why_ask_again="New constraints")
    if how == "native":
        supervisor.queue_person_message(db, boss.id, f"SQLite {SECRET}", answer_complete=True)
        assert supervisor.take_turn_input(db, boss.id).person
        mcp_server.need_user(answered=True)
    else:
        inbox.answer_question(db, boss.id, f"SQLite {SECRET}")

    [kept] = knowledge.related_answers(db, key, QUESTION)
    assert kept["answer"].startswith("SQLite") and SECRET not in kept["answer"]
    assert (kept["usable"], kept["earlier"]) == (False, ["Redis"])
    assert answer_reuse.settled(db, key, QUESTION) is None
