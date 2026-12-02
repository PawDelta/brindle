"""A best-effort daily install ping, gated by the current privacy notice."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import random
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from brindle import airgap, config

POLICY_VERSION = "2026-12-02"
POLICY_URL = "https://pawdelta.com/brindle/privacy/"
NOTICE = (f"brindle sends a daily install count (see {POLICY_URL}). "
          "Turn it off: brindle privacy off")
NETWORK_DEADLINE = 5.0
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
# active-ping.json: when a send last found no staff answer for its backend.
# The day is left unclaimed, and no send is tried again for UNKNOWN_WAIT.
UNKNOWN_AT = "staff_unknown_at"
UNKNOWN_WAIT = 3600.0
# Seconds a trigger waits for the refresh lock to learn the staff answer
# (learn_staff): a command isn't held up behind another process's refresh.
LEARN_WAIT = 2.0
# How long a send waits after its trigger, in seconds, chosen at random each
# time: the app's (its daemon's) after the app's launch, a command's (its
# detached helper's) after the command.
APP_DELAY = (5 * 60.0, 30 * 60.0)
CLI_DELAY = (60.0, 10 * 60.0)


def _state_path() -> Path:
    return config.brindle_home() / "active-ping.json"


def _now() -> float:
    return time.time()


def _wait(seconds: float) -> None:
    threading.Event().wait(seconds)


def _delay(app: bool) -> float:
    return random.uniform(*(APP_DELAY if app else CLI_DELAY))


@contextmanager
def _locked(path: Path, *, blocking: bool = False):
    # Lock a separate inode so atomic replacement of the state preserves the lock.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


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


def _known_repos_allow_ping() -> bool:
    """The app has no current repo: an air gap or ``active_ping: false`` in
    any known repo's .brindle config (a linked worktree's main checkout's, a
    submodule's superproject's, and the shared config as committed included)
    turns its sends off. An unreadable list turns them off too."""
    try:
        roots = _known_repo_roots()
    except Exception:  # noqa: BLE001 - can't tell which repos to honour: don't send
        return False
    return all(_folder_allows_ping(folder) for root in roots for folder in _config_dirs(Path(root)))


def _environment_says_off() -> bool:
    """An opt-out in this process's environment or the login shell's, or air
    gap in ~/.brindle/config.json, read wherever this process runs."""
    from brindle import login_shell_env

    for name in OPT_OUTS:
        for value in (os.environ.get(name), login_shell_env.read_value(name)):
            if value is not None and value.strip().lower() in _YES:
                return True
    return bool(config.user_settings().get("airgap"))


def note_environment_opt_out() -> None:
    """An opt-out seen in this process's environment (or the login shell's,
    or an air gap in ~/.brindle/config.json) is kept in the state file, for
    every sender to honour, the desktop daemon included, which never sees
    shell variables. Only ``brindle privacy on`` clears it. Call it before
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
                config._replace_json(path, {**state, ENV_OPT_OUT: True})
    except (OSError, ValueError):
        pass


def opted_out_by_environment() -> bool:
    """An opt-out in the environment now, or one kept from an earlier process."""
    return _environment_says_off() or config._read_json(_state_path()).get(ENV_OPT_OUT) is True


def enabled(*, app: bool = False) -> bool:
    """Whether a send may go out. ``app``: for the desktop app's daemon, which
    has no current repo, so it honours every known repo's config as well."""
    try:
        return (
            not airgap.enabled()
            and not opted_out_by_environment()
            and config.active_ping_setting()
            and _repo_allows_ping()
            and (not app or _known_repos_allow_ping())
        )
    except Exception:  # noqa: BLE001 - a config or git read that fails: don't send
        return False


def _may_send(app: bool) -> bool:
    """:func:`enabled`, and for the app's send its daemon's read of the login
    shell's opt-outs answered: one that failed, ran over or never ran leaves
    the app's send home, never taken for "no opt-out"."""
    from brindle import login_shell_env

    return enabled(app=app) and (not app or login_shell_env.opt_outs_known())


def status(*, app: bool = False) -> dict:
    note_environment_opt_out()
    try:
        seen = config._read_json(_state_path()).get("notice_seen") == POLICY_VERSION
    except (OSError, ValueError):
        seen = False
    return {"notice_seen": seen, "enabled": enabled(app=app),
            "environment_opt_out": opted_out_by_environment(),
            "policy_url": POLICY_URL, "policy_version": POLICY_VERSION}


def update(*, notice_seen: bool = False, enabled: bool | None = None,
           clear_environment_opt_out: bool = False) -> None:
    """``clear_environment_opt_out``: only for ``brindle privacy on``, which
    clears an opt-out kept from the environment (note_environment_opt_out)."""
    path = _state_path()
    with _locked(path, blocking=True):
        if enabled is not None:
            config.set_user("active_ping", enabled)
        state = config._read_json(path)
        changed = dict(state)
        if notice_seen:
            changed["notice_seen"] = POLICY_VERSION
        if clear_environment_opt_out:
            changed.pop(ENV_OPT_OUT, None)
        if changed != state:
            config._replace_json(path, changed)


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


