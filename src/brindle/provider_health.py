"""Can this provider and model take work now: one answer for routing, the
reviewer check and the supervisor switch.

``check`` reads what brindle already knows (``providers.unusable`` for
install and sign-in, ``model_access`` for a model refused within the hour,
``quota`` for subscription windows and limits) and adds the short-lived
states only this module records:

- ``rate_limited``: the provider answered 429; out for a few minutes.
- ``erroring``: ERROR_COUNT turn-ending provider errors within
  ERROR_SPAN_SECONDS with no success between; out for ERROR_OUT_SECONDS.
- ``closing``: the cutoff is imminent. The window resets more than
  CLOSING_MIN_RESET_SECONDS away, and the CLI showed its approaching-limit
  notice, or a live window reads CLOSING_PERCENT or more, or the readings
  of the last PROJECTION_SPAN_SECONDS (at least PROJECTION_MIN_SPAN_SECONDS
  apart) project 100% within
  PROJECTION_AHEAD_SECONDS, or a 429 came within NOTICE_SECONDS while the
  window reads RATE_LIMIT_CLOSING_PERCENT or more. ``closing`` reads this
  alone, unmasked by a rate limit, for brindle.checkpoint.

Those live in ``provider_health.json`` beside ``quota.json``, keyed by
subscription identity (``subscription_usage.cache_key``) and written
atomically under a lock, so every brindle process of one home sees the same
answer. A one-model cap (a quota window with a ``name``) limits that model
only. Every function takes ``now`` so tests run on a fake clock.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass

from brindle import filelock, quota, subscription_usage
from brindle.config import brindle_home

OK = "ok"
NOT_INSTALLED = "not_installed"
SIGNED_OUT = "signed_out"
REFUSED = "refused"
LIMITED = "limited"
RATE_LIMITED = "rate_limited"
ERRORING = "erroring"
CLOSING = "closing"

RATE_LIMIT_SECONDS = 5 * 60
ERROR_COUNT = 3
ERROR_SPAN_SECONDS = 10 * 60
ERROR_OUT_SECONDS = 10 * 60
CLOSING_PERCENT = 97.0
CLOSING_MIN_RESET_SECONDS = 20 * 60
PROJECTION_SPAN_SECONDS = 10 * 60
# Readings closer together than this project nothing: two panes' status lines
# can disagree by a point (one stale), and 47% then 49% half a second apart
# "projects" 100% within seconds.
PROJECTION_MIN_SPAN_SECONDS = 2 * 60
PROJECTION_AHEAD_SECONDS = 3 * 60
NOTICE_SECONDS = 10 * 60      # how long a CLI's approaching-limit notice (or a 429) stands
RATE_LIMIT_CLOSING_PERCENT = 90.0
FULL_PERCENT = 100.0


@dataclass(frozen=True)
class Health:
    state: str
    until: float | None = None   # when it lifts, where known
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.state == OK


_OK = Health(OK)


def _clock() -> float:
    return time.time()


# -- the store ---------------------------------------------------------------------


def path():
    return brindle_home() / "provider_health.json"


def _key(provider: str) -> str:
    # No Claude identity (an explicit token, no login yet): the provider's own name.
    return subscription_usage.cache_key(provider) or provider


def _load() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    p = path()
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def _locked():
    """The whole store, read under an exclusive lock and written back on exit."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a") as lock, filelock.held(lock):
        data = _load()
        yield data
        _save(data)


def _entry(data: dict, key: str) -> dict:
    e = data.get(key)
    if not isinstance(e, dict):
        e = data[key] = {}
    return e


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# -- recording ---------------------------------------------------------------------


def record_rate_limited(provider: str, *, now: float | None = None,
                        seconds: float | None = None) -> float:
    """``provider`` answered 429: out until the returned time."""
    now = _clock() if now is None else now
    until = now + (seconds if seconds and seconds > 0 else RATE_LIMIT_SECONDS)
    with _locked() as data:
        e = _entry(data, _key(provider))
        e["rate_limited_until"] = max(until, _num(e.get("rate_limited_until")) or 0)
        e["rate_limited_at"] = now
    return until


