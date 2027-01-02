"""Move a session to the provider chosen by the person."""

import json
import os
from dataclasses import asdict, dataclass, replace
from typing import TypedDict

from brindle.db import DB, PERSON_SENDER, Agent, Workspace
from brindle.profiles import reading_for_routing


class Target(TypedDict):
    provider: str
    installed: bool
    signed_in: bool
    percent_left: float | None
    per_token: bool
    billing_revision: str
    current: bool
    available: bool
    excluded: bool    # from automatic routing: only the person may pick it


class SwitchResult(TypedDict):
    root_id: str
    workers_moved: int


def billing_selectors(provider: str) -> set[str]:
    from brindle import provider_homes, providers, quota

    names = set(providers._ENV_AUTH.get(provider, ()))
    if home := provider_homes.VARIABLE.get(provider):
        names.add(home)
    if provider == "claude":
        names.update(quota._CLAUDE_NON_SUBSCRIPTION_VARS)
    elif provider == "codex":
        names.add("OPENAI_BASE_URL")
    return names


def _per_token(provider, profile, ws, env, org_key) -> bool:
    from brindle import pane_auth, providers, quota

    keyed = any(env.get(name) for name in pane_auth.API_KEYS.get(provider, ()))
    if keyed and provider == "codex":
        # Without an explicit absolute home the pane resolves its own default
        # or relative path, which may differ from the daemon's logged-in home.
        home = env.get("CODEX_HOME", "")
        keyed = not os.path.isabs(home) or home != providers.codex_home() or not providers.codex_chatgpt_login()
    if keyed and provider == "antigravity":
        keyed = providers.agy_uses_gemini_key()
    return bool(org_key or provider == "opencode" or profile.auth in ("api_key", "cloud") or keyed
                or quota._non_subscription_route(provider, repo_root=ws.repo_root, env=env, auth=profile.auth))


@dataclass(frozen=True)
class ApprovedBilling:
    provider: str
    profile: str
    per_token: bool

    def check(self, provider, profile, ws, env, org_key) -> None:
        from brindle import agents

        if (provider != self.provider or profile.name != self.profile
                or _per_token(provider, profile, ws, env, org_key) != self.per_token):
            raise agents.AgentError("Billing changed for this provider. Review its billing and select a provider again.")


LAUNCH_BILLING = "provider-switch-launch-billing"
EXCLUDED_CHOICE = "provider-switch-excluded-choice"
HANDOVER_OWNER = "provider-switch-handover-owner"
ABANDONED_STAGE = "provider-switch-abandoned-stage"
RESUME_MEMBERS = "provider-switch-resume-members"


def leaving(db: DB, root_id: str) -> bool:
    """Whether a provider switch, quota or manual, is replacing this
    supervisor now: chat is queued for whoever it leaves, not typed to it. A
    manual claim counts only while its switch runs, which holds the lock: one
    whose process died before the pause leaves the supervisor at work."""
    from brindle import provider_switch

    if db.quota_switching(root_id):
        return True
    if db.conn.execute("SELECT 1 FROM session_switches WHERE root_id=? AND state='switching'", (root_id,)).fetchone() is None:
        return False
    try:
        with provider_switch.switch_lock(db, root_id, wait=False):
            return False
    except BlockingIOError:
        return True


def _pause_tree(db: DB, root: Agent) -> None:
    from brindle import agents, identity_lock, procs, tmux

    for member in agents.tree(db, root.id):
        identity_lock.ensure(member, fresh=True)
        if member.parent_id and not worker_identity_allows_switch(db, member):
            raise agents.AgentError(f"Cannot switch {member.id} under the current identity.")
    try:
        agents.pause(db, root.id)
    except Exception as exc:
        members = agents.tree(db, root.id)
        names = [a.id for a in members if a.status not in ("paused", "done") or agents.is_alive(a)]
        raise agents.AgentError(f"Could not confirm pause for {', '.join(names) or root.id}: {exc}") from exc
    live_by_server = {}
    members = agents.tree(db, root.id)
    try:
        remaining = procs.agent_pids([member.id for member in members], through_ancestors=True)
    except procs.Unlisted as exc:
        raise agents.AgentError(f"Cannot verify that session {root.id}'s processes stopped.") from exc
    for member in members:
        if member.tmux_server not in live_by_server:
            try:
                panes = agents.own_panes(member)
                owners = agents.pane_owners(db, panes)
                live_by_server[member.tmux_server] = {owners.get(pane) for pane, alive in panes.items() if alive}
            except tmux.TmuxError as exc:
                raise agents.AgentError(f"Cannot verify that agent {member.id}'s pane closed.") from exc
        external = not agents.runs_process(member) and member.result is None
        if (member.status not in ("paused", "done") or member.id in live_by_server[member.tmux_server]
                or remaining.get(member.id) or external):
            raise agents.AgentError(f"Agent {member.id} is still running. The session has stayed paused.")


def worker_per_token(db: DB, worker: Agent, ws: Workspace, provider: str, pick: str) -> bool:
    from brindle import agents, provider_homes
    from brindle.pro import managed_models

    candidate = worker if worker.provider == provider else replace(
        worker, provider=provider, profile=pick, config_home=provider_homes.decide(provider))
    home = candidate.config_home
    with provider_homes.using(provider, home), agents.reading_launch_environment():
        managed = agents.managed(ws.repo_root)
        profile = agents._profile_for(db, candidate, ws, managed)
        env = agents._switch_billing_environment(candidate, ws, managed)
        return _per_token(provider, profile, ws, env, managed_models.has_org_key(managed, provider))


def _paid_workers(db: DB, root_id: str, provider: str) -> set[str] | None:
    from brindle import agents

    paid = set()
    for worker in agents.tree(db, root_id):
        if not worker_can_switch(worker):
            continue
        ws = db.get_workspace(worker.workspace_id)
        try:
            pick = _worker_profile(db, worker, ws, provider) if ws else None
        except agents.AgentError:
            return None
        if not ws or not pick:
            return None
        if worker_per_token(db, worker, ws, provider, pick):
            paid.add(worker.id)
    return paid


