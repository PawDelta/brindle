import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import sh
from brindle import agents, codemap, git, workspaces
from brindle.codemap import _broad_search
from brindle.db import Agent


@pytest.fixture
def mapped(repo, monkeypatch):
    """A repo with a graphify graph, and graphify on PATH."""
    (repo / "graphify-out").mkdir()
    (repo / "graphify-out" / "graph.json").write_text("{}")
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: f"/bin/{cmd}")
    return repo


def test_graph_query_log_records_read_only_graphify_commands_per_agent(db, mapped):
    ws = workspaces.create(db, str(mapped), "feat").workspace
    for aid in ("w1", "w2"):
        db.add_agent(Agent(aid, ws.id, "developer", "claude", None, "headless", "idle", "@0", None, time.time()))
    for aid, cmd in [("w1", "graphify query 'auth'"), ("w1", "git status"), ("w1", "graphify update ."),
                     ("w2", "graphify path a b")]:
        agents.pre_tool_decision(db, db.get_agent(aid), {"tool_name": "Bash", "tool_input": {"command": cmd}})
    rows = codemap.graph_queries(db, ws.repo_root, "w1")
    assert [(r.agent_id, r.branch, r.task) for r in rows] == [("w1", "feat", "graphify query 'auth'")]
    assert len(codemap.graph_queries(db, ws.repo_root)) == 2


def test_graph_nudge_once_on_broad_search_only_and_decision_unchanged(db, mapped, repo):
    ws = workspaces.create(db, str(mapped), "feat").workspace
    db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "headless", "idle", "@0", None, time.time()))
    a = db.get_agent("w1")

    def run(cmd):
        return agents.pre_tool_decision(db, a, {"tool_name": "Bash", "tool_input": {"command": cmd}})

    def note(out):
        return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext")

    baseline = agents._pre_tool_decision(db, a, {"tool_name": "Bash", "tool_input": {"command": "grep -rn foo ."}})
    (Path(ws.path) / "src.v2").mkdir()
    (Path(ws.path) / "Makefile").write_text("")
    (Path(ws.path) / "a.py").write_text("")
    for named in ("grep -n foo a.py", "rg foo a.py Makefile", "rg foo Makefile", "rg -efoo a.py",
                  "rg --regexp=foo a.py", "git log | grep -r foo", 'rg -F "|" a.py', 'rg -F ";" a.py',
                  "cd src.v2 && rg foo ../a.py", "cd $X && rg foo a.py", 'rg foo "a".py', r"rg foo ./a\.py",
                  "(cd src.v2 && pwd); rg foo a.py", "cd nope || rg foo a.py", "rg foo a.py 2>&1",
                  "rg foo a.py # exact file", "{ cd src.v2; }; rg foo a.py"):
        assert note(run(named)) is None, named
    assert _broad_search("rg cd src", ws.path) and _broad_search("rg foo a.py \\# x", ws.path)
    assert _broad_search('rg -n "foo|bar"', ws.path) and _broad_search("rg foo src.v2", ws.path)
    first = run("grep -rn foo .")
    assert "graphify query" in note(first)
    assert {k: v for k, v in (first or {}).get("hookSpecificOutput", {}).items() if k != "additionalContext"} == (
        (baseline or {}).get("hookSpecificOutput") or {"hookEventName": "PreToolUse"})
    assert note(run("rg foo")) is None   # once per agent
    db.add_agent(Agent("w2", ws.id, "developer", "claude", None, "headless", "idle", "@0", None, time.time()))
    assert note(agents.pre_tool_decision(db, db.get_agent("w2"), {
        "tool_name": "Bash", "tool_input": {"command": "git grep foo"}})) is not None
    (mapped / "graphify-out" / "graph.json").unlink()
    db.add_agent(Agent("w3", ws.id, "developer", "claude", None, "headless", "idle", "@0", None, time.time()))
    assert note(agents.pre_tool_decision(db, db.get_agent("w3"), {
        "tool_name": "Bash", "tool_input": {"command": "rg foo"}})) is None


