"""TEMPORARY Windows diagnostics (shared plan docs, plans); removed before the branch is reported."""

import json

from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixture
from test_plans import connected_app, session  # noqa: F401 - fixture
from test_plans import test_big_goal_offers_a_planning_doc as _plan
from test_shared_plan_docs import parts  # noqa: F401 - fixture
from test_shared_plan_docs import test_ask_the_supervisor_without_a_session as _ask


def _run(fn, *a):
    try:
        fn(*a)
        return "passed"
    except BaseException as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(e)[:300]}"


def test_diag_plan(db, session, monkeypatch, connected_app, caplog):  # noqa: F811
    from brindle import mcp_server
    seen = []
    real = mcp_server.set_goal
    monkeypatch.setattr(mcp_server, "set_goal", lambda *a, **k: (lambda r: (seen.append(
        (repr(r)[:600], repr(db.get_autopilot("boss"))[:900])), r)[1])(real(*a, **k)))
    r = _run(_plan, False, db, session, monkeypatch, connected_app)
    assert False, json.dumps([r, seen, caplog.text[-3000:]], default=str)


def test_diag_ask(db, parts, monkeypatch, caplog):  # noqa: F811
    from brindle import providers
    seen = []
    real = providers.get_provider

    def get(name):
        p = real(name)
        if name == "claude":
            cmd = p.command

            def command(ctx):
                try:
                    return cmd(ctx)
                except BaseException as e:
                    seen.append(f"{type(e).__name__}: {str(e)[:400]}")
                    raise
            p.command = command
        return p
    monkeypatch.setattr(providers, "get_provider", get)
    r = _run(_ask, db, parts, monkeypatch, "claude", False)
    assert False, json.dumps([r, seen, caplog.text[-3000:]], default=str)
