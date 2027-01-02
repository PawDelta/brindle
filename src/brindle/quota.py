"""How close each provider is to its subscription limit.

Everything here comes from what the CLIs themselves report: the status line
data Claude Code hands brindle and its ``/usage`` command, Codex's session
rollouts and account usage RPC, and Antigravity's ``/usage`` command and limit
errors. brindle never reads a CLI's OAuth token or auth files and never calls
a provider's backend directly.

State lives in ``~/.brindle/quota.json``, scoped to Claude's subscription
identity and otherwise one entry per provider.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import BinaryIO, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from brindle import filelock, subscription_usage
from brindle.config import FileRevision, RepoConfig, brindle_home, file_revision, read_at_revision

CLAUDE_FRESH_SECONDS = 15 * 60   # the status line only reports while a session runs
CODEX_REFRESH_SECONDS = 30       # how often get() re-reads the newest rollout
ROLLOUT_TAIL_BYTES = 1024 * 1024
DEFAULT_COOLDOWN_MINUTES = {"antigravity": 300}
FALLBACK_COOLDOWN_MINUTES = 300
NAMES = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity", "native": "Local model"}
PROVIDERS = tuple(NAMES)
# Claude Code's status line names its windows; the rest are told by length.
CLAUDE_WINDOWS = {"five_hour": 300, "seven_day": 10080}
CLAUDE_PLAN_WINDOWS = {
    "five_hour": 300, "session": 300,
    "twenty_four_hour": 1440, "one_day": 1440, "daily": 1440,
    "seven_day": 10080, "weekly": 10080, "seven_day_org": 10080,
    "organization": 10080, "org": 10080, "team": 10080, "workspace": 10080, "seat": 10080,
    "thirty_day": 43200, "monthly": 43200, "month": 43200,
    "spend": 43200, "spend_limit": 43200, "monthly_spend": 43200, "budget": 43200,
}
_CLAUDE_PLAN_SCOPES = frozenset({
    "all models", "all", "organization", "org", "team", "workspace", "seat",
    "enterprise", "company", "extra usage", "spend", "monthly", "included",
})
_CLAUDE_MODEL_WINDOW_PREFIXES = (("seven_day_", 10080), ("five_hour_", 300), ("thirty_day_", 43200))
_CLAUDE_NON_SUBSCRIPTION_VARS = (
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BASE_URL",
)
_SPEND_RATIO_PAIRS = (
    ("used_credits", "monthly_limit"), ("used_credits", "credit_limit"),
    ("used_credits", "limit_credits"), ("used_credits", "limit"),
    ("used_usd", "limit_usd"), ("spent_usd", "limit_usd"),
    ("spent", "limit"), ("spent", "budget"),
    ("current_spend", "spend_limit"), ("spend", "spend_limit"),
    ("used_cents", "limit_cents"), ("used", "limit"),
)
_CODEX_PLAN_NAMES = frozenset({
    "codex", "default", "all", "workspace", "organization", "org", "team", "enterprise", "seat",
})
# Stored with a recorded limit (record_limit): what may lift it early.
_LIMIT_AT = "limited_at"        # when it was recorded
_LIMIT_MODEL = "limit_model"    # the model that hit it; None: unknown
_LIMIT_SOURCE = "limit_source"  # _REFUSAL: a limit error's, the only kind a success may lift
_LIMIT_META = (_LIMIT_AT, _LIMIT_MODEL, _LIMIT_SOURCE)
_REFUSAL = "limit error"
# Stored with a limit a reading reported (the Codex rollout's): the reading's own
# time, which a reading with room must be newer than to withdraw it.
_LIMIT_READ_AT = "limit_read_at"
_HOLDS = "model_holds"          # [{name, until, at}]: a limit kept on its model only (note_success)


@dataclass
class Window:
    used: float                # percent of the window's allowance
    resets_at: float | None    # epoch seconds
    minutes: int | None = None
    name: str | None = None    # a cap on one model ("Fable"); None for the plan's own window
    overage: bool = False      # optional paid overage (extra_usage / credits): serves work when included is full
    held: bool = False         # a recorded limit kept on its model only (``note_success``), not a reading
    # None inherits the snapshot's acquisition time. Stored readings retain their own event time.
    observed_at: float | None = field(default=None, compare=False)


@dataclass
class Quota:
    provider: str
    windows: list[Window] = field(default_factory=list)
    limited_until: float | None = None
    updated_at: float = 0.0
    source: str = ""
    overage_unlimited: bool = False
    overage_reset: bool = False


@dataclass(frozen=True)
class WindowForecast:
    scope: str
    used: float
    observed_at: float
    resets_at: float | None
    projected_percent: float | None
    exhausts_at: float | None
    remaining_per_day: float | None
    confident: bool
    reason: str | None


@dataclass(frozen=True)
class Forecast:
    provider: str
    model: str | None
    state: Literal["unknown", "on_track", "shortfall", "limited"]
    windows: list[WindowForecast]
    governing_window: str | None
    next_expiry: float | None


def forecast(quota: Quota, *, model: str | None = None, now: float | None = None) -> Forecast:
    """Forecast applicable windows of the scoped subscription reading at one instant."""
    from brindle import provider_health

    now = time.time() if now is None else now
    q = _live(quota.provider, replace(quota), now)
    serving, _, buffered = effective_windows(q, now=now)
    caps = [w for w in q.windows if provider_health._window_applies(w, model)]
    applicable = serving + caps
    scopes = [w.name or ("overage" if w.overage else "plan") for w in applicable]
    windows = [_project_window(w, scope if scopes.count(scope) == 1 else f"{scope} {window_short(w.minutes)}",
                               q.updated_at, now) for w, scope in zip(applicable, scopes)]
    binding = windows[len(serving):] if buffered else windows
    if buffered:
        windows[:len(serving)] = [replace(w, reason="overage_available") for w in windows[:len(serving)]]
    short = [w for w in binding if w.exhausts_at is not None]
    governing = None
    expiries = [w.resets_at for w in q.windows if w.resets_at and w.resets_at > now]
    expiries.extend(w.observed_at + CLAUDE_FRESH_SECONDS for w in windows
                    if w.observed_at + CLAUDE_FRESH_SECONDS > now)
    health = provider_health._windows_state(q.provider, model, now, q)
    if q.limited_until and q.limited_until > now:
        state = "limited"
        expiries.append(q.limited_until)
    elif health and health.state == provider_health.LIMITED:
        state = "limited"
        governing = next((w.scope for w in binding if w.used >= 100 and w.resets_at == health.until), None)
    elif short:
        state = "shortfall"
        governing = min(short, key=lambda w: w.exhausts_at).scope
    elif binding and all(w.confident for w in binding):
        state = "on_track"
        governing = max(binding, key=lambda w: w.projected_percent).scope
    else:
        state = "unknown"
    return Forecast(q.provider, model, state, windows, governing, min(expiries, default=None))


def account_scope(scope: str) -> bool:
    """Whether a forecast window's ``scope`` (``forecast`` names it) is the
    account's own window, not a cap on one model."""
    return scope.split()[0] in ("plan", "overage")


def _project_window(w: Window, scope: str, updated_at: float, now: float) -> WindowForecast:
    observed = updated_at if w.observed_at is None else w.observed_at
    reset = _number(w.resets_at)
    minutes = _number(w.minutes)
    measured = WindowForecast(scope, w.used, observed, reset, None, None, None, False, "unavailable")
    if (w.held or _number(observed) is None or observed <= 0 or observed > now
            or _number(w.used) is None or not 0 <= w.used <= 100
            or reset is None or reset <= now or minutes is None or minutes <= 0):
        return measured
    if now - observed >= CLAUDE_FRESH_SECONDS:
        return replace(measured, reason="stale")
    duration = minutes * 60
    start = reset - duration
    elapsed = observed - start
    if not 0 < elapsed < duration:
        return measured
    if elapsed < 15 * 60 or elapsed < duration / 10:
        return replace(measured, reason="early")
    scaled_usage = w.used * duration
    projected = scaled_usage / elapsed
    exhaustion = start + duration * 100 / projected if scaled_usage > 100 * elapsed else None
    budget = (100 - w.used) * 86400 / (reset - observed)
    return WindowForecast(scope, w.used, observed, reset, projected, exhaustion, budget, True, None)


def forecast_order(order: list[str], forecasts: dict[str, Forecast], costs: dict[str, float]) -> list[str]:
    """Reorder forecastable automatic candidates in their existing slots, after policy and pins."""
    budgets = {}
    for name in order:
        f = forecasts.get(name)
        if f and f.state == "shortfall":
            budgets[name] = min(w.remaining_per_day for w in f.windows
                                if w.exhausts_at is not None and w.remaining_per_day is not None
                                and w.reason != "overage_available")
    if not budgets:
        return order
    known = [n for n in order if n in budgets or (n in forecasts and forecasts[n].state == "on_track")]
    ranked = [n for n in known if n not in budgets]
    for budget in sorted(set(budgets.values()), reverse=True):
        group = [n for n in budgets if budgets[n] == budget]
        if all(n in costs for n in group):
            group.sort(key=costs.__getitem__)
        ranked.extend(group)
    replacements = iter(ranked)
    return [next(replacements) if n in known else n for n in order]


def path() -> Path:
    return brindle_home() / "quota.json"


def _load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=4)
def _read_store(file: Path, revision: FileRevision) -> dict:
    """Parse one revision for readers. Store writers always load their own dict."""
    data = json.loads(read_at_revision(file, revision) or "")
    return data if isinstance(data, dict) else {}


def _read_data() -> dict:
    file = path()
    try:
        return _read_store(file, file_revision(file))
    except (OSError, ValueError):
        return _load()


