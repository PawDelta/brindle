"""A best-effort daily install ping, gated by the current privacy notice."""

from __future__ import annotations

import base64
import datetime as _dt
import errno
import hashlib
import http.client
import ipaddress
import json
import os
import platform
import random
import re
import secrets
import select
import selectors
import socket
import stat
import sys
import threading
import time
import urllib.parse
import urllib.request
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from brindle import airgap, config, filelock, telemetry_region

# The telemetry contract (pawdelta-web docs/telemetry.md) sets this, the
# server's and the app's together; a change shows the notice again.
POLICY_VERSION = "2026-12-02"
POLICY_URL = "https://getbrindle.io/privacy/"
# The notice a command shows: to a person who saw no policy version yet, and
# to one who saw an older one (notice_text).
NOTICE = f"brindle's privacy policy: {POLICY_URL}"
NOTICE_CHANGED = f"brindle's privacy policy has changed: {POLICY_URL}"
# What a command asks below it where the region requires an opt-in (cli_trigger).
OPT_IN_QUESTION = "Share basic usage data? (y/n)"
# active-ping.json: an explicit opt-in (`brindle privacy on`, y at a command's
# question, the app's switch), "granted", and its local day (CONSENT_AT). Where
# the region requires one, nothing is sent without it; seeing the notice isn't one.
CONSENT = "consent"
CONSENT_AT = "consent_at"
# The policy at which this grant answered the notice, for _share_local_seen.
CONSENT_NOTICE = "consent_notice"
GRANTED = "granted"
# Seconds one request gets in all: name lookup, connecting (a proxy's tunnel
# and TLS included), writing it and its answer (_connect, _request, _answer).
NETWORK_DEADLINE = 5.0
ACTIVE_DEADLINE = 3.0
# Seconds the daemon gives one repo's config read (_read_repo): a path on a
# network mount that doesn't answer counts as unknown, never waited on.
REPO_READ_LIMIT = 2.0
# Seconds a repo's verdict (air gap, ping allowed), read holding no lock, is
# used again before it is read again (_repo_verdict): one slow mount isn't
# read, REPO_READ_LIMIT each time, by every check of one send.
REPO_CACHE_SECONDS = 5.0
# A check made holding the state's or the dispatch lock reads no repo config:
# it uses the verdict read before the lock was taken, if no older than this,
# and otherwise fails closed (a repo it knows nothing of now holds the send).
REPO_SNAPSHOT_AGE = 60.0
# Seconds a count, a funnel step's record or an opt-out's write waits for the
# state's lock (count, record_funnel, note_environment_opt_out): past it, the
# count or step is let go and the opt-out is queued (OPT_OUT_QUEUED).
LOCK_WAIT = 2.0
# Signs that a coding agent, not a person, runs this command (agent_marker):
# the variables only an agent sets for the commands it runs, set to anything
# but an empty value (never one a person sets for it, such as CODEX_HOME,
# which a profile may export to every terminal). The notice isn't shown or
# recorded then, nor shown under a terminal wrapper (TERM=dumb: agent_terminal).
# Codex's, as its source sets them (openai/codex): codex-rs/core/src/spawn.rs
# (CODEX_SANDBOX, CODEX_SANDBOX_NETWORK_DISABLED), the thread's id in every
# command's environment (codex-rs/protocol/src/shell_environment.rs), and
# the npm launcher's (codex-cli/bin/codex.js), which the native CLI inherits.
AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CURSOR_AGENT", "AI_AGENT", "GEMINI_CLI", "QWEN_CODE",
             "OPENCODE", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID",
             "CODEX_MANAGED_BY_NPM", "CODEX_MANAGED_BY_BUN", "CODEX_MANAGED_BY_PNPM", "CODEX_MANAGED_BY_VITE_PLUS",
             "CODEX_MANAGED_PACKAGE_ROOT")
# Ping v2's closed value sets (the contract's telemetry.SURFACES, OSES, AGES).
SURFACES = ("app", "cli")
OSES = {"Darwin": "mac", "Linux": "linux", "Windows": "windows"}
VERSION_MAX_CHARS = 20
_NUM = r"(?:0|[1-9][0-9]*)"
_PRE = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_BUILD = r"[0-9A-Za-z-]+"
# SemVer 2.0.0, ASCII only, used with fullmatch: the client never reformats a
# version that isn't one (a PEP 440 "0.7.0rc1" is left out).
VERSION_RE = re.compile(rf"{_NUM}\.{_NUM}\.{_NUM}(?:-{_PRE}(?:\.{_PRE})*)?(?:\+{_BUILD}(?:\.{_BUILD})*)?",
                        re.ASCII)
# The day a surface last claimed its ping, per surface.
LAST_SENT = {"cli": "last_sent", "app": "last_sent_app"}
# Last confirmed rolling count by backend, using UTC days across both surfaces and id changes.
ROLLING_COUNTED = "rolling_counted"
ROLLING_COUNTED_HEADER = "X-Rolling-Counted"
SINCE_MAX = 31
# The install id is replaced at least this often, whatever its use.
ROTATE_DAYS = 365
FUNNEL_STEPS = ("opened", "sign_in_shown", "signed_in", "first_session")
FUNNEL = "funnel"                   # active-ping.json: {step: {"day": <local date>|None, "sent": bool}}
# active-ping.json: the forget requests still to go, [{"install": <old id>, "base": <backend>}]
FORGET_PENDING = "forget_pending"
FORGET_TRIED = "forget_tried"       # the local day the pending forgets were last tried
# Any one set to any of these turns the ping off, in the environment or in
# the login shell the desktop app's daemon reads (login_shell_env, never
# an interactive one), and is kept once seen (note_environment_opt_out).
OPT_OUTS = ("BRINDLE_NO_ACTIVE_PING", "DO_NOT_TRACK", airgap.ENV)
_YES = frozenset({"1", "true", "yes", "on"})
ENV_OPT_OUT = "environment_opt_out"     # active-ping.json: an opt-out kept from an environment
# active-ping.json: the staff answer a command or the app's session kept for
# the send, with its backend, sign-in mark and key in the staff answer file.
# The send itself never reads the credentials (learn_staff, note_staff). The mark
# is the sign-in marker's content (auth.signin_marker), which every login,
# logout and org switch replaces: an answer kept for an earlier sign-in counts
# for nothing.
STAFF = "staff"
# active-ping.json: whether a sign-in was stored, {"signin": <mark>, "value":
# <bool>}, kept by the same trigger apart from the staff answer (ping v2's
# signed_in field), for the sign-in the marker names: never read by the send.
SIGNED_IN = "signed_in"
# A key earlier releases kept (a send that found no staff answer waited an
# hour): a claim drops it.
UNKNOWN_AT = "staff_unknown_at"
# active-ping.json: the sign-in mark whose staff answer a trigger already
# looked for (_ask_staff): answered or not, its sends no longer wait.
STAFF_ASKED = "staff_asked"
# Seconds a trigger waits for the refresh lock to learn the staff answer
# (learn_staff): a command isn't held up behind another process's refresh.
LEARN_WAIT = 2.0
# How long a send waits after its trigger, in seconds, chosen at random each
# time: the app's (its daemon's) after the app's launch, a command's (its
# detached helper's) after the command.
APP_DELAY = (5 * 60.0, 30 * 60.0)
CLI_DELAY = (60.0, 10 * 60.0)
# The day the first ping (v1) shipped: an id made before ping v2, which kept no
# creation day, is taken as made then (the earliest it can be), never as made
# on the day this release first ran, which would push its rotation back.
PRE_V2_CREATED = "2026-11-28"
# active-ping.json: the backends the current id was sent to, {"install": <id>,
# "bases": [<base url>, ...]}, added in the locked write that claims a send
# (the ping's claim first). A forget request goes to each (forget).
SENT_TO = "sent_to"
# active-ping.json: the id a forget made, which never creates an install
# record on the server: its pings leave out ``new``.
FORGET_ROTATED = "forget_rotated"
# active-ping.json: the id whose ping was answered with a 2xx; usage batches
# go only for it (pinged). The day's claim (last_sent) is made before the
# ping goes, so it can't say this.
PING_OK = "ping_ok"
# A funnel step's mark: the time (epoch seconds) from which it may be sent,
# a random while (APP_DELAY) after it was recorded with the notice seen, or
# after the notice was seen (_acknowledge); none while the notice isn't.
FUNNEL_AFTER = "after"
# active-ping.json: repo roots the daemon knew of only through the usage spool
# (usage_events.spool_roots), air-gapped when a disable purged the spool, kept
# with the forget requests waiting: while one of them is still air-gapped,
# the daemon's forget requests stay home. Dropped once none waits.
FORGET_VETO = "forget_airgap_roots"
# The variables CI services set: CI itself (most of them), and the ones of
# services that don't, or didn't always. In CI nothing is sent (in_ci).
CI_ENV = ("CI", "CONTINUOUS_INTEGRATION", "BUILDKITE", "CIRCLECI", "GITHUB_ACTIONS", "GITLAB_CI",
          "JENKINS_URL", "TEAMCITY_VERSION", "TF_BUILD", "TRAVIS", "APPVEYOR",
          "BITBUCKET_BUILD_NUMBER", "CODEBUILD_BUILD_ID", "DRONE", "SEMAPHORE")
_NOT_SET = frozenset({"", "0", "false", "no", "off"})
# active-ping.json: the time (epoch seconds) the current notice was recorded
# as seen: a send waiting for its while starts it again from then (send_later).
NOTICE_AT = "notice_seen_at"
# active-ping.json: which notice was seen ("default", or OPT_IN: the one
# that asks for the opt-in the region requires), _notice_current.
NOTICE_KIND = "notice_kind"
OPT_IN = "opt_in"
# active-ping.json: the time (epoch seconds) before which no send for the
# current id goes, a random while after a forget request was sent, so an old
# id's forget and the new id's ping never go one right after the other.
QUIET_UNTIL = "quiet_until"
# active-ping.json: no request goes before this (a time.time()), the random
# while (APP_DELAY from the app's notice, CLI_DELAY from a command's) after
# the current notice was recorded: checked at every claim and every write.
NOT_BEFORE = "first_send_after"
# active-ping.json: no forget request goes before this (not forced), a
# random while after the new id's ping was written: the two never go one
# right after the other, whichever goes first.
FORGET_AFTER = "forget_after"


def agent_marker(environ) -> str | None:
    """The first coding-agent marker (AGENT_ENV) set to a value in
    ``environ``, or None."""
    return next((name for name, value in environ.items() if value.strip() and name in AGENT_ENV), None)


def agent_terminal() -> bool:
    """Whether a coding agent or a terminal wrapper (TERM=dumb) seems to run
    this process: then nobody is there to read the notice. A turn-on asks
    only agent_marker: a person's TERM=dumb (Emacs's shell) refuses none."""
    if (os.environ.get("TERM") or "").strip().lower() == "dumb":
        return True
    return agent_marker(os.environ) is not None


def in_ci() -> bool:
    """A CI job: no ping, usage batch or funnel step goes from it, and a
    forget request only from an explicit ``brindle privacy forget|off``."""
    return any((os.environ.get(name) or "").strip().lower() not in _NOT_SET for name in CI_ENV)


def _state_path() -> Path:
    return config.brindle_home() / "active-ping.json"


def _now() -> float:
    return time.time()


_WINDOWS = sys.platform == "win32"


def _waiter_name() -> str:
    return f"{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(8)}"


class _FifoWaiter:
    """A waiting send's own wake-up, which any process can deliver: a FIFO
    of its own in _waiters_dir (the waiter keeps both its ends open, so it
    blocks until a byte comes; one left by a process that ended has no
    reader, and the next wake removes it). _wake_waiting_sends writes a byte
    to each: the daemon's sends, a command's detached helper and this
    process's threads alike learn that the notice was recorded.

    The FIFO is made under a hidden name (a leading dot, which wakes pass
    over), its ends opened, and only then renamed into place: a wake never
    finds it without its reader and takes it for a stale one. The wait is a
    selector's (kqueue, epoll), which takes any descriptor, however high."""

    def __init__(self) -> None:
        if not hasattr(os, "mkfifo"):
            raise OSError("this system has no FIFOs")
        folder = _waiters_dir()
        folder.mkdir(parents=True, exist_ok=True)
        name = _waiter_name()
        hidden, self.path = folder / f".{name}", folder / name
        os.mkfifo(hidden, 0o600)
        opened: list[int] = []
        self._selector: selectors.BaseSelector | None = None
        try:
            nonblocking = getattr(os, "O_NONBLOCK", 0)      # always there once mkfifo is
            opened.append(os.open(hidden, os.O_RDONLY | nonblocking))
            opened.append(os.open(hidden, os.O_WRONLY | nonblocking))
            self._read, self._write = opened
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._read, selectors.EVENT_READ)
            os.rename(hidden, self.path)
        except BaseException:
            hidden.unlink(missing_ok=True)
            if self._selector is not None:
                self._selector.close()
            for fd in opened:
                os.close(fd)
            raise

    def wait(self, seconds: float) -> bool:
        """Until a wake comes (True; every byte waiting is taken) or ``seconds`` pass."""
        assert self._selector is not None
        if not self._selector.select(max(0.0, seconds)):
            return False
        try:
            while os.read(self._read, 4096):
                pass
        except BlockingIOError:
            pass
        return True

    def close(self) -> None:
        self.path.unlink(missing_ok=True)
        if self._selector is not None:
            self._selector.close()
        os.close(self._write)
        os.close(self._read)


class _EventWaiter:
    """The waiter on Windows, which has no FIFOs: a named event of its own
    (wake_event: auto-resetting; only this user can open it, set it or
    wait on it), its name an empty private file in _waiters_dir.
    _wake_waiting_sends sets the event of each name it finds there; a name
    whose event is gone (the kernel frees it when its process ends) is
    removed.

    The event is made first and the file only then: a wake never finds a
    name without its event and takes it for a stale one."""

    def __init__(self) -> None:
        from brindle import private_file, wake_event

        folder = _waiters_dir()
        folder.mkdir(parents=True, exist_ok=True)
        name = _waiter_name()
        self.path = folder / name
        self._event = wake_event.create(name)
        try:
            os.close(private_file.create(self.path))
        except BaseException:
            wake_event.close(self._event)
            raise

    def wait(self, seconds: float) -> bool:
        """Until a wake comes (True; the event resets) or ``seconds`` pass."""
        from brindle import wake_event

        return wake_event.wait(self._event, seconds)

    def close(self) -> None:
        from brindle import wake_event

        self.path.unlink(missing_ok=True)
        wake_event.close(self._event)


# This system's waiter: on POSIX a FIFO, on Windows a named event.
_Waiter = _EventWaiter if _WINDOWS else _FifoWaiter


class _Unwoken:
    """A wait no wake reaches (a waiter couldn't be set up): it ends on time."""

    def __init__(self) -> None:
        self._never = threading.Event()

    def wait(self, seconds: float) -> bool:
        return self._never.wait(max(0.0, seconds))

    def close(self) -> None:
        pass


def _waiters_dir() -> Path:
    return _state_path().with_name("active-ping-waiters")


# The waiter of the thread waiting now (_wait_for), for _wait.
_waiting = threading.local()


def _wait(seconds: float) -> None:
    """Wait ``seconds``, or until the notice is recorded in any process
    (_wake_waiting_sends), on the waiter _wait_for made."""
    _waiting.waiter.wait(seconds)


def _wait_for(ready, until: float) -> None:
    """Wait, holding nothing of this module's, until ``ready()`` or until
    _now() reaches ``until``. The waiter is in place before ``ready`` is
    first checked, so a notice recorded (in this process or another) between
    a check and the wait wakes the wait at once: it can't go unseen."""
    try:
        waiter: _FifoWaiter | _EventWaiter | _Unwoken = _Waiter()
    except OSError:     # no waiter could be made: the wait still ends on time, unwoken
        waiter = _Unwoken()
    _waiting.waiter = waiter
    try:
        while not ready():
            left = until - _now()
            if left <= 0:
                return
            _wait(left)
    finally:
        _waiting.waiter = None
        waiter.close()


def _delay(app: bool) -> float:
    return random.uniform(*(APP_DELAY if app else CLI_DELAY))


# How many of this module's locks this thread holds (_locked).
_held = threading.local()


def _holding() -> bool:
    return getattr(_held, "depth", 0) > 0


def _guarded() -> bool:
    """Whether this thread holds the state's, the dispatch or the forget
    dispatch lock, under which no repo config is read (_repo_verdict)."""
    return getattr(_held, "guards", 0) > 0


@contextmanager
def _locked(path: Path, *, blocking: bool = False, until: float | None = None, shell: bool = True):
    # The daemon's read of the login shell takes the state's lock when it
    # finds an opt-out (login_shell_env.load): it is waited for before this
    # thread takes its first lock, and never while it holds one (the reads
    # made under a lock don't wait: _shell_wait), so neither waits on the other.
    # ``shell`` False: a caller that holds another lock (the refresh lock)
    # doesn't wait for it, and waits for this lock only until ``until``.
    from brindle import login_shell_env

    if shell and not _holding():
        login_shell_env.wait_loaded()
    # Lock a separate inode so atomic replacement of the state preserves the lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if until is not None:
            # A request's: waited for only until its deadline (``until``,
            # monotonic), which a disable or a slow repo read holding it can't push back.
            _flock_until(fd, until)
        else:
            filelock.acquire(fd, blocking=blocking)
        guards = int(path in (_state_path(), _dispatch_path(), _forget_dispatch_path()))
        _held.depth = getattr(_held, "depth", 0) + 1
        _held.guards = getattr(_held, "guards", 0) + guards
        try:
            if path == _state_path():
                # A disable that timed out goes first (_record_opt_out); one
                # that can't be carried out stops this holder (fails closed).
                _drain_disables()
            yield
        finally:
            _held.depth -= 1
            _held.guards -= guards
    finally:
        os.close(fd)


def _flock_until(fd: int, until: float) -> None:
    """Take ``fd``'s lock by ``until`` (monotonic), or raise TimeoutError.
    The wait is a thread's of its own, on a descriptor of its own that
    shares ``fd``'s open file (so the lock it takes is ``fd``'s); a lock it
    gets after the caller gave up is let go at once."""
    if not filelock.acquire_within(fd, max(0.0, until - time.monotonic())):
        raise TimeoutError("past the request's deadline, waiting for a lock")


def _dispatch_path() -> Path:
    # Its lock (active-ping-dispatch.lock) is held by a request from its last
    # check to its answer (post, _send_claimed), and taken by a disable before
    # the state's lock (_disabling): a disable waits for the request in flight,
    # at most NETWORK_DEADLINE, and none starts after it.
    return _state_path().with_name("active-ping-dispatch.json")


# Seconds a disable waits for the dispatch and the state's lock: a request in
# flight holds the first NETWORK_DEADLINE at most, a state write far less.
DISABLE_WAIT = NETWORK_DEADLINE + LOCK_WAIT


class _Busy(Exception):
    """A disable that didn't get its locks within DISABLE_WAIT (_disabling)."""


@contextmanager
def _disabling(disables: bool = True, *, wait: float | None = None):
    """The state's lock, for a write that turns something off (``disables``):
    taken after the dispatch lock, so a request already checked and on its way
    finishes first, and every one checked after sees the disable. A disable
    waits for them ``wait`` seconds (DISABLE_WAIT) at most, never for good: past
    that, _Busy, and its caller records the opt-out without them (_record_opt_out)."""
    until = time.monotonic() + (DISABLE_WAIT if wait is None else wait) if disables else None
    with ExitStack() as held:
        try:
            if disables:
                held.enter_context(_locked(_dispatch_path(), blocking=True, until=until))
            held.enter_context(_locked(_state_path(), blocking=True, until=until))
        except TimeoutError:
            raise _Busy() from None
        yield


