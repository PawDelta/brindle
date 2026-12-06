"""TEMPORARY diagnostics for group g24a on the Windows runner; removed before the branch is reported."""

import pytest
import test_session_sync as T
from test_session_sync import sync_resolver_session, told  # noqa: F401 (fixtures)

from brindle import session_sync, view
from brindle.service import inbox


def test_diag_resolver(db, sync_resolver_session, monkeypatch):  # noqa: F811
    calls = []
    try:
        T.test_sync_resolver_inbox_after_failure(db, sync_resolver_session, monkeypatch)
        calls.append("test passed")
    except BaseException as e:
        calls.append(f"test: {e!r}"[:300])
    ws = sync_resolver_session
    home = db.get_workspace("session")
    for label, thunk in (
            ("snapshot", lambda: [(e.get("id"), e.get("kind"), [(a.get("id"), a.get("locked"), a.get("status"))
                                                               for a in e.get("agents", [])])
                                  for e in view.snapshot(db, ws.repo_root, panes={})]),
            ("home", lambda: home),
            ("conflict", lambda: session_sync.conflict(db, home.repo_root, home.branch)),
            ("resolving", lambda: session_sync._resolving(db, home, "origin-sha")),
            ("needs_you", lambda: session_sync.needs_you(db, home)),
            ("sync rows", lambda: [dict(r) for r in db.conn.execute("SELECT * FROM session_sync")]),
            ("resolver rows", lambda: [dict(r) for r in db.conn.execute("SELECT * FROM session_sync_resolvers")]),
            ("items", lambda: inbox.items(db, ws.repo_root, panes={}))):
        try:
            calls.append(f"{label}: {thunk()!r}"[:1200])
        except BaseException as e:
            calls.append(f"{label} raised {e!r}"[:600])
    pytest.fail("\n".join(calls))
