"""List paused sessions and clean up closed or expired sessions.

A session is an interactive agent (usually a supervisor) plus every agent it
started. Closing its chat pauses it: processes stop, and the work (branches,
worktrees, CLI conversations) stays on disk for `brindle continue`. Paused
sessions use no memory, but their worktrees use disk. The person's retention
setting applies to chats they left paused.

The hourly worktree sweep saves uncommitted changes before removing a closed
session's worktree. It archives and deletes local branches with merged work
when their reflog shows they advanced from their starting commit.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from brindle import (agents, bus, config, debuglog, disk, git, history, identity_lock, knowledge, paths, pool,
                     scratch, tmux, workspaces)
from brindle.db import DB, GOAL_REACHED_MARK, Agent, GoalArchiveError, Workspace

log = logging.getLogger(__name__)

_TERMINAL_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean_label(text: str | None) -> str:
    """Remove terminal control characters from a stored label."""
    return _TERMINAL_CONTROLS.sub("", text or "").strip()


def fallback_label(profile: str, provider: str, headless: object = None) -> str:
    """What a session with neither a name nor a goal summary is called."""
    name = profile.replace("-", " ").capitalize()
    if provider != "claude":
        return f"{name} ({provider})"
    return f"{name} (headless)" if headless else name


def normalize_name(raw: str | None) -> str | None:
    """Keep a name on one line. An empty name clears it."""
    return " ".join((raw or "").split())[:80] or None


def rename(db: DB, root_id: str, name: str | None) -> str | None:
    root = db.get_agent(root_id)
    if root is None or root.parent_id is not None or root.mode != "interactive":
        raise agents.AgentError(f"no session {root_id!r}")
    identity_lock.ensure(root, fresh=True)   # not a cached answer: an account switch moments ago still stops it
    name = normalize_name(name)
    db.update_agent(root.id, name=name)
    refresh_window_title(db, root.id)
    return name


def window_title(db: DB, root_id: str) -> str | None:
    """``<short id> · <name>`` for the session's tmux window, matching its sidebar row."""
    root = db.get_agent(root_id)
    if root is None or identity_lock.locked_by(root_id):
        return None
    label = display_name(db, root_id) or fallback_label(root.profile, root.provider, root.headless)
    return f"{root_id[:4]} · {label}"


def refresh_window_title(db: DB, root_id: str) -> None:
    """Retitle the session's chat window from its current name or summary.

    Only a live pane tagged as this session's, on the session's own tmux
    server, is touched: tmux reuses pane ids after a restart, so a paused
    session's stored id can name another session's window. A rename or goal
    change landing while this writes is caught by reading the title again
    afterwards and writing again until they agree: every writer commits before
    it refreshes, so whichever write comes last carries the newest title, however
    many renames overlap. A missing pane or tmux leaves the window as it is."""
    from brindle import tmux

    while True:
        root = db.get_agent(root_id)
        title = window_title(db, root_id) if root is not None and root.parent_id is None else None
        if not title or not root.tmux_window:
            return
        try:
            if agents.own_panes(root).tags.get(root.tmux_window, {}).get(tmux.AGENT_TAG) != root.id:
                return
            tmux.set_window_title(root.tmux_window, root.id, title, server=agents.server_of(root))
        except (OSError, tmux.TmuxError):
            return
        if window_title(db, root_id) == title:
            return


def display_name(db: DB, root_id: str) -> str | None:
    """The person's name or the automatic goal summary, if available."""
    root = db.get_agent(root_id)
    if root is None or identity_lock.locked_by(root_id):
        return None
    if name := clean_label(root.name):
        return name
    ap = db.get_autopilot(root_id)
    return (clean_label(ap.summary) or None) if ap else None


@dataclass
class Session:
    root: Agent
    workspace: Workspace          # where the root (the chat) runs
    members: list[Agent]          # root + everything it started
    branches: list[str]           # worker branches, for display

    @property
    def paused_at(self) -> float:
        return self.root.status_since or self.root.created_at


def _owned_pane_running(db: DB, agent: Agent, panes: tmux.PaneSnapshot, owners: dict[str, str]) -> bool:
    if not agent.tmux_window or not agents.runs_process(agent):
        return False
    return _alive_and_owned(db, agent, panes, owners)


def _alive_and_owned(db: DB, agent: Agent, panes: tmux.PaneSnapshot, owners: dict[str, str]) -> bool:
    # On another server, its own panes say whose its pane is.
    mine = owners if agents.same_server(agent, panes) else None
    return agents.is_alive(agent, panes) and agents.owns_pane(db, agent, mine)


def _paused_chat(a: Agent) -> bool:
    return a.mode == "interactive" and a.status in ("paused", "failed")


def _closed_chat(a: Agent) -> bool:
    return a.parent_id is None and a.mode == "interactive" and a.dismissed_at is not None


def _closed_owners(db: DB, members: list[Agent]) -> dict[str, Agent]:
    from brindle import autopilot

    roots = {a.id: a.id if a.parent_id is None else autopilot.root_of(db, a.id) for a in members}
    owners = {a.id: a for a in members if a.parent_id is None}
    owners.update(db.get_agents(set(roots.values()) - owners.keys()))
    return {aid: owners[rid] for aid, rid in roots.items() if rid in owners and _closed_chat(owners[rid])}


def _session_running(db: DB, members: list[Agent] | tuple[Agent, ...]) -> bool:
    panes = tmux.list_panes()
    owners = agents.pane_owners(db, panes)
    return any(_owned_pane_running(db, a, panes, owners) for a in members)


def subject_to_retention(a: Agent) -> bool:
    """Whether the person's paused-session setting protects this chat from cleanup."""
    return a.dismissed_at is None and _paused_chat(a)


def worktree_retention_guard(db: DB, workspace_id: str, *, defer_closed: bool = False) -> str | None:
    members = db.list_agents(workspace_id)
    if defer_closed and _closed_owners(db, members):
        return "the hourly sweep handles closed chats"
    if any(subject_to_retention(a) for a in members):
        return "a paused chat can still resume"
    return None


def paused(db: DB, repo_root: str, panes: tmux.PaneSnapshot | None = None,
           owners: dict[str, str] | None = None, *, include_moved: bool = False,
           also: set[str] = frozenset()) -> list[Session]:
    """Paused sessions that still own their work in ``repo_root``, newest first. A
    "failed" chat whose pane is still running isn't one: that status also
    marks a live chat (a brief whose delivery wasn't confirmed, an auth error
    on one turn), and dropping it (see enforce) would close it mid-session.
    ``panes`` and ``owners``: a snapshot and its pane_owners to read instead
    of asking tmux (both or neither). Retention includes moved sessions.
    ``also``: chats to list though not recorded as paused (service.sessions' gone ones)."""
    out = []
    if panes is None or owners is None:
        panes = owners = None
    for ws in db.find_workspaces(repo_root):
        for a in db.list_agents(ws.id):
            if not (_paused_chat(a) or a.id in also) or (not include_moved and db.mark(a.id, TRANSFERRED_TO)):
                continue
            if a.status == "failed":
                if panes is None:
                    panes = tmux.list_panes()
                    owners = agents.pane_owners(db, panes)
                if _owned_pane_running(db, a, panes, owners):
                    continue
            members = agents.tree(db, a.id)
            branches = []
            for m in members[1:]:
                mws = db.get_workspace(m.workspace_id)
                if mws and mws.kind == "worktree" and mws.branch not in branches:
                    branches.append(mws.branch)
            out.append(Session(a, ws, members, branches))
    return sorted(out, key=lambda s: s.paused_at, reverse=True)