def _record_opt_out(*, enabled: bool | None, usage_stats: bool | None, forget: bool = False) -> None:
    """A disable that didn't get the locks in time (_Busy): its switch is
    written to the person's settings without them (an opt-out always is),
    which every send weighs again under the state's lock before it goes,
    and what it purges (and a switch-off's forget) is queued (_queue_disable)
    for whoever takes the state's lock next, before anything can go. In two
    steps around the settings' write: the intent is published first, with
    the switches it ``awaits`` (a holder that comes before the write leaves
    it be, as those switches still allow what it does, and its purge comes
    after), then marked ready (_READY, beside it) once the switch-off is
    written. One whose switches already read off is carried out unmarked
    (_drain_disables): one left by a process that stopped between the two."""
    from brindle import usage_events

    usage_off = usage_stats is False or (enabled is False and usage_events.opted_in())
    awaits = [key for key, off in (("active_ping", enabled is False), ("usage_stats", usage_off)) if off]
    queued = _queue_disable(awaits=awaits, steps=enabled is False, consent=enabled is False,
                            usage=enabled is False or usage_stats is False, forget=forget)
    if enabled is False:
        config.update_user("active_ping", lambda _: False, opt_out=True)
    if usage_off:
        config.update_user("usage_stats", lambda _: False, opt_out=True)
    if queued is not None:
        # The intent itself never moves (a drain that has it in hand keeps
        # it): readiness is a marker of its own, harmless once it is gone.
        try:
            os.close(os.open(queued.with_suffix(_READY), os.O_CREAT | os.O_WRONLY, 0o600))
        except OSError:
            pass


# The disables that didn't get the state's lock in time (_record_opt_out,
# purge_after_disable): one file each, in this folder beside the state, each
# published whole (a temp file replaced into place), taking no lock and
# never moved or rewritten after, so none waits on another and none is lost
# or carried out twice; carried out, each in turn, by the next holder of the
# state's lock (_drain_disables), which consumes it by deleting it.
DISABLES_QUEUED = "active-ping-disables"
_INTENT, _READY = ".json", ".ready"


def _disables_dir() -> Path:
    return _state_path().with_name(DISABLES_QUEUED)


def _queue_disable(**intent) -> Path | None:
    """Publish one disable's parts that need the state's lock: ``steps``
    (drop the unsent funnel steps), ``consent`` (withdraw it), ``usage``
    (the whole spool, as a user-level disable purges it), ``root`` with
    ``airgapped`` (one repo's entries, its air gap as read before: a repo
    disable's), ``spool`` with ``known`` (the whole spool, keeping the air
    gaps read before: a repo disable whose root couldn't be resolved) and
    ``forget`` (a switch-off's forget request and new id). ``awaits``: the
    user switches whose write is still to come (_record_opt_out); none,
    ready at once. Returns the file published."""
    folder = _disables_dir()
    path = folder / f"{time.time_ns():020d}-{secrets.token_hex(8)}{_INTENT}"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        config._replace_json(path, intent)
    except (OSError, ValueError):
        return None
    return path


def _queued_disables() -> list[Path]:
    try:      # in the order published; never a temp file still being written
        return sorted(_disables_dir().glob("*" + _INTENT), key=lambda path: path.name)
    except OSError:
        return []


def _intent_ready(queued: Path, intent: dict) -> bool:
    """Marked ready once its switch-off was written, or its switches read
    off now (none awaited: ready from the start)."""
    return queued.with_suffix(_READY).exists() or _switched_off(intent.get("awaits") or [])


def _switched_off(keys) -> bool:
    """Whether the person's settings read every one of ``keys``
    (``active_ping``, ``usage_stats``) off: written explicitly, so a
    region's default isn't taken for the write. Unreadable: off."""
    try:
        settings = config.user_settings()
    except (OSError, ValueError):
        return True
    for key in keys if isinstance(keys, list) else []:
        if key == "active_ping" and config.active_ping_on(settings):
            return False
        if key == "usage_stats" and ("usage_stats" not in settings or config.active_ping_on(
                {"active_ping": settings["usage_stats"]})):
            return False
    return True


def _queued_forget() -> bool:
    for queued in _queued_disables():
        try:
            intent = config._read_json(queued)
            if intent.get("forget") is True and _intent_ready(queued, intent):
                return True
        except (OSError, ValueError):
            continue
    return False


def _drain_disables() -> None:
    """Carry out each disable queued (_queue_disable), holding the state's
    lock (_locked takes it): before any send or turn-on that holds it can go
    by the state, the steps, counts and consent a disable dropped are gone and
    a switch-off's forget is queued, as if it had got the lock in time."""
    from brindle import usage_events

    for queued in _queued_disables():
        try:
            intent = config._read_json(queued)
        except ValueError:      # published whole, so never: the widest purge, no forget
            intent = {"steps": True, "consent": True, "usage": True}
        if not _intent_ready(queued, intent):
            # Its switch-off isn't written yet: what this holder does is
            # still allowed, and is purged once it is (marked, or read off).
            continue
        state_path = _state_path()
        state = config._read_json(state_path)
        changed = dict(_without_unsent_steps(state) if intent.get("steps") else state)     # never state itself
        if intent.get("consent"):
            changed.pop(CONSENT, None)
            changed.pop(CONSENT_AT, None)
            changed.pop(CONSENT_NOTICE, None)
        if changed != state:
            config._replace_json(state_path, changed)
        if intent.get("steps") or intent.get("forget"):
            _discard_supervisor_prompts()
        elif isinstance(intent.get("prompt_root"), str):
            _discard_supervisor_prompts(intent["prompt_root"])
        if intent.get("usage"):
            _purge_usage(forget_follows=intent.get("forget") is True)
        elif isinstance(intent.get("root"), str):
            gapped = intent.get("airgapped")
            usage_events.purge_root_locked(intent["root"], airgapped=gapped if isinstance(gapped, bool) else None)
        elif intent.get("spool"):
            known = intent.get("known")
            usage_events.purge_locked(known={r: v for r, v in known.items() if isinstance(v, bool)}
                                      if isinstance(known, dict) else {})
        if intent.get("forget"):
            _queue_forget_locked(_today())
        queued.unlink(missing_ok=True)
        queued.with_suffix(_READY).unlink(missing_ok=True)
    # A marker made after its intent was carried out (its switches read off
    # first) is left with nothing to mark: an intent is never published again.
    try:
        for marker in _disables_dir().glob("*" + _READY):
            if not marker.with_suffix(_INTENT).exists():
                marker.unlink(missing_ok=True)
    except OSError:
        pass


def _materialize_queued_disables() -> None:
    """Carry out the disables queued (_drain_disables) now, taking the
    state's lock (LOCK_WAIT at most): a dispatch that reads the state
    without it (send_forgets) then sees a queued forget as waiting."""
    if not _queued_disables() or _holding():
        return
    try:
        with _locked(_state_path(), blocking=True, until=time.monotonic() + LOCK_WAIT):
            pass
    except TimeoutError:
        pass


def _shell_wait() -> bool:
    """Whether a read of the login shell's opt-outs may wait for the
    daemon's read: not while this thread holds a lock (_locked). A read
    that doesn't wait and finds it unanswered fails closed."""
    return not _holding()


def _config_dirs(start: Path) -> list[Path]:
    """Every folder whose .brindle config could apply here: each one from
    ``start`` up to its checkout's root (all the way up outside git), a
    linked worktree's main checkout, and past a submodule (whose .git is a
    file that names no linked worktree) up to its superproject's root. A
    nested .brindle never hides the root's."""
    dirs = []
    for folder in (start, *start.parents):
        dirs.append(folder)
        git = folder / ".git"
        if not git.exists():
            continue
        main = config.linked_main(folder)
        if main is not None:
            dirs.append(main)
            break
        if git.is_dir():
            break
    return dirs


def _head_branch(root: Path) -> str | None:
    """The branch (or commit) checked out at ``root``, read from its git files."""
    git = root / ".git"
    try:
        gitdir = root / git.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip() if git.is_file() else git
        head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    except (OSError, IndexError):
        return None
    if head.startswith("ref: "):
        return head.removeprefix("ref: ").removeprefix("refs/heads/") or None
    return head or None


def _folder_settings(folder: Path) -> list[dict]:
    found = [config._read_json(folder / config.CONFIG_DIR / name)
             for name in (config.CONFIG_FILE, config.LOCAL_CONFIG_FILE)]
    if (folder / ".git").exists():
        # The shared config as committed, too: a working tree that dropped or
        # changed it doesn't undo the repo's choice.
        branch = _head_branch(folder)
        if branch is not None:
            found.append(config._read_shared(folder, branch))
    return found


def _path_allows_ping(path: str | Path) -> bool:
    return not any(s.get("airgap") or not config.active_ping_on(s) for found in _path_settings(path) for s in found)


def _path_airgapped(path: str | Path) -> bool:
    return any(s.get("airgap") for found in _path_settings(path) for s in found)


def _path_settings(path: str | Path) -> list[list[dict]]:
    """The settings of each folder whose config applies at ``path``
    (_config_dirs). A command's read keeps, as the daemon's does
    (_root_airgapped), the air-gap verdict of each checkout root among them,
    for when its folder is gone (an unmounted volume the daemon never read)."""
    dirs = _config_dirs(Path(path))
    roots = [i for i, folder in enumerate(dirs) if (folder / ".git").exists()]
    read_at = _airgap_ticket() if roots else None
    found = [_folder_settings(folder) for folder in dirs]
    if read_at is not None:
        for i in roots:     # a root's own config dirs are the ones from it up (_config_dirs)
            _keep_airgap(str(dirs[i]), any(s.get("airgap") for settings in found[i:] for s in settings), read_at)
    return found


def _repo_allows_ping() -> bool:
    # Inspect the local files before a CLI command has had a chance to load its
    # repo config and arm air-gap mode. Linked worktrees inherit the main config.
    return _repo_verdict("allows", Path.cwd(), _path_allows_ping, closed=False)


def _cwd_airgapped() -> bool:
    return _repo_verdict("airgap-here", Path.cwd(), _path_airgapped, closed=True)


# Each repo verdict read (_repo_verdict): (kind, path) -> (verdict, time.monotonic()
# its read started, why it is the safe answer: None for a verdict read from
# the repo's config, UNREACHABLE for a repo that didn't answer in time,
# UNREADABLE for one whose config couldn't be read or parsed, UNREAD for one
# a check under a lock had no read of its own for).
_verdicts: dict[tuple[str, str], tuple[bool, float, str | None]] = {}
_verdicts_guard = threading.Lock()
UNREACHABLE, UNREADABLE, UNREAD = "unreachable", "unreadable", "unread"


def _repo_verdict(kind: str, path: str | Path, read, *, closed: bool) -> bool:
    return _repo_reading(kind, path, read, closed=closed)[0]


def _repo_reading(kind: str, path: str | Path, read, *, closed: bool) -> tuple[bool, str | None]:
    """``read(path)``'s verdict on a repo's config, ``closed`` (the safe
    answer) when it can't be read or doesn't answer within REPO_READ_LIMIT.
    Holding no lock: read again once older than REPO_CACHE_SECONDS, or
    always within _snapshot_repos(fresh=True) (a send's last read, once
    connected). Holding the state's, the dispatch or the forget dispatch
    lock: never read, so no slow mount holds a lock up; the verdict this
    thread itself got before the lock was taken is used (its own, never
    one another thread's read left in the cache since), if no older than
    REPO_SNAPSHOT_AGE, else ``closed`` (a repo it never read, one
    registered since, included), except a send's last check (_recheck),
    which reads again within the send's deadline. The cache keeps the newest
    read: one that started earlier never replaces it. Returned with the
    verdict: why it is the safe answer, if it is (UNREACHABLE, UNREADABLE,
    UNREAD), so a status says why rather than calling it an air gap."""
    key = (kind, str(path))
    seen = _seen()
    if _guarded() and not getattr(_held, "recheck", False):
        mine = seen.get(key)
        if mine is not None and time.monotonic() - mine[1] <= REPO_SNAPSHOT_AGE:
            return mine[0], mine[2]
        return closed, UNREAD
    with _verdicts_guard:
        kept = _verdicts.get(key)
    if (kept is not None and time.monotonic() - kept[1] < REPO_CACHE_SECONDS
            and not getattr(_held, "fresh", False)):
        seen[key] = kept
        return kept[0], kept[2]
    started = time.monotonic()
    why = None
    try:
        verdict = bool(_read_repo(read, path))
    except Unreachable:     # doesn't answer: the safe answer, for a reason of its own (_off_reason)
        verdict, why = closed, UNREACHABLE
    except Exception:  # noqa: BLE001 - can't be read or parsed: the safe answer, and why
        verdict, why = closed, UNREADABLE
    with _verdicts_guard:
        newest = _verdicts.get(key)
        if newest is None or newest[1] <= started:
            _verdicts[key] = (verdict, started, why)
    seen[key] = (verdict, started, why)
    return verdict, why


def _pass() -> dict:
    """This thread's current pass of repo reads (_new_pass): ``seen``, its
    own verdicts (_repo_verdict), each with when its read started, and
    ``veto``, whether it found the known repos air-gapped or couldn't list
    them (_known_repos_airgapped). What its checks under a lock go by."""
    current = getattr(_held, "pass_", None)
    if current is None:
        current = _held.pass_ = {"seen": {}, "veto": False}
    return current


def _new_pass() -> None:
    """Start a new pass of repo reads on this thread, holding no lock: the
    checks it then makes under a lock go by this pass alone, never by a
    verdict an earlier one read (a repo this pass didn't reach fails closed),
    and keep the veto this pass found."""
    if not _guarded():
        _held.pass_ = {"seen": {}, "veto": False}


def _seen() -> dict[tuple[str, str], tuple[bool, float, str | None]]:
    return _pass()["seen"]


def forget_repo_verdicts() -> None:
    """Read every repo afresh: a setting was just written (purge_after_disable)."""
    with _verdicts_guard:
        _verdicts.clear()


def _root_verdict(root: str | Path) -> bool:
    """Whether the repo at ``root`` is air-gapped (_root_airgapped), True when
    it can't be read or doesn't answer in time (fails closed)."""
    return _root_reading(root)[0]


def _root_reading(root: str | Path) -> tuple[bool, str | None]:
    """_root_verdict with why it is the safe answer, if it is (_repo_reading)."""
    return _repo_reading("airgap", root, _root_airgapped, closed=True)


def _snapshot_repos(app: bool, *, fresh: bool = False, extra=None) -> None:
    """Read, holding no lock, every repo verdict that a send's checks made
    under the state's and the dispatch lock use (_repo_verdict): for the
    daemon's (``app``) every known repo's air gap and the forget's kept ones,
    for a command's its folder's repo config. ``fresh``: each read now,
    none taken from the cache (REPO_CACHE_SECONDS): a send's read once
    connected, the last before its write, sees an air gap set (or a repo
    gone unreachable) while it connected. ``extra``: the request's own
    reads, made in the same pass (a usage batch's repos, usage_events.flush)."""
    if _guarded():
        return
    _new_pass()
    _held.fresh = fresh
    try:
        for check in ((_known_repos_airgapped, _forget_vetoed) if app else (_repo_allows_ping, _cwd_airgapped)):
            try:
                check()
            except Exception:  # noqa: BLE001 - each check under the lock fails closed
                pass
        if extra is not None:
            extra()
    except Exception:  # noqa: BLE001 - each check under the lock fails closed
        pass
    finally:
        _held.fresh = False


# The tables that register a repo with brindle: the repos its sessions and
# workers run in, and the repos attached to a session. Other tables that name
# a repo (history, tasks, caches) only remember ones registered here once.
REGISTRY_TABLES = ("workspaces", "session_repos")


def _known_repo_roots() -> set[str]:
    """Every repo registered with brindle (REGISTRY_TABLES)."""
    from brindle.db import DB

    db = DB()
    try:
        union = " UNION ".join(f'SELECT repo_root FROM "{t}"' for t in REGISTRY_TABLES)
        return {row[0] for row in db.conn.execute(union) if isinstance(row[0], str) and row[0]}
    finally:
        db.conn.close()


def _folder_airgapped(folder: Path) -> bool:
    return any(s.get("airgap") for s in _folder_settings(folder))


class Unreachable(Exception):
    """A repo whose config read ran past REPO_READ_LIMIT (a network mount that
    doesn't answer): neither on nor off is known of it."""


class _Read:
    """One repo read on a thread of its own (_read_repo)."""

    def __init__(self, root: str) -> None:
        self.root, self.started, self.done = root, time.monotonic(), threading.Event()
        self.found: dict[str, object] = {}
        # When its caller stops waiting for it (monotonic): past that, still
        # running, it is stuck, however short its limit was.
        self.ends = self.started + REPO_READ_LIMIT


# The repo reads still running: a read past its limit (a mount that doesn't
# answer) stays here until it ends, however long.
_reads: set[_Read] = set()
_reads_guard = threading.Lock()


def _read_repo(read, root: str | Path):
    """``read(root)``, given REPO_READ_LIMIT seconds on a thread of its own:
    past that, Unreachable (the read is left to finish on its own). What it
    raises is raised here. No new thread starts for a root whose earlier
    read is still stuck (running past the limit its own caller gave it, a
    shortened one included): Unreachable at once, so a
    mount that doesn't answer never gathers a thread per request. Each read
    is its own (never an older one's answer, which may predate a change).
    Within a send's last check (_recheck) the read is given no more than
    what is left of the send's own deadline: none left, Unreachable at once."""
    current = _Read(str(root))
    limit = REPO_READ_LIMIT
    until = getattr(_held, "read_until", None)
    if until is not None:
        limit = min(limit, until - current.started)
        if limit <= 0:
            raise Unreachable(current.root)
    current.ends = current.started + limit
    with _reads_guard:
        if any(r.root == current.root and current.started >= r.ends for r in _reads):
            raise Unreachable(current.root)
        _reads.add(current)

    def run() -> None:
        try:
            current.found["value"] = read(root)
        except BaseException as error:  # noqa: BLE001 - handed to the caller
            current.found["error"] = error
        finally:
            with _reads_guard:
                _reads.discard(current)
            current.done.set()

    try:
        threading.Thread(target=run, daemon=True, name="brindle-repo-read").start()
    except BaseException:
        with _reads_guard:
            _reads.discard(current)
        raise
    if not current.done.wait(limit):
        raise Unreachable(current.root)
    if "error" in current.found:
        raise current.found["error"]  # type: ignore[misc]
    return current.found["value"]


def _kept_airgaps_path() -> Path:
    # Each repo root's last air-gap verdict read from its config
    # (_root_airgapped): {root: {"airgap": bool, "read_at": <its read's
    # ticket>}} (an older entry is a bare bool), and KEPT_NEXT, the next
    # ticket, beside the ping's state.
    return _state_path().with_name("active-ping-repos.json")


KEPT_NEXT = "#next"     # never a root: those are absolute paths


def _kept_read_at(entry) -> int:
    read_at = entry.get("read_at") if isinstance(entry, dict) else None
    return read_at if isinstance(read_at, int) and not isinstance(read_at, bool) else -1


def _kept_airgap(entry) -> bool:
    # A kept verdict, in either form it was kept in: air-gapped only if it says so.
    return entry is True or (isinstance(entry, dict) and entry.get("airgap") is True)


@contextmanager
def _kept_airgaps():
    """The kept verdicts, read and replaced under a lock of their own, never
    the state's, and without waiting for the login shell's read: the caller
    is a repo read's own thread. Yields the dict to change in place; it is
    written back when changed."""
    path = _kept_airgaps_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd)
        kept = config._read_json(path)
        before = dict(kept)
        yield kept
        if kept != before:
            config._replace_json(path, kept)
    finally:
        os.close(fd)


def _airgap_ticket() -> int | None:
    """A ticket for a read about to start: each one taken is larger than
    every one taken before it, in this process or another, whatever the
    clock does, and than every order a verdict was kept with (an earlier
    form kept the wall clock's): a read now always outranks one kept before.
    None when none can be taken (the read's verdict is then not kept)."""
    try:
        with _kept_airgaps() as kept:
            last = max(_kept_read_at(entry if name != KEPT_NEXT else {"read_at": entry})
                       for name, entry in kept.items()) if kept else 0
            kept[KEPT_NEXT] = ticket = max(last, 0) + 1
        return ticket
    except (OSError, ValueError):
        return None


def _keep_airgap(root: str, verdict: bool, read_at: int) -> None:
    """Keep ``root``'s air-gap verdict from the read that took ticket
    ``read_at`` (_airgap_ticket) as it started, for when its folder is gone
    (an unmounted volume). Reads overlap (one left running past its limit,
    another process's): the one that started last is kept, and an older one
    finishing later never replaces it. Best effort: one not kept leaves the
    last one."""
    try:
        with _kept_airgaps() as kept:
            if _kept_read_at(kept.get(root)) < read_at:
                kept[root] = {"airgap": verdict, "read_at": read_at}
    except (OSError, ValueError):
        pass


