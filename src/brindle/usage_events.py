"""Usage counts: how many times a day a few things happened on this
install, tagged by launch surface and sent at most once a UTC day
(pawdelta-web docs/telemetry.md, part 4).

On by default after the notice, except where the region requires an opt-in
(EU/EEA/UK: brindle.telemetry_region), where they stay off until the person
turns them on; ``"usage_stats"`` in ~/.brindle/config.json, once set either
way, wins. Off whenever the daily active ping is. Counts
only: never which repo, branch, task, model, profile or text. Each count is
kept locally in the spool under the root of the repo it happened in (the root
never leaves the machine), and only while that repo's config allows it; the
config is checked again for every entry when a batch is made. Every change to
the spool and every send happens under the active ping's state lock, which the
app's daemon and the CLI share, and a send holds it through its POST: a
disable (which deletes the spool under the same lock) waits for it, and
nothing collected before a disable is sent after it."""

from __future__ import annotations

import datetime as _dt
import secrets
import time
from pathlib import Path

from brindle import active_ping, airgap, config

USAGE_EVENTS = ("session_started", "worker_started", "review_run", "branch_merged", "plan_proposed",
                "milestone_checked")
MAX_DAYS = 2        # days a batch may carry (the server refuses more)
MAX_ITEMS = 64      # items a batch may carry
MAX_COUNT = 500     # the server's total limit for one event on one day
KEEP_DAYS = 7       # a finished day not sent after this many days is dropped
SENT_UTC = "usage_sent_utc"     # active-ping.json: the UTC day of the last batch, shared by app and CLI
# active-ping.json: spooled repo roots whose counts were purged while the repo
# was air-gapped (local only), still known to the daemon until that clears.
AIRGAP_ROOTS = "usage_airgap_roots"
# Each kept root's retention, renewed (a new token) every time its air gap is
# found again while its counts are purged: a retirement weighed on a read
# made before (prune_retained) retires only the retention it saw.
AIRGAP_KEPT = "usage_airgap_kept"
_ON = ("1", "true", "yes", "on")


def spool_path() -> Path:
    return config.brindle_home() / "usage-counts.json"


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    return isinstance(value, str) and value.strip().lower() in _ON


def opted_in() -> bool:
    """The person's own switch, as set; absent, on except where the region
    requires an opt-in (active_ping.consent_required), where it needs one
    of its own. Any explicit choice wins."""
    try:
        settings = config.user_settings()
        if "usage_stats" not in settings:
            return not active_ping.consent_required()
        return _truthy(settings["usage_stats"])
    except (OSError, ValueError):
        return False


def user_allows() -> bool:
    """Opted in, and the active ping on at the user level: no air gap, no
    environment opt-out (kept or current), ``active_ping`` not off."""
    try:
        return (opted_in() and not airgap.enabled() and not config.user_settings().get("airgap")
                and not active_ping.opted_out_by_environment() and config.active_ping_setting())
    except Exception:  # noqa: BLE001 - can't tell: off
        return False


def _notice_allows() -> bool:
    """On by default (no ``usage_stats`` set), counts start only once the
    current notice is recorded as seen, which tells of them: nothing counted
    before it is ever sent. An explicit turn-on counts at once. Read with
    the state's lock held."""
    if "usage_stats" in config.user_settings():
        return True
    return active_ping._notice_current(config._read_json(active_ping._state_path()))


def main_root(path: str | Path) -> str:
    """The repo root a count is kept under: a linked worktree's main checkout,
    else the nearest folder with a ``.git``, else the path itself."""
    start = Path(path).absolute()
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return str(config.linked_main(folder) or folder)
    return str(start)


def repo_allows(root: str) -> bool:
    """Whether the repo at ``root`` lets usage be counted and sent: its
    .brindle config (local, shared and as committed, and its main checkout's
    or superproject's) says nothing of ``"usage_stats": false``,
    ``"active_ping": false`` or ``"airgap"``. A root that no longer exists,
    or a config that can't be read, is off (fails closed), and so is one
    that doesn't answer within active_ping.REPO_READ_LIMIT (a network mount
    that is unreachable: unknown). A repo can't turn it on. Under the state's
    lock, the verdict read before it was taken (active_ping._repo_verdict)."""
    return active_ping._repo_verdict("usage", root, _repo_allows, closed=False)