def _excluding(db: DB, root: Agent, ws: Workspace) -> dict[str, list[str]]:
    """Each provider excluded by the repos of ``root`` and the workers that move with it (an
    attached repo has its own list), with those repos: the exclusions only the person can override."""
    from brindle import agents
    from brindle.config import load_repo_config

    places = [ws, *(db.get_workspace(a.workspace_id) for a in agents.tree(db, root.id) if worker_can_switch(a))]
    found: dict[str, list[str]] = {}
    for repo in sorted({place.repo_root for place in places if place and place.repo_root}):
        for provider in load_repo_config(repo).allowing(excluded_choice(db, root.id, repo)).exclude_providers:
            found.setdefault(provider, []).append(repo)
    return found


# Its own read, never a caller's: the claim computes this again to see what changed since the preview.
@reading_for_routing()
def _targets(db: DB, root: Agent, ws: Workspace, now: float, *,
             selected: str | None = None, recovery: bool = False) -> list[tuple[Target, set[str], ApprovedBilling, list[str]]]:
    """Each target with its paid workers, the supervisor's billing and the repos excluding it, all
    from one read: what a choice approves is what the switch checks and records."""
    from brindle import (
        agents, cloud_login, pane_auth, preflight, provider_homes, provider_switch, providers, quota,
    )

    cfg, gate, allowed = provider_switch.target_policy(ws.repo_root)
    candidates = tuple(dict.fromkeys((*provider_switch.SUPERVISOR_PROVIDERS, root.provider)))
    if selected is not None:
        if (selected == root.provider and not recovery) or selected not in provider_switch.SUPERVISOR_PROVIDERS:
            return []
        candidates = (selected,)
    excluding = _excluding(db, root, ws)
    found: list[tuple[Target, set[str], ApprovedBilling, list[str]]] = []
    for provider in candidates:
        current = provider == root.provider
        if not allowed or not provider_switch.target_allowed(provider, gate):
            continue
        profile = provider_switch.target_profile(provider, ws.repo_root, gate,
                                                 name=root.profile if current else None,
                                                 agent_name=root.agent if current else None)
        if profile is None:
            continue
        home = root.config_home if current and root.config_home is not None else provider_homes.decide(provider)
        agent = root if current else replace(root, id="", profile=profile.name, agent=None,
                                             provider=provider, config_home=home)
        with provider_homes.using(provider, home), agents.reading_launch_environment():
            model = provider_switch.target_model(profile, ws, gate)
            if not provider_switch.target_model_allowed(profile, model, ws.repo_root, cfg, gate):
                continue
            env, org_key, denied = agents.launch_identity(agent, ws, profile, gate.managed)
            # A target preview only gives CLI probes credentials and cloud selectors.
            names = set(providers._ENV_AUTH.get(provider, ())) | cloud_login.IDENTITY_ENV
            probe_env = {name: value for name, value in env.items() if name in names}
            blockers = preflight.check(provider, ws.repo_root, env=probe_env, signed_in=org_key, profile=profile)
            key_problem = pane_auth.key_problem(profile, provider, denied, org_key, effective_env=env)
            route = {"repo_root": ws.repo_root, "env": env, "auth": profile.auth}
            billing_env = agents._switch_billing_environment(agent, ws, gate.managed)
            per_token = _per_token(provider, profile, ws, billing_env, org_key)
            q = None if per_token else quota.get(provider, now=now, **route)
            window = quota.fullest(q, now=now) if q else None
            health = provider_switch._switch_health(provider, model, now=now, **route)
        installed = not any(not isinstance(item, preflight.Item) or item.kind == "off"
                            or item.id == f"{provider}.install" for item in blockers)
        signed_in = installed and not key_problem and not any(item.kind in ("signin", "key") for item in blockers)
        available = (not current or recovery) and signed_in and not blockers and health.ok
        # The supervisor probe above only receives credential selectors. Worker
        # routing reads repo profiles, so keep its sign-in checks passive here.
        with providers.no_sign_in_probes():
            paid = _paid_workers(db, root.id, provider) if available else set()
        if paid is None:
            available, paid = False, set()
        repos = excluding.get(provider, [])
        target = Target(provider=provider, installed=installed, signed_in=signed_in,
                        percent_left=max(0.0, 100.0 - window.used) if window else None,
                        # The exclusion too: a choice made before it changed isn't one the person made knowing it.
                        billing_revision=json.dumps([root.id, provider, per_token, sorted(paid), repos]),
                        per_token=per_token or bool(paid), current=current and not recovery, available=available,
                        excluded=bool(repos))
        found.append((target, paid, ApprovedBilling(provider, profile.name, per_token), repos))
    return found


def _approve_exclusions(db: DB, root_id: str, repos: list[str]) -> None:
    """Record that the person chose this provider although ``repos`` exclude it. Only the person
    gets here with any: ``switch`` refuses agents."""
    if repos:
        known = json.loads(db.mark(root_id, EXCLUDED_CHOICE) or "[]")
        db.set_mark(root_id, EXCLUDED_CHOICE, json.dumps(sorted({*known, *repos})))


def _resume_claim(db: DB, root_id: str):
    return db.conn.execute("SELECT * FROM session_switches WHERE (root_id=? OR new_root_id=?) "
                           "AND state IN ('handed_over', 'resuming')", (root_id, root_id)).fetchone()


