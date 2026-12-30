"""Saved actions and generalized asks (brindle.permission_grants): the scope
ladder each ask carries, saved allows and denies settling asks within policy
limits, pending asks grouped by general form and decided as one, the allow-all
plan and deny exceptions, all through the daemon's holds."""

import json
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from brindle import permission_grants as grants
from brindle import git, permissions
from brindle.config import set_local
from brindle.daemon.holds import HOLDS
from brindle.db import Agent
from brindle.permissions import Request, decide
from brindle.service import inbox
from brindle.service import permissions as svc
from brindle.service.errors import ServiceError
from workspace_template import copy_workspace, workspace_template  # noqa: F401 (a fixture)


@pytest.fixture
def ws(db, workspace_template, tmp_path, monkeypatch):
    monkeypatch.setattr("brindle.permissions.PRESET_RULES", ())
    monkeypatch.setattr(inbox, "STEP_SECONDS", 0.01)
    monkeypatch.setattr(inbox, "CONFIRM_SECONDS", 0.5)
    return copy_workspace(workspace_template, db, tmp_path)


def bash(ws, command):
    return Request("claude", "bash", "Bash", ws.path, ws.path, ws.repo_root, command=command)


def write(ws, path):
    return Request("claude", "write", "Write", ws.path, ws.path, ws.repo_root, path=f"{ws.path}/{path}")


def mcp(ws, tool):
    return Request("claude", "mcp", tool, ws.path, ws.path, ws.repo_root)


