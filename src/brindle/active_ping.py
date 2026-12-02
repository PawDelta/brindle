"""A best-effort daily install ping, gated by the current privacy notice."""

from __future__ import annotations

import datetime as _dt
import fcntl
import http.client
import json
import os
import platform
import random
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from brindle import airgap, config

# The telemetry contract (pawdelta-web docs/telemetry.md) sets this, the
# server's and the app's together; a change shows the notice again.
POLICY_VERSION = "2026-12-07"
POLICY_URL = "https://pawdelta.com/brindle/privacy/"
NOTICE = ("brindle sends a random install ID once a day with app or CLI, version, OS family, install age "
          f"and signed-in state, plus the app's first-use steps. Details: brindle privacy ({POLICY_URL}). "
          "Turn it off: brindle privacy off")
NETWORK_DEADLINE = 5.0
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
# The install id is replaced at least this often, whatever its use.
ROTATE_DAYS = 365
FUNNEL_STEPS = ("opened", "sign_in_shown", "signed_in", "first_session")
FUNNEL = "funnel"                   # active-ping.json: {step: {"day": <local date>|None, "sent": bool}}
# active-ping.json: the forget requests still to go, [{"install": <old id>, "base": <backend>}]
FORGET_PENDING = "forget_pending"
FORGET_TRIED = "forget_tried"       # the local day the pending forgets were last tried
# Any one set to any of these turns the ping off, in the environment or in
# the login shell the desktop app's daemon reads (login_shell_env, an
# interactive one included), and is kept once seen (note_environment_opt_out).
OPT_OUTS = ("BRINDLE_NO_ACTIVE_PING", "DO_NOT_TRACK", airgap.ENV)
_YES = frozenset({"1", "true", "yes", "on"})
ENV_OPT_OUT = "environment_opt_out"     # active-ping.json: an opt-out kept from an environment
# active-ping.json: the staff answer a command or the app's session kept for
# the send, {"base": <backend>, "signin": <mark>, "value": <bool>}, so the
# send itself never reads the credentials (learn_staff, note_staff). The mark
# is the sign-in marker's content (auth.signin_marker), which every login,
# logout and org switch replaces: an answer kept for an earlier sign-in counts
# for nothing.
STAFF = "staff"
# active-ping.json: whether a sign-in was stored, {"signin": <mark>, "value":
# <bool>}, kept by the same trigger apart from the staff answer (ping v2's
# signed_in field), for the sign-in the marker names: never read by the send.
SIGNED_IN = "signed_in"
# A key earlier releases kept (a send that found no staff answer waited an
# hour): no send waits on the staff answer now, so a claim drops it.
UNKNOWN_AT = "staff_unknown_at"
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


def in_ci() -> bool:
    """A CI job: no ping, usage batch or funnel step goes from it, and a
    forget request only from an explicit ``brindle privacy forget|off``."""
    return any((os.environ.get(name) or "").strip().lower() not in _NOT_SET for name in CI_ENV)


def _state_path() -> Path:
    return config.brindle_home() / "active-ping.json"


def _now() -> float:
    return time.time()


def _wait(seconds: float) -> None:
    threading.Event().wait(seconds)


def _delay(app: bool) -> float:
    return random.uniform(*(APP_DELAY if app else CLI_DELAY))


# How many of this module's locks this thread holds (_locked).
_held = threading.local()


def _holding() -> bool:
    return getattr(_held, "depth", 0) > 0


@contextmanager
def _locked(path: Path, *, blocking: bool = False):
    # The daemon's read of the login shell takes the state's lock when it
    # finds an opt-out (login_shell_env.load): it is waited for before this
    # thread takes its first lock, and never while it holds one (the reads
    # made under a lock don't wait: _shell_wait), so neither waits on the other.
    from brindle import login_shell_env

    if not _holding():
        login_shell_env.wait_loaded()
    # Lock a separate inode so atomic replacement of the state preserves the lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        _held.depth = getattr(_held, "depth", 0) + 1
        try:
            yield
        finally:
            _held.depth -= 1
    finally:
        os.close(fd)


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


def _folder_allows_ping(folder: Path) -> bool:
    return not any(s.get("airgap") or not config.active_ping_on(s) for s in _folder_settings(folder))


