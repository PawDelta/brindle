"""The PR review launch (brindle.pr_review) through brindle's real
review dispatch, with a fake reviewer in place of the provider CLI."""
import asyncio
import json
import os
import shlex
import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import agents, airgap, git, pr_review, providers, spawn, tmux, workspaces
from brindle.db import Agent

SECRET = "ghp_" + "a1B2" * 9


def _change(path, name, text=None):
    file = Path(path) / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text or name)
    git.run(["add", name], path)
    git.run(["commit", "-qm", name], path)
    return git.head(path)


@pytest.fixture
def review(db, repo, tmp_path, monkeypatch):
    """``run(mode)`` reviews the pinned range of ``repo``. The fake reviewer
    stands in at agents.spawn, where the configured reviewer's CLI would
    start: it records what it was given and saw, then answers through the
    real submit_review as ``mode`` says ("silent": never answers; "edits":
    writes into its checkout first; "crash": its launch fails)."""
    seen = {}
    make_temp_dir = pr_review.private_file.make_temp_dir

    def review_temp_dir(folder=None, prefix="tmp"):
        if prefix == "brindle-pr-review-":
            folder = tmp_path
        return make_temp_dir(folder, prefix=prefix)

    monkeypatch.setattr(pr_review.private_file, "make_temp_dir", review_temp_dir)

    def spawn(db_, ws, profile, *, prompt=None, mode="interactive", review_sha=None, **kw):
        files = sorted(n for n in os.listdir(ws.path) if n != ".git")
        # What a tool reloading the workspace (workspace_diff) would compare it with.
        stored = db_.get_workspace(ws.id).base_branch
        changed = git.out(["diff", "--name-only", f"{stored}...HEAD"], ws.path).split()
        seen.update(profile=profile, prompt=prompt, ws=ws, files=files, changed=changed)
        for flag in ("--skip-worktree", "--no-skip-worktree"):     # index writes, as a reviewer's git makes
            git.run(["update-index", flag, "on-pr"], ws.path)
        if seen["mode"] == "crash":
            raise tmux.TmuxError(f"no pane: token {SECRET}")
        rid = f"rev-{len(db_.list_agents())}"
        seen["reviewer_id"] = rid
        db_.add_agent(Agent(rid, ws.id, profile, "claude", kw.get("parent_id"), mode, "idle",
                            f"%fake-{rid}", None, time.time(), review_sha=review_sha))
        if seen["mode"] == "unconfirmed":
            # The pane exists, but registration failed before its id reached the row.
            db_.update_agent(rid, tmux_window="")
            raise agents.LaunchPaneUnconfirmed("pane registration", rid, "%42", "review-server")
        if seen["mode"] == "edits":
            (Path(ws.path) / "note.txt").write_text("x")
        if seen["mode"] == "ignored-cache":
            cache = Path(ws.path) / ".pytest_cache"
            cache.mkdir()
            (cache / "lastfailed").write_text("{}")
        if seen["mode"] != "silent":
            agents.submit_review(db_, rid, seen["mode"] in ("approve", "ignored-cache"), "saw " + " ".join(files))
        return db_.get_agent(rid)

    monkeypatch.setattr(agents, "spawn", spawn)
    base = git.head(repo)
    # The PR's own agent settings, and git hooks it would run on checkout and on any index write.
    _change(repo, ".claude/settings.json", "{}")
    _change(repo, ".codex/config.toml", "")
    for name in ("CLAUDE.md", "AGENTS.override.md", "AGENTS.md"):
        (Path(repo) / name).write_text("Untrusted instructions")
    git.run(["add", "CLAUDE.md", "AGENTS.override.md", "AGENTS.md"], repo)
    for name in ("post-checkout", "post-index-change"):
        _change(repo, f".githooks/{name}", f"#!/bin/sh\npwd -P >> '{tmp_path / 'hook-ran'}'\n")
        (Path(repo) / ".githooks" / name).chmod(0o755)
    git.run(["add", ".githooks"], repo)
    git.run(["commit", "-qm", "hook mode", "--allow-empty"], repo)
    pin = pr_review.Target(str(repo), base, _change(repo, "on-pr"))
    git.run(["config", "core.hooksPath", ".githooks"], repo)

    def run(mode, head=None):
        seen["mode"] = mode
        if mode == "published":
            monkeypatch.setattr(workspaces, "gh_pr_view", lambda *_: dict(
                baseRefOid=base, headRefOid=pin.head_sha, title="Import", body="Retain archived rows"))
            return pr_review.run_reviewer(pr_review.resolve_target(str(repo), 42))
        return pr_review.run_reviewer(pr_review.Target(pin.repo_root, pin.base_sha, head or pin.head_sha))

    run.seen, run.pin = seen, pin
    return run