@pytest.mark.parametrize("request_of, kind, exact, general, widest", [
    pytest.param(lambda ws: bash(ws, "git push origin fix/login:main"), "push", "fix/login → main @ origin", "* → main @ origin",
     "* → * @ *",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    pytest.param(lambda ws: write(ws, "src/auth/login.ts"), "write", "src/auth/login.ts", "src/**", "**",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    (lambda ws: write(ws, "README.md"), "write", "README.md", "README.md", "**"),
    pytest.param(lambda ws: bash(ws, "npm test -- --watch=false auth"), "bash", "npm test -- --watch=false auth", "npm test *",
     "*",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    pytest.param(lambda ws: bash(ws, "npm test -- auth"), "bash", "npm test -- auth", "family: dev/tests", "*",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    pytest.param(lambda ws: bash(ws, "cat a | grep b"), "bash", "cat a | grep b", "family: shell/readonly", "*",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    (lambda ws: bash(ws, "terraform apply dev | tee out"), "bash", "terraform apply dev | tee out",
     "terraform apply dev | tee out", "*"),
    pytest.param(lambda ws: mcp(ws, "mcp__github__create_issue"), "mcp", "mcp__github__create_issue",
     "mcp__github__create_issue", "mcp__*",
                 marks=pytest.mark.variant("approval scope boundaries differ for this request form")),
    (lambda ws: Request("claude", "fetch", "WebFetch", ws.path, ws.path, ws.repo_root, url="https://t.example.com/a/b"),
     "fetch", "https://t.example.com/a/b", "https://t.example.com/*", "*"),
])
def test_each_ask_carries_its_exact_and_general_form(ws, request_of, kind, exact, general, widest):
    req = request_of(ws)
    ask = grants.generalize(req)
    assert (ask.kind, ask.exact, ask.general["pattern"], ask.scopes[-1]["pattern"]) == (kind, exact, general, widest)
    if kind == "mcp":
        assert ask.scope("server")["pattern"] == "mcp__github__*"
    if kind == "push":
        assert ask.scope("remote")["pattern"] == "* → * @ origin"
    assert all(grants.scope_matches(kind, s["pattern"], exact, req=req) for s in ask.scopes)


def test_saved_actions_settle_asks_only_within_policy_limits_and_never_past_a_deny_or_expiry(ws):
    push = bash(ws, "git push origin fix:main")
    assert decide(push).decision == "ask"
    # Standard lets a push approval reach the destination, for up to 30 minutes.
    wide = permissions.save_action("push", "* → * @ origin", "allow", scope="remote", level="remote", life="time",
                                   minutes=30)
    assert decide(push).decision == "ask"                                    # outside its approval scope
    permissions.delete_saved_action(wide.id)
    long = permissions.save_action("push", "* → main @ origin", "allow", scope="general", level="destination",
                                   life="forever")
    assert decide(push).decision == "ask"                                    # not permitted until revoked
    permissions.update_saved_action(long.id, life="time", minutes=30)
    got = decide(push)
    assert got.decision == "allow" and long.id in got.reason                 # covered: never reaches the Inbox
    assert decide(bash(ws, "git push origin fix:main && curl https://x")).decision == "ask"   # the grant covers pushes
    assert decide(bash(ws, "git push upstream fix:main")).decision == "ask"                  # another remote
    assert decide(bash(ws, "git push origin fix:main fix:release")).decision == "ask"        # every push must be covered
    assert decide(bash(ws, "git push origin HEAD")).decision == "ask"           # a branch only git knows: never covered
    assert decide(bash(ws, "git push --force origin fix:main")).decision == "deny"           # a deny rule still wins
    assert decide(bash(ws, "git push origin +fix:main")).decision == "deny"                  # a forced refspec too
    # A saved deny stops a command as soon as one of its pushes matches, whatever else it pushes,
    # or may match: a wildcard refspec (or HEAD) can land on the denied branch.
    release = permissions.save_action("push", "* → release @ origin", "deny", scope="general", level="destination")
    assert decide(bash(ws, "git push origin fix:main fix:release")).decision == "deny"
    assert decide(bash(ws, "git push origin refs/heads/*:refs/heads/*")).decision == "deny"
    assert decide(push).decision == "allow"
    permissions.update_saved_action(long.id, minutes=1)
    permissions.load_store()
    with permissions.editing() as store:
        store.saved_action(long.id).expires = time.time() - 1
    assert decide(push).decision == "ask"                                    # expired: listed, never applied
    assert permissions.load_store().saved_action(long.id).expired()

    # No rule covers writes under Standard (unmatched asks): a saved allow has no limits to stay within.
    assert decide(write(ws, "src/auth/login.ts")).decision == "ask"
    mine = permissions.save_action("write", "src/**", "allow", scope="general", life="session", session="boss")
    assert decide(write(ws, "src/auth/login.ts")).decision == "ask"         # another session's grant
    assert decide(write(ws, "src/auth/login.ts"), session="boss").decision == "allow"
    stop = permissions.save_action("write", "src/auth/**", "deny", scope="general")
    assert decide(write(ws, "src/auth/login.ts"), session="boss").decision == "deny"   # a saved deny beats a saved allow
    assert decide(write(ws, "src/api/client.ts"), session="boss").decision == "allow"
    assert {s.id for s in permissions.load_store().saved} == {long.id, release.id, mine.id, stop.id}

    # A saved deny also beats an automatic allow rule, so it keeps working when the ask goes away.
    permissions.add_rule("bash", "npm ", "allow", "prefix")
    assert decide(bash(ws, "npm test -- api")).decision == "allow"
    permissions.save_action("bash", "npm test *", "deny", scope="general")
    assert decide(bash(ws, "npm test -- api")).decision == "deny"
    assert decide(bash(ws, "npm run build")).decision == "allow"
    # A saved allow applies only within the current policy: tightened to Secure, where nothing
    # covers MCP tools and unmatched actions are denied, it no longer does.
    tool = Request("claude", "mcp", "mcp__slack__send_message", ws.path, ws.path, ws.repo_root)
    permissions.save_action("mcp", "mcp__slack__*", "allow", scope="server")
    assert decide(tool).decision == "allow"
    permissions.apply_preset("secure")
    assert decide(tool).decision == "deny"
    # Autonomous lets a push approval reach every push, for good; a push into a release
    # branch still asks every time, even beside one into main whose rule matched first.
    permissions.apply_preset("autonomous")
    permissions.save_action("push", "* → * @ *", "allow", scope="all", level="all")
    assert decide(bash(ws, "git push origin HEAD:main")).decision == "allow"
    got = decide(bash(ws, "git push origin HEAD:main HEAD:release/desktop"))
    assert got.decision == "ask" and got.rule.id == "d-push-release-sub"


class Hook:
    """A hook holding a request in the daemon, taking the answer when it comes."""

    def __init__(self, db, agent_id, req, suggestions=None):
        self.agent_id, self.request_id, self.answer = agent_id, f"r-{agent_id}-{uuid.uuid4().hex[:6]}", None
        recorded = json.dumps(req.to_dict()), json.dumps(suggestions) if suggestions else None
        self.digest = permissions.request_digest(*recorded)
        self.nonce = "n-" + self.request_id
        assert HOLDS.register(agent_id, self.request_id, self.digest, self.nonce, time.time() + 600)
        db.add_permission_request(agent_id, self.request_id, recorded[0], "asking", recorded[1], "hook",
                                  hold_until=time.time() + 600)
        self.done = threading.Event()
        threading.Thread(target=self._wait, daemon=True).start()

    def _wait(self):
        pause = threading.Event()
        while True:
            held, answer = HOLDS.take(self.request_id, self.nonce)
            if not held or answer is not None:
                self.answer = answer
                self.done.set()
                return
            pause.wait(0.01)


def worker(db, ws, agent_id, parent="boss"):
    a = Agent(agent_id, ws.id, "developer", "claude", parent, "assign", "waiting", f"%{agent_id}", None, time.time())
    db.add_agent(a)
    return a


def test_bare_push_offers_only_its_eligible_scope_and_lifetime():
    req = Request("claude", "bash", "Bash", "/worktrees/task", "/worktrees/task", "/repo", command="git push")
    pending = grants.PendingAsk("boss", "boss", "push", "digest", "/repo", req, grants.generalize(req),
                                0, permissions.Decision("ask", ""))
    [group] = grants.groups([pending])
    offered = svc.group_dto(group)
    assert [s.value for s in offered.scopes] == ["exact"]
    assert set(offered.modes) == {"once", "deny"}
    assert set(offered.scopes[0].modes) == {"once", "deny"}
    assert offered.general.value == "exact"
    # An unknown remote or branch is never printed as a "?" where a name belongs.
    assert "?" not in offered.title.removesuffix("?") + "".join(s.label for s in offered.scopes)
    assert offered.save_reason =="This push doesn't name its branch, so it can only be allowed once."
    for scope in pending.ask.scopes:
        for mode in ("session", "timed", "forever"):
            why = grants.eligible(pending, scope, mode, 5 if mode == "timed" else None)
            assert why and "outside this scope" not in why
    with pytest.raises(ServiceError, match="This push doesn't name its branch"):
        grants.decide_group(None, group.key, "general", "session", asks=[pending])

    # HEAD hides only the source here: the named destination is safe to remember.
    named = replace(req, command="git push origin HEAD:main")
    pending = replace(pending, request=named, ask=grants.generalize(named))
    [group] = grants.groups([pending])
    offered = svc.group_dto(group)
    assert offered.general.value == "general"
    assert "session" in offered.general.modes
    assert offered.save_reason is None
    assert grants.eligible(pending, pending.ask.general, "session", None) is None
    assert grants.eligible(pending, pending.ask.scope("exact"), "session", None) is not None


def test_pending_asks_group_by_general_form_and_one_decision_resolves_the_group(db, ws, monkeypatch):
    # All pushes use this checkout; repository discovery is outside the
    # grouping and hold-delivery behavior exercised below.
    monkeypatch.setattr("brindle.git.main_repo_root", lambda path: ws.repo_root)
    monkeypatch.setattr("brindle.git.default_branch", lambda root: "main")
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None, time.time()))
    worker(db, ws, "w1"), worker(db, ws, "w2"), worker(db, ws, "w3")
    hooks = [Hook(db, "w1", write(ws, "src/auth/login.ts")), Hook(db, "w2", write(ws, "src/auth/session.ts")),
             Hook(db, "w3", bash(ws, "git push origin fix:main")), Hook(db, "w1", bash(ws, "npm test -- auth")),
             Hook(db, "w2", mcp(ws, "mcp__github__create_issue")), Hook(db, "w3", mcp(ws, "mcp__github__create_issue")),
             Hook(db, "w1", bash(ws, "git push origin fix:main fix:staging")),
             Hook(db, "w2", bash(ws, "git push origin HEAD")),
             Hook(db, "w3", bash(ws, "git push origin fix:main fix:release/desktop"))]
    items = grants.groups(grants.pending_asks(db, ws.repo_root))
    # A command pushing to two destinations is its own item, generalized to both destinations.
    assert [(g.kind, g.rep.ask.general["pattern"], len(g.items)) for g in items] == [
        ("write", "src/**", 2), ("push", "* → main @ origin", 1), ("bash", "family: dev/tests", 1),
        ("mcp", "mcp__github__create_issue", 2), ("push", "* → main @ origin, * → staging @ origin", 1),
        ("push", "* → ? @ origin", 1), ("push", "* → main @ origin, * → release/desktop @ origin", 1)]
    assert items[4].rep.ask.exact == "fix → main @ origin, fix → staging @ origin"
    # A push into a release branch asks under its own rule, whichever rule matched first,
    # and offers nothing that would save an approval.
    release = items[6]
    assert release.policy.rule.id == "d-push-release-sub"
    assert svc.group_dto(release).modes == ["once", "deny", "always-deny"]
    with pytest.raises(Exception, match="approvable only once"):
        grants.decide_group(db, release.key, "general", "timed", 5)
    assert grants.decide_group(db, release.key, "general", "once")["grant"] is None
    assert hooks[8].done.wait(5) and hooks[8].answer == "allow_once"
    assert items[4].rep.ask.scope("exact")["pattern"] == items[4].rep.ask.exact
    assert items[1].policy.rule.id == "d-push-default" and items[0].policy.rule is None
    # An MCP tool's general form is the tool itself: "once" at that scope still resolves the whole item.
    out = grants.decide_group(db, items[3].key, "general", "once")
    assert len(out["resumed"]) == 2 and all(h.done.wait(5) and h.answer == "allow_once" for h in hooks[4:6])
    assert svc.decision_dto(out).grant is None

    writes = items[0]
    assert grants.decide_group(db, writes.key, "general", "timed", 5)["resumed"] == [
        {"agent_id": "w1", "request_id": hooks[0].request_id, "exact": "src/auth/login.ts"},
        {"agent_id": "w2", "request_id": hooks[1].request_id, "exact": "src/auth/session.ts"}]
    assert all(h.done.wait(5) and h.answer == "allow_once" for h in hooks[:2])
    [grant] = permissions.load_store().saved
    assert (grant.kind, grant.pattern, grant.life, grant.minutes, grant.repo) == ("write", "src/**", "time", 5, ws.repo_root)
    assert grant.request["path"].endswith("src/auth/login.ts") and grant.expires > time.time()
    # The next such ask never reaches the Inbox: the grant covers it.
    assert decide(write(ws, "src/auth/token.ts")).decision == "allow"
    assert {g.kind for g in grants.groups(grants.pending_asks(db, ws.repo_root))} == {"push", "bash"}

    # Forever is outside the push rule's 30-minute limit; "once" at the exact scope saves nothing.
    pushes = next(g for g in grants.groups(grants.pending_asks(db, ws.repo_root)) if g.kind == "push")
    with pytest.raises(ServiceError) as refused:
        grants.decide_group(db, pushes.key, "general", "forever")
    assert refused.value.code == "conflict"
    out = grants.decide_group(db, pushes.key, "general", "once")
    assert out["grant"] is None and len(out["resumed"]) == 1 and hooks[2].done.wait(5) and hooks[2].answer == "allow_once"
    assert not hooks[6].done.is_set()                                   # the two-destination push waits on its own
    both = next(g for g in grants.groups(grants.pending_asks(db, ws.repo_root)) if g.rep.agent_id == "w1" and g.kind == "push")
    with pytest.raises(Exception, match="outside its approval scope"):  # the remote is past the push rule's limit
        grants.decide_group(db, both.key, "remote", "timed", 5)
    # Its general form covers both destinations, each push checked against them.
    out = grants.decide_group(db, both.key, "general", "timed", 5)
    assert out["grant"]["pattern"] == "* → main @ origin, * → staging @ origin" and len(out["resumed"]) == 1
    assert hooks[6].done.wait(5) and hooks[6].answer == "allow_once"
    assert decide(bash(ws, "git push origin fix:main fix:staging")).decision == "allow"
    assert decide(bash(ws, "git push origin fix:main fix:dev")).decision == "ask"
    # A push whose branch only git knows is approved once by its own identity; nothing saved covers it.
    head = next(g for g in grants.groups(grants.pending_asks(db, ws.repo_root)) if g.rep.agent_id == "w2" and g.kind == "push")
    assert [s.value for s in svc.group_dto(head).scopes] == ["exact"]
    with pytest.raises(ServiceError) as refused:
        grants.decide_group(db, head.key, "exact", "session")
    assert refused.value.code == "conflict"
    out = grants.decide_group(db, head.key, "exact", "once")
    assert out["grant"] is None and len(out["resumed"]) == 1 and hooks[7].done.wait(5) and hooks[7].answer == "allow_once"
    assert decide(bash(ws, "git push origin HEAD")).decision == "ask"
    # Always deny stops the group and saves the deny.
    tests = next(g for g in grants.groups(grants.pending_asks(db, ws.repo_root)) if g.kind == "bash")
    out = grants.decide_group(db, tests.key, "general", "always-deny")
    assert len(out["stopped"]) == 1 and hooks[3].done.wait(5) and hooks[3].answer == "deny"
    assert decide(bash(ws, "npm test -- api")).decision == "deny"
    assert grants.pending_asks(db) == []


@pytest.mark.parametrize("approved, siblings", [
    pytest.param("git log --oneline -5", [("git diff HEAD~1 | head -50", "allow"), ("git log -1 && git reset --hard", "deny")],
                 marks=pytest.mark.variant("family approval must still reject the disallowed sibling")),
    ("ls -la src | head", [("cd src && grep -rn foo . | wc -l", "allow"), ("ls && cd $DIR && cat secret.txt", "deny")]),
    ("uv run pytest tests/test_a.py", [("uv run pytest tests/test_b.py", "allow"), ("uv run rm -rf build", "ask"),
                                       ("cd / && uv run pytest", "ask"), ("uv run pytest --basetemp=src", "ask"),
                                       ("uv run pytest -k @args.txt", "ask")]),
    pytest.param("npm config get registry | head", [("npm ls react | head -3", "allow"),
                                        ("npm config set registry https://example.invalid", "ask")],
                 marks=pytest.mark.variant("family approval must still reject the disallowed sibling")),
    pytest.param("grep -rn foo src | head", [("grep -rn foo src > found.txt", "ask")],
                 marks=pytest.mark.variant("family approval must still reject the disallowed sibling")),
])
def test_approval_covers_its_family(db, ws, approved, siblings):
    """Approving one ask at its proposed scope lets every command of the same
    family through, however it is piped or chained; never one with any other part."""
    permissions.apply_preset("secure")
    permissions.forget("d-git-ro")                                   # a policy that asks for every command
    (Path(ws.path) / "src").mkdir()
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None, time.time()))
    worker(db, ws, "w1")
    hook = Hook(db, "w1", bash(ws, approved))
    [item] = grants.groups(grants.pending_asks(db, ws.repo_root))
    grants.decide_group(db, item.key, "general", "timed", 15)
    assert hook.done.wait(5) and hook.answer == "allow_once"
    for sibling, decision in siblings:
        assert decide(bash(ws, sibling)).decision == decision, sibling


def test_cd_chain_keeps_its_family(ws):
    """What runs after a cd it surely followed (``cd x && ...``) runs where
    the cd led; after one that may have failed, where is unknown."""
    (Path(ws.path) / "app").mkdir()
    for command, found in [
        ("cd app && npm test", ["dev/tests"]),
        ("cd app && mkdir dist && git add dist", ["files/write-worktree", "git/local"]),
        ("git status && cd {ws}/app && git log -3", ["git/readonly"]),
        ("cd $DIR && npm test", None),                                      # where only the run knows
        ("cd / && npm test", None),                                         # another project's
        ("cd app ; npm test", None),                                        # the cd may have failed
        ("cd app && npm test || npm test", None),                           # runs where the cd failed
        ("ls | cd app && npm test", None),                                  # the cd ran in the pipeline's subshell
        ("! cd app && npm test", None),                                     # runs only where the cd failed
        ("cd / && ls && {{ cd {ws} && ls; }} | npm test", None),           # the group's cd ran in its own subshell
    ]:
        # Forward slashes: a shell reads a backslash in a Windows path as an escape.
        assert grants.families(bash(ws, command.format(ws=Path(ws.path).as_posix()))) == found, command


@pytest.mark.parametrize("approved, siblings", [
    ("git add -A", [("git commit -m wip && git switch -c topic && git stash pop && git rebase main", "allow"),
                    ("git tag -d v1 && git stash drop && git merge -s ours topic", "allow"),
                    ("git branch -D old && git merge -s ours topic", "deny"),         # branch -D: d-git-force
                    ("git commit -m wip && git push origin HEAD:main", "ask"),        # never a push
                    ("git push -f origin feature", "deny"),
                    ("git reset --hard", "deny"),                                     # d-git-force
                    ("git clean -fdx", "deny"),
                    ("git checkout -- .", "ask"),                                     # the whole checkout
                    ("git -c core.hooksPath=/x commit -m wip", "ask"),
                    ("git rebase --exec make main", "ask"),                           # runs a command
                    # bypass attempts: an option spelled another way
                    ("git rebase -x'touch {out}/x' main", "ask"), ("git rebase --exe=make main", "ask"),
                    ("git merge -s evil topic", "ask"), ("git merge -S -sevil topic", "ask")]),
    ("npm install", [("uv add httpx && cd {lib} && npm add -D left-pad", "allow"),   # in another attached repo
                     ("npm install -g left-pad", "ask"),                             # outside the project
                     ("npm install --cache={out} foo", "ask"),
                     (".venv/bin/pip install --log={out}/log httpx", "ask"),         # an option's value writes outside
                     ("sudo npm install", "ask"),
                     ("npm install $(cat pkgs)", "ask"),                             # brindle can't read it
                     ("cd {out} && npm install", "ask")]),
    ("mkdir -p build", [("sed -i '' s/a/b/ app.py && rm -rf build/x > out.log && cp app.py build/", "allow"),
                        ("rm -rf {lib}/dist && echo x > {other}/notes.txt", "allow"),   # another repo, its worktree
                        ("cp notes.txt build/", "ask"),                              # build/notes.txt links out
                        ("cp --target-directory=build notes.txt", "ask"), ("cp -RT src build", "ask"), ("cp -R src/ build", "ask"),
                        ("cp -R src copied && echo changed > copied/link/file", "ask"),   # src/link leads out
                        ("sed -i'{out}/*' s/a/b/ app.py", "ask"),                    # its backup, outside
                        ("rm -rf {ws}", "ask"),                                      # a repo root
                        ("rm -rf {lib}", "ask"),
                        ("rm -rf {out}/x", "ask"),                                   # outside every repo
                        ("mv app.py {out}/", "ask"),
                        ("echo x > {out}/notes.txt", "ask"),
                        ("echo x > .git/hooks/pre-commit", "ask")]),
    pytest.param("uv run pytest tests/test_a.py", [("cd {lib} && uv run pytest", "allow")],
                 marks=pytest.mark.variant("test approval reaches a repo attached to this session")),
])
def test_approval_widens_to_change_families(db, ws, tmp_path, approved, siblings):
    """An approved local git change, install or file change covers every
    other of its family in any repo of the asking agent's session or its worktrees;
    never a push, a reset or clean of a checkout, a delete of a repo, a write
    outside the repos, sudo, or what brindle can't read."""
    permissions.apply_preset("secure")
    permissions.forget("d-git-ro")
    (Path(ws.path) / "build").mkdir()
    lib, other, out = tmp_path / "lib", tmp_path / "other-wt", tmp_path / "elsewhere"
    for d in (lib, other, out):
        d.mkdir()
    (Path(ws.path) / "build" / "notes.txt").symlink_to(out / "notes.txt")
    (Path(ws.path) / "src").mkdir()
    (Path(ws.path) / "src" / "link").symlink_to(out)
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None, time.time()))
    db.add_session_repo("boss", "lib", str(lib))
    other_ws = replace(ws, id="other", path=str(other), repo_root=str(lib), tmux_session="o")
    db.add_workspace(other_ws)
    worker(db, ws, "w1"), worker(db, other_ws, "w2")
    hook = Hook(db, "w1", replace(bash(ws, approved), agent="w1"))
    [item] = grants.groups(grants.pending_asks(db, ws.repo_root))
    grants.decide_group(db, item.key, "general", "timed", 15)
    assert hook.done.wait(5) and hook.answer == "allow_once"
    for sibling, decision in siblings:
        # Forward slashes: a shell reads a backslash in a Windows path as an escape.
        sibling = sibling.format(ws=Path(ws.path).as_posix(), lib=lib.as_posix(), other=other.as_posix(),
                                 out=out.as_posix())
        assert decide(replace(bash(ws, sibling), agent="w1")).decision == decision, sibling


