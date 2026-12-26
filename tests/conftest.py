import contextvars
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from brindle import duration_rerun
from brindle.db import DB

# Native Windows has no tmux, /bin/sh or user ids: the fixtures leave out what needs them.
_WINDOWS = sys.platform == "win32"


def full_text(db, agent_id, body):
    """A supervisor is pushed a one-line pointer; this gives the full message it names."""
    from brindle import agents

    marker = "read_messages(message_id="
    if marker not in body:
        return body
    return agents.full_message(db, agent_id, int(body.rsplit(marker, 1)[1].rstrip(")")))


def run_scenario(request, scenario, params=None):
    """Run one row of a scenario table: ``scenario``'s arguments come from
    ``params`` where named there, otherwise from the fixtures of that name."""
    import inspect

    params = params or {}
    return scenario(**{n: params[n] if n in params else request.getfixturevalue(n)
                       for n in inspect.signature(scenario).parameters})


def _windows_sh() -> str | None:
    """A POSIX sh on Windows: one on PATH, else the one Git for Windows ships
    beside its git (brindle needs Git for Windows there, sh or not on PATH)."""
    found = shutil.which("sh")
    if found:
        return found
    git = shutil.which("git")
    for parent in Path(git).resolve().parents if git else ():
        for rel in ("bin/sh.exe", "usr/bin/sh.exe"):
            if (parent / rel).is_file():
                return str(parent / rel)
    return None


_SH = [_windows_sh()] if _WINDOWS else []


def _sh_line(cmd: str):
    """``cmd`` as ``sh`` runs it: the platform shell is sh, except on Windows
    (cmd.exe), where the line goes to sh itself with each Windows path in it
    written with forward slashes, which sh leaves alone and git reads."""
    if not _WINDOWS:
        return cmd
    if not _SH[0]:
        pytest.skip("no POSIX sh (Git for Windows) for a test's shell line")
    return [_SH[0], "-c", re.sub(r"\b[A-Za-z]:\\[^\s'\"&|;<>()]*", lambda m: m[0].replace("\\", "/"), cmd)]


