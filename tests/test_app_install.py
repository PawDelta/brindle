"""A macOS app being replaced in Finder is never started from: a program run
from a half-copied bundle is killed, and Finder then abandons the copy and
deletes it, leaving no app (2026-12-03, 0.6.13 and 0.6.14).

The launcher script itself, and quarantine and seal cases, against a stand-in
app. Settling, no exec into a copy being written, and helpers through the
launcher are covered scenario by scenario in test_app_replace_scenarios.py.
Only the launcher script needs macOS (its stat(1) and codesign); the rest runs
anywhere, with the stand-in app below taken as this engine's own."""

import contextlib
import ctypes
import os
import select
import subprocess
import sys
import time

import pytest

from brindle import app_install, spawn, upgrade
from brindle.service import sessions


def _bundle(tmp_path):
    """A stand-in app whose engine prints its arguments."""
    app = tmp_path / "Applications" / "brindle.app"
    for rel in app_install.KEY_FILES:
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text("x")
    python = app / app_install.PYTHON
    python.write_text('#!/bin/sh\necho "engine ran: $*"\n')
    python.chmod(0o755)
    for rel in (f"{app_install.ENGINE}/bin/brindle", f"{app_install.ENGINE}/lib/brindle.py",
                f"{app_install.HELPER}/Contents/MacOS/brindle"):
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text("x")
    return app


def _tree(app):
    """Every file and folder of ``app``'s engine and helper, as a download marks them."""
    found = []
    for rel in (app_install.ENGINE, app_install.HELPER):
        for folder, dirs, files in os.walk(os.path.join(app, rel)):
            found += [folder] + [os.path.join(folder, name) for name in files]
    return found


def _key(entry):
    st = os.fstat(entry) if isinstance(entry, int) else os.lstat(entry)
    return st.st_dev, st.st_ino


class _Marks:
    """A fake of the quarantine mark: which files (by identity) carry it."""

    def __init__(self):
        self.on, self.stuck = set(), set()      # marked; can't be taken off
        self.before_read = lambda: None

    def mark(self, *paths):
        self.on |= {_key(p) for p in paths}

    def marked(self, path):
        return _key(path) in self.on

    def read(self, entry):
        self.before_read()
        return _key(entry) in self.on

    def take_off(self, entry):
        if _key(entry) in self.stuck:
            raise PermissionError("the mark can't be taken off")
        self.on.discard(_key(entry))


@pytest.fixture
def marks(monkeypatch):
    fake = _Marks()
    monkeypatch.setattr(app_install, "_quarantined", fake.read)
    monkeypatch.setattr(app_install, "_unquarantine", fake.take_off)
    monkeypatch.setattr(app_install, "MACOS", True)
    monkeypatch.setattr(app_install, "QUIET_SECONDS", 0.0)
    return fake


def _replace(app):
    """What Finder's copy does to a file: a new one under the same name."""
    plist = app / app_install.KEY_FILES[0]
    plist.unlink()
    plist.write_text("a newer app")


@pytest.fixture
def own_app(tmp_path, monkeypatch):
    """The stand-in app, as the one this engine runs from; nothing is vouched
    for in the background unless the test does it."""
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
    app = str(_bundle(tmp_path))
    monkeypatch.setattr(app_install, "own_bundle", lambda: app)
    monkeypatch.setattr(app_install, "vouch_soon", lambda bundle: None)
    return app


# ls as on a Mac that adds no provenance attribute (GitHub's runners): the @
# after a mode in its listing of the trees shows a quarantine mark alone, so
# it goes when the mark comes off. Here every file has provenance, so the @
# never changes.
_RUNNER_LS = r"""
[ "$1" = -liRAT ] || exec /bin/ls "$@"
/bin/ls "$@" | while IFS= read -r line; do
  case $line in
    /*:) dir=${line%:} ;;
    [\ 0-9]*)
      entry=${line% -> *}
      sign=' '
      /usr/bin/xattr -s -p com.apple.quarantine "$dir/${entry##* }" >/dev/null 2>&1 && sign=@
      line=$(printf '%s\n' "$line" | /usr/bin/sed -E "s/^( *[0-9]+ .{10})[@+ ]/\1$sign/") ;;
  esac
  printf '%s\n' "$line"
done
"""


