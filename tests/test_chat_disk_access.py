import json
import tomllib

import pytest

from brindle import attachments, chat_cache, chat_storage, config, permissions, providers
from brindle.native.tools import Toolbox, core_tools
from brindle.profiles import load_profile
from brindle.service.errors import ServiceError


@pytest.mark.parametrize("policy", [
    pytest.param("on", marks=pytest.mark.variant("the policy's own deny list must include chat storage, not only credentials")),
    pytest.param("off", marks=pytest.mark.variant("the permission switch must not remove the chat storage denies")),
    pytest.param("unreadable", marks=pytest.mark.variant("a failed policy lookup must not remove the chat storage denies")),
])
def test_provider_launch_denies_chat_storage(db, repo, monkeypatch, policy):
    if policy == "unreadable":
        broken = repo / ".brindle" / "config.local.json"
        broken.parent.mkdir(exist_ok=True)
        broken.write_text("{")
        with pytest.raises(ValueError):
            config.load_repo_config(str(repo))
    else:
        config.set_local(str(repo), "permission_policy", policy)
    monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [])
    job = providers.job_provider_sandbox_policy("claude", str(repo))
    for mode in ("assign", "interactive"):
        ctx = providers.LaunchContext("abc", load_profile("developer"), "go", cwd=str(repo), mode=mode)
        flags = providers._codex_sandbox(ctx)
        table = next(flag for flag in flags if ".filesystem=" in flag)
        filesystem = tomllib.loads(table)["permissions"][providers.CODEX_PROFILE]["filesystem"]
        argv = providers.ClaudeCode().command(ctx)
        settings = json.loads(argv[argv.index("--settings") + 1])
        for path in chat_storage.denied_paths():
            assert path in job.read_denies and path in job.write_denies
            for field in ("denyRead", "denyWrite"):
                assert path in settings["sandbox"]["filesystem"][field]
            assert filesystem.get(path) == "deny"
            for tool in ("Read", "Edit"):
                for suffix in ("", "/**"):
                    assert f"{tool}({providers._rule_path(path)}{suffix})" in settings["permissions"]["deny"]

    # The denies above are there before chat is; a sandbox that would drop them is refused once it is.
    chat_cache.set_person(db, "org", "on_since", 1.0)
    monkeypatch.setattr(providers, "_codex_layers", lambda cwd: [("config.toml", {"sandbox_mode": "read-only"})])
    with pytest.raises(providers.CodexSandboxRefused):
        providers._codex_sandbox(ctx)


def _unsent(db):
    db.conn.execute("INSERT INTO plan_outbox (owner, doc, client_id, tail, payload, kind) "
                    "VALUES ('u', 'org/conv', 'c', '/messages', '{}', 'chat')")


def _cached_file(db):
    cached = chat_cache.files_dir("org", "conv") / "report.txt"
    cached.parent.mkdir(parents=True)
    cached.write_text("private")


def _chat_on(db):
    chat_cache.set_person(db, "org", "on_since", 1.0)


def _intent_after_leaving(db):
    """An accept the server never settled: leaving the organization clears the cache, not this."""
    _chat_on(db)
    db.save_chat_intent("org", "u", "p1", {"attempt": "a", "confirmed": 0, "rule": {"text": "private"}})
    chat_cache.forget_org(db, "org")


def _session_row(db, column, value):
    db.conn.execute(f"INSERT INTO chat_sessions (root_id, {column}) VALUES ('r', ?)", (value,))