@pytest.mark.parametrize("attached", [False, True], ids=["own", "attached_repo"])
def test_supervisor_reviews_committed_range_through_mcp(db, repo, review, monkeypatch, tmp_path, attached):
    from brindle import cli, mcp_server, mcp_stdio, repos, spawn
    from test_merge_order import add

    home = shutil.copytree(repo, tmp_path / "home") if attached else repo
    ws = workspaces.adopt_root(db, str(home))
    add(db, ws, "boss", "interactive", "supervisor")
    params = {"base": review.pin.base_sha}
    if attached:
        (home / "lib").mkdir()
        monkeypatch.chdir(home)
        monkeypatch.setattr(repos, "entitled", lambda: True)
        repos.attach(db, "boss", str(repo), "lib")
        checkout = repos.target_workspace(db, "boss", str(repo))
        git.run(["merge", "--ff-only", review.pin.head_sha], checkout.path)
        params["repo"] = "lib"
        review.pin = replace(review.pin, head_sha=_change(checkout.path, "unpublished"))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    review.seen["mode"] = "approve"
    db.update_agent("boss", headless=1)
    monkeypatch.setattr(mcp_stdio, "_serving", 1)
    started, release = threading.Event(), threading.Event()
    wait = agents.wait_for_result
    helpers = []

    # A worktree engine can have an older installed Brindle on PATH.
    monkeypatch.setattr(providers, "engine_invocation", lambda: ["old-brindle"])

    def detach(argv):
        if argv[0] == "old-brindle":
            return 0  # Detaches successfully, then exits without handling _review-pr.
        helper = threading.Thread(target=cli.review_pr_helper, args=argv[-2:])
        helpers.append(helper)
        helper.start()
        return 0

    monkeypatch.setattr(spawn, "orphan", detach)

    def hold(*args):
        started.set()
        assert release.wait(10)
        return wait(*args)

    def call(rid):
        ctx = SimpleNamespace(request_context=SimpleNamespace(request_id=rid))
        result = asyncio.run(mcp_server.mcp.call_tool("review_pr", params, ctx))
        return json.loads(result.content[0].text)

    receipt = call(701)
    assert "approved" not in receipt and "ws" not in review.seen
    assert (receipt["base"], receipt["head"]) == (review.pin.base_sha, review.pin.head_sha)
    monkeypatch.setattr(agents, "wait_for_result", hold)
    try:
        mcp_stdio._settle(701, True)
        # A reload can now serve the next request even with a reviewer in flight.
        mcp_stdio.drain_settlements(limit_seconds=1)
        assert not mcp_stdio.has_pending_settlements()
        assert helpers and started.wait(10), db.pop_pending("boss")
        assert call(702) == receipt
        mcp_stdio._settle(702, True)
        mcp_stdio.drain_settlements()
        for helper in helpers[1:]:
            helper.join()
    finally:
        release.set()
        mcp_stdio.drain_settlements()
        for helper in helpers:
            helper.join()
    message = db.pop_pending("boss")
    assert message.sender_id == review.seen["reviewer_id"]
    assert "on-pr" in message.body and review.pin.head_sha in message.body
    assert db.pop_pending("boss") is None
    assert _left_behind(db, repo, review.seen) == (None, False, False)

    if attached:
        assert "unpublished" in review.seen["files"]

        def expect_refusal(rid):
            review.seen.pop("ws", None)
            mcp_stdio._settle(rid, True)
            mcp_stdio.drain_settlements()
            helpers[-1].join()
            assert "ws" not in review.seen
            assert review.pin.head_sha in db.pop_pending("boss").body

        assert call(703) == receipt
        git.run(["switch", "--detach"], checkout.path)
        expect_refusal(703)
        git.run(["switch", checkout.branch], checkout.path)
        assert call(704) == receipt
        repos.detach(db, "boss", "lib")
        expect_refusal(704)
        params["repo"] = str(repo)
        with pytest.raises(mcp_server.ToolError):
            call(705)

    add(db, ws, "child", "assign", parent="boss")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "child")
    with pytest.raises(mcp_server.ToolError):
        asyncio.run(mcp_server.review_pr(base=review.pin.base_sha))