@dataclass
class LiveSession:
    root: Agent
    workspace: Workspace          # where the chat runs (the checkout or a brindle/session-N worktree)
    goal: str                     # one line: the autopilot goal, else the start prompt
    workers: int                  # workers of this session that are running

    @property
    def branch(self) -> str:
        return self.workspace.branch or ""

    @property
    def age(self) -> float:
        return time.time() - self.root.created_at


def goal_line(db: DB, root: Agent) -> str:
    """The session's goal on one line, trimmed for a list."""
    ap = db.get_autopilot(root.id)
    return one_line((ap.goal if ap and ap.goal else root.task) or "")


def one_line(text: str) -> str:
    """The first line of ``text`` that says anything, trimmed for a list."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= 60 else line[:59] + "…"


def live_chat_candidate(agent: Agent) -> bool:
    from brindle.view import past_worker

    return agent.mode == "interactive" and agent.status not in ("paused", "done") and not past_worker(agent)


def live(db: DB, repo_root: str, panes: tmux.PaneSnapshot | None = None,
         owners: dict[str, str] | None = None) -> list[LiveSession]:
    """Live interactive sessions in every workspace of ``repo_root`` (the
    checkout and its ``brindle/session-N`` worktrees), newest first. An agent
    whose recorded pane id a newer agent has since taken (tmux reuses ids)
    isn't live: that pane is the newer agent's. One tmux call per server
    answers for every agent (the app's first load waited on those).
    ``panes`` and ``owners``: a snapshot and its pane_owners to read instead
    (both or neither), shared by a burst of reads over many repos."""
    from brindle.view import past_worker

    if panes is None or owners is None:
        panes = tmux.list_panes()
        owners = agents.pane_owners(db, panes)
    by_server = {getattr(panes, "server", tmux.current_server()): (panes, owners)}

    def alive(agent: Agent) -> bool:
        if not agent.tmux_window:
            return agents.is_alive(agent, panes)
        server = agents.server_of(agent)
        if server not in by_server:
            snapshot = agents.own_panes(agent)
            by_server[server] = (snapshot, agents.pane_owners(db, snapshot))
        return _alive_and_owned(db, agent, *by_server[server])

    out = []
    for ws in db.find_workspaces(repo_root):
        for a in db.list_agents(ws.id):
            if live_chat_candidate(a) and alive(a):
                running = [m for m in agents.tree(db, a.id)[1:]
                           if not past_worker(m) and m.mode != "interactive" and m.status not in ("paused", "done", "failed")
                           and alive(m)]
                out.append(LiveSession(a, ws, goal_line(db, a), len(running)))
    return sorted(out, key=lambda s: s.root.created_at, reverse=True)


HANDOVER_PREFIX = "[brindle handover] You are taking over supervising this work from "
HANDOVER = HANDOVER_PREFIX + (
    "{old}, which ran on branch "
    "{branch}. The goal and milestones, the workers below and any queued tasks are now yours; "
    "call get_progress and list_agents first.{note}{workers}{plans}"
)


def handover_source(prompt: str) -> str | None:
    if prompt.startswith(HANDOVER_PREFIX):
        source, separator, _ = prompt[len(HANDOVER_PREFIX):].partition(", which ran on branch ")
        if separator:
            return source
    return None


# A session's plans (brindle.plans) that still matter: being written, open to the
# person, sent back, or approved (its versions build, and a new draft can start on
# it). Superseded, cancelled and closed plans are history and stay where they were.
LIVE_PLAN_STATES = ("writing", "open", "redirected", "approved")
# Of those, the plan the person hasn't approved yet (plans.HOLDING): a session has at
# most one, the one its queued work waits on. Approved plans pile up, one per approval.
UNAPPROVED_PLAN_STATES = ("writing", "open", "redirected")


def _states(states: tuple[str, ...]) -> str:
    return f"state IN ({','.join('?' * len(states))})"


def live_plans(db: DB, root_id: str, states: tuple[str, ...] = LIVE_PLAN_STATES) -> list[str]:
    """Session ``root_id``'s plans in ``states`` (its live ones by default), oldest first."""
    return [r["id"] for r in db.conn.execute(
        f"SELECT id FROM plans WHERE root_id=? AND {_states(states)} ORDER BY created_at", (root_id, *states))]


def plans_clash(db: DB, old_root_id: str, new_root_id: str) -> list[str]:
    """``new_root_id``'s unapproved plan if ``old_root_id`` has one too: taking
    the old session's plans over would give it two. Empty otherwise."""
    if not live_plans(db, old_root_id, UNAPPROVED_PLAN_STATES):
        return []
    return live_plans(db, new_root_id, UNAPPROVED_PLAN_STATES)


def handover_prompt(db: DB, old_root: Agent, note: str | None) -> str:
    """What the new supervisor is told on start: the handoff note, the workers and the plans it inherits."""
    ws = db.get_workspace(old_root.workspace_id)
    lines = []
    for w in db.children(old_root.id):
        wws = db.get_workspace(w.workspace_id)
        lines.append(f"- {w.id} ({w.profile}, {w.status}) on {wws.branch if wws else '?'}"
                     f", based on {wws.base_branch if wws else '?'}")
    owned = live_plans(db, old_root.id)
    return HANDOVER.format(
        old=old_root.id, branch=ws.branch if ws else "?",
        note=f"\n\nHandoff note:\n{note.strip()}" if note and note.strip() else "",
        workers="\n\nWorkers you inherit:\n" + "\n".join(lines) if lines else "",
        plans=(f"\n\nPlans you inherit: {', '.join(owned)}. Read one with read_plan_state and read_plan; "
               "revise or withdraw it as your own.") if owned else "",
    )


def _move_plan(c, plan_id: str, old_root_id: str, new_root_id: str, *, repo_root: str | None = None) -> None:
    """Plan ``plan_id``'s rows from session ``old_root_id`` to ``new_root_id``, in the caller's
    transaction (a handover, a find, or ``plan_ownership.link_session``). One that closed with its
    session is open again."""
    c.execute("UPDATE plans SET root_id=?, state=CASE WHEN state!='closed' THEN state "
              "WHEN rev=0 THEN 'writing' WHEN json_extract(decision, '$.approved')=0 THEN 'redirected' "
              "ELSE 'open' END WHERE id=?", (new_root_id, plan_id))
    c.execute("UPDATE visuals SET root_id=?, repo_root=COALESCE(?, repo_root) WHERE id=?",
              (new_root_id, repo_root, plan_id))
    # Linked mail follows its plan. Older messages used the plan id in the body.
    c.execute("UPDATE inbox SET agent_id=? WHERE agent_id=? AND delivered_at IS NULL "
              "AND (id IN (SELECT message_id FROM plan_messages WHERE plan_id=?) "
              "OR (sender_id IS NULL AND id NOT IN (SELECT message_id FROM plan_messages) "
              "AND instr(body, ?) > 0))", (new_root_id, old_root_id, plan_id, plan_id))


def _move_plans(c, old_root_id: str, new_root_id: str, *, plan_id: str | None = None,
                repo_root: str | None = None) -> list[tuple[str, str]]:
    """Move session ``old_root_id``'s live plans to ``new_root_id``, in the
    caller's transaction: the plan rows and their visuals (what revising and
    withdrawing check), the grant a draft or a Redirect left for its next
    revision, and brindle's undelivered notices about them. Everything else
    a plan has (revisions, versions, threads, shares, holds, history) is keyed
    by the plan's id and goes with it. If the goal was planned there, the
    new session's offer to plan it first is settled too, as a proposal
    settles it. Moves nothing if both sessions have an unapproved plan: one
    session never holds two. Returns each moved plan's (id, repo_root),
    whose pages the caller moves with :func:`_move_pages`. Finding a specific
    ``plan_id`` moves just that plan and reopens it if it closed with its session."""
    from brindle import plans

    unapproved = (_states(UNAPPROVED_PLAN_STATES), UNAPPROVED_PLAN_STATES)
    moving_draft = f"SELECT 1 FROM plans WHERE root_id=? AND {unapproved[0]}"
    moving_args = (old_root_id, *unapproved[1])
    if plan_id is not None:
        moving_draft = f"SELECT 1 FROM plans WHERE root_id=? AND id=? AND ({unapproved[0]} OR state='closed')"
        moving_args = (old_root_id, plan_id, *unapproved[1])
    moves_draft = c.execute(moving_draft, moving_args).fetchone() is not None
    if moves_draft and c.execute(f"SELECT 1 FROM plans WHERE root_id=? AND {unapproved[0]}",
                                 (new_root_id, *unapproved[1])).fetchone():
        return []
    select = "SELECT p.id, v.repo_root FROM plans p JOIN visuals v ON v.id=p.id WHERE p.root_id=?"
    if plan_id is None:
        rows = c.execute(select + f" AND p.{_states(LIVE_PLAN_STATES)}", (old_root_id, *LIVE_PLAN_STATES))
    else:
        rows = c.execute(select + " AND p.id=?", (old_root_id, plan_id))
    moved = [(r["id"], r["repo_root"]) for r in rows]
    if not moved:
        return []
    # The person already answered the carried goal's plan-first offer there (planned it, said no
    # and asked for a plan anyway, or said yes and its draft is being written): the new session's
    # own offer (set_goal opened one before the plans arrived) would ask again, and hold its work
    # after the approval. Its answer comes across instead, never over a settled one.
    answered = (plans.OFFER_PLANNED, plans.OFFER_DISMISSED, plans.OFFER_ACCEPTED)
    old_offer = c.execute("SELECT offer FROM goal_doc_requests WHERE root_id=?", (old_root_id,)).fetchone()
    if (plan_id is None or moves_draft) and old_offer and old_offer["offer"] in answered:
        c.execute("INSERT OR IGNORE INTO goal_doc_requests (root_id, requested) "
                  "SELECT root_id, 0 FROM autopilot WHERE root_id=?", (new_root_id,))
        c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND (offer IS NULL OR offer LIKE ? "
                  "OR offer=?)", (old_offer["offer"], new_root_id, plans.OFFER_OPEN + "%", plans.OFFER_ACCEPTED))
    for moved_id, _repo in moved:
        _move_plan(c, moved_id, old_root_id, new_root_id, repo_root=repo_root)
    # The one revision a draft or a Redirect allows: the new supervisor writes it now.
    if (plan_id is None or moves_draft) and c.execute(
            "UPDATE OR IGNORE visual_scoped_grants SET root_id=? WHERE root_id=? AND scope='plan'",
            (new_root_id, old_root_id)).rowcount:
        c.execute("UPDATE visual_person_words SET root_id=? WHERE root_id=? AND source='grant:plan'",
                  (new_root_id, old_root_id))
    return moved


def _move_pages(old_root_id: str, new_root_id: str, moved: list[tuple[str, str]],
                done: list[tuple[Path, Path]], *, target_repo: str | None = None) -> None:
    """Move the moved plans' revision pages to the new session's visuals,
    noting each move in ``done`` so a failed commit can put them back. A page
    folder that can't be moved (a file held open on Windows, say) doesn't stop
    the handover: the plan moves all the same, and only its earlier pages are
    missing from the reader. Finding a plan supplies ``target_repo`` and
    lets a failed move abort the adoption."""
    from brindle import visuals

    for plan_id, repo_root in moved:
        src = visuals.page_path(repo_root, old_root_id, plan_id, 1).parent
        if not src.is_dir():
            continue
        dst = visuals.page_path(target_repo or repo_root, new_root_id, plan_id, 1).parent
        try:
            visuals._private_dir(visuals.store_root(target_repo or repo_root))
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        except OSError as e:
            if target_repo is not None:
                raise
            log.warning("brindle: plan %s's pages couldn't move from %s to %s: %s", plan_id, src, dst, e)
            continue
        done.append((src, dst))


@contextmanager
def pages_put_back() -> Iterator[list[tuple[Path, Path]]]:
    """The ``done`` list for :func:`_move_pages`: when the block fails, its rows rolled back, the
    pages moved go back too. Enter it before the transaction."""
    done: list[tuple[Path, Path]] = []
    try:
        yield done
    except BaseException:
        for src, dst in reversed(done):
            try:
                dst.rename(src)
            except OSError:     # the failure that brought us here is the one to report
                log.warning("brindle: couldn't move a plan's pages back from %s to %s", dst, src, exc_info=True)
        raise


# The note on a goal handed to another session: it is no longer this one's.
# set_goal clears it, so a goal set afterwards is the session's own again.
HANDED_AWAY = "Handed over to session "
TRANSFERRED_TO = "session-transferred-to"
# On a supervisor an ordinary handover (not a provider switch, which has its own
# record) still has to stop, naming the session handed over: the one it launched
# until the work moves, then the old one. A resume clears it (agents.resume).
STOP_OWED = "handover-stop"
OWNERSHIP_REVISION = "session-ownership-revision"


def transfer_destination(db: DB, root_id: str) -> str | None:
    """Where the session's work went, following successive handovers."""
    with db.snapshot():
        seen = {root_id}
        destination = None
        while successor := db.mark(destination or root_id, TRANSFERRED_TO):
            if successor in seen:
                raise agents.AgentError(f"Session {root_id}'s handovers need reconciliation.")
            seen.add(successor)
            destination = successor
        return destination


def _redirect_transfers(c, root_id: str, successor: str) -> None:
    """Keep earlier sessions pointing at their work after this hop is retired."""
    c.execute("UPDATE agent_marks SET value=? WHERE kind=? AND value=?",
              (successor, TRANSFERRED_TO, root_id))


def reclaim_work(c, root_id: str) -> None:
    """Retire the previous transfer and its cleanup when this root takes on new work."""
    previous = c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? RETURNING value",
                         (root_id, TRANSFERRED_TO)).fetchone()
    if previous:
        _redirect_transfers(c, root_id, previous["value"])
        c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                  (root_id, OWNERSHIP_REVISION, uuid.uuid4().hex))
        c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, STOP_OWED))
        c.execute("DELETE FROM session_switches WHERE root_id=? AND state='done'", (root_id,))
        c.execute("UPDATE session_switches SET pending_pause=NULL WHERE root_id=?", (root_id,))