def sh(cmd: str, cwd: Path) -> str:
    return subprocess.run(
        _sh_line(cmd), shell=not _WINDOWS, cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


# A stand-in agent CLI that says it is a Claude Code new enough for brindle on
# Windows (providers.ClaudeCode._require_exec_hooks), and the script of one.
_STUB_VERSION = "2.1.999 (Claude Code)"
_ANSWER_VERSION = f"import sys\nif sys.argv[1:] == ['--version']:\n    print({_STUB_VERSION!r})\n    sys.exit(0)\n"


def _windows_program(path: Path, script: str) -> Path:
    """``path`` with ``.exe``, a program that runs ``script`` (Python) with
    this interpreter. Windows starts it the way it starts claude.exe: no
    cmd.exe in between, which a .cmd needs and which would re-read its
    arguments. It is pip's script launcher, from the pip wheel every Python
    keeps for ensurepip, with the script after it as distlib's ScriptMaker
    writes one (the launcher runs this file, a zip with __main__.py, with
    the Python its #! line names). Without that wheel: a .cmd, which only
    answers ``--version`` (with no argument of the caller's in its line)."""
    import ensurepip
    import io
    import platform
    import zipfile

    wheel = next(Path(ensurepip.__file__).parent.glob("_bundled/pip-*.whl"), None)
    if wheel is None:
        cmd = path.with_suffix(".cmd")
        cmd.write_text(f"@echo {_STUB_VERSION}\n")
        return cmd
    name = "t64-arm.exe" if platform.machine().lower() in ("arm64", "aarch64") else "t64.exe"
    with zipfile.ZipFile(wheel) as zf:
        launcher = zf.read(f"pip/_vendor/distlib/{name}")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("__main__.py", script)
    python = f'"{sys.executable}"' if " " in sys.executable else sys.executable
    exe = path.with_suffix(".exe")
    exe.write_bytes(launcher + f"#!{python}\r\n".encode() + archive.getvalue())
    return exe


def _spellings(path) -> tuple[str, str, str]:
    """The ways git may have written ``path`` in its records: with each
    backslash doubled (.git/config quotes them), as given, and with forward
    slashes (gitdir files, and sh lines on Windows). All one on POSIX."""
    text = os.fspath(path)
    return text.replace("\\", "\\\\"), text, text.replace("\\", "/")


def rewrite_git_paths(files, olds, new) -> None:
    """In each of git's ``files`` (a config, a ``gitdir``, a worktree's ``.git``
    file), every spelling of each of ``olds`` made ``new``, spelled alike."""
    olds = [olds] if isinstance(olds, (str, os.PathLike)) else olds
    pairs = dict.fromkeys(pair for old in olds for pair in zip(_spellings(old), _spellings(new)))
    for f in files:
        text = before = Path(f).read_text(encoding="utf-8")
        for spelling, replacement in pairs:
            text = text.replace(spelling, replacement)
        if text == before:
            continue
        # "r+", not "w": Git for Windows marks a worktree's .git file hidden,
        # and Windows refuses to open a hidden file with "w".
        with open(f, "r+", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.truncate()


def _reap_dead_test_servers() -> None:
    """Servers (and socket files) of earlier runs that died before their
    teardown, e.g. killed by a command timeout."""
    from brindle import procs, tmux

    for name in tmux.other_servers("brindle-test-"):
        m = re.fullmatch(r"brindle-test-(\d+)(?:[-.].*)?", name)
        if m and not procs.alive(int(m.group(1))):
            tmux.reap_server(name)


def _socket_names() -> set[str]:
    from brindle import tmux

    try:
        return {p.name for p in tmux.socket_dir().iterdir()}
    except OSError:
        return set()


# Every socket seen in tmux's socket directory so far: at the start of the
# run, then after each test. A test's leftovers are what is new since.
_KNOWN_SOCKETS: set[str] = set()


def _reap_run_leftovers(known: set[str]) -> list[str]:
    """Stop and remove the tmux servers and sockets a test left behind: any
    ``brindle-*`` socket that wasn't there before and is dead, or is a test
    server's (``brindle-test-*`` of a run that is over, ``brindle-e2e-*``).
    A live server of another kind (a demo recording's, say) and another
    run's live ``brindle-test-<pid>`` are left alone. Returns the names."""
    from brindle import procs, tmux

    found = []
    for name in sorted(_socket_names() - known):
        if not name.startswith("brindle-"):
            continue
        # A test server is named after the pytest process that made it
        # (``brindle-test-<pid>``, ``-other``, tmux's ``.lock`` file while it
        # starts, ``brindle-e2e-<what>-<pid>``). Another live run's is never ours to
        # reap, or to warn about: concurrent runs (brindle workers) share the
        # socket directory, and these appear there at any moment.
        m = (re.fullmatch(r"brindle-test-(\d+)(?:[-.].*)?", name)
             or re.fullmatch(r"brindle-e2e-.*-(\d+)", name))
        if m and int(m.group(1)) != os.getpid() and procs.alive(int(m.group(1))):
            continue
        try:
            listening = tmux.server_homes(name) is not None
        except tmux.TmuxError:
            continue  # not answering: nothing to be done with it from here
        if not listening and not tmux.abandoned(name):
            continue  # running, but this process can't reach it (a sandbox): not dead
        if listening and not name.startswith(("brindle-test-", "brindle-e2e-")):
            continue
        try:
            tmux.reap_server(name)
        except tmux.TmuxError:
            continue
        found.append(name)
    return found


# The tmux server socket of the test running now (see test_tmux_server).
_TEST_SERVER: list[str] = []
_TEST_COUNT = [0]
_REAL_RUN = subprocess.run
_TMUX_PATH: list[str | None] = []
# Starts the running test's tmux server (and keeper) if it isn't yet.
_START_TEST_SERVER: list = []


def _tmux_path() -> str | None:
    """The machine's tmux, looked up once per run (a test that fakes it
    missing, or narrows PATH, does so after this is decided)."""
    from brindle import tmux

    if not _TMUX_PATH:
        _TMUX_PATH.append(None if _WINDOWS else shutil.which(tmux._bin()))
    return _TMUX_PATH[0]


# Routing, cloud, identity and credential-selection variables that brindle reads
# from the environment. An agent launched by brindle inherits some of them
# (BRINDLE_CLOUD_ROUTE="" among them) and a developer's shell may carry any, so
# a test starts without them and sets the ones it needs itself. BRINDLE_HOME,
# BRINDLE_TMUX_SOCKET and the rest a test's own fixtures set are left to those.
AMBIENT_BRINDLE_ENV = (
    # provider routing and the provider binaries / policies
    "BRINDLE_CLOUD_ROUTE", "BRINDLE_CLAUDE_BIN", "BRINDLE_CODEX_BIN", "BRINDLE_AGY_BIN",
    "BRINDLE_OPENCODE_BIN", "BRINDLE_OPENCODE_POLICY", "BRINDLE_CLAUDE_MANAGED_SETTINGS",
    "BRINDLE_AIRGAP",
    "BRINDLE_SESSION_DAYS",
    # cloud (CI and company login)
    "BRINDLE_CI_PREVIEW_CLOUDS", "BRINDLE_AWS_ID_TOKEN", "BRINDLE_GCP_ID_TOKEN",
    "BRINDLE_AZURE_ID_TOKEN", "BRINDLE_ID_TOKEN", "BRINDLE_GITLAB_TOKEN",
    # credential selection and the Pro account
    "BRINDLE_PRO_TOKEN", "BRINDLE_PRO_DEV", "BRINDLE_PRO_BASE_URL",
    "BRINDLE_PRO_CREDENTIAL_STORE", "BRINDLE_CODEX_AUTH",
    # identity of the agent (and its workspace) that launched this run
    "BRINDLE_AGENT_ID", "BRINDLE_WORKSPACE_ID", "BRINDLE_WORKSPACE_NAME",
    "BRINDLE_WORKSPACE_PATH", "BRINDLE_ROOT_PATH", "BRINDLE_BRANCH", "BRINDLE_BASE_BRANCH",
    # the suite run over ssh (a VM, a remote machine): brindle opens no browser for a remote terminal
    "SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT",
)


@pytest.fixture(autouse=True)
def ambient_brindle_env(monkeypatch):
    """Every test starts without the routing, cloud, identity and credential
    variables of the shell or agent that runs the suite (AMBIENT_BRINDLE_ENV);
    tests that need one set it themselves. brindle_home requests this fixture,
    so it runs first and its own overrides (the credential store, managed
    settings) are set after the cleanup, not wiped by it."""
    for name in AMBIENT_BRINDLE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def home_moves_userprofile(monkeypatch):
    """On Windows, Path.home() reads USERPROFILE, not HOME: a test's
    ``monkeypatch.setenv("HOME", ...)`` (or delenv) moves USERPROFILE with it,
    so the fake home is the one the code under test finds."""
    if not _WINDOWS:
        return
    setenv, delenv = monkeypatch.setenv, monkeypatch.delenv

    def setenv_home(name, value, prepend=None):
        setenv(name, value, prepend)
        if name == "HOME":
            setenv("USERPROFILE", value)

    def delenv_home(name, raising=True):
        delenv(name, raising)
        if name == "HOME":
            delenv("USERPROFILE", raising=False)

    monkeypatch.setenv, monkeypatch.delenv = setenv_home, delenv_home


@pytest.fixture(autouse=True)
def no_login_shell(monkeypatch):
    """No test runs the person's login shell (brindle.login_shell_env, at a
    daemon's start), and none sees what another read: a test that needs a
    shell gives ``read`` or ``load`` its own runner."""
    from brindle import login_shell_env

    def no_shell(argv, **kw):
        raise OSError("no login shell in tests")

    monkeypatch.setattr(login_shell_env, "_run", no_shell)
    monkeypatch.setattr(login_shell_env, "_values", {})
    monkeypatch.setattr(login_shell_env, "_opt_outs", {})
    monkeypatch.setattr(login_shell_env, "_opt_outs_read", False)
    monkeypatch.setattr(login_shell_env, "_loading", None)
    monkeypatch.setattr(login_shell_env, "_reader", False)


@pytest.fixture
def real_process_scan():
    """Opts a test out of ``process_scan``: it runs the real ``procs.cwds``
    (against a fake /proc or lsof of its own)."""


@pytest.fixture(autouse=True)
def process_scan(request, monkeypatch):
    """``procs.cwds`` without the host's processes: just this one, in its
    folder, plus whatever the test adds to the dict returned (pid -> folder).
    The real scan reads every process of this user on the machine, so a
    removal or cleanup test would depend on what else runs there (a CI
    runner's ``systemd --user``, a developer's dev server). Tests of the scan
    itself ask for ``real_process_scan``."""
    from brindle import procs

    added: dict[int, str] = {}
    if "real_process_scan" not in request.fixturenames:
        monkeypatch.setattr(procs, "cwds", lambda ignore=(): {os.getpid(): os.getcwd(), **added})
    return added


@pytest.fixture(autouse=True)
def process_table(monkeypatch):
    """``procs.table``, ``lineage`` and ``windows_table`` list no process. The
    real reads list every process on the machine: on Windows a PowerShell call
    that a loaded CI runner may not answer in time, so a removal keeps the
    worktree and the test fails. Returns the real ones, for
    ``real_process_table``."""
    from brindle import procs

    real = {name: getattr(procs, name) for name in ("table", "lineage", "windows_table")}
    for name in real:
        monkeypatch.setattr(procs, name, lambda: {})
    return real


@pytest.fixture
def real_process_table(process_table, monkeypatch):
    """Opts a test out of ``process_table``: it stops or looks for processes it
    started, or fakes what the real read is made from (``ps``, /proc,
    PowerShell's list)."""
    from brindle import procs

    for name, real in process_table.items():
        monkeypatch.setattr(procs, name, real)


@pytest.fixture(autouse=True)
def _own_rotation_hook(monkeypatch):
    """``lifecycle.serve`` sets ``auth.on_rotation`` for the process; the next test doesn't inherit it."""
    from brindle.pro import auth
    monkeypatch.setattr(auth, "on_rotation", auth.on_rotation)


@pytest.fixture(autouse=True)
def _fresh_google_token_cache():
    """The Google token-expiry cache is process-wide; a test never inherits one."""
    from brindle import cloud_login
    cloud_login._google_expiry_cache.clear()
    yield
    cloud_login._google_expiry_cache.clear()


@pytest.fixture(autouse=True)
def _fresh_library_reads():
    """The daemon's kept Library scopes and last listings are process-wide; a test never inherits them."""
    from brindle.daemon import routes_actions, routes_read
    routes_actions.forget_docs_scopes()
    routes_read.forget_listings()
    yield
    routes_actions.forget_docs_scopes()
    routes_read.forget_listings()


@pytest.fixture(autouse=True)
def install_as_the_test_found_it(monkeypatch):
    """brindle's install as it is when the test starts, not when its worker imported
    brindle. Its stamp (upgrade._stamp) takes in the source folder's ctime, which any
    file made, renamed or removed there moves: a merge or an editor's save in the
    checkout while the suite runs. With the worker's stamp, every later test would
    take that for an upgrade: the daemon's watch stops at its first pass, MCP tools
    and launches refuse. Tests of an upgrade set ``upgrade.install`` themselves."""
    from brindle import upgrade

    monkeypatch.setattr(upgrade, "install", upgrade.InstallWatch())


@pytest.fixture(autouse=True)
def test_tmux_server(monkeypatch):
    """Each test gets its own tmux server (``brindle-test-<pid>-<n>``), not
    one shared by every test on the worker. A detached helper an earlier test
    started (``_launch-health``, ``_warm-checks``, ...) keeps that test's
    BRINDLE_TMUX_SOCKET, so it can only reach that test's dead server, never
    the one a later test is using. A keeper session also prevents closing the
    last test-owned session from taking down the server before new-window
    (#199). The teardown hook reaps the server after all fixtures finish.

    The server starts lazily, with the keeper, just before this process's
    first tmux command that could start it: most tests never touch tmux, and
    starting and reaping a server is most of an empty test's overhead. A
    brindle child process the test starts brings it up first too (see
    no_real_agent_cli)."""
    from brindle import tmux

    _TEST_COUNT[0] += 1
    name = f"brindle-test-{os.getpid()}-{_TEST_COUNT[0]}"
    _TEST_SERVER[:] = [name]
    monkeypatch.setenv("BRINDLE_TMUX_SOCKET", name)
    real_start = tmux._start
    binary = _tmux_path()
    started: list[bool] = [] if binary else [False]

    def keeper() -> None:
        if not started:
            started.append(True)
            # Use a plain shell and no user config so the keeper stays alive
            # independently of the agent panes and the user's tmux settings.
            # The real subprocess.run: a test faking tmux's runs sees only its own.
            _REAL_RUN([binary, "-u", "-L", name, "-f", os.devnull, "new-session", "-d", "-s",
                       "brindle-test-keeper", "/bin/sh"], capture_output=True)

    def start(base, args, input=None, **kwargs):
        if (not started and base[-2:] == ["-L", name] and not tmux._is_read(args)
                and args[:1] != ("kill-server",)):
            keeper()
        return real_start(base, args, input, **kwargs)

    monkeypatch.setattr(tmux, "_start", start)
    _START_TEST_SERVER[:] = [keeper]


@pytest.fixture(autouse=True)
def nobody_typing(monkeypatch):
    """No person pressed a key in any agent's pane lately (tmux.pane_input):
    a fake agent's pane is on the default server, which tests never ask."""
    from brindle import tmux

    monkeypatch.setattr(tmux, "pane_input", lambda *a, **k: None, raising=False)


@pytest.fixture(scope="session", autouse=True)
def private_tmux_server():
    """Run every test's tmux sessions on a private server, so parallel test
    runs (e.g. two brindle workers testing at once) can't collide. Nothing of
    it survives the run: a watchdog stops the server and removes its socket
    once this process is gone, even if it was killed before teardown."""
    import os

    from brindle import tmux

    if _WINDOWS:     # no tmux: no server to make, reap or watch
        yield
        return
    _reap_dead_test_servers()
    _KNOWN_SOCKETS.update(_socket_names())
    old = os.environ.get("BRINDLE_TMUX_SOCKET")
    name = f"brindle-test-{os.getpid()}"
    os.environ["BRINDLE_TMUX_SOCKET"] = name
    watchdog = subprocess.Popen(
        ["/bin/sh", "-c",
         'while kill -0 "$1" 2>/dev/null; do sleep 1; done; '
         'for s in "$3" "$3"-* "$3".*; do tmux -L "${s##*/}" kill-server 2>/dev/null; rm -f "$s"; done',
         "brindle-test-watchdog", str(os.getpid()), name, str(tmux.socket_dir() / name)],
        start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    yield
    try:
        tmux.kill_server()
    except tmux.TmuxError:
        pass
    watchdog.kill()
    watchdog.wait()
    if old is None:
        os.environ.pop("BRINDLE_TMUX_SOCKET", None)
    else:
        os.environ["BRINDLE_TMUX_SOCKET"] = old


# Every test in these files is a brindle CI test, except the refusal, fail-closed and
# secret-hygiene ones (@pytest.mark.brindle_ci_guard); tests elsewhere carry @pytest.mark.brindle_ci.
_BRINDLE_CI_FILES = re.compile(r"(^|/)(test_ci_[^/]*|e2e/test_ci|test_deploy_templates)\.py$")


def pytest_collection_modifyitems(config, items):
    """brindle CI's tests run only with BRINDLE_CI_TESTS=1; otherwise they are
    deselected, whatever -m the run passes. The guards always run: the
    commands stay callable, so their refusals must hold."""
    for item in items:
        if (_BRINDLE_CI_FILES.search(item.nodeid.split("::", 1)[0])
                and not item.get_closest_marker("brindle_ci_guard")):
            item.add_marker(pytest.mark.brindle_ci)
    if os.environ.get("BRINDLE_CI_TESTS") != "1":
        skipped = [item for item in items if item.get_closest_marker("brindle_ci")]
        if skipped:
            config.hook.pytest_deselected(items=skipped)
            items[:] = [item for item in items if not item.get_closest_marker("brindle_ci")]
    if _DURATION_RUN["rerun"] is not None:
        # brindle's duration rerun: exactly the over-limit tests it named.
        keep, rest = duration_rerun.split(items, duration_rerun.load_ids(_DURATION_RUN["rerun"]))
        if rest:
            config.hook.pytest_deselected(items=rest)
        items[:] = keep


# A test's call phase must finish within BRINDLE_TEST_DURATION_LIMIT seconds
# (default 10; 0 turns the guard off) unless it is marked
# @pytest.mark.slow("why"). Slow tests are what make the suite take hours.
# brindle's own check runs (brindle.duration_rerun) name a report file and, for
# its one rerun of a run that failed only on durations, the tests to run.
_SLOW_TESTS: list[tuple[str, float]] = []
_DURATION_RUN: dict[str, str | None] = {"report": None, "rerun": None}
_RERUN_TESTS: dict[str, list] = {}


@contextmanager
def fresh_duration_state():
    """Run a test's fake pytest session against its own duration state, and put
    this real session's back before the test's own report is logged: else the
    real session would lose its report and its over-limit tests."""
    global _SLOW_TESTS, _RERUN_TESTS, _DURATION_RUN
    saved = _SLOW_TESTS, _RERUN_TESTS, _DURATION_RUN
    _SLOW_TESTS, _RERUN_TESTS, _DURATION_RUN = [], {}, {"report": None, "rerun": None}
    try:
        yield
    finally:
        _SLOW_TESTS, _RERUN_TESTS, _DURATION_RUN = saved


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config):
    """Take brindle's duration-rerun settings out of the environment, so the
    suite's own pytest runs don't inherit them, and run a rerun without xdist."""
    _DURATION_RUN["report"] = os.environ.pop(duration_rerun.REPORT_ENV, None)
    _DURATION_RUN["rerun"] = os.environ.pop(duration_rerun.RERUN_ENV, None)
    if _DURATION_RUN["rerun"] is not None and hasattr(config.option, "numprocesses"):
        config.option.numprocesses = 0   # xdist then runs nothing in parallel


def _duration_limit() -> float:
    return float(os.environ.get("BRINDLE_TEST_DURATION_LIMIT", "10"))


def _over_limit(report, limit: float) -> bool:
    return (limit > 0 and report.when == "call" and report.passed
            and report.duration > limit and "slow" not in report.keywords)


def pytest_runtest_logreport(report):
    if _over_limit(report, _duration_limit()):
        _SLOW_TESTS.append((report.nodeid, report.duration))
    if _DURATION_RUN["rerun"] is not None:
        duration_rerun.record(_RERUN_TESTS, report)


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput"):
        return
    limit = _duration_limit()
    if _DURATION_RUN["report"] is not None:
        duration_rerun.write_session(
            _DURATION_RUN["report"], limit=limit, status=int(session.exitstatus), over=_SLOW_TESTS,
            tests=_RERUN_TESTS if _DURATION_RUN["rerun"] is not None else None)
    if not _SLOW_TESTS:
        return
    lines = [f"{nodeid}: {secs:.1f}s" for nodeid, secs in sorted(_SLOW_TESTS, key=lambda t: -t[1])]
    session.config.get_terminal_writer().line(
        f"\n{len(lines)} test(s) ran longer than {limit:g}s: make them faster "
        "(fakes, DB rows, a fake clock) or mark them @pytest.mark.slow(\"why\"):\n  "
        + "\n  ".join(lines), red=True)
    if session.exitstatus == 0:
        session.exitstatus = 1


def _reap_own_psmux_servers() -> None:
    """On Windows, stop the psmux server the test that just ended ran its
    panes on (its ``brindle-test-<pid>-<n>``): psmux runs a server process per
    session, plus a ``__warm__`` spare, and kill-server ends them and their
    panes. Left running, a file's tests pile up servers and stand-in panes
    until it ends. Only a name this process made, and only while ~/.psmux
    still has files for it (its spare's count), read again just before."""
    from brindle import tmux

    prefix = f"brindle-test-{os.getpid()}-"
    while _TEST_SERVER:
        name = _TEST_SERVER.pop()
        if not name.startswith(prefix):
            continue
        try:
            if any(server == name for server, _, _ in tmux.DIALECT.server_files()):
                tmux.reap_server(name)
        except (OSError, tmux.TmuxError):
            pass


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Each test's sessions end with it, so none outlive the test that made
    them (or leak into the next one), and a private server or socket a test
    made and forgot is stopped and removed, with a warning naming the test.
    Runs after every fixture's teardown, so a test's monkeypatching (of
    subprocess, say) is undone by then."""
    from brindle import tmux

    yield
    _START_TEST_SERVER.clear()
    if _WINDOWS:
        _reap_own_psmux_servers()
        return
    while _TEST_SERVER:
        name = _TEST_SERVER.pop()
        # Most tests never start their server (it starts lazily): no socket,
        # nothing to stop, and no tmux run to find that out.
        if not (tmux.socket_dir() / name).exists():
            continue
        try:
            tmux.reap_server(name)
        except tmux.TmuxError:
            pass
    leaked = _reap_run_leftovers(_KNOWN_SOCKETS)
    if leaked:
        item.warn(pytest.PytestWarning(
            f"{item.nodeid} left tmux server(s) or socket(s) behind, now removed: {', '.join(leaked)}"))
    _KNOWN_SOCKETS.update(_socket_names())


@pytest.fixture(autouse=True)
def no_first_code_graph(monkeypatch):
    """Where graphify is installed, a test's repo with no graph would start a real
    first build (and agents' prompts would differ by whether it finished). Tests of
    the first build ask for the first_code_graph fixture."""
    from brindle import codemap

    monkeypatch.setattr(codemap, "_first_build_ready", lambda repo_root: False)


@pytest.fixture
def first_code_graph(monkeypatch):
    from brindle import codemap

    monkeypatch.setattr(codemap, "_first_build_ready", _REAL_FIRST_BUILD_READY)


def _real_first_build_ready():
    from brindle import codemap

    return codemap._first_build_ready


_REAL_FIRST_BUILD_READY = _real_first_build_ready()


@pytest.fixture(autouse=True)
def no_real_agent_cli(tmp_path, monkeypatch, _claude_stub_dir):
    """A test must never start the real claude/codex, in a tmux pane (it would
    outlive the run as an orphan) or as a subprocess: any process launch whose
    argv names one that doesn't resolve under the test's tmp_path raises. A test
    that needs a live agent pane uses the fake_agent_cli fixture. The one
    exception is asking claude_installed's stand-in its version, which brindle
    does before every launch on Windows."""
    from brindle import providers, tmux

    # A test's env must not point at a real binary unless it sets that itself.
    monkeypatch.delenv("BRINDLE_CLAUDE_BIN", raising=False)
    monkeypatch.delenv("BRINDLE_CODEX_BIN", raising=False)
    root = tmp_path.resolve()
    installed = _claude_stub_dir.resolve()

    def executable(argv):
        """The program an argv runs, past env's -u VAR, KEY=VAL and --."""
        i = 0
        if argv and os.path.basename(argv[0]) == "env":
            i = 1
            while i < len(argv):
                if argv[i] == "-u":
                    i += 2
                elif argv[i] == "--" or "=" in argv[i]:
                    i += 1
                else:
                    break
        return argv[i] if i < len(argv) else ""

    def refuse(exe, argv):
        found = Path(shutil.which(exe) or exe).resolve()
        if found.parent == installed and exe in argv and argv[argv.index(exe) + 1:] == ["--version"]:
            return
        if not found.is_relative_to(root):
            raise AssertionError(
                f"{os.environ.get('PYTEST_CURRENT_TEST')} would launch the real {exe!r}: {argv[:6]}; "
                "use the fake_agent_cli fixture")

    def check(args):
        argv = [os.fspath(a) for a in ([args] if isinstance(args, (str, os.PathLike)) else args)]
        exe = executable(argv)
        overrides = (os.environ.get("BRINDLE_CLAUDE_BIN"), os.environ.get("BRINDLE_CODEX_BIN"))
        program = os.path.basename(exe)
        if _WINDOWS:     # claude.exe, codex.cmd
            program = os.path.splitext(program)[0].lower()
        if program in ("claude", "codex") or exe in overrides:
            refuse(exe, argv)
        # The headless runner is a child process that resolves the binary itself.
        # Only the binary of the provider the launch uses matters: a test that
        # fakes one provider's leaves the other's unused.
        if "_headless" in argv:
            i = argv.index("_headless") + 1
            agent = None
            try:
                from brindle.db import DB
                agent = DB().get_agent(argv[i]) if i < len(argv) else None
            except Exception:
                pass  # no such database: assume either provider
            by_provider = {"claude": (os.environ.get("BRINDLE_CLAUDE_BIN"), providers.claude_binary),
                           "codex": (os.environ.get("BRINDLE_CODEX_BIN"), providers.codex_binary)}
            used = [by_provider[agent.provider]] if agent and agent.provider in by_provider \
                else list(by_provider.values())
            binaries = [override for override, _ in used if override] or [find() for _, find in used]
            for binary in binaries:
                refuse(binary, argv)

    real_init, real_window = subprocess.Popen.__init__, tmux.new_window

    def guarded_init(self, args, *a, **kw):
        check(args)
        # A brindle child (the CLI, a detached helper) that may use tmux finds
        # the test's server already up, keeper and all (see test_tmux_server);
        # brindle.tmux's own runs in this process start it themselves.
        if _START_TEST_SERVER and not isinstance(args, (str, os.PathLike)):
            argv = [os.fspath(x) for x in args[:5]]
            if argv and (os.path.basename(executable(argv)) == "brindle" or "brindle" in argv):
                _START_TEST_SERVER[0]()
        real_init(self, args, *a, **kw)

    # tmux windows run their command from a script, so its argv is checked here.
    def guarded_window(session, name, cwd, command, *a, **kw):
        check(command)
        return real_window(session, name, cwd, command, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)
    monkeypatch.setattr(tmux, "new_window", guarded_window)


@pytest.fixture
def fake_agent_cli(tmp_path, monkeypatch):
    """BRINDLE_CLAUDE_BIN and BRINDLE_CODEX_BIN point at a stub that draws an
    idle input box (Claude Code's, then Codex's) and sleeps, for tests that
    need an agent's pane to be live; the private tmux server's teardown kills
    it. Without the box each launch's after_launch waited out its 30 seconds,
    and tests that spawn twice took a minute. Echo is off so a pasted message
    doesn't read as a draft left in the box. On Windows it is a program
    (_windows_program) that also answers ``--version``, as brindle asks there
    before a launch."""
    stub = tmp_path / "agent-cli-stub"
    stub.write_text(encoding="utf-8", data="#!/bin/sh\nstty -echo 2>/dev/null\n"
                    "printf '❯ \\n? for shortcuts\\n› \\n  100%% context left\\n'\nexec sleep 600\n")
    stub.chmod(0o755)
    if _WINDOWS:
        # Echo needs no turning off there: the stub reads no input, so the console echoes none.
        stub = _windows_program(stub, _ANSWER_VERSION + (
            "import threading\nprint('\\u276f \\n? for shortcuts\\n\\u203a \\n  100% context left', flush=True)\n"
            "threading.Event().wait(600)\n"))
    monkeypatch.setenv("BRINDLE_CLAUDE_BIN", str(stub))
    monkeypatch.setenv("BRINDLE_CODEX_BIN", str(stub))


@pytest.fixture(autouse=True)
def no_reverse_dns(monkeypatch):
    """No reverse DNS lookups: http.server names every server it binds with
    socket.getfqdn(host), and on GitHub's macOS runners that lookup of
    127.0.0.1 waits ~35s for the resolver. A server keeps its address as its
    name instead."""
    monkeypatch.setattr(socket, "getfqdn", lambda name="": name or socket.gethostname())


@pytest.fixture(autouse=True)
def machine_has_room(monkeypatch):
    """Workers and check runs start at once, however loaded the machine
    running the tests is (spawn.no_room); a test that wants it busy sets
    spawn._load itself. No detached helper waits for room either, nor for
    disk (a test that wants it full sets disk.free_bytes): a task
    assign/handoff queued starts in-process when it replies, if there's room."""
    from brindle import check_share, disk, spawn, tasks

    def start_once(task_id: str) -> None:
        def start() -> None:
            db = DB()
            t = db.get_task(task_id)
            if t is not None:
                tasks.start_with_room_now(db, t)

        # Off the request's event loop, as the real helper process is.
        thread = threading.Thread(target=contextvars.copy_context().run, args=(start,))
        thread.start()
        thread.join()

    monkeypatch.setattr(disk, "free_bytes", lambda path: 1 << 50)
    # Keep the default check budget large enough to admit work on small CI hosts.
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    monkeypatch.setattr(spawn, "_load", lambda: 0.0)
    monkeypatch.setattr(spawn, "_check_load", lambda: 0.0)
    monkeypatch.setattr(spawn, "pressure", lambda: 1)
    monkeypatch.setattr(spawn, "available_memory", lambda: 1 << 50)
    monkeypatch.setattr(check_share, "process_memory", dict)     # no `ps` beside every check a test runs
    monkeypatch.setattr(tasks, "_wait_in_background", lambda task_id: None)
    monkeypatch.setattr(tasks, "start_in_background", start_once)


@pytest.fixture(autouse=True)
def no_entitlement_provider_probes(monkeypatch):
    """Entitlement tests opt into fakes for provider sign-in and catalogs."""
    from brindle import doctor, model_availability

    monkeypatch.setattr(doctor, "signed_in_providers", lambda: [])
    monkeypatch.setattr(model_availability, "reportable_models", lambda names: None)
    # And no `<cli> --version` run of whatever claude/codex the machine has.
    monkeypatch.setattr(doctor, "_version", lambda argv: "")


@pytest.fixture(autouse=True)
def no_claude_usage_command(monkeypatch):
    """The sidebar's Claude and agy /usage readers look freshly queried.
    Tests that need a refresh reset its clock or force it and fake the CLI."""
    from brindle import quota

    monkeypatch.setattr(quota, "_claude_usage_at", float("inf"))
    monkeypatch.setattr(quota, "_antigravity_usage_at", float("inf"), raising=False)


@pytest.fixture(autouse=True)
def no_intent_model(monkeypatch):
    """Model checks answer no ask, including checks from confirmed CLI input."""
    from brindle import intent

    monkeypatch.setattr(intent, "_ask", lambda prompt, budget: "0")
    def local_prefetch(turn, kinds):
        db = DB(turn.path)
        try:
            intent.prefetch_turn(db, turn.root, turn.number, kinds)
        finally:
            db.conn.close()

    monkeypatch.setattr(intent, "prefetch_from_hook", local_prefetch)


@pytest.fixture(autouse=True)
def no_signin_pause(monkeypatch):
    """The cull sweep and agent launches don't ask the real CLIs who is signed
    in: every provider reads as unverifiable (tests/test_signin_pause.py
    brings the real check back and fakes the probes under it)."""
    from brindle import signin_pause

    signin_pause.reset()
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: None)


@pytest.fixture(autouse=True)
def no_launch_catalog_network(monkeypatch):
    """Integration tests never discover real model accounts or endpoints.
    Catalog protocol tests instantiate their own checker; integration tests
    that exercise decisions replace agents' checker explicitly."""
    from brindle import agents, model_availability as ma

    def unknown(request, timeout):
        raise ma._DiscoveryError("unsupported")

    monkeypatch.setattr(agents, "_model_checker", ma.ModelAvailabilityChecker(discover=unknown))


@pytest.fixture(autouse=True)
def no_codex_config_layers(monkeypatch):
    """Every Codex launch asks Codex for its config layers: a test that puts no
    fake app-server in place has none, and runs no real Codex to say so."""
    from brindle import codex_hook, providers

    real_server, real_layers = codex_hook._AppServer, providers._codex_layers
    monkeypatch.setattr(providers, "_codex_layers",
                        lambda cwd: [] if codex_hook._AppServer is real_server else real_layers(cwd))


@pytest.fixture(autouse=True)
def provider_http(monkeypatch):
    """No network for `brindle keys set`: the provider answers 200 unless a test
    changes ``status``/``body``; ``calls`` lists the URLs asked."""
    from brindle import key_check

    reply = {"status": 200, "body": {}, "calls": []}

    def fake_get(url, headers):
        reply["calls"].append(url)
        return reply["status"], reply["body"]

    monkeypatch.setattr(key_check, "_get", fake_get)
    return reply


@pytest.fixture(autouse=True)
def brindle_home(tmp_path, monkeypatch, ambient_brindle_env):
    from brindle import disk

    # The CLI and daemon must never scan the host's pytest temp tree during tests.
    # Never undone: a cleanup thread that outlives its test must not find the real one either.
    disk.gettempdir = lambda: str(tmp_path)
    home = tmp_path / "brindle-home"
    monkeypatch.setenv("BRINDLE_HOME", str(home))
    monkeypatch.setenv("BRINDLE_NO_ACTIVE_PING", "1")  # CLI tests use no live active-ping transport.
    monkeypatch.setenv("BRINDLE_NO_UPDATE_CHECK", "1")  # ... nor PyPI or the published model list.
    monkeypatch.setenv("BRINDLE_CACHE_DIR", str(tmp_path / "brindle-cache"))   # not ~/Library/Caches
    # A fresh store is a new person's: the Autonomous preset, which runs what no
    # rule covers. The tests' policy is Standard (asks), so a test that wants the
    # default behaviour says so (tests/test_permission_presets.py).
    monkeypatch.setattr("brindle.permissions.DEFAULT_PRESET", "standard")
    # ... and nobody turned this home's policy on: a test of the real default
    # says so (tests/test_permission_policy.py).
    monkeypatch.setenv("BRINDLE_POLICY_DEFAULT_OFF", "1")
    # Never touch the real ~/.claude.json (providers.trust_folder writes there).
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    # brindle's own config homes for the CLIs (provider_homes): the same folders,
    # so nothing is copied and nothing outside the test is written.
    monkeypatch.setenv("BRINDLE_CLAUDE_CONFIG_HOME", str(tmp_path / "claude-config"))
    monkeypatch.setenv("BRINDLE_CODEX_CONFIG_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("BRINDLE_OPENCODE_CONFIG_HOME", str(tmp_path / "opencode-config"))
    # Nor does a test find the machine's own CLIs in the makers' standard places
    # (Homebrew, ~/.local/bin ...): only PATH, as the test sets it.
    from brindle import providers_install

    monkeypatch.setattr(providers_install, "STANDARD", {p: [] for p in providers_install.PROVIDERS})
    # ... nor agy's real settings.
    monkeypatch.setenv("BRINDLE_AGY_SETTINGS", str(tmp_path / "agy-home" / "settings.json"))
    # The shell provider runs $SHELL. The person's own shell reads their dotfiles,
    # so a slow or stuck one (a stale pyenv rehash lock waits 60s) would fail
    # tests that give the shell a few seconds.
    monkeypatch.setenv("SHELL", "/bin/sh")
    for k in ("GIT_DIR", "GIT_WORK_TREE", "BRINDLE_AGENT_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    # brindle's own Pro plugins are always installed: keep them off the real
    # keychain and network (a file store under the temporary home, no login).
    monkeypatch.setenv("BRINDLE_PRO_CREDENTIAL_STORE", "file")
    # A test that forces the keychain backend takes the per-user refresh lock: in the test's dir.
    monkeypatch.setattr("brindle.pro.auth._user_home", lambda: tmp_path / "user-home")
    monkeypatch.delenv("BRINDLE_PRO_DEV", raising=False)
    # No machine-wide Claude Code managed settings, and no ambient Claude credential.
    monkeypatch.setenv("BRINDLE_CLAUDE_MANAGED_SETTINGS", "")
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    from brindle.pro import license

    license.clear_cache()
    yield home
    license.clear_cache()


@pytest.fixture(autouse=True)
def no_machine_cloud_state(tmp_path, monkeypatch):
    """Self-serve detection (and company login) never reads this machine's real
    AWS/gcloud/az config or runs its CLIs: they point at empty temporary
    directories and count as not installed, unless a test fakes
    company_login.which/run_cmd itself."""
    import shutil

    from brindle import company_login

    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-aws" / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-aws" / "credentials"))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "no-gcloud"))
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(tmp_path / "no-azure"))
    cloud = {"aws", "gcloud", "az", "claude", "codex"}
    monkeypatch.setattr(company_login, "which",
                        lambda name: None if name in cloud else shutil.which(name))


