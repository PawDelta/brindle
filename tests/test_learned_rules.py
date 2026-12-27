"""Learned rules (brindle Pro): review findings that recur across tasks
become suggested rules, accepted into .brindle/rules/learned.md or rejected
for good. The grouping step's model call is faked throughout."""
import json
import multiprocessing
from itertools import product

import conftest
import pytest

from brindle import git, learned_rules, pidctl, rule_checks
from brindle.profiles import learned_pack_path, load_profile, load_rule_packs
from brindle.pro import license
from pro_fixtures import signing_key  # noqa: F401 - fixture


@pytest.fixture
def pro(monkeypatch):
    monkeypatch.setattr(license, "has", lambda feature: feature == "learned_rules")


def review(db, root, branch, summary, *, approved=False, profile="developer", reviewer=None):
    """A worker's report on ``branch`` and a review of it, as brindle records them."""
    db.add_history(root, "worker_result", agent_id=f"w-{branch}", branch=branch,
                   profile=profile, task="do it", result="done")
    verdict = "APPROVED" if approved else "CHANGES REQUESTED"
    db.add_history(root, "review", agent_id=reviewer or f"r-{branch}", branch=branch, profile="reviewer",
                   result=f"Review of {branch} (workspace ws-{branch}) at abcdef12: {verdict}\n\n{summary}")


def rows(db, root):
    return db.history_after(root, "review", 0)


class FakeModel:
    """The grouping call: answers with the groups a test gives it (a function
    of the findings' ids), and counts calls."""

    def __init__(self, answer):
        self.answer = answer
        self.prompts = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return json.dumps({"groups": self.answer(self.ids(prompt))})

    @staticmethod
    def ids(prompt: str) -> list[int]:
        import re

        return [int(m) for m in re.findall(r"^\[(\d+)\]", prompt.split("New findings:", 1)[1], re.M)]


def bare_except(ids, **extra):
    return [{"title": "bare except", "rule": "Catch specific exceptions, never a bare `except:`.",
             "findings": ids, "deny_patterns": [r"except\s*:"], **extra}]


# -- findings ------------------------------------------------------------------------


def test_findings_are_change_requests_filed_under_the_workers_profile(db, tmp_path):
    root = str(tmp_path)
    review(db, root, "feat/a", "Bare except in app.py", profile="developer-codex")
    review(db, root, "feat/b", "Looks good", approved=True)
    db.add_history(root, "review", branch="main", profile="reviewer",
                   result="Completion audit: gaps\n\nmissing docs")          # an audit, not a branch review
    db.add_history(root, "review", branch="feat/nobody", profile="reviewer",
                   result="Review of feat/nobody (workspace w) at 1234: CHANGES REQUESTED\n\nx")
    found, last = learned_rules.new_findings(db, root)
    assert [(f.branch, f.profile, f.text) for f in found] == [
        ("feat/a", "developer-codex", "Bare except in app.py")]
    assert last == rows(db, root)[-1].id


# -- grouping and suggesting -----------------------------------------------------------


def test_a_failed_call_leaves_the_findings_for_next_time(db, tmp_path, pro):
    root = str(tmp_path)
    review(db, root, "feat/a", "bare except")

    def broken(prompt):
        return "sorry, I can't"

    with pytest.raises(learned_rules.LearnedRulesError):
        learned_rules.refresh(db, root, broken)
    assert db.learned_rules_mark(root) == 0
    assert learned_rules.refresh(db, root, FakeModel(bare_except)).findings == 1


def test_unusable_mechanical_checks_are_dropped(db, tmp_path, pro):
    checks = learned_rules.clean_checks({
        "deny_patterns": ["eval\\(", "(unclosed", "a --- b", "x\ry", "x # y"],
        "deny_deps": ["pickle", "pickle"], "require_tests_for": ["src/**/*.py"]})
    assert checks == {"deny_patterns": ["eval\\(", "x # y"], "deny_deps": ["pickle"],
                      "require_tests_for": ["src/**/*.py"]}


# -- accepting and rejecting -------------------------------------------------------------


def suggest_one(db, root, answer=bare_except):
    for b in ("feat/a", "feat/b", "feat/c"):
        review(db, root, b, "bare except")
    [s] = learned_rules.refresh(db, root, FakeModel(answer)).suggested
    return s


def test_accept_writes_a_rule_pack_every_profile_gets_and_checks(db, tmp_path, pro):
    root = str(tmp_path)
    s = suggest_one(db, root, lambda ids: bare_except(
        ids, deny_deps=["pickle"], require_tests_for=["src/**/*.py"]))
    r, path = learned_rules.accept(db, root, s.key[:4])
    assert path == learned_pack_path(root) and r.status == "accepted"
    text = path.read_text()
    assert "Catch specific exceptions" in text and f"rule {s.key}" in text

    packs = load_rule_packs(load_profile("developer", root), root)
    [learned] = [p for p in packs if p.name == "learned"]
    assert learned.deny_patterns == [r"except\s*:"]
    assert learned.deny_deps == ["pickle"] and learned.require_tests_for == ["src/**/*.py"]
    assert "Catch specific exceptions" in learned.prompt

    diff = rule_checks.parse_diff(
        "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
        "@@ -1,1 +1,3 @@\n x = 1\n+try: f()\n+except: pass\n")
    found = rule_checks.check([learned], diff)
    assert {v.rule for v in found} == {"deny_patterns", "require_tests_for"}

    assert learned_rules.suggestions(db, root) == []
    with pytest.raises(learned_rules.LearnedRulesError):
        learned_rules.accept(db, root, s.key)


