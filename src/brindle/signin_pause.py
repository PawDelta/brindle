"""Pause agents whose provider's sign-in has gone, resume them when it's back.

Part of the cull sweep (``cull.sweep``), at most every ``INTERVAL`` seconds and
only while agents run (or some are paused for sign-in). For each provider with
such agents it asks the CLI who is signed in, through ``company_identity``:
Claude (``claude auth status``, or the cloud route's identity, probed again
only when the credential fingerprint changed) and Codex (``codex login
status``). Antigravity and gateway routes can't be verified and are skipped.

* Signed out: the provider's running agents are paused the way the managed
  rollout pauses them (``agents.pause_worker``: worktree, commits and CLI
  conversation kept), their supervisors and the session's chat are told, and
  they're listed by ``brindle doctor``.
* Wrong identity (a mismatch with the org policy): the same, only when the
  policy enforces (Enterprise); otherwise one warning per change.
* An undetermined answer (timeout, missing CLI) never pauses: one warning.
* Signed in again: the agents *this* module paused resume into their own
  conversations (``agents.resume``), never ones paused for other reasons, and
  only when the identity signed in now is the one the agent must come back
  under: the one it launched under (``record_launch``), else the one the org's
  setup expects. Another account (a personal login after the company one
  logged out) leaves them paused with a note. An agent with neither known is
  never resumed automatically: it stays paused, listed by doctor, until the
  person resumes it by hand. A conversation never continues under a different
  account.

State is ``$BRINDLE_HOME/signin-pause.json`` (0600): which agents were paused
and why, the identity each launched under, which of those were recorded while
no one was signed in to brindle (``unowned``: the account that signs in next
adopts them, see ``adopt``), and the warnings already given (so another
sweeping process doesn't repeat one). Identities are ids (Claude org,
AWS account and role, GCP project, Azure subscription), never tokens.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from brindle import agents, company_identity, company_login, config, filelock, private_file

log = logging.getLogger(__name__)

INTERVAL = 30.0
SETTLED_SWEEPS = 10     # determined answers in a row (~5 minutes) that end a spell of "can't verify"
STATE_FILE = "signin-pause.json"
NAMES = {"claude": "Claude", "codex": "Codex"}
CLOUD_ROUTES = ("bedrock", "vertex", "foundry")
ROUTED = CLOUD_ROUTES + ("gateway",)   # routes whose env, not the person's sign-in, picks the account
# The reason of an agent paused with no identity to come back under: never auto-resumed.
NO_IDENTITY = "paused at sign-out; resume it yourself once you've checked the account"

_last = 0.0
_cloud: dict[str, tuple[tuple, "Check", tuple | None]] = {}  # route -> (fingerprint, answer, access stamp)
_verified_claude: tuple[float | None, str, str | None, object, tuple] | None = None


def reset() -> None:
    global _last, _verified_claude
    _last = 0.0
    _cloud.clear()
    _verified_claude = None


@dataclass
class Check:
    kind: str            # ok | signed_out | undetermined
    ident: str = ""
    problem: str | None = None    # a mismatch with the org policy
    line: str = ""


# -- the state file ----------------------------------------------------------------------


def _path():
    return config.brindle_home() / STATE_FILE


_SECTIONS = ("paused", "identity", "different", "warned", "settled")
_state_lock = threading.Lock()


@contextlib.contextmanager
def _locked():
    """One read, change and write of the state file at a time: among this
    process's threads (a daemon's recovery launches sessions side by side,
    lifecycle.resume_after_start) and, through a lock file, with every other
    process that writes it (each pane's watcher, the CLI). Not nested, and
    held for no CLI or resume: a sweep merges its changes in (_commit)."""
    with _state_lock:
        fd = None
        try:
            path = _path()
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path.with_name(f"{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
            filelock.acquire(fd)
        except OSError:
            log.debug("sign-in pause: couldn't lock the state file", exc_info=True)  # nor write it, then
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)     # closing drops the lock


def _read_state() -> dict | None:
    try:
        got = json.loads(_path().read_text())
    except FileNotFoundError:
        return {"paused": {}}
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _load() -> dict:
    got = _read_state() or {}
    for key in _SECTIONS:
        if not isinstance(got.get(key), dict):
            got[key] = {}
    unowned = got.get("unowned")   # missing from state files written before it existed
    got["unowned"] = sorted({a for a in unowned if isinstance(a, str)}) if isinstance(unowned, list) else []
    return got


def _save(state: dict) -> bool:
    path = _path()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = private_file.create(tmp)       # 0600; on Windows an ACL for this user alone, not the folder's
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(state))
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False
    return True


def _remove_hold(aid: str) -> None:
    """Clear a hold while the caller owns the session's resume lock."""
    with _locked():
        state = _load()
        state["paused"].pop(aid, None)
        state["different"].pop(aid, None)
        _save(state)


def _owner(state: dict, agent_id: str) -> tuple[str | None, bool]:
    """Who ``agent_id`` belongs to in ``state``: its identity, and whether it's unowned."""
    return state["identity"].get(agent_id), agent_id in state["unowned"]


def _commit(state: dict, base: dict) -> None:
    """Save what a sweep changed since it read ``base`` onto the file as it
    is now. A sweep keeps its state across CLI checks and resumes, too long
    to hold the lock (the launches it resumes record themselves under it),
    and a launch or a sign-in may have written meanwhile.

    An agent's identity and whether it is unowned are one record (_owner),
    which decides who its conversation belongs to (identity_lock, adopt): the
    sweep's change to it applies only if that record is still as the sweep
    read it. Otherwise it was written since, and is newer than the sweep's."""
    with _locked():
        now = _load()
        for section in (s for s in _SECTIONS if s != "identity"):
            ours, was, theirs = state[section], base[section], now[section]
            for key in {*ours, *was}:
                if key not in ours:
                    theirs.pop(key, None)
                elif key not in was or ours[key] != was[key]:
                    theirs[key] = ours[key]
        unowned = set(now["unowned"])
        for aid in {*state["identity"], *base["identity"], *state["unowned"], *base["unowned"]}:
            ours, was = _owner(state, aid), _owner(base, aid)
            if ours == was or _owner(now, aid) != was:
                continue
            ident, nobodys = ours
            if ident is None:
                now["identity"].pop(aid, None)
            else:
                now["identity"][aid] = ident
            (unowned.add if nobodys else unowned.discard)(aid)
        now["unowned"] = sorted(unowned)
        _save(now)


def paused_for_signin(*, strict: bool = False) -> dict[str, dict] | None:
    """Return the agents this module paused. A strict read returns None
    when the holds cannot be determined, and an empty dict for a missing file."""
    if not strict:
        return dict(_load()["paused"])
    state = _read_state()
    paused = state.get("paused") if state is not None else None
    if not isinstance(paused, dict) or any(not isinstance(entry, dict) for entry in paused.values()):
        return None
    return paused


# -- asking the CLIs ---------------------------------------------------------------------


def check(provider: str, cache: bool = False) -> tuple[Check, bool] | None:
    """(what the provider's sign-in is now, whether the org policy enforces);
    None when it can't be verified (Antigravity, a gateway)."""
    if provider == "codex":
        return _from(company_identity.codex_identity(cache)), False
    if provider != "claude":
        return None
    from brindle import provider_homes
    from brindle.pro import auth

    global _verified_claude
    default_home = "claude" not in provider_homes._agent_home.get()
    signin = auth.signin_generation_or_none()
    org_id, claude, enforce = _claude_setup(company_identity._setup())
    route = claude.route if claude is not None else None
    if route == "gateway":
        if default_home:
            _verified_claude = None
        return None
    cloud = company_identity._fingerprint(route) if route in CLOUD_ROUTES else None
    stamp = _claude_stamp(org_id, claude, signin, cloud) if default_home else None
    key = hit = None
    if cloud is not None:
        key = (org_id, route, cloud)
        hit = _cloud.get(route)
    # A fresh check with available access inputs needs a probe bound
    # to those inputs. Cache-enabled callers can still use the cloud answer.
    if hit and hit[0] == key and (cache or stamp is None or hit[2] == stamp):
        res = hit[1]
        verified = stamp is not None and hit[2] == stamp
    else:
        probe = company_identity._probe_ran.set(False)
        try:
            res = _from(company_identity.claude_identity(org_id, claude, cache))
            verified = not cache or company_identity._probe_ran.get() is True
        finally:
            company_identity._probe_ran.reset(probe)
        if verified and stamp is not None:
            live_cloud = company_identity._fingerprint(route) if cloud is not None else None
            verified = stamp == _claude_stamp(org_id, claude, auth.signin_generation_or_none(), live_cloud)
        if key is not None:
            if res.kind == "undetermined":
                _cloud.pop(route, None)
            else:
                _cloud[route] = (key, res, stamp if verified else None)
    if default_home and verified:
        # Cache-enabled checks can publish when they actually ran the login
        # probe. An older CLI answer may predate the files we just inspected.
        observation = None
        account = stamp[0] if stamp is not None else None
        if (res.kind == "ok" and res.ident and res.ident != "claude org none" and stamp is not None
                and (account is None or company_identity.matches(f"org:{account[1]}", res.ident))):
            # A stable OAuth account can carry a prior CLI proof across idle
            # periods. Without an account ID, the CLI proof must stay recent.
            expires = time.monotonic() + company_identity.CACHE_SECONDS
            if account and account[0]:
                expires = None
            observation = (expires, res.ident, org_id, claude, stamp)
        _verified_claude = observation
    elif (default_home and (observed := _verified_claude)
          and (res.kind != "ok" or not company_identity.matches(observed[1], res.ident))):
        _verified_claude = None
    return res, enforce


def _claude_stamp(org_id: str | None, claude, signin: str | None, cloud: str | None) -> tuple | None:
    from brindle import cloud_credential, provider_homes, providers, subscription_usage
    from brindle.pro import team_policy

    if signin is None:
        return None
    home = provider_homes.home("claude")
    files = [config.user_config_path(), providers._invalidation_file(), providers._invalidation_file("claude"),
             *providers.managed_settings_paths()]
    account = None
    if cloud is None:
        # An unfinished login still uses the existing home. A confirmed
        # switch changes the markers, so it invalidates the earlier proof.
        started, signed_in, signed_out = (home / marker for marker in (
            provider_homes.LOGIN_STARTED, provider_homes.SIGNED_IN, provider_homes.SIGNED_OUT))
        if signed_out.exists():
            return None
        isolated = signed_in.exists()
        credentials = home if isolated else provider_homes.source("claude")
        global_dir = home if isolated else Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home())
        files += [started, signed_in, signed_out, credentials / ".credentials.json", credentials / "settings.json"]
        override = any(os.environ.get(name) for name in (
            "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"))
        public_identity = subscription_usage.identity_from_config(global_dir / ".claude.json")
        if public_identity and not override:
            account = tuple(json.loads(public_identity))
    if org_id is not None:
        files.append(team_policy.cache_path(org_id))
    route = claude.route if claude is not None else None
    if route == "bedrock" and getattr(claude, "federated", False):
        files.append(cloud_credential.aws_cache_path(org_id))
    env = sorted((k, v) for k, v in os.environ.items()
                 if k.startswith(("CLAUDE_", "ANTHROPIC_", "AWS_", "AZURE_", "GOOGLE_", "CLOUDSDK_")))
    return account, signin, tuple(company_identity._stat_files(files)), cloud, hashlib.sha256(repr(env).encode()).digest()


