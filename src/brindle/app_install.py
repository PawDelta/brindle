"""The macOS app this engine runs from, and whether it is safe to start.

Dragging a new brindle.app over the installed one makes Finder delete the old
bundle and write the new one file by file, for many seconds. Anything that
starts a program from the bundle in that window runs a half-written binary:
macOS kills it for its broken signature, and Finder's copy fails on the file,
gives up and deletes everything it wrote, leaving no app at all (2026-12-03
and 12-04, 0.6.13 and 0.6.14). brindle itself was what started them: every
sidebar re-exec'ing the changed install twice a second, every MCP server
trying it out, the daemon's helpers and the agents' hooks.

So nothing starts the engine of a bundle until that bundle is `settled`: its
key files are all there, have stopped changing, and the whole bundle passes
its signature (which seals every file, so a copy still being written fails),
and its engine carries no download's quarantine mark (`released`: a copy
fresh from the website's disk image has one, which made macOS judge every
hook's start again and offer the app to the Trash, 2026-12-04).
The engine's own processes ask `runnable` before they exec or spawn into a
bundle that changed under them. Commands that outlive this process (hooks, a
pane's trap, an MCP server's command) go through `launcher`: a small script
outside the bundle that starts the engine only when the bundle is the copy
last vouched for, waits a while for one that isn't, and otherwise fails
without starting anything.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

_BUNDLE = re.compile(r"(.*\.app)/Contents(/|$)")
PYTHON = "Contents/Resources/engine/python/bin/python3"
SEAL = "Contents/_CodeSignature/CodeResources"
# What a replacement always rewrites: Info.plist and the seal are never held
# open, so Finder deletes them with the old bundle and writes them again.
KEY_FILES = ("Contents/Info.plist", SEAL, PYTHON)
# What carries a download's quarantine mark that macOS judges again at each
# exec, and what is cleared of it: the same as the app's own clear_quarantine
# (app/src-tauri/src/engine.rs).
ENGINE = "Contents/Resources/engine"
HELPER = "Contents/Library/LoginItems/brindle.app"
EXECUTABLE_DIRS = (f"{ENGINE}/bin", f"{ENGINE}/python/bin", f"{HELPER}/Contents/MacOS")
QUARANTINE = "com.apple.quarantine"
QUIET_SECONDS = 2.0     # how long the key files must have stayed the same before the bundle is checked
VERIFY_SECONDS = 180.0
LAUNCHER_WAIT = 20      # seconds a launcher waits for its bundle to be vouched for
CODESIGN = "/usr/bin/codesign"
UNAVAILABLE = 75        # the launcher's exit status when it started nothing (EX_TEMPFAIL)
MACOS = sys.platform == "darwin"


def bundle_of(path: str | os.PathLike[str]) -> str | None:
    """The ``.app`` that holds ``path`` (as named, then with links resolved:
    the CLI link in ~/.local/bin points into the app), or None."""
    for candidate in (os.fspath(path), os.path.realpath(path)):
        found = _BUNDLE.match(candidate)
        if found:
            return found.group(1)
    return None


def own_bundle() -> str | None:
    """The app this engine runs from, or None (a pip or uv install, a checkout)."""
    return bundle_of(sys.executable) if MACOS else None


def signed(bundle: str) -> bool:
    return os.path.exists(os.path.join(bundle, SEAL))


def fingerprint(bundle: str) -> str | None:
    """The identity of ``bundle``'s key files, one ``inode:size:mtime`` line
    each; None while any is missing. The launcher script computes the same
    text with stat(1), so keep the two in step. A bundle this engine started
    from unsigned (a dev build) has ``-`` for its seal."""
    lines = []
    for rel in KEY_FILES:
        try:
            st = os.stat(os.path.join(bundle, rel))
        except OSError:
            if rel == SEAL and bundle == _STARTED_UNSIGNED:
                lines.append("-")
                continue
            return None
        lines.append(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns // 1_000_000_000}")
    return "\n".join(lines)


# The bundle this engine started from, when it had no signature then (a dev
# build): the only bundle ever taken as complete without one. A signed app
# being replaced also has no seal for a while, and must not pass.
_STARTED_UNSIGNED = next((b for b in [own_bundle()] if b is not None and not signed(b)), None)


def _codesign(bundle: str) -> bool:
    """Whether every file of ``bundle`` is there and as it was signed. Only
    reads the bundle; never runs anything from it."""
    try:
        done = subprocess.run([CODESIGN, "--verify", "--deep", "--strict", bundle], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=VERIFY_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


_XATTR_NOFOLLOW = 0x0001
_ENOATTR = 93   # macOS's


def _xattr_calls():
    """libc's getxattr and removexattr (macOS's signatures): Python's os has
    no xattr calls on macOS."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    get, remove = libc.getxattr, libc.removexattr
    get.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    get.restype = ctypes.c_ssize_t
    remove.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    remove.restype = ctypes.c_int
    return get, remove, ctypes.get_errno