def handed_away(ap) -> bool:
    """Whether autopilot row ``ap``'s goal was handed to another session."""
    return ap.state == "blocked" and (ap.note or "").startswith(HANDED_AWAY)


def _owns_unfinished_goal(ap) -> bool:
    return bool(ap and ap.goal and ap.state != "done" and not handed_away(ap))


@dataclass
class Handover:
    agent: Agent                  # the supervisor that now has the session
    why: str | None = None        # why a live supervisor in the destination didn't take it


def handover(db: DB, old_root_id: str, dest: Workspace, note: str | None = None, *,
             pause_old: bool = True) -> Agent:
    """:func:`handover_to`'s supervisor."""
    return handover_to(db, old_root_id, dest, note, pause_old=pause_old).agent


def handover_to(db: DB, old_root_id: str, dest: Workspace, note: str | None = None, *,
                pause_old: bool = True, provider: str | None = None, fresh: bool = False,
                before_release: Callable[[Agent], None] | None = None,
                worker_routes=None, offer_id: str | None = None) -> Handover:
    """Hand a supervisor session to a supervisor running in ``dest``: the
    live one there on ``provider`` (the old session's by default), else a new one.

    Carries over the goal and milestones (with their last results), the
    workers (their ``parent_id``), queued and started tasks, and a handoff note
    that becomes the new supervisor's first message. The old supervisor's
    goal driver is blocked and, with ``pause_old``, the old session paused
    (not when the old supervisor itself is calling: it ends its own turn).
    A live supervisor with an unfinished goal of its own keeps it: a new
    supervisor is started beside it, and ``why`` says so. With ``fresh`` the
    handover always starts a new supervisor. Recovering an unstaged switch
    with a retained company owner also requires a new supervisor so the
    prompt clears its launch check before the transfer. ``before_release`` receives the
    recorded successor before the launch and transfer can release work.
    ``offer_id``: this is that quota switch (brindle.provider_switch). The
    supervisor it launches is noted on the offer with its row, the switch is
    done in the transaction that moves the work.
    One supervisor is left at work however this ends (``STOP_OWED``): the old
    one if the work didn't move, else the new one, and no later step's failure
    undoes that: it is logged and the rest go on."""
    if offer_id is not None or before_release is not None or worker_routes is not None:
        return _handover_to(db, old_root_id, dest, note, pause_old=pause_old, provider=provider, fresh=fresh,
                            before_release=before_release, worker_routes=worker_routes, offer_id=offer_id)
    with _handover_lock(db, old_root_id):
        try:
            return _handover_to(db, old_root_id, dest, note, pause_old=pause_old, provider=provider, fresh=fresh,
                                ordinary=True)
        finally:
            _settle_handover(db, old_root_id)