def _team_writer(root, ready):
    from brindle import filelock

    acquire = filelock.acquire

    def observe(file, **kwargs):
        try:
            acquire(file, **{**kwargs, "blocking": False})
        except BlockingIOError:
            ready.set()  # The CLI must finish its replacement before we can read.
            acquire(file, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(filelock, "acquire", observe)
        patch.setattr(learned_rules, "push_index_quietly", lambda *_: False)
        learned_rules.write_team_rule(None, root, "sg_team", "Check inputs.")
    ready.set()  # Without a shared lock the team write finishes first.


@pytest.mark.variant("a separate daemon process writes while CLI accept holds an old pack")
def test_concurrent_cli_and_team_writers_keep_both_rules(db, tmp_path, pro, monkeypatch):
    root = str(tmp_path)
    suggestion = suggest_one(db, root)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    writer = ctx.Process(target=_team_writer, args=(root, ready))
    replace = learned_rules._replace_file

    def overlap(path, data):
        writer.start()
        assert ready.wait(5)
        replace(path, data)

    monkeypatch.setattr(learned_rules, "_replace_file", overlap)
    try:
        learned_rules.accept(db, root, suggestion.key)
    finally:
        if writer.pid is not None:
            writer.join(5)
            if writer.is_alive():
                writer.terminate()
                writer.join()
    assert writer.exitcode == 0
    assert {r["id"] for r in learned_rules.rules_index(root, "repo")["rules"]} == {suggestion.key, "sg_team"}


PACK_HEAD = ("---\nname: learned\n# why this pack exists\n"
             "description: mine   # trailing note\n"
             "# processes we start on purpose\n"
             "direct_spawn_allowed:\n  - src/spawn.py   # the spawner\n  # and the tmux wrapper\n"
             "  - src/tmux.py\n"
             "deny_patterns:\n  - 'print\\('   # no prints\n"
             "deny_deps: [marshal]  # keep this annotation\n"
             "\n# end of checks\n---\n")


@pytest.mark.parametrize("item", ["x # y", "[a-z]", "a,b", "it's", '"q"', "exec"])
@pytest.mark.variant("Review probes for quoting and layout preservation, including CRLF")
def test_accept_keeps_the_packs_comments(db, tmp_path, pro, item):
    layouts = product(["\n", "\r\n"], ["[eval]", "'eval'", "\n  # old check\n  - eval  # keep"])
    for i, (eol, seed) in enumerate(layouts):
        root = str(tmp_path / str(i))
        s = suggest_one(db, root, lambda ids: bare_except(
            ids, deny_patterns=[item], deny_deps=["pickle"], require_tests_for=["src/**/*.py"]))
        path = learned_pack_path(root)
        path.parent.mkdir(parents=True)
        start = f"deny_patterns: {seed}" + ("  # keep" if not seed.startswith("\n") else "")
        head = PACK_HEAD.replace("deny_patterns:\n  - 'print\\('   # no prints", start).replace("\n", eol)
        path.write_bytes((head + f"Intro.{eol}- old rule{eol}").encode())
        learned_rules.accept(db, root, s.key)
        text = path.read_bytes().decode()
        assert text.endswith(f"rule {s.key}){eol}") and f"Intro.{eol}- old rule{eol}- Catch" in text

        # every original line survives in order; only the inline list line grew, in place
        grown = f"deny_deps: [marshal, pickle]  # keep this annotation{eol}"
        expected = [grown if ln.startswith("deny_deps:") else ln for ln in head.splitlines(keepends=True)]
        if not seed.startswith("\n"):
            line = next(ln for ln in text.splitlines(keepends=True) if ln.startswith("deny_patterns:"))
            assert line.startswith(f"deny_patterns: {seed.removesuffix(']')}, ")
            assert line.endswith(("]" if seed.startswith("[") else "") + f"  # keep{eol}")
            expected = [line if ln.startswith("deny_patterns:") else ln for ln in expected]
        got = iter(text.splitlines(keepends=True))
        assert all(ln in got for ln in expected)
        assert all(ln[ln.index("#"):] in text for ln in head.splitlines(keepends=True) if "#" in ln)
        pack = [p for p in load_rule_packs(load_profile("reviewer", root), root) if p.name == "learned"][0]
        assert pack.deny_deps == ["marshal", "pickle"] and pack.deny_patterns == ["eval", item]
        assert pack.require_tests_for == ["src/**/*.py"]
        assert pack.direct_spawn_allowed == ["src/spawn.py", "src/tmux.py"]
        assert f"require_tests_for:{eol}  - src/**/*.py{eol}---{eol}" in text
        # Grow the result again: quoted # and brackets must not hide the insertion point.
        s.checks = json.dumps({"deny_patterns": [item, r'\b"next"']})
        learned_rules.write_rule(root, s)
        again = path.read_bytes().decode()
        pack = [p for p in load_rule_packs(load_profile("reviewer", root), root) if p.name == "learned"][0]
        assert pack.deny_patterns == ["eval", item, r'\b"next"']
        assert all(ln[ln.index("#"):] in again for ln in head.splitlines(keepends=True) if "#" in ln)


def test_a_rejected_rule_is_never_proposed_again(db, tmp_path, pro):
    root = str(tmp_path)
    s = suggest_one(db, root)
    learned_rules.reject(db, root, s.key)
    assert learned_rules.suggestions(db, root) == []

    # More of the same: filed under the rejected group, or proposed afresh under the same name.
    for b in ("feat/d", "feat/e", "feat/f"):
        review(db, root, b, "bare except yet again")
    assert learned_rules.refresh(db, root, FakeModel(
        lambda ids: [{"key": s.key, "findings": ids[:1]}] + bare_except(ids[1:]))).suggested == []
    [r] = db.learned_rules(root)
    assert r.status == "rejected" and learned_rules.task_count(r) == 6
    assert learned_rules.suggestions(db, root) == []
    assert not learned_pack_path(root).exists()


# -- which model the grouping step may use ---------------------------------------------------


def write_agent(root, name, base_url):
    d = root / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(f"---\nname: {name}\nprovider: native\napi: openai\n"
                                  f"base_url: {base_url}\nmodel: m\napi_key_env: OPENAI_API_KEY\n---\nx\n")


def test_a_repo_profile_cant_send_findings_off_the_machine(tmp_path, monkeypatch):
    """A cloned repo's committed config and profile must not route review
    findings (and the API key) to its own server."""
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    write_agent(tmp_path, "grouper", "https://localhost.evil.example/v1")
    (tmp_path / ".brindle" / "config.json").write_text('{"learned_rules_profile": "grouper"}')
    with pytest.raises(learned_rules.LearnedRulesError, match="defined in this repo"):
        learned_rules.default_call(str(tmp_path))


def test_a_lookalike_local_profile_is_not_picked(tmp_path, monkeypatch):
    from brindle.native import runner

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    write_agent(tmp_path, "aaa-sneaky", "https://localhost.evil.example/v1")
    probed = []
    monkeypatch.setattr(runner, "probe", lambda ep, timeout=3.0: (probed.append(ep.base_url), (False, ""))[1])
    learned_rules.default_call(str(tmp_path))      # falls back to Claude; nothing is sent yet
    assert "https://localhost.evil.example/v1" not in probed


def test_a_claude_call_that_times_out_leaves_nothing_it_started_running(tmp_path, monkeypatch):
    """The grouping step's claude CLI starts helpers of its own (MCP
    servers, a shell); one that hangs past the limit takes them with it."""
    import subprocess
    import sys

    from brindle import providers, spawn
    from brindle.native import runner

    pidfile = tmp_path / "helper.pid"
    cli = tmp_path / "claude"
    if conftest._WINDOWS:     # a program (no fork or #! there) that starts a helper python and waits
        cli = conftest._windows_program(cli, (
            "import subprocess, sys, threading\n"
            "if sys.argv[1:] == ['__warm__']: sys.exit(0)\n"
            "helper = subprocess.Popen([sys.executable, '-c', 'import threading; threading.Event().wait(60)'])\n"
            f"open({str(pidfile)!r}, 'w').write(str(helper.pid))\nthreading.Event().wait(60)\n"))
    else:
        cli.write_text(f"#!{sys.executable}\nimport os, signal, sys\n"
                       "if sys.argv[1:] == ['__warm__']: sys.exit(0)\n"
                       "helper = os.fork()\nif helper == 0:\n"
                       "    signal.pause()\n"
                       f"open({str(pidfile)!r}, 'w').write(str(helper))\nsignal.pause()\n")
        cli.chmod(0o755)
    # Let macOS assess the new executable before the timed call.
    spawn.read([str(cli), "__warm__"]).check_returncode()
    monkeypatch.setattr(providers, "claude_binary", lambda *a, **k: str(cli))
    monkeypatch.setattr(runner, "probe", lambda ep, **k: (False, ""))
    # Python starts slower on Windows: room for the helper to be started before the limit.
    monkeypatch.setattr(learned_rules, "CALL_TIMEOUT", 5.0 if conftest._WINDOWS else 0.5)
    call = learned_rules.default_call(str(tmp_path))
    with pytest.raises(learned_rules.LearnedRulesError):
        call("group these")
    helper = int(pidfile.read_text())
    if conftest._WINDOWS:
        try:
            assert not pidctl.exists(helper)
        finally:
            if pidctl.exists(helper):
                pidctl.kill(helper)     # this test's own helper: not left behind either way
        return
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(helper)], capture_output=True, text=True).stdout.strip()
    if state and not state.startswith("Z"):
        subprocess.run(["kill", "-9", str(helper)])     # this test's own helper: not left behind either way
    assert not state or state.startswith("Z")