def completed_receipt(db: DB, root_id: str) -> dict | None:
    row = db.conn.execute(
        "SELECT to_provider AS provider, workers_moved FROM session_switches "
        "WHERE new_root_id=? AND state='done'", (root_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def recovery_billing_revision(db: DB, root_id: str, provider: str, now: float) -> str | None:
    """A named CLI selection can authorize the transferred session's current launch route."""
    claim = _resume_claim(db, root_id)
    if claim and claim["to_provider"] == provider:
        return _recovery_choice(db, claim, now)[0]["billing_revision"]
    return None


def _recovery_choice(db: DB, claim, now: float):
    from brindle import agents, provider_switch, sessions

    _ensure_source_owner(claim)
    new, ws = provider_switch.switch_source(db, claim["new_root_id"], fresh=True, allow_paused=True)
    if new.provider != claim["to_provider"] or db.mark(claim["root_id"], sessions.TRANSFERRED_TO) != new.id:
        raise agents.AgentError("The transferred session changed before its billing could be reviewed.")
    members = agents.tree(db, new.id)
    for member in members[1:]:
        if worker_can_switch(member) and not worker_identity_allows_switch(db, member):
            raise agents.AgentError(f"Cannot review billing for {member.id} under the current identity.")
    choices = _targets(db, new, ws, now, selected=new.provider, recovery=True)
    if not choices:
        raise agents.AgentError("The selected provider is unavailable for recovery.")
    target, paid, billing, excluding = choices[0]
    pending = {a.id: a.profile for a in members if db.mark(a.id, LAUNCH_BILLING)}
    target["billing_revision"] = "resume:" + json.dumps([target["billing_revision"], sorted(pending.items())])
    return target, {aid: billing if aid == new.id else ApprovedBilling(new.provider, profile, aid in paid)
                    for aid, profile in pending.items()}, excluding


def targets(db: DB, root_id: str, now: float) -> list[Target]:
    """Describe supervisor providers for this root, including the current one.

    An unknown subscription window has no percentage. Billing reflects the
    resolved launch identity. Apply the same access restrictions at submit.
    """
    from brindle import provider_switch

    if claim := _resume_claim(db, root_id):
        return [_recovery_choice(db, claim, now)[0]]
    check_ready_to_resume(db, root_id)
    check_may_move(db, root_id)
    root, ws = provider_switch.switch_source(db, root_id, allow_paused=True)
    return [target for target, *_ in _targets(db, root, ws, now)]


def _refuse_excluded(provider: str, excluded) -> None:
    """Nothing in an agent's request shows that the person chose this provider."""
    from brindle import agents

    if excluded:
        raise agents.AgentError(f"{provider} is excluded from routing in this repo, so only the person can switch to it: "
                                "Switch provider in the session's menu, or `brindle switch` in their own terminal.")


def self_switch_command(db: DB, caller_id: str | None, provider: str, now: float) -> list[str]:
    """Prepare a helper that survives closing the requesting supervisor's pane."""
    from brindle import agents
    from brindle.providers import brindle_invocation

    caller = db.get_agent(caller_id) if caller_id else None
    if caller is None or caller.parent_id is not None or caller.mode != "interactive":
        raise agents.AgentError("Only the session supervisor can switch providers.")
    target = next((item for item in targets(db, caller.id, now) if item["provider"] == provider), None)
    if not target or not target["available"]:
        raise agents.AgentError(f"{provider} is unavailable for this session.")
    _refuse_excluded(provider, target.get("excluded"))
    return [*brindle_invocation(), "_switch-session", caller.id, provider, target["billing_revision"]]


def _worker_routes(db: DB, root_id: str, provider: str, paid_workers: set[str]):
    from brindle import agents, handover
    from brindle.profiles import load_profile

    routes = []
    workers = agents.tree(db, root_id)[1:]
    for worker in workers:
        if worker.status == "done" or worker.dismissed_at is not None:
            continue
        if worker.status != "paused":
            raise agents.AgentError(f"Agent {worker.id} is still running.")
        if not worker_identity_allows_switch(db, worker):
            raise agents.AgentError(f"Cannot switch {worker.id} under the current identity.")
        ws = db.get_workspace(worker.workspace_id)
        pick = _worker_profile(db, worker, ws, provider) if ws else None
        if not ws or not pick:
            raise agents.AgentError(f"No eligible {provider} profile for {worker.id}.")
        if reason := handover.over_budget(db, worker, ws, pick):
            raise agents.AgentError(f"Cannot switch {worker.id}: {reason}")
        paid = worker_per_token(db, worker, ws, provider, pick)
        if paid and worker.id not in paid_workers:
            raise agents.AgentError(f"Billing changed for worker {worker.id}.")
        profile = load_profile(pick, ws.repo_root)
        headless = int(bool(profile.headless and provider == "claude")) or None
        routes.append((worker, ApprovedBilling(provider, pick, paid), headless))
    return workers, routes


MOVED_WORKER = "provider-switch-worker"
WORKER_INSTRUCTION_HISTORY = "provider-switch-worker-instruction-history"
WORKER_REPLAY_BYTES = 8 * 1024
WORKER_PROMPT_BYTES = 20 * 1024
INSTRUCTION_HISTORY_PAGE = 25
INSTRUCTION_TEXT_PAGE = 4000


def _instruction_sender(sender: str | None) -> str:
    if sender is None:
        return "the person or brindle"
    return "the person" if sender == PERSON_SENDER else f"supervisor {sender}"


def worker_instructions(db: DB, worker: Agent, prompt: str, *, inline: bool = True) -> str:
    """Restore delivered instructions when a moved worker starts a fresh conversation."""
    if not db.mark(worker.id, MOVED_WORKER):
        return ""
    messages = db.conn.execute(
        "WITH RECURSIVE supervisors(id, parent_id) AS ("
        "SELECT id, parent_id FROM agents WHERE id=? UNION "
        "SELECT a.id, a.parent_id FROM agents a JOIN supervisors s ON a.id=s.parent_id) "
        "SELECT id, sender_id, body FROM inbox WHERE agent_id=? AND delivered_at IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM inbox_startup WHERE message_id=inbox.id) "
        "AND (held=1 OR noticed_at IS NULL) "
        "AND (supervisor_context=1 OR sender_id IS NULL OR sender_id=? "
        "OR sender_id IN (SELECT id FROM supervisors)) ORDER BY delivered_at DESC, id DESC",
        (worker.parent_id, worker.id, PERSON_SENDER),
    )
    # Reserve space for the instructions on checking the branch and reading the
    # history. Leave room for the provider's own launch arguments as well.
    remaining = min(WORKER_REPLAY_BYTES, WORKER_PROMPT_BYTES - len(prompt.encode("utf-8"))) - 512 if inline else 0
    included, older = [], []
    for message in messages:
        line = f"From {_instruction_sender(message['sender_id'])}:\n{message['body']}"
        remaining -= len(line.encode("utf-8")) + 2
        if remaining < 0:
            older = [message["id"], *(row["id"] for row in messages)]
            break
        included.append(line)
    if not included and not older:
        return ""
    lines = ["\n\nInstructions delivered after your original task (oldest first). Some may already "
             "be done. Check the branch, including its uncommitted edits, before acting."]
    if older:
        # Remember exactly which messages were delivered before this prompt. A
        # pending message may be delivered normally before the worker reads its history.
        db.set_mark(worker.id, WORKER_INSTRUCTION_HISTORY, json.dumps(list(reversed(older))))
        lines.append(f"Read earlier instructions with read_messages(history_through={older[0]}) first. "
                     "Read the full messages in order before applying any newer instructions below.")
    lines.extend(reversed(included))
    return "\n\n".join(lines)


def instruction_text_page(body: str, offset: int, read_args: str, offset_arg: str = "history_offset") -> str:
    if offset < 0 or offset >= len(body):
        return "No matching instruction text."
    end = offset + INSTRUCTION_TEXT_PAGE
    text = body[offset:end]
    if end < len(body):
        args = f"{read_args}, " if read_args else ""
        text += f"\n\nContinue reading with read_messages({args}{offset_arg}={end})"
    return text


def worker_instruction_history(db: DB, worker: Agent, through: int, after: int, *,
                               message_id: int = 0, offset: int = 0) -> str:
    """List the worker's recorded overflow with links to its existing inbox messages."""
    ids = json.loads(db.mark(worker.id, WORKER_INSTRUCTION_HISTORY) or "[]")
    if not ids or ids[-1] != through:
        return "No matching instructions from your provider switch."
    if message_id:
        message = db.get_message(worker.id, message_id) if message_id in ids else None
        if message is None:
            return "No matching instruction text."
        return instruction_text_page(message.body, offset, f"message_id={message_id}, history_through={through}")
    if after and after not in ids:
        return "No matching instructions from your provider switch."
    remaining = ids[ids.index(after) + 1:] if after else ids
    page = remaining[:INSTRUCTION_HISTORY_PAGE]
    lines = []
    for message_id in page:
        if message := db.get_message(worker.id, message_id):
            args = f"message_id={message.id}"
            if len(message.body) > INSTRUCTION_TEXT_PAGE:
                args += f", history_through={through}"
            lines.append(f"From {_instruction_sender(message.sender_id)}: read_messages({args})")
    if len(remaining) > len(page):
        lines.append(f"More instructions: read_messages(history_through={through}, history_after={page[-1]})")
    return "\n".join(lines) or "No further instructions from your provider switch."


def move_paused_workers(db: DB, root_id: str, provider: str, prepared) -> None:
    """Commit the routes inside the ownership transfer transaction."""
    from brindle import agents, provider_homes

    workers, routes = prepared
    c = db.conn
    home = provider_homes.decide(provider)
    current = agents.tree(db, root_id)
    for member in current:
        if member.status not in ("paused", "done"):
            raise agents.AgentError(f"Agent {member.id} is still running.")
    if current[1:] != workers:
        raise agents.AgentError("the session's workers changed during the provider switch")
    for worker, approval, headless in routes:
        if not worker_identity_allows_switch(db, worker):
            raise agents.AgentError(f"Worker {worker.id} changed during the switch.")
        if worker.provider != provider:
            db.discard_pending_startup(worker.id)
            c.execute("UPDATE agents SET provider=?, profile=?, config_home=?, headless=?, session_ref=NULL, "
                      "transcript_path=NULL, tmux_window='', inbox_socket=NULL, inbox_token=NULL, "
                      "failed_why=NULL, hooks_off=NULL, stop_blocked=NULL WHERE id=?",
                      (provider, approval.profile, home, headless, worker.id))
            c.execute("INSERT OR IGNORE INTO agent_marks VALUES (?, ?, '1')", (worker.id, MOVED_WORKER))
            # Its old provider's model: limit and health checks read the next launch's, or the profile's.
            c.execute("DELETE FROM agent_launch_models WHERE agent_id=?", (worker.id,))
        c.execute("INSERT OR REPLACE INTO agent_marks VALUES (?, ?, ?)",
                  (worker.id, LAUNCH_BILLING, json.dumps(asdict(approval))))
    count = sum(worker.provider != provider for worker, _, _ in routes)
    c.execute("UPDATE session_switches SET workers_moved=? WHERE root_id=?", (count, root_id))
    successor = c.execute("SELECT new_root_id FROM session_switches WHERE root_id=?", (root_id,)).fetchone()[0]
    intended = [successor, *(worker.id for worker, _, _ in routes)]
    c.execute("INSERT INTO agent_marks VALUES (?, ?, ?)", (successor, RESUME_MEMBERS, json.dumps(intended)))


def _complete(db: DB, root_id: str, new: Agent) -> SwitchResult:
    from brindle import agents

    with agents.resume_lock(new.id):
        claim = db.conn.execute("SELECT * FROM session_switches WHERE root_id=?",
                                (root_id,)).fetchone()
        if claim["state"] == "done":
            return _finished_switch(db, claim, new.provider)
        members = [a for a in agents.tree(db, new.id) if a.dismissed_at is None and a.status != "done"]
        for member in members:
            if member.provider != new.provider:
                raise agents.AgentError(f"Worker {member.id} is still on {member.provider}; the switch needs reconciliation.")
        with db.tx() as c:
            c.execute("INSERT OR IGNORE INTO agent_marks VALUES (?, ?, ?)",
                      (new.id, RESUME_MEMBERS, json.dumps([a.id for a in members])))
            c.execute("UPDATE session_switches SET state='resuming' WHERE root_id=?", (root_id,))
        unstarted = set()
        intended = set(json.loads(db.mark(new.id, RESUME_MEMBERS)))
        agents.resume(db, new.id, only=intended, unstarted=unstarted, settle=claim["state"] == "resuming")
        state = db.conn.execute("SELECT state FROM session_switches WHERE root_id=?", (root_id,)).fetchone()[0]
        if state != "done":
            raise agents.AgentError(f"Could not resume {', '.join(sorted(unstarted))} on {new.provider}.")
    return SwitchResult(root_id=new.id, workers_moved=claim["workers_moved"])


def finish_resume(db: DB, root_id: str, running: set[str]) -> set[str]:
    """Settle the transferred session after any resume, including ordinary recovery."""
    from brindle import agents

    recorded = db.mark(root_id, RESUME_MEMBERS)
    if recorded is None:
        return set()
    missing = set()
    for aid in json.loads(recorded):
        agent = db.get_agent(aid)
        if agent is None or agent.dismissed_at is not None or agent.status == "done":
            continue
        if agents.root_of(db, aid) == root_id:
            if aid in running:
                continue
            if agent.tmux_window:
                panes = agents.own_panes(agent)
                if agents.is_alive(agent, panes) and agents.owns_pane(db, agent, agents.pane_owners(db, panes)):
                    continue
        missing.add(aid)
    if not missing:
        with db.tx() as c:
            c.execute("UPDATE session_switches SET state='done' WHERE new_root_id=? AND state='resuming'", (root_id,))
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, RESUME_MEMBERS))
    return missing


