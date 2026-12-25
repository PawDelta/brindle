from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from brindle import inbox_related, kb, signin_pause, visuals
from brindle.db import Agent, Workspace


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(visuals, "enabled", lambda: True)
    monkeypatch.setattr(signin_pause, "_read_state", lambda: {})
    return str(tmp_path)


def _plan(db, repo, plan_id, title, owner="reader"):
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, 'plan', ?, 1, 1, 1)", (plan_id, plan_id, repo, plan_id, title))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at, owner)"
                  " VALUES (?, ?, 1, ?, '[]', '[]', 'open', 1, 1, ?)", (plan_id, plan_id, title, owner))


def _index(db, repo_key, folder):
    source = kb.add_source(db, repo_key, "folder", str(folder))
    kb.sync(db, source)


def test_explicit_references_precede_repo_text_matches(db, repo, tmp_path):
    _plan(db, repo, "plan", "Rollback Checklist")
    _plan(db, repo, "own", "Certificate Rotation")
    _plan(db, repo + "/elsewhere", "other-repo", "Certificate Rotation")
    _plan(db, repo, "other-person", "Certificate Rotation", owner="someone-else")
    ws = Workspace("ws", repo, "Past deployment", "main", "main", None, repo, None, "past", 1)
    db.add_workspace(ws)
    db.add_agent(Agent("past", ws.id, "supervisor", "claude", None, "interactive", "done", "", None, 1))
    with db.tx() as c:
        c.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES ('past', 'main', ?, 1)",
                  ("https://github.com/example/repo/pull/61",))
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
    (tmp_path / "runbook.md").write_text("<div hidden>Certificate rotation uses the issuer.</div>\n")
    assert inbox_related.related(db, "Can you show me runbook.md?", **options) == []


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
    monkeypatch.setattr(kb, "document", revoke_while_opening_document)
    assert inbox_related.related(db, query, **options) == first[1:]
    monkeypatch.setattr(kb, "document", document)
    assert inbox_related.related(db, query, **options) == first[1:]
    assert searches == []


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


def test_slow_search_yields_to_inbox_and_discards_late_results(db, repo, tmp_path, monkeypatch):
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
            try:
                assert inbox_related.related(db, query, repo_root=repo, person=None) == []
            finally:
                released.set()
    assert completed == [True]
    assert [r.kind for r in inbox_related.related(db, query, repo_root=repo, person=None)] == ["document"]
