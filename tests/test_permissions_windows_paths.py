"""Permission rules hold on Windows spellings of a path, on any host.

The ``windows`` fixture has the permission modules see Windows: ``ntpath``
for ``os.path``, %USERPROFILE% as Python's home, and ``paths.windows()``
true. Each row is one way a Windows spelling once got past a rule."""

import ntpath
import os
import types

import pytest

from brindle import guardrails, paths, permission_grants, permissions, pidctl
from brindle.permissions import Request, Rule, SavedAction


class _WindowsPath(types.ModuleType):
    """ntpath as it behaves on Windows: realpath refuses a device path, as
    GetFinalPathNameByHandle does ("the handle is invalid")."""

    def __init__(self):
        super().__init__("ntpath")

    def __getattr__(self, name):
        return getattr(ntpath, name)

    @staticmethod
    def realpath(path, **kwargs):
        if "globalroot" in os.fspath(path).casefold():
            raise OSError(6, "The handle is invalid", path)
        return ntpath.realpath(path, **kwargs)


class _WindowsOs(types.ModuleType):
    """``os`` as a module sees it on Windows: ntpath's paths, the rest the host's."""

    def __init__(self):
        super().__init__("os")
        self.path, self.sep, self.altsep = _WindowsPath(), "\\", "/"

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(paths, "windows", lambda: True)
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    for module in (permissions, guardrails, permission_grants):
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
    _bypass(_seeded("d-ssh"), r"\??\C:\Users\me\.ssh\id_rsa", id="nt-prefix"),
    _bypass(Rule("read", r"?:\secret\*", "glob", "deny"), r"C:\secret\key", id="wildcard-drive-pattern"),
    _bypass(Rule("read", r"[cd]:\secret\*", "glob", "deny"), r"D:\secret\key", id="class-drive-pattern"),
    _bypass(_seeded("d-aws"), r"D:\home\.aws\credentials", r"D:\home", id="aws-under-git-bash-home"),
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


@pytest.mark.variant("bypass: a device path's ask once came before the rules, downgrading a deny")
def test_a_deny_of_a_device_path_stands(windows):
    """What can't be placed is never allowed, and never less than denied where a rule denies it."""
    device = _read(r"\\?\GLOBALROOT\Device\HarddiskVolume3\notes.txt")
    assert permissions.decide(device, rules=[Rule("read", "*", "glob", "deny")], unmatched="allow").decision == "deny"


def test_a_once_approval_settles_both_readings_and_is_spent_once(windows):
    """An unquoted C:\\x is decided as bash and as Windows read it: the person's
    approval of the command covers both, and its one use goes on the call that runs."""
    req = Request("claude", "bash", "Bash", r"C:\repo", r"C:\repo", r"C:\repo", command=r"mytool C:\repo\in.txt")
    assert permissions.decide(req, rules=[], unmatched="ask").decision == "ask"
    permissions.save_once(req)
    assert permissions.decide(req, rules=[], unmatched="ask", spend=True).decision == "allow"
    assert permissions.decide(req, rules=[], unmatched="ask", spend=True).decision == "ask"     # its use went
    permissions.save_once(req)
    deny = Rule("bash", "mytool C:/repo/*", "glob", "deny")
    assert permissions.decide(req, rules=[deny], unmatched="ask", spend=True).decision == "deny"   # a deny wins
    # Allowed as bash reads it, asked as Windows does: the once approval settles the ask, and is spent.
    ask = Rule("bash", "mytool C:/repo/*", "glob", "ask")
    assert permissions.decide(req, rules=[ask], unmatched="allow", spend=True).decision == "allow"
    assert permissions.decide(req, rules=[ask], unmatched="allow", spend=True).decision == "ask"


@pytest.mark.variant("bypass: a lasting grant settled the bash reading and so dropped the Windows reading's ask")
def test_a_lasting_grant_never_crosses_to_the_other_reading(windows):
    req = Request("claude", "bash", "Bash", r"C:\repo", r"C:\repo", r"C:\repo", command=r"mytool C:\secret\k")
    everything = SavedAction("g1", "bash", "*", "allow", scope="general", level="general")
    ask = Rule("bash", "mytool C:/secret/*", "glob", "ask", limits={"life": "once"})   # no lasting grant settles it
    assert permissions.decide(req, rules=[ask], unmatched="ask", saved=[everything]).decision == "ask"