def _handover_lock(db: DB, old_root_id: str, *, wait: bool = True):
    """Held for a whole ordinary handover, so the sweep leaves one under way
    alone. Not the provider switch's lock: a switch and a handover of one
    session settle who moves it in the transfer, and must not wait for each other."""
    from brindle import provider_switch

    return provider_switch.switch_lock(db, f"handover:{old_root_id}", wait=wait)


def _settle_handover(db: DB, old_root_id: str) -> None:
    """Stop the supervisor a handover of ``old_root_id`` left over, with its
    lock held. What can't be stopped keeps its mark for the next sweep."""
    for row in db.conn.execute("SELECT agent_id FROM agent_marks WHERE kind=? AND value=?",
                               (STOP_OWED, old_root_id)).fetchall():
        agent_id = row["agent_id"]
        try:
            with agents.resume_lock(agent_id, wait=False):
                if db.mark(agent_id, STOP_OWED) is None:
                    continue    # resumed meanwhile
                if db.get_agent(agent_id) is not None:
                    if agent_id == old_root_id or len(agents.tree(db, agent_id)) > 1:   # its work is kept
                        agents.pause(db, agent_id, stop_local_models=False)
                    else:
                        agents.kill(db, agent_id)
                db.set_mark(agent_id, STOP_OWED, None)
        except Exception:  # noqa: BLE001 - the handover's own outcome stands, and the next sweep tries again
            log.exception("brindle: couldn't stop supervisor %s, left over by the handover of %s", agent_id, old_root_id)


def recover_handovers(db: DB) -> None:
    """Finish the handovers a failure or a dead process left half done."""
    for old_root_id in {row["value"] for row in db.marks_of_kind(STOP_OWED)}:
        try:
            with _handover_lock(db, old_root_id, wait=False):
                _settle_handover(db, old_root_id)
        except BlockingIOError:
            continue    # under way: it settles itself