_REPO_CASES = [
    ("w1", "write", "{lib}/x.py", ("files", "write-worktree"), "allow"),    # a second repo attached to the session
    ("w1", "bash", "sed -i '' s/a/b/ {lib}/x.py", ("files", "write-worktree"), "allow"),
    ("w1", "write", "{lib}/protected/x.py", ("files", "write-worktree"), "deny"),   # a relative deny reaches it
    ("w1", "bash", "git -C {lib} status", ("git", "readonly"), "allow"),
    ("w1", "write", "{alien}/x.py", ("files", "write-outside"), "ask"),    # attached only to another session
    ("w1", "bash", "sed -i '' s/a/b/ {alien}/x.py", ("files", "write-outside"), "ask"),
    ("w1", "bash", "git -C {alien} status", ("git", "other"), "ask"),
    ("", "write", "{lib}/x.py", ("files", "write-outside"), "ask"),         # no session known: its own checkout only
]


# Claude Code 2.1.337's own layouts (its darwin and win32 builds): behind its
# tengu_rosy_mitten flag, <base>/s/<12 digits from the session id's sha256>/scratchpad;
# and a start folder whose dashed name runs past 200 characters is cut there and
# given a hash suffix (on Windows its CLI hashes the cut name).
LONG_START = "/home/someone/" + "deep/" * 50 + "checkout"
LONG_NAME = LONG_START.replace("/", "-")[:200] + "-1lpf2c"