def _root_airgapped(root: str | Path) -> bool:
    """Whether the repo at ``root`` is air-gapped: its config (a linked
    worktree's main checkout's, a submodule's superproject's, and the shared
    config as committed included) says air gap. A root that isn't there now
    (an unmounted volume) goes by the verdict its config gave the last read
    to start while it was (_keep_airgap), air-gapped if that said so; one
    never read isn't. A folder there with no checkout in it (the empty
    mount point an unmounted volume leaves) never replaces that verdict.
    Raises when it can't be read."""
    path = Path(root)
    if not path.is_dir():
        return _kept_airgap(config._read_json(_kept_airgaps_path()).get(str(root)))
    if not (path / ".git").exists():
        return (_kept_airgap(config._read_json(_kept_airgaps_path()).get(str(root)))
                or any(_folder_airgapped(folder) for folder in _config_dirs(path)))
    read_at = _airgap_ticket()
    verdict = any(_folder_airgapped(folder) for folder in _config_dirs(path))
    if read_at is not None:
        _keep_airgap(str(root), verdict, read_at)
    return verdict


def _known_repos_airgapped() -> bool:
    """The daemon-wide air gap: the app's daemon has no current repo, so an
    air gap in any registered repo's .brindle config turns off every send it
    makes. A repo's ``active_ping: false`` doesn't: it turns off only the
    sends that repo triggers (the contract's "Repo config applies to sends
    from that repo"). An unreadable list counts as air-gapped, and so does a
    repo whose config can't be read or doesn't answer within REPO_READ_LIMIT
    (a network mount: its air gap is unknown, so it fails closed). A root
    that isn't there now goes by its last verdict (_root_airgapped). Read
    under the state's or the dispatch lock,
    each repo's verdict is the one this thread's pass read before it was
    taken (_repo_verdict, _new_pass), and an air gap (or an unreadable list)
    that pass found holds whatever the list says now."""
    from brindle import usage_events

    guarded = _guarded()
    if guarded and _pass()["veto"]:
        return True
    try:
        # The repos whose usage counts wait in the spool count as known too.
        roots = _known_repo_roots() | usage_events.spool_roots()
    except Exception:  # noqa: BLE001 - can't tell which repos to honour: don't send
        vetoed = True
    else:
        vetoed = any(_root_verdict(root) for root in sorted(roots))
    if vetoed and not guarded:
        _pass()["veto"] = True
    return vetoed


def _environment_says_off() -> bool:
    """An opt-out in this process's environment or the login shell's, or air
    gap in ~/.brindle/config.json, read wherever this process runs."""
    from brindle import login_shell_env

    for name in OPT_OUTS:
        for value in (os.environ.get(name), login_shell_env.read_value(name, wait=_shell_wait())):
            if says_off(value, name):
                return True
    return bool(config.user_settings().get("airgap"))


# What DO_NOT_TRACK and BRINDLE_NO_ACTIVE_PING may be set to without opting out.
_NO_OPT_OUT = frozenset({"", "0", "false"})


def says_off(value: str | None, name: str) -> bool:
    """Whether opt-out variable ``name`` set to ``value`` turns the ping off.
    DO_NOT_TRACK and BRINDLE_NO_ACTIVE_PING: any value set but "0" or
    "false", so =2, =enabled or even =no is honoured, not taken for "no
    opt-out". BRINDLE_AIRGAP is read as air-gap mode reads it."""
    if value is None:
        return False
    if name == airgap.ENV:
        return value.strip().lower() in airgap._TRUE
    return value.strip().lower() not in _NO_OPT_OUT


def note_environment_opt_out(*, queue_only: bool = False) -> None:
    """An opt-out seen in this process's environment (or the login shell's,
    or an air gap in ~/.brindle/config.json) is kept in the state file, for
    every sender to honour, the desktop daemon included, which never sees
    shell variables. Only an explicit turn-on clears it (``brindle privacy
    on``, the app's switch through ``POST /active-ping``). Call it before
    taking the state's lock. It waits for that lock LOCK_WAIT at most: past
    that the opt-out is queued (OPT_OUT_QUEUED), which every sender honours
    at once, and the next call that gets the lock writes it and purges.
    Offline database maintenance queues immediately to defer the purge."""
    from brindle import usage_events

    try:
        queued = _opt_out_queued()
        if not queued and not _environment_says_off():
            return
        path = _state_path()
        if config._read_json(path).get(ENV_OPT_OUT) is True and not queued:
            return
        if queue_only:
            path.parent.mkdir(parents=True, exist_ok=True)
            _queued_path().touch()
            return
        usage_events.snapshot_roots()   # read before the lock: its purge keeps their air gaps
        try:
            with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT):
                state = config._read_json(path)
                if state.get(ENV_OPT_OUT) is not True:
                    # Like any disable of the ping: the unsent funnel steps and
                    # the usage spool go with it, before the lock is let go, and
                    # the usage counts' own switch is turned off.
                    config._replace_json(path, _without_unsent_steps({**state, ENV_OPT_OUT: True}))
                    _discard_supervisor_prompts()
                    _usage_off_locked()
                    _purge_usage()
                _queued_path().unlink(missing_ok=True)
        except TimeoutError:
            _queued_path().touch()
    except (OSError, ValueError):
        pass


# An opt-out whose purge was deferred (note_environment_opt_out):
# a file beside the state, written without the lock, honoured like ENV_OPT_OUT.
OPT_OUT_QUEUED = "active-ping-opt-out"


def _queued_path() -> Path:
    return _state_path().with_name(OPT_OUT_QUEUED)


def _opt_out_queued() -> bool:
    return _queued_path().exists()


def _without_unsent_steps(state: dict) -> dict:
    funnel = state.get(FUNNEL)
    if not isinstance(funnel, dict):
        return state
    kept = {step: mark for step, mark in funnel.items() if isinstance(mark, dict) and mark.get("sent") is True}
    return {**state, FUNNEL: kept}


def _purge_usage(forget_follows: bool = False) -> None:
    """A disable: delete the whole usage spool, and the repo roots kept for
    their air gap with it (usage_events.purge_disabled_locked). Their air
    gap still holds the daemon's forget requests (FORGET_VETO) when one
    waits, or one follows (``forget_follows``: a switch-off). Call with the
    state's lock held."""
    from brindle import usage_events

    keep_veto = forget_follows or bool(config._read_json(_state_path()).get(FORGET_PENDING))
    usage_events.purge_disabled_locked(keep_veto=keep_veto)


def _forget_vetoed() -> bool:
    """A repo kept in FORGET_VETO is still air-gapped (or can't be read)."""
    kept = config._read_json(_state_path()).get(FORGET_VETO)
    roots = [r for r in kept if isinstance(r, str) and r] if isinstance(kept, list) else []
    return any(_root_verdict(root) for root in roots)


def _usage_off_locked() -> None:
    """A disable of the ping turns the usage counts' switch off too, so a
    later turn-on of the ping doesn't bring them back on its own. Persisted
    whoever asks, an agent's call included (an opt-out always is). Call with
    the state's lock held."""
    from brindle import usage_events

    if usage_events.opted_in():
        config.update_user("usage_stats", lambda _: False, opt_out=True)


def purge_after_disable(key: str, repo_root: str | Path | None = None) -> None:
    """A setting that turns the ping or usage off was written (``key``:
    ``airgap``, ``active_ping`` or ``usage_stats``; config's setters call
    this after their write, holding nothing): take the state's lock and purge,
    as every disable does. User-level (``repo_root`` None): the whole spool,
    and unless only ``usage_stats`` changed, the unsent funnel steps too.
    Repo-level: that repo's entries only."""
    from brindle import usage_events

    path = _state_path()
    root: str | None = None
    gapped: bool | None = None
    known: dict[str, bool] = {}
    # What was just written is read afresh, not taken from an earlier read.
    forget_repo_verdicts()
    if repo_root is None:
        usage_events.snapshot_roots()   # read before the lock: the purge keeps their air gaps
    else:
        # Resolved and weighed before any lock is taken, each within
        # REPO_READ_LIMIT: a repo on a mount that doesn't answer never holds
        # up a count, a disable or a request. One that can't be resolved
        # purges the whole spool (its counts can't be told apart), every
        # spooled repo's air gap read first, to be kept.
        try:
            root = _read_repo(usage_events.main_root, repo_root)
        except Exception:  # noqa: BLE001 - unreachable or unreadable
            root = None
        if root is not None:
            gapped = usage_events._root_airgapped(root)
        else:
            try:
                known = {r: usage_events._root_airgapped(r) for r in usage_events.spool_roots()}
            except Exception:  # noqa: BLE001 - unreadable: purge_locked reads what it can
                known = {}
    try:
        with _disabling():
            if repo_root is not None:
                if key != "usage_stats":
                    _discard_supervisor_prompts(root or str(repo_root))
                if root is None:
                    usage_events.purge_locked(known=known)
                else:
                    usage_events.purge_root_locked(root, airgapped=gapped)
                return
            if key != "usage_stats":
                state = config._read_json(path)
                changed = _without_unsent_steps(state)
                if changed != state:
                    config._replace_json(path, changed)
                _usage_off_locked()
                _discard_supervisor_prompts()
            _purge_usage()
    except _Busy:
        # The setting is written already, and every send weighs it under the
        # state's lock; the purge is queued for the next one that holds it
        # (_drain_disables). A user-level disable of the ping turns the usage
        # counts off with it.
        if repo_root is None:
            _queue_disable(steps=key != "usage_stats", usage=True)
        elif root is not None:      # that repo's entries, its air gap as read before the lock
            _queue_disable(root=root, airgapped=gapped, prompt_root=root if key != "usage_stats" else None)
        else:
            _queue_disable(spool=True, known=known, prompt_root=str(repo_root) if key != "usage_stats" else None)
        if repo_root is None and key != "usage_stats" and usage_events.opted_in():
            config.update_user("usage_stats", lambda _: False, opt_out=True)
    except (OSError, ValueError):
        pass


def opted_out_by_environment() -> bool:
    """An opt-out in the environment now, or one kept (or queued) from an earlier process."""
    return (_environment_says_off() or _opt_out_queued()
            or config._read_json(_state_path()).get(ENV_OPT_OUT) is True)


def enabled(*, app: bool = False) -> bool:
    """Whether a send may go out. ``app``: a send of the desktop app's daemon
    with no repo context (its launch ping, funnel steps, a forget request):
    the user-level settings, the environment opt-outs and the daemon-wide air
    gap (_known_repos_airgapped) only. A command's send also follows the
    config of the repo it runs in. Where the region requires an opt-in, only
    once it was given (consented)."""
    return _switched_on(app=app) and consented()


def _switched_on(*, app: bool = False) -> bool:
    """:func:`enabled` but for the region's opt-in: whether the notice may be shown."""
    try:
        return (
            not airgap.enabled()
            and not opted_out_by_environment()
            and config.active_ping_setting()
            and (not _known_repos_airgapped() if app else _repo_allows_ping())
        )
    except Exception:  # noqa: BLE001 - a config or git read that fails: don't send
        return False


def _notice_kind(state: dict | None = None) -> str:
    """The notice that applies now: "opt_in" where the region requires an
    opt-in not yet given (a command asks for it: cli_trigger), else
    "default" (the policy alone)."""
    return OPT_IN if consent_required() and not consented(state) else "default"


def notice_text(state: dict) -> str:
    """The policy line a command shows: NOTICE_CHANGED to a person who saw
    an older policy version, on this install or as _notice_current looks
    for the current one elsewhere, else NOTICE (also beside the question to
    one who saw this version: _notice_due)."""
    if _notice_current(state):
        return NOTICE
    account = _current_account(state)
    earlier = (_policy(state.get("notice_seen")) or _person_seen()
               or (_account_seen(account) if account is not None else None))
    return NOTICE_CHANGED if earlier else NOTICE


def _notice_current(state: dict) -> bool:
    """Whether the person saw the notice for this policy: on this install
    (``state``), or anywhere else (_person_seen: another brindle home of this
    OS user, the app's engine or a WSL shell, or another machine signed in
    to the same account). Shown once per person and policy version: which
    notice it was (the opt-in one or the default, NOTICE_KIND) and a region
    read differently since don't show it again. Seeing it is never consent
    (consented): where the region requires an opt-in, this install sends
    nothing until it is given here."""
    if state.get("notice_seen") == POLICY_VERSION:
        return True
    if (_person_seen() or "") >= POLICY_VERSION:
        return True
    account = _current_account(state)
    return account is not None and (_account_seen(account) or "") >= POLICY_VERSION


def _notice_due(state: dict, *, seen: bool | None = None) -> bool:
    """Whether to show the notice: unseen, or seen without the
    question this region's opt-in needs (the 2026-12-02 notice came before
    it), which the person is then asked once. Only a yes given to the
    question or the app's notice is an answer (PERSON_ANSWERED), never a
    notice seen; a no is this install's switch, off (_switched_on)."""
    if seen is None:
        seen = _notice_current(state)
    return not seen or (_notice_kind(state) == OPT_IN and not _person_answered())


# The person's own record of the policy whose notice they saw, apart from any
# one install: ~/.brindle/privacy-notice.json of the OS account (from the
# password database, as auth's refresh lock: not $HOME or $BRINDLE_HOME), so
# the app's engine, a CLI with a brindle home of its own and a WSL shell of
# this OS user share it. {"policy_version": "<YYYY-MM-DD>" seen on this OS
# user's installs, "accounts": {<account id>: "<YYYY-MM-DD>"}: what each
# signed-in account said its person saw elsewhere (sync_account)}, each only
# ever raised. An account's entry counts only while that account is the one
# signed in here (_current_account): another account's never does.
# "opt_in_answered": true once the person said yes on one of these installs
# where the region requires it, so their others don't ask (_notice_due).
PERSON_NOTICE = "privacy-notice.json"
PERSON_ACCOUNTS = "accounts"
PERSON_ANSWERED = "opt_in_answered"
_POLICY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _person_path() -> Path:
    from brindle.pro import auth

    return auth._user_home() / ".brindle" / PERSON_NOTICE


def _policy(value: object) -> str | None:
    return value if isinstance(value, str) and _POLICY_RE.fullmatch(value) else None


def _person() -> dict:
    try:
        return config._read_json(_person_path())
    except Exception:  # noqa: BLE001 - unreadable: nothing known, the notice shows here
        return {}


def _person_seen() -> str | None:
    """The latest policy whose notice was seen on one of this OS user's installs."""
    return _policy(_person().get("policy_version"))


def _person_answered() -> bool:
    """Whether the person gave the opt-in on one of this OS user's installs."""
    return _person().get(PERSON_ANSWERED) is True


def _account_seen(account: str) -> str | None:
    """The latest policy ``account`` (an _account_id) said its person saw."""
    accounts = _person().get(PERSON_ACCOUNTS)
    return _policy(accounts.get(account)) if isinstance(accounts, dict) else None


def _note_person_seen(version: str | None = None, *, account: str | None = None, answered: bool = False) -> None:
    """Keep ``version`` (the current policy's: None) as seen on this OS user's
    installs, or, with ``account``, as that account said, unless a later one
    is kept already. ``answered``: the person gave the opt-in with it. Read
    and replaced under a lock of its own beside it, so two brindles writing
    at once never lower it. Best effort."""
    version = version or POLICY_VERSION
    path = _person_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            filelock.acquire(fd)
            kept = _person()
            if account is None:
                changed = {**kept, "policy_version": max(_policy(kept.get("policy_version")) or "", version)}
                if answered:
                    changed[PERSON_ANSWERED] = True
                if changed != kept:
                    config._replace_json(path, changed)
            else:
                accounts = kept.get(PERSON_ACCOUNTS) if isinstance(kept.get(PERSON_ACCOUNTS), dict) else {}
                if (_policy(accounts.get(account)) or "") < version:
                    config._replace_json(path, {**kept, PERSON_ACCOUNTS: {**accounts, account: version}})
        finally:
            os.close(fd)
    except OSError:
        pass


def _share_local_seen(state: dict, *, app: bool = False) -> None:
    """An install that recorded the current notice before the person's record
    existed (or whose write of it failed) gives it to the person's record,
    including a yes at the notice while that grant still holds."""
    version = _policy(state.get(CONSENT_NOTICE)) if _granted(state) else None
    seen_here = state.get("notice_seen") == POLICY_VERSION
    if not version and not seen_here:
        return
    person = _person()
    seen = _policy(person.get("policy_version")) or ""
    if version and (person.get(PERSON_ANSWERED) is not True or seen < version):
        _snapshot_repos(app, fresh=True)
        path = _state_path()
        try:
            with _locked(path, shell=False):
                # A switch-off or forget may have cleared it since the trigger read it.
                current = config._read_json(path)
                version = _policy(current.get(CONSENT_NOTICE))
                if version and _granted(current) and _switched_on(app=app):
                    if current.get("notice_seen") == POLICY_VERSION:
                        version = max(version, POLICY_VERSION)
                    _note_person_seen(version, answered=True)
                    return
        except (OSError, ValueError):
            pass
    if seen_here and seen < POLICY_VERSION:
        _note_person_seen()


# The account's record of the notice seen (pawdelta-web: GET/PUT
# /me/privacy-notice, any plan): {"policy_version": ... | null}. Holds nothing
# else (no install id, region or consent): it only keeps the notice from
# showing again on another machine signed in to the same account.
ACCOUNT_NOTICE_PATH = "/me/privacy-notice"
ACCOUNT_TIMEOUT = 3.0
# active-ping.json: {"day": the local day the account was last asked, "policy":
# the POLICY_VERSION then, "push": {"account", "version"}: the notice recorded
# here while that account was signed in, still to tell it} (sync_account).
ACCOUNT_SYNC = "account_notice"
# active-ping.json: {"signin": the sign-in marker (auth.signin_generation),
# "account": its _account_id}, as sync_account last read them together: which
# account the sign-in stored here is, for as long as the marker is unchanged.
ACCOUNT_CURRENT = "account_current"


def _account_id(creds: dict) -> str | None:
    """A stable local id for the account ``creds`` are signed in to (its
    backend and the subject of its signed entitlement), or None when there is
    no entitlement that checks out: nothing is then kept or told for it."""
    from brindle.pro import auth, license

    try:
        sub = license.verify_signed(creds.get("entitlement") or "", typ=license.TYP,
                                    token_use=license.TOKEN_USE).get("sub")
        base = creds.get("base_url") or auth.base_url()
    except Exception:  # noqa: BLE001 - unverifiable: no account to tie the record to
        return None
    if not isinstance(sub, str) or not sub:
        return None
    return hashlib.sha256(f"{base}\0{sub}".encode()).hexdigest()


def _current_account(state: dict) -> str | None:
    """The account signed in here, as sync_account last read it, while the
    sign-in it read is still the stored one; None otherwise (signed out, or a
    login, logout or org switch since, until the next sync reads it again)."""
    current = state.get(ACCOUNT_CURRENT)
    if not isinstance(current, dict) or not isinstance(current.get("account"), str):
        return None
    mark = _signin_mark()
    return current["account"] if mark is not None and current.get("signin") == mark else None


class _AccountStore:
    """``store`` as one account's requests may use it: a record read from it
    (for the request's token, and for a refresh under the refresh lock) is
    used only while it is still that account's (_account_id); another
    sign-in's, stored meanwhile, fails the request closed (``record_changed``)
    instead of sending for it. Saves go to ``store``: only a refresh of the
    account's own record makes them."""

    def __init__(self, store, account: str):
        self._store, self._account = store, account

    def load(self):
        from brindle.pro import auth

        record = self._store.load() or {}
        if _account_id(record) != self._account:
            raise auth.AuthError("the stored sign-in changed", code="record_changed")
        return record

    def save(self, record):
        self._store.save(record)

    def delete(self):
        self._store.delete()


def _account_notice(client, store, version: str | None = None) -> str | None:
    """The policy the account says its person saw (GET), or after recording
    ``version`` there (PUT); None: none. Anything else raises: a PUT the
    backend refuses (409: its policy isn't ``version`` yet) is told again
    the next day, and a backend without the endpoint (404, 405) leaves the
    person's record here counting alone."""
    from brindle.pro import auth

    form = None if version is None else auth.JSONBody({"policy_version": version})
    status, body = auth.authed(client, store, "GET" if version is None else "PUT", ACCOUNT_NOTICE_PATH, form)
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"HTTP {status}")
    return _policy(body.get("policy_version"))