@pytest.mark.variant("the shell reports success although the helper died on start: the supervisor must be told")
def test_supervisor_is_told_when_the_review_helper_never_starts(db, repo, review, monkeypatch):
    from brindle import spawn
    from test_merge_order import add

    add(db, workspaces.adopt_root(db, str(repo)), "boss", "interactive", "supervisor")
    db.update_agent("boss", headless=1)
    monkeypatch.setattr(spawn, "orphan", lambda argv: 0)
    monkeypatch.setattr(pr_review, "STARTUP_SECONDS", 0)

    pr_review.launch("boss", review.pin)

    assert review.pin.head_sha in db.pop_pending("boss").body


@pytest.mark.variant("a detached helper has no stderr: a checkout it could not remove must reach the supervisor")
def test_supervisor_is_told_about_a_kept_review_checkout(db, repo, review, monkeypatch):
    from brindle import spawn
    from test_merge_order import add

    add(db, workspaces.adopt_root(db, str(repo)), "boss", "interactive", "supervisor")
    db.update_agent("boss", headless=1)

    def run(target, warn):
        warn("checkout retained at /kept/tree")
        return SimpleNamespace(approved=True, summary="fine", reviewer_id="r1")

    monkeypatch.setattr(pr_review, "run_reviewer", run)
    monkeypatch.setattr(spawn, "orphan", lambda argv: pr_review.deliver(db, *argv[-2:]) or 0)

    pr_review.launch("boss", review.pin)

    assert "/kept/tree" in db.pop_pending("boss").body


@pytest.mark.parametrize("listing_fails", [False, pytest.param(True, marks=pytest.mark.variant(
    "Git fails listing ignored files after the verdict: it is still reported and the checkout kept"))])
def test_review_reports_verdict_and_cleans_ignored_cache(db, repo, review, monkeypatch, listing_fails):
    (Path(repo) / ".git" / "info" / "exclude").write_text(".pytest_cache/\n")
    if listing_fails:
        real, calls = pr_review._ignored_files, []

        def listing(tree):
            calls.append(tree)
            if len(calls) == 2:     # the first is before the reviewer launches
                raise git.GitError("listing failed")
            return real(tree)

        monkeypatch.setattr(pr_review, "_ignored_files", listing)
    verdict = review("ignored-cache")

    assert verdict.approved
    if not listing_fails:
        assert _left_behind(db, repo, review.seen) == (None, False, False)
        return
    ws = review.seen["ws"]
    assert _left_behind(db, repo, review.seen) == (ws, True, True)
    git.run(["worktree", "remove", "--force", ws.path], repo)
    shutil.rmtree(Path(ws.path).parent)


@pytest.mark.variant("a race: a file written after the first look was deleted with the checkout")
def test_review_preserves_ignored_file_created_during_head_check(db, repo, review, monkeypatch, capsys):
    (Path(repo) / ".git" / "info" / "exclude").write_text(".late\n")
    real_head = git.head

    def head(path):
        if review.seen.get("ws") and str(path) == review.seen["ws"].path:
            (Path(path) / ".late").write_text("keep")
            (Path(path).parent / "probes" / "result.txt").write_text("keep")
        return real_head(path)

    monkeypatch.setattr(git, "head", head)
    assert review("approve").approved
    ws, listed, present = _left_behind(db, repo, review.seen)
    assert ws is not None and listed and present
    scratch = Path(ws.path).parent
    try:
        assert (Path(ws.path) / ".late").read_text() == "keep"
        assert (scratch / "probes" / "result.txt").read_text() == "keep"
        assert str(scratch / "probes") in capsys.readouterr().err
    finally:
        git.run(["worktree", "remove", "--force", ws.path], repo)
        shutil.rmtree(scratch)


def _left_behind(db, repo, seen):
    """What of the review is still there: its workspace record, git's worktree entry, its folder."""
    ws = seen["ws"]
    listed = {Path(entry["worktree"]) for entry in git.list_worktrees(repo)}
    return db.get_workspace(ws.id), Path(ws.path) in listed, os.path.exists(ws.path)