@pytest.mark.variant("runs the real launcher script, whose stat(1) and codesign are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_the_launcher_starts_only_the_copy_vouched_for(tmp_path, monkeypatch):
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)       # no stamp: its own check at once
    home, app = tmp_path / "home", _bundle(tmp_path)
    script = tmp_path / "launcher"

    def write_launcher():
        script.write_text(app_install.launcher_text(str(app), home))
        script.chmod(0o755)

    write_launcher()
    stamp = app_install.stamp_path(str(app), home)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(app_install.fingerprint(str(app)) + "\n")

    def run():
        return subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True, timeout=120)

    assert run().stdout == "engine ran: -I -B -m brindle _hook stop\n"

    # Marked as a download is, after it was vouched for: its fingerprint is as it was.
    libc, tool = ctypes.CDLL(None), os.fsencode(app / app_install.ENGINE / "bin" / "brindle")
    assert libc.setxattr(tool, app_install.QUARANTINE.encode(), b"0081;0;Safari;", 14, 0, 0) == 0
    assert run().returncode == app_install.UNAVAILABLE
    assert libc.removexattr(tool, app_install.QUARANTINE.encode(), 0) == 0
    assert run().returncode == 0

    _replace(app)                             # being replaced: not the copy vouched for, and not whole
    skipped = run()
    # A failure, not a quiet success: the permission hooks (`... || exit 2`) must still block.
    assert (skipped.returncode, skipped.stdout) == (app_install.UNAVAILABLE, "")
    assert "_hook stop" in (home / "bin" / "launcher.log").read_text()

    # Its own check of a copy nothing vouched for, with a signature that
    # passes: `during` runs inside the signature check, `after` at the first
    # look for marks after it. ls lists as GitHub's runners do.
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    (fakes / "codesign").write_text(f'#!/bin/sh\ntouch {fakes}/verified\n[ -f {fakes}/during ] && . {fakes}/during\nexit 0\n')
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ -f {fakes}/verified ] && [ -f {fakes}/after ]; then\n'
                              f'  . {fakes}/after; rm -f {fakes}/after\nfi\n{_RUNNER_LS}')
    for fake in ("codesign", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    write_launcher()

    def checked_run(during="", after=""):
        for old in (stamp, stamp.with_name(stamp.name + ".lock"), fakes / "verified"):  # and a failure it kept
            old.unlink(missing_ok=True)
        for name, text in (("during", during), ("after", after)):
            (fakes / name).unlink(missing_ok=True)
            if text:
                (fakes / name).write_text(text + "\n")
        return run()

    assert checked_run().stdout == "engine ran: -I -B -m brindle _hook stop\n"
    assert stamp.read_text().rstrip("\n") == app_install.fingerprint(str(app))

    # Marked as a download is, the engine folder itself, a link in it (its
    # own mark), and deep in it while it was checked: the mark comes off once
    # the signature passed, then it runs.
    engine, deep = os.fsencode(app / app_install.ENGINE), app / app_install.ENGINE / "lib" / "brindle.py"
    link = app / app_install.ENGINE / "lib" / "link"
    link.symlink_to("brindle.py")
    for marked, nofollow in ((engine, 0), (os.fsencode(link), 1)):
        assert libc.setxattr(marked, app_install.QUARANTINE.encode(), b"0081;0;Safari;", 14, 0, nofollow) == 0
    cleared = checked_run(during=f"/usr/bin/xattr -w {app_install.QUARANTINE} 0081 {deep}")
    assert (cleared.stdout, stamp.read_text().rstrip("\n")) == ("engine ran: -I -B -m brindle _hook stop\n",
                                                                 app_install.fingerprint(str(app)))
    assert [libc.getxattr(path, app_install.QUARANTINE.encode(), None, 0, 0, 1)
            for path in (engine, os.fsencode(deep), os.fsencode(link))] == [-1, -1, -1]

    assert libc.setxattr(os.fsencode(deep), app_install.QUARANTINE.encode(), b"0081", 4, 0, 0) == 0
    deep.chmod(0o444)                         # a mark that can't come off: nothing starts, nothing is stamped
    assert (checked_run().returncode, stamp.exists()) == (app_install.UNAVAILABLE, False)
    deep.chmod(0o644)
    assert libc.removexattr(os.fsencode(deep), app_install.QUARANTINE.encode(), 0) == 0

    plist = app / app_install.KEY_FILES[0]
    replaced = checked_run(after=f"rm {plist}; echo newer > {plist}")                       # replaced during the last scan
    assert (replaced.returncode, replaced.stdout, stamp.exists()) == (app_install.UNAVAILABLE, "", False)


@pytest.mark.variant("runs the real launcher script and a real interpreter, macOS's stat(1) among them: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_a_launcher_start_ignores_the_callers_python_settings(tmp_path):
    """Helpers that ran the engine with -I -B (the active-ping send) now start
    through the launcher, which ran it with -P alone: a PYTHONPATH in the
    caller's environment put its own sitecustomize, and even its own brindle,
    ahead of the app's. The engine starts as the app starts it."""
    import venv

    home, app = tmp_path / "home", _bundle(tmp_path)
    interpreter = tmp_path / "interpreter"
    venv.create(interpreter, with_pip=False, symlinks=True)
    (interpreter / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
     / "brindle.py").write_text('import sys\nprint("the app\'s brindle:", "sitecustomize" in sys.modules,'
                                ' sys.flags.isolated, sys.dont_write_bytecode)\n')
    (app / app_install.PYTHON).write_text(f'#!/bin/sh\nexec {interpreter}/bin/python "$@"\n')
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "sitecustomize.py").write_text('print("their sitecustomize")\n')
    (theirs / "brindle.py").write_text('print("their brindle")\n')
    script = tmp_path / "launcher"
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)
    stamp = app_install.stamp_path(str(app), home)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(app_install.fingerprint(str(app)) + "\n")

    ran = subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(theirs)})
    assert (ran.stdout, ran.stderr, ran.returncode) == ("the app's brindle: False 1 True\n", "", 0)


