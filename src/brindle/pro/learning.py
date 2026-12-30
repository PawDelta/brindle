"""The hosted learner client: hosted learning for brindle Pro.

``"learning": "cloud"`` in a repo's ``.brindle/config.json`` selects it, and
the default ``"auto"`` selects it when the verified entitlement includes the
``learning`` feature (see ``brindle.plugins``). It is built in, not loaded from
an entry point. It answers ``suggest`` from the
hosted learner and, whenever that can't be used -- no ``learning`` feature in
the verified entitlement, offline, rate-limited, slow (more than
``SUGGEST_TIMEOUT``), or any error at all -- with no suggestion (None, so
brindle routes by weight as it would without a plugin). The learner itself only
ever runs on the server: nothing is learned on this machine. It never raises
into brindle.

What leaves the machine is fixed by :func:`record_payload` and
:func:`suggest_payload`: kind/size one-hots from :mod:`brindle.pro.features`,
the declared weight, profile names and their relative cost, outcome event
("reported", "review", "escalated", "merged", "removed_unmerged", "verdict",
"no_verdict") and counters (including elapsed ``wall_seconds`` on "reported"
and terminal events), an opaque ``repo_key`` and ``agent_ref``. On a worker
terminal event ("merged", "removed_unmerged") also, when this machine recorded
a routing decision for the worker, four coarse savings fields:
``baseline_profile`` (the profile brindle would have used without learning),
``learned`` (whether learning made the pick), ``cost_rank`` and
``baseline_cost_rank`` (0-16, the relative cost of the profile used and of the
baseline). Ticket size as two counts on every record and suggest
(``parts``, the bulleted or numbered items the task lists, 0-10, and
``files_declared``, 0-50). On terminal events the agent's real spend at list
price (``cost_usd``, left out when its price is unknown), and on a worker
terminal event its reviewers' (``review_cost_usd``, likewise),
``queue_seconds``, ``idle_seconds``, ``stalled`` and, when it produced nothing
usable, ``failure`` ("no_report", "idle" or "no_commits"). These newer fields
(``SIGNAL_KEYS``) go only to a server whose replies said ``"signals": 1`` or
more; an older one gets exactly the earlier payload. A worker removed
unmerged (or a reviewer ended without a verdict) while stopped for a provider
cause is never a "removed_unmerged", "no_verdict" or failure: to a server at
``"signals": 2`` it is an "interrupted" event with its ``cause``, and to an
older one nothing at all; at that level a merge also carries ``handovers``
and ``handed_from`` (the profile it took over from). To such a server a
suggest also carries the routing goal's ``weights`` ({cost, speed,
first_try}, after the org clamp; see :mod:`brindle.routing_goal`) when one is
set, else ``BALANCED_WEIGHTS``. At ``"signals": 3`` or higher, records can
include the run's provider and model, and suggestions can describe each
candidate's provider and model. Model IDs must be public IDs known to the
catalog and fit the wire format. Unrecognized IDs are sent as "other" and
missing model IDs are omitted.
Task text, file paths, repo paths and branch names stay on the machine.

``repo_key`` and ``agent_ref`` are HMACs under the active org's learning key
over the repo's identity (root commit, else normalized origin URL) and the
agent id; see :mod:`brindle.pro.orgkey`. Without an org key or a repo
identity, nothing is sent.

Records are sent from a small bounded queue by one background thread, so
brindle never waits on the network to record; when the queue is full, remote
records are dropped.
"""

from __future__ import annotations

import atexit
import logging
import queue
import re
import threading
import time
from typing import Callable

from brindle.learning import LearningPlugin, Outcome, TaskInfo
from brindle.model_names import canonical
from brindle.pro.features import KIND_WORDS, SIZES, count_parts, featurize
from brindle.pro.orgkey import OrgKey, OrgKeys, repo_identity

log = logging.getLogger(__name__)