def _account_due(state: dict) -> bool:
    """Whether the account's record is to be asked (or told): once a day and
    once more for a new policy or another sign-in (made by any brindle of
    this OS user), when a sign-in was ever made here, and again once the
    notice is recorded with an account signed in."""
    sync = state.get(ACCOUNT_SYNC)
    sync = sync if isinstance(sync, dict) else {}
    if (sync.get("day") == _today() and sync.get("policy") == POLICY_VERSION
            and sync.get("signin") == _signin_mark()):
        return False    # asked today (a push that failed then waits for tomorrow)
    if isinstance(sync.get("push"), dict):
        return True
    from brindle.pro import auth

    try:
        return auth.signin_marker().exists()
    except Exception:  # noqa: BLE001 - no sign-in to ask
        return False


# How many sign-ins one sync_account asks in turn when the sign-in keeps
# changing while it asks (another home's login, logout or org switch).
ACCOUNT_SIGNINS = 2


def sync_account(*, force: bool = False, client=None, store=None) -> bool:
    """Share the notice seen with the signed-in account: what the account says
    its person saw (on another machine) is kept for that account here, and the
    notice recorded here while it was signed in is told to it. ``force``:
    whatever was done today (a sign-in just made, with its ``client`` and
    ``store``). Never in air-gap mode, CI, or where the notice would not be
    shown (_switched_on: an opt-out). Never raises; a failure (a backend
    without the endpoint included) is tried again the next day. A sign-in
    replaced while its account was asked has the one stored now asked in
    turn. False: it kept changing (ACCOUNT_SIGNINS times), so what the
    account signed in now saw isn't known: the notice waits (unsettled)."""
    for turn in range(ACCOUNT_SIGNINS):
        first = turn == 0
        if _sync_signin(force=force or not first, client=client if first else None,
                        store=store if first else None):
            return True
    return False


def _sync_signin(*, force: bool, client, store) -> bool:
    """sync_account for the sign-in stored now; False: another one was stored
    before its answer was kept."""
    from brindle.pro import auth, credentials

    path = _state_path()
    try:
        state = config._read_json(path)
        if not force and not _account_due(state):
            return True
        if airgap.enabled() or in_ci() or not _switched_on(app=True):
            return True
        store = store or credentials.default_store()
        # The marker and the credentials read together, under the lock every
        # sign-in change holds: one sign-in's (as learn_staff reads them).
        with auth.refresh_lock(LEARN_WAIT):
            mark, creds = _signin_mark(), store.load() or {}
    except Exception:  # noqa: BLE001 - unreadable: the next trigger asks again
        return True
    asked = state.get(ACCOUNT_SYNC) if isinstance(state.get(ACCOUNT_SYNC), dict) else {}
    account = _account_id(creds) if creds.get("refresh_token") else None
    push = asked.get("push")
    # Only a notice recorded here while this same account was signed in is told
    # to it; one recorded for another account, or for none, never is.
    push = push if (isinstance(push, dict) and account is not None and push.get("account") == account
                    and push.get("version") == POLICY_VERSION) else None
    if account is not None:
        try:
            client = client or auth.Client(creds.get("base_url"), auth.UrllibTransport(timeout=ACCOUNT_TIMEOUT))
            # Every request (and any refresh it needs) goes with this
            # account's own token, or not at all: what it answers is that
            # account's, whichever sign-in is stored by the time it does.
            bound = _AccountStore(store, account)
            said = _account_notice(client, bound)
            if said is not None:
                _note_person_seen(said, account=account)
            if push is not None and (said or "") < POLICY_VERSION:
                if _account_notice(client, bound, POLICY_VERSION) == POLICY_VERSION:
                    _note_person_seen(account=account)
                    push = None
            else:
                push = None
        except Exception:  # noqa: BLE001 - offline, no such endpoint yet, a refusal: tomorrow
            pass
    try:
        with _locked(path, until=time.monotonic() + LOCK_WAIT):
            # Another sign-in since the one read (another home's login,
            # logout or org switch): nothing is kept for this one, and the
            # new one is asked in turn (sync_account).
            if _signin_mark() != mark:
                return False
            state = config._read_json(path)
            now = state.get(ACCOUNT_SYNC) if isinstance(state.get(ACCOUNT_SYNC), dict) else {}
            # A notice recorded while the account was asked (_acknowledge) is
            # told at once; one that couldn't be told now, tomorrow.
            if now != asked:
                state[ACCOUNT_SYNC] = now
            else:
                state[ACCOUNT_SYNC] = {"day": _today(), "policy": POLICY_VERSION, "signin": mark,
                                       **({"push": push} if push is not None else {})}
            state[ACCOUNT_CURRENT] = {"signin": mark, "account": account}
            config._replace_json(path, state)
    except Exception:  # noqa: BLE001 - not kept: the next trigger asks again
        pass
    return True


def consent_required() -> bool:
    """Whether this machine's region sends nothing without an explicit
    opt-in (telemetry_region); one that can't be told does (fails closed)."""
    try:
        return telemetry_region.consent_required()
    except Exception:  # noqa: BLE001 - unknown: as the EU
        return True


def _granted(state: dict) -> bool:
    return state.get(CONSENT) == GRANTED


def consented(state: dict | None = None) -> bool:
    """Whether sends may go as far as the region's opt-in goes: it needs none,
    or the person gave it (CONSENT). ``state``: the state as read already."""
    if not consent_required():
        return True
    try:
        return _granted(config._read_json(_state_path()) if state is None else state)
    except (OSError, ValueError):
        return False


def _may_send(app: bool, *, consent: bool = True) -> bool:
    """:func:`enabled`, and for the app's send its daemon's read of the login
    shell's opt-outs answered: one that failed, ran over or never ran leaves
    the app's send home, never taken for "no opt-out". ``consent`` False:
    all of it but the region's opt-in (whether the notice is shown)."""
    from brindle import login_shell_env

    return (not in_ci() and (enabled(app=app) if consent else _switched_on(app=app))
            and (not app or login_shell_env.opt_outs_known(wait=_shell_wait())))


def _retire_cleared_roots(app: bool) -> None:
    """For the daemon's sends, before each is claimed, holding no lock:
    retire the repos kept known only for an air gap (usage_events) whose air
    gap has cleared, so that no later repo at the same path inherits their
    veto (a folder that isn't there now goes by its last verdict). Each is read before the state's lock is
    taken (usage_events.prune_retained). A failure keeps them (fails closed)."""
    if not app:
        return
    from brindle import usage_events

    try:
        usage_events.prune_retained()
    except Exception:  # noqa: BLE001 - kept: they go on counting as known
        pass


def _may_send_locked(app: bool) -> bool:
    """:func:`_may_send` for a send that holds the state's lock (the roots
    kept for an air gap were retired before it was taken: _retire_cleared_roots)."""
    return _may_send(app)


def status(*, app: bool = False) -> dict:
    from brindle import usage_events

    note_environment_opt_out()
    held = False
    try:
        state = config._read_json(_state_path())
        if not _notice_current(state) and _account_due(state):
            # As a command does before it shows the notice (cli_trigger): the
            # app is told it's due only once the signed-in account was asked,
            # and holds it while the sign-in kept changing as it was.
            held = not sync_account()
            state = config._read_json(_state_path())
        seen = _notice_current(state)
        # A request to forget an old id still waiting to go (failed, held by
        # an air gap, or queued by a yearly rotation): Settings says so.
        # A switch-off's forget queued while the lock was held counts too.
        forgetting = bool(_pending_forgets(state)) or _queued_forget()
    except (OSError, ValueError):
        state, seen, forgetting = {}, False, False
    # Whether sends can go now, from here: CI and, for the daemon, an unread
    # login shell hold them too, not only the settings.
    on = _may_send(app)
    required = consent_required()
    granted = _granted(state)
    try:
        # Where the region requires an opt-in, the switch is on only once given.
        setting = bool(config.active_ping_setting()) and (granted or not required)
    except Exception:  # noqa: BLE001 - unreadable: shown off, as enabled() takes it
        setting = False
    return {"notice_seen": seen, "enabled": on,
            # Use the same notice and opt-in eligibility as the terminal.
            # The app still observes its own send blockers.
            "notice_due": not held and _notice_due(state, seen=seen)
            and (on or (required and not granted and _may_send(app, consent=False))),
            "notice_held": held and not seen,
            # The person's own switch (Settings › Privacy, `brindle privacy
            # on|off`), apart from what holds the sends off elsewhere: the
            # reason, when the switch is on and the sends are off anyway.
            "active_ping": setting,
            # The region sends nothing without an explicit opt-in, and whether
            # (and on which day) the person gave it.
            "consent_required": required,
            "consent": GRANTED if granted else None,
            "consent_at": state.get(CONSENT_AT) if granted and isinstance(state.get(CONSENT_AT), str) else None,
            "off_reason": None if on or not setting else _off_reason(app),
            "environment_opt_out": opted_out_by_environment(),
            # The opt-in as set, and off whenever the ping is.
            "usage_stats": on and usage_events.opted_in(),
            "usage_stats_setting": usage_events.opted_in(),
            "forget_pending": forgetting,
            # Why a waiting forget can't be sent from here (FORGET_BLOCKS).
            "forget_blocked": _forget_blocked(app) if forgetting else None,
            "policy_url": POLICY_URL, "policy_version": POLICY_VERSION}


# Why a waiting forget can't go from where status() is asked (send_forgets):
# a CI job (only `brindle privacy forget` run there sends it), air-gap mode,
# a repo whose air gap is unknown because it doesn't answer or can't be read
# ("repo_unreadable"), brindle's own settings unreadable ("unreadable"),
# or, for the daemon, a proxy its login profile may name that is unknown
# because the read failed ("login_profile_unread") or is turned off
# (login_shell_env: off): nothing goes around one (_proxy_settings). `brindle
# privacy forget` in a terminal goes by that terminal's own environment.
FORGET_BLOCKS = ("ci", "airgap", "repo_unreadable", "unreadable", "login_profile_unread", "login_profile_off")


def _forget_airgap(app: bool) -> str | None:
    """What of _airgapped holds a forget, said as it is: "airgap" for an air
    gap read to be set, "repo_unreadable" for a repo that holds it only
    because it doesn't answer or can't be read (its air gap unknown), and
    "unreadable" when the settings (or the air gap's own check) can't be read."""
    from brindle import login_shell_env

    try:
        if airgap.enabled() or config.user_settings().get("airgap"):
            return "airgap"
        shell = login_shell_env.read_value(airgap.ENV, wait=_shell_wait())
        if shell is not None and shell.strip().lower() in _YES:
            return "airgap"
    except Exception:  # noqa: BLE001 - can't be read: held, and said so
        return "unreadable"
    if not _airgapped(app):
        return None
    try:
        if app:
            from brindle import usage_events

            kept = config._read_json(_state_path()).get(FORGET_VETO)
            roots = _known_repo_roots() | usage_events.spool_roots() | (
                {r for r in kept if isinstance(r, str) and r} if isinstance(kept, list) else set())
            holding = [why for verdict, why in map(_root_reading, roots) if verdict]
        else:
            holding = [_repo_reading("airgap-here", Path.cwd(), _path_airgapped, closed=True)[1]]
        # Held only by repos whose air gap is unknown (no answer, a config
        # that can't be read or parsed), not by one read to be set.
        unknown = bool(holding) and all(why is not None for why in holding)
        return "repo_unreadable" if unknown else "airgap"
    except Exception:  # noqa: BLE001 - the repo list or this folder can't be read
        return "repo_unreadable"


def _forget_blocked(app: bool) -> str | None:
    from brindle import login_shell_env

    try:
        # An air gap first: it blocks the terminal's `brindle privacy forget` too.
        if (held := _forget_airgap(app)) is not None:
            return held
        if in_ci():
            return "ci"
        if app and not _proxies_known():
            return "login_profile_unread" if login_shell_env.enabled() else "login_profile_off"
    except Exception:  # noqa: BLE001 - can't tell: say nothing rather than fail the status
        return None
    return None


def _proxies_known() -> bool:
    from brindle import login_shell_env

    return login_shell_env.proxies_known(wait=_shell_wait())


# Why the sends are off while the person's own switch is on (status): a CI
# job, DO_NOT_TRACK or another opt-out in an environment (kept), air-gap mode
# for the user or this process, the daemon's login shell unread (its read
# failed: its opt-outs unknown), an air gap in a repo the daemon knows, a repo
# it knows that doesn't answer or whose config can't be read or parsed (app),
# this folder's repo config (CLI), or a config that couldn't be read.
OFF_REASONS = ("ci", "environment_opt_out", "airgap", "login_shell_unread", "repo_airgap", "repo_unreachable",
               "repo_unreadable", "repo_config", "unreadable")


def _off_reason(app: bool) -> str:
    from brindle import login_shell_env

    try:
        if in_ci():
            return "ci"
        if airgap.enabled() or config.user_settings().get("airgap"):
            return "airgap"
        if opted_out_by_environment():
            return "environment_opt_out"
        if app and not login_shell_env.opt_outs_known(wait=_shell_wait()):
            return "login_shell_unread"
        if app:
            if not _known_repos_airgapped():
                return "unreadable"
            return _held_by_repos()
        return "repo_config" if not _repo_allows_ping() else "unreadable"
    except Exception:  # noqa: BLE001 - a config or git read that failed
        return "unreadable"


def _held_by_repos() -> str:
    """Why the known repos hold the daemon's sends, by the reason each
    verdict carries (_repo_reading): "repo_unreachable" when every one that
    holds them doesn't answer, "repo_unreadable" when each doesn't answer or
    its config can't be read or parsed, else "repo_airgap" (one was read to
    be air-gapped, or the list couldn't be read)."""
    from brindle import usage_events

    roots = sorted(_known_repo_roots() | usage_events.spool_roots())
    holding = [why for verdict, why in map(_root_reading, roots) if verdict]
    if not holding or None in holding:
        return "repo_airgap"
    return "repo_unreachable" if all(why == UNREACHABLE for why in holding) else "repo_unreadable"


def update(*, notice_seen: bool = False, enabled: bool | None = None,
           clear_environment_opt_out: bool = False, usage_stats: bool | None = None,
           caller_checked: bool = False) -> None:
    """``clear_environment_opt_out``: only for an explicit turn-on (``brindle
    privacy on``, the app's switch), which clears an opt-out kept from the
    environment (note_environment_opt_out).
    Turning the ping or ``usage_stats`` off deletes the usage spool (and the
    ping, its unsent funnel steps) under the state's lock, so a send that
    holds it finishes first and nothing collected before is sent after;
    turning the ping off turns ``usage_stats`` off too. A disable first
    waits for a request in flight (_disabling), so none goes after it.
    Opt-outs are written whoever asks. A turn-on raises PermissionError if
    this process has BRINDLE_AGENT_ID or, unless ``caller_checked``, a known
    coding-agent marker. The daemon checks the caller separately because its
    own environment does not describe the caller."""
    from brindle import usage_events

    if (enabled or usage_stats or clear_environment_opt_out) and (
            os.environ.get("BRINDLE_AGENT_ID") or (not caller_checked and agent_marker(os.environ))):
        raise PermissionError("an agent can't turn the activity ping or usage counts on")
    if not notice_seen and enabled is None and usage_stats is None and not clear_environment_opt_out:
        return      # nothing to write: no lock to wait for
    disables = enabled is False or usage_stats is False
    if disables:
        mark_opt_outs(enabled=enabled, usage_stats=usage_stats)
        usage_events.snapshot_roots()   # read before the lock: the purge keeps their air gaps
    if notice_seen and enabled is True:
        _snapshot_repos(True, fresh=True)   # the app's answer is shared under the lock
    try:
        with _disabling(disables):
            acknowledged = _update_locked(notice_seen=notice_seen, enabled=enabled,
                                          clear_environment_opt_out=clear_environment_opt_out,
                                          usage_stats=usage_stats)
    except _Busy:
        _record_opt_out(enabled=enabled, usage_stats=usage_stats)
        return
    if acknowledged:
        # A send this process has waiting goes by the notice's while now (send_later).
        _wake_waiting_sends()


def mark_opt_outs(*, enabled: bool | None, usage_stats: bool | None) -> None:
    """A disable's sticky opt-out (config.mark_opted_out), kept before it
    reads a repo or the state, or waits on any lock: a disable held up
    there, or stopped by Ctrl-C while it waits, leaves its opt-out on disk
    all the same (`brindle privacy off` calls it first of all). A
    switch-off of the ping turns the usage counts off too (_usage_off_locked)."""
    from brindle import usage_events

    if enabled is False:
        config.mark_opted_out("active_ping")
    if usage_stats is False or (enabled is False and usage_events.opted_in()):
        config.mark_opted_out("usage_stats")


def _update_locked(*, notice_seen: bool = False, enabled: bool | None = None,
                   clear_environment_opt_out: bool = False, usage_stats: bool | None = None) -> bool:
    """:func:`update`'s writes, with the state's lock held (forget's
    switch-off makes them in the same transaction as its forget request).
    True when the notice was recorded as seen now."""
    path = _state_path()
    # update_user, not set_user: set_user's own purge (purge_after_disable)
    # takes this lock, which is held here and purges below.
    # An explicit turn-on (update refused an agent's) clears the sticky
    # opt-out once it is written (below): only the opt-out files it saw
    # now, so one that fails keeps the opt-out and a newer one stands.
    seen = {key: config.opt_out_marks(key) for key, on in (("active_ping", enabled), ("usage_stats", usage_stats))
            if on is True}
    if enabled is not None:
        config.update_user("active_ping", lambda _: enabled, opt_out=enabled is False)
    if usage_stats is not None:
        config.update_user("usage_stats", lambda _: usage_stats, opt_out=usage_stats is False)
    if enabled is False:
        _usage_off_locked()
    state = config._read_json(path)
    changed = dict(state)
    # A yes this install didn't have yet, given in the app's notice, starts the wait before
    # the first send (NOT_BEFORE) as a command's does, though the notice was seen before or
    # another install's yes came first.
    acknowledged = notice_seen and (not _notice_current(changed) or (
        enabled is True and _notice_kind(changed) == OPT_IN))
    if acknowledged:
        _acknowledge(changed)
    if clear_environment_opt_out:
        if changed.get(ENV_OPT_OUT) or _opt_out_queued():
            _discard_supervisor_prompts()
        changed.pop(ENV_OPT_OUT, None)
        _queued_path().unlink(missing_ok=True)
    answered = notice_seen and enabled is True and consent_required()     # the app's notice, accepted
    if enabled is True:
        # Only the person's: update refuses an agent's.
        changed = _with_consent(changed)
        if answered:
            changed.pop(CONSENT_NOTICE, None)
    if enabled is False:
        _discard_supervisor_prompts()
        changed = _without_unsent_steps(changed)
        # Withdrawn: a later send needs a new opt-in where one is required.
        changed.pop(CONSENT, None)
        changed.pop(CONSENT_AT, None)
        changed.pop(CONSENT_NOTICE, None)
    if changed != state:
        config._replace_json(path, changed)
    for key, marks in seen.items():     # the turn-on and its consent are written
        config.clear_opt_out(key, marks)
    if acknowledged or answered:
        _share_notice_locked(path, changed, answered=answered, app=True)
    if enabled is False or usage_stats is False:
        # The ping's switch-off is forget(turn_off): its forget request is
        # queued in this same transaction, so a forget dispatch finishing
        # meanwhile can't drop the air gap kept for it (FORGET_VETO).
        _purge_usage(forget_follows=enabled is False)
    return acknowledged


def _with_consent(state: dict) -> dict:
    """``state`` with the person's explicit turn-on, the opt-in a region may
    require. There, first-use steps kept from before it are dropped, never sent."""
    if _granted(state):
        return state
    if consent_required():
        state = _without_unsent_steps(state)
    granted = {**state, CONSENT: GRANTED, CONSENT_AT: _today()}
    granted.pop(CONSENT_NOTICE, None)
    return granted


def _today() -> str:
    return date.today().isoformat()


def _utc_today() -> str:
    return _dt.datetime.fromtimestamp(_now(), _dt.timezone.utc).date().isoformat()


def _rolling_counted(state: dict) -> dict:
    dates = state.get(ROLLING_COUNTED)
    return dates if isinstance(dates, dict) else {}


def _days_between(earlier: object, later: str) -> int | None:
    try:
        return (_dt.date.fromisoformat(later) - _dt.date.fromisoformat(str(earlier))).days
    except ValueError:
        return None


