"""Moving an out-of-quota supervisor to another provider, and back.

When a session's supervisor hits its provider's subscription limit
(brindle.quota: a ``limited_until`` in the future, or an account-wide plan
window measured at 97% or more), brindle offers in the Inbox to carry the
session on with another provider that is installed, signed in and in quota.
Switch starts a new supervisor on that provider in the *same* workspace and
branch, hands it the session the way ``sessions.handover_to`` does (goal, milestones, workers,
queued tasks), and gives it a handoff note built from brindle's own records,
since the new CLI can't read the old one's conversation. Once the original
provider's limit resets, brindle offers to switch back the same way. With
quota_switch="auto", sweeps move a supervisor to the backup defined for it on
the Agents page (``backups``) and show a notice with an action to return early
instead of asking first; one with no usable backup is still offered a switch.
A forecast, one model's cap, a rate limit or an error never moves or offers
anything.

A switch leaves one supervisor running however it ends. The offer's row names
the new supervisor as soon as it has a row of its own, and the transaction
that moves the work also marks the switch done and the old supervisor paused.
``settle`` stops whichever of the two is left over, and each sweep settles
what a failure or a dead process left (``_recover``).

Records live in the ``provider_switches`` table (see db.py): one row per
offer, ``kind`` switch or back, ``state`` open -> switching -> done (or
dismissed / failed, or withdrawn once its limit is not confirmed: see
``withdraw_unconfirmed``). Pressing Switch claims the row with one UPDATE from
open to switching, so a second press (two windows, a double click) finds it
taken and gets the same supervisor back instead of starting another.

Every function takes ``now`` so tests drive it with a fake clock. Nothing
here calls a provider's backend: quota comes from brindle.quota, install and
sign-in from brindle.preflight.

See docs/provider-switch-design.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import uuid
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
from functools import cache
from itertools import islice
from pathlib import Path

from brindle import identity_lock, provider_health, quota, session_switch
from brindle.db import DB, Agent
from brindle.service.dto import InboxActionDTO, InboxChoiceDTO, InboxItemDTO

log = logging.getLogger(__name__)

# Providers that can run an interactive supervisor, in the order a tie in
# headroom is broken. Native (local model) is left out: see the design doc.
SUPERVISOR_PROVIDERS = ("claude", "codex", "antigravity", "opencode")

# Inbox card kinds (InboxItemDTO.kind); request_id carries the offer id.
KIND_OFFER = "provider_switch"
KIND_BACK = "provider_switch_back"

# What the handoff note quotes from brindle's records.
RECENT_MESSAGES = 10         # inbox rows to or from the old supervisor
TRANSCRIPT_TAIL_ENTRIES = 40  # text turns from the old supervisor's transcript (agents.transcript_file)
HANDOFF_PROMPT_BYTES = 64 * 1024
ORIGINAL_REQUEST = "provider-switch-original-request"
HANDOFF_ARCHIVE = "provider-switch-handoff:"
HANDOFF_STARTUP = "provider-switch-handoff-startup"
QUOTA_WAIT = "quota-wait"    # agent_marks: the session waits for quota (``quota_wait``)


@dataclass
class Offer:
    """A ``provider_switches`` row."""
    id: str
    root_id: str
    kind: str                    # switch | back
    from_provider: str
    to_provider: str
    state: str                   # open | switching | done | dismissed | failed | withdrawn
    limited_until: float | None
    new_root_id: str | None
    back_of: str | None
    created_at: float
    updated_at: float
    pause_pending: str | None = None


def _offer(row) -> Offer:
    """``row`` as an Offer. A database an earlier build opened can hold columns this one has dropped."""
    return Offer(**{f.name: row[f.name] for f in fields(Offer)})


# -- detection -------------------------------------------------------------------


def quota_switch() -> str:
    """What a confirmed limit does: ask first, unless the person chose "auto"."""
    from brindle import config

    return "auto" if config.user_settings().get("quota_switch") == "auto" else "ask"


def _key_billed(profile) -> bool:
    """Conservatively exclude per-token routes from unattended switches."""
    from brindle import connections, pane_auth

    # OpenCode's stored model credentials may bill without an environment
    # key; there is no subscription billing signal for it here.
    if profile.auth == "api_key" or profile.api_key_env or profile.provider == "opencode":
        return True
    if profile.auth == "subscription":
        return False
    return (quota._key_billed(profile.provider)
            or any(profile.env.get(name) or os.environ.get(name)
                   for name in pane_auth.API_KEYS.get(profile.provider, ()))
            or connections._key(profile.provider)[0] is not None)


def _switch_health(provider, model, now, repo_root, env, auth, *, observe_quota=None):
    sweep = _current_sweep.get()
    full_cap = False

    def observe(reading):
        nonlocal full_cap
        if sweep:
            sweep.observe_quota(reading)
        if observe_quota:
            observe_quota(reading)
        full_cap = any(w.used >= 100 and w.resets_at is None and provider_health._window_applies(w, model)
                       for w in reading.windows)

    health = provider_health.limit(provider, model, now=now, repo_root=repo_root, env=env, auth=auth,
                                   observe_quota=observe)
    if (full_cap and health.state != provider_health.LIMITED
            and not quota._non_subscription_route(provider, repo_root=repo_root, env=env, auth=auth)):
        health = provider_health.Health(provider_health.LIMITED)
    if sweep:
        sweep.observe(health.until)
        if health.state == provider_health.CLOSING and health.until is not None:
            sweep.observe(health.until - provider_health.CLOSING_MIN_RESET_SECONDS)
    return health


def limited_until(provider: str, now: float, model: str | None = None, *,
                  repo_root: str | None = None, env: dict[str, str] | None = None,
                  auth: str | None = None) -> float | None:
    """When a target can serve again. Zero means a confirmed limit with unknown reset."""
    if provider not in SUPERVISOR_PROVIDERS:
        return None
    health = _switch_health(provider, model, now, repo_root, env, auth)
    return None if health.ok else health.until or 0.0


def _supervisor_route(provider: str, repo_root: str | None,
                      name: str | None = None) -> tuple[dict[str, str] | None, str | None]:
    """The supervisor's connection environment and auth from its profile."""
    from brindle import agents

    try:
        profile = agents.supervisor_launch_profile(provider, repo_root, name)
    except Exception:  # noqa: BLE001 - never fail switch checks over a missing profile
        return None, None
    return dict(profile.env) if profile.env else None, profile.auth


def _supervisor_model(provider: str, repo_root: str | None, name: str | None = None) -> str | None:
    """The model a supervisor on ``provider`` runs, for one-model caps; None
    when it can't be told."""
    from brindle import agents, autopilot

    try:
        profile = agents.supervisor_launch_profile(provider, repo_root, name)
    except (KeyError, OSError, ValueError):
        return None
    return autopilot.effective_profile_model(profile, repo_root) or None


def usable(provider: str, repo_root: str | None) -> bool:
    """Installed, turned on and signed in: ``preflight.check`` has nothing
    that would stop a launch on ``provider`` in ``repo_root``."""
    from brindle import preflight

    return provider in SUPERVISOR_PROVIDERS and not preflight.check(provider, repo_root)


def target_policy(repo_root: str | None):
    from brindle import airgap
    from brindle.config import load_repo_config
    from brindle.service.routing import RoutingPolicy

    cfg = load_repo_config(repo_root) if repo_root else None
    gate = RoutingPolicy.load(repo_root or "")
    return cfg, gate, not (gate.access.error or (cfg and airgap.enabled(cfg)))


def target_allowed(provider: str, gate) -> bool:
    return gate.access.offers_native() if provider == "native" else gate.access.allows(provider)


def target_profile(provider: str, repo_root: str | None, gate, *, name=None, agent_name=None):
    from brindle import agents
    from brindle.pro import managed_models

    profile = agents.supervisor_launch_profile(provider, repo_root, name, agent_name=agent_name)
    if gate.managed is not None:
        if managed_models.refusal(gate.managed, profile):
            return None
        profile = managed_models.apply_profile(gate.managed, profile)
    return profile


def target_model(profile, ws, gate) -> str | None:
    """The model a supervisor on ``profile`` would launch with in ``ws``. Under an
    org's model list, an unpinned profile is judged by the default its launch
    resolves. Without a list only a one-model cap depends on it, so that lookup
    is skipped and a model set in the session's environment is enough."""
    from brindle import agents, autopilot

    model = autopilot.effective_profile_model(profile, ws.repo_root, env={}) or None
    if model is None and gate.access.allowed_models is not None:
        try:
            model = agents.workspace_default_model(profile, ws, "interactive", None)
        except agents.AgentError:
            return None    # unknown, which the org's list refuses
    elif model is None:
        env = agents._inherited_environment(ws.tmux_session)
        model = autopilot.effective_profile_model(profile, ws.repo_root, env=env) or None
    return gate.access.launch_model(profile.provider, model)


