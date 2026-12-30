from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from brindle import inbox_related, kb, signin_pause, visuals
from brindle.db import Agent, Workspace


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(visuals, "enabled", lambda: True)
    monkeypatch.setattr(signin_pause, "_read_state", lambda: {})
    monkeypatch.setattr(inbox_related, "_BUDGET", 1)
    return str(tmp_path)


def _plan(db, repo, plan_id, title, owner="reader", *, markdown=None):
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, 'plan', ?, 1, 1, 1)", (plan_id, plan_id, repo, plan_id, title))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at, owner)"
                  " VALUES (?, ?, 1, ?, '[]', '[]', 'open', 1, 1, ?)",
                  (plan_id, plan_id, markdown if markdown is not None else title, owner))


def _index(db, repo_key, folder):
    source = kb.add_source(db, repo_key, "folder", str(folder))
    kb.sync(db, source)


def test_explicit_references_precede_repo_text_matches(db, repo, tmp_path):
    _plan(db, repo, "plan", "Rollback Checklist")
    _plan(db, repo, "own", "Certificate Rotation")
    _plan(db, repo + "/elsewhere", "other-repo", "Certificate Rotation")
    _plan(db, repo, "other-person", "Certificate Rotation", owner="someone-else")
    _plan(db, repo, "weak", "Not working. Buy milk, e.g. oat milk. 0.6.3 on docs.example.com. See src/gc.c.")
    _plan(db, repo, "db-reader", "Shared reader migration", markdown="DB.reader can replace signin_pause.check.")
    _plan(db, repo, "deps", "Dependency pinning in uv.lock")
    ws = Workspace("ws", repo, "Past deployment", "main", "main", None, repo, None, "past", 1)
    db.add_workspace(ws)
    db.add_agent(Agent("past", ws.id, "supervisor", "claude", None, "interactive", "done", "", None, 1))
    other = Workspace("other", repo, "Other deployment", "main", "main", None, repo, None, "other", 1)
    db.add_workspace(other)
    db.add_agent(Agent("other", other.id, "supervisor", "claude", None, "interactive", "done", "", None, 1))
    with db.tx() as c:
        c.executemany("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES (?, 'main', ?, 1)",
                      [("past", "https://github.com/example/repo/pull/61"),
                       ("other", "https://github.com/example/repo/pull/62")])
        c.executemany("INSERT INTO supervisor_accounts (agent_id, owner) VALUES (?, ?)",
                      [("past", "reader"), ("other", "someone-else")])
    secret = "ghp_" + "a" * 36
    (tmp_path / "runbook.md").write_text(
        f"# Runbook\n\n## Certificates\n\nCertificate rotation uses token={secret}.\n")
    (tmp_path / "hidden.md").write_text("<div hidden>Certificate rotation rollback checklist</div>\n")
    repo_key = "github.com/example/repo"
    _index(db, repo_key, tmp_path)

    options = dict(repo_root=repo, repo_key=repo_key, person="reader", source=("plan", "own"))
    results = inbox_related.related(db, "Does the Rollback Checklist from PR #61 cover this?",
                                    quote="Certificate rotation", **options)
    assert [(result.kind, result.target) for result in results[:2]] == [
        ("plan", inbox_related.RelatedTarget("local_plan", "plan", repo=repo, revision=1)),
        ("session", inbox_related.RelatedTarget("session", "past", repo=repo)),
    ]
    assert len(results) == 3
    doc = results[2]
    doc_id = db.conn.execute("SELECT id FROM kb_docs WHERE external_id='runbook.md'").fetchone()["id"]
    assert doc.kind == "document"
    assert doc.target == inbox_related.RelatedTarget("document", doc_id, section="Runbook > Certificates", repo=repo)
    assert doc.snippet.startswith("Certificate rotation uses token=")
    assert secret not in doc.snippet

    assert inbox_related.related(db, "Can you show me runbook.md?", **options)[0].target.id == doc_id
    assert inbox_related.related(db, "Can you show me runbook.md?", **(options | {"source": ("document", doc_id)})) == []
    assert inbox_related.related(db, "Can you show me hidden.md?", **options) == []
    assert inbox_related.related(db, "Can you show me that?", **options) == []
    assert inbox_related.related(db, "Can you add a cache, e.g. for tokens?", **options) == []
    assert inbox_related.related(db, "Why is this not working?", **options) == []
    assert inbox_related.related(db, "How do I install 0.6.3 from docs.example.com?", **options) == []
    assert inbox_related.related(db, "What happened to PR #62?", **options) == []
    assert inbox_related.related(db, "Where is gc.c?", **options)[0].target.id == "weak"
    assert [[result.target.id for result in inbox_related.related(db, question, **options)]
            for question in ("Should DB.reader replace signin_pause.check?", "Why did uv.lock change?")] == [
        ["db-reader"], ["deps"],
    ]
    (tmp_path / "runbook.md").write_text("<div hidden>Certificate rotation uses the issuer.</div>\n")
    assert inbox_related.related(db, "Can you show me runbook.md?", **options) == []
    query = "Does the Rollback Checklist from PR #61 cover this?"
    assert inbox_related.related(db, query, **options)[0].target.revision == 1
    with db.tx() as c:
        c.execute("UPDATE plans SET rev=2, markdown='Rollback Checklist starts with snapshots' WHERE id='plan'")
    revised, session = inbox_related.related(db, query, **options)
    assert revised.target.revision == 2
    assert "snapshots" in revised.snippet
    assert session.target == results[1].target
    with db.tx() as c:
        c.execute("DROP TRIGGER inbox_related_plans_update")
        c.execute("UPDATE plans SET rev=3, markdown='Rollback Checklist starts with backups' WHERE id='plan'")
    repaired, session = inbox_related.related(db, query, **options)
    assert repaired.target.revision == 3
    assert "backups" in repaired.snippet
    assert session.target == results[1].target