@pytest.mark.parametrize("command", [
    pytest.param("cat /root/.aws/credentials",
                 marks=pytest.mark.variant("bypass: a rooted word beside a UNC folder had no drive to strip")),
    pytest.param("cat /proc/self/environ", marks=pytest.mark.variant("Git Bash's /proc beside a UNC folder")),
    pytest.param("cat /home/other/.ssh/id_rsa", marks=pytest.mark.variant("another home beside a UNC folder")),
])
def test_a_rooted_store_is_seen_from_a_unc_folder(windows, command):
    """Joined to \\\\server\\share\\repo a rooted word has no drive to strip."""
    root = r"\\server\share\repo"
    assert permissions.prints_credentials(Request("claude", "bash", "Bash", root, root, root, command=command))


@pytest.mark.variant("bypass: realpath raised on a device path, and the failed hook said nothing")
@pytest.mark.parametrize("kind, tool", [("read", "Read"), ("write", "Write"), ("edit", "Edit")])
def test_a_device_path_never_breaks_the_default_rules(windows, kind, tool):
    """Windows resolves no device path; every rule that resolves one must still answer, and never allow."""
    permissions.apply_preset("standard")
    req = Request("claude", kind, tool, r"C:\repo", r"C:\repo", r"C:\repo",
                  path=r"\\?\GLOBALROOT\Device\HarddiskVolume3\repo\x.py")
    assert permissions.decide(req).decision != "allow"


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
    pytest.param(r"cat '\??\C:\Users\me\.ssh\id_rsa'", True, id="nt-prefix",
                 marks=pytest.mark.variant("bypass: the NT object manager's \\??\\ prefix")),
    pytest.param(r'grep -rln "~/.ssh\|~/.aws" docs', False, id="prose-no-windows-name-has-a-bar"),
])
def test_credential_stores_in_windows_shell_words(windows, command, prints):
    windows.setenv("HOME", r"D:\home")
    req = Request("claude", "bash", "Bash", r"C:\repo", r"C:\repo", r"C:\repo", command=command)
    assert permissions.prints_credentials(req) == prints


@pytest.mark.variant("bypass: bash drops an unquoted backslash, so the as-written reading alone misses the store")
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


@pytest.mark.parametrize("path, denied", [
    pytest.param(r"\\?\C:\repo\src\x.py", True,      # outside the *.md scope, though relpath can't compare the two
                 marks=pytest.mark.variant("bypass: relpath raised on \\\\?\\, and the failed hook said nothing")),
    pytest.param(r"\\?\C:\repo\notes.md", False, marks=pytest.mark.variant("the in-scope side of the same path")),
    pytest.param(r"\\?\GLOBALROOT\Device\HarddiskVolume3\x.md", True,
                 marks=pytest.mark.variant("Windows resolves no device path: the check must not raise")),
])
def test_a_prefixed_path_meets_the_write_scope(windows, path, denied):
    profile = types.SimpleNamespace(write_scope=["*.md"], read_scope=["**"])
    assert bool(guardrails.tool_denial(profile, "Write", {"file_path": path}, r"C:\repo")) == denied


@pytest.mark.parametrize("path, changeable", [
    pytest.param(r"C:\work\LIB", False,         # another repo's root, in another case: never removed
                 marks=pytest.mark.variant("bypass: rm -rf of a nested repo's root spelled in another case")),
    pytest.param(r"\\?\C:\work\lib\.git\hooks\x", False,   # a prefixed path: relpath can't compare it to C:\work
                 marks=pytest.mark.variant("bypass: relpath raised on a \\\\?\\ path inside a repo")),
    pytest.param(r"C:\Work\lib\src\x.py", True, marks=pytest.mark.variant("inside a repo, in another case")),
])
def test_a_change_never_reaches_a_repo_root_in_another_spelling(windows, path, changeable):
    assert permission_grants._changeable(path, [r"C:\work", r"C:\work\lib"]) == changeable


@pytest.mark.parametrize("on_windows, path, root", [
    pytest.param(True, "C:\\repo\\", r"C:\repo", marks=pytest.mark.variant("a root with a trailing slash read as inside itself")),
    pytest.param(False, "/repo/", "/repo", marks=pytest.mark.variant("POSIX's own branch")),
])
def test_a_folder_is_not_below_itself(request, on_windows, path, root):
    if on_windows:
        request.getfixturevalue("windows")
    assert paths.below(path, root) is None