def target_model_allowed(profile, model: str | None, repo_root: str | None, cfg, gate) -> bool:
    from brindle import policy

    kind = file_id = None
    if profile.provider == "native":
        from brindle.pro import team_policy

        kind = team_policy.native_kind(profile.api, profile.base_url, gate.access.managed_endpoint)
        file_id = team_policy.native_file_id(kind, model)
        if not gate.access.allows_native(profile.name, kind, model, file_id):
            return False
    elif not gate.access.allows_profile(profile.name, profile.provider, model):
        return False
    if cfg is None:
        return True
    info = policy.AssignInfo(repo_root=repo_root, profile=profile.name,
                             kind=kind, file_id=file_id,
                             provider=profile.provider, model=model, mode="handoff",
                             running_workers=0)    # a supervisor takes no worker slot
    return policy._decide("delegation", cfg, repo_root, lambda p: p.check_assign(info)).allowed


def backups(current: str, repo_root: str | None) -> list[str]:
    """The providers the supervisor's own order on the Agents page moves it to
    from ``current``, in that order: those of the models after its first. The
    first is no backup, so a session on a backup's provider isn't moved to it."""
    from brindle import agents

    own = [profile.provider for profile in agents.supervisor_backups(repo_root)] if repo_root else []
    return [p for p in dict.fromkeys(own) if p != current and p in SUPERVISOR_PROVIDERS]


def _automatic_target(targets: dict[str, bool], current: str, repo_root: str | None) -> str | None:
    """Where a supervisor on ``current`` may go unasked: its first defined
    backup that can run now and isn't billed per token."""
    sweep = _current_sweep.get()
    return next((p for p in (sweep.backups if sweep else backups)(current, repo_root)
                 if targets.get(p) is False), None)


# A session's worktree and tmux session: the settings in one and the environment
# of the other can both choose the model a supervisor launches with there.
Place = tuple[str, str]


def _targets(current: str, repo_root: str | None, now: float, *, place: Place | None = None,
             allow_limited: bool = False) -> dict[str, bool]:
    """Eligible targets, each with whether it bills per token: the supervisor's
    own backups in their order, then the rest by headroom with a stable
    provider tie break. Where switches are automatic the billed ones among
    the rest come last."""
    from brindle import agents
    from brindle.pro import managed_models

    cfg, gate, allowed = target_policy(repo_root)
    if not allowed:
        return {}
    automatic = quota_switch() == "auto"
    cwd, tmux_session = place or (None, "")
    ws = replace(agents._preview_workspace(repo_root or "", cwd), tmux_session=tmux_session)
    targets = []
    for provider in SUPERVISOR_PROVIDERS:
        if provider == current or (cfg and provider in cfg.exclude_providers):
            continue    # brindle never suggests an excluded provider; the person can still pick it (session_switch)
        if not target_allowed(provider, gate) or not usable(provider, repo_root):
            continue
        # Judge the identity a supervisor launched with this provider would use,
        # including a configured supervisor choice and the org's managed route.
        profile = target_profile(provider, repo_root, gate)
        if profile is None:
            continue
        route_env = dict(profile.env) if profile.env else None
        route = {"repo_root": repo_root, "env": route_env, "auth": profile.auth}
        if not allow_limited and limited_until(provider, now, **route) is not None:
            continue
        billed = managed_models.has_org_key(gate.managed, provider) or _key_billed(profile)
        model = target_model(profile, ws, gate)
        if not target_model_allowed(profile, model, repo_root, cfg, gate):
            continue
        if not allow_limited and model and limited_until(provider, now, model, **route) is not None:
            continue    # a cap on the model this supervisor would run
        if quota._non_subscription_route(provider, **route):
            q = None
        else:
            q = quota.get(provider, **{key: value for key, value in route.items() if value is not None})
        window = quota.fullest(q, now=now) if q else None
        if q and (sweep := _current_sweep.get()):
            sweep.observe_quota(q)
        if q and not allow_limited:
            serving, _, buffered = quota.effective_windows(q, now=now)
            if not buffered and any(w.used >= provider_health.CLOSING_PERCENT for w in serving):
                continue    # as full as what moves a supervisor away: it would only move again
        headroom = max(0.0, 100.0 - window.used) if window else 100.0
        targets.append((provider, billed, headroom))
    own = {provider: i for i, provider in enumerate(backups(current, repo_root))} if targets else {}
    targets.sort(key=lambda item: (own.get(item[0], len(own)), automatic and item[1], -item[2]))
    return {provider: billed for provider, billed, _ in targets}


# What the Inbox cards show is checked here, off the request path: per
# database (DB.path), (from provider, repo root, place, allow_limited) -> the
# targets ``_targets`` found then. maybe_offer records its own look and each
# sweep refreshes the lot when its inputs change, so ``inbox_items`` never runs
# preflight, profiles or policy itself. Pressing Switch checks again
# (``switch``). An offer no look has covered yet shows no card.
_card_targets: dict[str, dict[tuple[str, str | None, Place | None, bool], dict[str, bool]]] = {}


def _sweep_targets(current: str, repo_root: str | None, now: float, *, place: Place | None = None,
                   allow_limited: bool = False) -> dict[str, bool]:
    sweep = _current_sweep.get()
    find = sweep.targets if sweep else _targets
    return find(current, repo_root, now, place=place, allow_limited=allow_limited)


def _checked_targets(db: DB, current: str, repo_root: str | None, now: float, *,
                     place: Place | None = None, allow_limited: bool = False) -> dict[str, bool]:
    """``_targets``, remembered for this database's Inbox cards."""
    found = _sweep_targets(current, repo_root, now, place=place, allow_limited=allow_limited)
    _card_targets.setdefault(db.path, {})[(current, repo_root, place, allow_limited)] = found
    return found


# The switches whose notice the Inbox still shows: neither dismissed nor answered.
_NOTICES = ("kind='switch' AND state='done' "
            "AND NOT EXISTS (SELECT 1 FROM inbox_dismissed WHERE key='provider-switch-notice:' || provider_switches.id) "
            "AND NOT EXISTS (SELECT 1 FROM provider_switches AS back WHERE back.back_of=provider_switches.id)")


def _card_move(offer: Offer) -> tuple[str, str, bool]:
    """Where a card's Switch button goes: from, to, and whether that is a return, as a notice's is."""
    if offer.state == "done":
        return offer.to_provider, offer.from_provider, True
    return offer.from_provider, offer.to_provider, offer.kind == "back"


def _card_key(db: DB, offer: Offer) -> tuple[str, str | None, Place | None, bool] | None:
    root = db.get_agent(offer.new_root_id if offer.state == "done" else offer.root_id)
    if root is None or not _active_root(root):
        return None
    ws = db.get_workspace(root.workspace_id)
    source, _, back = _card_move(offer)
    return None if ws is None else (source, ws.repo_root, (ws.path, ws.tmux_session), back)


def check_cards(db: DB, now: float) -> None:
    """Look again at the targets of every open offer and notice, for ``inbox_items``."""
    checked: dict[tuple[str, str | None, Place | None, bool], dict[str, bool]] = {}
    for row in db.conn.execute(f"SELECT * FROM provider_switches WHERE state='open' OR ({_NOTICES})"):
        key = _card_key(db, _offer(row))
        if key is not None and key not in checked:
            checked[key] = _sweep_targets(key[0], key[1], now, place=key[2], allow_limited=key[3])
    _card_targets[db.path] = checked


def pick_target(current: str, repo_root: str | None, now: float, *, place: Place | None = None) -> str | None:
    """The provider to offer a supervisor on ``current``: usable, in quota,
    its own backups first, then most headroom (ties in SUPERVISOR_PROVIDERS
    order). None when no other provider qualifies."""
    if current not in SUPERVISOR_PROVIDERS:
        return None
    return next(iter(_targets(current, repo_root, now, place=place)), None)


def _account_limit(provider: str, now: float, repo_root: str | None, env: dict[str, str] | None,
                   auth: str | None) -> provider_health.Health | None:
    """``provider``'s account-wide limit, reached or measured at
    provider_health.CLOSING_PERCENT with its reset still a way off, or None."""
    if provider not in SUPERVISOR_PROVIDERS:
        return None
    health = _switch_health(provider, None, now, repo_root, env, auth)
    if health.state in (provider_health.RATE_LIMITED, provider_health.ERRORING):
        # These lift on their own, but say nothing about how full the plan is.
        return provider_health.closing(provider, now=now, repo_root=repo_root, env=env, auth=auth)
    return health if health.state in (provider_health.LIMITED, provider_health.CLOSING) else None


def confirmed_until(provider: str, now: float, *, repo_root: str | None = None,
                    env: dict[str, str] | None = None, auth: str | None = None) -> float | None:
    """When ``provider``'s confirmed account-wide limit lifts (0.0: unknown),
    or None while there is none: a recorded limit, or a plan window measured
    at 97% or more. Only this moves a supervisor away or offers to. A
    forecast, one model's cap, one 429 (``rate_limited``) or a run of errors
    (``erroring``) is no such limit: acting on those once offered every
    supervisor a switch while Claude was at 49%."""
    health = _account_limit(provider, now, repo_root, env, auth)
    return None if health is None else health.until or 0.0


def _active_root(root: Agent) -> bool:
    return (root.parent_id is None and root.mode == "interactive"
            and root.status not in ("paused", "done") and root.dismissed_at is None)