def _launcher_with(tmp_path, monkeypatch, app, home, fakes):
    """The launcher of ``app``, starting at its last try at once, with the
    ``ls`` and ``codesign`` in ``fakes``."""
    for fake in ("codesign", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    script = tmp_path / "launcher"
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)
    app_install.stamp_path(str(app), home).parent.mkdir(parents=True)
    return script


@pytest.mark.variant("a race in the real launcher script, whose stat(1) and lockf are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_the_launcher_never_starts_a_copy_that_arrived_during_its_scan(tmp_path, monkeypatch):
    """A start from the copy vouched for read its fingerprint, then scanned
    its executables for marks, then started the engine: a copy that arrived
    during that scan was started, unchecked (#605's audit)."""
    home, app, fakes = tmp_path / "home", _bundle(tmp_path), tmp_path / "fakes"
    fakes.mkdir()
    python = app / app_install.PYTHON
    (fakes / "newer").write_text('#!/bin/sh\necho "newer engine ran"\n')
    (fakes / "newer").chmod(0o755)
    # The scan of the executables, a new engine arriving as it runs (once).
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ "$1" = -lA@ ] && rm {fakes}/swap 2>/dev/null; then\n'
                              f'  rm {python}; cp -p {fakes}/newer {python}\nfi\nexec /bin/ls "$@"\n')
    (fakes / "codesign").write_text("#!/bin/sh\nexit 1\n")         # the newcomer isn't whole yet
    script = _launcher_with(tmp_path, monkeypatch, app, home, fakes)
    app_install.stamp_path(str(app), home).write_text(app_install.fingerprint(str(app)) + "\n")
    (fakes / "swap").touch()

    ran = subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True)
    assert ((fakes / "swap").exists(), ran.stdout, ran.returncode) == (False, "", app_install.UNAVAILABLE)