FEATURE = "learning"
SUGGEST_TIMEOUT = 2.0
RECORD_TIMEOUT = 5.0
QUEUE_SIZE = 256
FLUSH_AT_EXIT = 2.0
FORBIDDEN_BACKOFF = 600.0      # after a 403, don't ask again for this long
ERROR_BACKOFF = 60.0           # after a transport error or a 429
DAILY_LIMIT_BACKOFF = 3600.0   # after the repo's daily event cap
WEIGHTS = ("light", "medium", "heavy", "advanced")
EVENTS = ("reported", "review", "escalated", "merged", "removed_unmerged", "verdict", "no_verdict",
          "interrupted")
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")   # dots: dev.gpt-sol, review.gpt.low
MAX_CANDIDATES = 16
PROVIDER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")

TERMINAL = ("merged", "removed_unmerged", "verdict", "no_verdict", "interrupted")
WORKER_TERMINAL = ("merged", "removed_unmerged")

RECORD_KEYS = frozenset({"org_id", "key_id", "repo_key", "agent_ref", "profile", "weight", "features", "event",
                         "approved", "checks_passed", "review_rounds", "escalations", "tokens",
                         "wall_seconds", "baseline_profile", "learned", "cost_rank",
                         "baseline_cost_rank", "parts", "files_declared", "cost_usd",
                         "review_cost_usd", "queue_seconds", "idle_seconds", "failure",
                         "stalled", "cause", "handovers", "handed_from", "provider", "model"})
# Sent only to a server that said (``"signals": 1`` or more in a 200 reply) it
# takes them: an older one rejects unknown keys.
SIGNAL_KEYS = frozenset({"parts", "files_declared", "cost_usd", "review_cost_usd", "queue_seconds",
                         "idle_seconds", "failure", "stalled"})
SIGNALS_VERSION = 1
# The "interrupted" event and these keys go only to a server at ``"signals": 2``
# or more; an older one hears nothing of a provider stop.
STOP_KEYS = frozenset({"cause", "handovers", "handed_from"})
STOP_SIGNALS = 2
MODEL_SIGNALS = 3
CAUSES = ("limit", "rate_limited", "signed_out", "provider_error", "not_installed")
GOAL_KEYS = ("cost", "speed", "first_try")     # suggest's ``weights``, in TaskInfo.weights' order
BALANCED_WEIGHTS = (0.45, 0.25, 0.30)          # what learning aims for when no routing goal is set
FAILURES = ("no_report", "idle", "no_commits")
MAX_DOLLARS = 10_000.0
MAX_SECONDS = 7 * 86400


# -- keys -----------------------------------------------------------------------------------------


def install_secret(store=None) -> bytes | None:
    """Deprecated: the pre-org-key per-install secret, read-only (never
    created, never used for remote calls). Kept for migration tooling."""
    from brindle.pro.orgkey import legacy_install_secret

    return legacy_install_secret(store)


# -- cost ------------------------------------------------------------------------------------------


# Output $/MTok at or under which a priced model ranks 1, then 2; above the last, 3.
RANK_BY_OUTPUT_PRICE = (5.0, 15.0)


def rank_for_price(price) -> int:
    """0 (free) to 3 (frontier) from a ``brindle.pricing.Price``."""
    if price.input == 0 and price.output == 0:
        return 0
    cheap, mid = RANK_BY_OUTPUT_PRICE
    return 1 if price.output <= cheap else 2 if price.output <= mid else 3


def cost_rank(name: str, repo_root: str) -> int:
    """0 (free/local) to 3 (frontier): the relative cost sent alongside the
    candidates so close calls can go to the cheaper profile. From the
    profile's model's real price (``brindle.pricing``) when brindle knows it,
    else guessed from the model's name."""
    from brindle import pricing
    from brindle.profiles import load_profile

    try:
        p = load_profile(name, repo_root)
    except Exception:  # noqa: BLE001 - an unknown profile is an average one
        return 2
    model = (p.model or "").lower()
    if pricing.is_local(p.base_url):
        return 0
    price = pricing.price_for(p.model, pricing.repo_overrides(repo_root))
    if price is not None:
        return rank_for_price(price)
    if any(s in model for s in ("haiku", "mini", "flash", "small")):
        return 1
    if any(s in model for s in ("opus", "fable", "gpt-5", "pro")):
        return 3
    return 2