def out_of_quota(db: DB, root_id: str, now: float, *, recheck: bool = False) -> float | None:
    """When the supervisor ``root_id``'s provider is
    available again after a confirmed limit (``confirmed_until``), or None
    while there is none, or when ``root_id`` isn't an active session root (a
    worker, or a paused or done session). Dispatch can recheck the limit
    after claiming the offer lock."""
    root = db.get_agent(root_id)
    if root is None or not _active_root(root) or identity_lock.locked_by(root.id):
        return None
    ws = db.get_workspace(root.workspace_id)
    repo_root = ws.repo_root if ws else None
    route = (root.provider, repo_root, root.profile)
    sweep = _current_sweep.get()
    if sweep and not recheck:
        return sweep.confirmed(*route)
    env, auth = _supervisor_route(*route)
    return confirmed_until(root.provider, now, repo_root=repo_root, env=env, auth=auth)


# -- offers ----------------------------------------------------------------------


def get(db: DB, offer_id: str) -> Offer | None:
    row = db.conn.execute("SELECT * FROM provider_switches WHERE id=?", (offer_id,)).fetchone()
    return _offer(row) if row else None


def open_offer(db: DB, root_id: str) -> Offer | None:
    """The session's offer that is open or switching, if any."""
    row = db.conn.execute("SELECT * FROM provider_switches WHERE root_id=? "
                          "AND state IN ('open', 'switching')", (root_id,)).fetchone()
    return _offer(row) if row else None


def _record_wait(db: DB, root: Agent, repo_root: str, until: float, now: float) -> None:
    """Record that no provider can take the session (``quota_wait``), and
    publish it when that is new. One whose provider is only close to its limit
    is still working, not waiting."""
    from brindle import bus

    sweep = _current_sweep.get()
    env, auth = (sweep.route if sweep else _supervisor_route)(root.provider, repo_root, root.profile)
    limit = _account_limit(root.provider, now, repo_root, env, auth)
    if limit is None or limit.state != provider_health.LIMITED:
        return
    if sweep:
        sweep.waiting.add(root.id)
    stays = session_switch.stays(db, root.id)
    wait = json.dumps({"reset": until, "stays": stays})
    with db.tx() as c:
        if db.mark(root.id, QUOTA_WAIT) == wait:
            return
        db.set_mark_tx(c, root.id, QUOTA_WAIT, wait)
        if stays:
            bus.publish_agent(db, "provider_switch.waiting", root.id, reset=until, stays=True,
                              reason="Waiting for quota: a session from an accepted request stays on its provider.")
        else:
            bus.publish_agent(db, "provider_switch.waiting", root.id, reset=until,
                              reason="Waiting for quota or an eligible replacement provider.")


def _end_waits(db: DB, waits: list, waiting: set[str]) -> None:
    """End those of ``waits`` (the marks as the sweep began) that it didn't
    find still ``waiting``: the limit is gone, the session has an offer or
    moved on, or it is paused or pinned. One recorded since is kept."""
    from brindle import bus

    for root_id, wait in waits:
        if root_id in waiting:
            continue
        with db.tx() as c:
            if c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? AND value=?",
                         (root_id, QUOTA_WAIT, wait)).rowcount:
                bus.publish_agent(db, "provider_switch.wait_over", root_id)


def quota_wait(db: DB, root_id: str) -> dict | None:
    """What the session waits for, with no provider able to take it: ``reset``
    (0: not known) and ``stays`` (it must stay on its provider). None when it doesn't."""
    wait = db.mark(root_id, QUOTA_WAIT)
    return json.loads(wait) if wait else None


def maybe_offer(db: DB, root_id: str, now: float) -> Offer | None:
    """Offer once per confirmed limit, sharing an open offer across detections."""
    if session_switch.pinned_provider(db, root_id):
        return None
    if existing := open_offer(db, root_id):
        return existing
    until = out_of_quota(db, root_id, now)
    if until is None:
        return None
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if root is None or ws is None:
        return None
    target = (None if session_switch.stays(db, root_id)
              else next(iter(_checked_targets(db, root.provider, ws.repo_root, now, place=(ws.path, ws.tmux_session))), None))
    if not target:
        _record_wait(db, root, ws.repo_root, until, now)
        return None
    offer_id = uuid.uuid4().hex
    with db.tx() as c:
        if session_switch.pinned_provider(db, root_id):
            return None
        # Serialize the history check and insert: dismissals and failed starts
        # consume this limit, and concurrent detections share the active offer.
        # Follow handovers so an early switch back cannot repeat this limit.
        c.execute("INSERT OR IGNORE INTO provider_switches "
                  "(id, root_id, kind, from_provider, to_provider, state, limited_until, created_at, updated_at) "
                  "SELECT ?, ?, 'switch', ?, ?, 'open', ?, ?, ? WHERE NOT EXISTS "
                  "(SELECT 1 FROM provider_switches WHERE root_id IN ("
                  "WITH RECURSIVE lineage(id) AS (SELECT ? UNION "
                  "SELECT p.root_id FROM provider_switches p JOIN lineage l ON p.new_root_id=l.id "
                  "WHERE p.state='done') SELECT id FROM lineage) AND kind='switch' "
                  "AND state != 'withdrawn' AND from_provider=? AND limited_until=?)",
                  (offer_id, root_id, root.provider, target, until, now, now, root_id, root.provider, until))
    return open_offer(db, root_id)


def maybe_offer_back(db: DB, now: float, *, switch_id: str | None = None) -> list[Offer]:
    """For each done switch whose ``from_provider`` is in quota again and
    whose new supervisor is still the session's, a back offer (once: an
    open or dismissed back offer for that switch is not repeated).
    An explicit switch_id is the notice's action to return before reset."""
    from brindle import sessions

    offers = []
    rows = db.conn.execute("SELECT * FROM provider_switches WHERE kind='switch' AND state='done' "
                           "AND NOT EXISTS (SELECT 1 FROM provider_switches AS back "
                           "WHERE back.back_of=provider_switches.id) ORDER BY created_at, id").fetchall()
    for row in rows:
        original = _offer(row)
        if switch_id is not None and original.id != switch_id:
            continue
        root = db.get_agent(original.new_root_id) if original.new_root_id else None
        if (root is None or not _active_root(root)
                or root.provider != original.to_provider or identity_lock.locked_by(root.id)
                or session_switch.pinned_provider(db, root.id)):
            continue
        ap = db.get_autopilot(root.id)
        if (ap and sessions.handed_away(ap)) or open_offer(db, root.id) is not None:
            continue
        ws = db.get_workspace(root.workspace_id)
        if ws is None or original.from_provider not in _sweep_targets(
                root.provider, ws.repo_root, now, place=(ws.path, ws.tmux_session),
                allow_limited=switch_id is not None):
            continue
        offer_id = uuid.uuid4().hex
        with db.tx() as c:
            if session_switch.pinned_provider(db, root.id):
                continue
            # Check history inside the write transaction too: concurrent sweeps
            # share one offer, and every terminal state consumes the back offer.
            inserted = c.execute(
                "INSERT OR IGNORE INTO provider_switches "
                "(id, root_id, kind, from_provider, to_provider, state, limited_until, back_of, "
                "created_at, updated_at) SELECT ?, ?, 'back', ?, ?, 'open', ?, ?, ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM provider_switches WHERE back_of=?)",
                (offer_id, root.id, root.provider, original.from_provider, original.limited_until,
                 original.id, now, now, original.id)).rowcount
        if inserted:
            offers.append(get(db, offer_id))
    return offers


def dismiss(db: DB, offer_id: str, now: float) -> Offer:
    """Not now: the offer closes and isn't made again for this limit."""
    with db.tx() as c:
        c.execute("UPDATE provider_switches SET state='dismissed', updated_at=? "
                  "WHERE id=? AND state IN ('open', 'failed')", (now, offer_id))
    offer = get(db, offer_id)
    if offer is None:
        raise ValueError(f"no provider switch offer {offer_id}")
    return offer


def dismiss_notice(db: DB, offer_id: str) -> None:
    """Hide the completed-switch notice while preserving its recovery history."""
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)",
                  (f"provider-switch-notice:{offer_id}",))


def withdraw_unconfirmed(db: DB, now: float) -> list[str]:
    """Withdraw open switch offers whose limit isn't confirmed (any more): a
    withdrawn offer doesn't consume the limit, so reaching it offers again."""
    withdrawn = []
    for row in db.conn.execute("SELECT * FROM provider_switches "
                               "WHERE kind='switch' AND state='open'").fetchall():
        if identity_lock.locked_by(row["root_id"]):
            continue
        if out_of_quota(db, row["root_id"], now) is not None:
            continue
        with db.tx() as c:
            if c.execute("UPDATE provider_switches SET state='withdrawn', updated_at=? "
                         "WHERE id=? AND state='open'", (now, row["id"])).rowcount:
                withdrawn.append(row["id"])
    return withdrawn


def _retire_unknown_resets(db: DB, now: float) -> None:
    """Once the original route has quota again, its zero reset no longer identifies a live episode."""
    rows = db.conn.execute(
        "SELECT s.id, s.root_id, s.from_provider, a.profile, w.repo_root FROM provider_switches s "
        "JOIN agents a ON a.id=s.root_id JOIN workspaces w ON w.id=a.workspace_id "
        "WHERE s.kind='switch' AND s.limited_until=0 AND s.state IN ('done', 'failed', 'dismissed')"
    ).fetchall()
    for row in rows:
        if identity_lock.locked_by(row["root_id"]):
            continue
        route = (row["from_provider"], row["repo_root"], row["profile"])
        env, auth = _supervisor_route(*route)
        readings = []
        health = _switch_health(row["from_provider"], None, now, row["repo_root"], env, auth,
                                observe_quota=readings.append)
        if health.state == provider_health.LIMITED or not any(
                0 <= w.used < 100 and w.name is None for reading in readings for w in reading.windows):
            continue
        with db.tx() as c:
            c.execute("UPDATE provider_switches SET limited_until=NULL WHERE id=? AND limited_until=0", (row["id"],))