@pytest.mark.parametrize("profile, approved", [
    pytest.param("review.gpt", False,
                 marks=pytest.mark.variant("a Codex reviewer's findings come back as a negative verdict")),
    pytest.param("review.gemini", True, marks=pytest.mark.variant("an agy reviewer goes through the same path")),
    pytest.param("review.opencode", True,
                 marks=pytest.mark.variant("an OpenCode reviewer goes through the same path")),
    pytest.param("review.qwen3-coder", True,
                 marks=pytest.mark.variant("a native local reviewer goes through the same path")),
])
def test_review_runs_the_configured_reviewer_on_the_pinned_head_and_cleans_up(db, repo, review, tmp_path,
                                                                              monkeypatch, profile, approved):
    from brindle import local_setup

    stub = tmp_path / "agent-cli"     # never run: the fake reviewer stands in for it
    stub.write_text("")
    stub.chmod(0o755)
    for name in ("BRINDLE_CODEX_BIN", "BRINDLE_AGY_BIN", "BRINDLE_OPENCODE_BIN"):
        monkeypatch.setenv(name, str(stub))
    monkeypatch.setattr(local_setup, "memory_problem", lambda p: None)   # the local model fits
    config = Path(repo) / ".brindle" / "config.local.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"review_profile": profile}))
    local = _change(repo, "local-only")
    # Another worktree whose folder is away for now: its record isn't the review's to drop.
    away = tmp_path / "away"
    git.run(["-c", f"core.hooksPath={tmp_path / 'no-hooks'}", "worktree", "add", "-q", "--detach", str(away)], repo)
    shutil.rmtree(away)

    ran = tmp_path / "hook-ran"
    before = ran.read_bytes() if ran.exists() else b""
    verdict = review("approve" if approved else "published")

    assert bool(verdict.approved) is approved
    seen = review.seen
    assert seen["profile"] == profile
    assert review.pin.head_sha in seen["prompt"] and review.pin.base_sha in seen["prompt"]
    assert "on-pr" in seen["changed"]      # against the pinned base, though main is past the head
    assert "on-pr" in seen["files"] and "local-only" not in seen["files"]
    assert ".claude" not in seen["files"] and ".codex" not in seen["files"]
    for name in ("CLAUDE.md", "AGENTS.override.md", "AGENTS.md"):
        assert name in seen["changed"] and name not in seen["files"]
    if not approved:
        assert "Retain archived rows" in seen["prompt"]
    assert verdict.summary.endswith("saw " + " ".join(seen["files"]))
    assert (ran.read_bytes() if ran.exists() else b"") == before
    assert git.head(repo) == local
    assert _left_behind(db, repo, seen) == (None, False, False)
    assert {Path(w["worktree"]) for w in git.list_worktrees(repo)} == {Path(repo), away}


def test_large_pr_test_inventory_fits_the_codex_launch(repo, review, tmp_path, monkeypatch):
    stub = tmp_path / "codex"
    stub.write_text("")
    stub.chmod(0o755)
    monkeypatch.setenv("BRINDLE_CODEX_BIN", str(stub))
    config = Path(repo) / ".brindle" / "config.local.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text(json.dumps({"review_profile": "review.gpt", "review_sizing": True}))
    for i in range(89):
        (Path(repo) / f"changed-{i}.txt").write_text("change\n")
    git.run(["add", "changed-*"], repo)
    rows = ",\n".join(repr(f"{i:05d}-" + "é" * 46) for i in range(1500))
    head = _change(repo, "tests/test_bulk.py",
                   f"import pytest\n@pytest.mark.parametrize('value', [\n{rows}\n])\n"
                   "def test_bulk(value): pass\n\ndef test_after_all_rows(): pass\n")
    fake_spawn = agents.spawn

    def build_launch(db, ws, profile, *, prompt, **kw):
        reviewer = Agent("large-review", ws.id, profile, "codex", None, "review", "starting",
                         "", None, time.time(), review_sha=head)
        launch_profile = agents._profile_for(db, reviewer, ws)
        argv = providers.get_provider("codex").command(
            providers.LaunchContext(reviewer.id, launch_profile, prompt, cwd=ws.path, mode="review"))
        _, script = tmux._short(tmux.scrubbed(argv, ["LAUNCHER_ONLY"]), {"REVIEW_ENV": "ready"})
        command = shlex.split(Path(script).read_text(encoding="utf-8").split("exec ", 1)[1])
        # The script avoids tmux's command limit but still passes the prompt as
        # a single argument, subject to OS limits (128 KiB on typical Linux).
        prompt_bytes = len(os.fsencode(command[-1]))
        assert prompt_bytes < 128 * 1024
        # On Windows, past its command line's limit, the prompt is in the file the command names.
        sent = "".join(Path(p).read_text(encoding="utf-8") for p in providers.task_files(argv)) or command[-1]
        assert "tests/test_bulk.py::test_bulk" in sent
        diff = next(part for part in sent.split("`")
                    if part.startswith("git diff ") and part.endswith(" -- tests"))
        assert "+def test_after_all_rows()" in git.out(shlex.split(diff)[1:], ws.path)
        return fake_spawn(db, ws, profile, prompt=prompt, **kw)

    monkeypatch.setattr(agents, "spawn", build_launch)
    assert review("approve", head=head).approved