@pytest.mark.parametrize("start, folders", [
    pytest.param(None, [("s", "863903759046")], id="short",
                 marks=pytest.mark.variant("only row whose granted scratchpad is in the short layout")),
    pytest.param(LONG_START, [(LONG_NAME, "sess")] + [("ff7943cfa8091957", "sess")] * (sys.platform == "win32"),
                 id="long-start",
                 marks=pytest.mark.variant("only row whose start folder's dashed name is cut at 200 characters and hashed")),
])
def test_scratchpads_in_each_claude_code_layout(db, ws, tmp_path, monkeypatch, start, folders):
    """The asking session's scratchpad is granted in each layout Claude Code
    uses; another session's short-layout scratchpad is not. A long start
    folder's scratchpad lies past Windows' 260-character limit, where Claude
    Code (Node) still makes it."""
    from brindle import claude_scratch, paths

    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "tmp"))
    base = tmp_path / "tmp" / claude_scratch.folder_name()
    worker(db, ws, "w1")
    db.update_agent("w1", session_ref="6f1e2d3c-4b5a-4987-8a6b-5c4d3e2f1a0b")
    pads = [base / project / session / "scratchpad" for project, session in folders]
    for pad in [*pads, base / "s" / "439138468556" / "scratchpad"]:    # another session's
        Path(paths.extended(pad)).mkdir(parents=True)
    req = replace(bash(ws, "true"), cwd=start or ws.path, worktree=start or ws.path, agent="w1")
    assert sorted(grants.scratchpads(req)) == sorted(map(str, pads))


