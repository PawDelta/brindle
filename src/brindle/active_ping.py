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


def _repo_allows_ping() -> bool:
    # Inspect the local files before a CLI command has had a chance to load its
    # repo config and arm air-gap mode. Linked worktrees inherit the main config.
    for folder in _config_dirs(Path.cwd()):
        for filename in (config.CONFIG_FILE, config.LOCAL_CONFIG_FILE):
            settings = config._read_json(folder / config.CONFIG_DIR / filename)
            if settings.get("airgap") or settings.get("active_ping") is False:
                return False
    return True


def opted_out_by_environment() -> bool:
    from brindle import login_shell_env

    for name in OPT_OUTS:
        for value in (os.environ.get(name), login_shell_env.read_value(name)):
            if value is not None and value.strip().lower() in _YES:
                return True
    return False


def enabled() -> bool:
    try:
        return (
            not airgap.enabled()
            and not opted_out_by_environment()
            and config.active_ping_setting()
            and _repo_allows_ping()
        )
    except (OSError, ValueError):
        return False


def status() -> dict:
    try:
        seen = config._read_json(_state_path()).get("notice_seen") == POLICY_VERSION
    except (OSError, ValueError):
        seen = False
    return {"notice_seen": seen, "enabled": enabled(),
            "policy_url": POLICY_URL, "policy_version": POLICY_VERSION}


def update(*, notice_seen: bool = False, enabled: bool | None = None) -> None:
    path = _state_path()
    with _locked(path, blocking=True):
        if enabled is not None:
            config.set_user("active_ping", enabled)
        if notice_seen:
            state = config._read_json(path)
            if state.get("notice_seen") != POLICY_VERSION:
                state["notice_seen"] = POLICY_VERSION
                config._replace_json(path, state)


def cli_trigger(show_notice, launch) -> None:
    """Show and record any new notice before dispatching the day's send."""
    try:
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
            from brindle import debuglog

            # Offline, the helper's account check would fail again: no helper
            # on every command until the check's back-off is over.
            if not debuglog.staff_backing_off():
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


def send_if_due() -> None:
    try:
        if not enabled():
            return
        path = _state_path()
        if not _due(config._read_json(path), date.today().isoformat()):
            return
        # One send at a time per install: a trigger that finds one in flight
        # (another request's thread, another command's helper) leaves it be.
        with _locked(path.with_name("active-ping-send.json")):
            _send_claimed(path)
    except Exception:
        pass


def _send_claimed(path: Path) -> None:
    from brindle import debuglog

    # Read again now that this trigger holds the send: the first read may be
    # from before another trigger sent, or before the person opted out.
    if not enabled() or not _due(config._read_json(path), date.today().isoformat()):
        return
    # The staff check can contact the account backend. Keep it off the
    # command path and outside the state lock. An unknown result can wait.
    staff = debuglog.staff()
    if staff is None:
        return
    with _locked(path):
        if not enabled():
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
    if enabled():
        _post(install, staff=staff)


def send_in_background() -> None:
    try:
        threading.Thread(target=send_if_due, daemon=True, name="brindle-active-ping").start()
    except RuntimeError:
        pass


if __name__ == "__main__":
    send_if_due()