def note_staff(base: str, value: bool | None, mark: str | None) -> None:
    """Keep whether the account signed in on ``base`` is staff (None: not
    known) where the send reads it, for the sign-in the marker said ``mark``
    before the answer was read. Called by a command or the app's session
    that learned it, never by the send. A state held by another trigger is
    left as it is: the next trigger learns it again."""
    try:
        path = _state_path()
        kept = None if value is None or mark is None else {"base": base, "signin": mark, "value": value is True}
        if config._read_json(path).get(STAFF) == kept:
            return
        with _locked(path):
            state = config._read_json(path)
            changed = {k: v for k, v in state.items() if k != STAFF}
            if kept is not None:
                changed[STAFF] = kept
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
            note_staff(auth.base_url(), debuglog.cached_staff(), _signin_mark())
    except Exception:  # noqa: BLE001 - nothing learned: the send finds no answer
        pass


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


def cli_trigger(show_notice, launch) -> None:
    """Show and record any new notice before dispatching the day's send."""
    try:
        note_environment_opt_out()
        path = _state_path()
        state = config._read_json(path)
        # Nothing to show or send (most commands): skip the repo config reads,
        # the committed one included, which runs git.
        if state.get("notice_seen") == POLICY_VERSION and not _due(state, date.today().isoformat()):
            return
        if not enabled():
            return
        if state.get("notice_seen") != POLICY_VERSION:
            with _locked(path):
                state = config._read_json(path)
                if state.get("notice_seen") != POLICY_VERSION and show_notice(NOTICE):
                    state["notice_seen"] = POLICY_VERSION
                    config._replace_json(path, state)
        if _due(state, date.today().isoformat()):
            learn_staff()
            with _reserved_pending() as owned:
                # None: a helper an earlier command started still owns the
                # pending send (it reads everything afresh when it sends).
                if owned is not None:
                    launch(owned)
    except Exception:
        pass


def app_trigger() -> None:
    """The app asks for its day's send: its session keeps the staff answer
    now, and the send goes out a while later (send_in_background)."""
    try:
        note_environment_opt_out()
        if _may_send(True) and _due(config._read_json(_state_path()), date.today().isoformat()):
            learn_staff()
    except Exception:  # noqa: BLE001 - the send checks everything again itself
        pass
    send_in_background(app=True)


def _connect() -> tuple[http.client.HTTPConnection, str]:
    """A connection to the ping's backend, opened (TLS included), and the
    path to send to: no request on it yet (_request)."""
    from brindle.pro import auth

    url = auth.check_url(auth.base_url())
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
    return client, path + "/active"


def _request(client: http.client.HTTPConnection, path: str, install: str, *, staff: bool) -> None:
    """Write the ping on an open connection: a few hundred bytes, which go
    into the socket's buffer without waiting on the backend."""
    body: dict[str, str | bool] = {"install": install}
    if staff:
        body["staff"] = True
    client.request("POST", path, json.dumps(body),
                   {"Content-Type": "application/json", "User-Agent": "brindle"})


def _waiting_on_unknown_staff(state: dict) -> bool:
    try:
        return 0 <= _now() - float(state.get(UNKNOWN_AT) or 0) < UNKNOWN_WAIT
    except (TypeError, ValueError):
        return False


def _due(state: dict, today: str) -> bool:
    return (state.get("notice_seen") == POLICY_VERSION and state.get("last_sent", "") < today
            and not _waiting_on_unknown_staff(state))


def send_if_due(*, app: bool = False) -> None:
    """``app``: the desktop app's send (see :func:`enabled`)."""
    try:
        note_environment_opt_out()
        if not _may_send(app):
            return
        path = _state_path()
        if not _due(config._read_json(path), date.today().isoformat()):
            return
        # One send at a time per install: a trigger that finds one in flight
        # (another request's thread, another command's helper) leaves it be.
        with _locked(path.with_name("active-ping-send.json")):
            _send_claimed(path, app=app)
    except Exception:
        pass


def _send_claimed(path: Path, *, app: bool) -> None:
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
        if not _may_send(app):
            return
        state = config._read_json(path)
        today = date.today().isoformat()
        if not _due(state, today):
            return
        staff = _kept_staff(state)
        if staff is None:
            # Not known for this sign-in: the day stays unclaimed, and a
            # later trigger sends, an hour on at the earliest.
            config._replace_json(path, {**state, UNKNOWN_AT: _now()})
            return
        install = state.get("install") or secrets.token_hex(16)
        # Reserve the date before sending. A transport failure can occur
        # after receipt, so another trigger must leave this day claimed.
        state.update(install=install, last_sent=today)
        state.pop(UNKNOWN_AT, None)
        config._replace_json(path, state)
    if not _may_send(app):
        return
    client, target = _connect()
    try:
        with auth.refresh_lock():
            # A sign-in change (or a new answer) while it connected: the day
            # stays claimed, and nothing goes out for it.
            if not _may_send(app) or _kept_staff(config._read_json(path)) is not staff:
                return
            _request(client, target, install, staff=staff)
        client.getresponse().close()
    finally:
        client.close()


def send_later(*, app: bool = False) -> None:
    """Wait a random while (APP_DELAY, CLI_DELAY), holding nothing, then send if due."""
    _wait(_delay(app))
    send_if_due(app=app)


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


def send_in_background(*, app: bool = False) -> None:
    """Send a while from now, on a thread. A trigger that finds this process's
    send still waiting or sending leaves it be: it reads everything afresh
    when it goes."""
    global _scheduled
    with _scheduling:
        if _scheduled is not None and _scheduled.is_alive():
            return
        thread = threading.Thread(target=send_later, kwargs={"app": app}, daemon=True,
                                  name="brindle-active-ping")
        try:
            thread.start()
        except RuntimeError:
            return
        _scheduled = thread


if __name__ == "__main__":
    import sys

    send_pending(int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else None)