def _handover_to(db: DB, old_root_id: str, dest: Workspace, note: str | None, *, pause_old: bool,
                 provider: str | None, fresh: bool, before_release: Callable[[Agent], None] | None = None,
                 worker_routes=None, offer_id: str | None = None, ordinary: bool = False) -> Handover:
    from brindle import autopilot as pilot
    from brindle import identity_lock, provider_switch, session_switch
    from brindle.milestone_gate import landing_owner_lock
    from brindle.pro import session_log

    revision = db.mark(old_root_id, OWNERSHIP_REVISION)
    claim = session_switch.check_transfer_source(db, old_root_id, staging=before_release is not None)
    owner = claim["source_owner"] if claim and claim["state"] == "failed" else None
    old = db.get_agent(old_root_id)
    if old is None:
        raise agents.AgentError(f"no session {old_root_id}")
    provider = old.provider if provider is None else provider
    snapshot = None
    if provider != old.provider:
        full = note or ""
        prompt = provider_switch.handoff_preview(full)
        snapshot = (provider_switch.handoff_entry(prompt), full, provider_switch.original_request(db, old))
    else:
        prompt = handover_prompt(db, old, note)
    # A live supervisor already in ``dest`` takes the session over: a second
    # one there would split the work. Only with none (or a dead or paused
    # one) is a new supervisor started -- or when that live one is busy with
    # an unfinished goal of its own, which taking over would overwrite.
    # A retained owner's prompt must pass the guarded launch before work moves.
    new, why = (None if fresh or owner else _live_supervisor(db, dest, old_root_id, provider)), None
    own = db.get_autopilot(new.id) if new else None
    if _owns_unfinished_goal(own):
        why = (f"{new.id} is live in {dest.id} with an unfinished goal of its own "
               f"(\"{goal_line(db, new)}\"), so a new supervisor was started instead")
        new = None
    # Likewise an unapproved plan of its own when the session has one: the session's plans
    # move with it, and one supervisor never holds two (that plan is the one its work waits on).
    theirs = plans_clash(db, old_root_id, new.id) if new else []
    if theirs:
        why = (f"{new.id} is live in {dest.id} with an unapproved plan of its own ({', '.join(theirs)}), "
               "so a new supervisor was started instead, to take this session's plan with it")
        new = None
    private = session_log.private_here(db, old_root_id)
    if new and private and not session_log.private_here(db, new.id):
        why = (f"{new.id} is live in {dest.id} and may be shown in Team chat, so a new private supervisor was "
               "started instead")
        new = None
    took_over = new is not None
    if not took_over:
        # Always a supervisor, even from a session started as something else.
        launch_hook = {"start_paused": True} if worker_routes is not None else {"before_launch": before_release}
        if ordinary or owner or snapshot or offer_id or private or worker_routes is not None:
            def record_launch(agent: Agent) -> None:
                if private:     # before anything can offer it
                    session_log.start_private(db.conn, agent.id)
                if ordinary:
                    db.conn.execute("INSERT INTO agent_marks VALUES (?, ?, ?)", (agent.id, STOP_OWED, old_root_id))
                if offer_id:
                    provider_switch.record_launch(db.conn, offer_id, agent)
                if worker_routes is not None and before_release is not None:
                    before_release(agent)
                elif owner:
                    identity_lock.ensure_owner(owner)
                    db.conn.execute("INSERT INTO agent_marks VALUES (?, ?, ?)",
                                    (agent.id, session_switch.HANDOVER_OWNER, owner))
                if snapshot:
                    db.conn.execute("INSERT INTO agent_marks VALUES (?, ?, ?)",
                                    (agent.id, provider_switch.HANDOFF_STARTUP, snapshot[0]))
                    # Quota switches can start their successor before the transfer commits.
                    if worker_routes is None:
                        provider_switch.copy_handoffs(db.conn, old_root_id, agent.id)
                        provider_switch.save_handoff(db.conn, agent.id, *snapshot)

            launch_hook["on_insert"] = record_launch
        new = agents.spawn(db, dest, agents.SUPERVISOR, prompt=prompt, provider_name=provider,
                           watch_pane=True, background_setup=True, autopilot=True,
                           claim_goals=False, **launch_hook)
    else:
        if before_release is not None:
            before_release(new)
        if db.get_autopilot(new.id) is None:
            db.add_autopilot(new.id)
    if took_over and own and own.goals_file:
        pilot._adopt_legacy(db, new.id)
    def follow_privacy() -> None:
        """A supervisor started here is as private as the session is now: it holds the handoff, moved or not."""
        if not took_over and session_log.private_here(db, old_root_id) and not session_log.private_here(db, new.id):
            session_log.set_private(db, new.id, True)

    pages: list[tuple[Path, Path]] = []
    try:
        follow_privacy()
        with landing_owner_lock(old_root_id):
            moved = _hand_over_rows(db, old_root_id, new, dest, pages, revision, worker_routes, snapshot, offer_id,
                                    ordinary and pause_old)
    except BaseException:
        for src, dst in reversed(pages):   # the rows rolled back: their pages go back too
            dst.rename(src)
        follow_privacy()
        raise

    def after(step: Callable, *args, **kwargs) -> None:
        try:
            step(*args, **kwargs)
        except Exception:
            if offer_id is None and not ordinary:
                raise
            log.exception("brindle: session %s moved to %s, but %s failed", old_root_id, new.id, step.__name__)

    after(_finish_goal_transfer, db, old_root_id, new.id)
    if not moved and plans_clash(db, old_root_id, new.id):
        # A supervisor up there proposed a plan of its own since it was checked: neither is dropped.
        stayed = (f"{new.id} now has an unapproved plan of its own, so this session's plans stay with {old_root_id}: "
                  "approve, cancel or carry it on from there")
        log.warning("brindle: handover %s -> %s: %s", old_root_id, new.id, stayed)
        why = f"{why}; {stayed}" if why else stayed
    after(_repoint_orphaned_tasks, db, new.id)
    # The goal is the new supervisor's now: the old session stops announcing
    # it to the repo's other sessions (who_is_working), paused or not.
    after(knowledge.note, db, old_root_id, knowledge.END)
    for plan_id, repo_root in moved:
        after(bus.publish, db, "visual.removed", repo_root=repo_root, root_id=old_root_id, visual=plan_id)
        after(bus.publish_agent, db, "visual.plan_changed", new.id, visual=plan_id)
    if moved:
        after(bus.publish_agent, db, "autopilot.goal", new.id)   # an offer the move settled leaves the Inbox
    if took_over:
        # Told once everything is its own, so get_progress shows the goal.
        try:
            agents.send_message(db, new.id, prompt)
        except Exception:   # any failed delivery (tmux too): the move is saved, so finish it
            db.enqueue(new.id, prompt, None)   # kept for delivery when it can take it
    after(bus.publish_agent, db, "session.handover", new.id, from_root=old_root_id)
    if pause_old and not ordinary:
        agents.pause(db, old_root_id, stop_local_models=False)
    return Handover(new, why)


def _finish_goal_transfer(db: DB, old_id: str, new_id: str, *, replay: bool = False) -> None:
    from brindle import autopilot as pilot

    old = db.get_autopilot(old_id)
    if not old or not old.goal:
        return
    carried = db.get_autopilot(new_id)
    if carried and carried.goal == old.goal:
        if replay:
            path = pilot.session_goals_path(db, new_id)
            if path and not path.exists():
                pilot.write_goals_file(db, new_id)
        else:
            pilot.publish_goal(db, new_id, carried.goal, [m.title for m in db.milestones(new_id)])
        pilot.sync_goals_file(db, new_id)
    if old.state == "blocked" and old.note == f"{HANDED_AWAY}{new_id}":
        pilot.remove_goals_file(db, old_id)


def _hand_over_goal(db: DB, old_id: str, new_id: str) -> None:
    """Copy the goal and its results in the transaction that moves its workers."""
    from brindle.milestone_carry import AFTER_PUSH_KINDS, after_push_marks, carry_after_push

    ap = db.get_autopilot(old_id)
    if ap is None:
        return
    if ap.goal:
        done = ap.state == "done"
        db.update_autopilot(new_id, goal=ap.goal, detail=ap.detail, summary=ap.summary,
                            state="done" if done else "running", note=None, goal_sha=ap.goal_sha,
                            auditor_id=None, audit_history=ap.audit_history,
                            audit_sha=ap.audit_sha if done else None, audit_ok=ap.audit_ok if done else None)
        db.carry_goal_reached(new_id, db.mark(old_id, GOAL_REACHED_MARK), done)
        milestones = db.milestones(old_id)
        carried = [(m, after_push_marks(db, m)) for m in milestones]
        for m in db.milestones(new_id):   # the rows set_milestones replaces lose their marks
            db.conn.execute(f"DELETE FROM agent_marks WHERE agent_id=? AND kind IN ({','.join('?' * len(AFTER_PUSH_KINDS))})",
                            (new_id, *(f"{kind}:{m.id}" for kind in AFTER_PUSH_KINDS)))
        db.set_milestones(new_id, [(m.title, m.check_cmd, m.detail, m.profile, m.repo, m.phase_name)
                                   for m in milestones])
        # After-push marks and their complete result are bound to the new rows here.
        carry_after_push(db, carried, new_id)
        for (prev, marks), m in zip(carried, db.milestones(new_id)):
            if prev.kind != m.kind:
                if prev.kind is None:
                    db.conn.execute("DELETE FROM milestone_kinds WHERE milestone_id=?", (m.id,))
                else:
                    db.conn.execute("INSERT OR REPLACE INTO milestone_kinds (milestone_id, kind) VALUES (?, ?)",
                                    (m.id, prev.kind))
            if prev.status != "pending" and not marks:
                db.record_check(m.id, prev.status == "passed", prev.output or "", prev.checked_sha,
                                passed_sha=prev.passed_sha, state=prev.state, state_why=prev.state_why,
                                ever_passed=prev.ever_passed)
            if done:
                db.conn.execute("UPDATE milestones SET checked_at=? WHERE id=?", (prev.checked_at, m.id))
        db.bump_progress(new_id)
    if ap.state != "done":
        db.update_autopilot(old_id, state="blocked", note=f"{HANDED_AWAY}{new_id}", question=None)