def _worker_profile(db, worker, ws, provider):
    from brindle import agents, handover
    from brindle.config import load_repo_config

    if worker.provider == provider:
        return worker.profile
    if worker.mode == "review":
        return agents._review_choice(db, ws, None, load_repo_config(ws.repo_root).allowing(provider),
                                     parent_id=worker.parent_id, provider=provider)[0]
    return handover.replacement(db, worker, ws, [], provider=provider)


def _pause_identity(old: Agent, ws: Workspace) -> str:
    return json.dumps([old.provider, old.profile, old.config_home, old.tmux_server, old.tmux_window, asdict(ws)])


def _finish_pause(db: DB, root_id: str) -> None:
    from brindle import agents
    from brindle.tasks import session_queue_lock

    with agents.resume_lock(root_id), session_queue_lock(db, root_id, transfer=True):
        _pause_transferred_source(db, root_id)


def _pause_transferred_source(db: DB, root_id: str) -> None:
    from brindle import agents, identity_lock, sessions

    claim = db.conn.execute("SELECT pending_pause, new_root_id FROM session_switches WHERE root_id=?",
                            (root_id,)).fetchone()
    if claim["pending_pause"] is None:
        return
    current = db.get_agent(root_id)
    current_ws = db.get_workspace(current.workspace_id) if current else None
    if (not current or not current_ws or current.parent_id is not None or current.mode != "interactive"
            or current.dismissed_at is not None or _pause_identity(current, current_ws) != claim["pending_pause"]
            or db.mark(root_id, sessions.TRANSFERRED_TO) != claim["new_root_id"]
            or db.conn.execute("SELECT 1 FROM agents WHERE parent_id=?", (root_id,)).fetchone()):
        raise agents.AgentError("the previous session changed during the provider switch")
    identity_lock.ensure(current, fresh=True)
    panes = agents.own_panes(current)
    if not agents.same_server(current) or not agents.owns_pane(db, current, agents.pane_owners(db, panes)):
        raise agents.AgentError("cannot confirm ownership of the previous supervisor's pane")
    if current.status not in ("paused", "done") or current.tmux_window in panes:
        # Closing the previous pane can end this request process.
        agents.pause(db, root_id, stop_local_models=False)
        if current.tmux_window in agents.own_panes(current):
            raise agents.AgentError("the previous supervisor's pane is still present")
    else:
        # The pane may have exited between recording the pause and stopping its processes.
        from brindle import procs

        procs.stop([root_id])
    db.conn.execute("UPDATE session_switches SET pending_pause=NULL WHERE root_id=?", (root_id,))


