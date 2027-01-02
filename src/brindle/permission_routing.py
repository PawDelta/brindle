"""Permission asks go to the worker's supervisor before the person.

A request brindle's policy leaves to the person (an ask) is held by the
worker's hook as before (brindle.agents._hold_for_app), but for its first
``permission_supervisor_hold_seconds`` it is its supervisor's: brindle sends
the supervisor the request, and the supervisor answers allow or deny, or
escalates it to the person, with the answer_permission tool. The person sees
it only once the supervisor escalates, doesn't answer in time, or can't be
told; and from the start when a person-only rule asks (pushes into the
default or a release branch, ``Rule.person_only``) or the worker has no live
supervisor.

The supervisor's answer reaches the hook the same way the person's does:
through the daemon's hold (brindle.daemon.holds), never the database, which
a worker could write. The daemon tells who is answering from the calling
process's ancestry (daemon.peer.caller_agents), not from anything the caller
says: a worker never answers its own request, and a supervisor only its own
workers'.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time

from brindle.db import DB, Agent, request_subagent

log = logging.getLogger("brindle.permission_routing")

# The presets whose asks are the person's alone, also in a store seeded before
# Rule.person_only existed.
PERSON_ONLY_PRESETS = ("d-push-default", "d-push-release", "d-push-release-sub")
CHOICES = ("allow", "deny", "escalate")
# What a supervisor's answer is released to the hook as, and what the CLI is told.
SUPERVISOR_ANSWERS = {"allow": "supervisor_allow", "deny": "supervisor_deny"}
AS_ANSWER = {"supervisor_allow": "allow_once", "supervisor_deny": "deny"}
REASON_CHARS = 300


class RoutingError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def person_only(decision) -> bool:
    """Whether a rule that asks for this is the person's alone."""
    rules = [r for r in (decision.rule, *decision.asks) if r is not None]
    return any(r.person_only or (r.source == "preset" and r.id in PERSON_ONLY_PRESETS) for r in rules)


def supervisor_for(db: DB, agent: Agent, decision) -> Agent | None:
    """The supervisor that answers ``agent``'s ask before the person: its own
    (``parent_id``), running and not paused. None (the person's alone) for a
    person-only ask, or a worker with no such supervisor."""
    from brindle import agents

    if decision is None or decision.decision != "ask" or person_only(decision):
        return None
    if not agent.parent_id or agent.parent_id == agent.id:
        return None
    supervisor = db.get_agent(agent.parent_id)
    if supervisor is None or agents._closed(supervisor) or not agents.runs_process(supervisor):
        return None
    return supervisor


def waits_on_supervisor(db: DB, agent: Agent) -> bool:
    """Whether the request ``agent``'s hook holds is still its supervisor's to
    answer. Bounded by the window itself, not only the row: a hook killed while
    holding leaves its row behind, and the worker must not go unreported for it."""
    row = db.hook_permission_request(agent.id)
    return row is not None and _in_supervisors_window(db, agent, row)


def _in_supervisors_window(db: DB, agent: Agent, row) -> bool:
    from brindle.config import load_repo_config

    if row["channel"] != "supervisor":
        return False
    ws = db.get_workspace(agent.workspace_id)
    seconds = load_repo_config(ws.repo_root).permission_supervisor_hold_seconds if ws else 0
    return time.time() < row["created_at"] + seconds


def holds_one_for_person(db: DB, agent: Agent) -> bool:
    """Whether any request ``agent``'s hooks hold is the person's to answer, a newer
    one still its supervisor's or not (parallel subagents ask at once)."""
    return any(r["channel"] in ("hook", "supervisor") and not _in_supervisors_window(db, agent, r)
               for r in db.permission_requests_of(agent.id))


def waits_on_person(db: DB, agent: Agent):
    """The request ``agent``'s hook holds for the person to answer (its
    ``permission_requests`` row), or None: none is held, or it is still its
    supervisor's (``waits_on_supervisor``). A worker so held does nothing
    until the person answers, so it never counts as work in progress that
    will wake its supervisor on its own."""
    row = db.hook_permission_request(agent.id)
    if row is None or waits_on_supervisor(db, agent):
        return None
    return row


def being_decided(db: DB, agent: Agent) -> bool:
    """Whether what ``agent`` waits on is still brindle's or its supervisor's to
    decide, so no surface shows it as needing the person. For display only: it
    answers nothing. Every yes is bounded (the supervisor's window,
    ``worker_prompts.deciding``), and one request that is the person's among
    several makes it a no."""
    from brindle import worker_prompts

    if agent.status != "waiting":
        return False
    rows = db.permission_requests_of(agent.id)
    # An ended hold's row ('prompt') is over once its thread has a newer request held.
    held = {request_subagent(r): i for i, r in enumerate(rows) if r["channel"] in ("hook", "supervisor")}
    asked = [r for i, r in enumerate(rows) if r["channel"] != "answered" and r["answer"] is None
             and not (r["channel"] == "prompt" and i < held.get(request_subagent(r), -1))]
    if asked:   # its hook recorded them, and says whose they are
        return all(_in_supervisors_window(db, agent, r) for r in asked)
    return worker_prompts.deciding(db, agent)