@pytest.fixture(autouse=True)
def no_real_docker(tmp_path, monkeypatch):
    """No test asks the machine's docker about containers (every workspace
    removal would: ``services.down``): only a docker the test put on PATH
    under its tmp_path counts as installed."""
    from brindle import services

    root = tmp_path.resolve()
    real = services.docker_path

    def docker_path():
        found = real()
        return found if found and Path(found).resolve().is_relative_to(root) else None

    monkeypatch.setattr(services, "docker_path", docker_path)


@pytest.fixture(autouse=True)
def push_messages(monkeypatch):
    """Most tests read the messages brindle queues for a supervisor directly;
    tests/test_message_pull.py turns pull mode (the real default) back on."""
    from brindle import agents

    monkeypatch.setattr(agents, "pulls_messages", lambda db, agent: False)


@pytest.fixture(autouse=True)
def typed_supervisors(monkeypatch):
    """Most tests drive brindle's typed pane delivery (still how a Codex, agy
    or OpenCode chat gets its mail) through a Claude Code chat's pane;
    tests/test_silent_wake.py and tests/test_wake.py turn the real rule, that
    a person's Claude Code chat is never typed into (wake.silent), back on."""
    from brindle import wake

    monkeypatch.setattr(wake, "silent", lambda agent: False)