def _counted_root(repo_root: str | Path) -> str | None:
    """The main root a count under ``repo_root`` is kept under, or None when
    that repo doesn't let usage be counted (count's one bounded read)."""
    root = main_root(repo_root)
    try:
        return root if _repo_allows(root) else None
    except Exception:  # noqa: BLE001 - unreadable: off
        return None


def _repo_allows(root: str) -> bool:
    path = Path(root)
    if not path.is_dir():
        return False
    for folder in active_ping._config_dirs(path):
        for settings in active_ping._folder_settings(folder):
            if (settings.get("airgap") or not config.active_ping_on(settings)
                    or ("usage_stats" in settings and not _truthy(settings["usage_stats"]))):
                return False
    return True


def _read_spool() -> dict:
    data = config._read_json(spool_path())
    return {day: roots for day, roots in data.items()
            if isinstance(day, str) and isinstance(roots, dict)}


def _write_spool(spool: dict) -> None:
    path = spool_path()
    if spool:
        path.parent.mkdir(parents=True, exist_ok=True)
        config._replace_json(path, spool)
    else:
        path.unlink(missing_ok=True)


def _root_airgapped(root: str) -> bool:
    """Whether the repo at ``root`` exists and its config (as the daemon reads
    it) says air gap; a config that can't be read counts as air gap, and so
    does one that doesn't answer in time (unknown: fails closed). Under the
    state's lock, the verdict read before it was taken (snapshot_roots)."""
    return active_ping._root_verdict(root)


def snapshot_roots() -> None:
    """Read, holding no lock, the air gap of every repo root the spool makes
    known (spool_roots), for a purge made under the state's lock to keep
    (purge_disabled_locked, _retain_airgapped_locked). A pass of its own
    (active_ping._new_pass), unless a lock is held already."""
    active_ping._new_pass()
    try:
        roots = spool_roots()
    except Exception:  # noqa: BLE001 - unreadable: each fails closed under the lock
        return
    for root in sorted(roots):
        _root_airgapped(root)


def _snapshot_flush() -> None:
    """Read, holding no lock, what a flush weighs under the state's lock:
    whether each spooled repo allows its counts, and the air gap of each
    that doesn't (kept once its counts are dropped)."""
    try:
        roots = _spooled_roots(_read_spool())
    except (OSError, ValueError):
        return
    for root in sorted(roots):
        if not repo_allows(root):
            _root_airgapped(root)


def _retained() -> list[str]:
    kept = config._read_json(active_ping._state_path()).get(AIRGAP_ROOTS)
    return [root for root in kept if isinstance(root, str) and root] if isinstance(kept, list) else []