# -- payloads ---------------------------------------------------------------------------------------


def one_hot(task: TaskInfo) -> dict[str, bool]:
    f = featurize(task.task, task.files)
    return {**{f"kind_{k}": f.kind == k for k in KIND_WORDS},
            **{f"size_{s}": f.size == s for s in SIZES}}


def _weight(task: TaskInfo) -> str | None:
    return task.weight if task.weight in WEIGHTS else None


def _count(v, hi: int) -> int:
    try:
        return max(0, min(int(v), hi))
    except (TypeError, ValueError):
        return 0


def _seconds(v) -> float:
    try:
        return float(max(0.0, min(float(v or 0), MAX_SECONDS)))
    except (TypeError, ValueError):
        return 0.0


def _dollars(v) -> float | None:
    """A dollar figure clamped and rounded for sending; None (left out) when unknown."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return round(max(0.0, min(float(v), MAX_DOLLARS)), 4)


def ticket_size(task: TaskInfo) -> dict[str, int]:
    """Counts describing the ticket's size beyond the size one-hot: listed parts and declared files."""
    return {"parts": count_parts(task.task), "files_declared": _count(len(task.files), 50)}


def _model_signal(provider: str | None, model: str | None) -> dict[str, str]:
    from brindle import model_catalog
    from brindle.providers import PROVIDERS

    if (not isinstance(provider, str) or not PROVIDER_RE.fullmatch(provider)
            or provider not in PROVIDERS):
        return {}
    if not isinstance(model, str) or not model:
        return {"provider": provider}
    with model_catalog.one_list():
        # Only the canonical catalog key goes on the wire, including for
        # aliases, dated IDs and models launched with an effort suffix.
        public = model_catalog.normalize(model)
        if public not in model_catalog.CATALOG or not MODEL_RE.fullmatch(public):
            public = "other"
    return {"provider": provider, "model": public}


def record_payload(key: OrgKey, identity: str, task: TaskInfo, outcome: Outcome,
                   review_rounds: int = 0, escalations: int = 0, decision=None,
                   cost=None, signals: int = 0) -> dict | None:
    """The exact body of ``POST /learning/record``, or None if it can't be
    sent without leaking (e.g. a profile name that isn't a plain identifier).
    On a terminal event, ``decision`` (this worker's local routing decision:
    ``baseline_profile`` and ``learned``) and ``cost`` (profile name -> rank)
    add the four coarse savings fields; without either they are omitted.
    ``signals`` is the level the server said it takes: ``SIGNAL_KEYS`` go
    from ``SIGNALS_VERSION``, an "interrupted" event and ``STOP_KEYS`` from
    ``STOP_SIGNALS`` (below it an "interrupted" event is sent as nothing),
    and provider/model from ``MODEL_SIGNALS``."""
    # TaskInfo.agent stays local until the server advertises support for it.
    # Build an explicit payload: older servers reject unknown keys.
    level = int(signals)
    if outcome.event == "interrupted" and level < STOP_SIGNALS:
        return None
    body = _record_body(key, identity, task, outcome, review_rounds, escalations, decision, cost)
    if body is not None and level < SIGNALS_VERSION:
        for k in SIGNAL_KEYS:
            body.pop(k, None)
    if body is not None and level < STOP_SIGNALS:
        for k in STOP_KEYS:
            body.pop(k, None)
    if body is not None and level >= MODEL_SIGNALS:
        body.update(_model_signal(task.provider, task.model))
    return body