@pytest.fixture(autouse=True)
def finish_review_inline(monkeypatch):
    """A verdict's pipeline work runs in a detached brindle process, which
    tests can't wait on: run it before submit_review returns instead."""
    from brindle import agents

    monkeypatch.setattr(agents, "finish_review_later",
                        lambda reviewer_id, ws_id: agents.finish_review(DB(), reviewer_id, ws_id))


@pytest.fixture(autouse=True)
def gh_sign_in_unknown(monkeypatch):
    """No test asks the machine's real gh whether it's signed in, or reads its
    real config: a pane's environment would depend on who runs the suite.
    tests/test_git_reads.py puts the real lookups back, with a fake gh."""
    from brindle import git

    monkeypatch.setattr(git, "gh_credential_helper", lambda: None)
    monkeypatch.setattr(git, "gh_token_in_file", lambda: False)


@pytest.fixture(autouse=True)
def daemon_read_caches_fresh(monkeypatch):
    """The daemon's read caches start empty in every test, a GET /sessions
    always asks tmux (tests/test_load_speed_new_session.py turns the shared
    look back on), GET /providers/usable's background re-check runs before
    the request returns, under the test's own fakes and home, and GET /repos
    treats no folder as the system's temp one. Returns the daemon's own
    background dispatch of that re-check."""
    from brindle.daemon import routes_read

    if not hasattr(routes_read, "_PaneView"):     # an engine without them (brindle baseline)
        return
    monkeypatch.setattr(routes_read, "_pane_view", routes_read._PaneView())
    monkeypatch.setattr(routes_read, "PANE_VIEW_MAX_AGE", 0.0)
    monkeypatch.setattr(routes_read, "_usable_cache", routes_read._UsableCache())
    listing = getattr(routes_read, "repo_listing", routes_read)  # before the shared listing (brindle baseline)
    monkeypatch.setattr(listing, "_repo_seen", {})
    monkeypatch.setattr(listing, "TEMP_ROOTS", ())     # every test's repos are in a temp folder
    dispatch = routes_read._start_usable_refresh
    monkeypatch.setattr(routes_read, "_start_usable_refresh", routes_read._run_usable_refresh)
    return dispatch     # the daemon's own, for a test that asks for this fixture by name