def _prepare(state: dict, today: str) -> dict:
    """Bring the state to ping v2 under the lock, before any send: an id made
    before this release gets PRE_V2_CREATED as its creation day, no first
    day (it never sends ``new`` or ``age``) and every funnel step marked
    sent; an id ROTATE_DAYS old or older (or of an unreadable age) is
    replaced, keeping the first day, the day claims and the funnel steps.
    The id replaced waits in ``forget_pending``, one entry per backend it was
    sent to, so the server is asked to forget it as for any other old id
    (and `brindle privacy forget` still reaches it)."""
    if state.get("install") and "install_created" not in state:
        state["install_created"] = PRE_V2_CREATED
        state.setdefault("first_day", None)
        funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
        state[FUNNEL] = {**{step: {"day": None, "sent": True} for step in FUNNEL_STEPS}, **funnel}
    if state.get("install"):
        age = _days_between(state.get("install_created"), today)
        if age is None or age >= ROTATE_DAYS:
            targets = _forget_targets(state, state["install"])
            state.update(install=secrets.token_hex(16), install_created=today)
            state[SENT_TO] = {"install": state["install"], "bases": []}
            if targets:
                pending = _pending_forgets(state)
                state[FORGET_PENDING] = [*pending, *(t for t in targets if t not in pending)]
                state.pop(FORGET_TRIED, None)
    return state


def _ensure_install(state: dict, today: str) -> str:
    if not state.get("install"):
        state.update(install=secrets.token_hex(16), install_created=today)
    return state["install"]


def _version(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= VERSION_MAX_CHARS and VERSION_RE.fullmatch(value):
        return value
    return None


def _os() -> str:
    return OSES.get(platform.system(), "other")


def _age(first_day: object, today: str) -> str | None:
    if not first_day:
        return None
    days = _days_between(first_day, today)
    if days is None:
        return None
    return "0" if days <= 0 else "1-7" if days <= 7 else "8-30" if days <= 30 else "31+"


def _ping_body(state: dict, install: str, surface: str, version: str | None, staff: bool, today: str) -> dict:
    """Ping v2's body, each field computed now (the contract's part 1)."""
    body: dict[str, object] = {"install": install}
    if staff:
        body["staff"] = True
    body["surface"] = surface
    if surface == "cli":
        from brindle import __version__

        version = __version__
    if _version(version):
        body["version"] = version
    body["os"] = _os()
    age = _age(state.get("first_day"), today)
    if age is not None:
        # A ping with new: true is what creates an install record: an id a
        # forget made never says it, whatever its age.
        if state.get(FORGET_ROTATED) != install:
            body["new"] = age == "0"
        body["age"] = age
    signed_in = _kept_signed_in(state)
    if signed_in is not None:
        body["signed_in"] = signed_in
    return body


def _signin_mark() -> str | None:
    """Which sign-in is stored (auth.signin_generation: the marker, with the
    fallback a change that couldn't replace it leaves), read without the
    credentials; None when it can't be read."""
    from brindle.pro import auth

    try:
        return auth.signin_generation()
    except Exception:  # noqa: BLE001 - unreadable: no sign-in to tie an answer to
        return None


def note_staff(base: str, value: bool | None, mark: str | None, signed_in: bool | None = None,
               *, key: str | None = None) -> None:
    """Keep whether the account signed in on ``base`` is staff (None: not
    known) where the send reads it, for the sign-in the marker said ``mark``
    before the answer was read, and apart from it whether a sign-in is
    stored at all (``signed_in``, for ping v2's field; None: not known).
    ``key`` identifies the answer local debug recording reads.
    Called by a command or the app's session that learned it, never by the
    send. A state held by another trigger is left as it is: the next trigger
    learns it again."""
    try:
        path = _state_path()
        kept = {STAFF: None if value is None or mark is None else
                {"base": base, "signin": mark, "value": value is True, "key": key},
                SIGNED_IN: None if signed_in is None or mark is None else {"signin": mark, "value": signed_in}}
        state = config._read_json(path)
        if all(state.get(k) == v for k, v in kept.items()):
            return
        with _locked(path):
            state = config._read_json(path)
            changed = {k: v for k, v in state.items() if k not in kept}
            changed.update({k: v for k, v in kept.items() if v is not None})
            if changed != state:
                config._replace_json(path, changed)
    except (OSError, ValueError):
        pass


def learn_staff() -> None:
    """A trigger's own process (a command, the app's session) keeps the staff
    answer for the current sign-in, from what ``/me`` answered before
    (debuglog.remember_staff), for the send and debug recording. The
    marker and the credentials are read under the refresh lock, which every
    sign-in change holds, so they are one sign-in's; waiting LEARN_WAIT at
    most, else nothing is learned (the send then finds no answer). They are
    kept once that lock is let go: keeping them takes the state's lock,
    which waits for the daemon's read of the login shell (_locked), and
    nothing waits on that read holding the refresh lock. A sign-in change
    in between replaces the marker, so what is kept counts for nothing."""
    from brindle import debuglog
    from brindle.pro import auth

    try:
        with auth.refresh_lock(LEARN_WAIT):
            store, _ = debuglog._account()
            creds = store.load() or {}
            base = auth.base_url(creds.get("base_url"))
            signed_in = bool(creds.get("refresh_token"))
            key = debuglog._signin_key(base, creds) if signed_in else None
            value = debuglog._staff_answer(key)
            learned = (base, value, _signin_mark(), signed_in)
        note_staff(*learned, key=key)
    except Exception:  # noqa: BLE001 - nothing learned: the send finds no answer
        pass


def drop_staff() -> None:
    """Forget the staff answer and signed-in state kept for the send: the
    sign-in is changing and its marker couldn't be replaced (auth), so they
    can't be told apart from the new sign-in's. Called holding the refresh
    lock: it never waits for the login shell's read, and waits LOCK_WAIT at
    most for the state's lock. Best effort."""
    path = _state_path()
    try:
        state = config._read_json(path)
        if STAFF not in state and SIGNED_IN not in state:
            return
        with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT, shell=False):
            state = config._read_json(path)
            changed = {k: v for k, v in state.items() if k not in (STAFF, SIGNED_IN)}
            if changed != state:
                config._replace_json(path, changed)
    except (OSError, ValueError, TimeoutError):
        pass


def debug_account() -> tuple[bool | None, bool | None]:
    """Whether an account is signed in and its staff answer, read from disk."""
    from brindle import debuglog

    try:
        state = config._read_json(_state_path())
    except (OSError, ValueError):
        return None, None
    signed_in = _kept_signed_in(state)
    if signed_in is not True:
        return signed_in, None
    kept = state.get(STAFF)
    if not isinstance(kept, dict) or kept.get("signin") != state[SIGNED_IN]["signin"]:
        return signed_in, None
    key = kept.get("key")
    # The ping's copy may lag when its state lock is busy. The per-sign-in
    # record has the latest staff decision, including revocations.
    return signed_in, debuglog._staff_answer(key) if isinstance(key, str) else None


def _kept_staff(state: dict) -> bool | None:
    """The staff answer for the sign-in the marker names now, or None after
    a login, logout or org switch. The ping also requires a matching backend."""
    from brindle.pro import auth

    kept = state.get(STAFF)
    if not isinstance(kept, dict) or not isinstance(kept.get("value"), bool):
        return None
    try:
        if kept.get("base") != auth.base_url():
            return None
    except Exception:  # noqa: BLE001 - no backend to compare with
        return None
    mark = _signin_mark()
    return kept["value"] if mark is not None and kept.get("signin") == mark else None


def _kept_signed_in(state: dict) -> bool | None:
    """Whether a sign-in was stored, as a trigger kept it for the sign-in the
    marker names now (whatever the staff answer), or None: not known, and the
    field is left out. Never read from the credentials."""
    kept = state.get(SIGNED_IN)
    if not isinstance(kept, dict) or not isinstance(kept.get("value"), bool):
        return None
    mark = _signin_mark()
    return kept["value"] if mark is not None and kept.get("signin") == mark else None


def _staff_pending(state: dict) -> bool:
    """Whether a send now could report a staff member as not staff, so it
    waits, claiming nothing: signed in (or a sign-in was made here and whether
    one is stored isn't known), with no staff answer for it, and none looked
    for yet (_ask_staff). Signed out, or never signed in, never waits; nor
    does a marker that can't be read, which no answer could be tied to."""
    from brindle.pro import auth

    signed_in, mark = _kept_signed_in(state), _signin_mark()
    if mark is None or signed_in is False or (signed_in and _kept_staff(state) is not None):
        return False
    if state.get(STAFF_ASKED) == mark:
        return False    # looked for, and there is none: sent as not staff
    return signed_in is True or auth.signin_marker().exists()


def _staff_ask_path() -> Path:
    """The lock that makes one trigger's staff lookup at a time, in any
    process; not the state's lock, which nothing holds on the network."""
    return _state_path().with_name("staff-ask.lock")


def _ask_staff(app: bool) -> bool:
    """A trigger's process, before its send's random while: for a sign-in
    whose sends wait on the staff answer (_staff_pending), look for it once,
    asking ``/me`` if none is kept (debuglog.staff). The send itself never
    asks. However the lookup ends, the sends then go. True when a lookup was
    under way just now, here or in another trigger."""
    from brindle import debuglog

    try:
        path = _state_path()

        def waiting() -> bool:
            state = config._read_json(path)
            return _notice_current(state) and _may_send(app) and _staff_pending(state)

        if not waiting():
            return False
        learn_staff()       # an answer already kept needs no /me
        if not waiting():
            return False
        with filelock.locked(_staff_ask_path()):
            if not waiting():       # another trigger looked meanwhile
                return True
            mark = _signin_mark()
            try:
                debuglog.staff()    # keeps an answer where the send reads it (remember_staff)
            finally:
                with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT):
                    state = config._read_json(path)
                    if mark == _signin_mark():
                        config._replace_json(path, {**state, STAFF_ASKED: mark})
        return True
    except Exception:  # noqa: BLE001 - the send waits; the next trigger looks again
        return False


def _wait_after_lookup(app: bool, daemon: bool) -> None:
    """A trigger's random while before its send, with the staff lookup ahead
    of it. A lookup that could only be made after the wait (the notice
    accepted during it, a new sign-in) gets a while of its own, so the send
    never goes right beside the call."""
    _ask_staff(daemon)
    _wait_to_send(app)
    if _ask_staff(daemon):
        _wait_to_send(app)


def _record_locked(path: Path, state: dict, *, opted_in: bool = False) -> None:
    """Write the current notice as seen, and with ``opted_in`` the person's
    opt-in with it, holding the state's lock."""
    _acknowledge(state)
    if opted_in:
        # As `brindle privacy on` (_update_locked), but no opt-out is cleared:
        # none was set as last checked, and one made since stands.
        config.update_user("active_ping", lambda _: True)
        state = _with_consent(state)
        state.pop(CONSENT_NOTICE, None)
    config._replace_json(path, state)
    _share_notice_locked(path, state, answered=opted_in)
    # A send waiting elsewhere (the daemon's, another command's helper) goes
    # by the notice's while now.
    _wake_waiting_sends()


def _share_notice_locked(path: Path, state: dict, *, answered: bool, app: bool = False) -> None:
    # An opt-out can set its own marker while the state lock is held. Check
    # after writing the grant before keeping its answer for other installs.
    answered = answered and _switched_on(app=app)
    if answered:
        try:
            config._replace_json(path, {**state, CONSENT_NOTICE: POLICY_VERSION})
        except OSError:
            answered = False
    _note_person_seen(answered=answered)


def _record_shown(kind: str, shown: str, signin: str | None, *, seen: bool, opted_in: bool = False) -> dict:
    """Record a notice the person took their time over (_record_locked), only
    while it still holds: not seen or answered elsewhere meanwhile (``seen``:
    whether it was seen already when shown), not switched off, the same kind
    and text, and the same sign-in. Waits LOCK_WAIT at most for the
    state's lock, else TimeoutError. Returns the state as it then is."""
    # The repo's config read again now, holding no lock: the check under the
    # lock goes by this read, not the one made before the person started
    # reading (a minute ago, maybe).
    _snapshot_repos(False, fresh=True)
    path = _state_path()
    with _locked(path, until=time.monotonic() + LOCK_WAIT):
        state = config._read_json(path)
        if (_switched_on() and _notice_due(state) and _notice_current(state) == seen and _notice_kind(state) == kind
                and _signin_mark() == signin and notice_text(state) == shown):
            _record_locked(path, state, opted_in=opted_in)
        return config._read_json(path)


def _keep_answer(yes: bool, shown: str, signin: str | None, seen: bool) -> bool:
    """Keep the person's answer to the opt-in a command asked for; False when
    it couldn't be. A yes gives the opt-in while what was ``shown`` still
    holds (_record_shown). A no is `brindle privacy off`, whatever changed
    meanwhile: the switch goes off on this install, for any region and policy
    version until the person turns it on, and a yes given in another terminal
    is withdrawn. It is written though another brindle holds the state (forget),
    its forget requests are left to the command's helper (cli_trigger), and it
    isn't a notice seen: the person's other installs ask for themselves."""
    try:
        if yes:
            state = _record_shown(OPT_IN, shown, signin, seen=seen, opted_in=True)
            return _granted(state) and config.active_ping_setting()
        try:
            forget(turn_off=True, send=False)
        except (OSError, ValueError):   # the switch is written before all else (mark_opt_outs)
            pass
        return not config.active_ping_setting()
    except Exception:  # noqa: BLE001 - not kept: the command says so and goes on
        return False


@contextmanager
def _reserved_question():
    """Reserve the opt-in question while it is up, for all this OS user's
    installs: False while another terminal has it up, or where it can't be
    reserved (~/.brindle can't be written): then it is left to a later command.
    Closing the file lets it go, however the question (or its command) ended."""
    path = _person_path().with_name("privacy-question.lock")
    fd = None
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)  # mode-ok: an empty lock, no secret in it
            filelock.acquire(fd, blocking=False)
        except OSError:
            ours = False
        else:
            ours = True
        yield ours
    finally:
        if fd is not None:
            os.close(fd)


def _ask_opt_in(ask) -> None:
    """Ask for the region's opt-in (cli_trigger), if it is still to be asked
    for, in one terminal at a time: another leaves it to a later command."""
    with _reserved_question() as ours:
        # Read once it's reserved: another terminal may have answered until now.
        state = config._read_json(_state_path())
        seen = _notice_current(state)
        if ours and _notice_due(state) and _notice_kind(state) == OPT_IN and config.active_ping_setting():
            shown, signin = notice_text(state), _signin_mark()
            ask(shown, lambda yes: _keep_answer(yes, shown, signin, seen))


def cli_trigger(show_notice, ask, launch, *, count_activity: bool, waits: bool = False) -> None:
    """Handle the privacy notice and pending forgets for a CLI command.

    Work commands can also send the day's ping and usage batch.
    ``show_notice`` shows the policy line and says whether it was seen;
    ``waits``: only once the person pressed Enter. Where the region's opt-in
    is still to give, ``ask`` shows the line and asks for it instead, whatever
    the command and though the notice was seen before (_notice_due), and
    hands a yes (True) or no to the function it is given, which says whether
    it was kept (_keep_answer); with nobody to ask, or no answer, it hands
    over nothing, and a later command asks. What waits for the person runs
    without the state's lock: the daemon, hooks and other commands go on
    meanwhile.
    """
    from brindle import usage_events

    try:
        note_environment_opt_out()
        if in_ci():     # nothing goes from CI: no notice, no send, no waiting forget
            return
        path = _state_path()
        state = config._read_json(path)
        _share_local_seen(state)
        today = _today()
        forget = _forget_due(state, today) or _queued_forget()
        def activity_due(state: dict) -> bool:
            return count_activity and consented(state) and (_due(state, today) or usage_events.due(state))

        # With nothing to show or send, skip reading the repo config, which runs git.
        if not _notice_due(state) and not activity_due(state) and not forget and not _account_due(state):
            return
        # The notice is shown where the opt-in is still to give too, with the
        # question: only a yes gives it, never seeing the notice.
        send = switched = _switched_on()
        if send and not _notice_current(state) and _account_due(state):
            # Signed in, the notice may have been seen on another machine
            # already: the account is asked before it is shown (once a day
            # and once per policy, ACCOUNT_TIMEOUT at most). While the sign-in
            # kept changing as it was asked, the notice waits for a later one.
            held = not sync_account()
        else:
            held = False
        # Read again: seen, or switched off, in another terminal while this one checked.
        state = config._read_json(path)
        if send and not held and _notice_due(state) and config.active_ping_setting():
            kind = _notice_kind(state)
            if kind == OPT_IN or waits:
                if kind == OPT_IN:
                    _ask_opt_in(ask)
                else:
                    shown, signin = notice_text(state), _signin_mark()
                    if show_notice(shown):
                        _record_shown(kind, shown, signin, seen=False)
                state = config._read_json(path)
                send = switched = _switched_on()
                forget = _forget_due(state, today) or _queued_forget()     # a no queues this install's
            else:
                with _locked(path):
                    state = config._read_json(path)
                    # Not seen elsewhere meanwhile, and still no opt-in to ask
                    # for: that notice is never recorded unasked.
                    if (not _notice_current(state) and _notice_kind(state) == kind
                            and show_notice(notice_text(state))):
                        _record_locked(path, state)
        send = send and activity_due(state)
        # The staff answer is learned by the helper (send_pending), never
        # here: a slow keychain holds up no command. So is the account's
        # record of the notice (sync_account), unless the notice was to show.
        if send or forget or (switched and _account_due(state)):
            with _reserved_pending(count_activity=count_activity) as owned:
                # None: a helper an earlier command started still owns the
                # pending send (it reads everything afresh when it sends).
                if owned is not None:
                    launch(owned, count_activity=count_activity)
    except Exception:
        pass


def app_trigger(version: str | None = None, *, count_activity: bool = True) -> None:
    """Schedule the app's privacy work, plus activity when it reports use.
    An activity trigger keeps the staff answer before the existing send delay.
    ``version``: the app's own version, sent as the ping's (and kept for a
    send a funnel step asks for later, send_in_background)."""
    from brindle import usage_events

    global _app_version
    if version is not None:
        _app_version = version
    try:
        note_environment_opt_out()
        state = config._read_json(_state_path())
        _share_local_seen(state, app=True)
        if count_activity and _may_send(True) and (_due(state, _today(), "app") or usage_events.due(state)):
            learn_staff()
        if _account_due(state):
            _detach(sync_account)   # its network off the request's way
        if not count_activity and (_forget_due(state, _today()) or _queued_forget()):
            _detach(_send_app_privacy)
    except Exception:  # noqa: BLE001 - the send checks everything again itself
        pass
    if count_activity:
        send_in_background(app=True, version=version)
    # Steps recorded before (another launch, a daemon restart) go at their own times.
    schedule_funnel()


def _send_app_privacy() -> None:
    with _reserved_pending(count_activity=False) as owned:
        if owned is not None:
            send_later(app=True, count_activity=False)


def _base() -> str:
    """The backend the telemetry goes to now."""
    from brindle.pro import auth

    return auth.base_url()


def _sent_to(state: dict, install: object) -> list[str] | None:
    """The backends ``install`` was sent to (SENT_TO), or None when no send
    was claimed for it."""
    kept = state.get(SENT_TO)
    if not isinstance(kept, dict) or kept.get("install") != install or not install:
        return None
    return [b for b in kept.get("bases") or [] if isinstance(b, str)]


def _note_sent_to(state: dict, install: str, base: str) -> None:
    """Add ``base`` to the backends the current id was sent to, in the locked
    write that claims a send to it."""
    bases = _sent_to(state, install) or []
    state[SENT_TO] = {"install": install, "bases": bases if base in bases else [*bases, base]}


def pinged(state: dict) -> bool:
    """Whether a ping of the current id was answered with a 2xx (PING_OK):
    a claim alone (the day's reservation) isn't, since that ping may have
    failed or never gone, and the server may not know the id."""
    return bool(state.get("install")) and state.get(PING_OK) == state.get("install")


class NoRoute(Exception):
    """A proxy applies that these requests can't go through (socks, or TLS to
    the proxy itself): nothing is sent, never around the proxy."""


PROXY_NAMES = ("https_proxy", "http_proxy", "all_proxy", "no_proxy")