def card_ref(agent: Agent, request_id: str, kind: str = "permission") -> str:
    """need_user's ``ref`` for the person's card of what ``agent`` waits on
    (service.inbox.card_open): its permission request ``request_id`` (a hook's
    or its pane's), or (``kind`` "prompt") the token from
    ``worker_prompts.card_token``."""
    return f"{kind}:{agent.id}:{request_id}"


def person_hold(db: DB, a: Agent) -> tuple[str, str] | None:
    """The newest live permission for the person."""
    from brindle import permissions
    from brindle.daemon import holds

    try:
        rows = [r for r in db.permission_requests_of(a.id) if r["channel"] in ("hook", "supervisor")]
        request_ids = [r["tool_use_id"] for r in rows]
        recorded = {r["tool_use_id"]: [permissions.request_digest(r["request"], r["suggestions"]), r["channel"]]
                    for r in rows}
        live = holds.live_request_ids(a.id, request_ids, rows=recorded)
        if live is None:
            live = holds.live_request_ids(a.id, request_ids, rows=recorded, local_only=True) or set()
        for row in reversed(rows):
            if row["tool_use_id"] in live:
                summary = permissions.Request.from_dict(json.loads(row["request"])).summary()
                return row["tool_use_id"], summary
    except Exception:  # noqa: BLE001 - unknown: the note claims no card
        return None
    return None


def tell_waiting_on_person(db: DB, agent_id: str, what: str, request_id: str | None = None) -> bool:
    """Tell worker ``agent_id``'s supervisor, once per spell of waiting, that
    the worker waits on the person to answer the permission request ``what``
    and can't go on until they do. Sent when the request becomes the person's
    (and by the stuck sweep, cull.note_stuck, which shares the claim): an idle
    supervisor otherwise hears nothing and waits on a result that never comes.
    ``request_id`` names the exact Inbox card when the caller has one.
    False when it wasn't sent: no live supervisor, or already told."""
    from brindle import agents, tmux

    a = db.get_agent(agent_id)
    if a is None or not a.parent_id or a.parent_id == a.id or a.mode not in agents.REPORTING_MODES:
        return False
    supervisor = db.get_agent(a.parent_id)
    if supervisor is None or agents._closed(supervisor) or not agents.runs_process(supervisor):
        return False
    since = a.status_since or a.created_at
    won, previous = db.claim_note(a.id, since)
    if not won:
        return False
    ws = db.get_workspace(a.workspace_id)
    where = f" on branch `{ws.branch}`" if ws else ""
    attach = f", or in its pane (`brindle attach {ws.name}`)" if ws else ""
    # Only a request whose card brindle knows is claimed to be in the Inbox already.
    told = (f"The person already has its card in the Inbox: don't ask them again. If you call need_user "
            f"about it, pass ref=\"{card_ref(a, request_id)}\" so no second card is made. Plan around it"
            if request_id else "Tell the person exactly what is pending, plan around it")
    body = (f"[brindle] Worker {a.id} ({a.profile}){where} is waiting for the person to answer a "
            f"permission request: {what}\n\nIt can't continue until they answer it in the brindle "
            f"app{attach}. {told}, or remove the workspace if the work is no longer needed.")
    try:
        agents.send_message(db, supervisor.id, body, sender_id=a.id)
    except (agents.AgentError, tmux.TmuxError, OSError):
        db.release_note(a.id, since, previous)
        log.info("brindle: couldn't tell supervisor %s that %s waits on the person", supervisor.id, a.id)
        return False
    return True