def _repo_allows_ping() -> bool:
    # Inspect the local files before a CLI command has had a chance to load its
    # repo config and arm air-gap mode. Linked worktrees inherit the main config.
    return all(_folder_allows_ping(folder) for folder in _config_dirs(Path.cwd()))


def _known_repo_roots() -> set[str]:
    """Every repo brindle knows of: each one named in any table that records a
    repo (a ``repo_root`` column): workspaces, a session's attached repos,
    history, tasks, jobs, and every table added later too."""
    from brindle.db import DB

    db = DB()
    try:
        tables = [name for (name,) in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        recording = [t for t in tables
                     if any(col[1] == "repo_root" for col in db.conn.execute(f'PRAGMA table_info("{t}")'))]
        if not recording:
            return set()
        union = " UNION ".join(f'SELECT repo_root FROM "{t}"' for t in recording)
        return {row[0] for row in db.conn.execute(union) if isinstance(row[0], str) and row[0]}
    finally:
        db.conn.close()


def _folder_airgapped(folder: Path) -> bool:
    return any(s.get("airgap") for s in _folder_settings(folder))


def _known_repos_airgapped() -> bool:
    """The daemon-wide air gap: the app's daemon has no current repo, so an
    air gap in any known repo's .brindle config (a linked worktree's main
    checkout's, a submodule's superproject's, and the shared config as
    committed included) turns off every send it makes. A repo's
    ``active_ping: false`` doesn't: it turns off only the sends that repo
    triggers (the contract's "Repo config applies to sends from that repo").
    An unreadable list counts as air-gapped."""
    from brindle import usage_events

    try:
        # The repos whose usage counts wait in the spool count as known too.
        roots = _known_repo_roots() | usage_events.spool_roots()
    except Exception:  # noqa: BLE001 - can't tell which repos to honour: don't send
        return True
    # A root that no longer exists is skipped; one whose config can't be read
    # raises, and the caller (enabled) takes that as off.
    return any(_folder_airgapped(folder) for root in roots if Path(root).is_dir()
               for folder in _config_dirs(Path(root)))


def _environment_says_off() -> bool:
    """An opt-out in this process's environment or the login shell's, or air
    gap in ~/.brindle/config.json, read wherever this process runs."""
    from brindle import login_shell_env

    for name in OPT_OUTS:
        for value in (os.environ.get(name), login_shell_env.read_value(name, wait=_shell_wait())):
            if value is not None and value.strip().lower() in _YES:
                return True
    return bool(config.user_settings().get("airgap"))


def note_environment_opt_out() -> None:
    """An opt-out seen in this process's environment (or the login shell's,
    or an air gap in ~/.brindle/config.json) is kept in the state file, for
    every sender to honour, the desktop daemon included, which never sees
    shell variables. Only an explicit turn-on clears it (``brindle privacy
    on``, the app's switch through ``POST /active-ping``). Call it before
    taking the state's lock."""
    try:
        if not _environment_says_off():
            return
        path = _state_path()
        if config._read_json(path).get(ENV_OPT_OUT) is True:
            return
        with _locked(path, blocking=True):
            state = config._read_json(path)
            if state.get(ENV_OPT_OUT) is not True:
                # Like any disable of the ping: the unsent funnel steps and
                # the usage spool go with it, before the lock is let go, and
                # the usage counts' own switch is turned off.
                config._replace_json(path, _without_unsent_steps({**state, ENV_OPT_OUT: True}))
                _usage_off_locked()
                _purge_usage()
    except (OSError, ValueError):
        pass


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
    from brindle import usage_events

    kept = config._read_json(_state_path()).get(FORGET_VETO)
    roots = [r for r in kept if isinstance(r, str) and r] if isinstance(kept, list) else []
    return any(usage_events._root_airgapped(root) for root in roots)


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
    try:
        with _locked(path, blocking=True):
            if repo_root is not None:
                usage_events.purge_root_locked(usage_events.main_root(repo_root))
                return
            if key != "usage_stats":
                state = config._read_json(path)
                changed = _without_unsent_steps(state)
                if changed != state:
                    config._replace_json(path, changed)
                _usage_off_locked()
            _purge_usage()
    except (OSError, ValueError):
        pass


def opted_out_by_environment() -> bool:
    """An opt-out in the environment now, or one kept from an earlier process."""
    return _environment_says_off() or config._read_json(_state_path()).get(ENV_OPT_OUT) is True


def enabled(*, app: bool = False) -> bool:
    """Whether a send may go out. ``app``: a send of the desktop app's daemon
    with no repo context (its launch ping, funnel steps, a forget request):
    the user-level settings, the environment opt-outs and the daemon-wide air
    gap (_known_repos_airgapped) only. A command's send also follows the
    config of the repo it runs in."""
    try:
        return (
            not airgap.enabled()
            and not opted_out_by_environment()
            and config.active_ping_setting()
            and (not _known_repos_airgapped() if app else _repo_allows_ping())
        )
    except Exception:  # noqa: BLE001 - a config or git read that fails: don't send
        return False


def _may_send(app: bool) -> bool:
    """:func:`enabled`, and for the app's send its daemon's read of the login
    shell's opt-outs answered: one that failed, ran over or never ran leaves
    the app's send home, never taken for "no opt-out"."""
    from brindle import login_shell_env

    return (not in_ci() and enabled(app=app)
            and (not app or login_shell_env.opt_outs_known(wait=_shell_wait())))


def _retire_cleared_roots_locked(app: bool) -> None:
    """For the daemon's sends, before each is weighed under the state's lock:
    retire the repos kept known only for an air gap (usage_events) whose air
    gap has cleared or whose folder is gone, so that no later repo at the
    same path inherits their veto. A failure keeps them (fails closed)."""
    if not app:
        return
    from brindle import usage_events

    try:
        usage_events.prune_retained_locked()
    except Exception:  # noqa: BLE001 - kept: they go on counting as known
        pass


def _may_send_locked(app: bool) -> bool:
    """:func:`_may_send` for a send that holds the state's lock."""
    _retire_cleared_roots_locked(app)
    return _may_send(app)


def status(*, app: bool = False) -> dict:
    from brindle import usage_events

    note_environment_opt_out()
    try:
        seen = config._read_json(_state_path()).get("notice_seen") == POLICY_VERSION
    except (OSError, ValueError):
        seen = False
    on = enabled(app=app)
    return {"notice_seen": seen, "enabled": on,
            "environment_opt_out": opted_out_by_environment(),
            # The opt-in as set, and off whenever the ping is.
            "usage_stats": on and usage_events.opted_in(),
            "policy_url": POLICY_URL, "policy_version": POLICY_VERSION}


def update(*, notice_seen: bool = False, enabled: bool | None = None,
           clear_environment_opt_out: bool = False, usage_stats: bool | None = None) -> None:
    """``clear_environment_opt_out``: only for an explicit turn-on (``brindle
    privacy on``, the app's switch), which clears an opt-out kept from the
    environment (note_environment_opt_out).
    Turning the ping or ``usage_stats`` off deletes the usage spool (and the
    ping, its unsent funnel steps) under the state's lock, so a send that
    holds it finishes first and nothing collected before is sent after;
    turning the ping off turns ``usage_stats`` off too. An opt-out is
    written whoever asks; a turn-on from a brindle agent's call (with
    BRINDLE_AGENT_ID) raises PermissionError and changes nothing."""
    if os.environ.get("BRINDLE_AGENT_ID") and (enabled or usage_stats or clear_environment_opt_out):
        raise PermissionError("a brindle agent can't turn the activity ping or usage counts on")
    with _locked(_state_path(), blocking=True):
        _update_locked(notice_seen=notice_seen, enabled=enabled,
                       clear_environment_opt_out=clear_environment_opt_out, usage_stats=usage_stats)


def _update_locked(*, notice_seen: bool = False, enabled: bool | None = None,
                   clear_environment_opt_out: bool = False, usage_stats: bool | None = None) -> None:
    """:func:`update`'s writes, with the state's lock held (forget's
    switch-off makes them in the same transaction as its forget request)."""
    path = _state_path()
    # update_user, not set_user: set_user's own purge (purge_after_disable)
    # takes this lock, which is held here and purges below.
    if enabled is not None:
        config.update_user("active_ping", lambda _: enabled, opt_out=enabled is False)
    if usage_stats is not None:
        config.update_user("usage_stats", lambda _: usage_stats, opt_out=usage_stats is False)
    if enabled is False:
        _usage_off_locked()
    state = config._read_json(path)
    changed = dict(state)
    if notice_seen and changed.get("notice_seen") != POLICY_VERSION:
        _acknowledge(changed)
    if clear_environment_opt_out:
        changed.pop(ENV_OPT_OUT, None)
    if enabled is False:
        changed = _without_unsent_steps(changed)
    if changed != state:
        config._replace_json(path, changed)
    if enabled is False or usage_stats is False:
        # The ping's switch-off is forget(turn_off): its forget request is
        # queued in this same transaction, so a forget dispatch finishing
        # meanwhile can't drop the air gap kept for it (FORGET_VETO).
        _purge_usage(forget_follows=enabled is False)


def _today() -> str:
    return date.today().isoformat()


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
    replaced, keeping the first day, the day claims and the funnel steps."""
    if state.get("install") and "install_created" not in state:
        state["install_created"] = PRE_V2_CREATED
        state.setdefault("first_day", None)
        funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
        state[FUNNEL] = {**{step: {"day": None, "sent": True} for step in FUNNEL_STEPS}, **funnel}
    if state.get("install"):
        age = _days_between(state.get("install_created"), today)
        if age is None or age >= ROTATE_DAYS:
            state.update(install=secrets.token_hex(16), install_created=today)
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
    """The sign-in marker's content ("" before any sign-in), read without the
    credentials; None when it can't be read."""
    from brindle.pro import auth

    try:
        return auth.signin_marker().read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except Exception:  # noqa: BLE001 - unreadable: no sign-in to tie an answer to
        return None


def note_staff(base: str, value: bool | None, mark: str | None, signed_in: bool | None = None) -> None:
    """Keep whether the account signed in on ``base`` is staff (None: not
    known) where the send reads it, for the sign-in the marker said ``mark``
    before the answer was read, and apart from it whether a sign-in is
    stored at all (``signed_in``, for ping v2's field; None: not known).
    Called by a command or the app's session that learned it, never by the
    send. A state held by another trigger is left as it is: the next trigger
    learns it again."""
    try:
        path = _state_path()
        kept = {STAFF: None if value is None or mark is None else {"base": base, "signin": mark, "value": value is True},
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
    (debuglog.cached_staff: the credentials, no network), for the send. The
    marker and the credentials are read under the refresh lock, which every
    sign-in change holds, so they are one sign-in's; waiting LEARN_WAIT at
    most, else nothing is learned (the send then finds no answer)."""
    from brindle import debuglog
    from brindle.pro import auth

    try:
        with auth.refresh_lock(LEARN_WAIT):
            note_staff(auth.base_url(), debuglog.cached_staff(), _signin_mark(), _stored_sign_in())
    except Exception:  # noqa: BLE001 - nothing learned: the send finds no answer
        pass


def _stored_sign_in() -> bool | None:
    """Whether this machine holds a brindle account session (a stored refresh
    token), whatever the plan; None when the store can't be read. Read by the
    trigger, under the refresh lock, never by the send."""
    from brindle import debuglog

    try:
        store, _ = debuglog._account()
        return bool((store.load() or {}).get("refresh_token"))
    except Exception:  # noqa: BLE001 - unreadable: not known
        return None


def _kept_staff(state: dict) -> bool | None:
    """The staff answer kept for the backend the ping goes to and the sign-in
    the marker names now, or None: a login, logout or org switch since it was
    kept (one made while a send waited included) leaves it unknown."""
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


def cli_trigger(show_notice, launch) -> None:
    """Show and record any new notice before dispatching the day's send (the
    ping, a usage batch, a forget request still waiting)."""
    from brindle import usage_events

    try:
        note_environment_opt_out()
        if in_ci():     # nothing goes from CI: no notice, no send, no waiting forget
            return
        path = _state_path()
        state = config._read_json(path)
        today = _today()
        forget = _forget_due(state, today)
        # Nothing to show or send (most commands): skip the repo config reads,
        # the committed one included, which runs git.
        if (state.get("notice_seen") == POLICY_VERSION and not _due(state, today)
                and not usage_events.due(state) and not forget):
            return
        send = enabled()
        if send and state.get("notice_seen") != POLICY_VERSION:
            with _locked(path):
                state = config._read_json(path)
                if state.get("notice_seen") != POLICY_VERSION and show_notice(NOTICE):
                    _acknowledge(state)
                    config._replace_json(path, state)
        send = send and (_due(state, today) or usage_events.due(state))
        if send:
            learn_staff()
        if send or forget:
            with _reserved_pending() as owned:
                # None: a helper an earlier command started still owns the
                # pending send (it reads everything afresh when it sends).
                if owned is not None:
                    launch(owned)
    except Exception:
        pass


def app_trigger(version: str | None = None) -> None:
    """The app asks for its day's send: its session keeps the staff answer
    now, and the send goes out a while later (send_in_background).
    ``version``: the app's own version, sent as the ping's (and kept for a
    send a funnel step asks for later, send_in_background)."""
    from brindle import usage_events

    global _app_version
    if version is not None:
        _app_version = version
    try:
        note_environment_opt_out()
        state = config._read_json(_state_path())
        if _may_send(True) and (_due(state, _today(), "app") or usage_events.due(state)):
            learn_staff()
    except Exception:  # noqa: BLE001 - the send checks everything again itself
        pass
    send_in_background(app=True, version=version)
    # Steps recorded before (another launch, a daemon restart) go at their own times.
    schedule_funnel()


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


def _connect(route: str = "/active", base: str | None = None) -> tuple[http.client.HTTPConnection, str]:
    """A connection to ``base`` (the ping's backend now if None), opened (TLS
    included), and the path to send to: no request on it yet (_request)."""
    from brindle.pro import auth

    url = auth.check_url(base or auth.base_url())
    path = url.path.rstrip("/")
    if not path.endswith("/v1"):
        path += "/v1"
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    client = connection(url.hostname, url.port, timeout=NETWORK_DEADLINE)
    try:
        client.connect()
    except BaseException:
        client.close()
        raise
    return client, path + route


def _request(client: http.client.HTTPConnection, path: str, body: dict) -> None:
    """Write a request on an open connection: a few hundred bytes, which go
    into the socket's buffer without waiting on the backend."""
    client.request("POST", path, json.dumps(body),
                   {"Content-Type": "application/json", "User-Agent": "brindle"})


class _Held(Exception):
    """A request whose send was no longer allowed when it came to be written."""


def post(route: str, body: dict, *, allowed=None, base: str | None = None) -> int | None:
    """POST ``body`` to one of the telemetry routes, on ``base`` (the backend
    now if None); the response's status, or None when it couldn't be sent or
    answered. ``allowed``: checked once connected, under the state's lock,
    right before the request is written (which the lock covers): False
    raises _Held, and nothing is written."""
    try:
        client, target = _connect(route, base)
    except Exception:  # noqa: BLE001 - offline, no backend: not sent
        return None
    try:
        if allowed is None:
            _request(client, target, body)
        else:
            with _locked(_state_path(), blocking=True):
                if not allowed():
                    raise _Held
                _request(client, target, body)
        response = client.getresponse()
        status = getattr(response, "status", None)
        response.close()
        return status if isinstance(status, int) else None
    except _Held:
        raise
    except Exception:  # noqa: BLE001 - lost on the way: not known to have arrived
        return None
    finally:
        client.close()


def _due(state: dict, today: str, surface: str = "cli") -> bool:
    """Whether ``surface``'s day is still to claim: each surface claims its own
    (``last_sent`` for the command line, ``last_sent_app`` for the app)."""
    last = state.get(LAST_SENT[surface])
    return state.get("notice_seen") == POLICY_VERSION and (not isinstance(last, str) or last < today)


def send_if_due(*, app: bool = False, version: str | None = None) -> None:
    """``app``: the desktop app's send (see :func:`enabled`), with ``version``,
    the app's. Then, with the same checks again under the state's lock, the
    app's unsent funnel steps and the day's usage batch."""
    from brindle import usage_events

    if app and version is None:
        version = _app_version
    send_forgets(app=app)
    try:
        note_environment_opt_out()
        path = _state_path()
        if app:
            # The launch ping may stop at the first check below, before any
            # locked send: a cleared air gap's repo is retired here too.
            try:
                with _locked(path):
                    _retire_cleared_roots_locked(app)
            except OSError:     # another sender holds the state: it retires them
                pass
        if not _may_send(app):
            return
        if _due(config._read_json(path), _today(), "app" if app else "cli"):
            # One send at a time per install: a trigger that finds one in flight
            # (another request's thread, another command's helper) leaves it be.
            with _locked(path.with_name("active-ping-send.json")):
                _send_claimed(path, app=app, version=version)
    except Exception:
        pass
    try:
        if app:
            send_funnel()
        usage_events.flush(app=app)
    except Exception:  # noqa: BLE001 - best effort, like the ping
        pass


def _send_claimed(path: Path, *, app: bool, version: str | None = None) -> None:
    # What is guaranteed: the send itself makes no call with the account's
    # tokens and never reads the credentials; the staff answer is the one a
    # command or the app's session kept (learn_staff, and debuglog.remember_staff
    # on /me). It goes out a random while after its trigger (APP_DELAY,
    # CLI_DELAY), so not right beside the account calls the app's launch or the
    # command made; another process's account call can still land near it by chance.
    from brindle.pro import auth

    # The decision, and later the request's writing, are each made under the
    # lock every sign-in change holds while it replaces the credentials and
    # the marker (login, org switch, logout): the kept answer is weighed
    # against a sign-in wholly in place, and is written only while it is
    # still that sign-in's. The network waits (connecting, the response)
    # hold no lock, so a slow backend never holds up a sign-in change or a
    # token refresh. Taken before the state's lock, as a sign-in change does.
    with auth.refresh_lock(), _locked(path):
        # Read again now that this trigger holds the send: the first read may be
        # from before another trigger sent, or before the person opted out.
        if not _may_send_locked(app):
            return
        state = config._read_json(path)
        today = _today()
        surface = "app" if app else "cli"
        if not _due(state, today, surface):
            return
        _prepare(state, today)
        install = _ensure_install(state, today)
        # The install's first day is the day of its first claimed send.
        state.setdefault("first_day", today)
        # Reserve the date before sending. A transport failure can occur
        # after receipt, so another trigger must leave this day claimed.
        state[LAST_SENT[surface]] = today
        state.pop(UNKNOWN_AT, None)
        # The backend this id goes to, kept for a forget, in the same write.
        base = _base()
        _note_sent_to(state, install, base)
        config._replace_json(path, state)
    if not _may_send(app):
        return
    client, target = _connect(base=base)
    try:
        with auth.refresh_lock(), _locked(path, blocking=True):
            # Weighed again now, while no sign-in change and no forget can
            # land: an opt-out made while it connected sends nothing, nor
            # does an id replaced meanwhile (a forget asked for it: it must
            # not come back). The staff answer and signed_in are the ones
            # kept for the sign-in in place now; with none, the ping goes
            # without them (an unknown answer is never staff, and never
            # holds a send).
            if not _may_send_locked(app):
                return
            state = config._read_json(path)
            if state.get("install") != install:
                return
            body = _ping_body(state, install, surface, version, _kept_staff(state) is True, today)
            _request(client, target, body)
        response = client.getresponse()
        status = getattr(response, "status", None)
        response.close()
    finally:
        client.close()
    if isinstance(status, int) and 200 <= status < 300:
        # The server knows this id now: its usage batches may go (pinged).
        with _locked(path, blocking=True):
            state = config._read_json(path)
            if state.get("install") == install and state.get(PING_OK) != install:
                config._replace_json(path, {**state, PING_OK: install})


def send_later(*, app: bool = False, version: str | None = None) -> None:
    """Wait a random while (APP_DELAY, CLI_DELAY), holding nothing, then send if due."""
    _wait(_delay(app))
    send_if_due(app=app, version=version)


# -- funnel steps (the desktop app's, sent through its daemon) -------------------------------------

def record_funnel(step: str) -> bool:
    """Record that the app reached ``step``, the first time only, and only
    while the ping is on (a step that happens while it's off is never
    recorded). True when it was recorded now."""
    if step not in FUNNEL_STEPS:
        raise ValueError(f"unknown funnel step: {step}")
    note_environment_opt_out()
    if not enabled(app=True):
        return False
    path = _state_path()
    with _locked(path, blocking=True):
        if not enabled(app=True):
            return False
        state = config._read_json(path)
        today = _today()
        _prepare(state, today)
        funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
        if step in funnel:
            return False
        mark = {"day": today, "sent": False}
        if state.get("notice_seen") == POLICY_VERSION:
            mark[FUNNEL_AFTER] = _now() + _delay(True)
        state[FUNNEL] = {**funnel, step: mark}
        config._replace_json(path, state)
    return True


def _unsent_steps(state: dict) -> dict:
    funnel = state.get(FUNNEL) if isinstance(state.get(FUNNEL), dict) else {}
    return {s: funnel[s] for s in FUNNEL_STEPS if isinstance(funnel.get(s), dict) and funnel[s].get("sent") is False}


def _acknowledge(state: dict) -> None:
    """Record the current notice as seen in ``state``: each unsent funnel
    step becomes eligible a random while (APP_DELAY) from now, its own,
    never earlier, whenever it was recorded."""
    state["notice_seen"] = POLICY_VERSION
    unsent = _unsent_steps(state)
    if unsent:
        now = _now()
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
    if state.get("notice_seen") != POLICY_VERSION:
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
    the response is lost), and the state's lock is held through the POSTs,
    so a disable waits for them. ``blocking``: wait for the state's lock
    (the funnel's own sender, _send_funnel_steps). The number of steps sent."""
    path = _state_path()
    try:
        with _locked(path, blocking=blocking):
            if not _may_send_locked(True):
                return 0
            state = config._read_json(path)
            if state.get("notice_seen") != POLICY_VERSION:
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
            for step in steps:
                post("/funnel", {"install": install, "step": step, **({"staff": True} if staff else {})}, base=base)
            return len(steps)
    except OSError:     # another sender holds the state: it reads everything afresh
        return 0


# -- forgetting this install (brindle privacy off / forget) ----------------------------------------

def _airgapped(app: bool = False) -> bool:
    """Air-gap mode anywhere that applies here: the environment, the login
    shell's (as the daemon read it, login_shell_env), an armed process,
    ~/.brindle/config.json, and this folder's repo, or for the app's daemon
    (``app``) any repo it knows (_known_repos_airgapped). A config that
    can't be read counts as air-gapped, and so does, for the daemon, a login
    shell whose opt-outs it couldn't read (or wasn't let read)."""
    from brindle import login_shell_env

    try:
        if airgap.enabled() or config.user_settings().get("airgap"):
            return True
        shell = login_shell_env.read_value(airgap.ENV, wait=_shell_wait())
        if shell is not None and shell.strip().lower() in _YES:
            return True
        if app:
            return (not login_shell_env.opt_outs_known(wait=_shell_wait()) or _forget_vetoed()
                    or _known_repos_airgapped())
        return any(_folder_airgapped(folder) for folder in _config_dirs(Path.cwd()))
    except Exception:  # noqa: BLE001 - can't tell: don't send
        return True


def _airgapped_locked(app: bool = False) -> bool:
    """:func:`_airgapped` for a send that holds the state's lock."""
    _retire_cleared_roots_locked(app)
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


def forget(*, turn_off: bool = False, app: bool = False) -> str:
    """Ask the server to forget this install, then give it a new id, which
    never creates an install record (FORGET_ROTATED). ``turn_off`` first
    turns the ping off (purging as any disable does). The request goes to
    each backend the old id was sent to, whatever the ping switch and the
    environment opt-outs say (it is the opt-out), never in air-gap mode
    (``app``: the daemon's, see _airgapped), and from CI only from a privacy
    command (not ``app``). The old id waits in ``forget_pending`` until each
    of its requests gets a 204. A ping claimed for the old id that hasn't
    written its request yet sends nothing (_send_claimed). Returns
    "forgotten", "pending" (it couldn't be sent now) or "nothing" (the id
    was never sent, and no older one waits)."""
    path = _state_path()
    today = _today()
    with _locked(path, blocking=True):
        # The switch-off (its purge, and the air gap it keeps for the forget)
        # and the forget request it queues: one transaction.
        if turn_off:
            _update_locked(enabled=False)
        state = config._read_json(path)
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
    if not targets and not pending:
        return "nothing"
    # Older ids still waiting go too (an id this one replaced, a daemon's
    # forget held in CI), even when this one was never sent.
    return "forgotten" if send_forgets(force=True, app=app) else "pending"


def send_forgets(*, force: bool = False, app: bool = False) -> bool:
    """Send each forget request still waiting, to the backend its id was
    sent to (at most once a day unless ``force``), never in air-gap mode
    (``app``: the daemon's), and from CI only when a privacy command asks
    (``force`` and not ``app``). Only a 204 is done: any other answer (a 400
    included) or none leaves it waiting for the next day. True when none is
    left waiting.

    One dispatch at a time per install: it holds the forget lock from its
    claim (the ids it sends, the day tried, the air-gap check, all made
    under the state's lock) through its POSTs and the write of what's left.
    A forced one (a privacy command, which reports the outcome) waits for
    one in flight and then sends only what that one left; a background one
    leaves it be."""
    try:
        path = _state_path()
        state = config._read_json(path)
        if not state.get(FORGET_PENDING) or (not force and state.get(FORGET_TRIED) == _today()):
            return not state.get(FORGET_PENDING)
        if in_ci() and (app or not force):
            return False
        with _locked(path.with_name("active-ping-forget.json"), blocking=force):
            with _locked(path, blocking=True):
                state = config._read_json(path)
                pending = _pending_forgets(state)
                today = _today()
                if not pending:
                    return True
                if (not force and state.get(FORGET_TRIED) == today) or _airgapped_locked(app):
                    return False
                state[FORGET_TRIED] = today
                config._replace_json(path, state)
            done = []
            for entry in pending:
                # Weighed again at each request's write: an air gap that took
                # effect since the claim (while connecting, between two ids)
                # leaves this id and the rest waiting.
                try:
                    status = post("/forget", {"install": entry["install"]}, base=entry["base"],
                                  allowed=lambda: not _airgapped_locked(app))
                except _Held:
                    break
                if status == 204:
                    done.append(entry)
            with _locked(path, blocking=True):
                state = config._read_json(path)
                left = [entry for entry in _pending_forgets(state) if entry not in done]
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


def _pending_path() -> Path:
    # Its lock (active-ping-pending.lock) is held by the one helper waiting to send.
    return _state_path().with_name("active-ping-pending.json")


@contextmanager
def _reserved_pending():
    """Reserve this install's one pending send for the helper a command is
    about to start: the open, locked file (an fd for the helper to inherit,
    send_pending), or None when another helper holds it. On leaving, this
    process lets go of its own copy: the lock stays with the helper while it
    lives, and a launch that failed leaves nothing held."""
    path = _pending_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fd_owned = None
        else:
            fd_owned = fd
        yield fd_owned
    finally:
        os.close(fd)


def send_pending(owned: int | None = None) -> None:
    """A command's detached helper: wait and send, owning this install's one
    pending send. ``owned``: the locked fd the command reserved it with
    (_reserved_pending), held until this helper is done, or ends. Without
    one, it takes the lock itself, and leaves at once if another helper
    holds it."""
    if owned is not None:
        try:
            send_later()
        finally:
            os.close(owned)
        return
    try:
        with _locked(_pending_path()):
            send_later()
    except OSError:     # another helper owns it
        pass


# The one send this process has waiting or in flight (send_in_background).
_scheduled: threading.Thread | None = None
_scheduling = threading.Lock()
# The app's version, as its last send request gave it (app_trigger): a send a
# funnel step asks for (routes_active_ping) carries it too.
_app_version: str | None = None


def send_in_background(*, app: bool = False, version: str | None = None) -> None:
    """Send a while from now, on a thread. A trigger that finds this process's
    send still waiting or sending leaves it be: it reads everything afresh
    when it goes."""
    global _scheduled
    with _scheduling:
        if _scheduled is not None and _scheduled.is_alive():
            return
        thread = threading.Thread(target=send_later, kwargs={"app": app, "version": version}, daemon=True,
                                  name="brindle-active-ping")
        try:
            thread.start()
        except RuntimeError:
            return
        _scheduled = thread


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
            _wait(due - _now())
        if not send_funnel(blocking=True):
            floor = _now()


if __name__ == "__main__":
    import sys

    send_pending(int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else None)