class _Sweep:
    def __init__(self, now: float) -> None:
        self.now = now
        self.next_check = float("inf")
        self.model = cache(_supervisor_model)
        self.route = cache(_supervisor_route)
        self.targets = cache(_targets)
        self.backups = cache(backups)
        self._limits: dict[tuple[str, str | None, str], float | None] = {}
        self.changed_offers: set[str] = set()
        self.waits: list[tuple[str, str]] = []    # the waits recorded as it began
        self.waiting: set[str] = set()    # the sessions this sweep found no provider for

    def confirmed(self, provider: str, repo_root: str | None, profile: str) -> float | None:
        route = (provider, repo_root, profile)
        if route not in self._limits:
            env, auth = self.route(*route)
            self._limits[route] = confirmed_until(provider, self.now, repo_root=repo_root, env=env, auth=auth)
        return self._limits[route]

    def observe(self, when: float | None) -> None:
        if when is not None and self.now < when < self.next_check:
            self.next_check = when

    def observe_quota(self, reading: quota.Quota) -> None:
        for window in reading.windows:
            self.observe(window.resets_at)
        if reading.windows and (reading.provider == "claude" or any(not w.resets_at for w in reading.windows)):
            self.observe(math.nextafter(reading.updated_at + quota.CLAUDE_FRESH_SECONDS, math.inf))


_current_sweep: ContextVar[_Sweep | None] = ContextVar("provider_switch_sweep", default=None)
_last_sweep: dict[str, tuple[tuple, float, float]] = {}


def _revision(path: Path) -> tuple[int, int, int] | None:
    try:
        revision = path.stat()
    except (OSError, ValueError):
        return None
    return revision.st_ino, revision.st_mtime_ns, revision.st_ctime_ns


def _readiness_paths() -> set[Path]:
    from brindle import keystore, provider_homes, providers, providers_install

    paths = providers_install.installation_paths()
    paths.add(keystore.key_revision_path())
    paths.add(providers._invalidation_file())
    paths.update(providers._invalidation_file(provider) for provider in SUPERVISOR_PROVIDERS)
    for provider in ("claude", "codex"):
        home = provider_homes.home(provider)
        if home is not None:
            paths.update(home / marker for marker in (
                provider_homes.LOGIN_STARTED, provider_homes.SIGNED_IN, provider_homes.SIGNED_OUT))
            paths.add(home / ("auth.json" if provider == "codex" else ".credentials.json"))
            paths.add(home / ("config.toml" if provider == "codex" else ".claude.json"))
    claude = provider_homes.source("claude")
    codex = provider_homes.source("codex")
    agy = Path(providers.agy_settings_path())
    claude_config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / provider_homes.CLAUDE_JSON
    paths.update((claude / ".credentials.json", claude_config,
                  codex / "auth.json", codex / "config.toml", agy, agy.parent))
    paths.update(map(Path, providers.managed_settings_paths()))
    if override := os.environ.get("BRINDLE_CODEX_AUTH"):
        paths.add(Path(override).expanduser())
    return paths


def _routing_paths(repos: set[str]) -> set[Path]:
    from brindle import airgap, config

    # Downloaded org policies and entitlements are atomically replaced here.
    paths = {config.user_config_path(), config.brindle_home() / "pro"}
    for repo in repos:
        scopes = config.scope_paths(repo)
        paths.update((scopes["repo"], scopes["local"], scopes["repo"].parent / airgap.POLICY_FILE))
    return paths


def _offer_inputs(db: DB) -> frozenset[tuple]:
    from brindle import sessions

    # A completed switch can still produce a back offer.
    return frozenset(tuple(row) for row in db.conn.execute(
        "SELECT s.id, s.state, s.kind, s.root_id, s.from_provider, s.to_provider, s.limited_until, "
        "s.new_root_id, s.updated_at, "
        "CASE WHEN a.state='blocked' AND substr(a.note, 1, length(?))=? THEN 1 ELSE 0 END "
        "FROM provider_switches AS s LEFT JOIN autopilot AS a ON s.state='done' AND a.root_id=s.new_root_id "
        "WHERE s.state IN ('open', 'switching') OR (s.kind='switch' AND s.state='done' AND s.id NOT IN ("
        "SELECT back_of FROM provider_switches WHERE back_of IS NOT NULL))",
        (sessions.HANDED_AWAY, sessions.HANDED_AWAY)))


def sweep(db: DB, now: float) -> list[Offer]:
    """New offers for active roots, or carry them out with automatic consent
    (only to the supervisor's own backup, and never to a route billed per
    token: those offers stay open for the person).
    Offers whose limit isn't confirmed (any more) are withdrawn first, so the
    first sweep after a start clears what an earlier build offered wrongly.
    What an earlier switch left half done is finished before anything else."""
    from brindle import provider_health, sessions, signin_pause

    _recover(db, now)
    sessions.recover_handovers(db)

    # Before the roots: a wait another process records for a root this sweep
    # doesn't know of yet is then not among those it may end.
    waits = [tuple(row) for row in db.marks_of_kind(QUOTA_WAIT)]
    # Read only the fields that affect route selection, without hydrating
    # Agent rows for workers or sessions that cannot switch.
    roots = tuple(tuple(row) for row in db.conn.execute(
        "SELECT a.id, a.provider, a.profile, w.repo_root FROM agents AS a "
        "LEFT JOIN workspaces AS w ON w.id=a.workspace_id "
        "WHERE a.parent_id IS NULL AND a.mode='interactive' "
        "AND NOT EXISTS (SELECT 1 FROM session_provider_pins WHERE agent_id=a.id) "
        "AND a.status NOT IN ('paused', 'done') AND a.dismissed_at IS NULL "
        "ORDER BY a.created_at, a.id"))
    paths = {quota.path(), provider_health.path(), signin_pause._path()}
    if roots:
        paths.update(_readiness_paths())
        paths.update(_routing_paths({repo for _, _, _, repo in roots if repo}))
    revisions = frozenset((path, _revision(path)) for path in paths)
    before = _offer_inputs(db)
    inputs = (revisions, roots, before)
    if (previous := _last_sweep.get(db.path)) is not None:
        old_inputs, checked_at, next_check = previous
        if inputs == old_inputs and checked_at <= now < next_check:
            return []

    current = _Sweep(now)
    current.waits = waits
    token = _current_sweep.set(current)
    try:
        automatic = bool(roots) and quota_switch() == "auto"
        offers = _run_sweep(db, current, roots, automatic)
        after = _offer_inputs(db)
    finally:
        _current_sweep.reset(token)

    # Remember our own offer changes. Changes from concurrent hooks must
    # still be handled on the next sweep.
    if all(row[0] in current.changed_offers for row in after ^ before):
        _last_sweep[db.path] = ((revisions, roots, after), now, current.next_check)
    else:
        _last_sweep.pop(db.path, None)
    return [] if automatic else offers