def verified_claude_identity() -> str | None:
    """The last verified Claude identity while its sign-in inputs still match.

    A miss or an invalidated answer stays unknown without running a probe.
    """
    from brindle.pro import auth

    observed = _verified_claude
    if observed is None:
        return None
    expires, ident, org_id, claude, stamp = observed
    if expires is not None and time.monotonic() >= expires:
        return None
    route = claude.route if claude is not None else None
    cloud = company_identity._fingerprint(route) if route in CLOUD_ROUTES else None
    if stamp == _claude_stamp(org_id, claude, auth.signin_generation_or_none(), cloud) and _verified_claude is observed:
        return ident
    return None


def _claude_setup(got) -> tuple[str | None, object, bool]:
    """(org id, the ``ClaudeSetup`` Claude's panes run under, whether the policy
    enforces) for ``got``, an (org id, ``AgentSetup``) or None. A cloud or gateway
    route whose env no pane gets (``company_login.route_in_use``: not stored by
    company login, not enforced) leaves Claude on the person's own sign-in, which
    is what's checked then. A login route has no env: its policy always applies."""
    org_id, setup = got if got else (None, None)
    claude = setup.claude if setup else None
    if (claude is not None and claude.route in ROUTED
            and not company_login.route_in_use(org_id, setup)):
        claude = None
    return org_id, claude, bool(setup and setup.enforce)