@pytest.fixture
def real_github_lookups():
    """Opts a test out of ``background_reads_end_with_the_test``'s stubbed PR
    lookups: it runs the real ``workspaces`` ones (against a fake gh or
    spawn.read of its own)."""


@pytest.fixture(autouse=True)
def background_reads_end_with_the_test(request, monkeypatch):
    """What a daemon read starts in the background ends with the test that
    started it. The Inbox's and goal's look for a session's PR runs on
    session_review's pool: with the machine's real gh it read GitHub over the
    network and outlived the test, its reads still counted in spawn.running()
    (and its answers cached) for the next one. So those lookups say "gh can't
    tell" (None) unless the test asks for ``real_github_lookups``, each test
    gets its own pool and empty PR caches, and the pool and any
    view.warm_later count or view.read_screens_later read are finished
    before the next test starts."""
    from concurrent.futures import ThreadPoolExecutor

    from brindle import view, workspaces
    from brindle.daemon import session_review as review

    if "real_github_lookups" not in request.fixturenames:
        monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda sha, cwd: None)
        monkeypatch.setattr(workspaces, "pull_request_checks", lambda url, cwd: None)
    for name in ("_pr_cache", "_pr_flights", "_head_cache", "_head_roots"):
        monkeypatch.setattr(review, name, {})
    for name in ("_pr_closed", "_pr_changed", "_head_flights", "_head_changed"):
        monkeypatch.setattr(review, name, set())
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pr-checks")
    monkeypatch.setattr(review, "_pr_pool", pool)
    counts: list[threading.Thread] = []

    def ending_with_the_test(later):
        def tracked(*args):
            thread = later(*args)
            # Only the threads still running are kept: a finished Thread held to the end of the
            # test keeps its locks (a kernel Semaphore each on Windows), one per daemon read.
            counts[:] = [t for t in counts if t.is_alive()]
            if thread is not None:
                counts.append(thread)
            return thread
        return tracked

    for name in ("warm_later", "read_screens_later"):
        if hasattr(view, name):     # (`brindle baseline` runs these tests on a base without the latter)
            monkeypatch.setattr(view, name, ending_with_the_test(getattr(view, name)))
    yield
    pool.shutdown(wait=True)
    for thread in counts:
        thread.join()


