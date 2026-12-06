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
and its engine carries no download's quarantine mark (`_check`: a copy
fresh from the website's disk image has one, which made macOS judge every
hook's start again and offer the app to the Trash, 2026-12-04).
The engine's own processes ask `runnable` before they exec or spawn into a
bundle that changed under them. Commands that outlive this process (hooks, a
pane's trap, an MCP server's command) go through `launcher`: a small script
outside the bundle that starts the engine only when the bundle is the copy
last vouched for. One that isn't it checks itself (and clears of the mark)
as soon as the copy has stopped being written, one launch at a time while
the others wait for its stamp; it waits a while for a copy still being
written, and otherwise fails without starting anything.
"""

from __future__ import annotations

import hashlib
import math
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
# Each tree, with its folders of executables: the files macOS judges at exec.
TREES = {ENGINE: ("bin", "python/bin"), HELPER: ("Contents/MacOS",)}
EXECUTABLE_DIRS = tuple(f"{root}/{rel}" for root, dirs in TREES.items() for rel in dirs)
QUARANTINE = "com.apple.quarantine"
QUIET_SECONDS = 2.0     # how long the key files must have stayed the same before the bundle is checked
VERIFY_SECONDS = 180.0
LAUNCHER_WAIT = 20      # seconds a launcher waits for its bundle to stop being written
CODESIGN = "/usr/bin/codesign"
LS = "/bin/ls"          # what the launcher reads marks with (ls -@)
CLOCK = "/bin/date"     # what the launcher tells the time with (date +%s)
LOCKF = "/usr/bin/lockf"    # what the launcher takes its check's lock with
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


_ENOATTR = 93   # macOS's
# How every file and folder is opened to read or take off its mark: the entry
# itself, never what a link leads to (O_SYMLINK opens the link; without it, a
# link fails to open, so it is never passed over).
# Windows has neither O_NONBLOCK nor O_NOFOLLOW. Nothing here opens anything there (only a macOS app has a
# bundle), but the engine imports this module on every platform, so the names must not fail to load.
_NONBLOCK, _NOFOLLOW = getattr(os, "O_NONBLOCK", 0), getattr(os, "O_NOFOLLOW", 0)
_ENTRY = os.O_RDONLY | _NONBLOCK | getattr(os, "O_SYMLINK", _NOFOLLOW)
_FOLDER = os.O_RDONLY | _NONBLOCK | _NOFOLLOW | getattr(os, "O_DIRECTORY", 0)


def _xattr_calls():
    """libc's fgetxattr and fremovexattr (macOS's signatures): Python's os
    has no xattr calls on macOS."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    get, remove = libc.fgetxattr, libc.fremovexattr
    get.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    get.restype = ctypes.c_ssize_t
    remove.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    remove.restype = ctypes.c_int
    return get, remove, ctypes.get_errno


def _quarantined(fd: int) -> bool:
    """Whether the open file ``fd`` carries the quarantine mark."""
    if sys.platform != "darwin":    # these are macOS's calls (MACOS may be set by a test)
        return False
    get, _, errno = _xattr_calls()
    if get(fd, QUARANTINE.encode(), None, 0, 0, 0) >= 0:
        return True
    err = errno()
    if err == _ENOATTR:
        return False
    raise OSError(err, os.strerror(err))


def _unquarantine(fd: int) -> None:
    """Take the quarantine mark off the open file ``fd``; none there is fine."""
    if sys.platform != "darwin":
        return
    _, remove, errno = _xattr_calls()
    if remove(fd, QUARANTINE.encode(), 0) == 0:
        return
    err = errno()
    if err != _ENOATTR:
        raise OSError(err, os.strerror(err))


def _inside(bundle: str, rel: str) -> str | None:
    """``rel`` in ``bundle`` when it is there, None when it isn't; OSError
    when a link on the way leads out of the bundle."""
    path = os.path.join(bundle, rel)
    if not os.path.lexists(path):
        return None
    if os.path.realpath(path) != os.path.join(os.path.realpath(bundle), rel):
        raise OSError(f"{path} leads outside the app")
    return path


def _raise(error: OSError) -> None:
    raise error


