"""A best-effort daily install ping, gated by the current privacy notice."""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import secrets
import threading
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from brindle import airgap, config

POLICY_VERSION = "2026-12-02"
POLICY_URL = "https://pawdelta.com/brindle/privacy/"
NOTICE = (f"brindle sends an anonymous daily install count (see {POLICY_URL}). "
          "Turn it off: brindle privacy off")
NETWORK_DEADLINE = 5.0
# Either one set to any of these turns the ping off, in the environment or
# in the login shell the desktop app's daemon reads (login_shell_env).
OPT_OUTS = ("BRINDLE_NO_ACTIVE_PING", "DO_NOT_TRACK")
_YES = frozenset({"1", "true", "yes"})
ENV_OPT_OUT = "environment_opt_out"     # active-ping.json: an opt-out kept from an environment


def _state_path() -> Path:
    return config.brindle_home() / "active-ping.json"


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


def _config_dirs(cwd: Path) -> list[Path]:
    """Every folder whose .brindle config could apply here: each one from
    ``cwd`` up to its checkout's root (all the way up outside git), and a
    linked worktree's main checkout. A nested .brindle never hides the root's."""
    dirs = []
    for folder in (cwd, *cwd.parents):
        dirs.append(folder)
        if (folder / ".git").exists():
            main = config.linked_main(folder)
            if main is not None:
                dirs.append(main)
            break
    return dirs


def _folder_allows_ping(folder: Path) -> bool:
    for filename in (config.CONFIG_FILE, config.LOCAL_CONFIG_FILE):
        settings = config._read_json(folder / config.CONFIG_DIR / filename)
        if settings.get("airgap") or settings.get("active_ping") is False:
            return False
    return True


def _repo_allows_ping() -> bool:
    # Inspect the local files before a CLI command has had a chance to load its
    # repo config and arm air-gap mode. Linked worktrees inherit the main config.
    return all(_folder_allows_ping(folder) for folder in _config_dirs(Path.cwd()))


def _known_repo_roots() -> set[str]:
    """Every repo brindle knows of: its workspaces', the ones attached to a
    session, and any its history names."""
    from brindle.db import DB

    db = DB()
    try:
        return {row[0] for row in db.conn.execute(
            "SELECT repo_root FROM workspaces UNION SELECT repo_root FROM session_repos "
            "UNION SELECT repo_root FROM history") if row[0]}
    finally:
        db.conn.close()


def _known_repos_allow_ping() -> bool:
    """The app has no current repo: an air gap or ``active_ping: false`` in
    any known repo's .brindle config (a linked worktree's main checkout's
    included) turns its sends off. An unreadable list turns them off too."""
    try:
        roots = _known_repo_roots()
    except Exception:  # noqa: BLE001 - can't tell which repos to honour: don't send
        return False
    for root in roots:
        main = config.linked_main(root)
        if not all(_folder_allows_ping(Path(folder)) for folder in (root, *([main] if main else []))):
            return False
    return True


def _environment_says_off() -> bool:
    from brindle import login_shell_env

    for name in OPT_OUTS:
        for value in (os.environ.get(name), login_shell_env.read_value(name)):
            if value is not None and value.strip().lower() in _YES:
                return True
    return False


def note_environment_opt_out() -> None:
    """An opt-out seen in this process's environment (or the login shell's)
    is kept in the state file, for every sender to honour, the desktop
    daemon included, which never sees shell variables. Only ``brindle
    privacy on`` clears it. Call it before taking the state's lock."""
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
    except (OSError, ValueError):
        return False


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


def cli_trigger(show_notice, launch) -> None:
    """Show and record any new notice before dispatching the day's send."""
    try:
        note_environment_opt_out()
        if not enabled():
            return
        path = _state_path()
        state = config._read_json(path)
        if state.get("notice_seen") != POLICY_VERSION:
            with _locked(path):
                state = config._read_json(path)
                if state.get("notice_seen") != POLICY_VERSION and show_notice(NOTICE):
                    state["notice_seen"] = POLICY_VERSION
                    config._replace_json(path, state)
        if _due(state, date.today().isoformat()):
            launch()
    except Exception:
        pass


def _post(install: str, *, staff: bool) -> None:
    from brindle.pro import auth

    body: dict[str, str | bool] = {"install": install}
    if staff:
        body["staff"] = True
    url = auth.check_url(auth.base_url())
    path = url.path.rstrip("/")
    if not path.endswith("/v1"):
        path += "/v1"
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    client = connection(url.hostname, url.port, timeout=NETWORK_DEADLINE)
    try:
        client.request("POST", path + "/active", json.dumps(body),
                       {"Content-Type": "application/json", "User-Agent": "brindle"})
        client.getresponse().close()
    finally:
        client.close()


def _due(state: dict, today: str) -> bool:
    return state.get("notice_seen") == POLICY_VERSION and state.get("last_sent", "") < today


def send_if_due(*, app: bool = False) -> None:
    """``app``: the desktop app's send (see :func:`enabled`)."""
    try:
        note_environment_opt_out()
        if not enabled(app=app):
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
    from brindle import debuglog

    # Read again now that this trigger holds the send: the first read may be
    # from before another trigger sent, or before the person opted out.
    if not enabled(app=app) or not _due(config._read_json(path), date.today().isoformat()):
        return
    # Never a call with the account's tokens here: one just before the ping
    # would let the backend tie them. Only the answer kept from the account's
    # ordinary use; with none for this sign-in the day is skipped.
    staff = debuglog.cached_staff()
    with _locked(path):
        if not enabled(app=app):
            return
        state = config._read_json(path)
        today = date.today().isoformat()
        if not _due(state, today):
            return
        install = state.get("install") or secrets.token_hex(16)
        # Reserve the date before sending. A transport failure can occur
        # after receipt, so another trigger must leave this day claimed.
        state.update(install=install, last_sent=today)
        config._replace_json(path, state)
    if staff is not None and enabled(app=app):
        _post(install, staff=staff)


def send_in_background(*, app: bool = False) -> None:
    try:
        threading.Thread(target=send_if_due, kwargs={"app": app}, daemon=True,
                         name="brindle-active-ping").start()
    except RuntimeError:
        pass


if __name__ == "__main__":
    send_if_due()