def record_throttle(provider: str, *, now: float | None = None) -> None:
    """A 429 showed mid-turn (the CLI waits it out and goes on): no time out
    of routing, but near the limit it means ``closing``."""
    now = _clock() if now is None else now
    with _locked() as data:
        _entry(data, _key(provider))["rate_limited_at"] = now


def record_error(provider: str, *, now: float | None = None) -> bool:
    """A turn ended on a provider error. True when that makes it ``erroring``."""
    now = _clock() if now is None else now
    with _locked() as data:
        e = _entry(data, _key(provider))
        errors = [t for t in e.get("errors", []) if (_num(t) or 0) > now - ERROR_SPAN_SECONDS]
        errors.append(now)
        if len(errors) >= ERROR_COUNT:
            e["erroring_until"] = now + ERROR_OUT_SECONDS
            errors = []
        e["errors"] = errors
        return not errors


def record_success(provider: str, *, now: float | None = None) -> None:
    """A turn finished: the error run is broken (an ``erroring`` spell stands)."""
    with _locked() as data:
        e = data.get(_key(provider))
        if isinstance(e, dict) and e.get("errors"):
            e["errors"] = []


def record_notice(provider: str, *, now: float | None = None) -> None:
    """The CLI showed its approaching-limit notice."""
    now = _clock() if now is None else now
    with _locked() as data:
        _entry(data, _key(provider))["notice_at"] = now


def record_reading(provider: str, used: float, resets_at: float | None, *,
                   now: float | None = None, key: str | None = None) -> None:
    """A reading of ``provider``'s fullest plan window, kept for the
    projection. A reading below the last one (the window reset) starts over."""
    now = _clock() if now is None else now
    with _locked() as data:
        e = _entry(data, key or _key(provider))
        kept = [r for r in e.get("readings", [])
                if isinstance(r, list) and len(r) == 3 and (_num(r[0]) or 0) > now - PROJECTION_SPAN_SECONDS]
        if kept and (used < kept[-1][1] or (resets_at or 0) != (kept[-1][2] or 0)):
            kept = []
        if kept and kept[-1][1] == used and now - kept[-1][0] < 60:
            return
        kept.append([now, used, resets_at])
        e["readings"] = kept


# -- reading -----------------------------------------------------------------------


_NOTICE = re.compile(r"approaching (?:your |the )?(?:usage |rate )?limit"
                     r"|close to (?:your |the )?(?:usage |rate |session |weekly )?limit"
                     r"|\b(?:9\d)% of your (?:\w+ )?(?:usage )?limit", re.I)


def is_notice(text: str | None) -> bool:
    """Whether ``text`` is a CLI's approaching-limit notice."""
    return bool(text and _NOTICE.search(text))


# A CLI's line for a 429 it is waiting out: Claude Code's "API Error (429 ...)",
# Codex's "429 Too Many Requests". Not a bare "rate limit",
# which code on screen says all the time.
_THROTTLED = re.compile(r"\b429\b[^\n]{0,80}(?:too many requests|rate.?limit)"
                        r"|(?:api error|status)\W{0,4}429\b", re.I)


def is_throttled(text: str | None) -> bool:
    """Whether ``text`` is a CLI's line for a 429."""
    return bool(text and _THROTTLED.search(text))


def _cap_applies(name: str, model: str | None) -> bool:
    """Whether the one-model cap ``name`` ("Fable", "Gemini Pro 5h") is ``model``'s."""
    if not model:
        return False
    base = re.sub(r"\s+(5h|wk|mo|use|\d+m)$", "", name.strip().lower())
    words = [w for w in re.split(r"[\s_-]+", base) if w]
    flat = model.lower()
    return bool(words) and all(w in flat for w in words)