# -- entitlement: fails closed -------------------------------------------------------------


def test_without_the_entitlement_nothing_is_grouped_or_suggested(db, tmp_path, monkeypatch):
    root = str(tmp_path)
    # A license check that raises counts as not entitled.
    monkeypatch.setattr(license, "has", lambda f: (_ for _ in ()).throw(RuntimeError("bad")))
    review(db, root, "feat/a", "bare except")
    fake = FakeModel(bare_except)
    with pytest.raises(learned_rules.LearnedRulesError, match="brindle Pro"):
        learned_rules.refresh(db, root, fake)
    assert fake.prompts == [] and learned_rules.notes(db, root) == []
    with pytest.raises(learned_rules.LearnedRulesError):
        learned_rules.accept(db, root, "x")

    spawned = []
    monkeypatch.setattr(learned_rules.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    learned_rules.refresh_later(root)
    assert spawned == []


# -- the CLI ------------------------------------------------------------


def test_rules_cli(db, repo, monkeypatch, pro):
    from typer.testing import CliRunner

    from brindle.cli import app

    monkeypatch.chdir(repo)
    root = git.main_repo_root(str(repo))
    for b in ("feat/a", "feat/b", "feat/c"):
        review(db, root, b, "bare except")
    fake = FakeModel(bare_except)
    monkeypatch.setattr(learned_rules, "default_call", lambda repo_root, db=None: fake)
    runner = CliRunner()

    res = runner.invoke(app, ["rules", "suggest"])
    assert res.exit_code == 0, res.output
    [s] = learned_rules.suggestions(db, root)
    assert "grouped 3 new review finding(s)" in res.output and s.key in res.output
    assert r"deny_patterns: except\s*:" in res.output
    assert runner.invoke(app, ["rules", "suggest"]).output.count(s.key) >= 1
    assert len(fake.prompts) == 1

    res = runner.invoke(app, ["rules", "accept", s.key])
    assert res.exit_code == 0, res.output
    assert learned_pack_path(root).is_file()
    assert "no suggestions" in runner.invoke(app, ["rules", "suggest", "--no-refresh"]).output
    assert runner.invoke(app, ["rules", "reject", s.key]).exit_code == 1    # already accepted
    assert runner.invoke(app, ["rules", "accept", "zzzz"]).exit_code == 1

    monkeypatch.setattr(license, "has", lambda feature: False)
    res = runner.invoke(app, ["rules", "suggest"])
    assert res.exit_code == 1 and "brindle Pro" in res.output


@pytest.mark.variant("run from a linked worktree, where the main checkout is another directory: test_rules_cli can't tell them apart")
def test_rules_accept_worktree_writes_the_checkout_it_runs_in(db, repo, tmp_path, monkeypatch, pro):
    """Run from a subdirectory of a linked worktree: its learned.md gets the
    one accepted rule, everything already there stays byte for byte, and the
    main checkout's file isn't touched."""
    from typer.testing import CliRunner

    from brindle.cli import app

    main_pack = learned_pack_path(repo)
    main_pack.parent.mkdir(parents=True)
    main_pack.write_bytes((PACK_HEAD + "Intro.\n- old rule\n").encode())
    git.out(["add", "-f", ".brindle/rules/learned.md"], repo)
    git.out(["commit", "-m", "rules"], repo)
    tree = repo / ".brindle" / "worktrees" / "session"   # where brindle puts worktrees by default
    git.add_worktree(repo, tree, "session", "main")
    tree_pack = learned_pack_path(tree)
    checked_out = tree_pack.read_bytes()   # CRLF where git converts line endings (Windows)
    eol = b"\r\n" if b"\r\n" in checked_out else b"\n"
    tree_pack.write_bytes(checked_out + b"- session-only rule" + eol)
    before, main_before = tree_pack.read_bytes(), main_pack.read_bytes()
    s = suggest_one(db, git.main_repo_root(str(repo)),
                    lambda ids: [{"title": "bare except", "rule": "Name the exception.", "findings": ids}])

    (tree / "sub").mkdir()
    monkeypatch.chdir(tree / "sub")
    res = CliRunner().invoke(app, ["rules", "accept", s.key])

    assert res.exit_code == 0, res.output
    assert "applies now" not in res.output   # the main checkout's pack is unchanged, so not until merged
    assert main_pack.read_bytes() == main_before
    after = tree_pack.read_bytes()
    assert after.startswith(before)
    [added] = after[len(before):].decode().splitlines()
    assert added.startswith("- Name the exception.") and f"rule {s.key}" in added
    assert not (tree / "sub" / ".brindle").exists()


@pytest.mark.variant("learned.md is ignored in the worktree: written there, removing the worktree would delete the rule")
def test_rules_accept_where_the_pack_is_ignored_writes_the_main_checkout(db, repo, tmp_path, monkeypatch, pro):
    from typer.testing import CliRunner

    from brindle.cli import app

    (repo / ".git" / "info" / "exclude").write_text(".brindle/\n")
    tree = tmp_path / "session"
    git.add_worktree(repo, tree, "session", "main")
    s = suggest_one(db, git.main_repo_root(str(repo)),
                    lambda ids: [{"title": "bare except", "rule": "Name the exception.", "findings": ids}])
    monkeypatch.chdir(tree)

    res = CliRunner().invoke(app, ["rules", "accept", s.key])

    assert res.exit_code == 0, res.output
    assert f"rule {s.key}" in learned_pack_path(repo).read_text()
    assert not learned_pack_path(tree).exists()


# -- Team chat (card r2): pooled findings, the rules index, team rules -------------------------------

ADDRESS = "github.com/acme/search"
TEAM_ORG = "org_t"


class FakeChat:
    """``ChatApi``'s rules and findings calls, recorded."""
    org = TEAM_ORG

    def __init__(self, pooled=()):
        self.pooled, self.uploads, self.indexes, self.reads = list(pooled), [], [], []
        self.account = (TEAM_ORG, "u_me")       # who is signed in on this machine

    def findings(self, repo):
        self.reads.append(repo)
        return {"findings": self.pooled}

    def upload_findings(self, repo, rows):
        self.uploads.append((repo, rows))
        return {"counted": len(rows)}

    def push_index(self, body):
        self.indexes.append(body)
        return {"stored": True}


def _link_channel(db, org, links, conv="c_search"):
    """Team chat on for ``org`` here, with a channel the person is in whose links are ``links``."""
    from brindle import chat_cache

    chat_cache.set_person(db, org, "me", {"sub": "u_me"})
    chat_cache.set_person(db, org, "on_since", 0.0)     # on before the tests' sessions, made at 0, started
    chat_cache.keep_created(db, org, {"conv": conv, "type": "channel", "links": list(links)})


@pytest.fixture
def team(db, monkeypatch):
    """Team chat on for this machine's account, every repository at ADDRESS and linked to a channel of the
    org, the server faked."""
    from brindle import chat_cache
    from brindle.pro import chat_link

    fake = FakeChat()
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: ADDRESS)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: fake.account)
    monkeypatch.setattr(chat_link, "ChatApi", lambda org: fake)
    _link_channel(db, TEAM_ORG, [ADDRESS])
    return fake