@pytest.mark.variant("A successful review with retained probes must allow another review of the same commits")
def test_review_scratch_probe_leaves_pinned_checkout_pristine(db, repo, review, monkeypatch, capsys):
    fake_spawn = agents.spawn
    probes = []

    def run_probe(db, ws, profile, *, prompt, **kw):
        tree = Path(ws.path)
        directory = next((Path(part) for part in prompt.split("`")
                          if part.startswith(str(tree.parent) + os.sep)), None)
        assert directory is not None and not directory.is_relative_to(tree)
        probe = directory / "result.txt"
        probe.write_text((tree / "on-pr").read_text())
        probes.append(probe)
        assert git.head(tree) == review.pin.head_sha
        assert not git.dirty_files(tree)
        assert not pr_review._ignored_files(tree)
        if len(probes) == 2:
            probe.unlink()
        return fake_spawn(db, ws, profile, prompt=prompt, **kw)

    monkeypatch.setattr(agents, "spawn", run_probe)
    assert review("approve").approved
    assert _left_behind(db, repo, review.seen) == (None, False, False)
    retained_probe, = probes
    assert retained_probe.read_text() == "on-pr"
    assert str(retained_probe.parent) in capsys.readouterr().err

    assert review("approve").approved
    assert _left_behind(db, repo, review.seen) == (None, False, False)
    assert not probes[1].parent.parent.exists()
    assert retained_probe.is_file()
    shutil.rmtree(retained_probe.parent.parent)


def test_incomplete_review_reports_retained_probe(db, repo, review, monkeypatch):
    from test_merge_order import add

    add(db, workspaces.adopt_root(db, str(repo)), "boss", "interactive", "supervisor")
    db.update_agent("boss", headless=1)
    monkeypatch.setattr(spawn, "orphan", lambda argv: pr_review.deliver(db, *argv[-2:]) or 0)
    review.seen["mode"] = "silent"

    def leave_probe(*args):
        (Path(review.seen["ws"].path).parent / "probes" / "result.txt").write_text("partial")

    monkeypatch.setattr(agents, "wait_for_result", leave_probe)
    pr_review.launch("boss", review.pin)
    scratch = Path(review.seen["ws"].path).parent
    try:
        assert _left_behind(db, repo, review.seen) == (None, False, False)
        assert (scratch / "probes" / "result.txt").is_file()
        assert str(scratch / "probes") in db.pop_pending("boss").body
    finally:
        shutil.rmtree(scratch)


def test_retained_probe_scratch_reported_after_tree_removal(db, repo, review, monkeypatch, capsys):
    fake_spawn = agents.spawn

    def leave_file(db, ws, *args, **kw):
        (Path(ws.path).parent / "result.txt").write_text("keep")
        return fake_spawn(db, ws, *args, **kw)

    monkeypatch.setattr(agents, "spawn", leave_file)
    assert review("approve").approved
    scratch = Path(review.seen["ws"].path).parent
    try:
        assert _left_behind(db, repo, review.seen) == (None, False, False)
        assert (scratch / "result.txt").is_file()
        assert str(scratch) in capsys.readouterr().err
    finally:
        shutil.rmtree(scratch)


@pytest.mark.parametrize("mode", ["silent", "edits", pytest.param("crash", marks=pytest.mark.variant(
    "A failed pane launch must mask the credential in its exception before reporting it"))])
def test_review_fails_closed_without_a_verdict_for_the_untouched_head(db, repo, review, mode):
    with pytest.raises(RuntimeError, match="^Review incomplete") as raised:
        review(mode)
    assert SECRET not in str(raised.value)
    if mode == "edits":
        ws = review.seen["ws"]
        assert _left_behind(db, repo, review.seen) == (ws, True, True)
        assert (Path(ws.path) / "note.txt").read_text() == "x"
        git.run(["worktree", "remove", "--force", ws.path], repo)
        shutil.rmtree(Path(ws.path).parent)
        return
    assert _left_behind(db, repo, review.seen) == (None, False, False)