def _window_applies(w: quota.Window, model: str | None) -> bool:
    """Whether the one-model window ``w`` is ``model``'s: a reading's cap by
    its name, a held limit (named by the model id that hit it) by that id."""
    if w.held:
        return quota.same_model(w.name, model)
    return w.name is not None and _cap_applies(w.name, model)


def _projected_full(readings: list, now: float) -> bool:
    live = [r for r in readings if isinstance(r, list) and len(r) == 3
            and (_num(r[0]) or 0) > now - PROJECTION_SPAN_SECONDS]
    if len(live) < 2:
        return False
    (t0, u0, _), (t1, u1, _) = live[0], live[-1]
    if t1 - t0 < PROJECTION_MIN_SPAN_SECONDS or u1 <= u0:
        return False
    rate = (u1 - u0) / (t1 - t0)
    return u1 + rate * (now - t1 + PROJECTION_AHEAD_SECONDS) >= FULL_PERCENT


def _quota_state(provider: str, model: str | None, now: float, entry: dict, *,
                 repo_root: str | None = None, env: dict[str, str] | None = None,
                 observe_quota: Callable[[quota.Quota], None] | None = None) -> Health | None:
    """``limited`` or ``closing`` from the subscription windows, or None.
    A real recorded limit error (``limited_until``) applies even on keyed or
    cloud corporate routes; subscription windows are ignored there. Whether
    Claude is on a non-subscription route (which may read the key store) is
    asked only once a window has a state to give: a hook reads this on every
    tool call."""
    kw = {"now": now}
    if repo_root is not None:
        kw["repo_root"] = repo_root
    if env is not None:
        kw["env"] = env
    q = quota.get(provider, **kw)
    if q is None:
        return None
    if observe_quota is not None:
        observe_quota(q)
    label = quota.NAMES.get(provider, provider)
    if q.limited_until is not None and q.limited_until > now:
        return Health(LIMITED, q.limited_until, f"{label} limit reached")
    state = _windows_state(provider, model, now, entry, q=q)
    if state is not None and quota._non_subscription_route(provider, repo_root=repo_root, env=env):
        # A limit error kept on its model only (quota.note_success) is no
        # subscription window: it holds that model on any route.
        held = [w for w in q.windows if w.held and _window_applies(w, model)]
        if not held:
            return None
        w = max(held, key=lambda w: w.resets_at or 0)
        return Health(LIMITED, w.resets_at, f"{label} {w.name} limit reached")
    return state


def _windows_state(provider: str, model: str | None, now: float, entry: dict,
                   *, q: quota.Quota | None = None) -> Health | None:
    if q is None:
        q = quota.get(provider, now=now)
    if q is None:
        return None
    label = quota.NAMES.get(provider, provider)
    if q.limited_until is not None and q.limited_until > now:
        return Health(LIMITED, q.limited_until, f"{label} limit reached")
    serving_plan, plan_limited_until, has_overage_buffer = quota.effective_windows(q, now=now)
    caps = [w for w in q.windows if _window_applies(w, model)
            and (w.resets_at is None or w.resets_at > now)]
    full_caps = [w for w in caps if w.used >= FULL_PERCENT and w.resets_at is not None]
    if plan_limited_until is not None or full_caps:
        if plan_limited_until is not None and (not full_caps or plan_limited_until >= max(w.resets_at for w in full_caps)):
            return Health(LIMITED, plan_limited_until, f"{label} limit reached")
        w = max(full_caps, key=lambda w: w.resets_at)
        return Health(LIMITED, w.resets_at, f"{label} {w.name} limit reached")
    notice = (_num(entry.get("notice_at")) or 0) > now - NOTICE_SECONDS
    throttled = (_num(entry.get("rate_limited_at")) or 0) > now - NOTICE_SECONDS
    readings = [r for r in entry.get("readings", []) if isinstance(r, list) and len(r) == 3]
    projected = _projected_full(readings, now)
    # Each window on its own: one that lifts within CLOSING_MIN_RESET_SECONDS
    # (or whose reset is unknown) is waited for, and never hides another.
    # Included plan windows do not warn ``closing`` while paid/unlimited overage
    # can still absorb work past 100%.
    closing_candidates = list(caps) + ([] if has_overage_buffer else list(serving_plan))
    for w in sorted(closing_candidates, key=lambda w: -w.used):
        if w.resets_at is None or w.resets_at - now <= CLOSING_MIN_RESET_SECONDS:
            continue
        tracked = w.name is None and projected and readings[-1][2] == w.resets_at
        if (notice or w.used >= CLOSING_PERCENT or tracked
                or (throttled and w.used >= RATE_LIMIT_CLOSING_PERCENT)):
            return Health(CLOSING, w.resets_at, f"{label} close to its limit ({w.used:.0f}%)")
    return None


