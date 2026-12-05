"""This repo's own gate (.brindle/config.json) runs on native Windows as on
POSIX: scripts/repo_check.py and scripts/windows_allowlist.py."""
import importlib.util
import json
import shlex
from pathlib import Path

import pytest

from brindle import git, pidctl, spawn

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_{name}_under_test", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


repo_check = _load("repo_check")
allowlist = _load("windows_allowlist")


def _windows_argv(line: str) -> list[str]:
    """``line`` split as a Windows program's C runtime splits its command line."""
    args, cur, quoted, have, i = [], "", False, False, 0
    while i < len(line):
        c = line[i]
        if c == "\\":
            n = len(line[i:]) - len(line[i:].lstrip("\\"))
            if line[i + n:i + n + 1] == '"':
                cur += "\\" * (n // 2) + ('"' if n % 2 else "")
                i += n + (1 if n % 2 else 0)
            else:
                cur += "\\" * n
                i += n
            have = True
            continue
        if c == '"':
            quoted, have = not quoted, True
        elif c in " \t" and not quoted:
            if have:
                args.append(cur)
            cur, have = "", False
        else:
            cur, have = cur + c, True
        i += 1
    if have:
        args.append(cur)
    return args


def _cmd_specials(line: str) -> list[str]:
    """What cmd.exe acts on in ``line`` itself: its operators outside double
    quotes, and variable expansion anywhere."""
    found, quoted = [], False
    for c in line:
        if c == '"':
            quoted = not quoted
        elif c in "%!" or not quoted and c in "&|<>()^":
            found.append(c)
    return found


def _sh_specials(line: str) -> list[str]:
    """What /bin/sh acts on in ``line`` beyond splitting it into words:
    expansions and its operators outside quotes."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    return [t for t in lex if set(t) <= set("();<>|&")] + [c for c in "$`" if c in line]


@pytest.mark.variant("a config edit, not code, is what breaks this: a check written for /bin/sh alone")
def test_every_config_line_is_one_plain_command_for_cmd_and_sh(monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    cfg = json.loads((ROOT / ".brindle" / "config.json").read_text(encoding="utf-8"))
    for line in [*cfg["checks"], *cfg["setup"]]:
        started = spawn.shell_line(line)
        program, flags, rest = started.partition(" /d /s /c ")
        assert flags and _windows_argv(program) == [r"C:\Windows\System32\cmd.exe"], started
        assert rest.startswith('"') and rest.endswith('"'), started
        inner = rest[1:-1]   # what /s leaves cmd to read
        assert _cmd_specials(inner) == [], line
        assert _sh_specials(inner) == [], line
        # one simple command, given the same words by cmd.exe's program and by /bin/sh
        assert _windows_argv(inner) == shlex.split(inner), line


def test_app_checks_skip_only_when_the_base_leaves_their_paths_unchanged(tmp_path):
    def commit(message):
        git.run(["add", "-A"], tmp_path)
        git.run(["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message], tmp_path)

    git.run(["init", "-q", "-b", "main"], tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "a.ts").write_text("1\n")
    (tmp_path / "README").write_text("x\n")
    commit("base")
    base = git.run(["rev-parse", "HEAD"], tmp_path).stdout.strip()
    (tmp_path / "README").write_text("y\n")
    commit("docs only")
    assert repo_check.unchanged(["app"], base, cwd=tmp_path)
    assert not repo_check.unchanged(["app"], "", cwd=tmp_path)            # no base: run it
    assert not repo_check.unchanged(["app"], "no-such-ref", cwd=tmp_path)  # git can't diff: run it
    (tmp_path / "app" / "a.ts").write_text("2\n")
    commit("app change")
    assert not repo_check.unchanged(["app"], base, cwd=tmp_path)


def test_windows_pytest_collects_only_the_allowlisted_test_files(tmp_path, monkeypatch, capsys):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_plugin_listed.py").write_text("def test_runs(): pass\n")
    (tests / "test_plugin_unlisted.py").write_text("import module_windows_lacks\n")
    (tests / "test_plugin_needs_psmux.py").write_text("import module_windows_lacks\n")
    (tests / "windows_allowlist.txt").write_text(
        "# only lines starting tests/\ntests/test_plugin_listed.py\nneeds-psmux tests/test_plugin_needs_psmux.py\n")
    monkeypatch.setattr(allowlist, "WINDOWS", True)
    # the whole suite, the files a scoped check names, and a scoped check naming none that runs here
    for paths, runs in (([tests], True), ([tests / "test_plugin_unlisted.py", tests / "test_plugin_listed.py"], True),
                        ([tests / "test_plugin_unlisted.py"], False)):
        status = pytest.main([*map(str, paths), "--collect-only", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                              "--import-mode=importlib", f"--rootdir={tmp_path}"], plugins=[allowlist])
        assert status == 0
        assert ("tests/test_plugin_listed.py::test_runs" in capsys.readouterr().out) is runs