def _hand_over_rows(db: DB, old_root_id: str, new: Agent, dest: Workspace,
                    pages: list[tuple[Path, Path]], revision: str | None = None, worker_routes=None,
                    snapshot: tuple[str, str, str] | None = None,
                    offer_id: str | None = None, stop_old: bool = False) -> list[tuple[str, str]]:
    """:func:`handover_to`'s one transaction: the workers, their open items
    and messages, the tasks, the attached repos, an outside wait and the live
    plans (whose pages it moves, noting each in ``pages``). Returns the moved
    plans' (id, repo_root)."""
    from brindle import autopilot as pilot
    from brindle import chat, provider_switch, session_switch, visual_offers
    from brindle.pro import session_log
    from brindle.tasks import session_queue_lock

    with session_queue_lock(db, old_root_id, transfer=True), db.tx() as c:
        if db.mark(old_root_id, OWNERSHIP_REVISION) != revision:
            raise agents.AgentError("the source took on new work during handover")
        session_switch.check_transfer_target(db, old_root_id, new)
        if session_log.private_here(db, old_root_id) and not session_log.private_here(db, new.id):
            raise agents.AgentError("the session was made private during handover")
        if _owns_unfinished_goal(db.get_autopilot(new.id)):
            raise agents.AgentError(f"{new.id} acquired an unfinished goal during handover")
        if worker_routes is not None:
            session_switch.move_paused_workers(db, old_root_id, new.provider, worker_routes)
        _hand_over_goal(db, old_root_id, new.id)
        reclaim_work(c, new.id)
        c.execute("INSERT INTO person_model_grants SELECT ?,profile,words,said_at "
                  "FROM person_model_grants WHERE root_id=? "
                  "ON CONFLICT(root_id, profile) DO UPDATE SET words=excluded.words, said_at=excluded.said_at "
                  "WHERE excluded.said_at>said_at", (new.id, old_root_id))
        c.execute("DELETE FROM person_model_grants WHERE root_id=?", (old_root_id,))
        c.execute("INSERT OR REPLACE INTO agent_milestone_profiles SELECT ?,title,profile "
                  "FROM agent_milestone_profiles WHERE root_id=?", (new.id, old_root_id))
        # Completed goals and sessions without autopilot have no blocked-goal note.
        c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                  (old_root_id, TRANSFERRED_TO, new.id))
        provider_switch.copy_handoffs(c, old_root_id, new.id)
        c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind GLOB ?",
                  (old_root_id, provider_switch.HANDOFF_ARCHIVE + "*"))
        if snapshot:
            provider_switch.save_handoff(c, new.id, *snapshot)
        session_switch.transfer_pin(db, old_root_id, new)
        # Preserve only messages this supervisor sent while it still owned
        # these descendants. A sender-wide alias would also trust unrelated
        # messages it sends after handover, or messages to workers it never
        # supervised. Keep the original attribution and chronological order.
        c.execute(
            "WITH RECURSIVE descendants(id) AS ("
            "SELECT id FROM agents WHERE parent_id=? UNION "
            "SELECT a.id FROM agents a JOIN descendants d ON a.parent_id=d.id) "
            "UPDATE inbox SET supervisor_context=1 WHERE sender_id=? "
            "AND agent_id IN (SELECT id FROM descendants)",
            (old_root_id, old_root_id),
        )
        c.execute("UPDATE agents SET parent_id=? WHERE parent_id=?", (new.id, old_root_id))
        c.execute("UPDATE session_switches SET state='handed_over' "
                  "WHERE root_id=? AND new_root_id=? AND state='switching'", (old_root_id, new.id))
        # Its workers' worktrees belong to the session now led by ``new``.
        c.execute("UPDATE workspaces SET session_root=? WHERE session_root=?", (new.id, old_root_id))
        # What its workers wait on is the new supervisor's to settle: left
        # here it would refuse the old session's stops, and it can't close it.
        c.execute("UPDATE open_items SET supervisor_id=? WHERE supervisor_id=?", (new.id, old_root_id))
        # A queued task for the session's own repo is cut from the new
        # supervisor's checkout; one for an attached repo keeps its own.
        # An interrupted launch moves too: only its caller may cancel it.
        # A claim that hasn't launched loses its admission under the old
        # provider. Preserve interrupted or registered starts for recovery.
        c.execute("UPDATE tasks SET state='pending', started_at=NULL, forced=NULL "
                  "WHERE caller_id=? AND state='starting' AND agent_id IS NULL "
                  "AND id NOT IN (SELECT task_id FROM task_interruptions) "
                  "AND id NOT IN (SELECT task_id FROM task_launches) "
                  "AND id NOT IN (SELECT task_id FROM task_launch_ends)", (old_root_id,))
        moves = "state IN ('pending', 'starting', 'started')"
        c.execute("UPDATE tasks SET caller_id=?, caller_ws_id=? WHERE caller_id=? "
                  f"AND {moves} AND {paths.sql_same('repo_root')}",
                  (new.id, dest.id, old_root_id, paths.sql_arg(dest.repo_root)))
        c.execute(f"UPDATE tasks SET caller_id=? WHERE caller_id=? AND {moves}", (new.id, old_root_id))
        # The attached repos (brindle.repos) move across with the session.
        c.execute("INSERT OR IGNORE INTO session_repos (root_id, alias, repo_root, added_at) "
                  "SELECT ?, alias, repo_root, added_at FROM session_repos WHERE root_id=?",
                  (new.id, old_root_id))
        c.execute("INSERT OR IGNORE INTO session_repo_branches (root_id, alias, branch) "
                  "SELECT ?, alias, branch FROM session_repo_branches WHERE root_id=?",
                  (new.id, old_root_id))
        c.execute("DELETE FROM session_repos WHERE root_id=?", (old_root_id,))
        # So does an outside job it waits on (wait_on), or the notice of one
        # that just ended: the old session no longer drives, so nobody would
        # be told. In this transaction, so the wait is finished once, by one side.
        if c.execute("UPDATE autopilot SET external_wait=(SELECT external_wait FROM autopilot "
                     "WHERE root_id=?) WHERE root_id=? AND external_wait IS NULL",
                     (old_root_id, new.id)).rowcount:
            c.execute("UPDATE autopilot SET external_wait=NULL WHERE root_id=?", (old_root_id,))
            c.execute("UPDATE OR IGNORE agent_waits SET agent_id=? WHERE agent_id=? AND kind='declared'",
                      (new.id, old_root_id))
            c.execute("DELETE FROM agent_waits WHERE agent_id=? AND kind='declared'", (old_root_id,))
        if worker_routes is not None or offer_id:
            unread = c.execute("UPDATE inbox SET agent_id=? WHERE agent_id=? AND delivered_at IS NULL "
                               "AND NOT EXISTS (SELECT 1 FROM inbox_startup WHERE message_id=inbox.id) "
                               "RETURNING body, sender_id", (new.id, old_root_id)).fetchall()
            for row in unread:
                db.move_full_text_tx(c, row, old_root_id, new.id)
            chat.move_queue(db, c, old_root_id, new.id)
            visual_offers.move_consent(c, old_root_id, new.id)
            # The old supervisor stops: a design question it was sent and
            # hasn't answered is the new one's, which doc_questions' sweep
            # reminds. Unread mail moved above; a delivered question or
            # reminder moves with it, so its turn guard still finds it settled.
            c.execute("UPDATE inbox SET agent_id=? WHERE agent_id=? AND id IN (SELECT message_id FROM doc_questions"
                      " WHERE agent_id=? AND state IN ('sent','reminded'))", (new.id, old_root_id, old_root_id))
            c.execute("UPDATE doc_questions SET agent_id=? WHERE agent_id=? AND state IN ('sent','reminded')",
                      (new.id, old_root_id))
        else:
            c.execute("UPDATE inbox SET agent_id=? WHERE agent_id=? AND delivered_at IS NULL "
                      "AND instr(body, ?) > 0", (new.id, old_root_id, pilot.WAIT_ENDED_HEAD))
        if offer_id:
            provider_switch.record_transfer(db, offer_id, old_root_id, new)
        c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (new.id, STOP_OWED))
        if stop_old:
            c.execute("INSERT OR REPLACE INTO agent_marks VALUES (?, ?, ?)", (old_root_id, STOP_OWED, old_root_id))
        # The session's plan: the new supervisor revises and withdraws it, and
        # the tasks moved above wait on it there. Its pages move last, so a
        # failure before the commit has nothing on disk to put back.
        moved = _move_plans(c, old_root_id, new.id)
        _move_pages(old_root_id, new.id, moved, pages)
    return moved