def _quarantined(path: str) -> bool:
    """Whether ``path`` itself (not a link's target) carries the quarantine mark."""
    if not MACOS:
        return False
    get, _, errno = _xattr_calls()
    if get(os.fsencode(path), QUARANTINE.encode(), None, 0, 0, _XATTR_NOFOLLOW) >= 0:
        return True
    err = errno()
    if err == _ENOATTR:
        return False
    raise OSError(err, os.strerror(err), path)


def _unquarantine(path: str) -> None:
    """Take the quarantine mark off ``path`` itself; none there is fine."""
    if not MACOS:
        return
    _, remove, errno = _xattr_calls()
    if remove(os.fsencode(path), QUARANTINE.encode(), _XATTR_NOFOLLOW) == 0:
        return
    err = errno()
    if err != _ENOATTR:
        raise OSError(err, os.strerror(err), path)


def _inside(bundle: str, rel: str) -> str | None:
    """``rel`` in ``bundle`` when it is there, None when it isn't; OSError
    when a link on the way leads out of the bundle."""
    path = os.path.join(bundle, rel)
    if not os.path.lexists(path):
        return None
    if os.path.realpath(path) != os.path.join(os.path.realpath(bundle), rel):
        raise OSError(f"{path} leads outside the app")
    return path


def _executables(bundle: str) -> list[str]:
    found = []
    for rel in EXECUTABLE_DIRS:
        folder = _inside(bundle, rel)
        if folder is not None:
            found += [os.path.join(folder, name) for name in sorted(os.listdir(folder))]
    return found


def _tree(root: str):
    """``root`` and everything under it, never through a link."""
    yield root
    for folder, dirs, files in os.walk(root):     # doesn't descend into linked folders
        for name in dirs + files:
            yield os.path.join(folder, name)


def released(bundle: str) -> bool:
    """Whether no engine executable of ``bundle`` carries a download's
    quarantine mark, which makes macOS judge it again at each exec (and,
    while the app is being replaced, offer to move the app to the Trash).
    A marked bundle that is this engine's own, and whose signature already
    passed, has the mark taken off its engine and helper, executables last,
    as the app does at its launch; anyone else's is left marked."""
    try:
        executables = _executables(bundle)
        if not any(_quarantined(exe) for exe in executables):
            return True
        if bundle != own_bundle():
            return False
        last = set(executables)
        for rel in (ENGINE, HELPER):
            root = _inside(bundle, rel)
            for path in _tree(root) if root is not None else ():
                if path not in last:
                    _unquarantine(path)
        for exe in executables:
            _unquarantine(exe)
    except OSError:
        return False    # still marked: nothing may start from it
    return True


def _dir(home: Path | None = None) -> Path:
    if home is None:
        from brindle.config import brindle_home

        home = brindle_home()
    return home / "bin"


def _slot(bundle: str) -> str:
    return "engine-" + hashlib.sha256(bundle.encode()).hexdigest()[:12]


def stamp_path(bundle: str, home: Path | None = None) -> Path:
    """Where the fingerprint last vouched for is kept, for the launcher and
    for other processes of this install."""
    return _dir(home) / (_slot(bundle) + ".ok")


def _vouched(bundle: str) -> str | None:
    try:
        return stamp_path(bundle).read_text().rstrip("\n")
    except OSError:
        return None


def _vouch(bundle: str, print_: str) -> None:
    path = stamp_path(bundle)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}")
        tmp.write_text(print_ + "\n")
        os.replace(tmp, path)
    except OSError:
        pass    # the launcher checks the bundle itself when nothing vouched for it


_lock = threading.Lock()
_launchers: dict[str, str] = {}     # bundle -> its launcher, once written by this process
_verified: dict[str, str] = {}              # bundle -> the fingerprint that passed
_watching: dict[str, tuple[str, float]] = {}  # bundle -> (fingerprint, when it was first seen so)


