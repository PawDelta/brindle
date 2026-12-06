"""TEMPORARY diagnostics for group g24a on the Windows runner; removed before the branch is reported."""

import pytest
import test_session_sync as T
from test_session_sync import sync_resolver_session, told  # noqa: F401 (fixtures)

from brindle import view


def _spy(monkeypatch, mod, name, calls):
    real = getattr(mod, name)

    def wrapper(*a, **k):
        try:
            got = real(*a, **k)
        except BaseException as e:
            calls.append(f"{name}{a[1:]!r} raised {e!r}"[:600])
            raise
        calls.append(f"{name}{a[1:]!r} -> {got!r}"[:600])
        return got

    monkeypatch.setattr(mod, name, wrapper)


def test_diag_resolver(db, sync_resolver_session, monkeypatch):  # noqa: F811
    calls = []
    for n in ("session_workspaces", "live_agents", "_stopped_root", "retired", "current_agents", "past_worker"):
        _spy(monkeypatch, view, n, calls)
    try:
        T.test_sync_resolver_inbox_after_failure(db, sync_resolver_session, monkeypatch)
        calls.append("test passed")
    except BaseException as e:
        calls.append(f"test: {e!r}"[:400])
    calls.append(repr([dict(r) for r in db.conn.execute("SELECT id, repo_root, path, kind FROM workspaces")]))
    pytest.fail("\n".join(calls))