def _superseded(db: DB, current: _Sweep, offer: Offer, repo_root: str | None) -> bool:
    """Whether an open offer holds up a better one: a switch whose target is gone
    while another is eligible, or a return still waiting on the person when the
    session's provider hits its limit and a switch could go ahead unasked."""
    root = db.get_agent(offer.root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    targets = current.targets(offer.from_provider, repo_root, current.now, place=(ws.path, ws.tmux_session) if ws else None,
                              allow_limited=False)
    if offer.kind == "switch":
        return bool(targets) and offer.to_provider not in targets
    return (_automatic_target(targets, offer.from_provider, repo_root) is not None
            and targets.get(offer.to_provider) is not False
            and out_of_quota(db, offer.root_id, current.now) is not None)


def _run_sweep(db: DB, current: _Sweep, roots: tuple, automatic: bool) -> list[Offer]:
    from brindle import agents

    now = current.now
    _retire_unknown_resets(db, now)
    current.changed_offers.update(withdraw_unconfirmed(db, now))
    offers = maybe_offer_back(db, now)
    for offer in offers:
        current.changed_offers.add(offer.id)
        if offer.back_of:
            current.changed_offers.add(offer.back_of)
    for root_id, _, _, repo_root in roots:
        existing = open_offer(db, root_id)
        if (automatic and existing is not None and existing.state == "open" and existing.kind == "switch"
                and out_of_quota(db, root_id, now) != existing.limited_until):
            dismiss(db, existing.id, now)
            current.changed_offers.add(existing.id)
            existing = None
        if (automatic and existing is not None and existing.state == "open"
                and _superseded(db, current, existing, repo_root)):
            with db.tx() as c:
                c.execute("UPDATE provider_switches SET state='withdrawn', updated_at=? WHERE id=? AND state='open'",
                          (now, existing.id))
            current.changed_offers.add(existing.id)
            existing = open_offer(db, root_id)    # still there if the person just pressed Switch
        if existing is not None:
            if automatic and existing.state == "open" and existing not in offers:
                offers.append(existing)
            continue
        if offer := maybe_offer(db, root_id, now):
            offers.append(offer)
            current.changed_offers.add(offer.id)
    if automatic:
        for offer in offers:
            root = db.get_agent(offer.root_id)
            ws = db.get_workspace(root.workspace_id) if root else None
            repo_root = ws.repo_root if ws else None
            targets = current.targets(offer.from_provider, repo_root, now, place=(ws.path, ws.tmux_session) if ws else None,
                                      allow_limited=offer.kind == "back")
            if (targets.get(offer.to_provider) if offer.kind == "back" else
                    targets and _automatic_target(targets, offer.from_provider, repo_root) is None):
                continue    # billed per token, or no backup of its own can run: the open card asks
            if offer.kind == "back":
                route = (offer.to_provider, repo_root, agents.SUPERVISOR)
                model = current.model(*route)
                env, auth = current.route(*route)
                if limited_until(offer.to_provider, now, model, repo_root=repo_root, env=env, auth=auth) is not None:
                    continue
            try:
                switch(db, offer.id, now, automatic=True)
            except agents.AgentError:
                # The failed row consumes this limit and exposes the failure.
                pass
            current.changed_offers.add(offer.id)
    _end_waits(db, current.waits, current.waiting)
    check_cards(db, now)
    return offers


# -- handoff ---------------------------------------------------------------------


def _prompt_budget() -> int:
    from brindle import pidctl

    # Windows quotes the entire command again in its pane launcher. Leave
    # space for quoting and provider flags, then check the actual argv there.
    return 12 * 1024 if pidctl.WINDOWS else HANDOFF_PROMPT_BYTES


def handoff_preview(text: str) -> str:
    intro = ("[brindle provider handoff] Continue the transferred work. Call get_progress and list_agents.\n"
             "Read the full current and earlier handoffs with read_messages(handoff_offset=0).")
    if not text:
        return intro
    data = text.encode("utf-8")
    remaining = _prompt_budget() - len(intro.encode("utf-8")) - 2
    if len(data) > remaining:
        marker = "[Earlier handoff text omitted]\n"
        text = marker + data[-(remaining - len(marker)):].decode("utf-8", errors="ignore")
    return f"{intro}\n\n{text}"


def preview_digest(prompt: str) -> str:
    from brindle.prompt_answer import DELIVERY_LEAD
    from brindle.redact import mask

    return hashlib.sha256(mask(DELIVERY_LEAD.sub("", prompt, count=1)).strip().encode("utf-8")).hexdigest()


def handoff_entry(prompt: str) -> str:
    return f"{HANDOFF_ARCHIVE}{uuid.uuid4().hex}:{preview_digest(prompt)}"


def save_handoff(c, root_id: str, entry: str, text: str, request: str) -> None:
    c.execute("INSERT OR IGNORE INTO agent_marks VALUES (?, ?, ?)", (root_id, entry, text))
    c.execute("INSERT OR REPLACE INTO agent_marks VALUES (?, ?, ?)", (root_id, ORIGINAL_REQUEST, request))


def copy_handoffs(c, source_id: str, successor_id: str) -> None:
    c.execute("INSERT OR IGNORE INTO agent_marks (agent_id, kind, value) "
              "SELECT ?, kind, value FROM agent_marks WHERE agent_id=? AND kind GLOB ? ORDER BY rowid",
              (successor_id, source_id, HANDOFF_ARCHIVE + "*"))


def read_handoff(db: DB, root_id: str, offset: int) -> str:
    notes = db.conn.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind GLOB ? ORDER BY rowid DESC",
                            (root_id, HANDOFF_ARCHIVE + "*")).fetchall()
    return session_switch.instruction_text_page("\n\n".join(row[0] for row in notes), offset, "", "handoff_offset")


def _switch_predecessor(db: DB, root: Agent) -> Agent | None:
    """Find the startup handover's source when its transfer changed providers."""
    from brindle import sessions

    source = sessions.handover_source(root.task or "")
    if not source or db.mark(source, sessions.TRANSFERRED_TO) != root.id:
        return None
    previous = db.get_agent(source)
    return previous if previous and previous.provider != root.provider else None


def original_request(db: DB, root: Agent) -> str:
    seen = set()
    while True:
        seen.add(root.id)
        saved = db.mark(root.id, ORIGINAL_REQUEST)
        if saved is not None:
            return saved
        # Preserve the explicit note in an ordinary handover, or the full
        # text of a pasted or legacy prompt when there is no verified switch.
        previous = _switch_predecessor(db, root)
        if previous is None or previous.id in seen:
            return root.task or ""
        root = previous


def _archive_legacy_handoff(db: DB, root: Agent, note: str = "") -> str | None:
    entry = db.mark(root.id, HANDOFF_STARTUP)
    if entry:
        return db.mark(root.id, entry)
    if not root.task or not _switch_predecessor(db, root):
        return None
    with db.tx() as c:
        if entry := db.mark(root.id, HANDOFF_STARTUP):
            return db.mark(root.id, entry)
        # This startup may be the only surviving copy of the old source's context.
        entry = handoff_entry(handoff_preview(root.task) + note)
        save_handoff(c, root.id, entry, root.task, original_request(db, root))
        c.execute("INSERT INTO agent_marks VALUES (?, ?, ?)", (root.id, HANDOFF_STARTUP, entry))
    return root.task


def supervisor_resume_prompt(db: DB, root: Agent, note: str) -> str | None:
    if not root.task:
        return None
    if len(root.task.encode("utf-8")) > _prompt_budget():
        full = _archive_legacy_handoff(db, root, note)
        if full is not None:
            return handoff_preview(full) + note
    return root.task + note


def handoff_note(db: DB, root_id: str, now: float, *, moving_inbox: bool = False) -> str:
    """What the new supervisor is told, from brindle's records only: the
    goal and each milestone with its last result, the workers it inherits
    (id, profile, status, branch), queued tasks, the last RECENT_MESSAGES
    inbox messages to or from ``root_id``, and the text of the last
    TRANSCRIPT_TAIL_ENTRIES turns of its transcript when brindle knows the
    file (Claude's JSONL: user/assistant text blocks). Passed to
    ``sessions.handover_to`` as its ``note``, before the startup preview is shortened."""
    from brindle import agents, sessions

    root = db.get_agent(root_id)
    if root is None:
        raise agents.AgentError(f"no session {root_id}")
    ap = db.get_autopilot(root_id)
    request = original_request(db, root)
    recorded = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [f"Session {root_id}, recorded at {recorded}"]
    if request:
        lines.extend(("\nOriginal request:", request))
    if ap and ap.goal and ap.goal.strip() != request.strip():
        lines.extend(("\nGoal:", ap.goal))
    if ap and ap.detail:
        lines.extend(("\nGoal details:", ap.detail))
    if plans := sessions.live_plans(db, root_id):
        lines.append(f"\nPlans you inherit: {', '.join(plans)}. Read them with read_plan_state and read_plan.")
    milestones = [f"- {m.title} [{m.status}]\n{m.output or 'No result recorded.'}" for m in db.milestones(root_id)]
    lines.extend(("\nMilestones and last results:", *milestones))
    workers = []
    for worker in agents.tree(db, root_id)[1:]:
        ws = db.get_workspace(worker.workspace_id)
        workers.append(f"- {worker.id}: {worker.profile}, {worker.status}, branch {ws.branch if ws else '?'}")
    lines.extend(("\nWorkers:", *workers))
    tasks = [f"- {t.id} ({t.profile}): {t.task_text}" for t in db.list_tasks(state="pending") if t.caller_id == root_id]
    lines.extend(("\nQueued tasks:", *tasks))
    messages = db.conn.execute("SELECT sender_id, agent_id, body FROM inbox "
                               "WHERE (agent_id=? OR sender_id=?) AND (NOT ? OR agent_id!=? OR delivered_at IS NOT NULL) "
                               "AND NOT EXISTS (SELECT 1 FROM inbox_startup WHERE message_id=inbox.id) "
                               "ORDER BY created_at DESC, id DESC",
                               (root_id, root_id, moving_inbox, root_id))
    inbox = list(islice((f"- {msg['sender_id'] or 'brindle'} → {msg['agent_id']}: {msg['body']}" for msg in messages),
                       RECENT_MESSAGES + 1))
    lines.append("\nRecent inbox messages:")
    if len(inbox) > RECENT_MESSAGES:
        lines.append("[Older inbox messages omitted]")
    lines.extend(reversed(inbox[:RECENT_MESSAGES]))
    lines.extend(("\nRecent conversation:", *_transcript_tail(db, root)))
    return "\n".join(lines)


def _codex_startup_context(text: str) -> bool:
    text = text.strip()
    return ((text.startswith("<environment_context>\n") and text.endswith("\n</environment_context>"))
            or (text.startswith("# AGENTS.md instructions") and "\n\n<INSTRUCTIONS>\n" in text
                and text.endswith("\n</INSTRUCTIONS>")))


