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


def _bypass(rule, path, home=None, *, id):
    """A row: one spelling of a denied file that got past the deny."""
    return pytest.param(rule, path, home, id=id, marks=pytest.mark.variant(f"bypass: the {id} spelling of a path"))


@pytest.mark.parametrize("rule, path, home", [
    _bypass(Rule("read", "protected/**", "glob", "deny"), r"C:\repo\protected\x.py", id="relative-glob-backslashes"),
    _bypass(Rule("read", r"C:\repo\Secret.txt", "exact", "deny"), r"c:\REPO\secret.TXT", id="case"),
    _bypass(Rule("read", "C:/repo/secrets/**", "glob", "deny"), r"C:\repo\secrets\k", id="mixed-slashes"),
    _bypass(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), r"\\?\C:\repo\protected\x.py",
            id="long-path-prefix"),
    _bypass(Rule("read", r"\\server\share\secret\*", "glob", "deny"), r"\\?\UNC\server\share\secret\x",
            id="long-unc-prefix"),
    _bypass(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), r"C:\repo\protected\x.py::$DATA",
            id="default-stream"),
    _bypass(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), "C:\\repo\\protected\\x.py. ",
            id="trailing-dot-space"),
    _bypass(Rule("read", r"C:\repo\protected\x.py", "exact", "deny"), "/c/repo/protected/x.py", id="git-bash-drive"),
    _bypass(Rule("read", "/secret", "prefix", "deny"), r"D:\secret\key", id="rooted-rule-any-drive"),
    _bypass(_seeded("d-ssh"), r"C:\Users\me\.ssh\id_rsa", id="ssh-under-userprofile"),
    # ~/.ssh/id_rsa as a provider's Read hands it over: expanded by os.path.expanduser, slashes mixed.
    _bypass(_seeded("d-ssh"), "C:\\Users\\me/.ssh/id_rsa", id="ssh-tilde-mixed-separators"),
    _bypass(_seeded("d-aws"), r"D:\home\.aws\credentials", r"D:\home", id="aws-under-git-bash-home"),
    _bypass(_seeded("d-env"), r"C:\repo\.ENV", id="env-case"),
    _bypass(_seeded("d-ssh"), r"\\localhost\c$\Users\me\.ssh\id_rsa", id="admin-share"),
])
def test_a_deny_holds_on_every_windows_spelling(windows, rule, path, home):
    if home:
        windows.setenv("HOME", home)
    assert permissions.rule_matches(rule, _read(path))


def test_an_allow_never_matches_a_spelling_it_cannot_place(windows):
    """/c/x may be C:\\x or \\c\\x on the current drive: no path allow meets it,
    and a device path, which names no drive, is asked about whatever allows."""
    allow = Rule("read", "C:/repo/**", "glob", "allow")
    assert permissions.rule_matches(allow, _read(r"C:\repo\x.py"))
    assert not permissions.rule_matches(allow, _read("/c/repo/x.py"))
    device = _read(r"\\?\GLOBALROOT\Device\HarddiskVolume3\Users\me\.ssh\id_rsa")
    assert permissions.decide(device, rules=[Rule("read", "*", "glob", "allow")], unmatched="allow").decision == "ask"


@pytest.mark.parametrize("command, prints", [
    pytest.param("cat /proc/self/environ", True, id="git-bash-proc",
                 marks=pytest.mark.variant("bypass: Git Bash's /proc, read as a path on the current drive")),
    pytest.param("dd < $'/proc/self/environ'", True, id="git-bash-proc-redirect",
                 marks=pytest.mark.variant("bypass: a redirection's name joined to the drive")),
    pytest.param("cat /root/.aws/credentials", True, id="git-bash-root-home",
                 marks=pytest.mark.variant("bypass: Git Bash's own root home, not the current drive's")),
    pytest.param("cat D:/home/.aws/credentials", True, id="under-home-not-userprofile",
                 marks=pytest.mark.variant("bypass: a store under $HOME where %USERPROFILE% is elsewhere")),
    pytest.param("cat '//127.0.0.1/c$/Users/me/.ssh/id_rsa'", True, id="admin-share",
                 marks=pytest.mark.variant("bypass: a drive's admin share named in a shell word")),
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


@pytest.mark.parametrize("command", [pytest.param(
    "rm -rf C:/Windows", marks=pytest.mark.variant("bypass: a drive's top folder, as rm -rf /usr is")), pytest.param(
    "rm -rf /c/Users/", marks=pytest.mark.variant("Git Bash's spelling of a drive must not escape the rule"))])
def test_a_recursive_rm_of_a_drives_top_folder_is_destructive(windows, command):
    """As rm -rf /usr is: a folder at a drive's top, as Windows or Git Bash spells it."""
    assert permissions.destructive_rm(command)


def test_scope_globs_on_windows_paths(windows):
    """A relative scope glob is about the worktree: C:/etc/x.md is outside it."""
    assert not guardrails.in_scope("C:/etc/x.md", ["*.md"])
    assert guardrails.in_scope("SRC/api/x.py", ["src/api/**"])
    profile = types.SimpleNamespace(write_scope=["*.md"], read_scope=["**"])
    assert guardrails.tool_denial(profile, "Write", {"file_path": r"C:\etc\x.md"}, r"C:\repo")
    assert guardrails.tool_denial(profile, "Glob", {"pattern": r"C:\Users\*"}, r"C:\repo")