def test_session_repos_count_as_checkout(db, ws, tmp_path):
    """Every repo attached to the asking agent's session is in the checkout
    for the worktree matcher, relative path rules, git -C, the write classes
    and the change families; another session's repo is not."""
    from brindle import permission_groups

    permissions.apply_preset("permissive")
    permissions.add_rule("write", "protected/**", "deny", "glob")
    for name in ("lib", "alien"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "x.py").write_text("a\n")
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None, time.time()))
    db.add_agent(Agent("boss2", ws.id, "supervisor", "claude", None, "interactive", "processing", "%c", None,
                       time.time()))
    db.add_session_repo("boss", "lib", str(tmp_path / "lib"))
    db.add_session_repo("boss2", "alien", str(tmp_path / "alien"))
    worker(db, ws, "w1")
    for agent, kind, target, group, decision in _REPO_CASES:
        repos = {name: tmp_path / name for name in ("lib", "alien")}
        # In a command, forward slashes: a shell reads a backslash in a Windows path as an escape.
        target = target.format(**{k: v.as_posix() if kind == "bash" else v for k, v in repos.items()})
        req = replace(write(ws, "x.py"), path=target) if kind == "write" else bash(ws, target)
        req = replace(req, agent=agent)
        assert permission_groups.classify(req, permissions.all_rules(ws.repo_root)) == [group], target
        if kind == "bash":
            assert grants.families(req) == (["/".join(group)] if decision == "allow" else None), target
        assert decide(req).decision == decision, target