def closing(provider: str, model: str | None = None, *, now: float | None = None,
            repo_root: str | None = None, env: dict[str, str] | None = None) -> Health | None:
    """``provider``'s (or ``model``'s) ``closing`` state, or None. Unlike
    ``limit``, a rate limit or error run doesn't mask it: a worker should
    save its work whatever else is going on."""
    now = _clock() if now is None else now
    entry = _load().get(_key(provider))
    q = _quota_state(provider, model, now, entry if isinstance(entry, dict) else {},
                     repo_root=repo_root, env=env)
    return q if q is not None and q.state == CLOSING else None


def limit(provider: str, model: str | None = None, *, now: float | None = None,
          repo_root: str | None = None, env: dict[str, str] | None = None,
          observe_quota: Callable[[quota.Quota], None] | None = None) -> Health:
    """The quota side of ``check``: ``limited``, ``rate_limited``,
    ``erroring`` or ``closing``, else ``ok``. Nothing about install, sign-in
    or refusals, so it is cheap. ``observe_quota`` can inspect the reading
    already loaded for this check, for example to track window resets."""
    now = _clock() if now is None else now
    entry = _load().get(_key(provider))
    entry = entry if isinstance(entry, dict) else {}
    q = _quota_state(provider, model, now, entry, repo_root=repo_root, env=env,
                     observe_quota=observe_quota)
    if q is not None and q.state == LIMITED:
        return q
    label = quota.NAMES.get(provider, provider)
    until = _num(entry.get("rate_limited_until"))
    if until and until > now:
        return Health(RATE_LIMITED, until, f"{label} is rate limited")
    until = _num(entry.get("erroring_until"))
    if until and until > now:
        return Health(ERRORING, until, f"{label} keeps failing turns")
    return q or _OK


def limited_until(provider: str, model: str | None = None, *, now: float | None = None,
                  repo_root: str | None = None, env: dict[str, str] | None = None,
                  observe_quota: Callable[[quota.Quota], None] | None = None) -> float | None:
    """When ``provider``'s (or ``model``'s) limit lifts, or None while in quota."""
    h = limit(provider, model, now=now, repo_root=repo_root, env=env, observe_quota=observe_quota)
    return h.until if h.state == LIMITED else None


def check(provider: str, *, model: str | None = None, profile: str | None = None,
          repo_root: str | None = None, env: dict[str, str] | None = None,
          installed: bool = True, now: float | None = None) -> Health:
    """Whether ``provider`` (running ``model``, for ``profile``) can take work
    now. ``installed=False`` skips the install and sign-in probe for callers
    that check it themselves."""
    if profile is not None:
        from brindle import model_access

        denied = model_access.refused(profile, repo_root)
        if denied:
            return Health(REFUSED, None, f"model refused for this account ({denied.cause}; {denied.fix})")
    if installed:
        from brindle import providers

        why = providers.unusable(provider, env)
        if why:
            return Health(SIGNED_OUT, None, why) if providers.signed_out(provider, env) \
                else Health(NOT_INSTALLED, None, why)
    return limit(provider, model, now=now, repo_root=repo_root, env=env)