@contextmanager
def library_uploads_end_on_leaving(patch):
    """The Library uploaders (analysis_docs.on_merged) started inside, and the uploads
    queued on them, finished on leaving. Each runs on a thread of its own that outlives
    the test: an upload still under way when the test ended read the next test's
    sign-in, warm token, Library and database as its own (a reload of a lapsed
    entitlement already tried, a locked database)."""
    from brindle.pro import analysis_docs

    started: dict = {}
    patch.setattr(analysis_docs, "_instances", started)
    yield started
    for up in list(started.values()):
        if up._thread is not None:      # one with no thread of its own sends only when asked
            up.queue.join()


@pytest.fixture(autouse=True)
def library_uploads_end_with_the_test(monkeypatch):
    """What a test merges is uploaded to the Library before the next test starts, while
    this test's own sign-in and home are still in place: library_uploads_end_on_leaving."""
    with library_uploads_end_on_leaving(monkeypatch):
        yield


@contextmanager
def prompt_follow_ups_end_on_leaving(patch):
    """The follow-ups of resumed sessions (lifecycle._after_prompt) started inside,
    stopped and finished on leaving, as a daemon's stop ends them. Each reads its
    session's pane for up to RESUME_PROMPT_WAIT seconds on a thread of its own: one
    left running read every later test's faked tmux.capture as its own pane (one
    capture more than the test counted)."""
    from brindle.daemon import lifecycle

    started: list = []
    follow = lifecycle._after_prompt

    def tracked(root_id, recovery):
        thread = follow(root_id, recovery)
        started.append((thread, recovery))
        return thread

    patch.setattr(lifecycle, "_after_prompt", tracked)
    yield started
    for thread, recovery in started:
        recovery.stopping.set()
        thread.join()