def _fake_graph(path: Path, hub: str) -> None:
    nodes = [{"id": f"n{i}", "label": hub if i == 0 else f"f{i}", "community": i % 2,
              "community_name": "Alpha" if i % 2 == 0 else "Beta",
              "source_file": "src/a.py", "source_location": f"L{10 + i}"} for i in range(5)]
    links = [{"source": "n0", "target": f"n{i}"} for i in range(1, 5)]
    path.write_text(json.dumps({"nodes": nodes, "links": links}))


def test_supervisor_repo_map_is_in_the_supervisor_prompt_and_cached_per_graph_revision(db, mapped, monkeypatch):
    graph = mapped / "graphify-out" / "graph.json"
    _fake_graph(graph, "Hub")
    stamp = graph.stat().st_mtime
    ws = workspaces.adopt_root(db, str(mapped))
    db.add_agent(Agent("s1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@0", None, time.time()))
    prompt = agents._profile_for(db, db.get_agent("s1"), ws).prompt
    assert "Alpha (3)" in prompt and "Beta (2)" in prompt and "Hub src/a.py:10" in prompt
    assert "graphify affected" in prompt
    worker = agents.worker_brief(ws)
    assert "Alpha (3)" not in worker
    renders, render = [], codemap._render_map
    monkeypatch.setattr(codemap, "_render_map", lambda data: renders.append(data) or render(data))
    assert "Hub src" in codemap.supervisor_map(mapped)
    assert renders == []
    _fake_graph(graph, "Renamed")
    os.utime(graph, (stamp, stamp))
    assert "Renamed src" in codemap.supervisor_map(mapped)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can't hand a held lock to a child by descriptor "
                    "(codemap._HANDS_LOCK_OVER): its runners take the lock themselves, as the next test has them")
def test_graphify_single_flight(mapped, monkeypatch):
    import importlib.util

    monkeypatch.setattr("brindle.git.paths", lambda *a, **kw: [])
    codemap.copy_to_store(mapped / codemap.GRAPH, str(mapped))
    checkout = mapped.parent / "session"
    checkout.mkdir()
    (checkout / "brindle.py").write_text("raise SystemExit('checkout decoy imported')")
    completions, started = [], []
    real_popen = codemap.subprocess.Popen
    spec = importlib.util.spec_from_file_location("independent_codemap", codemap.__file__)
    caller = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(caller)

    class Process:
        def wait(self):
            if len(started) == 1:
                for _ in range(30):
                    caller.refresh_later(str(checkout) + "/.", str(mapped))
                caller.refresh(str(checkout), str(mapped))
                assert len(started) == 1

    def launch(argv, **kw):
        if argv[0] == "git":      # finding the repo's main checkout
            return real_popen(argv, **kw)
        if "graphify" not in argv:
            # Exercise the child bootstrap (brindle.entry, with the real
            # interpreter flags), replacing only its graph update work.
            module = argv.index("-m")
            probe = [*argv[:module], "-c",
                     "import brindle.codemap as c; "
                     "c._run_refresh = lambda *a: print('runner reached'); "
                     "from brindle.entry import main; main()",
                     *argv[module + 2:]]
            child = real_popen(probe, cwd=kw["cwd"], stdout=codemap.subprocess.PIPE,
                               stderr=codemap.subprocess.PIPE, text=True)
            stdout, stderr = child.communicate()
            assert child.returncode == 0, stderr
            assert stdout.strip() == "runner reached"
            # Model inherited descriptors surviving the launching caller's exit.
            fd = os.dup(kw["pass_fds"][0])
            completions.append(lambda: codemap._run_refresh(argv[-3], argv[-2], fd))
            return Process()
        started.append(argv)
        return Process()

    monkeypatch.setattr(codemap.subprocess, "Popen", launch)
    assert caller.seed_session(checkout, str(mapped)) is True
    assert codemap.seed_session(checkout, str(mapped)) is False
    codemap.refresh_later(str(checkout), str(mapped))
    assert len(completions) == 1
    assert not started
    del caller  # Its detached runner and lock must remain alive.
    spec.loader.exec_module(caller := importlib.util.module_from_spec(spec))
    caller.refresh_later(str(checkout), str(mapped))
    assert len(completions) == 1
    completions.pop(0)()
    assert len(started) == 2
    assert all(argv[:4] == ["nice", "-n", "10", "graphify"] for argv in started)
    assert not completions
    codemap.refresh(str(checkout), str(mapped))
    assert len(started) == 3


