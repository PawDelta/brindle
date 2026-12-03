"""A native agent's permission requests, asked in the app first.

Where the agent's permissions (brindle.native.permissions) leave a call to a
person, the loop opens a request here before it records the
``permission_request`` event: a hold with the daemon (brindle.daemon.holds),
under a fresh id the event carries, so an answer the app sends as soon as
it shows the event has somewhere to go. The app answers through the
person-only route ``POST /v1/agents/{id}/permission`` (brindle.daemon.
routes_actions.answer_native_permission) with one of :data:`ANSWERS`:

- ``allow_once``: this call runs;
- ``allow_pattern``: this call runs, and the pattern (an ``allowed_tools``
  entry, ``Bash(git add:*)``, that covers the call held) is kept for the
  agent's profile in this repo (:func:`add_allowed`), read with the
  profile's own allowed_tools from then on (:func:`allowed`). With no
  pattern, an exact grant of the call held (permissions.exact_grant, by its
  digest) is kept: that call alone, nothing it might read as wider;
- ``deny``: it doesn't.

The first answer wins: a second one to the same request is ignored. If none
comes within the wait (``native_permission_wait_seconds`` in the repo's
config), or the daemon or the app isn't there to ask, the request goes the
way it went before: the Inbox permission card, with the supervisor told.
The wait is bounded by the loop's own clock, so the worker never hangs on it.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from brindle.native.permissions import call_digest

ANSWERS = ("allow_once", "allow_pattern", "deny")
WAIT_STEP = 20.0      # longest one wait on the channel lasts (the daemon's own cap: holds.WAIT_SECONDS)
_STORE_WRITE = threading.Lock()


def fields(tool: str, args: dict) -> dict:
    """What the event shows of the call: its ``command`` (Bash) or the
    ``pattern`` it would act on (a path or glob)."""
    if tool == "Bash":
        return {"command": str(args.get("command", ""))}
    return {"pattern": str(args.get("path") or args.get("file_path") or args.get("pattern") or "")}


def default_rule(tool: str, args: dict) -> str:
    """The call as a person reads it (``Bash(git status)``), for a note. Not
    a grant: a compound command or a path with glob characters reads wider
    than the call (allow_pattern with no pattern keeps exact_grant instead)."""
    shown = fields(tool, args)
    spec = shown.get("command", shown.get("pattern", ""))
    return f"{tool}({' '.join(spec.split())})" if spec else tool


def digest(tool: str, args: dict) -> str:
    """The request as held: an answer is bound to it (holds.Holds.deliver),
    and an exact grant names it (permissions.exact_grant)."""
    return call_digest(tool, args)


class Channel(Protocol):
    """How one request reaches the app and its answer comes back (in the
    runner: a daemon hold, :class:`HoldChannel`)."""

    def register(self, seconds: float) -> bool: ...

    def wait(self, seconds: float) -> tuple[bool, str | None]: ...

    def ack(self) -> bool: ...

    def end(self) -> None: ...


@dataclass
class Pending:
    """A request the app may answer, open until :meth:`wait` returns."""

    channel: Channel
    seconds: float
    clock: Callable[[], float] = time.monotonic
    on_fallback: Callable[[], None] | None = None

    def wait(self) -> str | None:
        """The app's answer (one of ANSWERS), or None once the wait is over
        or the app can't answer any more: the caller falls back then."""
        deadline = self.clock() + self.seconds
        try:
            while (left := deadline - self.clock()) > 0:
                held, answer = self.channel.wait(min(left, WAIT_STEP))
                if answer in ANSWERS:
                    if answer == "allow_pattern":
                        # Got it: only now is its pattern kept (holds.Holds.ack), before the
                        # loop reads the kept ones again. Unconfirmed, it keeps nothing.
                        self.channel.ack()
                    return answer
                if not held:
                    break
        finally:
            self.channel.end()
        if self.on_fallback is not None:
            self.on_fallback()
        return None


def open_request(channel: Channel, seconds: float, *, clock: Callable[[], float] = time.monotonic,
                 on_fallback: Callable[[], None] | None = None) -> Pending | None:
    """The request held for the app's answer, or None when nothing can hold
    it (no daemon, no app connected, no wait configured): ask the old way."""
    if seconds <= 0 or not channel.register(seconds):
        return None
    return Pending(channel, seconds, clock, on_fallback)


class HoldChannel:
    """A request held by the daemon (brindle.daemon.holds), from the runner."""

    def __init__(self, agent_id: str, request_id: str, request_digest: str, keepable: bool = True) -> None:
        from brindle.daemon.holds import Holder

        self.holder = Holder(agent_id, request_id, request_digest)
        self.keepable = keepable

    def register(self, seconds: float) -> bool:
        return self.holder.register(time.time() + seconds, keepable=self.keepable)

    def wait(self, seconds: float) -> tuple[bool, str | None]:
        return self.holder.wait(seconds)

    def ack(self) -> bool:
        return self.holder.ack()

    def end(self) -> None:
        self.holder.end()


# -- patterns kept by allow_pattern -------------------------------------------


def store_path() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / "native" / "allowed_tools.json"


def _read() -> dict:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def allowed(repo_root: str, profile: str) -> list[str]:
    """The allowed_tools entries kept for ``profile`` in ``repo_root``."""
    repo = _read().get(repo_root)
    entries = repo.get(profile) if isinstance(repo, dict) else None
    return [e for e in entries if isinstance(e, str)] if isinstance(entries, list) else []


def add_allowed(repo_root: str, profile: str, rule: str) -> None:
    """Keep ``rule`` for ``profile`` in ``repo_root``: read again under the
    lock and replaced through a temp file of its own, so concurrent answers
    neither lose each other's rules nor leave half a file."""
    from brindle import disk

    with _STORE_WRITE:
        data = _read()
        repo = data.get(repo_root) if isinstance(data.get(repo_root), dict) else {}
        rules = [e for e in repo.get(profile) or [] if isinstance(e, str)]
        if rule in rules:
            return
        data[repo_root] = {**repo, profile: [*rules, rule]}
        path = store_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        disk._replace(path, lambda out: out.write((json.dumps(data, indent=2) + "\n").encode()))