def _from(ident) -> Check:
    if not ident.determined:
        return Check("undetermined", line=ident.line)
    if ident.signed_out:
        return Check("signed_out", line=ident.line)
    return Check("ok", ident=ident.ident, problem=ident.problem, line=ident.line)


_reads: ContextVar[dict | None] = ContextVar("signin_pause_reads", default=None)


@contextlib.contextmanager
def reading(*, fresh: bool = False):
    """Share the recorded identities, and whether each is the one signed in
    now (``identity_lock``), among the agents one rendering shows: the state
    file holds every agent ever launched, and was read for each one shown.
    The next rendering asks again. ``fresh``: share nothing within, whatever
    the caller holds (a check right before a write)."""
    token = _reads.set(None if fresh else {})
    try:
        yield
    finally:
        _reads.reset(token)


def shared(key, ask):
    """``ask()``, or what it answered for ``key`` earlier in this ``reading``."""
    memo = _reads.get()
    if memo is None:
        return ask()
    if key not in memo:
        memo[key] = ask()
    return memo[key]


def recorded_identity(agent_id: str) -> str | None:
    """The identity (an id, never a token) ``agent_id`` launched under, if recorded."""
    got = shared("identity", lambda: _load()["identity"]).get(agent_id)
    return got if isinstance(got, str) and got else None


