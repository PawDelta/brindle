import importlib.util
from pathlib import Path
from textwrap import dedent

import pytest

spec = importlib.util.spec_from_file_location(
    "check_posix_only", Path(__file__).resolve().parent.parent / "scripts/check_posix_only.py")
posix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(posix)

# Each source is one module; the names are what must be flagged, in line order.
UNGUARDED = ("""
    import os, signal, fcntl
    from resource import getrlimit
    from os import fchmod, path
    from .pty import thing
    def f():
        os.getuid()
        signal.signal(signal.SIGHUP, None)
        os.getpid()
""", ["fcntl", "resource", "os.fchmod", "os.getuid", "signal.SIGHUP"])
WINDOWS_IF = ("""
    import os
    from brindle import pidctl
    def f():
        if pidctl.WINDOWS:
            os.getuid()
        else:
            os.getgid()
        if not pidctl.WINDOWS:
            os.geteuid()
""", ["os.getuid"])
PLATFORM_TESTS = ("""
    import os, sys
    MAC = sys.platform == "darwin"
    if sys.platform != "win32":
        import fcntl
    if os.name == "posix":
        import pty
    if sys.platform.startswith("linux"):
        import pwd
    if sys.platform in ("darwin", "linux"):
        import grp
    if MAC:
        import termios
    if os.name == "nt":
        import tty
    if sys.platform != "darwin":
        import syslog
""", ["tty", "syslog"])
EARLY_EXIT = ("""
    import os, sys, pytest
    from brindle.pidctl import WINDOWS
    def f():
        os.getuid()
        if WINDOWS:
            return
        os.getgid()
    def g():
        os.geteuid()
    if sys.platform == "win32":
        pytest.skip("posix", allow_module_level=True)
    import fcntl
""", ["os.getuid", "os.geteuid"])
EXPRESSIONS = ("""
    import os
    from brindle import pidctl
    a = 0 if pidctl.WINDOWS else os.getuid()
    b = not pidctl.WINDOWS and os.getgid()
    c = pidctl.WINDOWS or os.geteuid()
    d = pidctl.WINDOWS and os.getsid(0)
""", ["os.getsid"])
SKIPIF = ("""
    import os, sys, pytest
    @pytest.mark.skipif(sys.platform == "win32", reason="posix")
    def test_a():
        os.getuid()
    @pytest.mark.skipif(sys.platform == "darwin", reason="linux")
    def test_b():
        os.getgid()
""", ["os.getgid"])
HASATTR = ("""
    import os
    if hasattr(os, "fchmod"):
        os.fchmod(1, 0)
        os.fchown(1, 0, 0)
    ok = not hasattr(os, "getuid") or os.getuid()
""", ["os.fchown"])
TRY_IMPORT = ("""
    import os
    try:
        import fcntl
        os.getuid()
    except ImportError:
        fcntl = None
    try:
        import termios
    except OSError:
        pass
""", ["os.getuid", "termios"])
MARKER = ("""
    import os
    def reap():  # posix-only: only the tmux backend calls this
        os.killpg(1, 9)
    os.getuid()  # posix-only: a probe run on macOS alone
    os.getgid()  # posix-only:
    text = "# posix-only: not a comment", os.geteuid()
""", ["os.getgid", "os.geteuid"])
CALLER_GUARD = ("""
    import os
    from brindle import pidctl
    def helper():
        os.getuid()
    if not pidctl.WINDOWS:
        helper()
""", ["os.getuid"])
DIRECT_KILL = ("""
    import os as system
    from os import kill
    from brindle import pidctl
    system.kill(1, 0)
    end = system.kill
    if not pidctl.WINDOWS:
        system.kill(1, 15)
    pidctl.kill(1)
""", ["os.kill", "os.kill", "os.kill"])
DIRECT_FLOCK = ("""
    from brindle import pidctl
    if not pidctl.WINDOWS:
        from fcntl import flock
    import fcntl  # posix-only: a probe of the lock itself
    def lock(fd):
        fcntl.flock(fd, 2)
""", ["fcntl.flock"])
BARE_PROGRAM = ("""
    import shutil, subprocess
    import subprocess as sp
    from subprocess import Popen
    from brindle import pidctl, spawn
    subprocess.run(["npm", "ci"])
    sp.check_output(args=("az", "login"))
    Popen(["npx", *files])
    spawn.read(["gcloud", "info"])
    subprocess.run(["git", "status"])
    subprocess.run([shutil.which("npm") or "npm", "ci"])
    subprocess.run(["npm", "ci"], shell=True)
    runner.run(["npm", "ci"])
    if not pidctl.WINDOWS:
        subprocess.run(["claude", "--version"])
""", ["bare npm", "bare az", "bare npx", "bare gcloud"])


@pytest.mark.parametrize("source,flagged", [
    UNGUARDED,
    DIRECT_KILL, DIRECT_FLOCK, BARE_PROGRAM,
    pytest.param(*WINDOWS_IF, marks=pytest.mark.variant("the Windows branch of a guard is still flagged")),
    PLATFORM_TESTS, EARLY_EXIT, EXPRESSIONS, SKIPIF, HASATTR, TRY_IMPORT, MARKER,
    pytest.param(*CALLER_GUARD, marks=pytest.mark.variant("a guard at the call site must not cover the callee")),
], ids=["unguarded", "direct-kill", "direct-flock", "bare-program", "windows-if", "platform-tests", "early-exit", "expressions", "skipif", "hasattr",
        "try-import", "marker", "caller-guard"])
def test_only_unguarded_uses_are_flagged(source, flagged):
    assert [use.name for use in posix.scan(dedent(source))] == flagged


def test_scripts_are_checked_for_helpers_only_and_a_helper_may_call_its_own(tmp_path):
    for path in ("src/brindle/pidctl.py", "scripts/s.py"):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_text("import os\nos.getuid()\nos.kill(1, 0)\n")
    assert [u.key for u in posix.find(tmp_path)] == ["src/brindle/pidctl.py:os.getuid", "scripts/s.py:os.kill"]


def test_known_list_only_shrinks(tmp_path, capsys):
    module = tmp_path / "src" / "m.py"
    module.parent.mkdir()
    (tmp_path / "scripts").mkdir()
    module.write_text("import os\nos.getuid()\n")
    root = ["--root", str(tmp_path)]
    assert posix.main(root) == 1                       # no known file: everything is new
    assert posix.main([*root, "--write-known"]) == 0
    assert (tmp_path / posix.KNOWN).read_text() == "src/m.py:os.getuid\n"
    assert posix.main(root) == 0
    capsys.readouterr()
    module.write_text("import os\nos.getuid()\nos.getuid()\n")     # a second use of a known name
    assert posix.main(root) == 1
    assert "NEW src/m.py:os.getuid" in capsys.readouterr().out
    module.write_text("import os\n")
    assert posix.main(root) == 1
    assert "STALE src/m.py:os.getuid" in capsys.readouterr().out