@pytest.mark.parametrize("state,command,denied", [
    pytest.param(None, "du -sh {db}", False,
                 marks=pytest.mark.variant("without Team chat the command is not chat storage's to refuse")),
    pytest.param(None, "cat {glob}", False,
                 marks=pytest.mark.variant("without Team chat an indirect name isn't refused either")),
    pytest.param(_chat_on, "du -sh {db}", True, marks=pytest.mark.variant("chat on for an account")),
    pytest.param(_chat_on, "cat {glob}", True, marks=pytest.mark.variant("an indirect name is refused with chat")),
    pytest.param(_unsent, "du -sh {db}", True,
                 marks=pytest.mark.variant("words left in the outbox after chat went off")),
    pytest.param(_cached_file, "du -sh {db}", True, marks=pytest.mark.variant("a cached file with no row left")),
    pytest.param(_intent_after_leaving, "du -sh {db}", True,
                 marks=pytest.mark.variant("a decision still owed after leaving the organization")),
    pytest.param(lambda db: db.conn.execute("INSERT INTO chat_log_heads VALUES ('r', 'org', 'u', 'd', 1)"),
                 "du -sh {db}", True, marks=pytest.mark.variant("a log head outlives sign-out")),
    pytest.param(lambda db: _session_row(db, "org", "org"), "du -sh {db}", True,
                 marks=pytest.mark.variant("a session offered to an organization")),
    pytest.param(lambda db: _session_row(db, "private", 1), "du -sh {db}", False,
                 marks=pytest.mark.variant("a local private switch is not Team chat state")),
    pytest.param(lambda db: config.db_path().write_bytes(b"not a database" * 100), "du -sh {db}", True,
                 marks=pytest.mark.variant("state that can't be read counts as in use")),
])
def test_shell_naming_the_database(db, state, command, denied):
    """Without Team chat a command naming brindle.db is the policy's to decide; with it, chat storage's."""
    path = str(config.db_path())
    req = permissions.Request("claude", "bash", "Bash", cwd="/", command=command.format(db=path, glob=path[:-1] + "?"))
    if state:
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        state(db)
    decision = permissions.decide(req, rules=[], unmatched="allow", saved=[])
    assert decision.decision == ("deny" if denied else "allow")
    if denied and "{db}" in command:
        assert decision == permissions.chat_storage_denial(req)     # not the credential stores' reason


def test_file_grants_cannot_authorize_chat_storage(brindle_home, tmp_path):
    cached = chat_cache.files_dir("org", "conv") / "report.txt"
    cached.parent.mkdir(parents=True)
    cached.write_text("private")
    alias = tmp_path / "report.txt"
    alias.hardlink_to(cached)
    ordinary = tmp_path / "example.txt"
    ordinary.touch()
    linked = tmp_path / "linked.txt"
    linked.hardlink_to(ordinary)

    def decision(kind, path):
        req = permissions.Request("claude", kind, kind.title(), path=str(path))
        grant = permissions.SavedAction("grant", kind, str(path), "allow")
        return permissions.decide(req, rules=[], unmatched="ask", saved=[grant]).decision

    assert decision("read", linked) == "allow"
    # In a linked worktree .git is a file. A nonexistent child has no inode to compare.
    (tmp_path / ".git").touch()
    assert decision("write", tmp_path / ".git" / "x-note") == "allow"
    assert decision("read", alias) == "deny"
    assert decision("edit", config.db_path()) == "deny"
    assert decision("write", str(config.db_path()) + "-wal") == "deny"

    def shell(command):
        req = permissions.Request("native", "bash", "Bash", cwd=str(tmp_path), command=command)
        grant = permissions.SavedAction("grant", "bash", command, "allow")
        return permissions.decide(req, rules=[], unmatched="ask", saved=[grant]).decision

    assert shell(f"cat {linked.name}") == "allow"
    assert shell(f"cat {alias.name}") == "deny"
    (tmp_path / "O'Brien.txt").hardlink_to(cached)
    assert shell("cat \"O'Brien.txt\"") == "deny"
    child = tmp_path / "data" / "child"
    child.mkdir(parents=True)
    (tmp_path / "link").symlink_to(child, target_is_directory=True)
    # Windows collapses link/.. before following the symlink. POSIX follows
    # link first. Create the hard link through the exact path the redirect uses.
    redirect = "link/../redirect.txt"
    target = tmp_path / redirect
    target.hardlink_to(cached)
    assert target.samefile(cached)
    assert shell(f"cat < {redirect}") == "deny"


def test_chat_cache_cannot_be_attached(brindle_home, repo):
    cached = chat_cache.files_dir("org", "conv") / "file.txt"
    cached.parent.mkdir(parents=True)
    cached.write_text("private")
    with pytest.raises(ServiceError) as refused:
        attachments.attach(str(repo), providers.PROVIDERS["claude"], {"path": str(cached)})
    assert refused.value.code == "forbidden"


def test_native_tools_filter_chat_aliases(brindle_home, tmp_path):
    cached = chat_cache.files_dir("org", "conv") / "file.txt"
    cached.parent.mkdir(parents=True)
    cached.write_text("private")
    root = tmp_path / "work"
    root.mkdir()
    (root / "alias.txt").hardlink_to(cached)
    tools = Toolbox().add(*core_tools(str(root)))
    assert "private" not in tools.call("Grep", {"pattern": "private"}).content
    assert tools.call("Read", {"path": "alias.txt"}).is_error
    assert tools.call("Edit", {"path": "alias.txt", "old_string": "private", "new_string": "x"}).is_error
    assert cached.read_text() == "private"