def _proxy_settings() -> dict[str, str]:
    """The proxy settings a request goes by, each of PROXY_NAMES in either
    case (lower case first, as curl and urllib read them): this process's
    environment's, else the one the daemon read from the login shell (the
    app's daemon is started without the person's shell). Raises NoRoute in
    the daemon while its read of the login shell failed or hasn't answered:
    a proxy it may name is unknown, and nothing goes direct past it."""
    from brindle import login_shell_env

    wait = not _holding()
    if not login_shell_env.proxies_known(wait=wait):
        raise NoRoute("the login shell's proxy settings are unknown")
    shell = login_shell_env.proxy_settings(wait=wait)
    found: dict[str, str] = {}
    for name in PROXY_NAMES:
        for source in (os.environ, shell):
            value = source.get(name) or source.get(name.upper())
            if value:
                found[name] = value
                break
    return found


def _proxy_for(scheme: str, host: str, port: int) -> urllib.parse.SplitResult | None:
    """The proxy a request to ``scheme://host:port`` goes through, as
    HTTPS_PROXY, HTTP_PROXY, ALL_PROXY and NO_PROXY say (_proxy_settings),
    or None to go direct. A proxy these requests can't go through (socks,
    TLS to the proxy itself, a value that is no URL) raises NoRoute."""
    settings = _proxy_settings()
    no_proxy = settings.get("no_proxy")
    if no_proxy and (urllib.request.proxy_bypass_environment(f"{host}:{port}", {"no": no_proxy})
                     or urllib.request.proxy_bypass_environment(host, {"no": no_proxy})):
        return None
    chosen = settings.get(f"{scheme}_proxy") or settings.get("all_proxy")
    if not chosen:
        return None
    try:
        proxy = urllib.parse.urlsplit(chosen.strip() if "://" in chosen else "http://" + chosen.strip())
        proxy.port      # raises on a port that is no port
    except ValueError:
        raise NoRoute("not a proxy URL") from None
    if proxy.scheme != "http" or not proxy.hostname:
        raise NoRoute(proxy.scheme)
    return proxy


def _resolve(host: str, port: int, deadline: float) -> list:
    """``host``'s addresses, looked up by the time ``deadline`` (monotonic)
    comes: a lookup still going then is left to finish on its own. A literal
    IP address needs no lookup, so it starts no thread."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    found: dict[str, object] = {}
    done = threading.Event()

    def look() -> None:
        try:
            found["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            found["error"] = error
        finally:
            done.set()

    threading.Thread(target=look, daemon=True, name="brindle-active-ping-lookup").start()
    if not done.wait(max(0.0, deadline - time.monotonic())):
        raise TimeoutError("the name lookup ran past the request's deadline")
    if "error" in found:
        raise found["error"]  # type: ignore[misc]
    return found["infos"]  # type: ignore[return-value]


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("past the request's deadline")
    return left


class _Cutoff:
    """Shuts a request's connection down at its deadline, whatever it is
    doing then: a proxy's CONNECT, the TLS handshake, the request's write,
    or an answer that dribbles in a byte at a time (each of which a socket
    timeout alone bounds only per call). It holds its own duplicate of the
    connection's socket (TLS takes over the one http.client made), made by
    socket.dup: Windows' os.dup refuses a socket's handle, which failed
    every request there."""

    def __init__(self, deadline: float) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._over = False
        self.fired = False      # the deadline came: whatever was read since is cut short
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._cut)
        self._timer.daemon = True
        self._timer.start()

    def watch(self, sock: socket.socket) -> None:
        with self._lock:
            if self._over:
                raise TimeoutError("past the request's deadline")
            if self._sock is None:
                self._sock = sock.dup()

    def _cut(self) -> None:
        with self._lock:
            if self._over:
                return
            self._over = self.fired = True
            cut, self._sock = self._sock, None
        if cut is not None:
            try:
                cut.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                cut.close()

    def close(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._over = True
            held, self._sock = self._sock, None
        if held is not None:
            held.close()


def _bounded_socket(deadline: float, cutoff: _Cutoff):
    """http.client's ``_create_connection`` for one request: the name lookup
    and each address's connect get only what is left of ``deadline``, and
    the connection is cut at it (``cutoff``)."""
    def create(address, *_args, **_kwargs):
        host, port = address
        error: OSError = OSError(f"no address for {host}")
        for family, kind, proto, _, addr in _resolve(host, port, deadline):
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(_left(deadline))
                sock.connect(addr)
                cutoff.watch(sock)
                return sock
            except OSError as failed:
                sock.close()
                error = failed
        raise error

    return create


# The monotonic time each open connection's request must be done by (_connect),
# and what cuts it then.
_deadlines: dict[int, float] = {}
_cutoffs: dict[int, _Cutoff] = {}


def _bound(client: http.client.HTTPConnection) -> None:
    """Give ``client``'s socket only what is left of its request's deadline."""
    deadline = _deadlines.get(id(client))
    if deadline is None:
        return
    left = _left(deadline)
    sock = getattr(client, "sock", None)
    if isinstance(sock, socket.socket):
        sock.settimeout(left)


def _connect(route: str = "/active", base: str | None = None) -> tuple[http.client.HTTPConnection, str]:
    """A connection to ``base`` (the ping's backend now if None), opened (TLS
    included, through the proxy the environment names), and the path to
    send to: no request on it yet (_request). Everything the request does,
    from the name lookup to its answer, is bounded by the route's deadline."""
    from brindle.pro import auth

    seconds = ACTIVE_DEADLINE if route == "/active" else NETWORK_DEADLINE
    url = auth.check_url(base or auth.base_url())
    path = url.path.rstrip("/")
    if not path.endswith("/v1"):
        path += "/v1"
    https = url.scheme == "https"
    port = url.port or (443 if https else 80)
    proxy = _proxy_for(url.scheme, url.hostname, port)
    connection = http.client.HTTPSConnection if https else http.client.HTTPConnection
    if proxy is None:
        client = connection(url.hostname, url.port, timeout=seconds)
    else:
        client = connection(proxy.hostname, proxy.port or 80, timeout=seconds)
        auth_header = _proxy_authorization(proxy)
        if https:
            client.set_tunnel(url.hostname, port, headers=auth_header)
        else:
            # A plain request goes to the proxy whole, in absolute form.
            path = f"http://{url.hostname}:{port}{path}"
            _proxy_headers[id(client)] = auth_header
    # The deadline starts once the connection is set up: making an https one
    # builds its TLS context, which reads the system's certificates (on
    # Windows, its certificate stores). That took the whole deadline on a busy
    # machine, and the request was dropped before its name lookup.
    deadline = time.monotonic() + seconds
    cutoff = _Cutoff(deadline)
    client._create_connection = _bounded_socket(deadline, cutoff)
    _deadlines[id(client)] = deadline
    _cutoffs[id(client)] = cutoff
    try:
        client.connect()
        _bound(client)
    except BaseException:
        _close(client)
        raise
    return client, path + route


def _proxy_authorization(proxy: urllib.parse.SplitResult) -> dict[str, str]:
    if proxy.username is None:
        return {}
    pair = f"{urllib.parse.unquote(proxy.username)}:{urllib.parse.unquote(proxy.password or '')}"
    return {"Proxy-Authorization": "Basic " + base64.b64encode(pair.encode()).decode("ascii")}


# The headers a plain-http request through a proxy carries for it (_connect).
_proxy_headers: dict[int, dict[str, str]] = {}


def _close(client: http.client.HTTPConnection) -> None:
    _deadlines.pop(id(client), None)
    _proxy_headers.pop(id(client), None)
    cutoff = _cutoffs.pop(id(client), None)
    try:
        client.close()
    finally:
        if cutoff is not None:
            cutoff.close()


def _request(client: http.client.HTTPConnection, path: str, body: dict, *, writing=None) -> None:
    """Write a request on an open connection, within what is left of the
    request's deadline (and cut at it: _Cutoff). ``writing`` is called once
    nothing is left that could fail with the request unwritten."""
    _bound(client)
    if writing is not None:
        writing()
    client.request("POST", path, json.dumps(body),
                   {"Content-Type": "application/json", "User-Agent": "brindle",
                    **_proxy_headers.get(id(client), {})})


def _answer(client: http.client.HTTPConnection, *, header: str | None = None) -> tuple[int | None, str | None]:
    """The response status and requested header, read within what is left of the
    request's deadline, however slowly it comes (_Cutoff); never with the
    state's lock held."""
    _bound(client)
    response = client.getresponse()
    status = getattr(response, "status", None)
    value = response.getheader(header) if header is not None else None
    response.close()
    cutoff = _cutoffs.get(id(client))
    if cutoff is not None and cutoff.fired:
        # Cut at the deadline: an answer read to its cut end isn't an answer.
        return None, None
    return (status if isinstance(status, int) else None), value


class _Held(Exception):
    """A request whose send was no longer allowed when it came to be written."""


def post(route: str, body: dict, *, allowed=None, base: str | None = None, app: bool | None = None,
         reads=None) -> int | None:
    """POST ``body`` to one of the telemetry routes, on ``base`` (the backend
    now if None); the response's status, or None when it couldn't be sent or
    answered, all within the route's deadline. Never called with
    the state's lock held, and it never holds it on the network: the name
    lookup and the connect hold no lock; then, holding the dispatch lock
    (_dispatch_path), ``allowed`` is checked under the state's lock (False
    raises _Held, and nothing is written), and the request is written and
    its answer read with the state's lock let go. A disable takes the
    dispatch lock first: it waits for a request already checked, and every
    one checked after it sees it. ``app``: whose send it is (the daemon's or
    a command's), for the repo verdicts ``allowed`` uses, read afresh once
    connected, before those locks are taken (_snapshot_repos), with the
    request's own (``reads``) in the same pass, and those once more under
    both locks, within the request's deadline (_recheck)."""
    try:
        client, target = _connect(route, base)
    except Exception:  # noqa: BLE001 - offline, no backend, no usable proxy: not sent
        return None
    until = _deadlines.get(id(client))
    try:
        if app is not None:
            _snapshot_repos(app, fresh=True, extra=reads)
        with _locked(_dispatch_path(), blocking=True, until=until):
            if allowed is not None:
                with _locked(_state_path(), blocking=True, until=until):
                    if reads is not None:
                        _recheck(reads, until)
                    if not allowed():
                        raise _Held
            _request(client, target, body)
            status, _ = _answer(client)
            return status
    except _Held:
        raise
    except Exception:  # noqa: BLE001 - lost on the way: not known to have arrived
        return None
    finally:
        _close(client)


def _recheck(reads, until: float | None) -> None:
    """The request's own repo reads (``reads``) once more, holding the
    dispatch and the state's locks, just before ``allowed`` decides: a repo
    whose config changed while this waited for either lock (behind another
    send) is seen. ``reads`` returns False at the first repo that refuses,
    and that holds the send (_Held) without reading the rest. All of them
    together get no more than what is left of the request's deadline
    (``until``, monotonic; NETWORK_DEADLINE from now without one), each no
    more than REPO_READ_LIMIT (a repo whose read is stuck answers at once:
    _read_repo); one not read in time fails closed. A read that can't be
    made at all holds the send too."""
    _held.recheck = _held.fresh = True
    _held.read_until = until if until is not None else time.monotonic() + NETWORK_DEADLINE
    try:
        if reads() is False:
            raise _Held
    except _Held:
        raise
    except Exception:  # noqa: BLE001 - fails closed
        raise _Held from None
    finally:
        _held.recheck = _held.fresh = False
        _held.read_until = None


def _due(state: dict, today: str, surface: str = "cli") -> bool:
    """Whether ``surface``'s day is still to claim: each surface claims its own
    (``last_sent`` for the command line, ``last_sent_app`` for the app)."""
    last = state.get(LAST_SENT[surface])
    return _notice_current(state) and (not isinstance(last, str) or last < today)


_SUPERVISOR_PROMPT = "active-ping-supervisor-prompt"
_APP_SESSION = "active-ping-app-session"
_app_launch = ContextVar("active_ping_app_launch", default=False)


@contextmanager
def app_session_launch(app: bool = True):
    """Keep the desktop launch source before its CLI can submit a prompt."""
    token = _app_launch.set(app)
    try:
        yield
    finally:
        _app_launch.reset(token)


def mark_app_session(conn, agent) -> None:
    """Record the desktop source in the agent's creation transaction.

    Delegated agents keep their parent's source across processes.
    """
    conn.execute("INSERT INTO agent_marks (agent_id, kind, value) SELECT ?, ?, '1' "
                 "WHERE ? OR EXISTS (SELECT 1 FROM agent_marks WHERE agent_id = ? AND kind = ?)",
                 (agent.id, _APP_SESSION, _app_launch.get(), agent.parent_id, _APP_SESSION))


def launch_surface(db=None, agent_id: str | None = None) -> str:
    """The surface that started this action or launched its acting agent."""
    app = _app_launch.get() or (db is not None and agent_id is not None and db.mark(agent_id, _APP_SESSION))
    return "app" if app else "cli"


def _app_view_attached(agent) -> bool:
    """Whether a desktop terminal view is attached to the supervisor's pane."""
    from brindle import tmux

    # psmux's TMUX_PANE is the same in every session: own_pane packs it with its session's.
    pane = tmux.DIALECT.own_pane() or agent.tmux_window
    if not pane.startswith("%"):
        return False
    return tmux.DIALECT.app_view_on(pane, server=agent.tmux_server)


@dataclass(frozen=True)
class _PromptActivity:
    day: str
    # The detached CLI helper has a working directory. The daemon checks the
    # workspaces that recorded a prompt instead.
    workspaces: tuple[str, ...] = ()


def _discard_supervisor_prompts(repo_root: str | None = None) -> None:
    """Discard pending CLI activity under the same state lock as its writes."""
    from brindle import paths
    from brindle.db import DB

    if not config.db_path().exists():
        return
    with closing(DB().conn) as conn:
        if repo_root is None:
            conn.execute("DELETE FROM agent_marks WHERE kind=?", (_SUPERVISOR_PROMPT,))
        else:
            conn.execute(
                "DELETE FROM agent_marks WHERE kind=? AND agent_id IN "
                "(SELECT a.id FROM agents a JOIN workspaces w ON w.id=a.workspace_id"
                f" WHERE {paths.sql_same('w.repo_root')} OR {paths.sql_same('w.path')})",
                (_SUPERVISOR_PROMPT, paths.sql_arg(repo_root), paths.sql_arg(repo_root)),
            )


def _prompt_still_marked(prompt: _PromptActivity) -> bool:
    """A queued or in-flight prompt still has a mark in one of its workspaces."""
    from brindle.db import DB

    if not config.db_path().exists():
        return False
    paths = prompt.workspaces or (os.getcwd(),)
    with closing(DB().conn) as conn:
        marks = conn.execute(
            "SELECT w.path FROM agent_marks m JOIN agents a ON a.id=m.agent_id "
            "JOIN workspaces w ON w.id=a.workspace_id WHERE m.kind=? AND m.value=?",
            (_SUPERVISOR_PROMPT, prompt.day),
        )
        return any(row["path"] in paths for row in marks)


def _prompt_repos_allow(workspaces: tuple[str, ...]) -> bool:
    return not workspaces or any(
        _repo_verdict("prompt-allows", workspace, _path_allows_ping, closed=False)
        for workspace in workspaces
    )


def _prompt_due(state: dict, day: str) -> bool:
    from brindle import usage_events

    return _notice_current(state) and (
        _due(state, day) or usage_events.due(state) or _forget_due(state, _today()) or _account_due(state)
    )


def note_supervisor_prompt(db, agent) -> None:
    """Leave only the prompt's local day for the daemon or a detached helper."""
    try:
        if in_ci() or airgap.enabled() or any(says_off(os.environ.get(name), name) for name in OPT_OUTS):
            return
        today = _today()
        path = _state_path()
        if not _prompt_due(config._read_json(path), today):
            return
        # A shared pane belongs to the app for counting, even when the person types in tmux.
        if db.mark(agent.id, _APP_SESSION) or _app_view_attached(agent):
            return
        workspace = db.get_workspace(agent.workspace_id)
        if not workspace or not _may_send(False) or not _prompt_repos_allow((workspace.path,)):
            return
        with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT):
            state = config._read_json(path)
            if (not _prompt_due(state, today) or not consented(state) or not config.active_ping_setting()
                    or state.get(ENV_OPT_OUT) or _opt_out_queued()):
                return
            if db.mark(agent.id, _SUPERVISOR_PROMPT) != today:
                db.set_mark(agent.id, _SUPERVISOR_PROMPT, today)
        if not _daemon_listening():
            from brindle.cli import _launch_active_ping

            with _reserved_pending(count_activity=True) as owned:
                if owned is not None:
                    _launch_active_ping(owned, prompt_day=today, cwd=workspace.path)
    except Exception:  # noqa: BLE001 - telemetry must never fail the hook
        pass


_CONNECTING = frozenset({errno.EINPROGRESS, getattr(errno, "WSAEWOULDBLOCK", errno.EINPROGRESS)})
PROBE_WAIT = 0.05     # seconds a probe of the daemon's TCP port waits for a loopback handshake


def _daemon_listening() -> bool:
    from brindle import procs
    from brindle.daemon import lifecycle

    unix = getattr(socket, "AF_UNIX", None)     # Windows' Python has none
    try:
        if unix is not None:
            with socket.socket(unix, socket.SOCK_STREAM) as sock:
                sock.setblocking(False)
                if sock.connect_ex(str(lifecycle.socket_path())) in (0, errno.EAGAIN, errno.EINPROGRESS):
                    return True
    except OSError:
        pass
    # A TCP-only daemon has no Unix socket. Probe the local port without
    # waiting for a handshake or running a process to identify its owner.
    info = lifecycle.read_info()
    if not info or info.get("socket"):
        return False
    pid, port = info["pid"], info.get("port")
    if pid <= 0 or not isinstance(port, int) or not 0 < port <= 65535:
        return False
    try:
        if not procs.alive(pid):
            return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setblocking(False)
            result = sock.connect_ex(("127.0.0.1", port))
            # Still connecting: EINPROGRESS, or Winsock's WSAEWOULDBLOCK, whose
            # loopback handshake needn't be done the instant select looks.
            return result == 0 or (
                result in _CONNECTING and bool(select.select((), (sock,), (), PROBE_WAIT)[1])
                and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
            )
    except (OSError, OverflowError, ValueError):
        return False


def sweep_supervisor_prompts(db) -> None:
    """Schedule the CLI day's ping on the daemon's existing maintenance pass."""
    try:
        now = _dt.datetime.fromtimestamp(_now())
        day = now.date()
        today = day.isoformat()
        # Allow the CLI delay and one maintenance pass for prompts across midnight.
        midnight = _dt.datetime.combine(day, _dt.time.min)
        oldest = ((day - _dt.timedelta(days=1)).isoformat()
                  if (now - midnight).total_seconds() <= max(CLI_DELAY) + 60 else today)
        rows = db.marks_of_kind(_SUPERVISOR_PROMPT)
        if any(row["value"] < oldest for row in rows):
            with db.tx() as conn:
                conn.execute("DELETE FROM agent_marks WHERE kind=? AND value<?", (_SUPERVISOR_PROMPT, oldest))
        state = config._read_json(_state_path())
        if not _prompt_due(state, today):
            return
        repos = set()
        latest = ""
        for row in rows:
            recorded = row["value"]
            if recorded in (oldest, today) and _prompt_due(state, recorded) and (agent := db.get_agent(row["agent_id"])):
                if workspace := db.get_workspace(agent.workspace_id):
                    repos.add(workspace.path)
                    latest = max(latest, recorded)
        if repos:
            send_in_background(prompt=_PromptActivity(latest, tuple(sorted(repos))))
    except Exception:  # noqa: BLE001 - telemetry must never stop maintenance
        pass