@pytest.mark.variant("a race in the real launcher script, whose stat(1), lockf and xattr are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
@pytest.mark.parametrize("entry, look, nth", [
    ("brindle.py", "-ldA@", 1),     # replaced as its marks are first looked for: before they are found
    ("brindle.py", "-liRAT", 2),    # replaced once the marked entries were found and the trees matched
    ("link", "-liRAT", 2),          # the same for a link, which no descriptor can be opened on
])
def test_the_launcher_never_clears_the_mark_off_a_file_it_did_not_check(tmp_path, monkeypatch, entry, look, nth):
    """The launcher took the download's mark off the trees by name once their
    signature passed: a file that arrived between that check and the clearing
    lost its mark unchecked, and kept it lost after the copy failed (#605's
    audit). Its mark is never touched now, and nothing starts or is stamped."""
    home, app, fakes = tmp_path / "home", _bundle(tmp_path), tmp_path / "fakes"
    fakes.mkdir()
    libc, nofollow, quarantine = ctypes.CDLL(None), 1, app_install.QUARANTINE.encode()
    path = app / app_install.ENGINE / "lib" / entry
    if entry == "link":
        path.symlink_to("brindle.py")
    assert libc.setxattr(os.fsencode(path), quarantine, b"0081;0;Safari;", 14, 0, nofollow) == 0
    (fakes / "codesign").write_text(f"#!/bin/sh\ntouch {fakes}/verified\nexit 0\n")
    # After the signature passed, at the nth listing of this kind, a newcomer
    # arrives with a download's mark (once); when it was marked is kept.
    arrive = (f"ln -s brindle.py {path}" if entry == "link" else f"echo newer > {path}")
    (fakes / "ls").write_text(
        f'#!/bin/sh\n/bin/ls "$@"\nstatus=$?\nif [ "$1" = {look} ] && [ -f {fakes}/verified ]; then\n'
        f'  n=1; while [ -e {fakes}/seen$n ]; do n=$((n + 1)); done; touch {fakes}/seen$n\n'
        f'  if [ $n = {nth} ] && rm {fakes}/swap 2>/dev/null; then\n'
        f'    rm {path}; {arrive}; /usr/bin/xattr -w -s {app_install.QUARANTINE} 0081 {path}\n'
        f'    /usr/bin/stat -f %Fc {path} > {fakes}/marked_at\n'
        f'  fi\nfi\nexit $status\n')
    script = _launcher_with(tmp_path, monkeypatch, app, home, fakes)
    (fakes / "swap").touch()

    ran = subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True)
    assert ((fakes / "swap").exists(), ran.stdout, ran.returncode) == (False, "", app_install.UNAVAILABLE)
    assert not app_install.stamp_path(str(app), home).exists()
    mark = ctypes.create_string_buffer(64)
    size = libc.getxattr(os.fsencode(path), quarantine, mark, 64, 0, nofollow)
    # The newcomer's own mark, never taken off: a file's metadata unchanged
    # since it was marked (a link's changes as it is linked to, to be read).
    changed = os.lstat(path).st_ctime_ns
    last = f"{changed // 10**9}.{changed % 10**9:09d}\n" if entry != "link" else (fakes / "marked_at").read_text()
    assert (mark.raw[:max(size, 0)], last) == (b"0081", (fakes / "marked_at").read_text())