def test_runners_claim_the_lock_themselves_where_it_cannot_be_handed_over(mapped, monkeypatch):
    """Windows: two runners started before either has the lock still build in turn."""
    monkeypatch.setattr(codemap, "_HANDS_LOCK_OVER", False)
    monkeypatch.setattr("brindle.git.paths", lambda *a, **kw: [])
    runners, builds = [], []

    def start(argv, **kw):
        assert not kw["pass_fds"]
        runners.append((argv[-3], argv[-2], int(argv[-1])))

    def build(checkout, repo_root, lock_fd):
        builds.append(checkout)
        if len(builds) == 1:
            codemap._run_refresh(*runners.pop())   # the second runner, while this one builds
            assert len(builds) == 1

    monkeypatch.setattr(codemap.spawn, "start", start)
    monkeypatch.setattr(codemap, "_start_refresh", build)
    codemap.refresh_later(str(mapped), str(mapped))
    codemap.refresh_later(str(mapped), str(mapped))
    codemap._run_refresh(*runners.pop(0))
    assert len(builds) == 2 and not runners       # the loser's request became a follow-up


def test_first_graph_is_built_at_repo_root(db, repo, monkeypatch, first_code_graph):
    monkeypatch.setattr("brindle.git.paths", lambda *a, **kw: [])
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: f"/bin/{cmd}")
    runners, builds = [], []

    def start(argv, **kw):
        if "_graphify-refresh" in argv:
            runners.append((argv[-3], argv[-2], os.dup(kw["pass_fds"][0]) if kw["pass_fds"] else -1))
        else:
            builds.append(argv)
            graph = repo / codemap.GRAPH
            graph.parent.mkdir(exist_ok=True)
            graph.write_text('{"nodes": []}')
        return SimpleNamespace(stdin=None)

    monkeypatch.setattr(codemap.spawn, "start", start)
    # A graph built by hand at the root (or whose store was pruned) is kept out of git,
    # not rebuilt, and stored, so a new session's checkout is seeded from it.
    (repo / codemap.GRAPH.parent).mkdir()
    (repo / codemap.GRAPH).write_text('{"nodes": []}')
    assert not codemap.seed_session(repo, str(repo)) and not builds
    assert not [f for f in git.dirty_files(str(repo)) if f.startswith(codemap.GRAPH.parent.as_posix())]
    # Not while a build at the root holds its lock: its graph may be half-written.
    with codemap._refresh_files(str(repo.resolve()))[0].open("a") as held:
        codemap.filelock.acquire(held)
        assert not codemap.seed_session(repo / "elsewhere", str(repo))
        assert not codemap.store_path(repo).is_file()
    ws = workspaces.create(db, str(repo), "brindle/session-9").workspace
    codemap.seed_session(ws.path, ws.repo_root)
    assert (Path(ws.path) / codemap.GRAPH).is_file() and codemap.store_path(repo).is_file()
    runners.clear()
    (repo / codemap.GRAPH).unlink()
    codemap.store_path(repo).unlink()
    # A merge's refresh can be what starts the first build.
    codemap.refresh_later(str(repo), str(repo))
    assert len(runners) == 1
    # While it holds the lock, a session seeding neither builds nor queues a redo
    # (where the runner inherits the lock: on Windows it takes it once started).
    if codemap._HANDS_LOCK_OVER:
        assert not codemap.seed_session(repo, str(repo)) and len(runners) == 1
    codemap._run_refresh(*runners.pop())
    assert len(builds) == 1
    assert builds[0][-4:] == ["graphify", "extract", ".", "--code-only"]
    assert codemap.store_path(repo).is_file()
    # Its output stays out of the next `git add -A`.
    assert not [f for f in git.dirty_files(str(repo)) if f.startswith(codemap.GRAPH.parent.as_posix())]
    (repo / codemap.GRAPH).unlink()
    codemap.store_path(repo).unlink()
    # A first build that makes no graph isn't started again for the same commit.
    monkeypatch.setattr(codemap.spawn, "start",
                        lambda argv, **kw: runners.append((argv[-3], argv[-2], -1)) if "_graphify-refresh" in argv
                        else builds.append(argv) or SimpleNamespace(stdin=None))
    assert codemap.seed_session(repo, str(repo))
    codemap._run_refresh(*runners.pop())
    assert len(builds) == 2 and not codemap.seed_session(repo, str(repo)) and not runners
    codemap._failed_marker(repo).unlink()
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: None)
    assert not codemap.seed_session(repo, str(repo))
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: f"/bin/{cmd}")
    config = repo / ".brindle"
    config.mkdir(exist_ok=True)
    (config / "config.json").write_text(json.dumps({"graphify": False}))
    assert not codemap.seed_session(repo, str(repo))
    assert not runners