def _brindle_signed_in() -> bool:
    """Whether someone is signed in to brindle now. Never raises: unknown is no."""
    try:
        return company_login._logged_in()
    except Exception:  # noqa: BLE001 - an unreadable login is no login
        return False


def _record(state: dict, agent_id: str, ident: str, signed_in: bool | None = None) -> None:
    """Record ``ident`` as ``agent_id``'s; with no brindle login it's unowned,
    for the account that signs in next to adopt (``adopt``)."""
    state["identity"][agent_id] = ident
    if signed_in is None:
        signed_in = _brindle_signed_in()
    if not signed_in and agent_id not in state["unowned"]:
        state["unowned"].append(agent_id)


def _adopt_into(db, state: dict, ident: str, signed_in: bool = True) -> list[str]:
    """``adopt`` on a loaded ``state``; the caller saves it."""
    if not state["unowned"]:
        return []
    # Kept plans still use their ended session's identity to authorize local reads.
    retained = {r[0] for r in db.conn.execute(
        "SELECT DISTINCT p.root_id FROM plans p LEFT JOIN agents a ON a.id=p.root_id"
        " WHERE p.rev>0 AND (a.id IS NULL OR a.dismissed_at IS NOT NULL OR a.status='done')"
        " AND p.root_id IN (SELECT value FROM json_each(?))", (json.dumps(state["unowned"]),))}
    ids = [aid for aid in state["unowned"] if aid not in retained]
    for aid in ids:
        state["identity"][aid] = ident
    if signed_in:
        state["unowned"] = []
    return ids


def adopt(ident: str, signed_in: bool = True) -> list[str]:
    """Give the agents recorded while no one was signed in to brindle to
    ``ident``, the Claude identity of the account that just signed in, so they
    aren't locked to the identity they happened to launch under. Once adopted
    they're that account's: they lock when another identity signs in, like any
    other. ``signed_in`` False (a setup applied with no brindle login) moves
    them to ``ident`` but leaves them unowned. Returns the ids. Never raises."""
    try:
        if not isinstance(ident, str) or not ident:
            return []
        from brindle.db import DB

        with _locked():
            state = _load()
            if not state["unowned"]:
                return []
            db = DB()
            try:
                ids = _adopt_into(db, state, ident, signed_in)
            finally:
                db.conn.close()
            if signed_in or ids:
                _save(state)
        return ids
    except Exception:  # noqa: BLE001 - a sign-in never fails over this
        return []


