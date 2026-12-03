"""After joining a team, work under it without being asked, but only when that's safe.

Sign-in always lands on the personal org. brindle switches to the person's team
on its own (through :func:`auth.switch_org`, so the seat and the token agree)
when all of these hold:

- they are on their personal org now;
- they have never explicitly chosen personal (``org use personal``, or picking
  their personal org in the app): that choice is kept in ``org_choice.json``
  under brindle's private directory, per account;
- they belong to exactly one team;
- their personal org has no paid plan;
- no session is running.

It is considered at sign-in, when they join a team, when the org list is
refreshed on a signed-in machine and a team appears that wasn't there before,
and when a ``brindle://org/<id>`` link names one of their teams. Otherwise
nothing switches and the caller offers it instead (the CLI prints the
``org use`` step; the app shows the offer next to its org picker). Any error
leaves the person on the org they are on.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from brindle import filelock, pidctl, private_file
from brindle.pro import auth, license
from brindle.pro._files import private_dir, read_private

log = logging.getLogger(__name__)

FILE = "org_choice.json"
MAX_BYTES = 64 * 1024
_LOCK = threading.Lock()     # threads of one process; the flock below covers other processes


@dataclass(frozen=True)
class Outcome:
    """``switched``: the team's entitlement when brindle switched to it.
    ``offer``: the team org ids to offer switching to instead (none once the
    person explicitly chose personal, or when they aren't on their personal org).
    ``stale``: the org list was read for a sign-in or org the store no longer
    holds; the caller discards it (and anything else read with it)."""
    switched: license.Entitlement | None = None
    offer: tuple[str, ...] = ()
    stale: bool = False


@contextlib.contextmanager
def _locked() -> Iterator[Path]:
    with _LOCK:
        d = private_dir()
        assert d is not None
        fd = os.open(d / f"{FILE}.lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            filelock.acquire(fd)
            yield d / FILE
        finally:
            os.close(fd)


def _read(path: Path) -> dict:
    raw = read_private(path, MAX_BYTES)
    if raw is None:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{FILE} is not an object")
    return data


def _write(path: Path, data: dict) -> None:
    """Replace ``path`` atomically: a temp file of its own in the same directory."""
    fd, tmp = private_file.create_temp(path.parent, f".{FILE}.")
    try:
        with os.fdopen(fd, "w") as fh:
            if not pidctl.WINDOWS:     # its ACL is what keeps it private there
                os.fchmod(fh.fileno(), 0o600)
            json.dump(data, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _record(data: dict, sub: str) -> dict:
    rec = data.get(sub)
    return dict(rec) if isinstance(rec, dict) else {}


def remember_personal(sub: str) -> None:
    """Keep an explicit choice of personal: auto-switching never overrides it,
    a later explicit pick of a team included (the offer still shows)."""
    with _locked() as path:
        data = _read(path)
        rec = _record(data, sub)
        rec["personal"] = True
        data[sub] = rec
        _write(path, data)


def chose_personal(sub: str) -> bool:
    """Whether this account explicitly chose personal. Unreadable: as if it had."""
    try:
        with _locked() as path:
            return _record(_read(path), sub).get("personal") is True
    except Exception:  # noqa: BLE001 - fail closed: never switch on a choice we can't read
        log.debug("couldn't read %s", FILE, exc_info=True)
        return True


def _note_teams(sub: str, teams: list[str]) -> set[str]:
    """Keep the account's teams as this complete list says; return those the
    last one didn't have (so a team left and joined again is new again). The
    first look on a machine only keeps them: a team someone has long been in
    is not one they just joined."""
    with _locked() as path:
        data = _read(path)
        rec = _record(data, sub)
        first = not isinstance(rec.get("teams"), list)
        last = set() if first else {str(t) for t in rec["teams"]}
        new = set() if first else set(teams) - last
        if first or last != set(teams):
            rec["teams"] = sorted(set(teams))
            data[sub] = rec
            _write(path, data)
        return new


def _sub_of(creds: dict) -> str:
    return license.verify(creds.get("entitlement") or "", issuer=auth.base_url(creds.get("base_url")),
                          grace=license.MAX_GRACE).sub


def signed_in_sub(store) -> str:
    """The signed-in account's id, from its stored entitlement."""
    return _sub_of(store.load() or {})


def _paid_personal(seen: dict, personal: dict) -> bool:
    """While on the personal org, the stored entitlement is the personal org's."""
    return license.paid(seen.get("entitlement")) or \
        personal.get("plan", "") not in ("", "free")


def sessions_running() -> bool:
    """Whether any brindle session's chat is running on this machine."""
    from brindle import agents, tmux
    from brindle.db import DB
    from brindle.view import past_worker

    chats = [a for a in DB().list_agents()
             if a.mode == "interactive" and a.status not in ("paused", "done") and not past_worker(a)]
    if not chats:
        return False
    panes = tmux.list_panes()
    return any(agents.is_alive(a, panes) for a in chats)


def _same_signin(cur: dict, seen: dict, sub: str) -> bool:
    """Still the sign-in, account and org ``seen`` held."""
    return cur.get("signin") == seen.get("signin") and cur.get("org_id") == seen.get("org_id") \
        and _sub_of(cur) == sub


def snapshot(store) -> dict:
    """The stored credentials, read before the org list that :func:`settle` is given."""
    return store.load() or {}


def holds(seen: dict, ent: license.Entitlement) -> bool:
    """Whether ``seen`` (a :func:`snapshot`) is the sign-in and org ``ent`` was issued for.
    No sign-in stored (an offline license): nothing to tell apart, and :func:`still`
    then catches one that lands while reading."""
    if not seen:
        return True
    try:
        got = license.verify(seen.get("entitlement") or "", issuer=auth.base_url(seen.get("base_url")),
                             grace=license.MAX_GRACE)
    except Exception:  # noqa: BLE001 - fail closed
        return False
    return (got.sub, got.org_id) == (ent.sub, ent.org_id)


def still(store, seen: dict) -> bool:
    """Whether the store still holds the sign-in and org of ``seen`` (a :func:`snapshot`):
    False means what was read for it belongs to an earlier state and must be discarded.
    Unreadable: False."""
    try:
        cur = store.load() or {}
        if not seen:
            return not cur
        return _same_signin(cur, seen, _sub_of(seen))
    except Exception:  # noqa: BLE001 - fail closed
        return False


def settle(client: auth.Client, store, orgs: list[dict], *, seen: dict, trigger: str,
           sessions_running: Callable[[], bool] = sessions_running,
           target: str | None = None) -> Outcome:
    """Switch to the person's team if that's safe, else say what to offer.
    ``orgs``: :meth:`ProAccount.orgs`, read after ``seen`` (:func:`snapshot`):
    the list is only used, kept or acted on while the store still holds that
    sign-in and org. ``trigger``: ``login``, ``join``, ``refresh`` (switches
    only for a team that is new since the last look) or ``link`` (``target``:
    the team a link named; nothing else is switched to). An answer that didn't
    switch is checked against ``seen`` again on the way out: anything that
    changed the stored sign-in or org meanwhile (while sessions were checked,
    say) makes it ``stale``."""
    got = _settle(client, store, orgs, seen=seen, trigger=trigger,
                  sessions_running=sessions_running, target=target)
    if got.switched is None and not got.stale and not still(store, seen):
        return Outcome(stale=True)
    return got


def _settle(client: auth.Client, store, orgs: list[dict], *, seen: dict, trigger: str,
            sessions_running: Callable[[], bool], target: str | None) -> Outcome:
    try:
        if not still(store, seen):
            return Outcome(stale=True)    # another sign-in or an org switch since the list was read
        sub = _sub_of(seen)
        current = next((o for o in orgs if o.get("current")), None)
        teams = [o["id"] for o in orgs if not o.get("personal") and o.get("id")]
        new = _note_teams(sub, teams)
        if target is not None and (target not in teams or (current or {}).get("id") == target):
            return Outcome()      # not their team, or already on it
        offer = Outcome(offer=(target,) if target is not None else tuple(teams))
        if current is None or not current.get("personal") or not teams:
            # A link still offers its team; on a team org nothing else is offered.
            return offer if target is not None else Outcome()
        if seen.get("org_id") not in (None, current["id"]):
            return offer          # an explicit switch since the org list was read
        if chose_personal(sub):
            return offer          # their choice stands; switching by hand is still offered
    except Exception:  # noqa: BLE001 - fail closed: stay where they are, offer nothing
        log.debug("couldn't decide whether to switch to the team", exc_info=True)
        return Outcome()
    if trigger == "refresh" and not new:
        return offer
    if target is not None and teams != [target]:
        return offer

    def unchanged(cur: dict) -> bool:
        """Under the refresh lock, just before switching: still the sign-in and the org this
        decided for, its personal entitlement as stored now still unpaid (a refresh may have
        saved a newer one meanwhile), and no explicit personal choice since (``org use``
        writes it first)."""
        return _same_signin(cur, seen, sub) and not license.paid(cur.get("entitlement")) \
            and not chose_personal(sub)

    try:
        if len(teams) != 1 or _paid_personal(seen, current) or sessions_running():
            return offer
        return Outcome(switched=auth.switch_org(client, store, teams[0], expect=unchanged))
    except Exception:  # noqa: BLE001 - fail closed: the switch didn't happen, offer it instead
        log.debug("couldn't switch to the team", exc_info=True)
        return offer