def _transcript_tail(db: DB, root: Agent) -> list[str]:
    """Only conversation text from the files already used for usage tracking."""
    from brindle import agents, provider_homes, usage
    from brindle.providers import NO_BROWSER_NOTE
    from brindle.web.chat import _claude_message

    tail: deque[str] = deque(maxlen=TRANSCRIPT_TAIL_ENTRIES)
    omitted = ["Transcript tail omitted: no readable conversation transcript verified for this session."]
    startup_prompts = [(root.task or "").strip()]
    digest = None
    if (entry := db.mark(root.id, HANDOFF_STARTUP)) and (archived := db.mark(root.id, entry)) is not None:
        digest = entry.rpartition(":")[2]
        if root.provider == "codex":
            startup_prompts.append(handoff_preview(archived).strip())
    first_user = True
    truncated = False
    try:
        if root.provider == "codex":
            # Usage tracking may infer a rollout from cwd/time. A handoff must
            # never export another session's text on that weaker association,
            # or look in whichever provider home happens to be current now.
            paths = []
            if root.session_ref and root.config_home is not None:
                home = Path(root.config_home) if root.config_home else provider_homes.source("codex")
                path = usage.find_codex_rollout(root.session_ref, None, root.created_at, home)
                if path:
                    paths = [path]
        else:
            paths = usage.agent_transcripts(db, root)
        # Claude's additional paths belong to subagents, not this conversation.
        if paths:
            with paths[0].open(encoding="utf-8", errors="replace") as transcript:
                if root.provider == "codex":
                    # Verify the header on the same open file used for the
                    # tail: a matching filename alone is not ownership proof.
                    try:
                        header = json.loads(transcript.readline())
                    except ValueError:
                        return omitted
                    meta = header.get("payload") if isinstance(header, dict) else None
                    if (not isinstance(meta, dict) or header.get("type") != "session_meta"
                            or meta.get("id") != root.session_ref):
                        return omitted
                for line in transcript:
                    if not line.endswith("\n"):
                        continue  # the CLI may still be writing this entry
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    message = _claude_message(entry)
                    if isinstance(entry, dict) and root.provider == "codex":
                        payload = entry.get("payload")
                        message = None
                        if (entry.get("type") == "response_item" and isinstance(payload, dict)
                                and payload.get("type") == "message"
                                and payload.get("role") in ("user", "assistant")):
                            content = payload.get("content")
                            blocks = [b["text"] for b in content
                                      if isinstance(b, dict) and b.get("type") in ("input_text", "output_text")
                                      and isinstance(b.get("text"), str)] if isinstance(content, list) else []
                            # Codex can group several generated fragments in one user entry.
                            if (first_user and payload["role"] == "user" and blocks and len(blocks) == len(content)
                                    and all(_codex_startup_context(block) for block in blocks)):
                                continue
                            text = "\n".join(blocks)
                            if text.strip():
                                message = {"role": payload["role"], "text": text.strip()}
                    elif isinstance(entry, dict) and root.provider == "antigravity":
                        # Usage-only events have no conversation text to carry.
                        role = {"USER_MESSAGE": "user", "PLANNER_RESPONSE": "assistant"}.get(entry.get("type"))
                        if role and isinstance(entry.get("text"), str) and entry["text"].strip():
                            message = {"role": role, "text": entry["text"].strip()}
                    if message:
                        text = message["text"]
                        if first_user and message["role"] == "user":
                            first_user = False
                            # Codex puts the sandbox note after the startup prompt, or alone without one;
                            # an older brindle put the profile first.
                            if root.provider == "codex" and text == NO_BROWSER_NOTE:
                                continue
                            submitted = text
                            if root.provider == "codex":
                                submitted = submitted.removesuffix(f"\n\n{NO_BROWSER_NOTE}")
                            task = submitted.removesuffix(agents.RESUME_NOTE)
                            wrapped = root.provider == "codex" and task != text
                            if any(startup and (task == startup or (wrapped and task.endswith(f"\n\n{startup}")))
                                   for startup in startup_prompts) or (digest and preview_digest(submitted) == digest):
                                continue
                        truncated |= len(tail) == TRANSCRIPT_TAIL_ENTRIES
                        tail.append(f"{message['role']}: {text}")
    except OSError:
        return ["Transcript tail omitted: the recorded transcript could not be read."]
    if truncated:
        return ["[Older conversation turns omitted]", *tail]
    return list(tail) or omitted


def switch_lock(db: DB, root_id: str, *, wait: bool = True):
    """Held for a whole switch of ``root_id``. Without ``wait``, BlockingIOError while one runs."""
    from brindle import pipeline

    key = hashlib.sha256(f"{Path(db.path).resolve()}\0{root_id}".encode()).hexdigest()
    return pipeline._file_lock("provider-switch-" + key, wait)


def switch_source(db: DB, root_id: str, *, fresh: bool = False, allow_paused: bool = False):
    from brindle import agents

    root = db.get_agent(root_id)
    paused = (root and allow_paused and root.status == "paused" and root.parent_id is None
              and root.mode == "interactive" and root.dismissed_at is None)
    if root is None or not (_active_root(root) or paused):
        raise agents.AgentError("the session can no longer switch providers")
    identity_lock.ensure(root, fresh=fresh)
    ws = db.get_workspace(root.workspace_id)
    if ws is None:
        raise agents.AgentError("the session's worktree no longer exists")
    return root, ws


def handover_supervisor(db: DB, root: Agent, ws, provider: str, now: float, *,
                        automatic: bool = False, pause_old: bool = True, fresh: bool = False,
                        before_release=None, worker_routes=None, note: str | None = None,
                        offer_id: str | None = None) -> Agent:
    from brindle import active_ping, sessions

    # A sweep continues the original launch. A manual switch uses the
    # surface that requested it.
    surface = active_ping.launch_surface(db, root.id if automatic else None)
    with active_ping.app_session_launch(surface == "app"):
        release = {"fresh": fresh, "before_release": before_release} if fresh or before_release is not None else {}
        if worker_routes is not None:
            release["worker_routes"] = worker_routes
        if offer_id is not None:
            release["offer_id"] = offer_id
        if note is None:
            _archive_legacy_handoff(db, root)
            note = handoff_note(db, root.id, now, moving_inbox=worker_routes is not None)
        return sessions.handover_to(db, root.id, ws, note,
                                    provider=provider, pause_old=pause_old, **release).agent


def record_launch(c, offer_id: str, new: Agent) -> None:
    """In the transaction that adds the row of the supervisor a switch is
    about to launch: from here a switch that goes no further can stop it."""
    c.execute("UPDATE provider_switches SET new_root_id=? WHERE id=?", (new.id, offer_id))


def record_transfer(db: DB, offer_id: str, old_root_id: str, new: Agent) -> None:
    """In the transaction that moves the work: the switch is done, and the old
    supervisor is no longer the session's, with its stop still owed."""
    from brindle import bus

    c = db.conn
    c.execute(f"UPDATE provider_switches SET state='done', new_root_id=?, to_provider=?, "
              f"pause_pending=(SELECT {db.PANE} FROM agents a WHERE a.id=?) WHERE id=?",
              (new.id, new.provider, old_root_id, offer_id))
    if c.execute("UPDATE agents SET status='paused', status_since=? WHERE id=? AND status IS NOT 'paused'",
                 (time.time(), old_root_id)).rowcount:
        bus.publish_agent(db, "agent.status", old_root_id, status="paused")


def settle(db: DB, offer_id: str) -> None:
    """Stop the supervisor a finished switch left over, with its switch lock
    held: the one it launched but gave no work, or the old one once the work
    has moved. One the person has resumed since, in another pane, is theirs
    to keep: that is read again just before the stop, with no resume under
    way. What can't be stopped stays recorded for the next sweep."""
    from brindle import agents

    row = db.conn.execute("SELECT * FROM provider_switches WHERE id=?", (offer_id,)).fetchone()
    if row is None:
        return
    try:
        if row["state"] in ("failed", "dismissed") and (unused := row["new_root_id"]):
            with agents.resume_lock(unused, wait=False):
                if db.unused_launch(unused):
                    if len(agents.tree(db, unused)) > 1:
                        agents.pause(db, unused, stop_local_models=False)    # it had started work: kept, stopped
                    else:
                        agents.kill(db, unused)
                with db.tx() as c:
                    c.execute("UPDATE provider_switches SET new_root_id=NULL, pause_pending=NULL "
                              "WHERE id=? AND state IN ('failed', 'dismissed')", (offer_id,))
        elif row["state"] == "done" and row["pause_pending"] is not None:
            with agents.resume_lock(row["root_id"], wait=False):
                if db.conn.execute(
                        "SELECT 1 FROM agents a JOIN agent_marks m ON m.agent_id=a.id AND m.kind='session-transferred-to' "
                        f"WHERE a.id=? AND {db.PANE}=?", (row["root_id"], row["pause_pending"])).fetchone():
                    agents.pause(db, row["root_id"], stop_local_models=False)
                with db.tx() as c:
                    c.execute("UPDATE provider_switches SET pause_pending=NULL WHERE id=?", (offer_id,))
        elif row["state"] in ("failed", "dismissed", "withdrawn") and row["pause_pending"] is not None:
            with db.tx() as c:      # it launched nothing: only the held queue was owed
                c.execute("UPDATE provider_switches SET pause_pending=NULL WHERE id=?", (offer_id,))
    except Exception:  # noqa: BLE001 - the switch's own outcome stands, and the next sweep tries again
        log.exception("brindle: couldn't stop the supervisor left over by provider switch %s", offer_id)