def record_launch(agent) -> None:
    """Remember the identity ``agent`` launches under, so a later sign-in as
    someone else never resumes its conversation. Never raises."""
    try:
        if agent.provider != "claude":
            return
        got = check("claude", cache=True)
        if got is None or got[0].kind != "ok" or not got[0].ident:
            return
        if agent.id in _load()["identity"]:     # a resume keeps the identity it first ran under
            return
        signed_in = _brindle_signed_in()        # first: the lock is held for the file alone
        with _locked():
            state = _load()
            if agent.id not in state["identity"]:
                _record(state, agent.id, got[0].ident, signed_in)
                _save(state)
    except Exception:  # noqa: BLE001 - a launch never fails over this
        pass


# -- the sweep step ----------------------------------------------------------------------


def sweep(db, now: float | None = None) -> list[str]:
    """Cull-pass step, at most every INTERVAL seconds. Never raises."""
    global _last
    now = time.time() if now is None else now
    if now - _last < INTERVAL:
        return []
    _last = now
    try:
        return run(db)
    except Exception:  # noqa: BLE001 - culling must never break what calls it
        return []


def _running(db) -> dict[str, list]:
    out: dict[str, list] = {}
    for a in db.list_agents():
        # Workers only, like the rollout kill switch: the person's own chat (a
        # session root) stays up, since it's where they run `brindle login`.
        if (a.provider in NAMES and a.mode in agents.REPORTING_MODES and a.parent_id
                and a.status not in ("paused", "done") and a.dismissed_at is None
                and agents.runs_process(a)):
            out.setdefault(a.provider, []).append(a)
    return out


def _retains_identity(db, root_id: str) -> bool:
    # Written plans outlive their session and use the original root's identity.
    return db.get_agent(root_id) is not None or db.conn.execute(
        "SELECT 1 FROM plans WHERE root_id=? AND rev>0 LIMIT 1", (root_id,)).fetchone() is not None


def forget_removed_session(db, root_id: str) -> None:
    """Release the identity when the session and its last written plan are gone."""
    with _locked():
        state = _load()
        if root_id not in state["identity"] or _retains_identity(db, root_id):
            return
        state["identity"].pop(root_id)
        if root_id in state["unowned"]:
            state["unowned"].remove(root_id)
        _save(state)


def run(db) -> list[str]:
    """One check of every provider that has running or sign-in-paused agents."""
    from brindle import autopilot

    state = _load()
    # Forget agents that are gone, or that someone else already resumed.
    for aid in list(state["paused"]):
        a = db.get_agent(aid)
        if a is not None and a.status == "paused":
            continue
        try:
            # A hold may already be on disk while the worker is still being paused.
            with agents.resume_lock(autopilot.root_of(db, aid), wait=False):
                a = db.get_agent(aid)
                if a is None or a.status != "paused":
                    _remove_hold(aid)
        except BlockingIOError:
            pass
        # Leave in-flight holds out of this sweep's snapshot.
        state["paused"].pop(aid)
        state["different"].pop(aid, None)
    before = json.dumps(state, sort_keys=True)
    base = json.loads(before)
    for aid in list(state["identity"]):
        if not _retains_identity(db, aid):
            state["identity"].pop(aid)
    state["unowned"] = [aid for aid in state["unowned"] if aid in state["identity"]]
    running = _running(db)
    done: list[str] = []
    wanted = set(running) | {e["provider"] for e in state["paused"].values()}
    for provider in sorted(wanted & set(NAMES)):
        try:
            got = check(provider)
        except Exception:  # noqa: BLE001 - an unreadable answer is an undetermined one
            got = (Check("undetermined", line=f"{NAMES[provider]}: the check failed"), False)
        if got is not None:
            done.extend(_handle(db, state, provider, running.get(provider, []), *got))
    if json.dumps(state, sort_keys=True) != before:
        _commit(state, base)
    return done