def test_allow_all_grants_within_each_policy_and_unblock_narrows_the_deny_that_blocks(db, ws):
    set_local(ws.repo_root, "permission_policy", "on")     # a deny only blocks where the rules are in force
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None, time.time()))
    worker(db, ws, "w1"), worker(db, ws, "w2")
    hooks = [Hook(db, "w1", bash(ws, "git push origin fix:main")), Hook(db, "w2", bash(ws, "terraform apply prod")),
             Hook(db, "w2", bash(ws, "terraform apply dev")), Hook(db, "w1", bash(ws, "git push origin fix:main fix:staging"))]
    db.conn.execute("UPDATE permission_requests SET created_at=1")     # one tick of Windows' 15.6 ms clock
    permissions.add_rule("bash", "terraform apply prod", "deny")      # added while it waited: now blocked
    planned = grants.plan_to_json(grants.plan_allow_all(grants.pending_asks(db, ws.repo_root)))
    assert [(g["kind"], g["scope"]["pattern"], g["mode"], g["minutes"]) for g in planned["grants"]] == [
        ("push", "* → main @ origin", "timed", 30), ("bash", "terraform apply *", "session", None),
        ("push", "* → main @ origin, * → staging @ origin", "timed", 30)]
    assert planned["resumes"] == 3 and planned["skipped"][0]["why"] == "blocked by a deny rule"
    assert svc.plan_dto(planned).skipped[0].agent_id == "w2"           # the API's shape, blocked requests included
    lasting = grants.plan_to_json(grants.plan_allow_all(grants.pending_asks(db, ws.repo_root), forever=True))
    assert [g["kind"] for g in lasting["grants"]] == ["bash"]           # the push rule permits no lasting grant

    out = grants.unblock_denied(db, ws.repo_root)
    assert out["excepted"] == 1 and out["added"] == 0 and out["locked"] == [] and svc.plan_dto(out).excepted == 1
    assert [r["exact"] for r in out["resumed"]] == ["terraform apply prod"]
    assert hooks[1].done.wait(5) and hooks[1].answer == "allow_once"
    rule = next(r for r in permissions.load_store().rules if r.match == "terraform apply prod" and r.decision == "deny")
    assert [x.match for x in rule.exclusions] == ["terraform apply prod"]
    # The exception, then the saved allow (for this session: that is all an unlimited policy grants here).
    assert decide(bash(ws, "terraform apply prod"), session="boss").decision == "allow"
    assert decide(bash(ws, "terraform apply prod")).decision == "ask"

    out = grants.allow_all(db, ws.repo_root)
    assert sorted(r["exact"] for r in out["resumed"]) == [
        "fix → main @ origin", "fix → main @ origin, fix → staging @ origin", "terraform apply dev"]
    assert all(h.done.wait(5) and h.answer == "allow_once" for h in hooks)
    lives = {(s.kind, s.life, s.minutes) for s in permissions.load_store().saved}
    assert lives == {("bash", "session", None), ("push", "time", 30.0)}