def _retentions(state: dict) -> dict[str, str]:
    kept = state.get(AIRGAP_KEPT)
    return {k: v for k, v in kept.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(kept, dict) else {}


def _retain_airgapped_locked(roots, known: dict[str, bool] | None = None) -> None:
    """Spooled roots whose counts are being purged: those air-gapped now stay
    known to the daemon (AIRGAP_ROOTS), apart from their counts, so their air
    gap keeps turning its sends off, each with a new retention (AIRGAP_KEPT),
    already kept or not. ``known``: air gaps already read, before the lock
    was taken; a root kept already and not read is renewed as it is (fails
    closed); any other root's is read now. Call with the state's lock held."""
    known = known or {}
    kept = _retained()

    def gapped(root: str) -> bool:
        if root in known:
            return known[root]
        return True if root in kept else _root_airgapped(root)

    renewed = [root for root in sorted(set(roots)) if root and gapped(root)]
    if renewed:
        path = active_ping._state_path()
        state = config._read_json(path)
        config._replace_json(path, {
            **state, AIRGAP_ROOTS: [*kept, *(root for root in renewed if root not in kept)],
            AIRGAP_KEPT: {**_retentions(state), **{root: secrets.token_hex(8) for root in renewed}}})


def prune_retained() -> None:
    """Retire the roots kept for their air gap once it no longer applies:
    its config no longer says air gap (a folder that isn't there now goes by
    its last verdict: active_ping._root_airgapped). Each is read
    (within active_ping.REPO_READ_LIMIT) before the state's lock is taken,
    never with it held, so a slow mount never holds up a count or a disable;
    under the lock only those still kept and read as cleared are retired (a
    root kept since, unread, stays: fails closed). Holding nothing; a state
    another holds is left (it retires them, or the next send does)."""
    path = active_ping._state_path()
    try:
        roots = _retained()
        seen = _retentions(config._read_json(path))
    except (OSError, ValueError):
        return
    cleared = {root for root in roots if not _root_airgapped(root)}
    if not cleared:
        return
    try:
        with active_ping._locked(path):
            state = config._read_json(path)
            kept, now = _retained(), _retentions(state)
            # Only the retention that was read: one renewed since (its air gap
            # found again while its counts were purged) stays.
            gone = {root for root in cleared if now.get(root) == seen.get(root)}
            left = [root for root in kept if root not in gone]
            if left != kept:
                state = {k: v for k, v in state.items() if k not in (AIRGAP_ROOTS, AIRGAP_KEPT)}
                retentions = {root: token for root, token in now.items() if root in left}
                config._replace_json(path, {**state, **({AIRGAP_ROOTS: left} if left else {}),
                                            **({AIRGAP_KEPT: retentions} if retentions else {})})
    except OSError:     # another holds the state
        pass


def _spooled_roots(spool: dict) -> set[str]:
    return {root for days in spool.values() for root in days if isinstance(root, str) and root}


def purge_locked(*, known: dict[str, bool] | None = None) -> None:
    """Delete the whole spool. ``known``: the spooled roots' air gaps, read
    before the lock was taken (_retain_airgapped_locked); given, a root
    spooled since is kept as air-gapped (fails closed) rather than read with
    the lock held, until a send finds out (prune_retained). Call with
    the state's lock held."""
    try:
        roots = _spooled_roots(_read_spool())
        if known is not None:
            known = {**{root: True for root in roots}, **known}
        _retain_airgapped_locked(roots, known)
    except (OSError, ValueError):
        pass
    spool_path().unlink(missing_ok=True)


def purge_disabled_locked(*, keep_veto: bool = False) -> None:
    """A user-level disable of usage or the ping: delete the whole spool and
    the repo roots kept for their air gap (AIRGAP_ROOTS), the last record of
    which repos counted. ``keep_veto``: a forget request waits or follows,
    so the roots among them air-gapped now are first kept with it
    (active_ping.FORGET_VETO), which goes when no forget waits. Call with
    the state's lock held."""
    path = active_ping._state_path()
    state = config._read_json(path)
    changed = {k: v for k, v in state.items() if k not in (AIRGAP_ROOTS, AIRGAP_KEPT)}
    if keep_veto:
        try:
            roots = spool_roots()
        except Exception:  # noqa: BLE001 - spool_roots reads what it can
            roots = set(_retained())
        kept = changed.get(active_ping.FORGET_VETO)
        kept = [r for r in kept if isinstance(r, str)] if isinstance(kept, list) else []
        add = [root for root in sorted(roots) if root not in kept and _root_airgapped(root)]
        if add:
            changed[active_ping.FORGET_VETO] = [*kept, *add]
    if changed != state:
        config._replace_json(path, changed)
    spool_path().unlink(missing_ok=True)


def purge_root_locked(root: str, *, airgapped: bool | None = None) -> None:
    """Delete one repo root's entries from the spool (a repo-level disable).
    ``airgapped``: the root's air gap, read before the lock was taken (None:
    read it now). Call with the state's lock held."""
    try:
        spool = _read_spool()
    except ValueError:      # unreadable: nothing in it can be trusted to keep
        purge_locked()
        return
    if root in _spooled_roots(spool):
        _retain_airgapped_locked([root], None if airgapped is None else {root: airgapped})
    for day in list(spool):
        spool[day].pop(root, None)
        if not spool[day]:
            del spool[day]
    _write_spool(spool)


def spool_roots() -> set[str]:
    """The repo roots the usage spool makes known to the daemon: those with
    counts waiting, and those whose counts were purged while air-gapped
    (AIRGAP_ROOTS, kept until their air gap clears or the folder goes). A
    root whose counts were sent is not kept."""
    roots = set(_retained())
    try:
        roots |= _spooled_roots(_read_spool())
    except (OSError, ValueError):
        pass
    return roots


def _surface_counts(value: object) -> dict:
    """Read the previous spool's integer counts as untagged counts."""
    if isinstance(value, dict):
        return value
    if type(value) is int:
        return {"": value}
    return {}


def _batch_counts(counts: dict[str, int]) -> dict[str, int]:
    """Fit one event and day into the server's count limit."""
    total = sum(counts.values())
    if "" in counts:
        # The server accepts one untagged item or tagged items for this event and day.
        return {"": min(total, MAX_COUNT)}
    if total <= MAX_COUNT:
        return counts
    if len(counts) == 1:
        return dict.fromkeys(counts, MAX_COUNT)

    # Split the cap proportionally while keeping both observed surfaces present.
    app_share = counts["app"] * MAX_COUNT // total
    app_count = max(1, min(app_share, MAX_COUNT - 1))
    return {"app": app_count, "cli": MAX_COUNT - app_count}


def count(event: str, repo_root: str | Path | None = None, *, db=None, agent_id: str | None = None) -> None:
    """Count one ``event`` today, under ``repo_root``'s main root ("" with no
    repo). Only while the person is opted in and that repo's config allows it
    at this moment, and never in a CI job (active_ping.in_ci), whose counts
    could never go. Use the launch surface of the action or its acting agent.
    Never raises: counting is never worth a failure."""
    try:
        if event not in USAGE_EVENTS or active_ping.in_ci() or not user_allows():
            return
        surface = active_ping.launch_surface(db, agent_id)
        # Finding the repo's main root and reading its config are one read,
        # given active_ping.REPO_READ_LIMIT: a repo on a mount that doesn't
        # answer is unknown, and its count is lost rather than waited for.
        root = "" if repo_root is None else active_ping._read_repo(_counted_root, repo_root)
        if root is None:
            return
        # Waited for active_ping.LOCK_WAIT at most: past it, the count is lost.
        with active_ping._locked(active_ping._state_path(), blocking=True,
                                 until=time.monotonic() + active_ping.LOCK_WAIT):
            if not user_allows() or not _notice_allows():   # turned off while this waited for the lock
                return
            try:
                spool = _read_spool()
            except ValueError:
                spool = {}
            day = spool.setdefault(active_ping._today(), {})
            events = day.setdefault(root, {})
            counts = _surface_counts(events.get(event))
            previous = counts.get(surface)
            counts[surface] = previous + 1 if type(previous) is int else 1
            events[event] = counts
            _write_spool(spool)
    except Exception:  # noqa: BLE001 - a count lost is all
        pass


def _utc_today() -> str:
    return _dt.datetime.fromtimestamp(active_ping._now(), _dt.timezone.utc).date().isoformat()


def due(state: dict) -> bool:
    """Whether a batch may be due: opted in, no batch yet this UTC day, and a
    finished local day waiting. Cheap: the checks are made again at the send."""
    try:
        if not opted_in() or state.get(SENT_UTC) == _utc_today():
            return False
        today = active_ping._today()
        return any(day < today for day in _read_spool())
    except (OSError, ValueError):
        return False


def set_opt_in(on: bool) -> None:
    """``brindle usage-stats on|off``, the app's switch: off deletes the spool
    under the state's lock (active_ping.update)."""
    active_ping.update(usage_stats=on)


def flush(*, app: bool = False) -> bool:
    """Send the day's batch, if one is due. True when one was sent (posted).
    Under the state's lock (left to another sender holding it):

    1. the user-level settings again (opted out: the spool is deleted), the
       triggering repo or, for the app's daemon, every known repo (no send),
       and each entry's repo (an entry whose repo now forces usage off, is
       gone, or can't be read is deleted, not sent); and a ping of the
       current id answered with a 2xx (active_ping.pinged), else the
       counts wait;
    2. the shared UTC-day claim: one batch per install per UTC day;
    3. days older than KEEP_DAYS dropped, then the oldest finished days, at
       most MAX_DAYS, summed by event and surface across repos and taken out
       of the spool;
    4. the POST, with the lock let go: once connected, the settings are
       weighed again under it, then the batch is written and its answer
       read without it (active_ping.post), so a slow backend never holds up
       a count; a disable made meanwhile waits for that one request (its
       deadline at most), and one made before the check sends nothing. A
       refused or failed batch is dropped, not resent (the server also
       counts a day once)."""
    path = active_ping._state_path()
    # A repo kept for its air gap whose air gap has cleared (or that is gone)
    # stops counting for the daemon's sends, before they are weighed: read
    # before the lock is taken.
    prune_retained()
    # Every repo verdict the checks under the lock use is read now, holding none.
    active_ping._snapshot_repos(app)
    _snapshot_flush()
    try:
        with active_ping._locked(path):
            claimed = _flush_locked(app)
    except OSError:     # another sender holds the state
        return False
    except Exception:  # noqa: BLE001 - an unreadable state: nothing sent
        return False
    if claimed is None:
        return False
    body, base, roots = claimed

    def reads() -> bool:
        # Each repo the batch's counts came from, read again once connected
        # (holding no lock) and once more under the dispatch and the state's
        # locks (active_ping._recheck): False at the first that refuses,
        # without reading the rest.
        return all(repo_allows(root) for root in roots)

    def allowed() -> bool:
        # Under the dispatch and the state's locks, just before the POST: a
        # repo whose config turned usage off (or went unreadable) while this
        # connected keeps the whole batch home.
        state = config._read_json(path)
        return (user_allows() and active_ping._may_send_locked(app) and state.get("install") == body["install"]
                and active_ping._notice_current(state) and not active_ping._quiet_locked(state, app)
                and all(repo_allows(root) for root in roots))

    try:
        active_ping.post("/usage", body, base=base, allowed=allowed, app=app, reads=reads)
    except active_ping._Held:   # turned off since the claim: the batch stays home, dropped
        return False
    except Exception:  # noqa: BLE001 - not sent
        return False
    return True


def _flush_locked(app: bool) -> tuple[dict, str, list[str]] | None:
    """Steps 1 to 3, with the state's lock held: the batch to send, its
    backend and the repo roots its counts came from, claimed (taken out of
    the spool, the UTC day written), or None."""
    try:
        spool = _read_spool()
    except ValueError:      # unreadable: nothing in it can be trusted to send
        purge_locked()
        return None
    if not spool:
        return None
    if not user_allows():
        purge_locked()
        return None
    if not active_ping._may_send(app):
        return None
    path = active_ping._state_path()
    state = config._read_json(path)
    # Nor right after the notice, or beside a forget request (going or just gone),
    # nor while the staff answer is still to be looked for.
    if (not active_ping._notice_current(state) or active_ping._quiet_locked(state, app)
            or active_ping._staff_pending(state)):
        return None

    allowed: dict[str, bool] = {}
    for day in list(spool):
        roots = spool[day]
        for root in list(roots):
            if root and allowed.setdefault(root, repo_allows(root)) is False:
                del roots[root]
        if not roots:
            del spool[day]
    # Those deleted for an air gap stay known to the daemon (read the state again after).
    _retain_airgapped_locked([root for root, ok in allowed.items() if not ok])
    state = config._read_json(path)

    today = active_ping._today()
    oldest = (_dt.date.fromisoformat(today) - _dt.timedelta(days=KEEP_DAYS)).isoformat()
    for day in [d for d in spool if d < oldest]:
        del spool[day]

    utc_today = _utc_today()
    staff = active_ping._kept_staff(state) is True     # unknown: sent without it
    days = sorted(d for d in spool if d < today)[:MAX_DAYS]
    # A batch only for an id a ping has claimed a send for (one a forget or a
    # yearly rotation just made waits for its ping): the counts wait too.
    pinged = active_ping.pinged(active_ping._prepare(dict(state), today))
    if state.get(SENT_UTC) == utc_today or not days or not pinged:
        _write_spool(spool)
        return None

    totals: dict[tuple[str, str], dict[str, int]] = {}
    roots: set[str] = set()
    for day in days:
        for root, events in spool.pop(day).items():
            if not isinstance(events, dict):
                continue
            for event, value in events.items():
                if event not in USAGE_EVENTS:
                    continue
                for surface, n in _surface_counts(value).items():
                    if surface in ("", "app", "cli") and type(n) is int and n > 0:
                        counts = totals.setdefault((day, event), {})
                        counts[surface] = counts.get(surface, 0) + n
                        if root:
                            roots.add(root)
    _write_spool(spool)
    if not totals:
        return None
    active_ping._prepare(state, today)
    install = state["install"]
    base = active_ping._base()
    active_ping._note_sent_to(state, install, base)
    state[SENT_UTC] = utc_today
    config._replace_json(path, state)
    items = [{"event": event, "count": n, "day": day, **({"surface": surface} if surface else {})}
             for (day, event), counts in sorted(totals.items())
             for surface, n in sorted(_batch_counts(counts).items())]
    body: dict[str, object] = {"install": install, "events": items[:MAX_ITEMS]}
    if staff:
        body["staff"] = True
    return body, base, sorted(roots)