def _warn_once(db, state, provider: str, key: str, text: str, agent_list) -> list[str]:
    """Tell once per spell of the same state. Kept in the state file, since every
    sweeping process (each pane's watcher, the CLI) starts with no memory of it."""
    warned = state["warned"].get(provider)
    if not isinstance(warned, list):
        warned = state["warned"][provider] = []
    if key in warned:
        return []
    warned.append(key)
    _tell(db, agent_list, text)
    return [f"warned: {text}"]


def _unwarn(state, provider: str, prefix: str) -> None:
    warned = state["warned"].get(provider)
    if isinstance(warned, list):
        warned[:] = [k for k in warned if not (isinstance(k, str) and k.startswith(prefix))]


def _handle(db, state, provider, running, res: Check, enforce: bool) -> list[str]:
    name = NAMES[provider]
    if res.kind == "undetermined":
        state["settled"][provider] = 0
        return _warn_once(db, state, provider, "undetermined",
                          f"{name}'s sign-in can't be verified ({res.line}); agents keep running.", running)
    # A check that times out every other sweep under load is one spell, not a new
    # one each time: the warning rearms only after the check has held for a while.
    settled = state["settled"][provider] = int(state["settled"].get(provider) or 0) + 1
    if settled >= SETTLED_SWEEPS:
        _unwarn(state, provider, "undetermined")
    if res.kind == "signed_out":
        return _pause(db, state, provider, running, f"{name} signed out",
                      f"{name} is signed out. Run `brindle login` or `brindle doctor --fix` "
                      "(or the CLI's own login) and they resume on their own.", signed_out=True)
    if res.ident and not res.problem:
        signed_in = None
        for a in running:   # launched before identities were recorded; never under a mismatch
            if a.id not in state["identity"]:
                if signed_in is None:
                    signed_in = _brindle_signed_in()
                _record(state, a.id, res.ident, signed_in)
        if provider == "claude" and state["unowned"]:
            # The sign-in's own adopt can miss (its check undetermined): the
            # first clear identity under a brindle login adopts them instead.
            if signed_in is None:
                signed_in = _brindle_signed_in()
            if signed_in:
                _adopt_into(db, state, res.ident)
    if res.problem and enforce:
        return _pause(db, state, provider, running, f"{name} signed in as the wrong identity",
                      f"{name}'s sign-in doesn't match the org policy ({res.problem}) and the policy "
                      "enforces it. Fix it and they resume on their own.")
    out: list[str] = []
    if res.problem:
        out += _warn_once(db, state, provider, "mismatch:" + res.problem, f"{res.problem}.", running)
    else:
        _unwarn(state, provider, "mismatch:")
    return out + _resume(db, state, provider, res)


def _expected() -> str | None:
    """The identity the org's agent_setup expects Claude to run as (or the
    saved self-serve setup's); None when there's nothing to check against."""
    try:
        claude = _claude_setup(company_identity._setup() or company_identity._local_setup())[1]
    except Exception:  # noqa: BLE001 - an unreadable setup means nothing expected
        return None
    return company_identity.expected_ident(claude)


def _pause(db, state, provider, running, reason: str, advice: str, *,
           signed_out: bool = False) -> list[str]:
    if not running:
        return []
    from brindle import autopilot, limit_report, provider_health

    expect = _expected() if provider == "claude" else None
    done, paused = [], []
    for candidate in running:
        try:
            # Retention must see the hold as soon as it can see this pause.
            # A busy session is left to the next sign-in sweep.
            with agents.resume_lock(autopilot.root_of(db, candidate.id), wait=False):
                a = db.get_agent(candidate.id)
                if a is None or a.status in ("paused", "done") or a.dismissed_at is not None:
                    continue
                # The identity it must come back under: the one it launched under, else the
                # one the org expects. None: it's never resumed automatically.
                must = state["identity"].get(a.id) or expect
                entry_reason = reason if must else NO_IDENTITY
                with _locked():
                    current = _load()
                    current["paused"][a.id] = {"provider": provider, "reason": entry_reason, "identity": must or ""}
                    if not _save(current):
                        continue
                try:
                    if signed_out:   # a provider stop, not the model's: the learner leaves it out
                        limit_report.park(db, a, provider_health.SIGNED_OUT)
                    agents.pause_worker(db, a)
                except Exception:
                    _remove_hold(a.id)
                    raise
        except Exception:  # noqa: BLE001 - one agent failing to pause doesn't stop the rest
            log.debug("sign-in pause: couldn't pause agent %s", candidate.id, exc_info=True)
            continue
        paused.append(a)
        done.append(f"paused agent {a.id}: {entry_reason}")
    if paused:
        _tell(db, paused, f"Pausing {len(paused)} {NAMES[provider]} agent(s): {reason}. Their work "
              f"and conversations are kept. {advice}", exclude={a.id for a in paused})
    return done