Snapshot = dict[tuple[str, str], tuple[int, ...]]


def _open_trees(bundle: str) -> dict[str, int]:
    """``bundle``'s engine and helper folders, open (the helper only when the
    app has one); OSError when either leads out of the bundle."""
    roots: dict[str, int] = {}
    try:
        for rel in TREES:
            path = _inside(bundle, rel)
            if path is not None:
                roots[rel] = os.open(path, _FOLDER)
    except OSError:
        _close(roots)
        raise
    return roots


def _close(roots: dict[str, int]) -> None:
    for fd in roots.values():
        os.close(fd)


def _entries(roots: dict[str, int]):  # posix-only: only a macOS app's bundle is walked (own_bundle() is None elsewhere)
    """Each tree's folder (``roots``: open folders) and every file and folder
    under it, never through a link: its place, an open fd, and whether it is
    one of the engine's executables. Raises OSError when any part can't be
    read, rather than passing over it."""
    for rel, root in roots.items():
        yield (rel, "."), root, False
        for folder, dirs, files, folder_fd in os.fwalk(".", dir_fd=root, onerror=_raise):
            here = os.path.normpath(folder)
            for name in dirs + files:       # a linked folder is listed, never entered
                fd = os.open(name, _ENTRY, dir_fd=folder_fd)
                try:
                    yield (rel, os.path.normpath(os.path.join(here, name))), fd, here in TREES[rel]
                finally:
                    os.close(fd)


def _identity(fd: int) -> tuple[int, ...]:
    """What changes when a file is replaced or written (not when its mark comes off)."""
    st = os.fstat(fd)
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns


def _snapshot(roots: dict[str, int]) -> tuple[Snapshot, bool]:
    """Every entry of the trees, by its place, and whether any carries the mark."""
    seen: Snapshot = {}
    marked = False
    for key, fd, _ in _entries(roots):
        seen[key] = _identity(fd)
        marked = _quarantined(fd) or marked
    return seen, marked


def _trees_marked(bundle: str) -> bool:
    """Whether anything in ``bundle``'s engine or helper carries the mark:
    what a start from a copy vouched for checks too, as the mark leaves the
    fingerprint as it was. True when that can't be told."""
    try:
        roots = _open_trees(bundle)
    except OSError:
        return True
    try:
        return _snapshot(roots)[1]
    except OSError:
        return True
    finally:
        _close(roots)


def _release(roots: dict[str, int], checked: Snapshot) -> None:
    """Take the mark off everything in ``roots``, the executables last (as
    the app's own clear_quarantine does): one that couldn't be cleared
    leaves them marked. Only off the entries ``checked`` holds, each as it
    was then: anything added or replaced since raises OSError before its mark
    is touched."""
    for executables in (False, True):
        for key, fd, executable in _entries(roots):
            if checked.get(key) != _identity(fd):
                raise OSError(f"{key[1]} in {key[0]} changed after the copy was checked")
            if executable == executables:
                _unquarantine(fd)


def _check(bundle: str, print_: str, verify: Callable[[str], bool]) -> bool:
    """Whether ``bundle`` passes its signature (``verify``) and carries no
    download's quarantine mark, which makes macOS judge each program again
    when it is started (and, while the app was being replaced, offer to move
    it to the Trash, 2026-12-04). The mark is taken off a copy that is this
    engine's own and whose signature passed, as the app does at its launch;
    anyone else's is left marked. All of it is the one copy: its trees are
    held open from before the signature check, every entry in them is
    recorded before it and must be the same after it, the mark is read and
    taken off through the open trees and only off entries still as recorded,
    and a copy or entry replaced meanwhile fails. Every part of the trees is
    read; any that can't be fails."""
    try:
        roots = _open_trees(bundle)
    except OSError:
        return False
    try:
        if ENGINE not in roots:
            return False

        def same() -> bool:
            return fingerprint(bundle) == print_ and all(
                os.path.samestat(os.fstat(fd), os.lstat(os.path.join(bundle, rel))) for rel, fd in roots.items())

        before, _ = _snapshot(roots)
        if not (verify(bundle) and same()):
            return False
        checked, marked = _snapshot(roots)
        if checked != before:
            return False    # changed while its signature was checked
        if marked:
            if bundle != own_bundle():
                return False
            _release(roots, checked)
            after, marked = _snapshot(roots)
            if marked or after != checked:
                return False
        return same()       # still the copy that passed: not replaced while it was cleared
    except OSError:
        return False        # still marked, or changed: nothing may start from it
    finally:
        _close(roots)