@pytest.fixture(autouse=True)
def prompt_follow_ups_end_with_the_test(monkeypatch):
    """A resumed session's follow-up ends with the test that resumed it:
    prompt_follow_ups_end_on_leaving."""
    with prompt_follow_ups_end_on_leaving(monkeypatch):
        yield


@pytest.fixture(autouse=True)
def codex_default_model(monkeypatch):
    """Unpinned profiles use a known model, independent of the installed CLI.

    Resolver tests can restore the returned function against their own fakes.
    """
    from brindle import providers

    resolve = providers.codex_default_model
    monkeypatch.setattr(providers, "codex_default_model", lambda cwd, **kw: "gpt-5.3-codex")
    return resolve


@pytest.fixture(autouse=True)
def cli_sign_in_unknown(monkeypatch):
    """No test asks the real claude or codex whether they're signed in (the
    temporary CLAUDE_CONFIG_DIR would say no); tests/test_signin.py fakes it."""
    from brindle import providers

    from brindle import antigravity, opencode

    monkeypatch.setattr(providers, "_auth_probe", lambda argv, env=None: None)
    monkeypatch.setattr(providers, "_SIGNED_IN", {})
    # Nor is a launch held for Claude Code's first-run screens (the temporary
    # CLAUDE_CONFIG_DIR has never seen them); tests/test_daemon_actions.py checks.
    monkeypatch.setattr(providers, "claude_onboarded", lambda: True)
    # Only what a test puts on PATH counts as installed, not an app's own copy.
    monkeypatch.setattr(providers, "CODEX_BUNDLED", "/nonexistent/codex")
    monkeypatch.setattr(antigravity, "BUNDLED", "/nonexistent/agy")
    monkeypatch.setattr(opencode, "INSTALLER", "/nonexistent/opencode")