def _live_supervisor(db: DB, ws: Workspace, other_than: str, provider: str) -> Agent | None:
    """The newest live session chat (an interactive root) running in ``ws``,
    on ``provider``, other than ``other_than``: its pane is up and still its own.
    Not one another session's provider switch launched and hasn't given its
    work yet: that switch stops it if it fails. Nor one from an accepted work
    request, which keeps to that request."""
    from brindle import session_switch

    panes = tmux.list_panes()
    owners = agents.pane_owners(db, panes)
    for a in reversed(db.list_agents(ws.id)):
        if (a.id != other_than and a.provider == provider and a.mode == "interactive" and a.parent_id is None
                and a.status not in ("paused", "done") and not db.unused_launch(a.id)
                and not session_switch.stays(db, a.id)
                and agents.is_alive(a, panes) and agents.owns_pane(db, a, owners)):
            return a
    return None


def _repoint_orphaned_tasks(db: DB, root_id: str) -> None:
    """A queued task whose caller workspace is gone (an attached repo's
    checkout record was removed, say) would fail to start: point it at its
    repo's root checkout instead. A repo that is gone from disk is left
    alone; starting the task reports that then."""
    from brindle import repos

    for t in db.list_tasks(state="pending"):
        if t.caller_id != root_id or db.get_workspace(t.caller_ws_id) is not None:
            continue
        try:
            ws = repos.target_workspace(db, root_id, t.repo_root)
        except (git.GitError, workspaces.WorkspaceError):
            continue
        db.update_task(t.id, caller_ws_id=ws.id)


def _exclusive_worktrees(db: DB, members: list[Agent], *,
                         workspace_ids: set[str] | None = None) -> Iterator[Workspace]:
    """Managed worktrees that only these session members use."""
    from brindle import repos

    member_ids = {a.id for a in members}
    if workspace_ids is None:
        workspace_ids = {a.workspace_id for a in members}
    for ws_id in workspace_ids:
        ws = db.get_workspace(ws_id)
        if (ws and ws.kind == "worktree" and os.path.isdir(ws.path)
                and disk._owned(ws.repo_root, ws.path)
                and all(a.id in member_ids for a in db.list_agents(ws.id))
                and not any(db.list_agents(other.id) for other in
                            db.workspaces_sharing(ws.repo_root, path=ws.path, exclude_id=ws.id))
                and not repos.is_session_branch(db, ws.repo_root, ws.branch)):
            yield ws


def _pending_worktree(db: DB, members: list[Agent]) -> bool:
    """Keep the rows until the guarded hourly sweep removes the worktree."""
    return next(_exclusive_worktrees(db, members), None) is not None


def _forget(db: DB, s: Session) -> bool | None:
    """Drop a session's records. The hourly sweep handles closed worktrees first."""
    closed = _closed_chat(s.root)
    try:   # its goal, with its goal file's text, before anything of it goes
        db.archive_goals(root_id=s.root.id)
    except GoalArchiveError:
        return False  # kept for a later try
    with db.tx() as c:
        if successor := db.mark(s.root.id, TRANSFERRED_TO):
            # Workspace removal can delete this root and its transfer mark.
            _redirect_transfers(c, s.root.id, successor)
    worktrees = {}
    panes = tmux.list_panes()
    owners = agents.pane_owners(db, panes)
    # A member's pane may have opened while the goal was being archived.
    if closed and any(
        _owned_pane_running(db, a, panes, owners) for a in agents.tree(db, s.root.id)
    ):
        return False
    for a in s.members:
        # Only a window that is still really this agent's: pausing already
        # closed its windows, and its recorded pane id may since have been
        # given to a newer session's pane (see agents.owns_pane) -- which,
        # on a freshly started tmux server, is usually the very chat being
        # launched right now.
        # And only on this tmux server: another server's pane id would name
        # some other pane here (see agents.same_server).
        if (not closed and a.tmux_window and agents.same_server(a, panes) and agents.is_alive(a, panes)
                and agents.owns_pane(db, a, owners)):
            from brindle.sidebar_follow import rescue_sidebar_from_window

            rescue_sidebar_from_window(db, a)
            tmux.kill_window(a.tmux_window)
        ws = db.get_workspace(a.workspace_id)
        if ws and ws.kind == "worktree":
            worktrees[ws.id] = ws
    members = {a.id: a for a in s.members}

    def member_changed() -> bool:
        if any(a.id not in members for a in agents.tree(db, s.root.id)):
            return True
        for aid, current in db.get_agents(members).items():
            a = members[aid]
            if (
                current.mode != a.mode or current.status != a.status or current.status_since != a.status_since
                or current.dismissed_at != a.dismissed_at or current.workspace_id != a.workspace_id
                or current.parent_id != a.parent_id
            ):
                return True
        return False

    def removal_guard(ws_id: str) -> str | None:
        if any(a.id not in members for a in db.list_agents(ws_id)):
            return "another session is using it"
        if member_changed():
            return "a session member changed"
        return None

    for ws in worktrees.values():
        workspaces.settle_landed(db, ws)   # its workers go below, even if it stays
        if closed or removal_guard(ws.id):
            continue
        if os.path.isdir(ws.path) and git.dirty_files(ws.path):
            continue  # uncommitted work: keep it, quietly
        try:
            workspaces.remove(db, ws, force=False, delete_branch=False, stop=(),
                              guard=lambda: removal_guard(ws.id))
        except (workspaces.WorkspaceError, git.GitError):
            pass
    if member_changed() or (closed and _pending_worktree(db, s.members)):
        return False
    if not history.archive(db, None, [a for a in s.members if db.get_agent(a.id)],
                           "session dropped"):
        return False  # kept for a later try
    if closed:
        current = agents.tree(db, s.root.id)
        holds = _recovery_holds()
        if holds is None:
            return None
        if (not holds.isdisjoint(a.id for a in current)
                or _pending_worktree(db, current) or _session_running(db, current) or member_changed()):
            return False
    if not closed or s.workspace.kind == "worktree":
        from brindle import autopilot as pilot

        pilot.remove_goals_file(db, s.root.id)   # archived above
    knowledge.note(db, s.root.id, knowledge.END)
    for a in s.members:
        agents._note_reviewer_end(db, a)
        db.delete_agent(a.id)
        agents.forget_files(a)
    return True