@pytest.mark.parametrize("change", [
    "attach",
    "shell",
    pytest.param("same-session", marks=pytest.mark.variant("An extra shell shares the session being killed")),
    "failed-inventory",
    pytest.param("edit", marks=pytest.mark.variant("A tracked edit after DB deletion requires a fresh status check")),
    pytest.param("ignored", marks=pytest.mark.variant("Git status omits ignored additions")),
    pytest.param("ignored-during-clean", marks=pytest.mark.variant(
        "An ignored file arriving after cleanup checks is left in the retained checkout")),
    pytest.param("interrupt", marks=pytest.mark.variant("Deletion commits before cleanup is interrupted")),
    pytest.param("excluded", marks=pytest.mark.variant("A recreated skip-worktree file can evade git status")),
])
def test_cleanup_preserves_late_use(db, repo, review, monkeypatch, change):
    real = pr_review._cleanup
    if change == "attach":
        pending = []
        monkeypatch.setattr(agents, "finish_review_later", lambda *ids: pending.append(ids))
        monkeypatch.setattr(agents, "close_later", lambda rid: agents.close_removed(db, rid))
    name = {"edit": "on-pr", "excluded": "AGENTS.md", "ignored": ".env"}.get(change)
    if change == "ignored":
        (Path(repo) / ".git/info/exclude").write_text(".env\n")
    if change == "ignored-during-clean":
        (Path(repo) / ".git/info/exclude").write_text(".pytest_cache/\n.late.env\n")

    def cleanup(*args):
        store, ws = args[:2]
        review.seen["owner"] = args[6]
        if change == "ignored-during-clean":
            real_run = git.run
            injected = False

            def create_ignored_during_clean(command, cwd, **kw):
                nonlocal injected
                if command[:2] == ["--literal-pathspecs", "clean"] and not injected:
                    (Path(cwd) / ".late.env").write_text("keep")
                    injected = True
                return real_run(command, cwd, **kw)

            monkeypatch.setattr(git, "run", create_ignored_during_clean)
        elif change == "attach":
            def alive(agent):
                monkeypatch.setattr(tmux, "session_attached", lambda name: name == ws.tmux_session)
                return True

            monkeypatch.setattr(pr_review, "_alive", alive)
            monkeypatch.setattr(agents, "_stop", lambda *_: pytest.fail("stopped attached reviewer"))
        elif change in ("shell", "same-session", "failed-inventory"):
            def open_shell(*args):
                if change == "failed-inventory":
                    real_tmux = tmux._tmux

                    def failed_listing(*cmd, **kw):
                        if tmux._INFO_FORMAT in cmd:
                            return SimpleNamespace(returncode=1, stdout="", stderr="lost server")
                        return real_tmux(*cmd, **kw)

                    monkeypatch.setattr(tmux, "session_panes", lambda name: [(42, ws.path)]
                                        if name == ws.tmux_session else [])
                    monkeypatch.setattr(tmux, "_tmux", failed_listing)
                    return
                if change == "same-session":
                    pane = tmux.PaneInfo("%other", 42, ws.path, "bash", False, "", 0)
                    session = tmux.SessionInfo(ws.tmux_session, False, 0, 0, None, [pane])
                    monkeypatch.setattr(tmux, "session_infos", lambda **kw: [session])
                    return
                monkeypatch.setattr(tmux, "list_sessions", lambda: [("other", False)])
                monkeypatch.setattr(tmux, "session_panes", lambda name: [(42, ws.path)] if name == "other" else [])

            monkeypatch.setattr(workspaces, "_rescue_sidebar", open_shell)
            monkeypatch.setattr(tmux, "kill_session", lambda *_: pytest.fail("killed session during use"))
        else:
            delete = store.delete_workspace

            def edit_after_delete(workspace_id, **kwargs):
                deleted = delete(workspace_id, **kwargs)
                if change == "interrupt":
                    raise RuntimeError("interrupted")
                (Path(ws.path) / name).write_text("keep")
                return deleted

            monkeypatch.setattr(store, "delete_workspace", edit_after_delete)
        return real(*args)

    monkeypatch.setattr(pr_review, "_cleanup", cleanup)
    verdict = review("ignored-cache" if change == "ignored-during-clean" else "approve")
    assert verdict.approved
    path = Path(review.seen["ws"].path)
    try:
        if change == "attach":
            # The detached verdict handler can start after cleanup refused to stop the reviewer.
            rid, ws_id = pending.pop()
            agents.finish_review(db, rid, ws_id)
            assert db.get_agent(rid) is not None
        record, listed, present = _left_behind(db, repo, review.seen)
        assert listed and present and review.seen["owner"].exists()
        if change == "ignored-during-clean":
            assert (path / ".late.env").read_text() == "keep"
        if name or change == "interrupt":
            assert record is None
            monkeypatch.setattr(pr_review, "_cleanup", real)
            assert review("approve").approved
            assert Path(review.seen["ws"].path) != path
            if name:
                assert (path / name).read_text() == "keep"
        else:
            assert record is not None
    finally:
        if path.exists():
            git.run(["worktree", "remove", "--force", str(path)], repo)
            shutil.rmtree(path.parent)