def send_if_due(*, app: bool = False, version: str | None = None, count_activity: bool = True,
                prompt: _PromptActivity | None = None) -> None:
    """Send pending forgets, then activity if requested.

    The desktop app sends its own version and any unsent funnel steps.
    """
    from brindle import usage_events

    if app and version is None:
        version = _app_version
    daemon = app or (prompt is not None and bool(prompt.workspaces))
    # Nothing goes right after the notice was recorded (NOT_BEFORE), a forget
    # still waiting included; and a forget request just sent (here or by
    # another process) is never followed at once by the new id's ping or
    # steps: they wait it out (QUIET_UNTIL). Each claim checks again.
    _wait_out_quiet(app)
    send_forgets(app=daemon)
    if not count_activity:
        return
    _wait_out_quiet(app)
    try:
        note_environment_opt_out()
        path = _state_path()
        # Before anything is weighed: a cleared air gap's repo is retired
        # (read holding no lock).
        _retire_cleared_roots(daemon)
        if not _may_send(daemon) or (prompt is not None and not _prompt_repos_allow(prompt.workspaces)):
            return
        day = prompt.day if prompt is not None else _today()
        if _due(config._read_json(path), day, "app" if app else "cli"):
            _dispatch_activity(path, app=app, version=version, prompt=prompt)
    except Exception:
        pass
    try:
        _resolve_signin()
        if app:
            send_funnel()
        usage_events.flush(app=daemon)
    except Exception:  # noqa: BLE001 - best effort, like the ping
        pass


DEFERRED = "deferred"
CHANGED = "changed"     # the sign-in's staff answer is still to be looked for
DEFERRALS = 3  # how many times one trigger's ping may be held back and claimed again


def _dispatch_activity(path: Path, *, app: bool, version: str | None = None,
                       prompt: _PromptActivity | None = None) -> None:
    # A trigger leaves another process or thread's in-flight send alone.
    with _locked(path.with_name("active-ping-send.json")):
        for _ in range(DEFERRALS):
            _resolve_signin()
            outcome = _send_claimed(path, app=app, version=version, prompt=prompt)
            if outcome == DEFERRED:
                _wait_for_forget_dispatch()
                _wait_out_quiet(app)
            elif outcome != CHANGED:
                break


def _resolve_signin() -> None:
    """Before a send that would wait on the staff answer (_staff_pending): a
    sign-out, or a sign-in whose answer is kept, made since the trigger
    looked, is read from disk (learn_staff), with no call."""
    if _staff_pending(config._read_json(_state_path())):
        learn_staff()


def _give_back(state: dict, key: str, prior: object) -> None:
    """Undo a day's claim in ``state``: ``prior`` is what was there before it."""
    if isinstance(prior, str):
        state[key] = prior
    else:
        state.pop(key, None)


def _send_claimed(path: Path, *, app: bool, version: str | None = None,
                  prompt: _PromptActivity | None = None) -> str | None:
    """Claim the day's ping and send it. DEFERRED when a forget request went
    a moment ago or is going (_quiet_locked), at the claim or at the last
    check before the write: the day is given back, for the caller to claim
    again once that is past. It is given back too when the send fails before
    the request could be written (the lookup, the connection, TLS, a lock),
    for a later run. CHANGED, with nothing claimed, while the staff answer
    for the sign-in is still to be looked for (_staff_pending). "sent" when
    the request was written."""
    # What is guaranteed: the send itself makes no call with the account's
    # tokens and never reads the credentials; the staff answer is the one a
    # command or the app's session kept (learn_staff, and debuglog.remember_staff
    # on /me; _resolve_signin reads a sign-in change made since, between
    # claims). It goes out a random while after its trigger (APP_DELAY,
    # CLI_DELAY), so not right beside the account calls the app's launch or the
    # command made; another process's account call can still land near it by chance.
    from brindle.pro import auth

    # The decision, and later the last check before the write, are each made
    # under the lock every sign-in change holds while it replaces the
    # credentials and the marker (login, org switch, logout): the kept answer
    # is weighed against a sign-in wholly in place. No network wait holds it
    # or the state's lock, so a slow backend never holds up a sign-in change,
    # a token refresh or a count. Taken before the state's lock, as a sign-in
    # change does.
    surface = "app" if app else "cli"
    last_sent = LAST_SENT[surface]
    daemon = app or (prompt is not None and bool(prompt.workspaces))

    def prompt_repo_allows() -> bool:
        return prompt is None or _prompt_repos_allow(prompt.workspaces)

    def allowed() -> bool:
        return _may_send_locked(daemon) and prompt_repo_allows() and (prompt is None or _prompt_still_marked(prompt))

    # No repo config is read under these locks: what the checks under them
    # use is read now (_snapshot_repos), and again once connected.
    _snapshot_repos(daemon, extra=prompt_repo_allows)
    with auth.refresh_lock(), _locked(path):
        # Read again now that this trigger holds the send: the first read may be
        # from before another trigger sent, or before the person opted out.
        if not allowed():
            return None
        state = config._read_json(path)
        claimed_day = _today()
        # A prompt pending at midnight can trigger today's send if its own day
        # still had no send. The backend dates activity when it receives it.
        activity_day = prompt.day if prompt is not None else claimed_day
        if activity_day > claimed_day or not _due(state, activity_day, surface):
            return None
        if _staff_pending(state):
            return CHANGED
        if _quiet_locked(state, app):
            return DEFERRED
        _prepare(state, claimed_day)
        install = _ensure_install(state, claimed_day)
        # Reserve the date before sending. A transport failure can occur
        # after receipt, so once the request may have been written another
        # trigger must leave this day claimed.
        prior = state.get(last_sent)
        state[last_sent] = claimed_day
        state.pop(UNKNOWN_AT, None)
        # The backend this id goes to, kept for a forget, in the same write.
        base = _base()
        _note_sent_to(state, install, base)
        config._replace_json(path, state)
    if not allowed():
        return None
    client = None
    written = False     # the request may have reached the server
    reserved, first = claimed_day, False    # what to give back if it never does

    def writing() -> None:
        nonlocal written
        written = True

    try:
        client, target = _connect(base=base)
        until = _deadlines.get(id(client))
        _snapshot_repos(daemon, fresh=True, extra=prompt_repo_allows)
        # From the last check to the answer, the dispatch lock: a disable
        # made meanwhile waits for this request (at most its deadline), and
        # one made before the check sends nothing. Its lock waits end at the
        # request's deadline too (TimeoutError: not sent, the day given back).
        with _locked(_dispatch_path(), blocking=True, until=until):
            with auth.refresh_lock(max(0.0, until - time.monotonic()) if until is not None else auth.LOCK_TIMEOUT):
                with _locked(path, blocking=True, until=until):
                    # Weighed again now, while no sign-in change and no forget
                    # can land: an opt-out made while it connected sends
                    # nothing, nor does an id replaced meanwhile (a forget
                    # asked for it: it must not come back), nor a ping a forget
                    # dispatch would go right beside (one going now, or one that
                    # went a moment ago: the day is given back, and the caller
                    # claims it again later). The staff answer and signed_in
                    # are the ones kept for the sign-in in place now: one
                    # replaced since the claim gives the day back until its
                    # answer was looked for (_staff_pending).
                    if not allowed():
                        return None
                    state = config._read_json(path)
                    if state.get("install") != install or state.get(last_sent) != claimed_day:
                        return None
                    quiet, pending = _quiet_locked(state, app), _staff_pending(state)
                    if quiet or pending:
                        _give_back(state, last_sent, prior)
                        config._replace_json(path, state)
                        return DEFERRED if quiet else CHANGED
                    # Connecting can cross midnight. Advance the reservation
                    # before writing so today's activity cannot send twice.
                    write_day = max(claimed_day, _today())
                    new_first_day = "first_day" not in state
                    state[last_sent] = write_day
                    state.setdefault("first_day", write_day)
                    body = _ping_body(state, install, surface, version, _kept_staff(state) is True, write_day)
                    # A forget request (not forced) waits a while after this ping.
                    state[FORGET_AFTER] = max(_now() + _delay(app), _mark(state, FORGET_AFTER) or 0.0)
                    config._replace_json(path, state)
                    reserved, first = write_day, new_first_day      # only now on disk
                    utc_day = _utc_today()
                    gap = _days_between(_rolling_counted(state).get(base), utc_day)
                    body["since"] = min(SINCE_MAX, gap) if gap is not None and gap >= 0 else SINCE_MAX
                # Written before a sign-in change can land (the staff answer is
                # still that sign-in's), within its deadline, with the state's
                # lock let go: a count or a sign-in read doesn't wait on it.
                _request(client, target, body, writing=writing)
            status, counted = _answer(client, header=ROLLING_COUNTED_HEADER)
    except Exception:
        if not written:
            with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT):
                state = config._read_json(path)
                if state.get("install") == install and state.get(last_sent) == reserved:
                    _give_back(state, last_sent, prior)
                    if first:       # nor was this the install's first send
                        state.pop("first_day", None)
                    config._replace_json(path, state)
        raise
    finally:
        if client is not None:
            _close(client)
    if isinstance(status, int) and 200 <= status < 300:
        # The server knows this id now: its usage batches may go (pinged).
        with _locked(path, blocking=True):
            state = config._read_json(path)
            ping_ok_changed = state.get("install") == install and state.get(PING_OK) != install
            if ping_ok_changed:
                state[PING_OK] = install
            counted_changed = False
            if status == 204 and counted == "1":
                dates = _rolling_counted(state)
                previous = dates.get(base)
                gap = _days_between(previous, utc_day)
                # Keep a newer confirmation unless its date is still in the future.
                counted_changed = (
                    gap is None or gap > 0 or (gap < 0 and (_days_between(previous, _utc_today()) or 0) < 0)
                )
                if counted_changed:
                    state[ROLLING_COUNTED] = {**dates, base: utc_day}
            if ping_ok_changed or counted_changed:
                config._replace_json(path, state)
    return "sent"


def _mark(state: dict, key: str) -> float | None:
    value = state.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _not_before(state: dict, app: bool) -> float | None:
    """The earliest a surface's first request may go: its own random while
    after the notice was recorded (NOT_BEFORE, chosen then for each)."""
    marks = state.get(NOT_BEFORE)
    return _mark(marks, "app" if app else "cli") if isinstance(marks, dict) else None


def _quiet_end(state: dict, app: bool) -> float | None:
    """When a surface's requests may go again: the later of its while after
    the notice (NOT_BEFORE) and a forget's (QUIET_UNTIL); None when neither
    is set."""
    marks = [m for m in (_mark(state, QUIET_UNTIL), _not_before(state, app)) if m is not None]
    return max(marks) if marks else None


def _quiet(state: dict, app: bool) -> bool:
    """Whether a surface's requests must wait: the notice was recorded, or a
    forget request went, a moment ago (_quiet_end not yet past)."""
    end = _quiet_end(state, app)
    return end is not None and _now() < end


def _forget_dispatch_path() -> Path:
    # Its lock (active-ping-forget.lock) is held by a forget dispatch, from its
    # claim through its requests to the write of what's left (send_forgets).
    return _state_path().with_name("active-ping-forget.json")


def _in_flight_path() -> Path:
    # Held shared by every forget dispatch, from its claim to the write of
    # what's left, through its connects and repo reads (_dispatching); taken
    # exclusive only to see whether one is in flight, or to wait for its end.
    return _state_path().with_name("active-ping-forget-going.lock")


@contextmanager
def _dispatching():
    """Mark a forget dispatch in flight for its whole run (_in_flight_path):
    shared, so no dispatch waits on another's to start."""
    path = _in_flight_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd, shared=True)
        yield
    finally:
        os.close(fd)


def _forget_in_flight() -> bool:
    """Whether a forget dispatch is in flight now (this process's or
    another's), between its requests included: its quiet mark can't have
    run out while it lasts."""
    path = _in_flight_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd, blocking=False)
    except OSError:
        return True
    else:
        filelock.release(fd)
        return False
    finally:
        os.close(fd)


def _quiet_locked(state: dict, app: bool) -> bool:
    """_quiet, or a forget dispatch in flight: what holds back the new id's
    ping, funnel steps and usage batch, at their claim and their last check."""
    return _quiet(state, app) or _forget_in_flight()


def _wait_for_forget_dispatch() -> None:
    """Wait, holding nothing else, for the forget dispatches in flight to
    end (_in_flight_path), each from its claim to the write of what's left."""
    path = _in_flight_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd)
    finally:
        os.close(fd)


def _wait_out_quiet(app: bool) -> None:
    """Wait, holding nothing, until requests may go (_quiet_end past),
    however that end moves meanwhile."""
    def ended() -> bool:
        try:
            end = _quiet_end(config._read_json(_state_path()), app)
        except (OSError, ValueError):     # unreadable: each claim checks it again
            return True
        return end is None or _now() >= end

    while True:
        try:
            end = _quiet_end(config._read_json(_state_path()), app)
        except (OSError, ValueError):
            return
        if end is None or _now() >= end:
            return
        _wait_for(ended, end)