def _recovery_holds() -> set[str] | None:
    from brindle import signin_pause
    from brindle.daemon import lifecycle

    entries = lifecycle._read_resume(strict=True)
    signin = signin_pause.paused_for_signin(strict=True)
    if entries is None or signin is None:
        return None
    return {entry["id"] for entry in entries} | signin.keys()


def _days_as_seconds(value: str) -> float:
    try:
        days = float(value)
    except ValueError:
        return math.inf
    return days * 86400 if math.isfinite(days) and days >= 0 else math.inf


def retention_seconds() -> float:
    value = os.environ.get("BRINDLE_SESSION_DAYS")
    return _days_as_seconds(config.paused_session_retention() if value is None else value)


def drop_expired(db: DB, root: Agent, ws: Workspace, now: float) -> bool | None:
    """Forget a closed or expired session under its resume lock. None stops the pass."""
    age = now - (root.status_since or root.created_at)
    closed = _closed_chat(root)
    if not closed and (not subject_to_retention(root) or age <= retention_seconds()):
        return False
    moved = db.mark(root.id, TRANSFERRED_TO)
    with ExitStack() as lock:
        try:
            lock.enter_context(agents.resume_lock(root.id, wait=False))
        except BlockingIOError:
            return False
        tree = agents.tree(db, root.id)
        if not tree:
            return False
        current = tree[0]
        if (current.mode != root.mode or current.parent_id != root.parent_id or current.status != root.status
                or current.status_since != root.status_since
                or current.dismissed_at != root.dismissed_at
                or current.workspace_id != ws.id or db.mark(root.id, TRANSFERRED_TO) != moved):
            return False
        holds = _recovery_holds()
        if holds is None:
            return None
        if (not holds.isdisjoint(a.id for a in tree)
                or (not closed and age <= retention_seconds())):
            return False
        if (closed or current.status == "failed") and _session_running(db, tree if closed else (current,)):
            return False
        # A worker can be left at work under a paused chat (service.sessions._relaunch).
        # "failed" also marks a live agent (an auth error on one turn), so its pane is asked too.
        working = [a for a in tree[1:] if a.status not in ("paused", "done")]
        if not closed and working and _session_running(db, working):
            return False
        session = Session(current, ws, tree, [])
        removed = _forget(db, session)
    if removed:
        debuglog.record("sessions", "info", "Dropped session",
                        {"root": root.id, "reason": "closed" if closed else "age", "paused_seconds": age})
    return removed


def _drop_expired_in_repo(db: DB, repo_root: str, now: float) -> int:
    if _recovery_holds() is None:
        return 0
    dropped = 0
    candidates = [(a, ws) for ws in db.find_workspaces(repo_root) for a in db.list_agents(ws.id)
                  if _closed_chat(a) or subject_to_retention(a)]
    for a, ws in sorted(candidates, key=lambda item: item[0].status_since or item[0].created_at, reverse=True):
        removed = drop_expired(db, a, ws, now)
        if removed is None:
            break
        dropped += removed
    if dropped:
        db.prune_usage_marks()
    return dropped


def enforce(db: DB, repo_root: str, now: float | None = None) -> int:
    """Drop expired paused and moved sessions, preserving recovery holds."""
    dropped = _drop_expired_in_repo(db, repo_root, time.time() if now is None else now)
    try:
        # Sweeping and trimming happen in the detached fill process, so a
        # large trim's rmtree never blocks whoever's calling enforce (e.g.
        # `brindle start`).
        pool.fill_in_background(repo_root)
    except (git.GitError, ValueError, OSError):
        pass
    return dropped


def prune_scratch(db: DB, now: float | None = None) -> int:
    """Remove old scratch folders once their work is transferred and nobody can resume there."""
    from brindle import pipeline

    now = time.time() if now is None else now
    # The folder has its own age. Any paused chats inside follow session retention.
    folder_age_limit = _days_as_seconds(os.environ.get("BRINDLE_SESSION_DAYS", "7"))
    removed = 0
    for ws in scratch.sessions(db):
        if now - ws.created_at <= folder_age_limit:
            continue
        if any(agents.is_alive(a) for a in db.list_agents(ws.id)):
            continue
        has_work = scratch.commit_count(ws) > 0 or bool(git.dirty_files(ws.path))
        if has_work and not scratch.transferred_to(ws.path):
            continue  # untransferred work stays
        if disk.live_in(db, ws.path, own=ws, stops_work=True):
            continue  # a shell, a pane or a dev server is in it: deleting would strand it
        _drop_expired_in_repo(db, ws.repo_root, now)
        if paused(db, ws.repo_root, include_moved=True) or any(_closed_chat(a) for a in db.list_agents(ws.id)):
            continue  # deleting the workspace would also delete retained agent records
        # Done sessions aren't paused ones: their records go with the workspace.
        if not history.archive(db, ws, db.list_agents(ws.id), "scratch session dropped"):
            continue
        if (paused(db, ws.repo_root, include_moved=True)
                or any(_closed_chat(a) for a in db.list_agents(ws.id))
                or any(agents.is_alive(a) for a in db.list_agents(ws.id))
                or disk.live_in(db, ws.path, own=ws, stops_work=True)):
            continue  # read afresh, right before its session goes: something came in meanwhile
        tmux.kill_session(ws.tmux_session)
        doomed = ws.path
        if paths.windows():
            doomed = _moved_aside(ws.path)
            if doomed is None:
                continue  # something holds it: kept whole, with its record
        pipeline.on_workspace_cleanup(db, ws)
        db.delete_workspace(ws.id)
        if paths.windows():
            _delete_moved(doomed)
        else:
            shutil.rmtree(doomed, ignore_errors=True)
        removed += 1
    return removed


def _moved_aside(path: str) -> str | None:
    """``path`` renamed beside itself, ready to delete; None when that is
    refused. On Windows a folder is deleted file by file, and one a process
    is in, or holds a file of open, would be left half deleted; the rename is
    refused for it instead, so it is kept whole."""
    doomed = os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.brindle-removing-{uuid.uuid4().hex[:8]}")
    try:
        os.rename(path, doomed)
    except OSError as e:
        log.info("brindle: kept %s: something holds it (%s)", path, e)
        return None
    return doomed


def _delete_moved(doomed: str) -> None:
    from brindle import trash

    try:
        trash.rmtree(doomed)   # read-only files (git's objects) included
    except OSError as e:
        log.warning("brindle: %s was moved aside for deletion, which stopped part way: %s", doomed, e)


def disk_usage(path: str | Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total
