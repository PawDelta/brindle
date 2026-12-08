"""Shared helpers for the plan-ownership end-to-end harness (stdlib only).

Nothing here imports brindle or pawdelta-web: run.py drives both from the
outside, through their HTTP routes, and starts each in its own interpreter.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRINDLE_ROOT = HERE.parent.parent
LOCAL = "127.0.0.1"
PATIENCE = 60.0          # seconds an HTTP call may take
STEP = 0.5               # seconds between looks while waiting for something


def cache_dir() -> Path:
    """Where the DynamoDB Local download and default run dirs live: outside every repo."""
    return Path(os.environ.get("PLAN_E2E_CACHE") or Path.home() / ".cache" / "plan-ownership-e2e")


class Failed(AssertionError):
    """A use case's check did not hold."""


class Gap(Failed):
    """The one failure an expected-fail case expects (behaviour plan ownership adds). Any other
    failure of that case, such as an HTTP error on the way, is a plain FAIL."""


class Blocked(Exception):
    """Something the run needs is missing (a credential, a download, a permission): say exactly what."""


def pause(seconds: float) -> None:
    threading.Event().wait(seconds)


def until(what: str, check, within: float, step: float = STEP):
    """Call ``check()`` until it returns something true; Failed after ``within`` seconds."""
    end = time.monotonic() + within
    last: Exception | None = None
    while True:
        try:
            got = check()
        except (OSError, Failed, urllib.error.URLError, ValueError, KeyError, sqlite3.OperationalError) as e:
            got, last = None, e
        if got:
            return got
        if time.monotonic() > end:
            raise Failed(f"{what}: not within {within:.0f}s" + (f" (last error: {last})" if last else ""))
        pause(step)


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOCAL, 0))
        return s.getsockname()[1]


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((LOCAL, port)) == 0


def http(method: str, url: str, token: str | None = None, body: dict | None = None,
         headers: dict | None = None, within: float = PATIENCE) -> tuple[int, dict | list]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=within) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw.decode(errors="replace")[:500]}


def clean_env(drop: tuple[str, ...] = ("BRINDLE_", "TMUX", "CLAUDE", "CODEX_", "VIRTUAL_ENV", "PYTHONPATH",
                                        "AWS_", "UV_")) -> dict:
    """This process's environment without anything that would tie a child to the
    person's own brindle (the harness may itself run inside a brindle worker)."""
    return {k: v for k, v in os.environ.items() if not k.startswith(drop)}