def check_incoming_claim(db: DB, root_id: str) -> None:
    from brindle import agents

    if db.mark(root_id, ABANDONED_STAGE) or db.conn.execute("SELECT 1 FROM session_switches WHERE new_root_id=? "
                       "AND state IN ('switching', 'failed', 'handed_over', 'resuming')", (root_id,)).fetchone():
        raise agents.AgentError("this session is still receiving a provider switch")


def check_launch_owner(db: DB, owner: str, agent: Agent) -> None:
    """Under the shared launch lock, reject work prepared before a switch."""
    from brindle import agents, sessions

    current = db.get_agent(agent.id)
    if (current is None or current.provider != agent.provider or agents.root_of(db, agent.id) != owner
            or (current.status == "paused" and agent.status != "paused")
            or pinned_provider(db, owner) not in (None, agent.provider)):
        raise agents.AgentError(f"Session ownership changed before {agent.id} could launch.")
    claim = db.conn.execute("SELECT state, new_root_id FROM session_switches WHERE root_id=?", (owner,)).fetchone()
    if claim and (claim["state"] == "switching" or
                  (agent.parent_id and claim["new_root_id"] and db.mark(owner, sessions.TRANSFERRED_TO))):
        raise agents.AgentError(f"Session {owner} is transferring its work.")
    if agent.parent_id:
        _check_incomplete_switch(db, owner)
    else:
        check_ready_to_resume(db, owner)


def _check_incomplete_switch(db: DB, root_id: str) -> None:
    from brindle import agents

    claim = _resume_claim(db, root_id)
    if claim and (root_id == claim["root_id"] or claim["state"] == "handed_over" or claim["pending_pause"]):
        raise agents.AgentError(f"Finish the provider switch with `brindle switch {claim['to_provider']} "
                                f"--session {claim['root_id']}`.")
    if db.mark(root_id, ABANDONED_STAGE) or db.conn.execute(
            "SELECT 1 FROM session_switches WHERE new_root_id=? AND state IN ('switching', 'failed')",
            (root_id,)).fetchone():
        raise agents.AgentError(f"Session {root_id} is still switching providers.")