def _wake_waiting_sends() -> None:
    """The notice was recorded: wake every waiting send, in any process
    (each _FifoWaiter's FIFO gets a byte, each _EventWaiter's event is set).
    One whose process has ended is removed. Best effort: a wake that can't
    be delivered leaves that send to its own while, after which it reads the
    notice."""
    try:
        entries = list(_waiters_dir().iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):     # a waiter still opening its ends (_FifoWaiter)
            continue
        if _WINDOWS:
            _set_waiters_event(entry)
            continue
        try:
            fd = os.open(entry, os.O_WRONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
        except OSError as failed:
            if failed.errno == errno.ENXIO:     # no reader: its process has ended
                entry.unlink(missing_ok=True)
            continue
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.write(fd, b"!")
        except OSError:     # full: a wake is already waiting there
            pass
        finally:
            os.close(fd)


def _set_waiters_event(entry: Path) -> None:
    """Wake an _EventWaiter by the name its file in _waiters_dir gives. Its
    file goes only when its event is gone (its process has ended); an event
    that is there but can't be set (not this user's) is left alone."""
    from brindle import wake_event

    try:
        if not wake_event.set_event(entry.name):
            entry.unlink(missing_ok=True)
    except OSError:
        pass


def send_later(*, app: bool = False, version: str | None = None, count_activity: bool = True) -> None:
    """Wait, holding nothing, then send if due. Before the surface's first
    send, the schedule is the one kept when the notice was recorded (its
    NOT_BEFORE: a random while of its own from the notice); otherwise, or
    before the notice is seen, a random while from now (APP_DELAY,
    CLI_DELAY). The notice recorded while it waits, in this process or
    another (which wakes it: _wake_waiting_sends), ends that while: the
    surface's NOT_BEFORE, which send_if_due waits out and every claim and
    write checks, is the schedule then, sooner or later, never right after
    the notice."""
    if count_activity:
        _wait_after_lookup(app, app)
    else:
        _wait_to_send(app)
    send_if_due(app=app, version=version, count_activity=count_activity)


def _wait_to_send(app: bool) -> None:
    seen = _acknowledged_at()
    scheduled = _first_send_scheduled(app)
    _wait_for(lambda: _acknowledged_at() != seen, scheduled or _now() + _delay(app))


def _send_prompt_later(prompt: _PromptActivity) -> None:
    try:
        daemon = bool(prompt.workspaces)
        if (not _prompt_due(config._read_json(_state_path()), prompt.day) or not _may_send(daemon)
                or not _prompt_repos_allow(prompt.workspaces) or not _prompt_still_marked(prompt)):
            return
        sync_account()
        learn_staff()
        _wait_after_lookup(False, daemon)
        if _prompt_still_marked(prompt):
            send_if_due(prompt=prompt)
    except Exception:  # noqa: BLE001 - best effort, like other activity sends
        pass


def _first_send_scheduled(app: bool) -> float | None:
    """The surface's first send after the notice, when it is still ahead
    (NOT_BEFORE in the future), else None."""
    try:
        end = _not_before(config._read_json(_state_path()), app)
    except (OSError, ValueError):
        return None
    return end if end is not None and end > _now() else None


def _acknowledged_at() -> object:
    try:
        return config._read_json(_state_path()).get(NOTICE_AT)
    except (OSError, ValueError):
        return None


# -- funnel steps (the desktop app's, sent through its daemon) -------------------------------------

def record_funnel(step: str) -> bool:
    """Record that the app reached ``step``, the first time only, and only
    while the ping is on (a step that happens while it's off is never
    recorded). True when it was recorded now. ``first_session`` is the
    daemon's own (session_started), never the app's word: the app reports
    it after a start, but which start, and so which repo's config, only the
    start itself knows. It waits for the state's lock LOCK_WAIT at most,
    else records nothing."""
    if step not in FUNNEL_STEPS:
        raise ValueError(f"unknown funnel step: {step}")
    return step != "first_session" and _record_step(step, lambda: enabled(app=True))


def note_session_started(repo_root: str | Path) -> None:
    """The daemon started the app's session in ``repo_root``: its
    first_session step is recorded from this start (session_started), on a
    thread of its own, off the start's reply (a slow repo mount never holds
    the session up)."""
    _detach(session_started, str(repo_root))


def _detach(target, *args) -> None:
    try:
        threading.Thread(target=target, args=args, daemon=True, name="brindle-active-ping-step").start()
    except RuntimeError:    # shutting down: the step is lost
        pass


def session_started(repo_root: str | Path) -> None:
    """The daemon started the app's session in ``repo_root`` (POST /sessions,
    /demo): its first_session step, recorded from that start (the repo its
    result names), so only when that repo's config allows the ping (one
    with ``active_ping: false`` records none). Then sent by the funnel's
    sender, a random while later. Never raises: a start never fails on it,
    and once the step is recorded a start reads nothing more for it."""
    try:
        funnel = config._read_json(_state_path()).get(FUNNEL)
        if isinstance(funnel, dict) and "first_session" in funnel:
            return
        if _record_step("first_session", lambda: enabled(app=True) and _repo_verdict(
                "allows", repo_root, _path_allows_ping, closed=False)):
            schedule_funnel()
    except Exception:  # noqa: BLE001 - a step lost is all
        pass


def _record_step(step: str, allowed) -> bool:
    if in_ci():
        return False    # a CI job records no step, to be sent later or anywhere
    note_environment_opt_out()
    _new_pass()
    if not allowed():   # the repo verdicts are read here, before the lock
        return False
    path = _state_path()
    try:
        with _locked(path, blocking=True, until=time.monotonic() + LOCK_WAIT):
            if not allowed():
                return False
            state = config._read_json(path)
            today = _today()
            _prepare(state, today)
            funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
            if step in funnel:
                return False
            mark = {"day": today, "sent": False}
            if _notice_current(state):
                mark[FUNNEL_AFTER] = _now() + _delay(True)
            state[FUNNEL] = {**funnel, step: mark}
            config._replace_json(path, state)
    except TimeoutError:    # another holds the state: this step isn't recorded now
        return False
    return True


def _unsent_steps(state: dict) -> dict:
    funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
    return {s: funnel[s] for s in FUNNEL_STEPS if isinstance(funnel.get(s), dict) and funnel[s].get("sent") is False}


def _acknowledge(state: dict) -> None:
    """Record the current notice as seen in ``state``: each surface's first
    request goes no sooner than its own random while from now (NOT_BEFORE:
    the app's, APP_DELAY, for its ping, steps, batches and forgets; a
    command's, CLI_DELAY, for its own), whichever recorded it and whatever
    was waiting or triggers it; and each unsent funnel step becomes eligible
    a random while (APP_DELAY) from now, its own, never earlier, whenever it
    was recorded. Once ``state`` is written, and never before (a write that
    fails leaves the notice to show again), the caller gives it to the
    person's record too: _note_person_seen."""
    now = _now()
    state["notice_seen"] = POLICY_VERSION
    state[NOTICE_KIND] = _notice_kind(state)
    state[NOTICE_AT] = now
    # Told to the account signed in now (as last read), and to no other.
    account = _current_account(state)
    if account is not None:
        state[ACCOUNT_SYNC] = {"push": {"account": account, "version": POLICY_VERSION}}
    state[NOT_BEFORE] = {surface: max(now + _delay(surface == "app"), _not_before(state, surface == "app") or 0.0)
                         for surface in ("app", "cli")}
    unsent = _unsent_steps(state)
    if unsent:
        state[FUNNEL] = {**state[FUNNEL], **{s: {**mark, FUNNEL_AFTER: now + _delay(True)}
                                              for s, mark in unsent.items()}}


def _step_after(mark: dict) -> float | None:
    after = mark.get(FUNNEL_AFTER)
    return float(after) if isinstance(after, (int, float)) and not isinstance(after, bool) else None


def _next_step_after(floor: float | None = None) -> float | None:
    """When the next unsent funnel step becomes eligible (the earliest after
    ``floor``), once the current notice is seen; None when none waits. A
    step with no time yet (recorded by an earlier release) counts as due
    now: send_funnel gives it one."""
    state = config._read_json(_state_path())
    if not _notice_current(state):
        return None
    times = [_step_after(mark) or 0.0 for mark in _unsent_steps(state).values()]
    times = [t for t in times if floor is None or t > floor]
    return min(times) if times else None


def send_funnel(*, blocking: bool = False) -> int:
    """Send the unsent funnel steps that are eligible now (each its own
    random while after it was recorded and after the notice was seen:
    record_funnel, _acknowledge), once the ping is on and the current notice
    seen, with the staff answer kept for this sign-in. Never a request right
    away: a step doesn't go beside the sign-in calls that marked it. Each is
    marked sent in the locked write before its POST (at most once, even if
    the response is lost). No network wait holds the state's lock: each
    request is weighed again, and written, under it once connected (post's
    ``allowed``), so a disable made meanwhile sends nothing more, and its
    answer is waited for after the lock is let go. ``blocking``: wait for
    the state's lock (the funnel's own sender, _send_funnel_steps). The
    number of steps sent."""
    _retire_cleared_roots(True)     # read before the state's lock is taken
    _snapshot_repos(True)
    path = _state_path()
    try:
        with _locked(path, blocking=blocking):
            if not _may_send_locked(True):
                return 0
            state = config._read_json(path)
            if not _notice_current(state) or _quiet_locked(state, True) or _staff_pending(state):
                return 0
            today = _today()
            _prepare(state, today)
            funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
            unsent = _unsent_steps(state)
            # One with no time yet (an earlier release's) gets its own now.
            untimed = {s: {**mark, FUNNEL_AFTER: _now() + _delay(True)}
                       for s, mark in unsent.items() if _step_after(mark) is None}
            if untimed:
                funnel = {**funnel, **untimed}
                state[FUNNEL] = funnel
                config._replace_json(path, state)
            now = _now()
            steps = [s for s, mark in unsent.items() if s not in untimed and _step_after(mark) <= now]
            if not steps:
                return 0
            staff = _kept_staff(state) is True     # unknown: sent without it
            install = _ensure_install(state, today)
            base = _base()
            _note_sent_to(state, install, base)
            state[FUNNEL] = {**funnel, **{s: {**funnel[s], "sent": True} for s in steps}}
            config._replace_json(path, state)
    except OSError:     # another sender holds the state: it reads everything afresh
        return 0

    def allowed() -> bool:
        now = config._read_json(path)
        return (_may_send_locked(True) and now.get("install") == install
                and _notice_current(now) and not _quiet_locked(now, True))

    sent = 0
    for step in steps:
        try:
            post("/funnel", {"install": install, "step": step, **({"staff": True} if staff else {})}, base=base,
                 allowed=allowed, app=True)
        except _Held:   # turned off, or the id replaced, since the claim: the rest stay home
            break
        sent += 1
    return sent


# -- forgetting this install (brindle privacy off / forget) ----------------------------------------

def _airgapped(app: bool = False) -> bool:
    """Air-gap mode anywhere that applies here: the environment, the login
    shell's (as the daemon read it, login_shell_env), an armed process,
    ~/.brindle/config.json, and this folder's repo, or for the app's daemon
    (``app``) any repo it knows (_known_repos_airgapped). A config that
    can't be read, or a repo that doesn't answer, counts as air-gapped. A
    login shell the daemon couldn't read doesn't: a forget is the opt-out the
    person asked for, held only by an air gap known to hold."""
    from brindle import login_shell_env

    try:
        if airgap.enabled() or config.user_settings().get("airgap"):
            return True
        shell = login_shell_env.read_value(airgap.ENV, wait=_shell_wait())
        if shell is not None and shell.strip().lower() in _YES:
            return True
        if app:
            return _forget_vetoed() or _known_repos_airgapped()
        return _cwd_airgapped()
    except Exception:  # noqa: BLE001 - can't tell: don't send
        return True


def _airgapped_locked(app: bool = False) -> bool:
    """:func:`_airgapped` for a send that holds the state's lock (the roots
    kept for an air gap were retired before it was taken: _retire_cleared_roots)."""
    return _airgapped(app)


def _forget_due(state: dict, today: str) -> bool:
    pending = state.get(FORGET_PENDING)
    return bool(pending) and state.get(FORGET_TRIED) != today


def _pending_forgets(state: dict) -> list[dict]:
    """The forget requests waiting, each {"install": <old id>, "base": <the
    backend it was sent to>}; one an earlier release kept as a bare id has
    no base (None: it goes to the backend in use when it is sent)."""
    found = []
    for entry in state.get(FORGET_PENDING) or []:
        if isinstance(entry, str):
            entry = {"install": entry, "base": None}
        if (isinstance(entry, dict) and isinstance(entry.get("install"), str)
                and (entry.get("base") is None or isinstance(entry.get("base"), str)) and entry not in found):
            found.append({"install": entry["install"], "base": entry.get("base")})
    return found


def _forget_targets(state: dict, old: str) -> list[dict]:
    """The forget requests ``old`` needs: one per backend it was sent to.
    An id from before SENT_TO was kept that claimed a ping (``last_sent``,
    ``last_sent_app``) goes to the backend in use now."""
    bases = _sent_to(state, old)
    if bases is None and SENT_TO not in state and (state.get(LAST_SENT["cli"]) or state.get(LAST_SENT["app"])):
        try:
            bases = [_base()]
        except Exception:  # noqa: BLE001 - no backend now: the one in use when it is sent
            bases = [None]
    return [{"install": old, "base": base} for base in bases or []]


def forget(*, turn_off: bool = False, app: bool = False, send: bool = True,
           unless_consent_granted: bool = False) -> str:
    """:func:`_forget`; "busy" when the switch-off didn't get its locks in
    time (_disabling): the ping's switch is written off all the same, and
    its purge and forget request are queued for the next holder of the
    state's lock (_record_opt_out), sent from there as any waiting forget.
    A legacy decline must check consent under the lock before recording any opt-out."""
    try:
        return _forget(turn_off=turn_off, app=app, send=send, unless_consent_granted=unless_consent_granted)
    except _Busy:
        if not unless_consent_granted:
            _record_opt_out(enabled=False, usage_stats=None, forget=True)
        return "busy"


def _forget(*, turn_off: bool, app: bool, send: bool, unless_consent_granted: bool) -> str:
    """Ask the server to forget this install, then give it a new id, which
    never creates an install record (FORGET_ROTATED). ``turn_off`` first
    turns the ping off (purging as any disable does). The request goes to
    each backend the old id was sent to, whatever the ping switch and the
    environment opt-outs say (it is the opt-out), never in air-gap mode
    (``app``: the daemon's, see _airgapped), and from CI only from a privacy
    command (not ``app``). The old id waits in ``forget_pending`` until each
    of its requests gets a 204. A ping claimed for the old id that hasn't
    written its request yet sends nothing (_send_claimed). ``send`` False:
    for a command that goes on (_keep_answer), the requests are only queued,
    for its background helper to send, and a switch-off waits LOCK_WAIT for
    its locks. Returns "forgotten", "pending" (it couldn't be sent now, or
    wasn't to be) or "nothing" (the id was never sent, and no older one waits)."""
    from brindle import usage_events

    if turn_off and not unless_consent_granted:
        mark_opt_outs(enabled=False, usage_stats=None)
    today = _today()
    if turn_off:
        usage_events.snapshot_roots()   # read before the lock: the purge keeps their air gaps
    with _disabling(turn_off, wait=None if send else LOCK_WAIT):
        # The switch-off (its purge, and the air gap it keeps for the forget)
        # and the forget request it queues: one transaction.
        if turn_off:
            if unless_consent_granted:
                if _granted(config._read_json(_state_path())):
                    return "nothing"
                mark_opt_outs(enabled=False, usage_stats=None)
            _update_locked(enabled=False)
        else:
            _discard_supervisor_prompts()
        targets, pending = _queue_forget_locked(today)
    if not targets and not pending:
        return "nothing"
    if not send:
        return "pending"
    # Older ids still waiting go too (an id this one replaced, a daemon's
    # forget held in CI), even when this one was never sent.
    return "forgotten" if send_forgets(force=True, app=app) else "pending"


def _queue_forget_locked(today: str) -> tuple[list[dict], list[dict]]:
    """The forget request for the current id, queued with the state's lock
    held (_forget, _drain_disables): a new id, and the old one waiting in
    FORGET_PENDING for each backend it went to. Returns (that id's targets,
    every forget now waiting)."""
    path = _state_path()
    state = config._read_json(path)
    state.pop(CONSENT_NOTICE, None)
    old = state.get("install")
    targets = _forget_targets(state, old) if old else []
    if old:
        _prepare(state, today)
        state.update(install=secrets.token_hex(16), install_created=today)
        state[FORGET_ROTATED] = state["install"]
        state[SENT_TO] = {"install": state["install"], "bases": []}
    pending = _pending_forgets(state)
    if targets:
        state[FORGET_PENDING] = [*pending, *(t for t in targets if t not in pending)]
        state.pop(FORGET_TRIED, None)
    elif not pending:
        # No forget waits: an air gap a switch-off kept for one goes.
        state.pop(FORGET_VETO, None)
    config._replace_json(path, state)
    return targets, _pending_forgets(state)


def send_forgets(*, force: bool = False, app: bool = False) -> bool:
    """Send each forget request still waiting, to the backend its id was
    sent to (at most once a day unless ``force``), never in air-gap mode
    (``app``: the daemon's), and from CI only when a privacy command asks
    (``force`` and not ``app``). Only a 204 is done: any other answer (a 400
    included) or none leaves it waiting for the next day. True when none is
    left waiting.

    The dispatch's claim (the ids it sends, the day tried, the air-gap
    check, made under the forget, dispatch and state locks with what was
    read before them) comes before any connection: a background dispatch
    tries once a day, however its connections fare. Then each id is sent
    once (_send_forget): it connects, and every repo verdict is read
    afresh, holding no lock (a slow repo never holds up another dispatch,
    or a send waiting for one); then, holding the forget lock from its last
    check to the write of its answer, it is weighed and written. A forced
    one (a privacy command, which reports the outcome) goes beside one in
    flight, each id waiting for that one's request for it and sent only if
    it is still waiting then; a background one leaves it be."""
    try:
        # A switch-off's forget queued while the lock was held (_record_opt_out)
        # is made a waiting one first, whatever the switches say now.
        _materialize_queued_disables()
        path = _state_path()
        state = config._read_json(path)
        if not state.get(FORGET_PENDING) or (not force and state.get(FORGET_TRIED) == _today()):
            return not state.get(FORGET_PENDING)
        if in_ci() and (app or not force):
            return False
        _retire_cleared_roots(app)      # read before any lock is taken
        if not force and _forget_in_flight():
            return False
        _snapshot_repos(app, fresh=True)    # what the claim's air-gap check uses
        quiet = _delay(app)
        # In flight from the claim to the write of what's left, its connects
        # and reads included: the new id's sends wait for its end.
        with _dispatching():
            with _locked(_forget_dispatch_path(), blocking=force):
                # Claimed under the dispatch lock: a ping between its last check
                # and its answer finishes first, and is seen (FORGET_AFTER).
                with _locked(_dispatch_path(), blocking=True), _locked(path, blocking=True):
                    state = config._read_json(path)
                    pending = _pending_forgets(state)
                    if not pending:
                        return True
                    if _forget_refused(state, force, app) or _airgapped_locked(app):
                        return False
                    state[FORGET_TRIED] = _today()
                    # The new id's sends wait a random while after these
                    # requests (QUIET_UNTIL): from now, from each request's
                    # end, and again from the dispatch's.
                    state[QUIET_UNTIL] = max(_now() + quiet, _mark(state, QUIET_UNTIL) or 0.0)
                    config._replace_json(path, state)
            for entry in pending:
                # Weighed again at each request's write: an air gap that took
                # effect since (while connecting, between two ids), or the new
                # id's ping gone meanwhile, leaves this id and the rest waiting.
                try:
                    _send_forget(entry, app, quiet, force=force)
                except _Held:
                    break
            with _locked(path, blocking=True):
                state = config._read_json(path)
                state[QUIET_UNTIL] = max(_now() + quiet, _mark(state, QUIET_UNTIL) or 0.0)
                left = _pending_forgets(state)
                if left:
                    state[FORGET_PENDING] = left
                else:
                    state.pop(FORGET_PENDING, None)
                    state.pop(FORGET_TRIED, None)
                    state.pop(FORGET_VETO, None)
                config._replace_json(path, state)
            return not left
    except OSError:     # a background dispatch found another in flight
        return False
    except Exception:  # noqa: BLE001 - kept for a later run
        return False


def _forget_refused(state: dict, force: bool, app: bool) -> bool:
    """Whether a background forget dispatch must wait (a forced one, a
    privacy command's, goes at once): tried today already, or too soon
    (_forget_too_soon)."""
    return not force and (state.get(FORGET_TRIED) == _today() or _forget_too_soon(state, app))


def _forget_too_soon(state: dict, app: bool) -> bool:
    """Within the notice's while, or a while after the new id's ping."""
    return any(m is not None and _now() < m for m in (_not_before(state, app), _mark(state, FORGET_AFTER)))


def _send_forget(entry: dict, app: bool, quiet: float, *, force: bool) -> int | None:
    """One claimed id's forget request (send_forgets): connected to, and
    every repo verdict read afresh, holding no lock; then, holding the
    forget lock and, from its last check to its answer, the dispatch lock,
    weighed under the state's lock: an id no longer waiting (another
    dispatch sent it meanwhile) isn't sent again (None); an air gap, or for
    a background one the new id's ping gone since the claim (FORGET_AFTER:
    while this connected and read), holds it and the ids after it (_Held).
    The new id's sends are held ``quiet`` from its write and from its end,
    each marked before the forget lock is let go, and a 204 takes it off
    the waiting list then too. A background one that finds another dispatch
    holding the forget lock leaves it be (None). The answer's status, or
    None when it couldn't be sent or answered."""
    path = _state_path()
    try:
        client, target = _connect("/forget", entry["base"])
    except Exception:  # noqa: BLE001 - offline, no backend, no usable proxy: not sent
        return None
    until = _deadlines.get(id(client))
    try:
        _snapshot_repos(app, fresh=True)
        with _locked(_forget_dispatch_path(), blocking=force, until=until if force else None):
            with _locked(_dispatch_path(), blocking=True, until=until):
                with _locked(path, blocking=True, until=until):
                    state = config._read_json(path)
                    if entry not in _pending_forgets(state):
                        return None
                    if _airgapped_locked(app) or (not force and _forget_too_soon(state, app)):
                        raise _Held
                    state[QUIET_UNTIL] = max(_now() + quiet, _mark(state, QUIET_UNTIL) or 0.0)
                    config._replace_json(path, state)
                _request(client, target, {"install": entry["install"]})
                status, _ = _answer(client)
            with _locked(path, blocking=True):
                state = config._read_json(path)
                state[QUIET_UNTIL] = max(_now() + quiet, _mark(state, QUIET_UNTIL) or 0.0)
                if status == 204:
                    state[FORGET_PENDING] = [e for e in _pending_forgets(state) if e != entry]
                config._replace_json(path, state)
            return status
    except _Held:
        raise
    except Exception:  # noqa: BLE001 - lost on the way: not known to have arrived
        return None
    finally:
        _close(client)


@contextmanager
def _reserved_pending(*, count_activity: bool):
    """Reserve a pending helper and give it the open, locked fd to inherit."""
    # A privacy-only helper must leave a work command free to claim activity.
    lock_name = "active-ping-pending.lock" if count_activity else "active-ping-privacy-pending.lock"
    path = _state_path().with_name(lock_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            filelock.acquire(fd, blocking=False)
        except OSError:
            fd_owned = None
        else:
            fd_owned = fd
        yield fd_owned
    finally:
        os.close(fd)


def send_pending(owned: int | None = None, *, count_activity: bool = True) -> None:
    """Run a detached helper with the command's reservation, or reserve one here.

    Sync the notice with the account and refresh the staff answer for activity
    sends before waiting to send.
    """
    with ExitStack() as stack:
        if owned is None:
            owned = stack.enter_context(_reserved_pending(count_activity=count_activity))
            if owned is None:
                return
        else:
            stack.callback(os.close, owned)
        sync_account()
        if count_activity:
            learn_staff()
        send_later(count_activity=count_activity)


# One send per surface can be waiting or in flight in this process.
_scheduled: threading.Thread | None = None
_prompt_scheduled: threading.Thread | None = None
_scheduling = threading.Lock()
# The app's version, as its last send request gave it (app_trigger): a send a
# funnel step asks for (routes_active_ping) carries it too.
_app_version: str | None = None


def send_in_background(*, app: bool = False, version: str | None = None,
                       prompt: _PromptActivity | None = None) -> None:
    """Send a while from now, on a thread. A trigger that finds this process's
    send still waiting or sending leaves it be: it reads everything afresh
    when it goes."""
    global _scheduled, _prompt_scheduled
    with _scheduling:
        pending = _scheduled if prompt is None else _prompt_scheduled
        if pending is not None and pending.is_alive():
            return
        if prompt is None:
            thread = threading.Thread(target=send_later, kwargs={"app": app, "version": version}, daemon=True,
                                      name="brindle-active-ping")
        else:
            thread = threading.Thread(target=_send_prompt_later, args=(prompt,), daemon=True,
                                      name="brindle-active-ping-cli")
        try:
            thread.start()
        except RuntimeError:
            return
        if prompt is None:
            _scheduled = thread
        else:
            _prompt_scheduled = thread


# The funnel's sender in this process (schedule_funnel), while it has steps to wait for.
_funnel_scheduled: threading.Thread | None = None


def schedule_funnel() -> None:
    """See that this process's funnel sender is waiting for the unsent steps:
    started if none is; one already running reads the state afresh before
    each wait, so a step recorded meanwhile is never left behind."""
    global _funnel_scheduled
    with _scheduling:
        if _funnel_scheduled is not None and _funnel_scheduled.is_alive():
            return
        thread = threading.Thread(target=_send_funnel_steps, daemon=True, name="brindle-active-ping-funnel")
        try:
            thread.start()
        except RuntimeError:
            return
        _funnel_scheduled = thread


def _send_funnel_steps() -> None:
    """The funnel's sender: wait for the next step's own time (_next_step_after)
    and send what is eligible then, until none waits. It decides to stop
    under the same lock a new step's schedule_funnel takes, after that step's
    write: such a step is either seen here or starts a new sender. Steps due
    that couldn't go (an opt-out, an air gap) wait for the next trigger (the
    app's launch, a step, the notice), not in a loop here."""
    global _funnel_scheduled
    floor = None
    while True:
        with _scheduling:
            try:
                due = _next_step_after(floor)
            except Exception:  # noqa: BLE001 - unreadable: the next trigger reads it again
                due = None
            if due is None:
                if _funnel_scheduled is threading.current_thread():
                    _funnel_scheduled = None
                return
        if due > _now():
            _wait_for(lambda: False, due)
        _wait_out_quiet(True)   # a forget request just sent: the new id's steps wait it out
        if not send_funnel(blocking=True):
            floor = _now()


HANDOVER_WAIT = 30.0     # seconds a Windows helper waits for its command to let the reservation go


def _taken_over(owned: int) -> int | None:
    """The reservation a command's helper was handed (cli._launch_active_ping):
    its inherited descriptor, holding the command's lock. Windows hands over
    the handle instead, and a lock there is its process's own (filelock):
    the helper takes it as the command lets go, or None when another helper
    has it by then (that one sends)."""
    from brindle import pidctl

    if not pidctl.WINDOWS:
        return owned
    import msvcrt

    fd = msvcrt.open_osfhandle(owned, os.O_RDWR)  # type: ignore[attr-defined]
    if filelock.acquire_within(fd, HANDOVER_WAIT):
        return fd
    os.close(fd)
    return None


def _main(args: list[str]) -> None:
    owned = int(args[0]) if args and args[0].isdigit() else None
    if owned is not None and (owned := _taken_over(owned)) is None:
        return
    count_activity = "--privacy-only" not in args
    if count_activity and owned is not None and len(args) == 3 and args[1] == "--prompt-day":
        try:
            if not _daemon_listening():
                _send_prompt_later(_PromptActivity(args[2]))
        finally:
            os.close(owned)
        return
    send_pending(owned, count_activity=count_activity)


if __name__ == "__main__":
    _main(sys.argv[1:])