def _resume(db, state, provider, res: Check) -> list[str]:
    mine = [aid for aid, e in state["paused"].items() if e["provider"] == provider]
    if not mine:
        return []
    ready, kept, wants = [], [], {}
    for aid in mine:
        # Only resumed under the identity it must come back under; never under another,
        # and never when that identity is unknown (a manual resume still works).
        want = state["paused"][aid].get("identity") or state["identity"].get(aid)
        if not want:
            state["paused"][aid]["reason"] = NO_IDENTITY
            continue
        wants[aid] = want
        if company_identity.matches(want, res.ident):
            ready.append(aid)
        elif res.ident:
            kept.append(aid)
    done: list[str] = []
    for aid in kept:
        reason = f"signed in as a different account ({res.ident})"
        state["paused"][aid]["reason"] = reason
        if state["different"].get(aid) != res.ident:
            state["different"][aid] = res.ident
            a = db.get_agent(aid)
            if a is not None:
                _tell(db, [a], f"Agent {aid} stays paused: {NAMES[provider]} is {reason}, not the "
                      f"account it ran under ({wants[aid]}). Sign back in to that "
                      "account and it resumes; it never continues under another one.",
                      exclude={aid})
            done.append(f"kept agent {aid} paused: {reason}")
    from brindle import autopilot

    by_root: dict[str, set[str]] = {}
    for aid in ready:
        by_root.setdefault(autopilot.root_of(db, aid), set()).add(aid)
    resumed, failed = [], set()
    for root, ids in by_root.items():
        try:
            resumed += [a for a in agents.resume(db, root, only=ids, unstarted=failed)]
        except Exception:  # noqa: BLE001 - one session failing to resume doesn't stop the rest
            failed |= ids  # stays paused and listed; the next tick retries it
    for a in resumed:
        done.append(f"resumed agent {a.id}: {NAMES[provider]} is signed in again")
    for aid in ready:     # resumed, or its worktree is gone: no longer ours to keep paused
        if aid in failed:
            continue
        state["paused"].pop(aid, None)
        state["different"].pop(aid, None)
    if resumed:
        _tell(db, resumed, f"{NAMES[provider]} is signed in again: resumed {len(resumed)} agent(s) "
              "into their conversations.")
    return done


def _tell(db, agent_list, text: str, exclude: set[str] = frozenset()) -> None:
    """Tell the supervisor of each agent and the chat of its session. The chat
    is the person's notice: brindle has no separate toast, and the managed
    rollout and the stuck-worker notice reach people the same way. A recipient
    that isn't running is skipped."""
    from brindle import autopilot

    to: list[str] = []
    for a in agent_list:
        for rid in (a.parent_id, autopilot.root_of(db, a.id)):
            if rid and rid not in exclude and rid not in to and rid != a.id:
                to.append(rid)
    for rid in to:
        try:
            agents.send_message(db, rid, f"[brindle] {text}", sender_id=None)
        except agents.AgentError:
            pass


def checks() -> list:
    """The doctor line: agents paused for sign-in, with the reason. Nothing
    when there are none."""
    from brindle.doctor import WARN, Check as DoctorCheck

    paused = paused_for_signin()
    if not paused:
        return []
    return [DoctorCheck(WARN, "agents paused for sign-in",
                        "; ".join(f"{aid} ({e['reason']})" for aid, e in sorted(paused.items()))
                        + ". Agents with a known identity resume once it's signed in again "
                        "(`brindle login`, `brindle doctor --fix`); the others resume with `brindle continue`.")]