_verifying = threading.Lock()     # one whole-bundle check at a time


def _look(bundle: str, clock: Callable[[], float]) -> tuple[str | None, bool | None]:
    """``bundle``'s fingerprint, and whether it is settled as far as that can
    be told without checking the whole bundle: None when it has been quiet
    long enough and only that check is left."""
    print_ = fingerprint(bundle)
    sealed = signed(bundle)
    with _lock:
        if print_ is None:
            _watching.pop(bundle, None)
            return print_, False
        if _verified.get(bundle) == print_ or (sealed and _vouched(bundle) == print_):
            _verified[bundle] = print_
            return print_, True
        seen = _watching.get(bundle)
        now = clock()
        if seen is None or seen[0] != print_:
            _watching[bundle] = (print_, now)
            return print_, False
        if now - seen[1] < QUIET_SECONDS:
            return print_, False
        if not sealed:
            _verified[bundle] = print_      # the unsigned dev build this engine started from
            return print_, True
    return print_, None


def settled(bundle: str, *, clock: Callable[[], float] = time.monotonic,
            verify: Callable[[str], bool] | None = None) -> bool:
    """Whether ``bundle`` is complete and no longer being written, so a
    program in it can be started. False on the first look at a changed
    bundle, and while another thread is checking it: ask again after
    QUIET_SECONDS. Checks the whole bundle when that is due, which can take
    up to VERIFY_SECONDS: only `vouch_soon`'s thread calls this; anything
    about to start a program asks `ready`."""
    print_, answer = _look(bundle, clock)
    if answer is not None:
        return answer
    if not _verifying.acquire(blocking=False):
        return False
    try:
        passed = (verify or _codesign)(bundle) and fingerprint(bundle) == print_
    finally:
        _verifying.release()
    if not (passed and released(bundle)):
        with _lock:
            # Still being written, or still quarantined: wait again before the next check.
            _watching[bundle] = (print_, clock())
        return False
    _vouch(bundle, print_)
    with _lock:
        _verified[bundle] = print_
    return True


def ready(bundle: str) -> bool:
    """`settled`, answered at once from what is known: the whole-bundle check
    never runs on the caller's thread, but on `vouch_soon`'s, and a later ask
    finds its result."""
    if _look(bundle, time.monotonic)[1]:
        return True
    vouch_soon(bundle)
    return False


def _bundle_for(program: str | os.PathLike[str]) -> str | None:
    """The bundle ``program`` would start: the one it is in, or the one whose
    launcher it is."""
    program = os.fspath(program)
    with _lock:
        for bundle, script in _launchers.items():
            if script == program:
                return bundle
    return bundle_of(program)


def is_launcher(program: str | os.PathLike[str]) -> bool:
    """Whether ``program`` is a launcher this process wrote (see `launcher`)."""
    with _lock:
        return os.fspath(program) in _launchers.values()


def runnable(program: str | os.PathLike[str]) -> bool:
    """Whether ``program`` can be started now: always, unless it lives in (or
    is the launcher of) an app bundle that isn't `ready`. Never waits."""
    if not MACOS:
        return True
    bundle = _bundle_for(program)
    return bundle is None or ready(bundle)


class BeingReplaced(OSError):
    """The app this engine runs from is missing or being replaced: nothing in
    it may be started until the new copy is complete."""


def check(argv: list[str] | str) -> None:
    """Refuse to start ``argv`` when it is a program in this engine's own
    bundle and that bundle changed under this process and hasn't settled.
    Its launcher is never refused: it waits for a settled copy itself, and
    refusing it on the first look at a new copy only dropped the start (the
    daemon's exit-time cull, after every update). Costs one stat of the
    package while the install is unchanged, and never waits."""
    bundle = own_bundle()
    if bundle is None or isinstance(argv, str) or not argv:
        return
    from brindle import upgrade

    if not upgrade.install.changed():
        return
    program = os.fspath(argv[0])
    if is_launcher(program):
        vouch_soon(bundle)      # so the launcher finds the new copy vouched for
        return
    if bundle_of(program) == bundle and not ready(bundle):
        raise BeingReplaced(f"{bundle} is being replaced; not starting {os.path.basename(program)} from it")


