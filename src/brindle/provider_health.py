"""Can this provider and model take work now: one answer for routing, the
reviewer check and the supervisor switch.

``check`` reads what brindle already knows (``providers.unusable`` for
install and sign-in, ``model_access`` for a model refused within the hour,
``quota`` for subscription windows and limits) and adds the short-lived
states only this module records:

- ``rate_limited``: the provider answered 429; out for a few minutes.
- ``erroring``: ERROR_COUNT turn-ending provider errors within
  ERROR_SPAN_SECONDS with no success between; out for ERROR_OUT_SECONDS.
- ``refused``, for credentials: an agent's turn ended on a sign-in failure.
  Kept per provider, profile env/auth and effective CLI home.
- ``closing``: a live window reads CLOSING_PERCENT or more and resets more
  than CLOSING_MIN_RESET_SECONDS away. ``closing`` reads this alone,
  unmasked by a rate limit, for brindle.checkpoint. ``check`` still allows
  work during this warning.

Those live in ``provider_health.json`` beside ``quota.json``, keyed by
subscription identity (``subscription_usage.cache_key``) and written
atomically under a lock, so every brindle process of one home sees the same
answer. A one-model cap (a quota window with a ``name``) limits that model
only. Every function takes ``now`` so tests run on a fake clock.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from brindle import filelock, provider_homes, quota, subscription_usage
from brindle.config import brindle_home

log = logging.getLogger(__name__)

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
# A sign-in made in the CLI itself isn't seen here, so a refusal lapses on its own.
REFUSED_SECONDS = 15 * 60
CLOSING_PERCENT = 97.0
CLOSING_MIN_RESET_SECONDS = 20 * 60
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
    return until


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


def credential_home(provider: str, env: dict[str, str], config_home: str | None = None) -> str:
    """Where ``provider``'s CLI keeps its sign-in under ``env``: its config
    home, and for OpenCode also the data folder its auth.json is in."""
    home = _config_home(provider, env, config_home)
    if provider != "opencode":
        return home
    data = env.get("XDG_DATA_HOME") or str(Path(env.get("HOME") or Path.home()) / ".local" / "share")
    # NUL: in no path, so the config home can be read back exactly.
    return home + "\0" + os.path.normcase(os.path.abspath(os.path.expanduser(data)))


def _config_home(provider: str, env: dict[str, str], config_home: str | None) -> str:
    variable = provider_homes.VARIABLE.get(provider)
    if variable is None:
        where = env.get("HOME") or str(Path.home())
    else:
        if config_home is None:
            config_home = provider_homes.launch_env(provider).get(variable, "")
        default = os.environ.get(variable) if provider == "opencode" else None
        where = env.get(variable, config_home) or default or str(provider_homes.source(provider))
    return os.path.normcase(os.path.abspath(os.path.expanduser(where)))


def credential_route(provider: str, env: dict[str, str] | None, auth: str | None,
                     config_home: str | None = None, keys: dict[str, str] | None = None,
                     home: str | None = None) -> str:
    """A profile's sign-in settings, CLI home and, when its CLI signs in with
    credential variables, their fingerprints (``keys``), hashed for storage.
    ``home``: the home the launch's whole environment gives (credential_home),
    where it was resolved; the profile's own settings' otherwise."""
    env = env or {}
    home = home or credential_home(provider, env, config_home)
    settings = sorted((k, v) for k, v in env.items() if k != provider_homes.VARIABLE.get(provider))
    parts = [settings, auth or "auto", home, *([sorted(keys.items())] if keys else [])]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _refusals(entry) -> dict:
    found = entry.get("credentials_refused") if isinstance(entry, dict) else None
    return found if isinstance(found, dict) else {}


def _refused_at(record) -> float | None:
    return _num(record.get("at") if isinstance(record, dict) else record)


def _login_changed(provider: str, home: str, refused_at: float) -> bool:
    """A CLI credential file was replaced or written after the refusal."""
    name = {"claude": ".credentials.json", "codex": "auth.json"}.get(provider)
    if not name:
        return False
    try:
        return (Path(home) / name).stat().st_mtime > refused_at
    except OSError:
        return False


def _upstream_logins(home: str) -> dict[str, str] | None:
    """A digest of each upstream provider's login in the OpenCode auth.json of
    ``home`` (credential_home). None when that can't be read."""
    data = home.partition("\0")[2]
    if not data:
        return None
    try:
        logins = json.loads((Path(data) / "opencode" / "auth.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(logins, dict):
        return None
    return {name: key_fingerprint(json.dumps(login, sort_keys=True)) for name, login in logins.items()}


def _login_digest(logins: dict[str, str] | None, upstream: str) -> str | None:
    """The digest a refusal of ``upstream`` keeps ("" for no login, None for
    unknown). One whose upstream wasn't named keeps that of every login."""
    if logins is None:
        return None
    return logins.get(upstream, "") if upstream else key_fingerprint(json.dumps(logins, sort_keys=True))


def _upstreams(record) -> dict[str, list]:
    """The upstream logins an OpenCode refusal is for, each with when it was
    refused and its digest then ("" for no login, None for unknown). A failure
    whose upstream wasn't known is under ""."""
    found = record.get("upstreams") if isinstance(record, dict) else None
    return found if isinstance(found, dict) and found else {"": [_refused_at(record) or 0, None]}


def _lift_upstreams(refusals: dict, route: str, lifted: Callable[[str, float, str | None], bool]) -> None:
    """Drop the upstreams that are ``lifted`` from an OpenCode refusal, and the refusal with its last one."""
    record = refusals[route]
    kept = {name: [at, digest] for name, (at, digest) in _upstreams(record).items() if not lifted(name, at, digest)}
    if kept:
        refusals[route] = {**(record if isinstance(record, dict) else {}),
                           "at": max(at for at, _ in kept.values()), "upstreams": kept}
    else:
        del refusals[route]


def record_credentials_refused(provider: str, *, env: dict[str, str] | None = None, auth: str | None = None,
                               config_home: str | None = None, now: float | None = None,
                               route: str | None = None, stored_keys: dict[str, str] | None = None,
                               login_home: str | None = None, base: str | None = None,
                               upstream: str | None = None) -> None:
    """Keep a temporary refusal for this credential route. ``base``: the route
    as the profile alone gives it, for a check that can't resolve more; None
    when the launch's credential was never recorded, so the refusal holds any
    launch on that route. ``upstream``: for OpenCode, which of its providers
    refused, where known; one route can hold a refusal of each."""
    now = _clock() if now is None else now
    route = route or credential_route(provider, env, auth, config_home)
    record = {"at": now, "stored_keys": stored_keys, "login_home": login_home, "base": base}
    if provider == "opencode":
        logins = _upstream_logins(login_home) if login_home else None
        record["upstreams"] = {upstream or "": [now, _login_digest(logins, upstream or "")]}
    with _locked() as data:
        e = _entry(data, provider)
        live = {k: r for k, r in _refusals(e).items() if now - (_refused_at(r) or 0) < REFUSED_SECONDS}
        previous = _refused_at(live.get(route))
        if previous is None or previous <= now:
            if previous is not None and provider == "opencode":
                earlier = {name: found for name, found in _upstreams(live[route]).items()
                           if now - found[0] < REFUSED_SECONDS}
                record["upstreams"] = {**earlier, **record["upstreams"]}
            live[route] = record
        e["credentials_refused"] = live


def credentials_worked(provider: str, *, began_at: float, env: dict[str, str] | None = None,
                       auth: str | None = None, config_home: str | None = None,
                       route: str | None = None, upstream: str | None = None) -> None:
    """A turn that began at ``began_at`` finished on this route: a refusal from
    before it is over. For OpenCode, only that of the ``upstream`` it ran on,
    and one whose upstream wasn't named."""
    route = route or credential_route(provider, env, auth, config_home)
    with _locked() as data:
        refusals = _refusals(data.get(provider))
        if route not in refusals:
            return
        if provider == "opencode":
            _lift_upstreams(refusals, route, lambda name, at, _: (not name or name == upstream) and at < began_at)
        elif (at := _refused_at(refusals[route])) is not None and at < began_at:
            del refusals[route]


def key_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _stored_key_changed(record: dict) -> bool:
    from brindle import keystore

    keys = record.get("stored_keys")
    if not isinstance(keys, dict) or not keys or not keystore.prompts_allowed():
        return False
    for name, fingerprint in keys.items():
        if os.environ.get(name):
            continue
        try:
            value = keystore.get_key(name)
        except (keystore.CredentialError, OSError):
            continue
        if value and key_fingerprint(value) != fingerprint:
            return True
    return False


def login_completed(provider: str, home: str, *, began_at: float) -> None:
    """A confirmed sign-in repairs the CLI credentials used in this home. An
    OpenCode one is to one of its providers: it repairs only the logins that
    differ from the refused ones, and none where that can't be told."""
    try:
        if not path().exists():
            return
        logins = (_upstream_logins(home) or {}) if provider == "opencode" else {}

        def replaced(name: str, at: float, digest: str | None) -> bool:
            # A login that's gone says nothing: only a changed one repairs.
            known = name in logins if name else bool(logins)
            return at < began_at and digest is not None and known and _login_digest(logins, name) != digest

        with _locked() as data:
            refusals = _refusals(data.get(provider))
            for route, record in list(refusals.items()):
                if not isinstance(record, dict) or record.get("login_home") != home:
                    continue
                if provider == "opencode":
                    _lift_upstreams(refusals, route, replaced)
                elif (at := _refused_at(record)) is not None and at < began_at:
                    del refusals[route]
    except OSError:
        log.warning("brindle: couldn't record the repaired sign-in", exc_info=True)


def _clear_changed_credential(provider: str, route: str, record: dict) -> bool:
    """Consume the repair only if the refusal we checked still stands."""
    try:
        with _locked() as data:
            refusals = _refusals(data.get(provider))
            if refusals.get(route) == record:
                del refusals[route]
                return True
            return route not in refusals
    except OSError:
        return False


# -- reading -----------------------------------------------------------------------


def credentials_refused(provider: str) -> bool:
    """Whether a refusal still holds on any of ``provider``'s routes."""
    now = _clock()
    return any(now < (_refused_at(record) or 0) + REFUSED_SECONDS
               for record in _refusals(_load().get(provider)).values())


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


def _quota_state(provider: str, model: str | None, now: float, *,
                 repo_root: str | None = None, env: dict[str, str] | None = None,
                 auth: str | None = None,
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
    if auth is not None:
        kw["auth"] = auth
    q = quota.get(provider, **kw)
    if q is None:
        return None
    if observe_quota is not None:
        observe_quota(q)
    label = quota.NAMES.get(provider, provider)
    if q.limited_until is not None and q.limited_until > now:
        return Health(LIMITED, q.limited_until, f"{label} limit reached")
    state = _windows_state(provider, model, now, q)
    if state is not None and quota._non_subscription_route(provider, repo_root=repo_root, env=env, auth=auth):
        # A limit error kept on its model only (quota.note_success) is no
        # subscription window: it holds that model on any route.
        held = [w for w in q.windows if w.held and _window_applies(w, model)]
        if not held:
            return None
        w = max(held, key=lambda w: w.resets_at or 0)
        return Health(LIMITED, w.resets_at, f"{label} {w.name} limit reached")
    return state


def _windows_state(provider: str, model: str | None, now: float, q: quota.Quota) -> Health | None:
    label = quota.NAMES.get(provider, provider)
    serving_plan, plan_limited_until, has_overage_buffer = quota.effective_windows(q, now=now)
    caps = [w for w in q.windows if _window_applies(w, model)
            and (w.resets_at is None or w.resets_at > now)]
    full_caps = [w for w in caps if w.used >= FULL_PERCENT and w.resets_at is not None]
    if plan_limited_until is not None or full_caps:
        if plan_limited_until is not None and (not full_caps or plan_limited_until >= max(w.resets_at for w in full_caps)):
            return Health(LIMITED, plan_limited_until, f"{label} limit reached")
        w = max(full_caps, key=lambda w: w.resets_at)
        return Health(LIMITED, w.resets_at, f"{label} {w.name} limit reached")
    if any(w.used >= FULL_PERCENT for w in serving_plan):
        return Health(LIMITED, reason=f"{label} limit reached")
    # Each window on its own: one that lifts within CLOSING_MIN_RESET_SECONDS
    # (or whose reset is unknown) is waited for, and never hides another.
    # Included plan windows do not warn ``closing`` while paid/unlimited overage
    # can still absorb work past 100%.
    closing_candidates = list(caps) + ([] if has_overage_buffer else list(serving_plan))
    for w in sorted(closing_candidates, key=lambda w: -w.used):
        if window_closing(w.used, w.resets_at, now):
            return Health(CLOSING, w.resets_at, f"{label} close to its limit ({w.used:.0f}%)")
    return None


def window_closing(used: float, resets_at: float | None, now: float) -> bool:
    """Whether one window is close enough to its limit, and far enough from its
    reset, to make its account ``closing``."""
    return resets_at is not None and resets_at - now > CLOSING_MIN_RESET_SECONDS and used >= CLOSING_PERCENT


def closing(provider: str, model: str | None = None, *, now: float | None = None,
            repo_root: str | None = None, env: dict[str, str] | None = None, auth: str | None = None) -> Health | None:
    """``provider``'s (or ``model``'s) ``closing`` state, or None. Unlike
    ``limit``, a rate limit or error run doesn't mask it: a worker should
    save its work whatever else is going on."""
    now = _clock() if now is None else now
    q = _quota_state(provider, model, now, repo_root=repo_root, env=env, auth=auth)
    return q if q is not None and q.state == CLOSING else None


def limit(provider: str, model: str | None = None, *, now: float | None = None,
          repo_root: str | None = None, env: dict[str, str] | None = None,
          auth: str | None = None,
          observe_quota: Callable[[quota.Quota], None] | None = None) -> Health:
    """The quota side of ``check``: ``limited``, ``rate_limited``,
    ``erroring`` or ``closing``, else ``ok``. Nothing about install, sign-in
    or refusals, so it is cheap. ``observe_quota`` can inspect the reading
    already loaded for this check, for example to track window resets."""
    now = _clock() if now is None else now
    entry = _load().get(_key(provider))
    entry = entry if isinstance(entry, dict) else {}
    q = _quota_state(provider, model, now, repo_root=repo_root, env=env, auth=auth,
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
                  auth: str | None = None,
                  observe_quota: Callable[[quota.Quota], None] | None = None) -> float | None:
    """When ``provider``'s (or ``model``'s) limit lifts, or None while in quota."""
    h = limit(provider, model, now=now, repo_root=repo_root, env=env, auth=auth, observe_quota=observe_quota)
    return h.until if h.state == LIMITED else None


def _applying_refusals(provider: str, env, auth, config_home, credential) -> dict:
    """The refusals that could stop a launch of this profile and home: the one
    on the credential it would use, or all of them when that can't be told."""
    refusals = _refusals(_load().get(provider))
    if not refusals:
        return {}
    keys = home = None
    if credential is not None:
        try:
            # The launch's own profile settings, which a composed role can add to.
            env, auth, keys, home = credential()
        except Exception:  # noqa: BLE001 - unknown is not a different credential
            log.debug("brindle: couldn't resolve %s's credential", provider, exc_info=True)
    # Each hash also as it was made before OpenCode's data folder was part of the home.
    bases = {credential_route(provider, env, auth, config_home, home=h)
             for h in (None, _config_home(provider, env or {}, config_home))}
    # A resolved launch's older hash is of its own config home (every other provider's whole home).
    routes = {credential_route(provider, env, auth, config_home, keys, h)
              for h in (home, home.partition("\0")[0])} if home else None

    def applies(at: str, record) -> bool:
        recorded = record.get("base") if isinstance(record, dict) else None
        if not recorded:        # no credential recorded: any on this route
            return at in bases
        return at in routes if routes else at in bases or recorded in bases

    return {at: record for at, record in refusals.items() if applies(at, record)}


def check(provider: str, *, model: str | None = None, profile: str | None = None,
          repo_root: str | None = None, env: dict[str, str] | None = None,
          installed: bool = True, now: float | None = None, auth: str | None = None,
          config_home: str | None = None,
          credential: Callable[[], tuple[dict[str, str], str | None, dict[str, str], str]] | None = None) -> Health:
    """Whether ``provider`` (running ``model``, for ``profile``) can take work
    now. ``installed=False`` skips the install and sign-in probe for callers
    that check it themselves. ``credential`` resolves the profile env and auth,
    credential variables and CLI home a launch would use
    (agents.launch_credential), asked only when there is a refusal to match;
    without it any refusal of this profile and home applies."""
    if profile is not None:
        from brindle import model_access

        denied = model_access.refused(profile, repo_root)
        if denied:
            return Health(REFUSED, None, f"model refused for this account ({denied.cause}; {denied.fix})")
    if installed:
        from brindle import providers

        probe_env = {**provider_homes.env_for(provider, config_home), **(env or {})} if config_home else env
        with (provider_homes.using(provider, config_home) if config_home is not None else nullcontext()):
            why = providers.unusable(provider, probe_env)
            signed_out = why and providers.signed_out(provider, probe_env)
        if why:
            return Health(SIGNED_OUT if signed_out else NOT_INSTALLED, None, why)
    now = _clock() if now is None else now
    for route, record in _applying_refusals(provider, env, auth, config_home, credential).items():
        refused_at = _refused_at(record)
        if provider == "opencode":
            # Each upstream's refusal runs out by itself, and one of another upstream doesn't
            # hold a model that names its own.
            from brindle import opencode

            named = opencode.model_arg(model)   # as the launch names it: a bare alias has an upstream too
            upstream = named.partition("/")[0] if named and "/" in named else None
            refused_at = max((at for name, (at, _) in _upstreams(record).items()
                              if now < at + REFUSED_SECONDS and (upstream is None or name in ("", upstream))),
                             default=None)
        if refused_at is None or now >= refused_at + REFUSED_SECONDS:
            continue
        changed = isinstance(record, dict) and (_stored_key_changed(record) or (
            isinstance(home := record.get("login_home"), str) and _login_changed(provider, home, refused_at)))
        if not changed or not _clear_changed_credential(provider, route, record):
            return Health(REFUSED, refused_at + REFUSED_SECONDS,
                          f"{quota.NAMES.get(provider, provider)} is out for refused credentials (sign in again)")
    health = limit(provider, model, now=now, repo_root=repo_root, env=env, auth=auth)
    return _OK if health.state == CLOSING else health