def check_ready_to_resume(db: DB, root_id: str) -> None:
    from brindle import agents, sessions

    _check_incomplete_switch(db, root_id)
    if destination := sessions.transfer_destination(db, root_id):
        raise agents.AgentError(f"Session {root_id} moved its work to session {destination}.")


def stays(db: DB, root_id: str) -> bool:
    """Whether the session was started from an accepted work request: its permission limits and the owner's
    Stop are held by the session they were given to, so its work never moves to another supervisor, nor
    another session's to it. Its limits are set before it launches, the request's mark just after."""
    from brindle import agents
    from brindle.pro import session_log

    return db.mark(root_id, session_log.REQUEST_MARK) is not None or agents.under_session_preset(db, root_id)


def check_may_move(db: DB, root_id: str) -> None:
    from brindle import agents

    if stays(db, root_id):
        raise agents.AgentError("This session works on a request accepted in Team chat, so it stays with the "
                                "supervisor its permission limits were set for. It can't switch provider or be handed over.")


def check_transfer_source(db: DB, old_id: str, *, staging: bool = False, successor: str | None = None):
    from brindle import agents, sessions

    check_may_move(db, old_id)
    check_incoming_claim(db, old_id)
    ap = db.get_autopilot(old_id)
    if db.mark(old_id, sessions.TRANSFERRED_TO) or (ap and sessions.handed_away(ap)):
        raise agents.AgentError("this session already handed over its work")
    claim = db.conn.execute("SELECT * FROM session_switches WHERE root_id=?",
                            (old_id,)).fetchone()
    if claim and claim["state"] == "failed" and claim["new_root_id"] is None:
        _ensure_source_owner(claim)
        if successor is None:
            return claim
        # Only retire this receipt inside the transaction transferring the source's work.
        db.conn.execute("DELETE FROM session_switches WHERE root_id=?", (old_id,))
        return None
    if claim and (claim["state"] != "switching" or claim["new_root_id"] != successor or
                  (successor is None and not staging)):
        raise agents.AgentError("a provider switch has already claimed this session")
    return claim


def _ensure_source_owner(claim) -> None:
    from brindle import agents, identity_lock

    if owner := claim["source_owner"]:
        identity_lock.ensure_owner(owner)
    # Older receipts have only the source agent's identity record.
    elif locked := identity_lock.locked_by(claim["root_id"], fresh=True):
        raise agents.AgentError(identity_lock.message(locked))


def ensure_launch_source(db: DB, root_id: str) -> None:
    claim = db.conn.execute("SELECT root_id, source_owner FROM session_switches WHERE new_root_id=?",
                            (root_id,)).fetchone()
    if claim:
        _ensure_source_owner(claim)


def _release_untransferred(db: DB, row, now: float) -> None:
    """Retire the old stage in the transaction that records its replacement."""
    from brindle import agents, identity_lock, sessions

    source = row["root_id"]
    _ensure_source_owner(row)
    ap = db.get_autopilot(source)
    if db.mark(source, sessions.TRANSFERRED_TO) or (ap and sessions.handed_away(ap)):
        raise agents.AgentError("the source's provider switch needs reconciliation")
    if stage := row["new_root_id"]:
        old, new = db.get_agent(source), db.get_agent(stage)
        if (not old or not new or new.workspace_id != old.workspace_id or new.parent_id is not None
                or new.mode != "interactive" or new.provider != row["to_provider"] or new.status != "paused"
                or new.tmux_window or new.session_ref
                or not db.mark(stage, LAUNCH_BILLING) or db.children(stage)
                or sessions._owns_unfinished_goal(db.get_autopilot(stage))):
            raise agents.AgentError("the staged supervisor needs reconciliation")
        identity_lock.ensure(old, fresh=True)
        identity_lock.ensure(new, fresh=True)
        # Keep the row and its prompt quarantined, even after the source claims a new switch.
        db.conn.execute("INSERT OR REPLACE INTO agent_marks VALUES (?, ?, ?)", (stage, ABANDONED_STAGE, source))
        db.conn.execute("UPDATE agents SET dismissed_at=? WHERE id=?", (now, stage))
    db.conn.execute("DELETE FROM session_switches WHERE root_id=? AND state IN ('switching','failed')", (source,))


def check_transfer_target(db: DB, old_id: str, new: Agent) -> None:
    from brindle import agents, identity_lock, provider_switch

    claim = check_transfer_source(db, old_id, successor=new.id)
    if stays(db, new.id):
        raise agents.AgentError(f"{new.id} works on a request accepted in Team chat and takes no other session's work")
    if claim:
        _ensure_source_owner(claim)
    outgoing = db.conn.execute("SELECT 1 FROM session_switches WHERE root_id=? UNION ALL "
                               "SELECT 1 FROM provider_switches WHERE root_id=? AND state IN ('switching', 'done')",
                               (new.id, new.id)).fetchone()
    if outgoing:
        raise agents.AgentError("the destination has an outgoing provider switch")
    if not claim:
        check_incoming_claim(db, new.id)
    expected = claim["to_provider"] if claim else pinned_provider(db, old_id)
    if expected is not None:
        if claim and db.mark(new.id, LAUNCH_BILLING):
            current = db.get_agent(new.id)
            if (not current or current.parent_id or current.mode != "interactive" or current.dismissed_at
                    or current.status != "paused"):
                raise agents.AgentError("the staged supervisor changed during the provider switch")
            identity_lock.ensure(current, fresh=True)
            ws = db.get_workspace(current.workspace_id)
        else:
            current, ws = provider_switch.switch_source(db, new.id)
        if current.provider != expected or not ws or ws.id != new.workspace_id:
            raise agents.AgentError("the successor changed during the provider switch")