LAUNCHER = """\
#!/bin/sh
# Written by brindle (app_install.py); rewritten whenever it differs.
# Starts the engine of the app below, but never from a copy that is missing
# or still being written: a program started from a half-copied app is killed
# by macOS and makes Finder abandon the copy.
APP={app}
STAMP={stamp}
LOG={log}
PY="$APP/{python}"
print() {{ /usr/bin/stat -L -f '%i:%z:%m' "$APP/{plist}" "$APP/{seal}" "$PY" 2>/dev/null; }}
tries=0
while :; do
  now=$(print) || now=
  if [ -n "$now" ] && [ "$now" = "$(/bin/cat "$STAMP" 2>/dev/null)" ]; then
    exec "$PY" -P -m brindle "$@"
  fi
  tries=$((tries + 1))
  [ "$tries" -ge {polls} ] && break
  /bin/sleep 0.5
done
# A fresh download's engine still carries quarantine until brindle clears it:
# macOS judges each marked program again when it is started, and offers to
# move the whole app to the Trash.
marked() {{
  for f in {executables}; do
    if [ -e "$f" ] || [ -L "$f" ]; then
      /usr/bin/xattr -s -p {quarantine} "$f" >/dev/null 2>&1 && return 0
    fi
  done
  return 1
}}
# Nothing vouched for this copy in time: check all of it here (reads only).
before=$(print) || before=
if [ -n "$before" ] && ! marked && {codesign} --verify --deep --strict "$APP" >/dev/null 2>&1; then
  after=$(print) || after=
  if [ "$before" = "$after" ]; then
    printf '%s\\n' "$after" > "$STAMP.$$" 2>/dev/null && /bin/mv -f "$STAMP.$$" "$STAMP" 2>/dev/null
    exec "$PY" -P -m brindle "$@"
  fi
fi
printf '%s brindle: %s is missing or being replaced; did not run: %s\\n' \\
  "$(/bin/date '+%Y-%m-%dT%H:%M:%S')" "$APP" "$*" >> "$LOG" 2>/dev/null
echo "brindle: $APP is missing or being replaced" >&2
# A failure, as when the interpreter was missing: a hook that must not be
# skipped (`... || exit 2`, the permission hooks) still blocks its call.
exit {unavailable}
"""


def launcher_text(bundle: str, home: Path | None = None) -> str:
    return LAUNCHER.format(app=shlex.quote(bundle), stamp=shlex.quote(str(stamp_path(bundle, home))),
                           log=shlex.quote(str(_dir(home) / "launcher.log")), python=PYTHON,
                           plist=KEY_FILES[0], seal=SEAL, polls=LAUNCHER_WAIT * 2, codesign=CODESIGN,
                           unavailable=UNAVAILABLE, quarantine=QUARANTINE,
                           executables=" ".join(f'"$APP"/{rel}/*' for rel in EXECUTABLE_DIRS))


def launcher() -> str | None:
    """The script that starts this engine from outside its bundle, written if
    it isn't there; None when this engine isn't a signed app's (then commands
    name the interpreter, as before), or the script can't be written."""
    bundle = own_bundle()
    if bundle is None or not signed(bundle):
        return None
    with _lock:
        known = _launchers.get(bundle)
    if known is not None and os.access(known, os.X_OK):
        return known        # still there; written again below if it was removed
    path = _dir() / _slot(bundle)
    text = launcher_text(bundle)
    try:
        if not (path.is_file() and path.read_text() == text and os.access(path, os.X_OK)):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}")
            tmp.write_text(text)
            tmp.chmod(0o755)
            os.replace(tmp, path)
    except OSError:
        return None
    with _lock:
        _launchers[bundle] = str(path)
    vouch_soon(bundle)
    return str(path)


_vouching: set[str] = set()


def vouch_soon(bundle: str, *, patience: float = 300.0) -> None:
    """Settle ``bundle`` on a background thread, so its launcher finds it
    vouched for without checking it itself."""
    with _lock:
        # Not skipped for a bundle vouched for before: that may be the copy
        # an update replaced, and the new one needs vouching for.
        if bundle in _vouching:
            return
        _vouching.add(bundle)

    def work() -> None:
        try:
            end = time.monotonic() + patience
            while time.monotonic() < end and not settled(bundle):
                time.sleep(QUIET_SECONDS / 2)
        finally:
            with _lock:
                _vouching.discard(bundle)

    threading.Thread(target=work, name="brindle-app-vouch", daemon=True).start()