def _dir(home: Path | None = None) -> Path:
    if home is None:
        from brindle.config import brindle_home

        home = brindle_home()
    return home / "bin"


def _slot(bundle: str) -> str:
    return "engine-" + hashlib.sha256(bundle.encode()).hexdigest()[:12]


def stamp_path(bundle: str, home: Path | None = None) -> Path:
    """Where the fingerprint last vouched for is kept, for the launcher and
    for other processes of this install. Only a check that also took off (or
    found no) quarantine mark writes it: a stamp under an earlier name may
    vouch for a marked copy, so it is never read."""
    return _dir(home) / (_slot(bundle) + ".released")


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
    long enough and only that check is left. A copy vouched for with the
    quarantine mark anywhere in its engine or helper (which leaves the
    fingerprint as it was) is checked again."""
    print_ = fingerprint(bundle)
    sealed = signed(bundle)
    clean = print_ is not None and not _trees_marked(bundle)
    with _lock:
        if print_ is None:
            _watching.pop(bundle, None)
            return print_, False
        if clean and (_verified.get(bundle) == print_ or (sealed and _vouched(bundle) == print_)):
            _verified[bundle] = print_
            return print_, True
        seen = _watching.get(bundle)
        now = clock()
        if seen is None or seen[0] != print_:
            _watching[bundle] = (print_, now)
            return print_, False
        if now - seen[1] < QUIET_SECONDS:
            return print_, False
        if not sealed and clean:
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
        passed = print_ is not None and _check(bundle, print_, verify or _codesign)
    finally:
        _verifying.release()
    if not passed:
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
# Whether anything in the folders given after ls's flags carries a download's
# quarantine mark, which brindle's engine (never this script) takes off its
# own copy once it is checked: macOS judges each marked program again when it is started, and
# offers to move the whole app to the Trash. Yes when that can't be told (a
# link, a part that can't be read), so nothing marked is passed over.
marked() {{
  flags=$1
  shift
  for d in "$@"; do
    [ -L "$d" ] && return 0
    [ -e "$d" ] || continue
    out=$({ls} $flags "$d" 2>/dev/null) || return 0
    case $out in *{quarantine}*) return 0 ;; esac
  done
  return 1
}}
# Whether this copy is the one vouched for. Only the executables here, as this
# runs at every hook's start (all of the engine takes 0.2-0.4 s). A
# download's mark always comes with new files, which change the fingerprint
# and send the start down the full check below; only a mark put by hand on a
# file of a copy already vouched for keeps the fingerprint, and then it is
# the programs macOS judges that matter. The fingerprint is read again after
# that scan: a copy that arrived during it isn't the one vouched for, and
# must not be started.
vouched() {{
  now=$(print) || now=
  [ -n "$now" ] && [ "$now" = "$(/bin/cat "$STAMP" 2>/dev/null)" ] && ! marked -lA@ {executable_dirs} \\
    && [ "$(print)" = "$now" ]
}}
# Whether the copy has stopped being written: its key files are all there and
# none has changed for a while. Sets t, the time now.
quiet() {{
  [ -n "$now" ] && t=$({clock} +%s) && newest=$(/usr/bin/stat -L -f %c "$APP/{plist}" "$APP/{seal}" "$PY" \\
    | /usr/bin/sort -n | /usr/bin/tail -n 1) && [ -n "$newest" ] && [ $((t - newest)) -ge {quiet} ]
}}
# The trees' folders themselves and all under them carry no mark.
clean() {{ ! marked -ldA@ {trees} && ! marked -lRA@ {trees}; }}
# Every entry of the trees, as what changes when one is replaced or written.
entries() {{ {ls} -liRAT {trees} 2>/dev/null; }}
# Check all of the copy here (it only reads the copy) and vouch for it, but
# only a copy that carries no download's mark. The launcher never takes a
# mark off: a shell can't bind that to the very files whose signature passed
# (it can't hold them open as the engine does, nor open a link itself), so a
# marked copy is left to the engine, which clears it through its open files
# once the signature passes and stamps it, and to the app at its launch. The
# trees are listed before the signature check and must be the same after it:
# a copy written meanwhile isn't the one checked, and isn't stamped.
verify() {{
  # Only the copy just looked at (now), as it was until its trees were
  # listed: one replaced since hasn't been seen quiet, and isn't checked
  # here (status 2). Nor is a check that failed while the copy changed under
  # it, or one of a marked copy (the engine's to release), a failure of the
  # copy checked (2 again, not 1).
  before=$(print) && [ -n "$before" ] && [ "$before" = "$now" ] || return 2
  listed=$(entries)
  [ "$(print)" = "$before" ] && clean || return 2
  check_copy && return 0
  clean && [ "$(print)" = "$before" ] && return 1
  return 2
}}
check_copy() {{
  {codesign} --verify --deep --strict "$APP" >/dev/null 2>&1 && [ "$(entries)" = "$listed" ] && clean || return 1
  # The fingerprint is read last, after the scan: a copy replaced during the
  # scan isn't the one checked, and must not be stamped or started.
  after=$(print) && [ "$before" = "$after" ] || return 1
  printf '%s\\n' "$after" > "$STAMP.$$" 2>/dev/null && /bin/mv -f "$STAMP.$$" "$STAMP" 2>/dev/null
}}
# Whether a check of this same copy (its fingerprint, in now) failed since
# this launch began waiting for one, or moments before: the lock file keeps
# when it ended and the fingerprint it checked. Such a failure is final for
# every launch that waited for it, to its last try; one that came later
# checks the copy again once it has had a while to be finished. Yes when the
# time can't be told. Sets t, the time now.
failed_lately() {{
  t=$({clock} +%s) || return 0
  tried=$(/usr/bin/head -n 1 "$LOCK" 2>/dev/null)
  case $tried in ''|*[!0-9]*) return 1 ;; esac
  [ "$(/usr/bin/tail -n +2 "$LOCK" 2>/dev/null)" = "$now" ] && {{ [ "$tried" -ge "$begun" ] || [ $((t - tried)) -lt {quiet} ]; }}
}}
# One check at a time, under a lock next to the stamp (held while fd 9 is
# open, and let go however this ends); none without it. Under the lock the
# copy is looked at again, as it may have changed while this waited: a
# launch that waited starts from the stamp the check before it left, and
# checks the copy only if it is (still, or again) quiet and no check of the
# same copy failed while it waited, so the hooks of one update run codesign
# once between them. The last try skips only the quiet wait. A failure is
# kept against the fingerprint checked, not the one first looked at.
attempt() {{
  {{
    if {lockf} -s 9 2>/dev/null && ! vouched && {{ [ "$1" = last ] || quiet; }} && ! failed_lately; then
      verify
      [ $? = 1 ] && t=$({clock} +%s) && printf '%s\\n%s\\n' "$t" "$before" > "$LOCK"
    fi
  }} 9>>"$LOCK"
}}
# Start the engine as the app and its own command line do: isolated (-I: no
# PYTHONPATH or other PYTHON* settings, no user site-packages, so no
# sitecustomize from outside the app, nothing from the current folder), and
# writing no bytecode into the signed app (-B).
start() {{ exec "$PY" -I -B -m brindle "$@"; }}
LOCK="$STAMP.lock"
begun=
tries=0
while :; do
  vouched && start "$@"
  # When this launch began waiting for a check (0, so no failure is ever
  # repeated by it, when the time can't be told).
  [ -n "$begun" ] || begun=$({clock} +%s)
  case $begun in ''|*[!0-9]*) begun=0 ;; esac
  # Nothing vouched for this copy: once it has stopped being written, check
  # it here at once rather than waiting out the polls for the engine to. A
  # marked copy isn't checked here: the polls wait for the engine's stamp.
  if [ "$tries" -ge {polls} ]; then
    attempt last
    vouched && start "$@"
    break
  fi
  if quiet; then
    attempt
    vouched && start "$@"
  fi
  tries=$((tries + 1))
  /bin/sleep 0.5
done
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
                           unavailable=UNAVAILABLE, quarantine=QUARANTINE, ls=LS, clock=CLOCK, lockf=LOCKF,
                           quiet=math.ceil(QUIET_SECONDS),
                           executable_dirs=" ".join(f'"$APP/{rel}"' for rel in EXECUTABLE_DIRS),
                           trees=" ".join(f'"$APP/{rel}"' for rel in TREES))


def launcher() -> str | None:
    """The script that starts this engine from outside its bundle, written if
    it isn't there; None when this engine isn't a signed app's (then commands
    name the interpreter, as before), or the script can't be written. An app
    that was signed when this engine started gets its launcher also while
    the seal is gone, as it is for a while when the app is being replaced:
    that is just when nothing may name the engine in the bundle instead."""
    bundle = own_bundle()
    if bundle is None or bundle == _STARTED_UNSIGNED:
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


def replaced() -> None:
    """The install this engine runs from changed under it (`upgrade.install`
    saw it). When that install is an app, settle the copy now there on a
    background thread: a downloaded copy keeps its quarantine mark until this
    engine takes it off, and the launcher hooks start waits for that, never
    taking a mark off itself."""
    bundle = own_bundle()
    if bundle is not None:
        vouch_soon(bundle, again=True)


_vouching: set[str] = set()
_again: set[str] = set()     # bundles asked for again while their thread was still running
_vouch_done = threading.Condition(_lock)


def vouch_soon(bundle: str, *, patience: float = 300.0, again: bool = False) -> None:
    """Settle ``bundle`` on a background thread, so its launcher finds it
    vouched for without checking it itself, giving up after ``patience``.
    ``again``: the install was seen replaced (`replaced`), not merely asked
    about (`ready`, which asks on every start it holds back): a thread still
    running then looks again before it ends, with its own patience for the
    new copy, as its last look may have found the copy before it settled."""
    with _lock:
        # Not skipped for a bundle vouched for before: that may be the copy
        # an update replaced, and the new one needs vouching for.
        if bundle in _vouching:
            if again:
                _again.add(bundle)
            return
        _vouching.add(bundle)
    deadline = [time.monotonic() + patience]
    held = [True]     # this thread's registration, let go of exactly once

    def let_go() -> None:
        # Under _lock. Once let go, the bundle may be another thread's.
        if held[0]:
            held[0] = False
            _vouching.discard(bundle)
            _vouch_done.notify_all()

    def done() -> bool:
        if time.monotonic() < deadline[0] and not settled(bundle):
            return False
        with _lock:
            # Seen replaced meanwhile: look again before letting go, under
            # the same lock the ask takes, so no ask falls in between.
            if bundle not in _again:
                let_go()
                return True
            _again.discard(bundle)
        deadline[0] = max(deadline[0], time.monotonic() + patience)
        return False

    def work() -> None:
        try:
            while not done():
                time.sleep(QUIET_SECONDS / 2)
        finally:
            with _lock:
                let_go()    # only if it failed before letting go itself

    threading.Thread(target=work, name="brindle-app-vouch", daemon=True).start()


def settling() -> bool:
    """Whether a thread is still settling the app this engine runs from: a
    process about to exit for an update waits for it (it ends within its
    patience), or the copy it would have released keeps its mark."""
    bundle = own_bundle()
    with _lock:
        return bundle is not None and bundle in _vouching


def vouch_for_restart() -> None:
    """Start or join the background vouch of this engine's app."""
    bundle = own_bundle()
    if bundle is not None:
        vouch_soon(bundle)


def wait_for_vouch(remaining: float) -> None:
    """Wait for this app's background vouch within the existing exit budget."""
    bundle = own_bundle()
    if bundle is None:
        return
    with _vouch_done:
        _vouch_done.wait_for(lambda: bundle not in _vouching, remaining)