# Saved approvals allowed, at the branch's reach only.
ORG_GRANTS = dict(allow=True, kinds=("bash",), overridable=(), max_minutes=60, max_uses=100, allow_persistent=True,
                  lifetimes=("session", "time", "forever"), scopes=("branch",))
INSTALLS = {"group": "dev/install", "decision": "deny", "reason": "installs go through platform review"}
COMMITS = {"group": "git/local", "decision": "ask", "reason": "commits are audited"}
DEPLOYS = {"group": "deploy/trigger", "decision": "deny", "reason": "releases ship from CI"}
PACKAGES = {"group": "packages/install", "decision": "deny"}


BYPASS = pytest.mark.variant("spelled so the families don't read it: a bypass attempt")


@pytest.mark.parametrize("control, command, decision, cap", [
    pytest.param(INSTALLS, "npm install left-pad", "deny", None,
                 marks=pytest.mark.variant("org control must constrain this saved approval")),
    pytest.param(INSTALLS, "FOO=bar npm install left-pad", "deny", None, marks=BYPASS),
    (COMMITS, "git add -A", "ask", 60),
    pytest.param(COMMITS, "FOO=bar git add -A", "ask", 60, marks=BYPASS),
    # The member's own push rule asks for at most 10 minutes at the branch: the offer is held to both.
    ({"rule": "bash git-push any git push", "decision": "ask", "reason": "pushes are reviewed"},
     "git push origin fix:main", "ask", 10),
    pytest.param({"rule": "bash glob *prod*", "decision": "deny", "reason": "nothing runs against prod"}, "npm test -- prod",
     "deny", None,
                 marks=pytest.mark.variant("org control must constrain this saved approval")),
    ({"rule": "bash prefix npm install", "decision": "deny"}, "FOO=1 npm --prefix web install x", "deny", None),
    pytest.param(DEPLOYS, "gh workflow run release.yml", "deny", None,
                 marks=pytest.mark.variant("org control must constrain this saved approval")),
    pytest.param(DEPLOYS, "gh --repo o/r workflow run release.yml", "deny", None, marks=BYPASS),
    pytest.param(DEPLOYS, "vercel --prod", "deny", None, marks=BYPASS),
    pytest.param(PACKAGES, "npm --prefix web install left-pad", "deny", None, marks=BYPASS),
    # However many wrappers or options lead to it: no limit on the reading drops it.
    pytest.param(PACKAGES, "npm " + "--registry https://registry.npmjs.org " * 33 + "install left-pad", "deny", None,
                 marks=BYPASS),
    ({"group": "network/fetch", "decision": "ask"}, "curl -s https://example.com", "ask", 60),
    pytest.param(PACKAGES, "pip install requests", "deny", None,
                 marks=pytest.mark.variant("org control must constrain this saved approval")),
    pytest.param(PACKAGES, "python -I -m pip install requests", "deny", None, marks=BYPASS),
    pytest.param(PACKAGES, "npm --location global install left-pad", "deny", None, marks=BYPASS),
    pytest.param(PACKAGES, "sudo --user root npm install left-pad", "deny", None, marks=BYPASS),
    pytest.param(PACKAGES, "uv pip install httpx", "deny", None, marks=BYPASS),
    pytest.param(PACKAGES, "env env env env env npm install left-pad", "deny", None, marks=BYPASS),
    ({"group": "shell/unchecked", "decision": "deny"}, 'eval "$X"', "deny", None),
    pytest.param(None, "npm install left-pad", "allow", None,
                 marks=pytest.mark.variant("org control must constrain this saved approval")),
])
def test_org_blocks_family(db, ws, monkeypatch, control, command, decision, cap):
    """An org control wins over the member's saved grant of the command's
    family; an org Ask is labelled as the org's, asks however the member
    saved it, and offers in the Inbox only a saved approval every rule in
    force accepts; with no org policy the grant applies. However often a
    Block stops agents, the person sees it as one Inbox notice."""
    from brindle import permission_asks
    from types import SimpleNamespace

    from brindle.pro.team_policy import GrantPolicy, OrgControl, OrgPolicy

    if control is not None:
        policy = OrgPolicy("org_acme", 1, permission_grants=GrantPolicy(
            **ORG_GRANTS, controls=(OrgControl(**control),), org_name="Acme"))
        monkeypatch.setattr(grants, "_plugin", lambda repo: SimpleNamespace(policy=lambda: policy))
    req = bash(ws, command)
    permissions.add_rule("bash", "* → main", "ask", "push", limits={"max_scope": "branch", "life": "time", "minutes": 10})
    # The member's lasting grant: of the command's family, else of the command itself.
    found = grants.families(req)
    permissions.save_action("bash", grants.family_pattern(found) if found else command, "allow",
                            scope="general" if found else "exact", life="forever")
    got = decide(req)
    assert got.decision == decision
    if control is None:
        assert got.saved is not None                      # the member's own grant applies
        return
    named = ("org-group", control["group"]) if "group" in control else tuple(control["rule"].split(None, 2)[1:])
    assert (got.rule.source, got.rule.match_type, got.rule.match) == ("org", *named)
    view = grants.org_control_view(grants.org_limits(ws.repo_root), got.rule)
    assert (view["name"], view["reason"]) == ("Acme", control.get("reason", ""))
    if decision == "ask":
        # In the Inbox: the org's, offering only a timed approval within every limit, never past the branch.
        db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing", "%b", None,
                           time.time()))
        worker(db, ws, "w1")
        hook = Hook(db, "w1", req)
        [item] = svc.asks(db, ws.repo_root)
        assert (item.org.name, item.org.reason, item.org.decision) == ("Acme", control.get("reason", ""), "ask")
        assert (item.modes, item.limits.minutes) == (["once", "deny", "always-deny", "timed"], cap)
        assert {(s.value, s.level) for s in item.scopes} <= {("exact", None), ("command", None), ("general", None),
                                                             ("exact", "branch")}
        # What it offers by default is what a decision accepts.
        out = grants.decide_group(db, item.key, item.general.value, "timed", item.limits.minutes)
        assert hook.done.wait(5) and hook.answer == "allow_once" and out["grant"] is not None
    for _ in range(2):
        permission_asks.record_decision(db, "w1", ws.repo_root, "bash", command, got.decision, got.reason)
    # However often a Block stops agents: one notice, the denial's first line.
    notices = [(i.kind, i.reason) for i in inbox._org_blocks(db, ws.repo_root)]
    assert notices == ([("org_blocked", got.reason.split("\n")[0])] if decision == "deny" else [])