_forecast_reads: ContextVar[dict | None] = ContextVar("quota_forecast_reads", default=None)


@contextmanager
def forecast_reads():
    """Share route checks and live readings within a display forecast."""
    token = _forecast_reads.set({})
    try:
        yield
    finally:
        _forecast_reads.reset(token)


def _forecast_cached(fn):
    @wraps(fn)
    def wrapped(provider, *, env=None, auth=None, **kwargs):
        memo = _forecast_reads.get()
        if memo is None:
            return fn(provider, env=env, auth=auth, **kwargs)
        key = fn, provider, tuple(sorted((env or {}).items())), auth, tuple(sorted(kwargs.items()))
        if key not in memo:
            memo[key] = fn(provider, env=env, auth=auth, **kwargs)
        return memo[key]

    return wrapped


@contextmanager
def _store_lock() -> Iterator[None]:
    """Held across every read-modify-write of quota.json, by every process
    of this brindle home, so one writer never puts back what it read over
    another's newer entry."""
    p = path()
    with filelock.locked(p.with_name(p.name + ".lock")):
        yield


def _save(data: dict) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _number(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _num_or_str(v) -> float | None:
    n = _number(v)
    if n is not None:
        return n
    if isinstance(v, str):
        cleaned = v.strip().lstrip("$").replace(",", "")
        if cleaned:
            try:
                parsed = float(cleaned)
                return parsed if math.isfinite(parsed) else None
            except ValueError:
                return None
    return None


def _timestamp(v) -> float | None:
    n = _number(v)
    if n is not None:
        return n if n > 0 else None
    if isinstance(v, str) and v.strip():
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        try:
            ts = dt.timestamp()
        except (OverflowError, OSError):
            return None
        return ts if math.isfinite(ts) and ts > 0 else None
    return None


def _reset_from_dict(w: dict, now: float) -> float | None:
    for key in ("resets_at", "reset_at", "reset_time"):
        ts = _timestamp(w.get(key))
        if ts is not None:
            return ts
    for key in ("resets_in_seconds", "reset_after_seconds"):
        delta = _number(w.get(key))
        if delta is not None and delta > 0:
            return now + delta
    return None


def _percent_from_dict(w: dict) -> float | None:
    for key in ("used_percentage", "used_percent", "utilization"):
        n = _number(w.get(key))
        if n is not None and n >= 0:
            return n
    frac = _number(w.get("used_fraction"))
    if frac is not None and 0 <= frac <= 1:
        return frac * 100.0
    rem = _number(w.get("remaining_fraction"))
    if rem is not None and 0 <= rem <= 1:
        return (1.0 - rem) * 100.0
    for used_k, limit_k in _SPEND_RATIO_PAIRS:
        used = _num_or_str(w.get(used_k))
        lim = _num_or_str(w.get(limit_k))
        if used is not None and lim is not None and used >= 0 and lim > 0:
            return max(0.0, (used / lim) * 100.0)
    return None


def record(provider: str, windows: list[Window] | None = None, *,
           limited_until: float | None = None, source: str = "", keep_limit: bool = False,
           identity_key: str | None = None, overage_unlimited: bool | None = None,
           event_seen: dict[str, float] | None = None, limit_meta: dict | None = None,
           read_at: float | None = None) -> None:
    """Replace what's known about ``provider``. ``windows=None`` keeps the
    windows it has (for recording only a limit); ``keep_limit`` keeps a
    ``limited_until`` still in the future (and its ``limit_meta``, the
    evidence ``record_limit`` stores with it), unless ``windows`` lifts it.
    ``identity_key`` binds an answer to the subscription that was queried,
    even if the login changes. ``read_at``: when the reading was taken, if
    not now (a rollout event's own time)."""
    key = identity_key or subscription_usage.cache_key(provider)
    if key is None:
        return
    now = time.time()
    with _store_lock():
        _record_entry(provider, key, windows, now, limited_until=limited_until, source=source,
                      keep_limit=keep_limit, overage_unlimited=overage_unlimited,
                      event_seen=event_seen, limit_meta=limit_meta, read_at=read_at)


def _record_entry(provider: str, key: str, windows: list[Window] | None, now: float, *,
                  limited_until: float | None, source: str, keep_limit: bool,
                  overage_unlimited: bool | None, event_seen: dict[str, float] | None,
                  limit_meta: dict | None, read_at: float | None) -> None:
    """``record``'s change to quota.json, made under its lock: a reading is
    judged against the limit stored now, not the one it was parsed beside."""
    data = _load()
    old = data.get(key) if isinstance(data.get(key), dict) else {}
    if windows is None:
        ser_windows = old.get("windows", [])
        unlimited = bool(old.get("overage_unlimited")) if overage_unlimited is None else overage_unlimited
    else:
        ser_windows = [
            {
                "used": w.used, "resets_at": w.resets_at, "minutes": w.minutes, "name": w.name,
                "observed_at": w.observed_at if w.observed_at is not None else (now if read_at is None else read_at),
                **({"overage": True} if w.overage else {}),
            }
            for w in windows if not w.held
        ]
        unlimited = bool(overage_unlimited)
    entry = {
        "windows": ser_windows,
        "limited_until": limited_until,
        "updated_at": now,
        "source": source or old.get("source", ""),
    }
    if unlimited:
        entry["overage_unlimited"] = True
    if event_seen is not None:
        if event_seen:
            entry["event_seen"] = {k: float(v) for k, v in event_seen.items()}
    elif isinstance(old.get("event_seen"), dict):
        # Preserve first-observed timestamps for untimestamped rollout events
        # even across independent CLI limit errors so re-reading an unchanged
        # rollout never renews relative window resets or inferred cooldowns.
        entry["event_seen"] = old["event_seen"]
    overruled = _number(old.get("limit_overruled")) or 0
    if limited_until is not None:
        # record_limit's own time, the model that hit it and that a refusal
        # did. A limit stored without them (the Codex rollout's) carries no
        # evidence for a success to lift it on; it keeps its reading's time.
        entry.update(limit_meta or {})
        if not limit_meta and read_at is not None:
            entry[_LIMIT_READ_AT] = read_at
        if limit_meta and overruled > now:
            # Refused again after a reading said there was room: readings don't speak for this
            # limit. One a reading reports is the readings' own, so a newer one may withdraw it.
            entry["limit_firm"] = True
    elif keep_limit and (_number(old.get("limited_until")) or 0) > now:
        if windows and _reading_overrules(provider, windows, bool(unlimited), old, now, read_at):
            entry["limit_overruled"] = old["limited_until"]
        else:
            entry.update({k: old[k] for k in ("limited_until", "limit_firm", _LIMIT_READ_AT, *_LIMIT_META)
                          if k in old})
    if "limit_overruled" not in entry and overruled > now:
        entry["limit_overruled"] = old["limit_overruled"]
    if limited_until is not None or keep_limit:
        # A limit kept on one model only (note_success) is no reading's to lift.
        holds = _live_holds(old, now)
        if holds:
            entry[_HOLDS] = holds
    data[key] = entry
    _save(data)


def _limit_store_key(provider: str, *, repo_root: str | None = None,
                     env: dict[str, str] | None = None, auth: str | None = None) -> tuple[str, bool]:
    """The quota.json key a limit error on this route is stored under, and
    whether that route is a subscription (so its readings share the entry)."""
    scope = _route_scope(provider, repo_root=repo_root, env=env, auth=auth)
    if scope is not None:
        return subscription_usage.route_limit_key(provider, scope), False
    return subscription_usage.limit_key(provider), True


LIMIT_SETTLE_SECONDS = 15 * 60   # a reading this soon after a refusal may be from before it


def _reading_overrules(provider: str, windows: list[Window], unlimited: bool, old: dict, now: float,
                       read_at: float | None = None) -> bool:
    """Whether a usage reading taken at ``read_at`` (None: now) says a recorded limit error no
    longer holds: every window it reports has room, well after the refusal. Once per limit: one
    the provider repeats after that (``limit_firm``; a cap the reading doesn't show) stands
    until it ends. A limit stored without ``record_limit``'s time (the Codex rollout's own) came
    from a reading, so a reading with room withdraws it at once if it was taken after that one
    (a reading of unknown time can't say it was)."""
    at = _number(old.get(_LIMIT_AT))
    taken = now if read_at is None else read_at
    if old.get("limit_firm") or (at is not None and taken - at < LIMIT_SETTLE_SECONDS):
        return False
    limit_read = _number(old.get(_LIMIT_READ_AT))
    if limit_read is not None and (read_at is None or read_at <= limit_read):
        return False
    live = [w for w in windows if w.resets_at is None or w.resets_at > now]
    if not live or any(w.name is not None and w.used >= 100.0 for w in live):
        return False
    return effective_windows(Quota(provider, live, overage_unlimited=unlimited), now=now)[1] is None


def record_limit(provider: str, cfg: RepoConfig | None = None, *, now: float | None = None,
                 until: float | None = None, repo_root: str | None = None,
                 env: dict[str, str] | None = None, model: str | None = None, auth: str | None = None) -> float:
    """The provider just refused work on its limit: it's unavailable until
    ``until`` (when the error gave a future reset time) or for the repo's
    ``limit_cooldown_minutes`` (default 300 for Antigravity). Stored with it,
    for ``note_success`` and a later reading (``_reading_overrules``) to lift
    it early on evidence dated after it: when it was recorded and the
    ``model`` that hit it ("" or None: unknown)."""
    cur = time.time() if now is None else now
    minutes = getattr(cfg, "limit_cooldown_minutes", None) or DEFAULT_COOLDOWN_MINUTES.get(
        provider, FALLBACK_COOLDOWN_MINUTES)
    parsed_until = _number(until)
    target = parsed_until if parsed_until is not None and parsed_until > cur else cur + minutes * 60
    key, _ = _limit_store_key(provider, repo_root=repo_root, env=env, auth=auth)
    meta = {_LIMIT_AT: cur, _LIMIT_MODEL: model or None, _LIMIT_SOURCE: _REFUSAL}
    record(provider, None, limited_until=target, source=_REFUSAL, identity_key=key, limit_meta=meta)
    return target


def _live_holds(entry: dict, now: float) -> list[dict]:
    """The one-model holds ``note_success`` left in ``entry`` that still stand."""
    holds = entry.get(_HOLDS)
    if not isinstance(holds, list):
        return []
    return [h for h in holds if isinstance(h, dict) and isinstance(h.get("name"), str) and h["name"]
            and (_number(h.get("until")) or 0) > now and _number(h.get("at")) is not None]


def same_model(a: str | None, b: str | None) -> bool:
    """Whether model ids ``a`` and ``b`` name the same model: "gpt-5" is not
    "gpt-5-mini". An unknown model ("" or None) is no model's."""
    return bool(a and b) and a.strip().lower() == b.strip().lower()


def _hold_windows(entry: dict, now: float) -> list[Window]:
    return [Window(100.0, float(h["until"]), None, h["name"], held=True) for h in _live_holds(entry, now)]


def recorded_limit(provider: str, *, now: float | None = None) -> bool:
    """Whether any route of ``provider`` holds a limit ``note_success`` could
    lift: a cheap test before the turn-end hook works out the route."""
    cur = time.time() if now is None else now
    for key, e in _load().items():
        if (key == provider or key.startswith(provider + ":")) and isinstance(e, dict):
            if _refusal_at(e, cur) is not None or _live_holds(e, cur):
                return True
    return False


def _refusal_at(e: dict, now: float) -> float | None:
    """When the limit ``e`` holds was recorded, if it is a limit error's
    (``record_limit``) still in force: the only kind a success lifts. One a
    reading reported, even as an earlier build stored it (with a time but not
    its source), is the reading's to withdraw."""
    at = _number(e.get(_LIMIT_AT))
    if (_number(e.get("limited_until")) or 0) <= now or e.get(_LIMIT_SOURCE) != _REFUSAL:
        return None
    return at


def _limit_identity(e: dict) -> tuple:
    """The limit ``e`` holds, whole: two refusals stamped with the same time
    (a coarse clock) are still told apart."""
    return tuple(e.get(k) for k in ("limited_until", "limit_firm", _LIMIT_READ_AT, *_LIMIT_META))


def note_success(provider: str, *, began_at: float | None, model: str | None = None,
                 now: float | None = None, repo_root: str | None = None,
                 env: dict[str, str] | None = None, auth: str | None = None) -> bool:
    """A turn on ``provider`` that began at ``began_at`` completed without a
    provider error: positive evidence for the limit stored on the same route
    (account or route key), if the turn began after that limit was recorded.
    On ``model`` the limit was recorded for the limit is dropped; on another
    model the provider is no longer held and only the limit's model stays
    held, until the same time, as a one-model cap. ``model`` None is the
    CLI's default, which may be any model: it drops only a limit recorded on
    an unknown model too, and a limit recorded on an unknown model is lifted
    by nothing else. A hold is dropped by such a success on its own model.
    A turn begun before the limit, a turn on another route, or a limit stored
    without its evidence (one a reading reported) changes nothing. Returns
    whether anything was lifted.

    What to lift is judged on a read without the lock (most turns find
    nothing), then the store is read again under it and only the limit that
    was judged (the same limit, compared whole) is lifted: one another agent
    recorded since is kept, even at the same time."""
    if began_at is None:
        return False
    cur = time.time() if now is None else now
    key, _ = _limit_store_key(provider, repo_root=repo_root, env=env, auth=auth)
    e = _load().get(key)
    if not isinstance(e, dict):
        return False
    changed, judged = _apply_success(e, began_at, model, cur)
    if not changed:
        return False
    with _store_lock():
        data = _load()
        e = data.get(key)
        if not isinstance(e, dict):
            return False
        changed, _ = _apply_success(e, began_at, model, cur, only=judged)
        if not changed:
            return False
        _save(data)
    return True


def _apply_success(e: dict, began_at: float, model: str | None, now: float, *,
                   only: tuple | None | bool = True) -> tuple[bool, tuple | None]:
    """``note_success``'s change to the stored entry ``e``, made in place.
    ``only``: True lifts whichever limit ``e`` holds; a ``_limit_identity``,
    only that limit; None, no limit (holds only). Returns whether ``e``
    changed and the identity of the limit it lifted (None: none). Models
    are compared by id (``same_model``), not as a cap name."""
    lifted = None
    holds = _live_holds(e, now)
    until = _number(e.get("limited_until"))
    at = _refusal_at(e, now)
    identity = _limit_identity(e)
    if until is not None and at is not None and began_at > at and (only is True or only == identity):
        limit_model = e.get(_LIMIT_MODEL) if isinstance(e.get(_LIMIT_MODEL), str) else None
        if not limit_model or not model:
            # The CLI's default model may be any model: only the default's own
            # success lifts a limit it hit, and its success says nothing of a
            # named model's.
            lift, hold = not limit_model and not model, False
        else:
            lift = True
            hold = not same_model(limit_model, model)
        if lift:
            if hold:
                holds.append({"name": limit_model, "until": until, "at": at})
            e["limited_until"] = None
            for k in (*_LIMIT_META, "limit_firm", _LIMIT_READ_AT):
                e.pop(k, None)
            lifted = identity
    kept = [h for h in holds if not (began_at > float(h["at"]) and same_model(h["name"], model))]
    changed = lifted is not None or len(kept) != len(holds)
    if changed:
        if kept:
            e[_HOLDS] = kept
        else:
            e.pop(_HOLDS, None)
    return changed, lifted


def _from_entry(provider: str, e: dict) -> Quota:
    windows = [Window(float(w["used"]), _number(w.get("resets_at")), w.get("minutes"),
                      w.get("name") if isinstance(w.get("name"), str) else None,
                      bool(w.get("overage")), observed_at=_number(w.get("observed_at")) or 0.0)
               for w in e.get("windows", []) if isinstance(w, dict) and _number(w.get("used")) is not None]
    return Quota(provider, windows, _number(e.get("limited_until")),
                 _number(e.get("updated_at")) or 0.0, str(e.get("source") or ""),
                 bool(e.get("overage_unlimited")))


def _route_limit_only(provider: str, data: dict, now: float, *, route: str | None = None) -> Quota | None:
    entry = data.get(subscription_usage.route_limit_key(provider, route))
    if not isinstance(entry, dict):
        return None
    until = _number(entry.get("limited_until"))
    if until is not None and until <= now:
        until = None
    holds = _hold_windows(entry, now)
    if until is None and not holds:
        return None
    return Quota(provider, holds, until, _number(entry.get("updated_at")) or 0.0,
                 str(entry.get("source") or "limit error"))


def _live(provider: str, q: Quota, now: float) -> Quota:
    """``q`` with the windows past their reset, or too old to trust, dropped."""
    live = []
    stale_claude = provider == "claude" and now - q.updated_at > CLAUDE_FRESH_SECONDS
    for w in q.windows:
        if w.resets_at:  # 0 or missing: unknown, so only its age counts
            if w.resets_at <= now:
                if w.overage and w.name is None and not stale_claude:
                    q.overage_reset = True
                continue
        elif now - q.updated_at > CLAUDE_FRESH_SECONDS:
            continue
        if stale_claude and not w.held:
            continue
        live.append(w)
    q.windows = live
    return q


@_forecast_cached
def get(provider: str, *, identity_key: str | None = None, now: float | None = None,
        repo_root: str | None = None, env: dict[str, str] | None = None, auth: str | None = None) -> Quota | None:
    """What's known about ``provider`` at ``now`` (default the clock):
    windows past their reset dropped, an expired limit cleared. None when
    nothing current is known. ``identity_key`` keeps a read/modify/write on
    its captured subscription."""
    now = time.time() if now is None else now
    if identity_key is None:
        scope = _route_scope(provider, repo_root=repo_root, env=env, auth=auth)
        if scope is not None:
            return _route_limit_only(provider, _read_data(), now, route=scope)
    if provider == "codex":
        memo = _forecast_reads.get()
        if memo is None or "codex refreshed" not in memo:
            _refresh_codex_lazily()
            if memo is not None:
                memo["codex refreshed"] = True
    key = identity_key if identity_key is not None else subscription_usage.cache_key(provider)
    data = _read_data()
    if not key:
        return _route_limit_only(provider, data, now)
    entry = data.get(key)
    if not isinstance(entry, dict):
        return None
    q = _live(provider, _from_entry(provider, entry), now)
    q.windows += _hold_windows(entry, now)   # a recorded limit, not a reading: it doesn't go stale
    if q.limited_until is not None and q.limited_until <= now:
        q.limited_until = None
    return q if q.windows or q.limited_until else None


def native_down(repo_root: str | None, profile=None) -> bool:
    """A native profile is down when its own local server isn't answering, the
    provider as a whole only when none of its local servers is: the built-in
    Ollama profiles are always listed, running or not."""
    from dataclasses import replace

    from brindle.native import runner, serve

    if profile is None:
        servers = serve.local_servers(repo_root)
        return bool(servers) and not any(serve.reachable(s) for s in servers)
    base = profile.base_url or ""
    try:
        if not serve.is_local(base, strict=True):
            return False    # hosted: nothing here to probe
        # Only the address is needed; a key may be stored rather than in this process's environment.
        endpoint = runner.endpoint_for(replace(profile, api_key_env=None))
    except ValueError:
        return True
    return not serve.reachable(serve.Server(serve._host(endpoint.base_url), [endpoint.model]))


def _key_billed(provider: str, *, auth: str | None = None) -> bool:
    """Claude runs on an API key (per token), so a subscription window the
    status line once recorded doesn't apply."""
    if provider != "claude" or auth == "subscription":
        return False
    from brindle import claude_auth

    return claude_auth.claude_credential(auth=auth).keyed


def _managed_for(repo_root: str | None):
    if not repo_root:
        return None
    from brindle.pro import managed_models

    try:
        return managed_models.current(repo_root)
    except Exception:  # noqa: BLE001 - unreadable policy never crashes quota reads
        return None


def _route_var_active(var: str, value: str | None) -> bool:
    val = (value or "").strip()
    if not val:
        return False
    if var.startswith("CLAUDE_CODE_USE_") and val.lower() in ("0", "false"):
        return False
    return True


def _effective_route_env(provider: str, repo_root: str | None = None,
                         env: dict[str, str] | None = None) -> dict[str, str]:
    """Non-secret route variables a launch of ``provider`` receives, following
    ``agents.agent_env`` precedence and honoring explicit empty values (such as
    ``connections._selectors`` blanks that clear an inherited/stored cloud route)."""
    out: dict[str, str] = {}
    if provider == "claude":
        from brindle import claude_auth, company_identity, company_login

        if claude_auth.claude_org_managed():
            return out
        try:
            enforced = company_identity.enforced_route_env()
        except Exception:  # noqa: BLE001
            enforced = None
        managed_env: dict[str, str] = {}
        if (m := _managed_for(repo_root)) is not None:
            from brindle.pro import managed_models

            managed_env = managed_models.agent_env(m, "claude")
        keys = (*_CLAUDE_NON_SUBSCRIPTION_VARS, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        if enforced is not None:
            # Under an enforced Enterprise route, inherited pickers and profile
            # overrides that pick another account are stripped; managed_env and
            # enforced decide the route.
            if env:
                for var in keys:
                    if var in env and company_identity.profile_may_set(var):
                        out[var] = env[var]
            for var in keys:
                if var in managed_env:
                    out[var] = managed_env[var]
            for var in keys:
                if var in enforced:
                    out[var] = enforced[var]
        else:
            # Lowest to highest, matching agents.agent_env:
            # inherited process env < company stored_env < profile/connection env < managed_env.
            for var in _CLAUDE_NON_SUBSCRIPTION_VARS:
                if var in os.environ:
                    out[var] = os.environ[var]
            try:
                company = company_login.stored_env()
            except Exception:  # noqa: BLE001
                company = {}
            for var in keys:
                if var in company:
                    out[var] = company[var]
            if env:
                for var in keys:
                    if var in env:
                        out[var] = env[var]
            for var in keys:
                if var in managed_env:
                    out[var] = managed_env[var]
    elif provider == "codex":
        # Inherited process env < profile/connection env < org managed_env.
        if "OPENAI_BASE_URL" in os.environ:
            out["OPENAI_BASE_URL"] = os.environ["OPENAI_BASE_URL"]
        if env and "OPENAI_BASE_URL" in env:
            out["OPENAI_BASE_URL"] = env["OPENAI_BASE_URL"]
        if (m := _managed_for(repo_root)) is not None:
            from brindle.pro import managed_models

            managed_env = managed_models.agent_env(m, "codex")
            if "OPENAI_BASE_URL" in managed_env:
                out["OPENAI_BASE_URL"] = managed_env["OPENAI_BASE_URL"]
    return out


@_forecast_cached
def _route_scope(provider: str, *, repo_root: str | None = None,
                 env: dict[str, str] | None = None, auth: str | None = None) -> str | None:
    """Secret-free fingerprint for a non-subscription corporate route (API key,
    cloud, org-managed, gateway), or None when ``provider`` uses a subscription
    route. Never reads Codex auth/token files."""
    parts: list[str] = []
    if _key_billed(provider, auth=auth):
        parts.append("key")
    route = _effective_route_env(provider, repo_root, env)
    if provider == "claude":
        from brindle import claude_auth

        org_managed = claude_auth.claude_org_managed()
        if org_managed:
            parts.append(f"org-managed:{org_managed}")
        for var in _CLAUDE_NON_SUBSCRIPTION_VARS:
            if _route_var_active(var, route.get(var)):
                parts.append(f"{var}={route[var].strip()}")
        for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            if _route_var_active(var, route.get(var)):
                parts.append(f"env:{var}")
    elif provider == "codex":
        if _route_var_active("OPENAI_BASE_URL", route.get("OPENAI_BASE_URL")):
            parts.append(f"OPENAI_BASE_URL={route['OPENAI_BASE_URL'].strip()}")
        if (m := _managed_for(repo_root)) is not None:
            from brindle.pro import managed_models

            if managed_models.has_org_key(m, "codex"):
                parts.append(f"org-key:{m.org_id}")
    if not parts:
        return None
    return hashlib.sha256("\0".join(sorted(parts)).encode()).hexdigest()[:16]


def _non_subscription_route(provider: str, *, repo_root: str | None = None,
                            env: dict[str, str] | None = None, auth: str | None = None) -> bool:
    """Whether ``provider`` runs on a route without personal subscription
    windows (API key, token, Bedrock/Vertex/Foundry, corporate gateway, or
    org-managed settings). Never reads Codex auth/token files."""
    return _route_scope(provider, repo_root=repo_root, env=env, auth=auth) is not None


def claude_usage_scope() -> str | None:
    """The opaque cache identity for the active Claude subscription."""
    key = subscription_usage.cache_key("claude")
    if key is None or _non_subscription_route("claude"):
        return None
    return key


def effective_windows(q: Quota, *, now: float | None = None) -> tuple[list[Window], float | None, bool]:
    """Evaluate plan availability keeping included allowance and optional paid
    overage separate. Returns ``(serving_windows, limited_until, has_overage_buffer)``.

    Work can run while either the included allowance has room OR optional paid
    overage (``overage=True`` / ``overage_unlimited=True`` / reset overage) has
    room. When both are exhausted, the cutoff lifts at the earliest reset that
    restores either allowance. Once either allowance expires (resets), the other
    exhausted allowance does not hold work back on its own."""
    all_plan = [w for w in q.windows if w.name is None]
    plan = [w for w in all_plan if now is None or w.resets_at is None or w.resets_at > now]
    included = [w for w in plan if not w.overage]
    overage = [w for w in plan if w.overage]
    overage_reset = q.overage_reset or (
        now is not None and any(w.overage and w.resets_at is not None and w.resets_at <= now for w in all_plan)
    )
    if not included:
        # Optional overage windows alone only remain after included windows reset.
        return [], None, q.overage_unlimited or overage_reset
    included_full = [w for w in included if w.used >= 100.0]
    if not included_full:
        has_buffer = (q.overage_unlimited or overage_reset
                      or (bool(overage) and all(w.used < 100.0 for w in overage)))
        return included, None, has_buffer
    if q.overage_unlimited:
        return [], None, True
    if overage:
        overage_full = [w for w in overage if w.used >= 100.0]
        if not overage_full:
            return overage, None, False
        if overage_reset:
            return [], None, True
        inc_resets = [w.resets_at for w in included_full if w.resets_at is not None]
        ov_resets = [w.resets_at for w in overage_full if w.resets_at is not None]
        candidates = [r for r in (max(inc_resets) if inc_resets else None,
                                  max(ov_resets) if ov_resets else None) if r is not None]
        return overage_full, (min(candidates) if candidates else None), False
    if overage_reset:
        return [], None, True
    inc_resets = [w.resets_at for w in included_full if w.resets_at is not None]
    return included_full, (max(inc_resets) if inc_resets else None), False


def known_headroom(provider: str, cfg: RepoConfig | None = None, repo_root: str | None = None,
                   *, now: float | None = None, env: dict[str, str] | None = None) -> float | None:
    """Percent of ``provider``'s allowance left when known: 100 minus its
    fullest serving plan window, 0 while limited, or None when usage is unknown."""
    if provider == "native":
        return 0.0 if native_down(repo_root) else 100.0
    cur = time.time() if now is None else now
    q = get(provider, now=cur, repo_root=repo_root, env=env)
    if q is None:
        return None
    if q.limited_until and q.limited_until > cur:
        return 0.0
    if _non_subscription_route(provider, repo_root=repo_root, env=env):
        return None
    serving, plan_limited, _ = effective_windows(q, now=cur)
    if plan_limited is not None:
        return 0.0
    w = max(serving, key=lambda w: w.used, default=None)
    return None if w is None else max(0.0, 100.0 - w.used)


def headroom(provider: str, cfg: RepoConfig | None = None, repo_root: str | None = None,
             *, env: dict[str, str] | None = None) -> float:
    """Percent of the provider's allowance left: 100 minus its fullest window,
    0 while it's limited. 100 when nothing is known."""
    room = known_headroom(provider, cfg, repo_root, env=env)
    return 100.0 if room is None else room


def status(provider: str, repo_root: str | None = None, *, now: float | None = None,
           env: dict[str, str] | None = None) -> str:
    """``"limited"``, ``"ok"``, or ``"unknown"`` for ``provider``'s usage."""
    if provider == "native":
        return "limited" if native_down(repo_root) else "ok"
    cur = time.time() if now is None else now
    q = get(provider, now=cur, repo_root=repo_root, env=env)
    if q is None:
        return "unknown"
    if q.limited_until and q.limited_until > cur:
        return "limited"
    if _non_subscription_route(provider, repo_root=repo_root, env=env):
        return "unknown"
    serving, plan_limited, _ = effective_windows(q, now=cur)
    if plan_limited is not None or any(w.used >= 100.0 for w in serving):
        return "limited"
    return "ok" if serving else "unknown"


def window_name(minutes: int | None) -> str:
    return {300: "5-hour", 1440: "daily", 10080: "weekly", 43200: "monthly"}.get(
        minutes or 0, f"{minutes}-minute" if minutes else "usage")


def window_short(minutes: int | None) -> str:
    return {300: "5h", 1440: "1d", 10080: "wk", 43200: "mo"}.get(
        minutes or 0, f"{minutes}m" if minutes else "use")


def left_by_window(provider: str, *, repo_root: str | None = None,
                   env: dict[str, str] | None = None) -> list[tuple[str, int]]:
    """``(window, percent left)`` for each live window, shortest first and
    one-model caps last: ``[("5h", 64), ("wk", 91), ("Fable", 89)]``. Empty
    while limited, billed per token, or when nothing current is known."""
    if provider == "native" or _non_subscription_route(provider, repo_root=repo_root, env=env):
        return []
    q = get(provider, repo_root=repo_root, env=env)
    if q is None or q.limited_until:
        return []
    ordered = sorted(q.windows, key=lambda w: (w.name is not None, w.minutes or 0, w.name or ""))
    return [(w.name or window_short(w.minutes), int(round(max(0.0, 100.0 - w.used)))) for w in ordered]


def fullest(q: Quota, *, now: float | None = None) -> Window | None:
    """The serving plan window nearest its limit; a one-model cap (``name``)
    doesn't hold up the plan's other models, and optional overage is evaluated
    against the included allowance."""
    serving, _, _ = effective_windows(q, now=now)
    return max(serving, key=lambda w: w.used, default=None)


def clock(ts: float) -> str:
    """The local time of day, such as "9:05am" (Windows' strftime has no ``%-I``)."""
    return time.strftime("%I:%M%p", time.localtime(ts)).lstrip("0").lower()


def _when(ts: float) -> str:
    t = time.localtime(ts)
    return clock(ts) if time.strftime("%F", t) == time.strftime("%F") else f"{time.strftime('%a', t)} {clock(ts)}"


def note(provider: str, repo_root: str | None = None) -> str | None:
    """A one-line status such as "Codex at 82% of its weekly limit, resets
    Thu 9:00am", or None when there's nothing to say."""
    name = NAMES.get(provider, provider)
    if provider == "native":
        return "local model server not answering" if native_down(repo_root) else None
    q = get(provider, repo_root=repo_root)
    if q is not None and q.limited_until:
        return f"{name} limit reached, available again {_when(q.limited_until)}"
    if _key_billed(provider):
        return f"{name} is pay per token (API key), no subscription window"
    if _non_subscription_route(provider, repo_root=repo_root) or q is None:
        return None
    w = fullest(q)
    if w is None:
        return None
    resets = f", resets {_when(w.resets_at)}" if w.resets_at else ""
    return f"{name} at {w.used:.0f}% of its {window_name(w.minutes)} limit{resets}"


def notes(repo_root: str | None = None, *, native: bool = True) -> list[str]:
    """``note`` for every provider with data. ``native=False`` skips the
    local model server probe (for callers that must not block)."""
    return [n for p in PROVIDERS if native or p != "native" if (n := note(p, repo_root))]


# -- Claude: the status line data -------------------------------------------------------


def _claude_status_window(name: str, data: dict, now: float) -> Window | None:
    used = _percent_from_dict(data)
    if used is None:
        return None
    minutes_raw = _number(data.get("window_minutes"))
    key = name.strip().lower()
    if key in CLAUDE_PLAN_WINDOWS:
        minutes = int(minutes_raw) if minutes_raw and minutes_raw > 0 else CLAUDE_PLAN_WINDOWS[key]
        return Window(used, _reset_from_dict(data, now), minutes, None)
    for prefix, default_min in _CLAUDE_MODEL_WINDOW_PREFIXES:
        if key.startswith(prefix) and len(key) > len(prefix):
            scope = key[len(prefix):].replace("_", " ").strip()
            cap_name = None if scope in _CLAUDE_PLAN_SCOPES else scope.title()
            minutes = int(minutes_raw) if minutes_raw and minutes_raw > 0 else default_min
            return Window(used, _reset_from_dict(data, now), minutes, cap_name)
    return None


def _parse_claude_extra_usage(extra: dict, now: float) -> tuple[bool, Window | None, bool]:
    """Return ``(enabled, spend_window, unlimited)`` for a Claude ``extra_usage`` block."""
    enabled = bool(extra.get("is_enabled") if "is_enabled" in extra else extra.get("enabled", True))
    if not enabled:
        return False, None, False
    used = _percent_from_dict(extra)
    if used is not None:
        minutes_raw = _number(extra.get("window_minutes"))
        minutes = int(minutes_raw) if minutes_raw and minutes_raw > 0 else 43200
        return True, Window(used, _reset_from_dict(extra, now), minutes, None), False
    limit_keys = ("monthly_limit", "credit_limit", "limit_credits", "limit_usd", "spend_limit", "limit")
    unlimited = bool(extra.get("unlimited")) or (
        any(k in extra for k in limit_keys) and all(extra.get(k) is None for k in limit_keys if k in extra)
    )
    return True, None, unlimited


def record_claude(status: dict) -> bool:
    """Keep the plan usage Claude Code gives its status line (Claude.ai
    subscriptions and Enterprise/Team accounts). True when it carried any."""
    who = subscription_usage.identity()
    bound = os.environ.get(subscription_usage.STATUS_IDENTITY)
    if who is None or (bound and bound != who):
        return False
    # The pane has already stripped the parent's personal keys. A key present
    # here belongs to the actual status process and must still be respected.
    auth = None
    if bound and os.environ.get(subscription_usage.STATUS_AUTH) == "subscription":
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            return False
        auth = "subscription"
    if _non_subscription_route("claude", auth=auth):
        return False
    key = subscription_usage.cache_key("claude", who=who)
    limits = status.get("rate_limits")
    extra_raw = (limits.get("extra_usage") if isinstance(limits, dict) else None) or status.get("extra_usage")
    if not isinstance(limits, dict) and not isinstance(extra_raw, dict):
        return False
    now = time.time()
    extra_enabled, extra_win, extra_unlimited = (
        _parse_claude_extra_usage(extra_raw, now) if isinstance(extra_raw, dict) else (False, None, False)
    )
    plan_windows: list[Window] = []
    cap_windows: list[Window] = []
    if isinstance(limits, dict):
        for name, w in limits.items():
            if not isinstance(name, str) or name == "extra_usage" or not isinstance(w, dict):
                continue
            parsed = _claude_status_window(name, w, now)
            if parsed is None:
                continue
            (cap_windows if parsed.name else plan_windows).append(parsed)
    overage_unlimited = bool(extra_enabled and extra_unlimited)
    if extra_win is not None:
        # Optional paid overage alongside included plan windows; when no included
        # windows were reported, extra_usage is the sole spend allowance.
        extra_win.overage = bool(plan_windows)
        plan_windows.append(extra_win)
    windows = plan_windows + cap_windows
    if not windows and not overage_unlimited:
        return False
    # Preserve one-model caps from ``claude /usage`` that the status line didn't supply.
    old = get("claude", identity_key=key)
    seen_caps = {w.name for w in cap_windows}
    windows += [w for w in (old.windows if old else []) if w.name and w.name not in seen_caps]
    record("claude", windows, source="status line", keep_limit=True, identity_key=key,
           overage_unlimited=overage_unlimited)
    return True


# -- Claude: ``claude -p /usage`` -------------------------------------------------------

CLAUDE_USAGE_REFRESH_SECONDS = 30 * 60
CLAUDE_USAGE_TIMEOUT = 30
_USAGE_HEADER = re.compile(
    r"^\s*(?:"
    r"Current\s+(session|day|week|month|spend)"
    r"|(Extra\s+usage|Monthly\s+spend|Current\s+spend|Spend\s+limit"
    r"|Organization\s+(?:limit|usage|spend)|Org\s+(?:limit|usage|spend)"
    r"|Team\s+(?:limit|usage|spend)|Workspace\s+(?:limit|usage|spend)|Seat\s+(?:limit|usage|spend)"
    r"|Daily|Weekly|Monthly)"
    r")(?:\s*\(([^)]+)\))?\s*(?::\s*(.*))?$",
    re.I,
)
_PCT_USED = re.compile(r"(\d+(?:\.\d+)?)%\s*used", re.I)
_PCT_LEFT = re.compile(r"(\d+(?:\.\d+)?)%\s*(?:left|remaining)", re.I)
_SPEND_RATIO = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(?:/|of)\s*\$\s*([\d,]+(?:\.\d+)?)", re.I)
_RESETS_CLAUSE = re.compile(r"(?:[·,\-]\s*|\b)resets?\s+(?:at\s+)?(.+?)(?:\s*\(([^)]+)\))?\s*$", re.I)
_claude_usage_at = 0.0
_claude_usage_identity: str | None = None
# Every sidebar asks; this file's mtime is when any process of this brindle
# home last did, so N sidebars start one claude CLI per refresh, not N.
CLAUDE_USAGE_STAMP = "claude-usage.stamp"


def _reset_time(text: str, zone: str | None, now: float) -> float | None:
    """"Oct 12 at 6:10pm" / "Dec 1" / "6:10pm" / ISO-8601 in ``zone`` (else local time) as epoch seconds."""
    ts = _timestamp(text)
    if ts is not None:
        return ts
    try:
        tz = ZoneInfo(zone.strip()) if zone and zone.strip() else None
    except (ZoneInfoNotFoundError, ValueError):
        tz = None
    today = datetime.fromtimestamp(now, tz)
    cleaned = re.sub(r"\s+", " ", text.strip().replace(",", "")).replace(" at ", " ").upper()
    for fmt in ("%b %d %Y %I:%M%p", "%b %d %Y %I%p", "%b %d %Y",
                "%b %d %I:%M%p", "%b %d %I%p", "%b %d", "%I:%M%p", "%I%p"):
        try:
            t = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if "%Y" in fmt:
            t = t.replace(tzinfo=tz)
        elif "%b" in fmt:
            t = t.replace(year=today.year, tzinfo=tz)
            if t.timestamp() < now - 86400:      # "Jan 2" read in late December
                t = t.replace(year=today.year + 1)
        else:
            t = today.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
            if t.timestamp() < now:
                t += timedelta(days=1)
        return t.timestamp()
    return None


def _claude_span_minutes(current_span: str | None, label: str | None) -> int | None:
    if current_span:
        return {"session": 300, "day": 1440, "week": 10080, "month": 43200, "spend": 43200}.get(current_span.lower())
    low = (label or "").lower()
    if "daily" in low:
        return 1440
    if "weekly" in low:
        return 10080
    if any(w in low for w in ("month", "spend", "extra")):
        return 43200
    return 10080


def _parse_usage_percent(body: str) -> float | None:
    m = _PCT_USED.search(body)
    if m:
        return float(m.group(1))
    m = _PCT_LEFT.search(body)
    if m:
        return max(0.0, 100.0 - float(m.group(1)))
    m = _SPEND_RATIO.search(body)
    if m:
        used = _num_or_str(m.group(1))
        lim = _num_or_str(m.group(2))
        if used is not None and lim is not None and used >= 0 and lim > 0:
            return max(0.0, (used / lim) * 100.0)
    return None


def _parse_reset_clause(body: str, now: float) -> float | None:
    m = _RESETS_CLAUSE.search(body)
    if not m:
        return None
    return _reset_time(m.group(1), m.group(2), now)


_UNLIMITED_USAGE_RE = re.compile(r"(?:/|of|:|\b)\s*unlimited\b|\bno\s+(?:spend\s+)?limit\b", re.I)
_USAGE_UNAVAILABLE_RE = re.compile(
    r"\b403\b|\bforbidden\b|not\s+(?:available|supported|enabled)"
    r"|usage\s+(?:endpoint|data|info|tracking|limits?)\s+(?:is\s+|are\s+)?(?:unavailable|disabled|not\s+available)"
    r"|permission\s+denied|access\s+denied|unauthorized",
    re.I,
)
_UNBOUNDED_USAGE_RE = re.compile(
    r"(?:extra\s+usage|monthly\s+spend|current\s+spend|spend\s+limit|organization\s+(?:usage|spend|limit))"
    r"|(?:\$\s*[\d,]+(?:\.\d+)?\s*spent\b)",
    re.I,
)


def _parse_claude_usage_full(text: str, now: float | None = None) -> tuple[list[Window], bool]:
    """Parse ``claude /usage`` into ``(windows, overage_unlimited)``.

    ``Extra usage`` is tagged ``overage=True`` when included plan windows are
    also present (so it shares the same included-vs-overage availability model
    as status-line ingestion), and ``overage=False`` when it is the sole
    allowance.
    """
    now = time.time() if now is None else now
    lines = text.splitlines()
    parsed: list[tuple[Window, bool]] = []
    overage_unlimited = False
    i = 0
    while i < len(lines):
        m = _USAGE_HEADER.match(lines[i])
        if not m:
            i += 1
            continue
        cur_span, named_label, scope, rest = m.groups()
        is_extra = bool(named_label and named_label.strip().lower() == "extra usage")
        minutes = _claude_span_minutes(cur_span, named_label)
        cap_name = None if (scope is None or scope.strip().lower() in _CLAUDE_PLAN_SCOPES) else scope.strip()
        body = (rest or "").strip()
        j = i + 1
        if not body:
            # Multi-line block layout: header line, then progress/value line, optional Resets line.
            block_parts: list[str] = []
            while j < len(lines) and len(block_parts) < 2:
                nxt = lines[j].strip()
                if not nxt or _USAGE_HEADER.match(lines[j]):
                    break
                block_parts.append(nxt)
                j += 1
            body = " · ".join(block_parts)
        used = _parse_usage_percent(body)
        if used is not None:
            resets_at = _parse_reset_clause(body, now)
            if resets_at is None and j < len(lines) and re.match(r"^\s*resets?\b", lines[j], re.I):
                resets_at = _parse_reset_clause(lines[j], now)
                j += 1
            parsed.append((Window(used, resets_at, minutes, cap_name), is_extra))
        elif is_extra and _UNLIMITED_USAGE_RE.search(body):
            overage_unlimited = True
        i = j
    has_included = any(w.name is None and not is_extra for w, is_extra in parsed)
    windows: list[Window] = []
    for w, is_extra in parsed:
        if is_extra and w.name is None and has_included:
            w.overage = True
        windows.append(w)
    return windows, overage_unlimited


def parse_claude_usage(text: str, now: float | None = None) -> list[Window]:
    """The windows in ``claude /usage``'s answer, including corporate org,
    monthly, and spend-based lines::

        Current session: 36% used · resets Oct 12 at 6:10pm (America/New_York)
        Current week (all models): 9% used · resets Oct 19 at 1pm (America/New_York)
        Current week (organization): 85% used · resets Nov 23 at 9am (UTC)
        Extra usage: $150.00 / $200.00 spent · resets Dec 1 (UTC)
        Current week (Fable): 11% used · resets Oct 19 at 1pm (America/New_York)
    """
    return _parse_claude_usage_full(text, now)[0]


def _usage_unavailable_response(returncode: int, stdout: str, stderr: str) -> bool:
    """Whether ``claude -p /usage`` returned a confirmed unavailable or
    unusable usage response (403/forbidden/unsupported, or an unbounded/empty
    usage block on exit 0) rather than a transient CLI or network failure."""
    combined = f"{stdout}\n{stderr}".strip()
    if not combined:
        return False
    if _USAGE_UNAVAILABLE_RE.search(combined):
        return True
    if returncode != 0:
        return False
    return bool(_UNBOUNDED_USAGE_RE.search(stdout)
                or any(_USAGE_HEADER.match(ln) for ln in stdout.splitlines()))


# -- real CLI limit-error detection -----------------------------------------------------

_LIMIT_ERROR_RE = re.compile(
    r"you'?ve hit your (?:[\w\s-]{0,30} )?limit"
    r"|hit (?:your |the )?(?:[\w\s-]{0,20} )?(?:usage|spend(?:ing)?|quota|monthly|weekly|daily|session|organization|org|workspace|team) limit"
    r"|(?:usage|quota|spend(?:ing)?|extra usage|organization|org|workspace|team|monthly|weekly|daily|session) (?:limit|cap|control) (?:reached|exceeded|hit|exhausted)"
    r"|quota (?:exceeded|exhausted)"
    r"|\b(?:resource_exhausted|spend_control_reached|spend_limit_reached|usage_limit_reached|quota_exceeded)\b"
    r"|out of (?:usage|quota|credits)|credits? exhausted",
    re.I,
)
_LIMIT_RESET_RE = re.compile(r"resets?\s+(?:at\s+)?([^\n·()]+?)(?:\s*\(([^)]+)\))?(?:\s*[·.,]|$)", re.I)


def is_limit_error(text: str | None) -> bool:
    """Whether ``text`` reports an actual usage, quota, or spend limit cutoff
    (not a plain transient 429 or an auth/billing credential failure)."""
    return bool(text and _LIMIT_ERROR_RE.search(text))


def parse_limit_reset(text: str | None, now: float | None = None) -> float | None:
    """Extract a reset timestamp from a CLI limit error message, or None."""
    if not text:
        return None
    m = _LIMIT_RESET_RE.search(text)
    if not m:
        return None
    return _reset_time(m.group(1), m.group(2), time.time() if now is None else now)


def _claim_usage_refresh(force: bool, key: str, *, stamp_name: str = CLAUDE_USAGE_STAMP) -> float | None:
    """Claim this refresh for this process: under a lock that every process
    of this brindle home takes, the shared stamp is read and, when a refresh
    is due (or ``force``), set to now before the lock is let go, so two
    sidebars looking at once can't both find it due. None when this process
    asks; otherwise when the other one did. A stamp that can't be used at
    all (an unwritable home) claims nothing: this process asks."""
    stamp = brindle_home() / (stamp_name + "." + key.split(":", 1)[1])
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with open(stamp.with_name(stamp.name + ".lock"), "a") as lock:
            filelock.acquire(lock)
            try:
                asked = stamp.stat().st_mtime
            except FileNotFoundError:
                asked = 0.0
            if not force and time.time() - asked < CLAUDE_USAGE_REFRESH_SECONDS:
                return asked
            stamp.touch()
            os.utime(stamp)
    except OSError:
        pass
    return None


def refresh_claude_usage(*, force: bool = False, expected_identity: str | None = None) -> bool:
    """Ask ``claude -p /usage`` (Claude Code reads the plan's usage itself;
    brindle never touches its credentials) at most every
    ``CLAUDE_USAGE_REFRESH_SECONDS``. True when it recorded windows."""
    global _claude_usage_at, _claude_usage_identity
    import subprocess

    from brindle import provider_homes, spawn
    from brindle.providers import claude_binary

    key = claude_usage_scope()
    if key is None or (expected_identity is not None and key != expected_identity):
        return False
    if not force:
        current = get("claude", identity_key=key)
        if current and current.source == "status line" and time.time() - current.updated_at <= CLAUDE_FRESH_SECONDS:
            return False
    if not force and key == _claude_usage_identity and time.time() - _claude_usage_at < CLAUDE_USAGE_REFRESH_SECONDS:
        return False
    asked = _claim_usage_refresh(force, key)
    _claude_usage_identity = key
    if asked is not None:
        _claude_usage_at = asked     # another process asked: its answer is in the shared record
        return False
    _claude_usage_at = time.time()
    if _non_subscription_route("claude"):
        return False
    try:
        # No MCP servers: the answer needs none, and each would be one more
        # process started (and inspected) every few minutes. ``reap``: nothing
        # the CLI leaves in its process group outlives the answer.
        proc = spawn.read([claude_binary(), "-p", "--strict-mcp-config", "/usage"],
                          env={**os.environ, **provider_homes.launch_env("claude")},
                          timeout=CLAUDE_USAGE_TIMEOUT, cwd=str(brindle_home()), reap=True)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if subscription_usage.cache_key("claude") != key:
        return False
    windows, overage_unlimited = _parse_claude_usage_full(proc.stdout) if proc.returncode == 0 else ([], False)
    if not windows and not overage_unlimited:
        if _usage_unavailable_response(proc.returncode, proc.stdout, proc.stderr):
            # Confirmed 403 or unusable usage response: clear superseded cached
            # windows so stale percentages cannot drive failover, while keeping
            # any independently recorded real CLI limit error.
            record("claude", [], source="claude /usage unavailable", keep_limit=True, identity_key=key)
        return False
    record("claude", windows, source="claude /usage", keep_limit=True, identity_key=key,
           overage_unlimited=overage_unlimited)
    return True


# -- Antigravity: ``agy usage --output-format json`` --------------------------------------

ANTIGRAVITY_USAGE_STAMP = "antigravity-usage.stamp"
_antigravity_usage_at = 0.0


def parse_antigravity_usage(text: str) -> list[Window]:
    """``agy usage`` returns command.data.groups[].buckets[].

    Each model group has its own caps, so retain the group and window in
    the name rather than presenting any one group's limit as plan-wide.
    """
    try:
        body = json.loads(text)
    except ValueError:
        return []
    if not isinstance(body, dict) or body.get("status") != "SUCCESS":
        return []
    command = body.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return []
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []
    windows = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            remaining = _number(bucket.get("remaining_fraction"))
            span = bucket.get("window")
            minutes = {"5h": 300, "weekly": 10080}.get(span) if isinstance(span, str) else None
            if remaining is None or not 0 <= remaining <= 1 or minutes is None:
                continue
            resets = None
            if isinstance(bucket.get("reset_time"), str):
                try:
                    reset = datetime.fromisoformat(bucket["reset_time"].replace("Z", "+00:00"))
                    if reset.tzinfo is not None:
                        resets = reset.timestamp()
                except (ValueError, OverflowError, OSError):
                    pass
            windows.append(Window((1 - remaining) * 100, resets, minutes,
                                  f"{group['name']} {window_short(minutes)}"))
    return windows


def refresh_antigravity_usage(*, force: bool = False) -> bool:
    """Ask agy's read-only usage subcommand on the same cadence as Claude's.

    Never print mode (``-p /usage``): when its silent sign-in fails, offline
    included, agy starts a browser sign-in and waits for it. The subcommand only
    says so. agy handles its own login; no auth files or backend calls belong here.
    spawn.read bounds the run and reaps its language server process group.
    """
    global _antigravity_usage_at
    import subprocess

    from brindle import antigravity, spawn

    if not force and time.time() - _antigravity_usage_at < CLAUDE_USAGE_REFRESH_SECONDS:
        return False
    asked = _claim_usage_refresh(force, "antigravity:default", stamp_name=ANTIGRAVITY_USAGE_STAMP)
    _antigravity_usage_at = asked if asked is not None else time.time()
    if asked is not None:
        return False
    try:
        proc = spawn.read([antigravity.binary(), "usage", "--output-format", "json"],
                          timeout=CLAUDE_USAGE_TIMEOUT, cwd=str(brindle_home()), reap=True)
    except (OSError, subprocess.TimeoutExpired):
        return False
    windows = parse_antigravity_usage(proc.stdout) if proc.returncode == 0 else []
    if not windows:
        return False
    record("antigravity", windows, source="agy /usage", keep_limit=True)
    return True


# -- Codex: rate limits in the session rollouts ------------------------------------------


def codex_home() -> Path:
    from brindle import providers

    return Path(providers.codex_home())


@dataclass(frozen=True)
class CodexUsageScope:
    owner: tuple[str, str]

    @property
    def identity(self) -> str:
        return hashlib.sha256(json.dumps(self.owner).encode()).hexdigest()


_codex_scope_lock = threading.Lock()
_CodexAuthRevision = tuple[str, int, int, int, int, int]


def _codex_auth_revision(path: Path) -> _CodexAuthRevision | None:
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=1)
def _read_codex_usage_scope(_revision: _CodexAuthRevision) -> CodexUsageScope | None:
    from brindle import providers

    owner = providers.codex_subscription_identity()
    return CodexUsageScope(owner) if owner else None


def codex_usage_scope() -> CodexUsageScope | None:
    """A stable account scope. File metadata only invalidates the CLI probe."""
    from brindle import codex_hook, providers, spawn

    if _non_subscription_route("codex") or os.environ.get("OPENAI_API_KEY") or os.environ.get("CODEX_API_KEY"):
        return None
    path = Path(providers.codex_auth_path())
    with _codex_scope_lock:
        revision = _codex_auth_revision(path)
        if revision is None:
            return None
        try:
            scope = _read_codex_usage_scope(revision)
        except (codex_hook.CodexHookError, OSError, spawn.Busy):
            return None
        return scope if _codex_auth_revision(path) == revision else None


def _codex_rollout_owner(file: BinaryIO) -> tuple[str, str] | None:
    meta = json.loads(file.readline(ROLLOUT_TAIL_BYTES))
    payload = meta.get("payload") if isinstance(meta, dict) and meta.get("type") == "session_meta" else None
    if not isinstance(payload, dict):
        return None
    user, workspace = payload.get("creator_user_id"), payload.get("creator_account_id")
    if isinstance(user, str) and user and isinstance(workspace, str) and workspace:
        return user, workspace
    return None


def newest_rollout(home: Path | None = None, *, scope: CodexUsageScope | None = None) -> Path | None:
    """The most recently written ``sessions/**/rollout-*.jsonl``. Only
    that directory: nothing else under ~/.codex (auth.json lives there) is opened."""
    sessions = (home or codex_home()) / "sessions"
    best, best_time = None, -1.0
    for f in sessions.glob("**/rollout-*.jsonl"):
        try:
            mtime = f.stat().st_mtime
            if mtime <= best_time:
                continue
            if scope is not None:
                with f.open("rb") as file:
                    if _codex_rollout_owner(file) != scope.owner:
                        continue
        except (OSError, ValueError):
            continue
        else:
            best, best_time = f, mtime
    return best


def _codex_window(w: dict, now: float, *, name: str | None = None) -> Window | None:
    used = _percent_from_dict(w)
    if used is None:
        return None
    minutes = _number(w.get("window_minutes"))
    return Window(used, _reset_from_dict(w, now), int(minutes) if minutes and minutes > 0 else None, name)


def _codex_cap_name(limits: dict) -> str | None:
    limit_name = limits.get("limit_name")
    if isinstance(limit_name, str) and limit_name.strip():
        if limit_name.strip().lower() not in _CODEX_PLAN_NAMES:
            return limit_name.strip()
    return None


def _parse_codex_rate_limits(
    limits: dict, now: float, *, event_base: float | None = None,
) -> tuple[list[Window], float | None, bool, bool]:
    """Parse one Codex ``rate_limits`` dict into
    ``(windows, limited_until, is_model_cap, overage_unlimited)``.

    All relative resets and inferred fallback cooldowns resolve against
    ``event_base`` (the event's own timestamp when present, or the persisted
    first-observed time for untimestamped rollout events) so re-reading an
    unchanged rollout never renews either windows or cooldowns.
    """
    base = now if event_base is None else event_base
    cap_name = _codex_cap_name(limits)
    windows: list[Window] = []
    for slot in ("primary", "secondary"):
        w = limits.get(slot)
        if isinstance(w, dict):
            parsed = _codex_window(w, base, name=cap_name)
            if parsed is not None:
                windows.append(parsed)
    # Corporate per-seat individual_limit: flat window dict or nested primary/secondary.
    ind = limits.get("individual_limit")
    if isinstance(ind, dict):
        nested = [p for slot in ("primary", "secondary")
                  if isinstance(ind.get(slot), dict) and (p := _codex_window(ind[slot], base)) is not None]
        if nested:
            windows.extend(nested)
        elif (flat := _codex_window(ind, base)) is not None:
            windows.append(flat)
    extra_list = limits.get("additional_rate_limits")
    if isinstance(extra_list, list):
        for item in extra_list:
            if not isinstance(item, dict):
                continue
            item_name = item.get("limit_name")
            sub = item.get("rate_limit")
            if isinstance(item_name, str) and item_name.strip() and isinstance(sub, dict):
                for slot in ("primary", "secondary"):
                    w = sub.get(slot)
                    if isinstance(w, dict) and (p := _codex_window(w, base, name=item_name.strip())) is not None:
                        windows.append(p)
    credits = limits.get("credits")
    has_overage_credits = False
    credit_win: Window | None = None
    if isinstance(credits, dict):
        bal = _num_or_str(credits.get("balance"))
        has_overage_credits = bool(credits.get("unlimited")) or (
            bool(credits.get("has_credits")) and bal is not None and bal > 0
        )
        credit_win = _codex_window(credits, base)
        if credit_win is not None:
            if any(w.name is None for w in windows):
                credit_win.overage = True
            windows.append(credit_win)
    overage_unlimited = bool(cap_name is None and has_overage_credits and credit_win is None)
    spend_ctrl = limits.get("spend_control_reached")
    spend_reached = (spend_ctrl is True) or (
        isinstance(spend_ctrl, dict) and bool(spend_ctrl.get("reached") or spend_ctrl.get("is_reached"))
    )
    rl_type = limits.get("rate_limit_reached_type")
    type_reached = isinstance(rl_type, str) and bool(rl_type.strip()) and rl_type.strip().lower() != "none"
    limited_until: float | None = None
    if spend_reached or type_reached:
        reset = _reset_from_dict(spend_ctrl, base) if isinstance(spend_ctrl, dict) else None
        if reset is None:
            future = [w.resets_at for w in windows if w.name is None and w.resets_at and w.resets_at > base]
            reset = max(future) if future else base + FALLBACK_COOLDOWN_MINUTES * 60
        limited_until = reset
    return windows, limited_until, cap_name is not None, overage_unlimited


def _windows_from_limits(limits: dict, *, now: float | None = None) -> list[Window]:
    return _parse_codex_rate_limits(limits, time.time() if now is None else now)[0]


@lru_cache(maxsize=8)
def _rollout_rate_lines(rollout: Path, revision: FileRevision | None, scope: CodexUsageScope | None,
                        tail_bytes: int) -> list[tuple[int, bytes]]:
    """Reuse the scan of an unchanged tail, including a tail with no quota events.
    Raises when the file read isn't ``revision``, so only a matching read is kept."""
    with rollout.open("rb") as f:
        opened = file_revision(f.fileno())
        if revision is not None and opened != revision:
            raise OSError("rollout changed while opening")
        tail_start = max(0, opened.size - tail_bytes)
        if scope is not None and _codex_rollout_owner(f) != scope.owner:
            return []
        f.seek(tail_start)
        raw_tail = f.read()
        if revision is not None and file_revision(f.fileno()) != revision:
            raise OSError("rollout changed while reading")
    raw_lines: list[tuple[int, bytes]] = []
    pos = tail_start
    for chunk in raw_tail.splitlines(keepends=True):
        if b'"rate_limits"' in chunk:
            raw_lines.append((pos, chunk.rstrip(b"\r\n")))
        pos += len(chunk)
    return raw_lines


def _codex_rollout_state(
    rollout: Path, now: float, *, seen_at: dict[str, float] | None = None,
    scope: CodexUsageScope | None = None,
) -> tuple[bool, list[Window], float | None, bool, dict[str, float], float | None]:
    """Read the newest plan-level ``rate_limits`` (plus any newer per-model caps)
    from ``rollout``. Returns ``(saw_event, windows, limited_until,
    overage_unlimited, observed_events, read_at)``: ``read_at`` is the plan
    event's time (first seen, for one without its own; None: unknown)."""
    try:
        try:
            raw_lines = _rollout_rate_lines(rollout, file_revision(rollout), scope, ROLLOUT_TAIL_BYTES)
        except OSError:
            # Codex appends while it works: read such a file without keeping the result.
            raw_lines = _rollout_rate_lines.__wrapped__(rollout, None, scope, ROLLOUT_TAIL_BYTES)
    except (OSError, ValueError):
        return False, [], None, False, {}, None
    prior = seen_at or {}
    observed: dict[str, float] = {}
    saw_event = False
    plan_windows: list[Window] | None = None
    model_caps: dict[str, list[Window]] = {}
    limited_until: float | None = None
    overage_unlimited = False
    read_at: float | None = None
    for abs_offset, raw_line in reversed(raw_lines):
        line = raw_line.decode("utf-8", errors="replace")
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        event_ts = (
            (_timestamp(event.get("timestamp")) if isinstance(event, dict) else None)
            or (_timestamp(payload.get("timestamp")) if isinstance(payload, dict) else None)
        )
        if scope is not None and event_ts is None:
            continue
        for holder in (payload, event):
            if not isinstance(holder, dict) or "rate_limits" not in holder:
                continue
            saw_event = True
            limits = holder.get("rate_limits")
            if limits is None:
                if plan_windows is None:
                    plan_windows = []
                    read_at = event_ts
                break
            if not isinstance(limits, dict):
                continue
            event_id = hashlib.sha256(f"{rollout}:{abs_offset}:".encode() + raw_line).hexdigest()[:16]
            if event_ts is not None:
                event_base = event_ts
            else:
                prev = _number(prior.get(event_id))
                event_base = prev if prev is not None else now
                observed[event_id] = event_base
            w_list, lim, is_cap, ov_unlim = _parse_codex_rate_limits(limits, now, event_base=event_base)
            for w in w_list:
                w.observed_at = event_base
            if is_cap:
                for w in w_list:
                    if w.name and w.name not in model_caps:
                        model_caps[w.name] = [x for x in w_list if x.name == w.name]
            else:
                if plan_windows is None:
                    plan_windows = [w for w in w_list if w.name is None]
                    for w in w_list:
                        if w.name and w.name not in model_caps:
                            model_caps[w.name] = [x for x in w_list if x.name == w.name]
                    limited_until = lim
                    overage_unlimited = ov_unlim
                    read_at = event_base
            break
        if plan_windows is not None:
            break
    windows = (plan_windows or []) + [w for ws in model_caps.values() for w in ws]
    return saw_event, windows, limited_until, overage_unlimited, observed, read_at


def last_codex_limits(rollout: Path) -> list[Window]:
    """The windows of the last event in ``rollout`` carrying ``rate_limits``,
    reading from the end."""
    return _codex_rollout_state(rollout, time.time())[1]


def scoped_codex_usage(scope: CodexUsageScope, now: float) -> Quota | None:
    """Read desktop usage from rollouts owned by this subscription."""
    rollout = newest_rollout(scope=scope)
    if rollout is None:
        return None
    _, windows, limited_until, overage_unlimited, _, _ = _codex_rollout_state(rollout, now, scope=scope)
    windows = [w for w in windows if w.resets_at is None or w.resets_at > now]
    if limited_until is not None and limited_until <= now:
        limited_until = None
    if windows or limited_until:
        return Quota("codex", windows, limited_until, now, "codex rollout", overage_unlimited)
    return None


def codex_account_usage(scope: CodexUsageScope, now: float) -> Quota | None:
    """Read limits for the verified subscription when rollouts lack a reading."""
    from brindle import codex_hook, providers, spawn

    path = Path(providers.codex_auth_path())
    revision = _codex_auth_revision(path)
    if revision is None:
        return None
    try:
        limits = providers.codex_subscription_limits(scope.owner)
    except (codex_hook.CodexHookError, OSError, spawn.Busy):
        return None
    if limits is None or _codex_auth_revision(path) != revision:
        return None
    buckets = limits.get("rateLimitsByLimitId")
    plan = buckets.get("codex") if isinstance(buckets, dict) else None
    if not isinstance(plan, dict):
        plan = limits.get("rateLimits")
        if not isinstance(plan, dict) or plan.get("limitId") not in (None, "codex"):
            return None
    windows = []
    for slot in ("primary", "secondary"):
        entry = plan.get(slot)
        if isinstance(entry, dict):
            window = _codex_window({
                "used_percent": entry.get("usedPercent"),
                "window_minutes": entry.get("windowDurationMins"),
                "resets_at": entry.get("resetsAt"),
            }, now)
            if window and (window.resets_at is None or window.resets_at > now):
                windows.append(window)
    return Quota("codex", windows, updated_at=now, source="codex account") if windows else None


def refresh_codex(home: Path | None = None) -> bool:
    """Record Codex's limits from its newest rollout. True when it recorded
    current limits or confirmed credit-covered usage; clears stale windows
    when the newest rollout explicitly reports ``rate_limits: null``."""
    if _non_subscription_route("codex"):
        return False
    rollout = newest_rollout(home)
    if not rollout:
        return False
    now = time.time()
    old = _read_data().get("codex")
    prev_seen = old.get("event_seen") if isinstance(old, dict) and isinstance(old.get("event_seen"), dict) else {}
    saw_event, windows, limited_until, overage_unlimited, observed, read_at = (
        _codex_rollout_state(rollout, now, seen_at=prev_seen)
    )
    if not saw_event:
        return False
    has_live = any(w.resets_at is None or w.resets_at > now for w in windows)
    if limited_until is not None and limited_until > now:
        # The provider's own reported limit, with its reset: stored without
        # record_limit's evidence (no limited_at), so no success lifts it early
        # (every re-read of the rollout would put it back anyway). Only a
        # reading with room and no limit reached, from an event after this
        # one's (read_at), withdraws it.
        record("codex", windows, limited_until=limited_until, source="codex rollout",
               overage_unlimited=overage_unlimited, event_seen=observed, read_at=read_at)
        return True
    if has_live or overage_unlimited:
        record("codex", windows, source="codex rollout", keep_limit=True,
               overage_unlimited=overage_unlimited, event_seen=observed, read_at=read_at)
        return True
    # Explicit null/empty or fully expired rollout state: clear stale windows
    # while keeping first-observed event timestamps and any independent CLI limit.
    record("codex", [], source="codex rollout", keep_limit=True, event_seen=observed)
    return False


def _refresh_codex_lazily() -> None:
    entry = _read_data().get("codex")
    if isinstance(entry, dict) and time.time() - (_number(entry.get("updated_at")) or 0) < CODEX_REFRESH_SECONDS:
        return
    try:
        refresh_codex()
    except OSError:
        pass