@pytest.fixture(scope="session")
def _claude_stub_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("installed-clis")
    if _WINDOWS:
        # A claude.exe found on PATH as brindle finds one, whose version brindle
        # reads before every launch there (no_real_agent_cli allows only that).
        _windows_program(path / "claude", _ANSWER_VERSION + "sys.exit(1)\n")
    else:
        stub = path / "claude"
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
    # macOS's /usr/bin/git is a shim that looks up the developer tools on
    # every run (about 55ms a call, against 20ms for the git it runs): put
    # that same git here, first on the tests' PATH. Nothing changes elsewhere.
    # A launcher, not a symlink: git finds its helpers (submodule, credential
    # helpers) and repo templates relative to the path it was started by, and
    # started through a symlink it falls back to Xcode.app's, which a machine
    # with only the Command Line Tools doesn't have.
    if shutil.which("git") == "/usr/bin/git" and shutil.which("xcrun"):
        found = _REAL_RUN(["xcrun", "--find", "git"], capture_output=True, text=True)
        real = found.stdout.strip()
        if found.returncode == 0 and real and os.access(real, os.X_OK):
            launcher = path / "git"
            launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(real)} "$@"\n')
            launcher.chmod(0o755)
    return path


@pytest.fixture(autouse=True)
def claude_installed(_claude_stub_dir, monkeypatch):
    """claude is installed, whether or not the machine has it (CI has no
    provider CLIs): the baseline profiles run on it, so a reviewer or a
    profile on claude isn't refused as unusable. A test that wants it missing
    sets PATH itself. The stub is outside tmp_path, so no_real_agent_cli still
    refuses to launch it, and only lets it be asked its version."""
    monkeypatch.setenv("PATH", f"{_claude_stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")


@pytest.fixture(autouse=True)
def agy_settings(tmp_path, monkeypatch):
    """agy's settings.json (which brindle's permission policy mirrors rules
    into) lives under the temporary directory, never the real home."""
    from brindle import antigravity

    path = tmp_path / "gemini" / "antigravity-cli" / "settings.json"
    monkeypatch.setattr(antigravity, "settings_path", lambda: path)
    return path


@pytest.fixture
def db(brindle_home):
    return DB()


@pytest.fixture
def pane_env_without_probes(monkeypatch):
    """An agent's pane environment built without asking git or tmux, for a test
    that builds it for many candidates (a process each). The answers are the
    ones they give here: brindle_home sets GIT_AUTHOR_* and GIT_COMMITTER_*, so
    no identity is missing, and with no server a pane inherits this process's
    environment."""
    from brindle import git, tmux

    monkeypatch.setattr(git, "identity_env", lambda path, env=None: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda session: dict(os.environ))


@pytest.fixture
def distinct_clock(monkeypatch):
    """A fine wall clock, later at every call: for a test that takes, in an instant, steps a
    person or a reviewer takes far apart. Python before 3.13 reads a Windows clock that moves in
    steps of about 16 ms, so two such steps would otherwise share a stamp: this reads Windows'
    precise clock there instead, as Python 3.13 does."""
    import time

    from brindle import visual_offers

    real, last, lock = visual_offers._PRECISE or time.time, [0.0], threading.Lock()

    def now() -> float:
        with lock:
            last[0] = max(real(), last[0] + 1e-6)
            return last[0]

    monkeypatch.setattr(time, "time", now)


def _build_repo(base: Path, path_first: Path | None = None) -> Path:
    """``repo``'s repo (``base/proj``) and its bare origin (``base/origin.git``),
    made with git (about seven runs); ``path_first`` goes first on its PATH."""
    origin = base / "origin.git"
    work = base / "proj"
    path = os.environ.get("PATH", "")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           "PATH": f"{path_first}{os.pathsep}{path}" if path_first else path}
    for k in ("GIT_DIR", "GIT_WORK_TREE"):
        env.pop(k, None)
    binary = shutil.which("git", path=env["PATH"]) or "git"

    def git(*args, cwd=work):
        _REAL_RUN([binary, *args], cwd=cwd, env=env, check=True, capture_output=True)

    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=base)
    work.mkdir()
    git("init", "-q", "-b", "main")
    (work / "app.py").write_text("print('hi')\n")
    (work / ".gitignore").write_text(".env\n")
    (work / ".env").write_text("SECRET=1\n")
    git("add", "-A")
    git("commit", "-qm", "init")
    git("remote", "add", "origin", origin.as_posix())     # as ``repo`` looks for it in .git/config
    git("push", "-q", "-u", "origin", "main")
    git("remote", "set-head", "origin", "main")
    return work


# Where _repo_template built repo's template, once this process has.
_REPO_TEMPLATE: list[Path] = []


@pytest.fixture(scope="session", autouse=True)
def _repo_template(tmp_path_factory, _claude_stub_dir):
    """``repo``'s repo and origin, built once per test process. ``repo``
    finds it here rather than as a parameter, so it can still be called with
    just a path (tests/workspace_template.py builds its template that way)."""
    base = tmp_path_factory.mktemp("repo-template")
    _build_repo(base, _claude_stub_dir)
    _REPO_TEMPLATE[:] = [base]
    return base


@pytest.fixture
def repo(tmp_path):
    """A repo on ``main`` with one commit, pushed to a bare ``origin``: a
    copy of a template built once, with its origin's path made this test's
    (built in place when there is no template yet)."""
    if not _REPO_TEMPLATE:
        return _build_repo(tmp_path)
    template = _REPO_TEMPLATE[0]
    for name in ("origin.git", "proj"):
        shutil.copytree(template / name, tmp_path / name, symlinks=True)
    work = tmp_path / "proj"
    config = work / ".git" / "config"
    config.write_text(config.read_text().replace(
        f"url = {(template / 'origin.git').as_posix()}\n", f"url = {(tmp_path / 'origin.git').as_posix()}\n"))
    return work