def _record_body(key: OrgKey, identity: str, task: TaskInfo, outcome: Outcome,
                 review_rounds: int, escalations: int, decision, cost) -> dict | None:
    # History is kept under a profile's current id: one recorded under an old built-in id counts for the new one.
    profile = canonical(task.profile or "")
    if not profile or not PROFILE_RE.match(profile) or outcome.event not in EVENTS:
        return None
    body = {
        "org_id": key.org_id,
        "key_id": key.key_id,
        "repo_key": key.repo_key(identity),
        "profile": profile,
        "weight": _weight(task),
        "features": one_hot(task),
        "event": outcome.event,
        "checks_passed": bool(outcome.checks_passed),
        "review_rounds": _count(review_rounds, 50),
        "escalations": _count(escalations, 50),
        "tokens": _count(outcome.tokens, 1_000_000_000),
        "wall_seconds": _seconds(outcome.wall_seconds),
        **ticket_size(task),
    }
    if task.agent_id:
        body["agent_ref"] = key.agent_ref(task.agent_id)
    if outcome.event in ("review", "verdict") and isinstance(outcome.approved, bool):
        body["approved"] = outcome.approved
    if outcome.event == "interrupted":
        cause = getattr(outcome, "cause", None)
        if cause not in CAUSES:
            return None
        body["cause"] = cause
    handovers = _count(getattr(outcome, "handovers", 0), 50)
    handed_from = getattr(outcome, "handed_from", None)
    if isinstance(handed_from, str):
        handed_from = canonical(handed_from)
    if (outcome.event == "merged" and handovers and isinstance(handed_from, str)
            and PROFILE_RE.match(handed_from)):
        body.update(handovers=handovers, handed_from=handed_from)
    if outcome.event in TERMINAL:
        dollars = _dollars(getattr(outcome, "cost_usd", None))
        if dollars is not None:
            body["cost_usd"] = dollars
    if outcome.event in WORKER_TERMINAL:
        review_cost = _dollars(getattr(outcome, "review_cost_usd", None))
        if review_cost is not None:
            body["review_cost_usd"] = review_cost
        failure = getattr(outcome, "failure", None)
        failure = failure if failure in FAILURES and outcome.event == "removed_unmerged" else None
        body.update(queue_seconds=_seconds(getattr(outcome, "queue_seconds", 0)),
                    idle_seconds=_seconds(getattr(outcome, "idle_seconds", 0)),
                    stalled=failure is not None)
        if failure:
            body["failure"] = failure
        if decision is not None:
            # rounds counted in this process restart at 0 with it; the stored decision's don't
            body["review_rounds"] = max(body["review_rounds"],
                                        _count(getattr(decision, "review_rounds", 0), 50))
            body["escalations"] = max(body["escalations"],
                                      _count(getattr(decision, "escalations", 0), 50))
    if outcome.event in WORKER_TERMINAL and decision is not None and cost is not None:
        baseline = getattr(decision, "baseline_profile", None)
        if isinstance(baseline, str):
            baseline = canonical(baseline)
        if isinstance(baseline, str) and PROFILE_RE.match(baseline):
            try:
                ranks = (_count(cost(profile), 16), _count(cost(baseline), 16))
            except Exception:  # noqa: BLE001 - no savings fields rather than a failed record
                return body
            body.update(baseline_profile=baseline, learned=bool(getattr(decision, "learned", False)),
                        cost_rank=ranks[0], baseline_cost_rank=ranks[1])
    return body


def suggest_payload(key: OrgKey, identity: str, task: TaskInfo, candidates: list[str],
                    cost=None, default: str | None = None, signals: int = 0) -> dict | None:
    """The exact body of ``POST /learning/suggest``, or None to send nothing.
    ``default`` is the profile brindle would use without learning (the first
    candidate when not given). The ticket-size counts and the routing goal's
    ``weights`` (``BALANCED_WEIGHTS`` when none is set) go from ``SIGNALS_VERSION``,
    and candidate models from ``MODEL_SIGNALS``."""
    if not candidates or len(candidates) > MAX_CANDIDATES or len(set(candidates)) != len(candidates):
        return None
    if not all(isinstance(c, str) and PROFILE_RE.match(c) for c in candidates):
        return None
    default = default or candidates[0]
    if default not in candidates:
        return None
    body = {"org_id": key.org_id, "key_id": key.key_id,
            "repo_key": key.repo_key(identity), "weight": _weight(task),
            "features": one_hot(task), "candidates": list(candidates), "default": default}
    if signals >= SIGNALS_VERSION:
        body.update(ticket_size(task))
        weights = BALANCED_WEIGHTS if task.weights is None else task.weights
        body["weights"] = dict(zip(GOAL_KEYS, (round(float(w), 4) for w in weights)))
    if signals >= MODEL_SIGNALS:
        from brindle.profiles import load_profile

        models = {}
        for c in candidates:
            try:
                profile = load_profile(c, task.repo_root)
            except Exception:  # noqa: BLE001 - omit metadata for an unreadable profile
                continue
            model = _model_signal(profile.provider, profile.model)
            if "model" in model:
                models[c] = model
        if models:
            body["models"] = models
    if cost is not None:
        costs = {}
        for c in candidates:
            try:
                costs[c] = _count(cost(c), 16)
            except Exception:  # noqa: BLE001
                return body
        body["candidate_cost"] = costs
    return body