def test_only_a_repos_own_checkouts_are_seeded_from_its_code_map(tmp_path, monkeypatch):
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: f"/bin/{cmd}")
    monkeypatch.setattr(codemap, "refresh_later", lambda *args: None)
    one, two = tmp_path / "one" / "app", tmp_path / "two" / "app"
    for root in (one, two):
        root.mkdir(parents=True)
        sh("git init -q && git commit -qm base --allow-empty", root)
    (one / codemap.GRAPH.parent).mkdir()
    (one / codemap.GRAPH).write_text('{"nodes": []}')
    codemap.copy_to_store(one / codemap.GRAPH, str(one))
    assert not codemap.seed_session(two) and not (two / codemap.GRAPH).exists()
    worktree = tmp_path / "feat"
    sh(f'git worktree add -q -b feat "{worktree}"', one)
    assert codemap.seed_session(worktree) and (worktree / codemap.GRAPH).is_file()
    # A stored graph copied into a folder of the checkout's own stays out of `git add -A`.
    codemap.copy_to_store(one / codemap.GRAPH, str(two))
    assert codemap.seed_session(two) and (two / codemap.GRAPH).is_file()
    assert not [f for f in git.dirty_files(str(two)) if f.startswith(codemap.GRAPH.parent.as_posix())]


def test_an_unwritable_git_exclude_does_not_stop_a_seeding(mapped):
    exclude = mapped / ".git" / "info" / "exclude"
    exclude.unlink(missing_ok=True)
    exclude.mkdir(parents=True)      # opening it fails with an OSError on every platform
    assert codemap.seed_session(mapped, str(mapped)) is False