def transfer_pin(db: DB, old_id: str, new: Agent) -> None:
    """Move the pin with its session in the handover transaction."""
    if pinned_provider(db, old_id) != new.provider:
        return
    db.conn.execute("DELETE FROM session_provider_pins WHERE agent_id=?", (old_id,))
    db.conn.execute("INSERT OR REPLACE INTO session_provider_pins VALUES (?, ?)", (new.id, new.provider))
    db.set_mark(new.id, EXCLUDED_CHOICE, db.mark(old_id, EXCLUDED_CHOICE))


def _finished_switch(db: DB, row, to_provider: str) -> SwitchResult:
    from brindle import agents, sessions

    source = row["root_id"]
    destination = sessions.transfer_destination(db, source)
    if destination and destination != row["new_root_id"]:
        raise agents.AgentError(f"Session {source} moved its work to session {destination}.")
    if destination and row["to_provider"] != to_provider:
        raise agents.AgentError(f"Session {source} already switched to {row['to_provider']}. "
                                f"Use `brindle switch {to_provider} --session {destination}`.")
    new = db.get_agent(destination) if destination else None
    if not new or new.dismissed_at is not None:
        raise agents.AgentError("the session's earlier provider switch needs reconciliation")
    if row["pending_pause"]:  # Receipt from before pause-first switching.
        _finish_pause(db, source)
    return SwitchResult(root_id=new.id, workers_moved=row["workers_moved"])


def switch(db: DB, root_id: str, to_provider: str, now: float, *,
           expected_per_token: bool | None = None, billing_revision: str | None = None,
           by_agent: bool = False, shown_excluded: bool = False) -> SwitchResult:
    """Claim once per source root. Repeated requests share a result while it is current.

    Hand over in the same checkout. The explicit choice consents to per-token
    billing and creates no automatic return offer. ``shown_excluded``: the app's form showed the person
    that the provider is excluded (``expected_per_token`` says a form asks).
    """
    from brindle import agents, provider_switch, sessions, signin_pause
    from brindle.tasks import session_queue_lock

    # The form or CLI can address the paused source or its incomplete successor.
    incoming = _resume_claim(db, root_id)
    if incoming:
        root_id = incoming["root_id"]
    with provider_switch.switch_lock(db, root_id), agents.resume_lock(root_id):
        row = db.conn.execute("SELECT * FROM session_switches WHERE root_id=?", (root_id,)).fetchone()
        if row is not None:
            if row["state"] == "done":
                return _finished_switch(db, row, to_provider)
            if row["state"] in ("handed_over", "resuming") and row["to_provider"] != to_provider:
                raise agents.AgentError(f"Finish the provider switch with `brindle switch {row['to_provider']} "
                                        f"--session {root_id}`.")
            new = db.get_agent(row["new_root_id"]) if row["new_root_id"] else None
            if new is not None:
                if row["state"] in ("handed_over", "resuming"):
                    with agents.resume_lock(new.id):
                        row = db.conn.execute("SELECT * FROM session_switches WHERE root_id=?", (root_id,)).fetchone()
                        if row is None or row["new_root_id"] != new.id:
                            raise agents.AgentError("the session's provider switch changed during replay")
                        if row["state"] == "done":
                            return _finished_switch(db, row, to_provider)
                        old, new = db.get_agent(root_id), db.get_agent(new.id)
                        if (row["state"] not in ("handed_over", "resuming") or not old or not new
                                or new.parent_id is not None or new.provider != row["to_provider"]
                                or old.workspace_id != new.workspace_id or not db.get_workspace(new.workspace_id)
                                or db.mark(root_id, sessions.TRANSFERRED_TO) != new.id):
                            raise agents.AgentError("the session's earlier provider switch needs reconciliation")
                        _ensure_source_owner(row)
                        if row["pending_pause"]:
                            _finish_pause(db, root_id)
                        sessions._finish_goal_transfer(db, old.id, new.id, replay=True)
                        sessions._repoint_orphaned_tasks(db, new.id)
                        # A fresh preview can replace the original launch approvals.
                        if (isinstance(billing_revision, str) and billing_revision.startswith("resume:")
                                and to_provider == new.provider):
                            target, approvals, excluding = _recovery_choice(db, row, now)
                            if (not target["available"] or billing_revision != target["billing_revision"]
                                    or expected_per_token not in (None, target["per_token"])):
                                raise agents.AgentError("Billing changed. Review the transferred session's billing again.")
                            if by_agent:
                                _refuse_excluded(to_provider, excluding)
                            if expected_per_token is not None and excluding and not shown_excluded:
                                raise agents.AgentError("Routing changed for this provider. Review it and select a provider again.")
                            with db.tx() as c:
                                # The probes took time: an exclusion added or removed meanwhile needs a fresh choice.
                                if set(_excluding(db, new, db.get_workspace(new.workspace_id)).get(to_provider, [])) != set(excluding):
                                    raise agents.AgentError("Routing changed for this provider. Review it and select a provider again.")
                                for aid, approval in approvals.items():
                                    c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=?",
                                              (json.dumps(asdict(approval)), aid, LAUNCH_BILLING))
                                _approve_exclusions(db, new.id, excluding)
                        elif excluding := _excluding(db, new, db.get_workspace(new.workspace_id)).get(new.provider):
                            # Excluded since: only a fresh preview can show the person that.
                            if by_agent:
                                _refuse_excluded(to_provider, excluding)
                            raise agents.AgentError("Routing changed for this provider. Review it and select a provider again.")
                        return _complete(db, old.id, new)
            if row["state"] not in ("switching", "failed"):
                raise agents.AgentError("the session's earlier provider switch needs reconciliation")
            _ensure_source_owner(row)

        check_ready_to_resume(db, root_id)
        revision = db.mark(root_id, sessions.OWNERSHIP_REVISION)
        root, ws = provider_switch.switch_source(db, root_id, allow_paused=True)
        if db.conn.execute("SELECT 1 FROM provider_switches WHERE root_id=? AND state IN ('switching', 'done')",
                           (root_id,)).fetchone():
            raise agents.AgentError("a quota switch has already claimed this session")
        choices = _targets(db, root, ws, now, selected=to_provider)
        if not choices or not choices[0][0]["available"]:
            raise agents.AgentError("the target provider is unavailable for this session")
        target, paid_workers, billing, excluding = choices[0]
        if by_agent:
            _refuse_excluded(to_provider, excluding)
        # A legacy form with only the aggregate flag can consent to a free switch. One from before exclusions
        # were listed sends the revision too, but it never showed that the provider is excluded.
        revision_changed = (billing_revision != target["billing_revision"] if billing_revision is not None
                            else bool(expected_per_token))
        unseen = expected_per_token is not None and bool(excluding) and not shown_excluded
        if revision_changed or unseen or (expected_per_token is not None and target["per_token"] != expected_per_token):
            raise agents.AgentError("Billing or routing changed for this provider. Review it and select a provider again.")
        # Eligibility probes can take time. Check the source again before committing to a handover.
        source_owner = (row["source_owner"] if row is not None else None) or signin_pause.recorded_identity(root_id)
        live, live_ws = provider_switch.switch_source(db, root_id, fresh=True, allow_paused=True)
        source = (root.provider, root.profile, root.config_home, ws)
        if (live.provider, live.profile, live.config_home, live_ws) != source:
            raise agents.AgentError("the session changed while checking the target provider")

        def check_exclusions() -> None:
            # One removed counts too: the choice recorded would outlive it, and hide it if it's added again.
            if set(_excluding(db, root, ws).get(to_provider, [])) != set(excluding):
                raise agents.AgentError("Routing changed for this provider. Review it and select a provider again.")

        # A message being typed to the source goes in first, as at a quota switch's claim.
        with agents.delivery_lock(root_id), db.tx() as c:
            if row is not None:
                _release_untransferred(db, row, now)
            check_transfer_source(db, root_id)
            check_exclusions()    # waiting for the lock can take time
            if db.mark(root_id, sessions.OWNERSHIP_REVISION) != revision:
                raise agents.AgentError("the source took on new work while checking the target provider")
            claim = c.execute("INSERT INTO session_switches "
                              "(root_id, to_provider, state, created_at, paid_workers, source_owner) "
                              "VALUES (?, ?, 'switching', ?, ?, ?) RETURNING root_id, source_owner",
                              (root_id, to_provider, now, json.dumps(sorted(paid_workers)), source_owner)).fetchone()

        def stage_successor(new: Agent) -> None:
            # agents.spawn calls this in the transaction inserting the paused supervisor.
            _ensure_source_owner(claim)
            db.conn.execute("UPDATE session_switches SET new_root_id=? WHERE root_id=?", (new.id, root_id))
            db.conn.execute("INSERT INTO agent_marks VALUES (?, ?, ?)", (new.id, LAUNCH_BILLING, json.dumps(asdict(billing))))
            db.conn.execute("INSERT INTO session_provider_pins (agent_id, provider) VALUES (?, ?) "
                            "ON CONFLICT(agent_id) DO UPDATE SET provider=excluded.provider", (new.id, to_provider))
            _approve_exclusions(db, new.id, excluding)

        try:
            with session_queue_lock(db, root_id, transfer=True):
                _pause_tree(db, live)
                if db.mark(root_id, sessions.OWNERSHIP_REVISION) != revision:
                    raise agents.AgentError("the source took on new work during the pause")
            routes = _worker_routes(db, root_id, to_provider, paid_workers)
            check_exclusions()    # the routes skip this provider's exclusions, and the pause took time
            _ensure_source_owner(claim)

            def final_routes():
                check_exclusions()    # starting the successor took time too
                return routes

            new = provider_switch.handover_supervisor(db, live, ws, to_provider, now, pause_old=False,
                                                      fresh=True, before_release=stage_successor, worker_routes=final_routes)
        except Exception:
            with db.tx() as c:
                c.execute("DELETE FROM session_switches WHERE root_id=? AND new_root_id IS NULL "
                          "AND source_owner IS NULL", (root_id,))
                c.execute("UPDATE session_switches SET state='failed' WHERE root_id=? AND state='switching'", (root_id,))
            provider_switch.release_held(db, root_id)   # it may not have been paused yet
            raise
        return _complete(db, live.id, new)