def _check_replay(review):
    original = review.seen["ws"]
    with pytest.raises(RuntimeError):
        review("approve")
    assert review.seen["ws"] == original


def _refuse(db_, agent):
    raise agents.AgentError("can't stop it")


@pytest.mark.parametrize("stop", [
    _refuse,
    pytest.param(lambda db_, agent: None, id="returns-but-still-running"),
])
def test_review_keeps_its_checkout_when_its_reviewer_cant_be_stopped(db, repo, review, monkeypatch, stop):
    def cleanup(*args):
        # From cleanup on, the reviewer is still running, and stopping it doesn't end it.
        monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
        monkeypatch.setattr(agents, "_stop", stop)
        return real(*args)

    real = pr_review._cleanup
    monkeypatch.setattr(pr_review, "_cleanup", cleanup)
    verdict = review("approve")
    assert verdict.approved
    _check_replay(review)
    record, listed, present = _left_behind(db, repo, review.seen)
    assert record is not None and listed and present
    monkeypatch.setattr(pr_review, "_cleanup", real)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    assert review("approve").approved
    git.run(["worktree", "remove", "--force", record.path], repo)
    shutil.rmtree(Path(record.path).parent)


@pytest.mark.variant("Checkout must exclude Brindle policy overrides and shadow executables in the project venv")
def test_review_trust_excludes_policy_and_command_path(review, repo):
    _change(repo, ".brindle/config.json", '{"permission_policy":"off"}')
    head = _change(repo, ".venv/bin/git")
    review("approve", head)
    assert {".brindle/config.json", ".venv/bin/git"} <= set(review.seen["changed"])
    assert not {".brindle", ".venv"}.intersection(review.seen["files"])


def test_review_stop_preserves_checkout_on_failed_probe(db, repo, review, monkeypatch):
    real = pr_review._cleanup

    def cleanup(*args):
        def unknown(*args, **kwargs):
            raise tmux.PanesUnknown("unavailable", {})

        monkeypatch.setattr(tmux, "list_panes", unknown)
        monkeypatch.setattr(tmux, "window_alive", lambda *args, **kwargs: False)
        return real(*args)

    monkeypatch.setattr(pr_review, "_cleanup", cleanup)
    verdict = review("approve")
    assert verdict.approved
    _check_replay(review)
    record, listed, present = _left_behind(db, repo, review.seen)
    assert record is not None and listed and present
    git.run(["worktree", "remove", "--force", record.path], repo)
    shutil.rmtree(Path(record.path).parent)


@pytest.mark.parametrize("replace_workspace", [
    True, pytest.param(False, marks=pytest.mark.variant("The same workspace can acquire a different reviewer")),
])
def test_review_leaves_replacement_alone_during_wait(db, repo, review, monkeypatch, replace_workspace):
    def replaced(db_, rid, *args):
        ws = review.seen["ws"]
        agent = db_.get_agent(rid)
        if replace_workspace:
            db_.delete_workspace(ws.id)
            db_.add_workspace(replace(ws, path=str(repo), created_at=ws.created_at + 1))
            db_.add_agent(agent)
        else:
            db_.delete_agent(rid)
            db_.add_agent(replace(agent, created_at=agent.created_at + 1, tmux_window="%other"))
        monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
        monkeypatch.setattr(agents, "_stop", lambda db_, a: pytest.fail("stopped replacement"))

    monkeypatch.setattr(agents, "wait_for_result", replaced)
    try:
        if replace_workspace:
            with pytest.raises(RuntimeError):
                review("approve")
        else:
            assert review("approve").approved
        ws = review.seen["ws"]
        assert db.get_workspace(ws.id).path == (str(repo) if replace_workspace else ws.path)
        assert len(db.list_agents(ws.id)) == 1
        assert _left_behind(db, repo, review.seen)[1:] == (True, True)
    finally:
        path = Path(review.seen["ws"].path)
        if path.exists():
            git.run(["worktree", "remove", "--force", str(path)], repo)
            shutil.rmtree(path.parent)