def _fenced(text: str) -> str:
    """``text`` verbatim (newlines kept) in a code fence no line of it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _canonical(tool_input: object) -> str:
    return json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)


def join_key(digest: str, tool_input: object) -> str | None:
    """What two held requests must share for one supervisor answer to settle
    both: the request as recorded (``digest``) and the CLI's complete tool
    input, which the recorded request leaves out (an MCP call's arguments,
    an edit's contents). None when the input isn't known: then it joins
    nothing."""
    if tool_input is None:
        return None
    return hashlib.sha256(f"{digest}\0{_canonical(tool_input)}".encode()).hexdigest()


def ask_supervisor(db: DB, agent: Agent, supervisor: Agent, request_id: str, req, reason: str,
                   seconds: float, tool_input: object = None) -> bool:
    """Send ``supervisor`` the complete request (the command verbatim, the
    CLI's whole tool input, and where it runs: what an allow allows) now,
    mid-turn where its CLI takes that (its own inbox), whole rather than as
    a "new messages" notice. False when it couldn't be sent: the person has
    the request from then on."""
    from brindle import agents, tmux

    why = reason.removesuffix("; asking the user") or "no rule allows it"
    shown = [_fenced(req.command)] if req.command else []
    if tool_input is not None:
        shown.append("Its complete tool input:\n" + _fenced(json.dumps(tool_input, indent=2, ensure_ascii=False,
                                                                         default=str)))
    elif not req.command:
        shown.append(_fenced(req.target()))
    body = (f"[brindle] Worker {agent.id} ({agent.profile}) asks to use {req.tool} ({req.kind}; {why}), "
            f"in {req.cwd or req.worktree or '?'}:\n" + "\n".join(shown) + "\n"
            f"It's yours to answer before the person: answer_permission(agent_id=\"{agent.id}\", "
            f"request_id=\"{request_id}\", answer=\"allow\" | \"deny\" | \"escalate\", reason=\"...\") "
            f"within {round(seconds)}s. An allow allows exactly the request above, once. Escalate what "
            f"the person should decide; after {round(seconds)}s the person is asked.")
    try:
        agents._send_message(db, supervisor, body, None)
    except (agents.AgentError, tmux.TmuxError, OSError):
        log.info("brindle: couldn't ask supervisor %s about %s's request", supervisor.id, agent.id)
        return False
    return True


def answer(db: DB, callers: set[str], worker_id: str, request_id: str, choice: str, reason: str = "") -> dict:
    """The daemon's side of a supervisor's answer: ``choice`` (allow, deny or
    escalate) to the request ``request_id`` worker ``worker_id``'s hook
    holds, from a process of the agents ``callers``. Refused unless the
    worker's own supervisor is among them and the worker isn't, and while
    the request is still the supervisor's (not person-only, escalated, or
    past its time). Every identical request of the worker's waiting on the
    supervisor is answered with it."""
    from brindle import worker_prompts
    from brindle.daemon.holds import HOLDS

    if choice not in CHOICES:
        raise RoutingError("invalid", f"answer must be one of {', '.join(CHOICES)}", 400)
    worker = db.get_agent(worker_id)
    if worker is None:
        raise RoutingError("not_found", f"no agent {worker_id}", 404)
    if worker.id in callers:
        raise RoutingError("forbidden", "a worker can't answer its own permission request", 403)
    if not worker.parent_id or worker.parent_id not in callers:
        raise RoutingError("forbidden", f"only {worker.id}'s own supervisor answers its permission requests", 403)
    if request_id.startswith(worker_prompts.PREFIX):
        # A permission at its CLI's own prompt, read off its pane (brindle.worker_prompts).
        shown = worker_prompts.current(db, worker) if choice != "escalate" else None
        if shown is not None and shown.request_id == request_id and not shown.keys:
            raise RoutingError("conflict", f"brindle can't press an answer on {worker.id}'s prompt: escalate it to "
                                           "the person, or send the worker guidance with send_message")
        ok = (worker_prompts.escalate(db, worker, request_id) if choice == "escalate"
              else worker_prompts.answer(db, worker, request_id, choice, " ".join(reason.split())[:REASON_CHARS],
                                         by="supervisor"))
        if not ok:
            raise RoutingError("conflict", f"{worker.id}'s request {request_id} isn't waiting on you: it is the "
                                           "person's (your time ran out or you escalated it), answered already, "
                                           "or no longer on its screen")
        return {"answer": choice, "requests": [request_id]}
    done = HOLDS.settle(worker.id, request_id, SUPERVISOR_ANSWERS.get(choice), " ".join(reason.split())[:REASON_CHARS])
    if not done:
        raise RoutingError("conflict", f"{worker.id}'s request {request_id} isn't waiting on you: it is the "
                                       "person's (person-only, escalated, or your time ran out), answered "
                                       "already, or no longer held")
    if choice == "escalate":
        for r in done:
            db.update_permission_request(worker.id, r, channel="hook")
    return {"answer": choice, "requests": done}


def answer_via_daemon(worker_id: str, request_id: str, choice: str, reason: str = "") -> str:
    """The answer_permission tool: ``answer`` above, in the daemon, which
    checks who this process belongs to."""
    from brindle.daemon import holds

    got = holds.post(f"{holds.PREFIX}/{request_id}/supervise",
                     {"agent_id": worker_id, "answer": choice, "reason": reason}, holds.CALL_SECONDS)
    if got is None:
        return "Not answered: brindle's daemon isn't running, so the person answers it."
    status, data = got
    if status != 200:
        return f"Not answered: {(data.get('error') or {}).get('message', 'refused')}"
    n = len(data.get("requests") or [])
    also = f" (and {n - 1} identical request{'s' if n > 2 else ''})" if n > 1 else ""
    if choice == "escalate":
        return f"Escalated {worker_id}'s request{also} to the person."
    return f"Answered {choice} to {worker_id}'s request{also}."