@pytest.mark.parametrize("tracked", [
    pytest.param(True, marks=pytest.mark.variant("issue 235: automatic graphify must preserve tracked semantic artifacts")),
    pytest.param(False, marks=pytest.mark.variant("disabling graphify refresh must preserve untracked artifacts too")),
])
def test_automatic_rebuild_preserves_tracked_graph_or_can_be_disabled(mapped, monkeypatch, tracked):
    from brindle import git

    graph = mapped / codemap.GRAPH
    _fake_graph(graph, "Semantic hub")
    for name in ("graph.html", "GRAPH_REPORT.md", "manifest.json"):
        (graph.parent / name).write_text("semantic graph artifact")
    original = {p: p.read_bytes() for p in graph.parent.iterdir()}
    # Model the git index without spawning git; graphify would downgrade all artifacts.
    monkeypatch.setattr(git, "paths", lambda *a, **kw: [str(p.relative_to(mapped)) for p in original] if tracked else [])
    if not tracked:
        config = mapped / ".brindle"
        config.mkdir(exist_ok=True)
        (config / "config.json").write_text(json.dumps({"graphify_auto_refresh": False}))

    started = []

    def rebuild(argv, **kw):
        started.append(argv)
        for path in original:
            path.write_text('{"nodes": []}')

    monkeypatch.setattr(codemap.subprocess, "Popen", rebuild)
    for refresh in (codemap.refresh, codemap.refresh_later):
        refresh(str(mapped), repo_root=str(mapped))
        assert {p: p.read_bytes() for p in original} == original
    assert codemap.graph_path(mapped) == graph  # Queries remain available.
    graph.unlink()
    assert codemap.seed_session(mapped, repo_root=str(mapped)) is False
    assert not graph.exists()
    assert not started


def test_session_graph_resolution_and_seeding(db, mapped, monkeypatch):
    store = codemap.store_path(mapped)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text('{"nodes": [{"id": "seed-node"}]}')
    cache = mapped / "graphify-out" / "cache" / "ast" / "v1"
    cache.mkdir(parents=True)
    (cache / "entry.json").write_text('{"nodes": []}')

    started, runners = [], []
    real_popen = codemap.subprocess.Popen

    def fake_popen(argv, **kw):
        if "_graphify-refresh" in argv:      # the refresh runner
            # The lock's descriptor is handed over; on Windows the runner takes the lock itself (-1).
            runners.append((argv[-3], argv[-2] or None,
                            os.dup(kw["pass_fds"][0]) if kw["pass_fds"] else int(argv[-1])))
            return SimpleNamespace(stdin=None)     # spawn.start reads a started process's stdin on Windows
        if "graphify" in argv:
            seeded_cache = Path(kw["cwd"]) / "graphify-out" / "cache" / "ast" / "v1" / "entry.json"
            assert seeded_cache.read_bytes() == (cache / "entry.json").read_bytes()
            started.append(argv)
            return SimpleNamespace(stdin=None)
        return real_popen(argv, **kw)

    monkeypatch.setattr(codemap.subprocess, "Popen", fake_popen)

    session_ws = workspaces.create(db, str(mapped), "session-branch").workspace
    worker_ws = workspaces.create(db, str(mapped), "worker-task", base="session-branch").workspace

    prompt = agents.worker_brief(worker_ws)   # a worker's repo brief
    codemap._run_refresh(*runners.pop())
    session_graph = Path(session_ws.path) / "graphify-out" / "graph.json"
    assert "Code map:" in prompt and str(session_graph) in prompt
    assert session_graph.is_file()
    assert json.loads(session_graph.read_text()) == {"nodes": [{"id": "seed-node"}]}
    assert started == [[*([] if sys.platform == "win32" else ["nice", "-n", "10"]),     # Windows has no nice
                        "graphify", "update", session_ws.path, "--force"]]
    # One graph per repo: the session checkout links to it, kept out of git status.
    out = Path(session_ws.path) / "graphify-out"
    assert out.is_symlink() and out.resolve() == codemap.shared_out(mapped).resolve()
    assert git.out(["status", "--porcelain"], session_ws.path) == ""
    codemap.remove_session_graph(session_ws.path)
    assert not out.exists() and (codemap.shared_out(mapped) / "graph.json").is_file()
    (mapped / codemap.GRAPH).unlink()
    assert codemap.seed_session(mapped, str(mapped)) is True
    codemap._run_refresh(*runners.pop())

    # Config switch disables graph
    monkeypatch.setattr("brindle.config.load_repo_config", lambda root: type("Cfg", (), {"graphify": False})())
    assert codemap.graph_path(worker_ws) is None
    assert codemap.seed_session(session_ws.path) is False