def _fail(db: DB, offer: Offer, now: float, state: str = "failed") -> None:
    """End a switch that didn't move the work, with its lock held: one still
    'switching' is failed (or withdrawn), the session's held mail and chat go
    to the supervisor that keeps it, and what the switch launched stops.
    ``pause_pending`` is set until all that is done, even with nothing to stop,
    so the next sweep finishes it if this process dies first."""
    from brindle import bus

    with db.tx() as c:
        ended = c.execute("UPDATE provider_switches SET state=?, pause_pending=COALESCE(pause_pending, ''), updated_at=? "
                          "WHERE id=? AND state='switching'", (state, now, offer.id)).rowcount
    if ended and state == "failed":
        bus.publish_agent(db, "provider_switch.failed", offer.root_id, offer_id=offer.id)
    release_held(db, offer.root_id)
    settle(db, offer.id)


def release_held(db: DB, root_id: str) -> None:
    """Deliver what waited for the switch of ``root_id`` to the supervisor it
    leaves at work, old or new: the mail, and the oldest chat message, which
    an idle supervisor has no turn's end to release."""
    from brindle import agents, chat

    root = db.get_agent(db.live_recipient(root_id))
    if root is None or not _active_root(root):
        return
    try:
        agents.flush(db, root.id)
        chat.release(db, root.id)
    except Exception:  # noqa: BLE001 - still queued: the next delivery takes it
        log.exception("brindle: couldn't deliver what a provider switch of %s held", root_id)


def _recover(db: DB, now: float) -> None:
    """Finish the switches a failure or a dead process left half done."""
    for row in db.conn.execute(
            "SELECT id, root_id FROM provider_switches WHERE state='switching' OR pause_pending IS NOT NULL "
            "OR (state IN ('failed', 'dismissed') AND new_root_id IS NOT NULL)").fetchall():
        try:
            with switch_lock(db, row["root_id"], wait=False):
                offer = get(db, row["id"])
                if offer is not None and offer.state == "done":
                    release_held(db, offer.root_id)
                    settle(db, offer.id)
                elif offer is not None and offer.state in ("switching", "failed", "dismissed", "withdrawn"):
                    _fail(db, offer, now)   # its holder is gone: the lock was free
        except BlockingIOError:
            continue    # under way: it settles itself


def switch(db: DB, offer_id: str, now: float, *, automatic: bool = False) -> Agent:
    """Carry out a switch or back offer: claim it (open -> switching in one
    UPDATE), then ``sessions.handover_to`` with ``dest`` the old root's own
    workspace, ``provider=offer.to_provider`` and ``handoff_note`` as the
    note; the transaction that moves the work records ``new_root_id`` and
    state done, and the old supervisor is stopped after it. A claim that finds the
    row already switching or done returns that supervisor (waiting for an
    in-flight one) and starts nothing. A failed start marks it failed, stops
    what it launched and reopens nothing: the person sees the failure on the card."""
    from brindle import agents, session_switch

    offer = get(db, offer_id)
    if offer is None:
        raise agents.AgentError(f"no provider switch offer {offer_id}")
    # Keep the lock until the result is durable. Other presses wait here,
    # without holding a database transaction or interrupting the first start.
    with switch_lock(db, offer.root_id):
        offer = get(db, offer_id)
        if offer is None:
            raise agents.AgentError(f"no provider switch offer {offer_id}")
        if offer.state == "done":
            new = db.get_agent(offer.new_root_id) if offer.new_root_id else None
            if new is None:
                raise agents.AgentError("the switched supervisor no longer exists")
            return new
        if offer.state == "switching":
            # Acquiring the lock means the previous holder exited without
            # recording its result. Never launch a replacement for that start.
            _fail(db, offer, now)
            raise agents.AgentError("the provider switch was interrupted; check the session before continuing")
        # What is being typed to the supervisor goes in first, and is off its
        # queue, before the claim holds the rest for whoever is left.
        with agents.delivery_lock(offer.root_id), db.tx() as c:
            session_switch.check_incoming_claim(db, offer.root_id)
            if session_switch.pinned_provider(db, offer.root_id):
                raise agents.AgentError("the session is pinned to its provider")
            claimed = c.execute("UPDATE provider_switches SET state='switching', updated_at=? "
                                "WHERE id=? AND state='open'", (now, offer_id)).rowcount
        if not claimed:
            raise agents.AgentError(f"provider switch offer is {offer.state}")
        ends_as = "failed"
        try:
            root, ws = switch_source(db, offer.root_id)
            if root.provider != offer.from_provider:
                raise agents.AgentError("the session can no longer switch providers")
            # An offer can outlive its limit until the next sweep: a press then moves nothing.
            if offer.kind == "switch" and not automatic and out_of_quota(db, root.id, now, recheck=True) is None:
                ends_as = "withdrawn"
                raise agents.AgentError(f"{quota.NAMES.get(root.provider, root.provider)} is no longer at its limit, "
                                        "so the session stays on it")
            session_switch.check_transfer_source(db, root.id)
            _archive_legacy_handoff(db, root)   # the note reads what this saves
            note = handoff_note(db, root.id, now, moving_inbox=True)
            targets = _targets(root.provider, ws.repo_root, now, place=(ws.path, ws.tmux_session), allow_limited=offer.kind == "back")
            if automatic and offer.kind == "switch":
                target = _automatic_target(targets, root.provider, ws.repo_root)
                if target is None:
                    ends_as = "withdrawn"
                    until = out_of_quota(db, root.id, now, recheck=True)
                    if until is not None and not targets:
                        _record_wait(db, root, ws.repo_root, until, now)
                    raise agents.AgentError("no automatic switch target is currently available")
                offer = replace(offer, to_provider=target)
            elif offer.to_provider not in targets or (automatic and targets[offer.to_provider]):
                raise agents.AgentError("the target provider is no longer available for this session")
            if automatic and offer.kind == "switch" and (
                    quota_switch() != "auto" or out_of_quota(db, root.id, now, recheck=True) != offer.limited_until):
                ends_as = "withdrawn"
                raise agents.AgentError("the automatic quota handoff is no longer current")
            new = handover_supervisor(db, root, ws, offer.to_provider, now, automatic=automatic, note=note,
                                      pause_old=False, offer_id=offer_id)
        except BaseException:
            _fail(db, offer, now, ends_as)
            raise
        release_held(db, offer.root_id)
        settle(db, offer_id)
        return new


def switch_back(db: DB, offer_id: str, now: float) -> Agent:
    """``switch`` for a back offer (kind back): the session returns to the
    provider it started on, in the same workspace."""
    from brindle import agents

    offer = get(db, offer_id)
    if offer is None or offer.kind != "back":
        raise agents.AgentError(f"no provider switch-back offer {offer_id}")
    return switch(db, offer_id, now)


# -- inbox -----------------------------------------------------------------------


NOTICE_PREFIX = "notice: "  # marks a completed-switch notice's detail: "notice: from → to · HH:MM"


SESSIONS_MARK = " sessions: "  # a card for several sessions ends "· <n> sessions: <id>, <id>"
WORKERS_MARK = " workers: "    # workers paused on the same limit: "· <n> workers: <id>, <id>"


@dataclass
class _Alert:
    """One Inbox card: everything waiting on the person about one limit (a
    provider, or one model's cap, until one reset). Its members are the
    same whichever repo's Inbox shows it, and one answer goes to them all."""
    kind: str                                    # limit | back | failed
    offers: list = field(default_factory=list)   # (Offer, root, ws): open switch (limit) or back offers
    notices: list = field(default_factory=list)  # (Offer, new root, ws): switches made on this limit
    workers: list = field(default_factory=list)  # (Handover, worker, ws, its own card): workers asking

    def repos(self) -> set:
        return {m[2].repo_root for m in self.offers + self.notices + self.workers}