@pytest.mark.variant("runs the real launcher script, whose stat(1), lockf and codesign are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_hooks_after_an_update_verify_once_without_waiting(tmp_path, monkeypatch):
    """After an update nothing has vouched for the new copy until the engine
    does: every hook polled 20 s for that and then ran its own deep codesign,
    all at once. The first to find the copy quiet checks it at once, and a
    second hook arriving meanwhile waits for its stamp instead of its own.
    A check that failed is final for the hooks that waited for it, even as
    their clock runs past its moment and they reach their last try; a new
    copy is checked again."""
    home, app = tmp_path / "home", _bundle(tmp_path)
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    # The clock, long after the copy was written; each reading moves it on by
    # "step" seconds.
    written = max(int(os.stat(app / rel).st_ctime) for rel in app_install.KEY_FILES)
    (fakes / "now").write_text(f"{written + 60}\n")
    (fakes / "step").write_text("0\n")
    (fakes / "date").write_text(f'#!/bin/sh\nt=$(cat {fakes}/now)\necho $((t + $(cat {fakes}/step))) > {fakes}/now.$$ '
                                f'&& mv {fakes}/now.$$ {fakes}/now\necho $t\n')
    # A signature that passes (unless told to fail), the first check of each
    # round telling the test and holding until it is let go.
    log = fakes / "codesign.log"
    (fakes / "codesign").write_text(f'#!/bin/sh\necho checked >> {log}\n'
                                    f'mkdir {fakes}/held 2>/dev/null && echo checking >&$FAKE_SAY && '
                                    f'read line <&$FAKE_HOLD\n[ -f {fakes}/fail ] && exit 1\nexit 0\n')
    # The lock, saying when it is taken already: a second check waits on the first's.
    (fakes / "lockf").write_text('#!/bin/sh\n/usr/bin/lockf -s -t 0 9 && exit 0\necho waiting >&$FAKE_SAY\n'
                                 'exec /usr/bin/lockf "$@"\n')
    # The trees' listing, replacing the copy as it lists them when told to (once).
    plist = app / app_install.KEY_FILES[0]
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ "$1" = -liRAT ] && rm {fakes}/swap 2>/dev/null; then\n'
                              f'  rm {plist}; echo newer > {plist}\nfi\nexec /bin/ls "$@"\n')
    for fake in ("date", "codesign", "lockf", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "CLOCK", str(fakes / "date"), raising=False)     # seams the
    monkeypatch.setattr(app_install, "LOCKF", str(fakes / "lockf"), raising=False)    # old one lacked
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    script = tmp_path / "launcher"

    def write_launcher():
        script.write_text(app_install.launcher_text(str(app), home))
        script.chmod(0o755)

    write_launcher()
    app_install.stamp_path(str(app), home).parent.mkdir(parents=True)
    limit = app_install.LAUNCHER_WAIT / 2       # well short of the polls a hook used to wait out

    def two_hooks():
        """Two hooks at once: the first checks the copy, holding the lock, and
        is let go once the second is seen waiting for that lock. The fakes
        tell the test what they reach on one pipe and hold on the other."""
        said, say = os.pipe()
        hold, let_go = os.pipe()
        env = {**os.environ, "FAKE_SAY": str(say), "FAKE_HOLD": str(hold)}
        hooks = []

        def heard():
            if not select.select([said], [], [], limit)[0]:
                return "nothing"
            return os.read(said, 64).decode()

        def launch():
            hooks.append(subprocess.Popen([str(script), "_hook", "stop"], stdout=subprocess.PIPE, text=True,
                                          env=env, pass_fds=(say, hold)))

        try:
            launch()
            assert heard() == "checking\n"      # the first hook checks the copy at once
            launch()
            for mine in (say, hold):            # the hooks alone keep them open now: a hook gone is heard as ""
                os.close(mine)
            assert heard() == "waiting\n"       # the second waits for that lock, not checking it itself
            os.write(let_go, b"go\n")
            return [(hook.communicate(None, limit)[0], hook.returncode) for hook in hooks]
        finally:
            for hook in hooks:
                if hook.poll() is None:
                    hook.kill()
            for mine in (say, hold, said, let_go):
                with contextlib.suppress(OSError):
                    os.close(mine)

    started = time.monotonic()
    assert two_hooks() == [("engine ran: -I -B -m brindle _hook stop\n", 0)] * 2
    assert log.read_text() == "checked\n"
    assert time.monotonic() - started < app_install.LAUNCHER_WAIT

    # A new copy whose signature fails, the clock running past each check's
    # moment while both hooks keep polling to their last try: checked once.
    _replace(app)
    (fakes / "fail").touch()
    (fakes / "held").rmdir()
    (fakes / "step").write_text(f"{app_install.QUIET_SECONDS + 1:.0f}\n")
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 1)
    write_launcher()
    assert two_hooks() == [("", app_install.UNAVAILABLE)] * 2
    assert log.read_text() == "checked\n" * 2

    # One hook at a time, at its last try at once, the clock still: a failed
    # copy isn't checked again; a new copy is.
    (fakes / "step").write_text("0\n")
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)
    write_launcher()
    for change in (True, False, True):
        if change:
            _replace(app)
        assert subprocess.run([str(script), "_hook", "stop"], capture_output=True).returncode == app_install.UNAVAILABLE
    assert log.read_text() == "checked\n" * 4

    # Replaced while its trees were listed, before the signature check: the
    # new copy, not yet seen quiet, isn't checked then, and the copy looked at
    # isn't held to have failed. The next hook checks the new one.
    _replace(app)
    (fakes / "swap").touch()
    for checks in (4, 5):
        assert subprocess.run([str(script), "_hook", "stop"], capture_output=True).returncode == app_install.UNAVAILABLE
        assert (log.read_text(), (fakes / "swap").exists()) == ("checked\n" * checks, False)


