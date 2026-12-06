"""TEMPORARY Windows diagnostics for the not-traced bucket; removed before the branch is reported."""

import json
import os
import sys
import time

import pytest

from brindle import agents, cull, status_cache, tmux, view
from test_agents import ws  # noqa: F401 - fixture
from test_load_speed_startup import fake_git  # noqa: F401 - fixture
from test_load_speed_startup import test_background_count_stores_counts_the_next_daemon_shows as _counts
from test_opencode_provider import test_permission_policy_denies_through_the_plugins_pre_tool_hook as _oc
from test_remnants import add_agent


def _run(fn, *a, **k):
    try:
        fn(*a, **k)
        return "passed"
    except BaseException as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(e)[:300]}"


def test_diag_vet_fchmod_scandir(tmp_path, brindle_home):
    from brindle import cloud_credential as cc, company_identity as ci
    out = {"fchmod": hasattr(os, "fchmod"), "exe": sys.executable,
           "modes": [oct(os.stat(p).st_mode) for p in (sys.executable, os.path.dirname(sys.executable))]}
    out["vet"] = _run(cc._vet, sys.executable, "x")
    out["remember"] = _run(ci._remember_launch, "k")
    d = tmp_path / "src"
    d.mkdir()

    def ent():
        e = {x.name: x for x in os.scandir(tmp_path)}["src"].stat(follow_symlinks=False)
        return e.st_mtime_ns, e.st_ctime_ns, e.st_size
    a, s1 = ent(), os.stat(d)
    time.sleep(0.05)
    (d / "new.py").write_text("x")
    b, s2 = ent(), os.stat(d)
    out["scandir"] = [a, b, (s1.st_mtime_ns, s1.st_ctime_ns), (s2.st_mtime_ns, s2.st_ctime_ns)]
    out["monotonic"] = time.get_clock_info("monotonic").resolution
    assert False, json.dumps(out)


def test_diag_counts(db, tmp_path, monkeypatch, fake_git, caplog):  # noqa: F811
    seen = []
    real_counted, real_store = status_cache.counted, view.store_counts
    monkeypatch.setattr(status_cache, "counted",
                        lambda *a: (lambda r: (seen.append(("counted", a, repr(r)[:200])), r)[1])(real_counted(*a)))

    def store(db_, wss):
        real_store(db_, wss)
        seen.append(("stored", [dict(r) for r in db_.git_counts().values()],
                     [status_cache.commits(w.path, w.base_branch) for w in wss]))
    monkeypatch.setattr(view, "store_counts", store)
    r = _run(_counts, db, tmp_path, monkeypatch, fake_git, 2, True)
    assert False, json.dumps([r, seen, caplog.text[-2000:]], default=str)


def test_diag_opencode(db, ws, brindle_home, monkeypatch):  # noqa: F811
    seen = []
    real = agents.permission_request_decision
    monkeypatch.setattr(agents, "permission_request_decision",
                        lambda db_, a, payload, **k: (lambda r: (seen.append((payload, r)), r)[1])(
                            real(db_, a, payload, **k)))
    r = _run(_oc, db, ws, brindle_home, monkeypatch)
    assert False, json.dumps([r, os.path.expanduser("~/.ssh/id_rsa"), seen], default=str)


def _state(ws_):
    panes = tmux.list_panes()
    return {"sessions": tmux.list_sessions(), "panes": dict(panes), "exits": panes.exits,
            "windows": tmux._tmux("list-windows", "-a", "-F", "#{session_name} #{window_id} #{window_name}",
                                  check=False).stdout}


def test_diag_chat_exit(db, ws, brindle_home):  # noqa: F811
    a = agents.spawn(db, ws, "developer", provider_name="shell", watch_pane=True)
    log = [("spawned", db.get_agent(a.id).status, a.tmux_window, _state(ws))]
    tmux._tmux("new-window", "-d", "-t", f"={ws.tmux_session}:", "-n", "extra")
    log.append(("extra", db.get_agent(a.id).status, _state(ws)))
    time.sleep(5)
    log.append(("5s", db.get_agent(a.id).status, _state(ws)))
    hooks = brindle_home / "hooks.log"
    log.append(("hooks", hooks.read_text(errors="replace")[-3000:] if hooks.exists() else None))
    assert False, json.dumps(log, default=str)


def test_diag_orphans(db, repo):
    from brindle import workspaces
    ws_ = workspaces.create(db, str(repo), "feat-live").workspace
    tmux.ensure_session(ws_.tmux_session, ws_.path, {})
    pane = tmux.new_window(ws_.tmux_session, "agent", ws_.path, ["sleep", "60"], {})
    add_agent(db, ws_, "live", status="processing", result=None, window=pane)
    tmux.ensure_session("brindle_proj_feat-orphan", str(repo), {})
    time.sleep(1)
    log = [("before", pane, _state(ws_), sorted(view.live_agents(db, tmux.list_panes())),
            {s: tmux.session_pane_ids(s) for s, _ in tmux.list_sessions()})]
    log.append(("culled", cull.orphan_sessions(db)))
    log.append(("after", _state(ws_)))
    assert False, json.dumps(log, default=str)