# -- the plugin ---------------------------------------------------------------------------------------


class _Unavailable(Exception):
    pass


def _local_decision(agent_id: str):
    """The routing decision this machine recorded for ``agent_id`` (brindle.savings)."""
    from brindle.db import DB

    db = DB()
    try:
        return db.routing_decision_for_agent(agent_id)
    finally:
        db.conn.close()


class CloudLearner(LearningPlugin):
    def __init__(self, repo_root: str, *, client=None,
                 store=None, key_store=None, org=None, cost: Callable[[str], int] | None = None,
                 start_thread: bool = True, decision_for=None) -> None:
        self.repo_root = repo_root
        self.decision_for = decision_for or _local_decision
        self.cost = cost or (lambda name: cost_rank(name, repo_root))
        self._client, self._store = client, store
        self.keys = OrgKeys(store=store, client=client, key_store=key_store)
        self._org_override = org
        self._identity: str | None = None
        self._backoff_until = 0.0
        # the signals level this server said it takes (0: none yet); until it says, send today's payload
        self.signals = 0
        self._lock = threading.Lock()
        self._counts: dict[str, list[int]] = {}      # agent id -> [review rounds, escalations]
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self.dropped = 0
        self._thread = None
        if start_thread:
            self._thread = threading.Thread(target=self._sender, name="brindle-pro-learning",
                                            daemon=True)
            self._thread.start()
            atexit.register(self.flush, FLUSH_AT_EXIT)

    # -- plumbing ----------------------------------------------------------------------

    def _deps(self):
        from brindle.pro import auth, credentials

        if self._store is None:
            self._store = credentials.default_store()
        if self._client is None:
            creds = self._store.load() or {}
            self._client = auth.Client(creds.get("base_url"),
                                       auth.UrllibTransport(timeout=RECORD_TIMEOUT))
        return self._client, self._store

    def identity(self) -> str | None:
        if self._identity is None:
            self._identity = repo_identity(self.repo_root)
        return self._identity

    def org(self) -> str | None:
        """The active org when the verified entitlement includes hosted
        learning, else None (always None in air-gap mode, so nothing is
        sent). Offline verification only."""
        from brindle import airgap

        if airgap.enabled() or time.time() < self._backoff_until:
            return None
        try:
            if self._org_override is not None:
                return self._org_override()
            from brindle.pro import license

            ent = license.current(refresh=False, store=self._store)
            return ent.org_id if FEATURE in ent.features and not ent.in_grace else None
        except Exception:  # noqa: BLE001 - fail closed: send nothing
            return None

    def active(self) -> bool:
        return self.org() is not None

    def key(self, org: str) -> OrgKey:
        return self.keys.get(org)

    def _post(self, org: str, path: str, body: dict) -> dict:
        from brindle.pro import auth

        client, store = self._deps()
        try:
            status, resp = auth.authed(client, store, "POST", path, auth.JSONBody(body))
        except auth.TransportError:
            self._backoff_until = time.time() + ERROR_BACKOFF
            raise _Unavailable("offline")
        if isinstance(resp, dict) and "key_id" in resp:
            self.keys.note_key_id(org, resp.get("key_id"))
        if status == 200:
            level = resp.get("signals") if isinstance(resp, dict) else None
            self.signals = (max(0, level) if isinstance(level, int) and not isinstance(level, bool)
                            else 0)
            return resp
        if status == 409 and resp.get("error") in ("stale_key", "key_rotated"):
            self.keys.note_key_id(org, resp.get("key_id") or "")
        elif status == 403:
            self._backoff_until = time.time() + FORBIDDEN_BACKOFF
        elif status == 429:
            daily = resp.get("error") == "daily_limit"
            self._backoff_until = time.time() + (DAILY_LIMIT_BACKOFF if daily else ERROR_BACKOFF)
        raise _Unavailable(f"HTTP {status}")

    # -- recording -------------------------------------------------------------------------

    def _rounds(self, task: TaskInfo, outcome: Outcome) -> tuple[int, int]:
        """(review rounds, escalations) so far for ``task``'s agent, this
        outcome included, counted here for the life of this process."""
        if not task.agent_id:
            return 0, 0
        counts = self._counts.setdefault(task.agent_id, [0, 0])
        if outcome.event == "review":
            counts[0] += 1
        elif outcome.event == "escalated":
            counts[1] += 1
        return counts[0], counts[1]

    def record(self, task: TaskInfo, outcome: Outcome) -> None:
        try:
            rounds, escalations = self._rounds(task, outcome)
            if not self.active():
                return
            item = (task, outcome, rounds, escalations)
            try:
                self.queue.put_nowait(item)      # the payload is built by the sender
            except queue.Full:
                self.dropped += 1
                return
            if outcome.event in TERMINAL and task.agent_id:
                self._mark_seeded(task.agent_id)
        except Exception:  # noqa: BLE001
            log.info("hosted learning record skipped", exc_info=True)

    def _mark_seeded(self, agent_id: str) -> None:
        """A terminal record is on its way live, so `brindle learning seed` must not resend it."""
        from brindle.db import DB

        try:
            db = DB()
            try:
                db.mark_agent_seeded(agent_id)
            finally:
                db.conn.close()
        except Exception:  # noqa: BLE001 - at worst seed sends a duplicate the server can dedupe
            log.info("could not mark decision as sent", exc_info=True)

    def inactive_reason(self) -> str | None:
        """Why hosted learning isn't active right now (None when it is)."""
        from brindle import airgap

        if airgap.enabled():
            return "brindle is in air-gap mode, which sends nothing"
        if time.time() < self._backoff_until:
            return "the learning server asked brindle to back off; try again later"
        if self.org() is not None:
            return None
        try:
            from brindle.pro import license

            ent = license.current(refresh=False, store=self._store)
        except Exception:  # noqa: BLE001
            return "you are not logged in to brindle Pro (`brindle account login`)"
        if FEATURE not in ent.features:
            return "your plan has no hosted learning (the `learning` entitlement; `brindle account upgrade`)"
        if ent.in_grace:
            return "your brindle Pro entitlement is in its grace period; log in again (`brindle account login`)"
        return "hosted learning is unavailable"

    def _send_one(self, item) -> None:
        try:
            org = self.org()
            identity = self.identity() if org else None
            if org is None or identity is None:
                return
            task, outcome, rounds, escalations = item
            decision = None
            if outcome.event in WORKER_TERMINAL and task.agent_id:
                try:
                    decision = self.decision_for(task.agent_id)
                except Exception:  # noqa: BLE001 - no decision on record: omit the savings fields
                    decision = None
            body = record_payload(self.key(org), identity, task, outcome, rounds, escalations,
                                  decision=decision, cost=self.cost, signals=self.signals)
            if body is not None:
                self._post(org, "/learning/record", body)
        except Exception as e:  # noqa: BLE001
            log.info("hosted learning record not sent (%s)", type(e).__name__)

    def seed(self, items) -> list[int]:
        """Send past finished decisions through the record path, inline and in order.
        ``items`` are ``(ref, TaskInfo, Outcome, decision)``; returns the ``ref``s the
        server took (a record that can't be built without leaking counts as taken: it
        would never be sendable). Stops at the first failed send, so the rest wait for
        the next run. Each body is exactly ``record_payload``'s."""
        org = self.org()
        identity = self.identity() if org else None
        if org is None or identity is None:
            return []
        done = []
        for ref, task, outcome, decision in items:
            body = record_payload(self.key(org), identity, task, outcome,
                                  decision.review_rounds, decision.escalations,
                                  decision=decision, cost=self.cost, signals=self.signals)
            if body is not None:
                try:
                    self._post(org, "/learning/record", body)
                except Exception as e:  # noqa: BLE001
                    log.info("hosted learning seed stopped (%s)", type(e).__name__)
                    break
            done.append(ref)
        return done

    def _sender(self) -> None:
        while True:
            body = self.queue.get()
            try:
                self._send_one(body)
            finally:
                self.queue.task_done()

    def flush(self, timeout: float = FLUSH_AT_EXIT) -> bool:
        """Wait up to ``timeout`` for queued records to be sent (or, with no
        sender thread, send them inline). True when the queue drained."""
        if self._thread is None:
            while True:
                try:
                    body = self.queue.get_nowait()
                except queue.Empty:
                    return True
                self._send_one(body)
                self.queue.task_done()
        deadline = time.monotonic() + timeout
        # Wait for the sender's task_done instead of polling: a poll that spins
        # takes the interpreter from the very thread it waits for.
        done = self.queue.all_tasks_done
        with done:
            while self.queue.unfinished_tasks:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done.wait(left)
            return not self.queue.unfinished_tasks

    # -- suggesting ---------------------------------------------------------------------------

    def _remote_pick(self, task: TaskInfo, candidates: list[str],
                     default: str) -> tuple[str, str | None, bool, str | None] | None:
        """(profile, reason, prior, note): ``default`` with no reason when the
        server kept it, the override and its reason otherwise. ``prior`` is
        the server's word that shared results were part of the evidence
        (older servers don't say: False); ``note`` its word on why it kept
        the default (older servers don't say: None)."""
        org = self.org()
        identity = self.identity() if org else None
        if org is None or identity is None:
            return None
        # The server knows profiles by their current ids: an old built-in id is sent
        # as its renamed one, and the server's pick goes back to the caller's spelling.
        spelled: dict[str, str] = {}
        for c in candidates:
            spelled.setdefault(canonical(c), c)
        body = suggest_payload(self.key(org), identity, task, list(spelled), self.cost,
                               canonical(default), signals=self.signals)
        if body is None:
            return None
        resp = self._post(org, "/learning/suggest", body)
        pick = resp.get("profile")
        if pick not in spelled:
            return None
        pick = spelled[pick]
        if resp.get("overrode") is not True or pick == default:
            note = resp.get("note")
            return default, None, False, (note[:200] if isinstance(note, str) and note else None)
        reason = resp.get("reason")
        return (pick, (reason[:200] if isinstance(reason, str) and reason else None),
                resp.get("prior") is True, None)

    def suggest(self, task: TaskInfo, candidates: list[str],
                default: str | None = None) -> str | None:
        """The server's pick (``default`` when it keeps it; ``last_reason``
        says why when it overrides), or None when it can't be asked."""
        self.last_reason = None
        self.last_prior = False
        self.last_note = None
        default = default or (candidates[0] if candidates else "")
        pick = None
        try:
            if candidates and default in candidates and self.active():
                result: list = []
                th = threading.Thread(
                    target=lambda: result.append(self._safe_remote(task, candidates, default)),
                    daemon=True)
                th.start()
                th.join(SUGGEST_TIMEOUT)
                got = result[0] if result else None
                if got:
                    pick, self.last_reason, self.last_prior, self.last_note = got
        except Exception:  # noqa: BLE001
            pick = None
        return pick

    def _safe_remote(self, task, candidates, default):
        try:
            return self._remote_pick(task, candidates, default)
        except Exception as e:  # noqa: BLE001
            log.info("hosted suggest unavailable (%s)", type(e).__name__)
            return None

    # -- reporting ------------------------------------------------------------------------------

    def report(self) -> str:
        state = ("active" if self.active() else
                 "inactive (not logged in, offline, or your plan lacks hosted learning)")
        return (f"cloud learning: {state}\n"
                "The learner runs on the server; nothing is learned on this machine.")