def test_a_downloaded_copy_runs_only_once_its_quarantine_is_cleared(own_app, tmp_path, marks, monkeypatch):
    """A copy fresh from the website's disk image is signed but quarantined:
    macOS judged each hook's start from it again and offered the app to the
    Trash (2026-12-04). Its own engine clears all of it once the signature
    passes; nothing starts from it before that, nor from anyone else's."""
    other = str(_bundle(tmp_path / "elsewhere"))
    python, nested = os.path.join(own_app, app_install.PYTHON), os.path.join(own_app, app_install.ENGINE, "lib")
    marks.mark(*_tree(own_app))
    handed, at_verify = [], []
    monkeypatch.setattr(app_install, "vouch_soon", handed.append)

    def whole(bundle):
        at_verify.append(marks.marked(python))
        return True

    assert not app_install.runnable(python)                 # first look

    marks.stuck.add(_key(nested))                           # a mark deep in the engine that can't come off yet
    for bundle in set(handed):
        assert not app_install.settled(bundle, verify=whole)
    assert not app_install.runnable(python) and marks.marked(python)

    marks.stuck.clear()
    for bundle in set(handed):                              # the vouching thread's next check
        assert app_install.settled(bundle, verify=whole)
    assert at_verify[-1] and not any(marks.marked(p) for p in _tree(own_app))   # cleared after the signature passed
    assert app_install.runnable(python)

    deep = os.path.join(own_app, app_install.ENGINE, "lib", "brindle.py")
    marks.mark(deep)        # marked again, only deep in it: the fingerprint, and the copy vouched for, are as they were
    assert not app_install.runnable(python)

    # One file replaced just after the signature passed, the rest of the copy
    # as it was: its mark stays, and the copy isn't vouched for.
    replaced = []

    def a_file_is_replaced():
        if replaced == ["verified"]:
            replaced.append("replaced")
            os.unlink(deep)
            with open(deep, "w") as new:
                new.write("not what was signed")
            marks.mark(deep)

    marks.before_read = a_file_is_replaced
    assert not app_install.settled(own_app, verify=lambda _: replaced.append("verified") or True)
    assert replaced == ["verified", "replaced"] and marks.marked(deep)

    # Finder replaces it all just after its signature passed: the mark comes
    # off only the copy that passed, and the new one isn't vouched for.
    replaced = []

    def finder_replaces_it():
        if replaced == ["verified"]:
            replaced.append("replaced")
            os.rename(os.path.dirname(own_app), tmp_path / "Trash")
            marks.mark(*_tree(str(_bundle(tmp_path))))

    marks.before_read = finder_replaces_it
    assert not app_install.settled(own_app, verify=lambda _: replaced.append("verified") or True)
    assert replaced == ["verified", "replaced"] and marks.marked(python)

    # Not this engine's app, with a mark only deep in it (first look, then its check): left as it is.
    deep = os.path.join(other, app_install.ENGINE, "lib", "brindle.py")
    marks.mark(deep)
    assert [app_install.settled(other, verify=whole) for _ in range(2)] == [False, False]
    assert marks.marked(deep)


@pytest.mark.variant("a launcher start on a changed app must not be refused (the dropped cull); "
                     "off macOS its lines overlap the downloaded-copy scenario, which catches a different gate")
def test_a_changed_app_still_starts_through_its_launcher(own_app, monkeypatch):
    """The launcher waits for a settled copy itself: refusing it on the first
    look dropped the daemon's exit-time cull after every update."""
    monkeypatch.setattr(upgrade.install, "_changed", True)
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **popen: started.append(argv))

    script = app_install.launcher()
    os.unlink(os.path.join(own_app, app_install.SEAL))      # Finder has deleted the old copy's seal
    sessions.cull_detached()
    assert started == [[script, "_cull"]]
    with pytest.raises(app_install.BeingReplaced):      # the engine itself, named directly, still waits
        spawn.start([os.path.join(own_app, app_install.PYTHON), "-P", "-m", "brindle", "_cull"])

    os.unlink(script)                           # removed since this process wrote it: written again
    assert app_install.launcher() == script and os.access(script, os.X_OK)