def _alerts(db: DB, now: float) -> list[_Alert]:
    """Every card the Inbox shows about quota, in every repo: one per limit,
    keyed by provider and reset (``limited_until``; a worker's handover:
    its provider and ``until_ts``), whatever target each session would move
    to and whether it has switched already. Sessions offered a switch, the
    switches made (their notices) and the workers whose handover waits on
    the person (brindle.handover: a replacement billed per token, or a task
    out of handovers) all share it; a later session or worker on that limit
    joins it. The offers back once it resets share another, keyed by the
    provider back in quota. A failed switch is a card of its own. Reads only
    the database, quota.json and the targets the last sweep found
    (``check_cards``): never preflight, profiles or policy."""
    from brindle import handover, sessions

    checked = _card_targets.get(db.path, {})
    alerts: dict[tuple, _Alert] = {}

    def alert(key: tuple) -> _Alert:
        return alerts.setdefault(key, _Alert(key[0]))

    for row in db.conn.execute(
            f"SELECT * FROM provider_switches WHERE {_NOTICES} ORDER BY created_at, id"):
        offer = _offer(row)
        root = db.get_agent(offer.new_root_id) if offer.new_root_id else None
        ws = db.get_workspace(root.workspace_id) if root else None
        if (root is None or ws is None or root.status in ("paused", "done")
                or root.parent_id is not None or root.mode != "interactive" or root.dismissed_at is not None
                or root.provider != offer.to_provider or identity_lock.locked_by(root.id)
                or session_switch.pinned_provider(db, root.id)):
            continue
        ap = db.get_autopilot(root.id)
        if ap and sessions.handed_away(ap):
            continue
        alert(("limit", offer.from_provider, offer.limited_until)).notices.append((offer, root, ws))
    for row in db.conn.execute("SELECT * FROM provider_switches WHERE state IN ('open', 'failed') ORDER BY created_at, id"):
        offer = _offer(row)
        root = db.get_agent(offer.root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if root is None or ws is None or identity_lock.locked_by(root.id):
            continue
        if offer.state == "open" and session_switch.pinned_provider(db, root.id):
            continue
        if offer.state != "failed" and offer.kind == "switch" and (not _active_root(root) or root.provider != offer.from_provider
                                       or out_of_quota(db, root.id, now) is None):
            continue
        if offer.state != "failed" and offer.to_provider not in checked.get(
                (offer.from_provider, ws.repo_root, (ws.path, ws.tmux_session), offer.kind == "back"), ()):
            continue
        if offer.state == "failed":
            alert(("failed", offer.id)).offers.append((offer, root, ws))
        elif offer.kind == "back":
            alert(("back", offer.to_provider, offer.limited_until)).offers.append((offer, root, ws))
        else:
            alert(("limit", offer.from_provider, offer.limited_until)).offers.append((offer, root, ws))
    for h, worker, ws, card in handover.inbox_workers(db, None):
        key = ("limit", worker.provider, h.until_ts)
        alert(key).workers.append((h, worker, ws, card))
    return list(alerts.values())


def _alert_of(db: DB, member_id: str, now: float) -> _Alert | None:
    """The alert ``member_id`` (an offer or a handover) belongs to now."""
    for a in _alerts(db, now):
        if member_id in {m[0].id for m in a.offers + a.notices + a.workers}:
            return a
    return None


def group_of(db: DB, offer_id: str, now: float) -> list[Offer]:
    """The offers one answer on ``offer_id``'s card goes to, ``offer_id``'s
    own first: the alert's open offers, or its switches made when
    ``offer_id`` is one (a notice). Just that offer when no card shows it."""
    a = _alert_of(db, offer_id, now)
    members = ([] if a is None else [m[0] for m in a.offers] if offer_id in {m[0].id for m in a.offers}
               else [m[0] for m in a.notices])
    if not members:
        offer = get(db, offer_id)
        return [offer] if offer else []
    return sorted(members, key=lambda o: o.id != offer_id)


def workers_of(db: DB, member_id: str, now: float) -> list:
    """The handovers waiting on the person in ``member_id``'s alert (an
    offer's, or a handover's own first): what a workers' answer goes to."""
    a = _alert_of(db, member_id, now)
    return sorted((m[0] for m in a.workers), key=lambda h: h.id != member_id) if a else []


def _worker_choices(workers: list) -> list[InboxChoiceDTO]:
    """The workers' answers on an alert (brindle.handover.answer, given to
    each): continue on the replacement each was offered, wait, or stop."""
    picks = {h.to_profile for h, *_ in workers if h.to_profile}
    billed = " (billed per token)" if any(_bills(h, ws) for h, _, ws, _ in workers) else ""
    cont = ([InboxChoiceDTO(id="continue", label=(f"Continue on {next(iter(picks))}" if len(picks) == 1
                                                  else "Continue each on its replacement") + billed)]
            if picks else [])
    return cont + [InboxChoiceDTO(id="wait", label="Wait for its provider"), InboxChoiceDTO(id="stop", label="Stop")]


def _bills(h, ws) -> bool:
    """Whether continuing ``h``'s worker on its offered replacement bills per
    token, whatever paused it: an asking handover was paused for exactly
    that; one held after its last handover (brindle.handover.MAX_HOPS) may
    offer a billed replacement too, and Continue starts it with no other
    ask (``handover.per_token``, which counts what it can't tell as billed)."""
    from brindle import handover

    if not h.to_profile:
        return False
    return h.state == handover.ASKING or handover.per_token(h.to_profile, ws.repo_root)


def _worker_entry(h, worker: Agent, ws) -> str:
    """One worker as an alert lists it, with what continuing would mean:
    "w1 → developer-codex (billed per token)", or "w2 (out of handovers;
    could continue on developer-codex; billed per token)". No commas:
    entries are joined by them."""
    from brindle import handover

    cost = " (billed per token)" if _bills(h, ws) else ""
    if h.state == handover.ASKING:
        return f"{worker.id} → {h.to_profile}{cost}" if h.to_profile else f"{worker.id} (paused)"
    return (f"{worker.id} (out of handovers" + (f"; could continue on {h.to_profile}" if h.to_profile else "")
            + ("; billed per token" if cost else "") + ")")


def _to(shown: list) -> str:
    """Where an alert's sessions go: their targets, "+"-joined when they differ."""
    return "+".join(dict.fromkeys(o.to_provider for o, _, _ in shown))


def _billed_targets(db: DB, shown: list) -> list[str]:
    """The providers an alert's Switch button goes to that bill per token, as the last sweep found."""
    checked = _card_targets.get(db.path, {})
    found = []
    for offer, _, ws in shown:
        source, to, back = _card_move(offer)
        if offer.state != "failed" and to not in found and checked.get((source, ws.repo_root, (ws.path, ws.tmux_session), back), {}).get(to):
            found.append(to)
    return found


def inbox_items(db: DB, repo_root: str | None, *, now: float | None = None) -> list[InboxItemDTO]:
    """One Inbox card per alert (``_alerts``), shown in every repo one of
    its members is in, with all of its members. A limit with sessions to
    switch is KIND_OFFER (once they have all switched, the notice, KIND_BACK
    with NOTICE_PREFIX); one with only workers waiting is the handover card
    (brindle.handover's own, for one worker). ``request_id`` is the first
    member, ``detail`` "<from> → <to>" (a notice: "notice: <from> → <to> ·
    HH:MM"; <to> "+"-joins the targets when sessions go to different ones),
    then "· billed per token: <provider>" for those Switch goes to that are,
    then "· <n> sessions: <id> → <target>, ..." when it is for several and
    "· <n> workers: <entry>, ..." (``_worker_entry``: each worker's
    replacement and whether it bills per token); their answers are the
    card's ``choices``. ``action`` POST /v1/sessions/{root}/provider-switch
    on the first session; an answer there goes to the whole card
    (``group_of``, ``workers_of``)."""
    now = time.time() if now is None else now
    items = []
    for a in _alerts(db, now):
        if repo_root is not None and repo_root not in a.repos():
            continue
        if a.kind == "manual":
            items.append(a.workers[0][3])
            continue
        workers = (f" · {len(a.workers)}{WORKERS_MARK}" + ", ".join(_worker_entry(h, w, ws) for h, w, ws, _ in a.workers)
                   if a.workers else "")
        choices = _worker_choices(a.workers) if a.workers else None
        shown = a.offers or a.notices
        if not shown:   # workers only: brindle.handover's card, for all of them
            # Its Continue says whether it bills, held or asking alike (``_bills``).
            card = a.workers[0][3].model_copy(update={"choices": choices})
            if len(a.workers) > 1:
                card = card.model_copy(update={
                    "reason": f"{len(a.workers)} workers stopped at their provider's limit; "
                              + card.reason[0].lower() + card.reason[1:],
                    "detail": (card.detail or "") + workers, "choices": choices})
            items.append(card)
            continue
        offer, root, ws = shown[0]
        to = _to(shown)
        # Each session with the provider it moves (or moved) to: they can differ.
        many = (f" · {len(shown)}{SESSIONS_MARK}" + ", ".join(f"{r.id} → {o.to_provider}" for o, r, _ in shown)
                if len(shown) > 1 else "")
        billed = "+".join(_billed_targets(db, shown))
        marked = f" · billed per token: {billed}" if billed else ""
        if not a.offers:
            reset = time.strftime("%H:%M", time.localtime(offer.limited_until)) if offer.limited_until else "unknown"
            kind = KIND_BACK
            when = f"resets at {reset}" if offer.limited_until else "has no known reset"
            reason = (f"Switched {'to' if len(shown) == 1 else f'{len(shown)} sessions to'} {to.replace('+', ' and ')} "
                      f"· {offer.from_provider}'s limit {when}")
            detail = (f"{NOTICE_PREFIX}{offer.from_provider} → {to}"
                      + (f" · {reset}" if offer.limited_until else " · reset unknown") + marked + many + workers)
        else:
            kind = KIND_BACK if offer.kind == "back" else KIND_OFFER
            switched = f" ({len(a.notices)} switched already)" if a.notices else ""
            reason = ("Provider switch failed. Check the session before continuing." if a.kind == "failed"
                      else "Switch provider or choose Not now"
                      + (f" for {len(shown)} sessions" if len(shown) > 1 else "") + switched)
            detail = f"{offer.from_provider} → {to}" + marked + many + workers
            if offer.limited_until == 0:
                reason += " (reset unknown)"
        items.append(InboxItemDTO(kind=kind, reason=reason, detail=detail, choices=choices,
                                  agent_id=root.id, workspace_id=ws.id, root_id=root.id,
                                  request_id=offer.id, limited_until=offer.limited_until or None,
                                  action=InboxActionDTO(method="POST",
                                      path=f"/v1/sessions/{root.id}/provider-switch")))
    return items