def test_unconfirmed_review_blocks_replay_until_the_launch_is_gone(db, repo, review, monkeypatch):
    gone = set()
    monkeypatch.setattr(tmux, "launch_pane_gone", lambda pane, launch, server: (pane, server) in gone)
    with pytest.raises(RuntimeError):
        review("unconfirmed")
    first = review.seen["ws"]
    try:
        _check_replay(review)
        assert _left_behind(db, repo, review.seen) == (first, True, True)
        gone.add(("%42", "review-server"))
        assert review("approve").approved
        assert review.seen["ws"].id != first.id
    finally:
        if Path(first.path).exists():
            git.run(["worktree", "remove", "--force", first.path], repo)
            shutil.rmtree(Path(first.path).parent)


def test_concurrent_review_leaves_the_first_reviewer_in_control(review, monkeypatch):
    wait = agents.wait_for_result

    def during_review(*args, **kwargs):
        monkeypatch.setattr(agents, "wait_for_result", wait)
        with pytest.raises(RuntimeError) as blocked:
            pr_review.run_reviewer(review.pin)
        assert isinstance(blocked.value.__cause__, BlockingIOError)
        return wait(*args, **kwargs)

    monkeypatch.setattr(agents, "wait_for_result", during_review)
    assert review("approve").approved
    first = review.seen["ws"]
    assert review("approve").approved
    assert review.seen["ws"].id != first.id
    assert review.seen["ws"].tmux_session != first.tmux_session


def test_review_cleans_up_when_interrupted_while_waiting(db, repo, review, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(agents, "wait_for_result", interrupted)
    with pytest.raises(KeyboardInterrupt):
        review("silent")
    assert _left_behind(db, repo, review.seen) == (None, False, False)


@pytest.mark.variant("A failed Git config read must not be treated as an absent hooks path")
def test_hooks_lookup_failure_stops_checkout(repo):
    (repo / ".git" / "config").write_text("[invalid")
    with pytest.raises(RuntimeError):
        pr_review._left_out(repo)


@pytest.mark.parametrize("hooks_path, link, completes", [
    (".", ".husky", False),        # the checkout itself: can't be left out
    pytest.param(" .husky/_", " .husky", True, marks=pytest.mark.variant(
        "leading whitespace is part of the tracked hooks symlink name")),
    pytest.param("", ".husky", False, marks=pytest.mark.variant(
        "an explicitly empty hooks path can run hooks from the checkout root")),
    pytest.param(".husky/_", ".husky", True, marks=pytest.mark.variant(
        "hooks under a tracked symlink to another tracked folder: only leaving out the top-level entry stops them")),
    pytest.param(".husky/_", ".HUSKY", True, marks=pytest.mark.variant(
        "the symlink tracked in another case, which a case-insensitive disk follows all the same")),
])
def test_review_never_runs_hooks_the_pr_supplies(repo, review, tmp_path, hooks_path, link, completes):
    git.run(["config", "--unset", "core.hooksPath"], repo)
    hook = f"#!/bin/sh\npwd -P >> '{tmp_path / 'hook-ran'}'\n"
    for name in ("post-index-change", "hooks-dir/_/post-index-change"):
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(hook)
        path.chmod(0o755)
    os.symlink("hooks-dir", Path(repo) / link)
    git.run(["add", "post-index-change", "hooks-dir", link], repo)
    git.run(["commit", "-qm", "hooks"], repo)
    git.run(["config", "core.hooksPath", hooks_path], repo)

    ran = tmp_path / "hook-ran"
    before = ran.read_bytes() if ran.exists() else b""
    if completes:
        assert review("approve", git.head(repo)).approved
        assert link not in review.seen["files"]
    else:
        with pytest.raises(RuntimeError, match="^Review incomplete"):
            review("approve", git.head(repo))
    assert (ran.read_bytes() if ran.exists() else b"") == before


@pytest.mark.variant("The shared air-gap gate must stop a hosted reviewer before launch")
def test_review_stops_before_a_reviewer_starts_when_the_shared_gate_refuses(review, monkeypatch):
    monkeypatch.setenv(airgap.ENV, "1")    # the variable, not a config: a config arms the whole process
    with pytest.raises(RuntimeError, match="^Review incomplete"):
        review("approve")
    assert "prompt" not in review.seen