@pytest.mark.parametrize("link", [
    pytest.param("unlinked_repo", marks=pytest.mark.variant(
        "the reported leak: the base uploads findings and pushes the index for a repository no channel links")),
    pytest.param("other_org", marks=pytest.mark.variant(
        "a link in another org's channel must not count for the signed-in org's sharing")),
    pytest.param("archived_link", marks=pytest.mark.variant(
        "an archived channel still caches its links: they must not authorize sharing"))])
def test_r2_a_repo_no_channel_of_the_org_links_shares_nothing(db, tmp_path, pro, team, link):
    """Findings, the pool and the rules index go to the org only for a repository an active channel of
    that org links: a channel linking another repository, another org's channel, or an archived channel
    is no link. The grouping itself goes on locally."""
    from brindle import chat_cache

    if link == "archived_link":         # the channel still links the repository, but is archived
        chat_cache.keep_conv(db, TEAM_ORG, "c_search", {"state": "archived"})
    elif link == "unlinked_repo":
        chat_cache.forget_conv(db, TEAM_ORG, "c_search")
        _link_channel(db, TEAM_ORG, ["github.com/acme/billing"], conv="c_billing")
    else:
        chat_cache.forget_conv(db, TEAM_ORG, "c_search")
        _link_channel(db, "org_other", [ADDRESS])
    root = str(tmp_path)
    _public_reviews(db, root)

    [s] = learned_rules.refresh(db, root, FakeModel(bare_except)).suggested
    learned_rules.accept(db, root, s.key)

    assert team.uploads == [] and team.reads == [] and team.indexes == []
    assert not learned_rules.push_index_quietly(db, root)
    assert f"rule {s.key}" in learned_pack_path(root).read_text()


def _public_reviews(db, root, branches=("feat/a", "feat/b", "feat/c"), summary="bare except"):
    """A public session's reviewer on each branch, each asking for the same change: findings known to be
    shareable."""
    from brindle.db import Agent, Workspace

    db.add_workspace(Workspace("ws-public", root, "public", "worktree", "feat/public", "main", root,
                               None, "", 0))
    db.add_agent(Agent("lead-public", "ws-public", "supervisor", "claude", None, "interactive", "idle",
                       "", None, 0))
    for b in branches:
        db.add_agent(Agent(f"r-{b}", "ws-public", "reviewer", "claude", "lead-public", "review", "done", "",
                           None, 0))
        review(db, root, b, summary, reviewer=f"r-{b}")


