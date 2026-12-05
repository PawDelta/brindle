"""Permission rules hold on Windows spellings of a path, on any host.

The ``windows`` fixture has the permission modules see Windows: ``ntpath``
for ``os.path``, %USERPROFILE% as Python's home, and ``paths.windows()``
true. Each row is one way a Windows spelling once got past a rule."""

import ntpath
import os
import types

import pytest

from brindle import guardrails, paths, permissions, pidctl
from brindle.permissions import Request, Rule


class _WindowsOs(types.ModuleType):
    """``os`` as a module sees it on Windows: ntpath's paths, the rest the host's."""

    def __init__(self):
        super().__init__("os")
        self.path, self.sep, self.altsep = ntpath, "\\", "/"

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(paths, "windows", lambda: True)
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    for module in (permissions, guardrails):
        monkeypatch.setattr(module, "os", _WindowsOs())
    monkeypatch.setenv("USERPROFILE", r"C:\Users\me")
    monkeypatch.setenv("HOME", r"C:\Users\me")
    return monkeypatch


def _read(path, root=r"C:\repo"):
    return Request("claude", "read", "Read", root, root, root, path=path)


def _seeded(rule_id):
    return next(r for r in permissions.CREDENTIAL_DENIES if r.id == rule_id)


@pytest.mark.parametrize("rule, path, home", [
    pytest.param(Rule("read", "protected/**", "glob", "deny"), r"C:\repo\protected\x.py", None,
                 id="relative-glob-backslashes"),
    pytest.param(Rule("read", r"C:\repo\Secret.txt", "exact", "deny"), r"c:\REPO\secret.TXT", None, id="case"),
    pytest.param(Rule("read", "C:/repo/secrets/**", "glob", "deny"), r"C:\repo\secrets\k", None, id="mixed-slashes"),
    pytest.param(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), r"\\?\C:\repo\protected\x.py", None,
                 id="long-path-prefix"),
    pytest.param(Rule("read", r"\\server\share\secret\*", "glob", "deny"), r"\\?\UNC\server\share\secret\x", None,
                 id="long-unc-prefix"),
    pytest.param(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), r"C:\repo\protected\x.py::$DATA", None,
                 id="default-stream"),
    pytest.param(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), "C:\\repo\\protected\\x.py. ", None,
                 id="trailing-dot-space"),
    pytest.param(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), "/c/repo/protected/x.py", None,
                 id="git-bash-drive"),
    pytest.param(Rule("read", "/secret", "prefix", "deny"), r"D:\secret\key", None, id="rooted-rule-any-drive"),
    pytest.param(_seeded("d-ssh"), r"C:\Users\me\.ssh\id_rsa", None, id="ssh-under-userprofile"),
    pytest.param(_seeded("d-aws"), r"D:\home\.aws\credentials", r"D:\home", id="aws-under-git-bash-home"),
    pytest.param(_seeded("d-env"), r"C:\repo\.ENV", None, id="env-case"),
])
def test_a_deny_holds_on_every_windows_spelling(windows, rule, path, home):
    if home:
        windows.setenv("HOME", home)
    assert permissions.rule_matches(rule, _read(path))


def test_an_allow_never_matches_a_spelling_it_cannot_place(windows):
    """/c/x may be C:\\x or \\c\\x on the current drive: no path allow meets it."""
    allow = Rule("read", "C:/repo/**", "glob", "allow")
    assert permissions.rule_matches(allow, _read(r"C:\repo\x.py"))
    assert not permissions.rule_matches(allow, _read("/c/repo/x.py"))


@pytest.mark.parametrize("command, prints", [
    pytest.param("cat /proc/self/environ", True, id="git-bash-proc"),
    pytest.param("cat /root/.aws/credentials", True, id="git-bash-root-home"),
    pytest.param("cat D:/home/.aws/credentials", True, id="under-home-not-userprofile"),
    pytest.param(r'grep -rln "~/.ssh\|~/.aws" docs', False, id="prose-no-windows-name-has-a-bar"),
])
def test_credential_stores_in_windows_shell_words(windows, command, prints):
    windows.setenv("HOME", r"D:\home")
    req = Request("claude", "bash", "Bash", r"C:\repo", r"C:\repo", r"C:\repo", command=command)
    assert permissions.prints_credentials(req) == prints


def test_an_unquoted_backslash_path_is_decided_as_both_commands(windows):
    """bash drops each backslash (C:Usersme.ssh...), a Windows program reads the
    path: the stricter reading stands."""
    permissions.apply_preset("autonomous")
    for command in (r"cat C:\Users\me\.ssh\id_rsa", r"rm -rf C:\Users\me"):
        req = Request("claude", "bash", "Bash", r"C:\repo", r"C:\repo", r"C:\repo", command=command)
        assert permissions.decide(req).decision == "deny", command


def test_scope_globs_on_windows_paths(windows):
    """A relative scope glob is about the worktree: C:/etc/x.md is outside it."""
    assert not guardrails.in_scope("C:/etc/x.md", ["*.md"])
    assert guardrails.in_scope("SRC/api/x.py", ["src/api/**"])
    profile = types.SimpleNamespace(write_scope=["*.md"], read_scope=["**"])
    assert guardrails.tool_denial(profile, "Write", {"file_path": r"C:\etc\x.md"}, r"C:\repo")
    assert guardrails.tool_denial(profile, "Glob", {"pattern": r"C:\Users\*"}, r"C:\repo")