def test_cached_plan_is_filtered_after_access_is_revoked(db, repo, tmp_path, monkeypatch):
    _plan(db, repo, "plan", "Certificate Rotation")
    (tmp_path / "runbook.md").write_text("# Runbook\n\nCertificate rotation uses the staging issuer.\n")
    _index(db, repo, tmp_path)
    query = "Where is the Certificate Rotation plan?"
    options = dict(repo_root=repo, person="reader")
    first = inbox_related.related(db, query, **options)
    assert [result.kind for result in first] == ["plan", "document"]
    assert inbox_related.related(db, query, **options) == first

    searches = []
    search = kb.search
    document = kb.document

    def count_search(*args, **kwargs):
        searches.append(True)
        return search(*args, **kwargs)

    def revoke_while_opening_document(*args, **kwargs):
        with db.tx() as c:
            c.execute("UPDATE plans SET owner='someone-else' WHERE id='plan'")
        return document(*args, **kwargs)

    monkeypatch.setattr(kb, "search", count_search)
    # A no-op reindex only writes the source's sync cursor.
    source_id = db.conn.execute("SELECT id FROM kb_sources").fetchone()[0]
    kb.sync(db, source_id)
    assert inbox_related.related(db, query, **options) == first
    monkeypatch.setattr(kb, "document", revoke_while_opening_document)
    assert inbox_related.related(db, query, **options) == first[1:]
    assert searches == []
    monkeypatch.setattr(kb, "document", document)
    assert inbox_related.related(db, query, **options) == first[1:]
    assert len(searches) == 1


@pytest.mark.variant("a cached hit must follow Library access gained and lost since")
def test_linked_plan_prefers_confirmed_library_target_on_each_lookup(db, repo):
    plan_id = "v_0123456789ab"
    doc_id = "doc_rotation"
    _plan(db, repo, plan_id, "Certificate Rotation")
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev) VALUES (?, ?, 'reader', 4)",
                  (plan_id, doc_id))

    query = "Where is the Certificate Rotation plan?"
    options = dict(repo_root=repo, person="reader")
    local, = inbox_related.related(db, query, **options)
    assert local.target == inbox_related.RelatedTarget("local_plan", plan_id, repo=repo, revision=1)
    shared, = inbox_related.related(db, query, readable_shared_plans={doc_id}, **options)
    assert shared.target == inbox_related.RelatedTarget("shared_plan", doc_id, repo=repo, revision=4)
    assert inbox_related.related(db, query, source=("plan", doc_id), readable_shared_plans={doc_id}, **options) == []
    assert inbox_related.related(db, query, **options) == [local]

    with db.tx() as c:
        c.execute("UPDATE plan_shares SET access_refused='not_found' WHERE plan_id=?", (plan_id,))

    assert inbox_related.related(db, query, readable_shared_plans={doc_id}, **options) == [local]


@pytest.mark.variant("a cached session hit must not outlive a switch of Claude identity")
def test_related_uses_current_claude_identity(db, repo, monkeypatch):
    _plan(db, repo, "v_0123456789ab", "Certificate Rotation", owner=None)
    _plan(db, repo, "v_0123456789ac", "Certificate Rotation")
    _plan(db, repo, "v_0123456789ad", "Certificate Rotation", owner=None)
    identities = {"v_0123456789ab": "claude org Previous name (same)",
                  "v_0123456789ac": "claude org Other (other)"}
    monkeypatch.setattr(signin_pause, "_read_state", lambda: {"identity": identities})
    query = "Where is the Certificate Rotation plan?"
    options = dict(repo_root=repo, person="reader")

    result, = inbox_related.related(db, query, claude_identity="claude org New name (same)", **options)
    assert result.target.id == "v_0123456789ab"
    result, = inbox_related.related(db, query, claude_identity="claude org Other (other)", **options)
    assert result.target.id == "v_0123456789ac"
    assert inbox_related.related(db, query, **options) == []

    identities["v_0123456789ab"] = "claude org Other (other)"
    assert inbox_related.related(db, query, claude_identity="claude org New name (same)", **options) == []


def test_slow_search_yields_to_inbox_and_caches_for_next_lookup(db, repo, tmp_path, monkeypatch):
    (tmp_path / "runbook.md").write_text("# Runbook\n\nCertificate rotation uses the staging issuer.\n")
    _index(db, repo, tmp_path)
    released = Event()
    completed = []
    search = kb.search

    def held_search(*args, **kwargs):
        completed.append(released.wait(3))
        return search(*args, **kwargs)

    query = "certificate rotation"
    with monkeypatch.context() as patch:
        with ThreadPoolExecutor(max_workers=1) as pool:
            patch.setattr(inbox_related, "_pool", pool)
            patch.setattr(kb, "search", held_search)
            patch.setattr(inbox_related, "_BUDGET", 0.2)
            # A slow machine mustn't abandon the search that the next lookup reads from the cache.
            patch.setattr(inbox_related, "_SEARCH_BUDGET", 30)
            try:
                assert inbox_related.related(db, query, repo_root=repo, person=None) is None
            finally:
                released.set()
    assert completed == [True]
    monkeypatch.setattr(kb, "search", lambda *args, **kwargs: pytest.fail("the next lookup should use the cache"))
    monkeypatch.setattr(inbox_related, "_BUDGET", 5)  # the cached read is under test, not its speed
    assert [r.kind for r in inbox_related.related(db, query, repo_root=repo, person=None)] == ["document"]
    monkeypatch.setattr(inbox_related, "monotonic", lambda: 10.0)
    assert inbox_related.related(db, query, repo_root=repo, person=None, deadline=10.0) is None