def pinned_provider(db: DB, root_id: str) -> str | None:
    """Return the current root's manual routing pin, or None for ordinary routing."""
    row = db.conn.execute("SELECT provider FROM session_provider_pins WHERE agent_id=?", (root_id,)).fetchone()
    return row["provider"] if row else None


# Enable when the pin reader and every routing path are ready together.
PIN_ROUTING = True


def worker_identity_allows_switch(db: DB, agent: Agent) -> bool:
    from brindle import identity_lock

    ws = db.get_workspace(agent.workspace_id)
    return (ws is not None and not identity_lock.locked_by(agent.id, fresh=True)
            and not identity_lock.workspace_locked(db, ws, fresh=True))


def worker_can_switch(agent: Agent | None) -> bool:
    from brindle import agents

    return bool(agent and agent.parent_id and agent.dismissed_at is None and agent.status != "done"
                and not agents.finished_reporting(agent))


def routing_pin(db: DB, caller_id: str | None) -> str | None:
    if not PIN_ROUTING or not caller_id:
        return None
    from brindle import autopilot

    return pinned_provider(db, autopilot.root_of(db, caller_id))


def excluded_choice(db: DB, caller_id: str | None, repo_root: str | None) -> str | None:
    """The pinned provider when the person switched the session to it while ``repo_root``
    excluded it. An exclusion added after a switch, or another repo's, still applies."""
    from brindle import autopilot

    pin = routing_pin(db, caller_id)
    if not pin:
        return None
    return pin if repo_root in json.loads(db.mark(autopilot.root_of(db, caller_id), EXCLUDED_CHOICE) or "[]") else None