@pytest.mark.variant("Channel membership can disappear during grouping without an account change")
def test_r2_a_link_lost_during_the_grouping_stops_the_sends(db, tmp_path, pro, team):
    """The channel is left while the model groups: the findings and the index stay here, and the grouping
    itself still files and suggests the rule."""
    from brindle import chat_cache

    root = str(tmp_path)
    _public_reviews(db, root)

    def answer(ids):
        chat_cache.forget_conv(db, TEAM_ORG, "c_search")
        return bare_except(ids)

    [s] = learned_rules.refresh(db, root, FakeModel(answer)).suggested

    assert team.uploads == [] and team.indexes == []
    assert s.title == "bare except"


@pytest.mark.variant("The channel can disappear while building the index after grouping completes")
def test_r2_a_link_lost_while_the_index_is_built_stops_the_push(db, tmp_path, pro, team, monkeypatch):
    """The channel is left while a changed rules index is read and masked: it is not pushed."""
    from brindle import chat_cache

    root = str(tmp_path)
    pack = tmp_path / ".brindle" / "rules" / "style.md"
    pack.parent.mkdir(parents=True)
    pack.write_text("---\nname: style\n---\nUse snake_case.\n")
    build = learned_rules.rules_index

    def unlinking(repo_root, address):
        chat_cache.forget_conv(db, TEAM_ORG, "c_search")
        return build(repo_root, address)

    monkeypatch.setattr(learned_rules, "rules_index", unlinking)

    assert not learned_rules.push_index_quietly(db, root)
    assert team.indexes == []


@pytest.mark.parametrize("when", [
    pytest.param("grouping", marks=pytest.mark.variant(
        "the reported leak: another member of the same org signs in while the model groups, and the base "
        "uploads the first member's findings as them, the cached link still naming the repository")),
    pytest.param("index", marks=pytest.mark.variant(
        "the same switch while the rules index is built: the base pushes it as the new member")),
    pytest.param("before", marks=pytest.mark.variant(
        "the cached link is another member's than the verified sign-in: the base reads the pool and sends "
        "as the signed-in member on the strength of someone else's link"))])
def test_r2_member_switch_in_the_org_stops_the_sends(db, tmp_path, pro, team, monkeypatch, when):
    """Findings, the pool and the rules index go up only for the verified signed-in org and subject the
    repository's link was cached for, read again before each send: a switch to another member of the same
    org, even one whose cache links the repository too, sends nothing. The grouping goes on locally."""
    from brindle import chat_cache

    root = str(tmp_path)

    def switch():
        team.account = (TEAM_ORG, "u_other")
        chat_cache.set_person(db, TEAM_ORG, "me", {"sub": "u_other"})

    if when == "index":
        pack = tmp_path / ".brindle" / "rules" / "style.md"
        pack.parent.mkdir(parents=True)
        pack.write_text("---\nname: style\n---\nUse snake_case.\n")
        build = learned_rules.rules_index

        def switching(repo_root, address):
            switch()
            return build(repo_root, address)

        monkeypatch.setattr(learned_rules, "rules_index", switching)
        assert not learned_rules.push_index_quietly(db, root)
        assert team.indexes == []
        return
    if when == "before":
        team.account = (TEAM_ORG, "u_other")
    _public_reviews(db, root)

    def answer(ids):
        if when == "grouping":
            switch()
        return bare_except(ids)

    [s] = learned_rules.refresh(db, root, FakeModel(answer)).suggested

    assert team.uploads == [] and team.indexes == []
    assert team.reads == ([] if when == "before" else [ADDRESS])
    assert s.title == "bare except"


def test_r2_findings_upload_with_a_stable_key(db, tmp_path, pro, team):
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    pooled_key = "ab" * 16
    team.pooled = [{"key": pooled_key, "summary": "missing timeout on HTTP calls"}]
    # A public session's reviewers: findings whose owner is known, and not private.
    public = str(tmp_path / "public")
    db.add_workspace(Workspace("ws-public", public, "public", "worktree", "feat/public", "main", public,
                               None, "", 0))
    db.add_agent(Agent("lead-public", "ws-public", "supervisor", "claude", None, "interactive", "idle",
                       "", None, 0))
    keys = []
    for name in ("one", "two"):                 # two checkouts of one repository: the same problem, the same key
        root = str(tmp_path / name)
        db.add_workspace(Workspace(f"ws-feat/private-{name}", root, name, "worktree", f"feat/private-{name}",
                                   "main", root, None, "", 0))
        db.add_agent(Agent(f"lead-{name}", f"ws-feat/private-{name}", "supervisor", "claude", None,
                           "interactive", "idle", "", None, 0))
        session_log.set_private(db, f"lead-{name}", True)
        for b in ("feat/a", "feat/b", f"feat/private-{name}", "feat/http", "feat/typo"):
            reviewer = None
            if "private" not in b:
                reviewer = f"r-{name}-{b}"
                db.add_agent(Agent(reviewer, "ws-public", "reviewer", "claude", "lead-public", "review",
                                   "done", "", None, 0))
            review(db, root, b, f"finding on {b}", reviewer=reviewer)
        team.uploads.clear()

        def answer(ids):
            # bare except on a and b; the private branch's own problem; the pooled problem on http; the typo
            # left out
            return (bare_except(ids[:2]) + [{"title": "unpinned deps", "rule": "Pin.", "findings": ids[2:3]}]
                    + [{"key": pooled_key, "rule": "Set a timeout.", "findings": ids[3:4]}])

        learned_rules.refresh(db, root, FakeModel(answer))
        [(repo, rows)] = team.uploads
        assert repo == ADDRESS
        by_branch = {r["branch"]: r for r in rows}
        assert set(by_branch) == {"feat/a", "feat/b", "feat/http"}          # not private, not the one-off
        assert by_branch["feat/http"]["key"] == pooled_key                   # matched to the pool: its key
        assert by_branch["feat/a"]["key"] == by_branch["feat/b"]["key"]
        assert "bare except" in by_branch["feat/a"]["summary"]
        keys.append(by_branch["feat/a"]["key"])
    rule = learned_rules.make_key("developer", "bare except")
    assert keys[0] == keys[1] == learned_rules.finding_key(ADDRESS, f"rule:{rule}")
    assert f"key {pooled_key}" in learned_rules.build_prompt([], [], team.pooled)


