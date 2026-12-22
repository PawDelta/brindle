"""This repo's own gate (.brindle/config.json) runs on native Windows as on
POSIX: scripts/repo_check.py and scripts/windows_allowlist.py."""
import importlib.util
import json
import shlex
from pathlib import Path

import pytest

from brindle import build_caches, git, pidctl, spawn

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


def _and_chain(line: str) -> list[str]:
    """``line``'s commands, split at each ``&&`` outside double quotes: the one
    operator cmd.exe and /bin/sh both read as "then, if that passed"."""
    parts, cur, quoted, i = [], "", False, 0
    while i < len(line):
        if line[i] == '"':
            quoted = not quoted
        elif not quoted and line.startswith("&&", i):
            parts.append(cur)
            cur, i = "", i + 2
            continue
        cur += line[i]
        i += 1
    return [*parts, cur]


@pytest.mark.variant("a config edit, not code, is what breaks this: a check written for /bin/sh alone")
def test_every_config_line_means_the_same_to_cmd_and_sh(monkeypatch):
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")
    cfg = json.loads((ROOT / ".brindle" / "config.json").read_text(encoding="utf-8"))
    for line in [*cfg["checks"], *cfg["setup"]]:
        started = spawn.shell_line(line)
        program, flags, rest = started.partition(" /d /s /c ")
        assert flags and _windows_argv(program) == [r"C:\Windows\System32\cmd.exe"], started
        assert rest.startswith('"') and rest.endswith('"'), started
        inner = rest[1:-1]   # what /s leaves cmd to read
        for command in _and_chain(inner):
            assert _cmd_specials(command) == [], line
            assert _sh_specials(command) == [], line
            # a simple command, given the same words by cmd.exe's program and by /bin/sh
            assert _windows_argv(command) == shlex.split(command), line
    # and setup stays a form brindle clones node_modules for instead of installing
    assert all(build_caches._install_dir(line, ROOT) for line in cfg["setup"])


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


def test_app_e2e_installs_playwrights_chromium_only_where_it_is_missing(tmp_path, monkeypatch):
    shell, chromium = tmp_path / "chromium_headless_shell-1", tmp_path / "chromium-1"
    shell.mkdir()
    out = "".join(f"Browser\n  Install location:    {p}\n  Download url:        https://x/y.zip\n\n" for p in (chromium, shell))
    monkeypatch.setattr(repo_check.subprocess, "run", lambda *a, **k: repo_check.subprocess.CompletedProcess(a, 0, out, ""))
    assert repo_check._browser_missing()        # one of the two is not there: install
    chromium.mkdir()
    assert not repo_check._browser_missing()    # both there: no download


@pytest.mark.parametrize("command, runner, flag", [
    ("app-unit", "vitest", "--maxWorkers"),
    pytest.param("app-e2e", "playwright", "--workers",
                 marks=pytest.mark.variant("Playwright uses a different CLI worker flag from Vitest")),
])
def test_check_cpu_share_reaches_app_runner(monkeypatch, command, runner, flag):
    monkeypatch.delenv("BRINDLE_BASE_BRANCH", raising=False)
    monkeypatch.setenv("BRINDLE_NO_BROWSER", "1")
    monkeypatch.setenv("BRINDLE_CHECK_CPUS", "3")
    seen = []

    def run(argv, **kwargs):
        if argv[1] == runner:
            seen.append(runner)
            if f"{flag}=3" not in argv:
                return repo_check.subprocess.CompletedProcess(argv, 1)
        return repo_check.subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(repo_check.subprocess, "run", run)

    assert repo_check.main([command]) == 0
    assert seen == [runner]


def test_windows_pytest_leaves_out_what_the_known_failures_list_names(tmp_path, monkeypatch, capsys):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_plugin_listed.py").write_text("def test_runs(): pass\ndef test_fails_here(): pass\n")
    (tests / "test_plugin_unlisted.py").write_text("import module_windows_lacks\n")
    (tests / "windows_known_failures.txt").write_text(
        "# a comment\ntests/test_plugin_listed.py::test_fails_here fails\n"
        "tests/test_plugin_unlisted.py file-does-not-import\n")
    monkeypatch.setattr(allowlist, "WINDOWS", True)
    # the whole suite, the files a scoped check names, and a scoped check naming none that runs here
    for paths, runs in (([tests], True), ([tests / "test_plugin_unlisted.py", tests / "test_plugin_listed.py"], True),
                        ([tests / "test_plugin_unlisted.py"], False)):
        status = pytest.main([*map(str, paths), "--collect-only", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                              "--import-mode=importlib", f"--rootdir={tmp_path}"], plugins=[allowlist])
        assert status == 0
        out = capsys.readouterr().out
        assert ("tests/test_plugin_listed.py::test_runs" in out) is runs
        assert "test_fails_here" not in out