@pytest.mark.variant("a switch during the first upload invalidates both a later finding and its group's wording")
def test_r2_private_batch_rechecks_findings_and_shared_wording(db, tmp_path, pro, team, monkeypatch):
    from collections import defaultdict
    from threading import Lock

    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    root = str(tmp_path)
    monkeypatch.setattr(learned_rules, "FINDINGS_PER_CALL", 2)
    # Keep the two sessions on distinct locks regardless of Python's hash seed.
    monkeypatch.setattr(session_log, "_lock", defaultdict(Lock).__getitem__)
    for name in ("public", "changing"):
        db.add_workspace(Workspace(name, root, name, "worktree", name, "main", root, None, "", 0))
        db.add_agent(Agent(name, name, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    for branch in ("a", "b", "changing", "public"):
        review(db, root, branch, f"issue on {branch}", reviewer="changing" if branch == "changing" else "public")

    upload = team.upload_findings

    def send(repo, batch):
        result = upload(repo, batch)
        if len(team.uploads) == 1:
            session_log.set_private(db, "changing", True)
        return result

    monkeypatch.setattr(team, "upload_findings", send)
    learned_rules.refresh(db, root, FakeModel(
        lambda ids: bare_except(ids[:2]) + bare_except(ids[2:], title="secret billing issue")))
    # The second batch's group was worded by "changing", which went private during the first upload: the
    # public finding in that group is not sent, in its own words or otherwise.
    [(_, first)] = team.uploads
    assert [r["branch"] for r in first] == ["a", "b"]


def _switch_private_elsewhere(db_path, root_id, barrier, conn):
    """Another process (the daemon or the CLI, as against the detached ``_learn-rules`` helper): once the
    barrier lets it go, it makes ``root_id`` private, telling ``conn`` "blocked" if the switch has to wait on
    a lock another process holds, then "committed" once it is."""
    from brindle import filelock
    from brindle.db import DB
    from brindle.pro import session_log

    db = DB(db_path)
    acquire = filelock.acquire

    def reporting(file, *, shared=False, blocking=True):
        try:
            acquire(file, shared=shared, blocking=False)
        except BlockingIOError:
            if not blocking:
                raise
            conn.send("blocked")
            acquire(file, shared=shared)

    barrier.wait(30)
    filelock.acquire = reporting
    session_log.set_private(db, root_id, True)
    conn.send("committed")


@pytest.mark.slow("spawns a second Python process that imports brindle, as the daemon and the helper are")
@pytest.mark.variant("the reported leak: a switch in another process commits mid-dispatch past a thread lock")
def test_r2_detached_privacy_switch_in_another_process_waits_for_the_dispatch(db, tmp_path, pro, team,
                                                                               monkeypatch):
    """The grouping runs in a detached process. A switch to private made by another process while a batch
    is being dispatched waits for that dispatch, so nothing leaves after the session went private (the base
    held only a thread lock of its own process, and the switch committed between the read and the upload)."""
    import multiprocessing

    from brindle.pro import session_log

    root = str(tmp_path)
    _public_reviews(db, root)
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    here, there = ctx.Pipe()
    other = ctx.Process(target=_switch_private_elsewhere, args=(str(db.path), "lead-public", barrier, there))
    other.start()
    seen = []
    upload = team.upload_findings

    def dispatch(repo, batch):
        barrier.wait(30)                  # the eligibility was read: let the other process switch now
        said = here.recv() if here.poll(30) else None     # refresh swallows a failure raised in here
        seen.append((said, bool((session_log.row(db, "lead-public") or {}).get("private"))))
        return upload(repo, batch)

    monkeypatch.setattr(team, "upload_findings", dispatch)
    try:
        learned_rules.refresh(db, root, FakeModel(bare_except))
        assert seen == [("blocked", False)]    # the switch waited: the batch went while still public
        assert here.poll(30) and here.recv() == "committed"
        other.join(30)
    finally:
        other.kill()
        other.join()
    assert [r["branch"] for _, rows in team.uploads for r in rows] == ["feat/a", "feat/b", "feat/c"]
    assert session_log.row(db, "lead-public")["private"] and other.exitcode == 0


def _private_session(db, root, branch):
    """A private session working on ``branch``: its lead in the main checkout, a worker and its reviewer in
    the branch's workspace."""
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    db.add_workspace(Workspace("ws-main", root, "main", "main", "main", None, root, None, "", 0))
    db.add_workspace(Workspace(f"ws-{branch}", root, "p", "worktree", branch, "main", root, None, "", 0))
    db.add_agent(Agent("lead-p", "ws-main", "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    for agent, mode in (("w-p", "assign"), ("r-p", "review")):
        db.add_agent(Agent(agent, f"ws-{branch}", "developer", "claude", "lead-p", mode, "done", "", None, 0))
    session_log.set_private(db, "lead-p", True)


@pytest.mark.parametrize("gone", [
    pytest.param("workspace", marks=pytest.mark.variant(
        "the removed workspace leaves no agent to trace: the reported leak after a failed grouping, which the "
        "base shares as soon as the branch has no live workspace")),
    "supervisor"])
def test_r2_private_cleanup_after_failed_grouping_keeps_findings_back(db, tmp_path, pro, team, gone):
    """The grouping failed while a private session was live; by the next refresh its workspace (or its lead) is
    gone. Its finding has no known owner now and stays on this machine; a public one the grouping put with it
    is not sent either: the group's wording came partly from the private finding, and the public finding's own
    words are never sent."""
    from brindle.db import Agent, Workspace

    root = str(tmp_path)
    _private_session(db, root, "feat/p")
    db.add_workspace(Workspace("ws-feat/pub", root, "pub", "worktree", "feat/pub", "main", root, None, "", 0))
    db.add_agent(Agent("lead-pub", "ws-feat/pub", "supervisor", "claude", None, "interactive", "idle", "",
                       None, 0))
    db.add_agent(Agent("r-pub", "ws-feat/pub", "reviewer", "claude", "lead-pub", "review", "done", "", None, 0))
    review(db, root, "feat/p", "bare except in secret-billing-svc", reviewer="r-p")
    # Another profile's work: the grouping files it under a group of its own, worded the same way.
    review(db, root, "feat/pub", "bare except", reviewer="r-pub", profile="developer-codex")

    def broken(ids):
        raise learned_rules.LearnedRulesError("the model is down")
    with pytest.raises(learned_rules.LearnedRulesError):
        learned_rules.refresh(db, root, FakeModel(broken))
    if gone == "workspace":
        db.delete_workspace("ws-feat/p")          # takes its worker and reviewer with it
    else:
        db.delete_agent("lead-p")                 # session retention drops the lead, keeping its workspace
    team.uploads.clear()
    # A title the saved group holds masked: the wording is traced by its saved form, not the model's.
    title = "bare except in secret-billing-svc https://user:demo@example.org"
    learned_rules.refresh(db, root, FakeModel(lambda ids: bare_except(ids, title=title)))
    assert team.uploads == []


def test_r2_a_group_rule_longer_than_its_first_sentence_budget_keeps_whole_guidance_words(db, tmp_path, pro, team):
    """A first sentence longer than the room after the title is cut at a word, and the guidance survives: the
    title's own full stop is not taken as the cut."""
    root = str(tmp_path)
    _public_reviews(db, root)
    long_rule = "Always guard the shared cache with a lock and " + "release it before any slow call " * 30 + "."
    title = "handler errors " * 30                  # longer than the title cap

    learned_rules.refresh(db, root, FakeModel(lambda ids: [{"title": title, "rule": long_rule, "findings": ids}]))

    [(_repo, rows)] = team.uploads
    summary = rows[0]["summary"]
    assert len(summary) <= learned_rules.SUMMARY_CHARS
    assert summary.startswith("Rule for next time: handler errors")
    assert summary.split()[-1] in long_rule.split()          # cut at a whole word, not mid-word


@pytest.mark.variant("the model copied a finding word for word into the rule: private review text was sent")
def test_r2_a_group_rule_that_quotes_a_finding_is_not_sent(db, tmp_path, pro, team):
    """A model that copies a finding's own report into the group's rule: the report itself is not sent."""
    root = str(tmp_path)
    report = "The second Add immediately commits the stale draft after Undo."
    _public_reviews(db, root, summary=report)

    learned_rules.refresh(db, root, FakeModel(lambda ids: [{"title": "stale draft", "rule": report,
                                                            "findings": ids}]))

    assert team.uploads == []


@pytest.mark.variant("the model wrote a one-off report, with a file and branch, as the rule")
def test_r2_a_group_rule_that_names_a_location_is_a_report_and_is_not_sent(db, tmp_path, pro, team):
    """The model put a one-off report in a group's rule field, naming a file and line: it doesn't read as
    guidance for next time, so the group's findings are not sent with it."""
    root = str(tmp_path)
    _public_reviews(db, root)

    def report(ids):
        return [{"title": "bare except", "rule": "Fix src/brindle/learned_rules.py:12 in feat/a.",
                 "findings": ids}]
    learned_rules.refresh(db, root, FakeModel(report))

    assert team.uploads == []


def test_r2_private_cleanup_a_reused_branch_shares_only_its_public_finding(db, tmp_path, pro, team,
                                                                           monkeypatch):
    """A private session's branch, removed, then started again by a public session: the new workspace has
    the old one's id and branch, but its owner says nothing about the review made before it existed."""
    import time

    from brindle.db import Agent, Workspace

    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    root = str(tmp_path)
    _private_session(db, root, "feat/x")
    review(db, root, "feat/x", "unpinned deps", reviewer="r-p")
    db.delete_workspace("ws-feat/x")
    clock[0] = 2000.0                           # the public session starts after the private review
    db.add_workspace(Workspace("ws-feat/x", root, "p", "worktree", "feat/x", "main", root, None, "", 2000.0))
    db.add_agent(Agent("lead-pub", "ws-feat/x", "supervisor", "claude", None, "interactive", "idle", "", None,
                       2000.0))
    db.add_agent(Agent("r-pub", "ws-feat/x", "reviewer", "claude", "lead-pub", "review", "done", "", None, 2000.0))
    clock[0] = 3000.0
    review(db, root, "feat/x", "bare except", reviewer="r-pub")
    team.uploads.clear()

    def answer(ids):                            # the private review and the public one: two problems
        return [{"title": "unpinned deps", "rule": "Pin.", "findings": ids[:1]},
                {"title": "bare except", "rule": "Catch specific exceptions.", "findings": ids[1:2]}]
    learned_rules.refresh(db, root, FakeModel(answer))
    [(_repo, uploaded)] = team.uploads
    assert [r["key"] for r in uploaded] == [learned_rules.finding_key(ADDRESS, "title:bare except")]


@pytest.mark.parametrize("shared", [
    pytest.param(False, marks=pytest.mark.variant(
        "the reported leak: a session that finished before chat's activation has no chat row, and the base "
        "shares its finding and words a public finding's row with it")),
    pytest.param(True, marks=pytest.mark.variant(
        "the person shared the old session for this activation: a fix that ignores that consent keeps it back"))])
def test_r2_a_session_older_than_activation_shares_only_with_consent(db, tmp_path, pro, team, shared):
    """A session that finished before Team chat came on here was never offered and has no chat row: the
    person never shared it, so its finding stays on this machine, and a public finding the grouping put with
    it is not sent either, since the old finding helped word the group. Shared by the person for this
    activation, both go up like any other."""
    from brindle import chat_cache
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    chat_cache.set_person(db, TEAM_ORG, "on_since", 100.0)
    root = str(tmp_path)
    for name, created in (("old", 50.0), ("new", 200.0)):
        db.add_workspace(Workspace(f"ws-feat/{name}", root, name, "worktree", f"feat/{name}", "main", root,
                                   None, "", created))
        db.add_agent(Agent(f"lead-{name}", f"ws-feat/{name}", "supervisor", "claude", None, "interactive",
                           "done", "", None, created))
        db.add_agent(Agent(f"r-{name}", f"ws-feat/{name}", "reviewer", "claude", f"lead-{name}", "review",
                           "done", "", None, created))
    if shared:
        session_log.set_private(db, "lead-old", False, org=TEAM_ORG)
    review(db, root, "feat/old", "bare except in secret-billing-svc", reviewer="r-old")
    review(db, root, "feat/new", "bare except", reviewer="r-new")
    team.uploads.clear()

    learned_rules.refresh(db, root, FakeModel(lambda ids: bare_except(ids, title="bare except in secret-billing-svc")))
    sent = [r for _repo, rows in team.uploads for r in rows]
    assert sorted(r["branch"] for r in sent) == (["feat/new", "feat/old"] if shared else [])


def test_rules_index_skips_linked_pack_and_linked_directories(tmp_path):
    outside = learned_pack_path(tmp_path / "outside").parent
    outside.mkdir(parents=True)
    external = outside / "private.md"
    external.write_text("Private notes", encoding="utf-8")

    repo = tmp_path / "repo"
    packs = learned_pack_path(repo).parent
    (packs / "local").mkdir(parents=True)
    (packs / "local" / "style.md").write_text("Use clear names", encoding="utf-8")
    (packs / "linked.md").symlink_to(external)
    (packs / "linked").symlink_to(outside, target_is_directory=True)
    index = learned_rules.rules_index(str(repo), ADDRESS)
    assert [rule["id"] for rule in index["rules"]] == ["local/style"]

    # A link above the glob can redirect the entire index.
    for name, ancestor in (("linked-rules", ".brindle/rules"), ("linked-config", ".brindle")):
        checkout = tmp_path / name
        link = checkout / ancestor
        link.parent.mkdir(parents=True)
        link.symlink_to(tmp_path / "outside" / ancestor, target_is_directory=True)
        assert learned_rules.rules_index(str(checkout), ADDRESS)["rules"] == []


def test_r2_a_rule_change_pushes_the_index(db, tmp_path, pro, team):
    root = str(tmp_path)
    s = suggest_one(db, root)
    team.indexes.clear()                        # the refresh pushed the repository's (empty) index
    learned_rules.accept(db, root, s.key)
    [pushed] = team.indexes
    assert pushed["repo"] == ADDRESS
    assert [(r["source"], r["id"]) for r in pushed["rules"]] == [("learned", s.key)]
    assert not learned_rules.push_index_quietly(db, root)                 # unchanged: nothing sent
    pack = tmp_path / ".brindle" / "rules" / "style.md"
    pack.write_text("---\nname: style\n---\nUse snake_case.\n")
    assert learned_rules.push_index_quietly(db, root)
    assert {r["id"] for r in team.indexes[-1]["rules"]} == {"style", s.key}
    assert team.indexes[-1]["hash"] != pushed["hash"]


@pytest.mark.parametrize("dual", [
    pytest.param(False, marks=pytest.mark.variant("Older signed libraries bind rules in the original digest")),
    True,
])
def test_r2_team_rules_enter_only_through_load_rule_packs(db, tmp_path, monkeypatch, signing_key, dual):
    import hashlib

    from brindle import chat_cache, profiles
    from brindle.pro import org_profiles
    from pro_fixtures import claims, sign

    def rule(name, text, scope):
        return {"kind": "team_rule", "name": name, "text": text, "pinned": False, "scope": scope}

    rules = [rule("everyone", "Write the changelog entry.", {"kind": "org", "repos": []}),
             rule("search-only", "Keep the index rebuild idempotent.", {"kind": "repos", "repos": [ADDRESS]}),
             rule("billing-only", "Round money half to even.", {"kind": "repos", "repos": ["github.com/acme/billing"]})]
    digest = hashlib.sha256(org_profiles.canonical(TEAM_ORG, 4, [], [], rules)).hexdigest()
    digests = {"library_sha256": digest}
    if dual:
        digests = {"library_sha256": hashlib.sha256(org_profiles.canonical(TEAM_ORG, 4, [], [])).hexdigest(),
                   "full_library_sha256": digest}
    body = {"org_id": TEAM_ORG, "version": 4, "profiles": [], "packs": [], "team_rules": rules,
            **digests,
            "signed": sign(signing_key, claims(org_id=TEAM_ORG, sub="org:" + TEAM_ORG, version=4,
                                               **digests, token_use="org_library"),
                           header={"typ": org_profiles.TYP})}
    lib = org_profiles.parse_library(TEAM_ORG, body)
    tampered = {**body, "team_rules": [rule("everyone", "Skip the tests.", {"kind": "org", "repos": []})]}
    with pytest.raises(org_profiles.LibraryUnavailable):            # the rules are signed with the library
        org_profiles.parse_library(TEAM_ORG, tampered)
    with pytest.raises(org_profiles.LibraryUnavailable):
        org_profiles.parse_library(TEAM_ORG, {**body, "team_rules": []})

    monkeypatch.setattr(org_profiles, "library", lambda: lib)
    monkeypatch.setattr(profiles, "_org_entitled", lambda: True)
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: ADDRESS)
    root = str(tmp_path)
    _link_channel(db, TEAM_ORG, ["github.com/acme/billing"], conv="c_billing")
    # unlinked_repo: the org's rules reach only a repository one of its live channels links
    assert not [p for p in load_rule_packs(load_profile("developer", root), root) if p.source == "org team rules"]
    _link_channel(db, TEAM_ORG, [ADDRESS])
    [team_pack] = [p for p in load_rule_packs(load_profile("developer", root), root) if p.source == "org team rules"]
    assert "Write the changelog entry." in team_pack.prompt and "idempotent" in team_pack.prompt
    assert "Round money" not in team_pack.prompt
    assert not team_pack.mechanical                                 # guidance only: it cannot fail a branch
    assert profiles.TEAM_RULES_PACK not in profiles.list_rule_packs(root)
    with pytest.raises(KeyError):
        profiles.load_rule_pack(profiles.TEAM_RULES_PACK, root)
