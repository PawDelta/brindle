"""Keep a company-identity session away from other identities.

``signin_pause`` records the identity each Claude agent launched under (Claude
org, AWS account and role, GCP project, Azure subscription; ids only, never
tokens). While the identity signed in *now* differs from an agent's recorded
one, the agent is locked: brindle won't resume, rewind, message or start
anything in its worktree or conversation, and the views show it as
``locked: <who>`` without its conversation content.

An agent with no recorded identity (started before this, or without a company
setup) is never locked, and neither is one whose provider's identity can't be
told right now (signed out, CLI missing, timeout): only a determined,
different identity locks. Nothing here reads a credential; the current
identity comes from ``signin_pause.check``.
"""

from __future__ import annotations

CONTINUE_HINT = "sign in as it to continue (`brindle login`)"


def message(who: str) -> str:
    return f"This session belongs to {who}; {CONTINUE_HINT}"


def locked_by(agent_id: str, fresh: bool = False) -> str | None:
    """Who the agent's session belongs to when the identity signed in now is a
    different one, else None. Never raises. ``fresh`` asks the provider again
    instead of a recent cached answer: for a check right before a write into
    the pane, which a sign-in switch moments ago must still stop. It also
    fails closed: a session with a recorded owner stays locked unless the
    identity signed in now is verified to be that owner (signed out midway
    through a switch, an unreadable answer or an error all lock)."""
    try:
        from brindle import signin_pause

        if fresh:
            with signin_pause.reading(fresh=True):
                was = signin_pause.recorded_identity(agent_id)
        else:
            was = signin_pause.recorded_identity(agent_id)
    except Exception:  # an agent without a known owner is not locked
        return None
    if fresh or not was:
        return locked_owner(was, fresh=fresh)
    return signin_pause.shared(("locked", was), lambda: locked_owner(was, fresh=False))


def locked_owner(was: str | None, *, fresh: bool) -> str | None:
    """Check an owner retained with work that can outlive its source session."""
    try:
        if not was:
            return None
        from brindle import company_identity, signin_pause

        got = signin_pause.check("claude", cache=not fresh)
        if got is None or got[0].kind != "ok" or not got[0].ident:
            return was if fresh else None
        if company_identity.matches(was, got[0].ident):   # the same test resume uses
            return None
        return was
    except Exception:  # noqa: BLE001 - an unreadable answer never locks anyone, except before a write
        return was if fresh else None


def ensure_owner(owner: str) -> None:
    if locked_owner(owner, fresh=True):
        from brindle.agents import AgentError

        raise AgentError(message(owner))


def ensure(agent, fresh: bool = False) -> None:
    """Raise ``AgentError`` when ``agent``'s session belongs to another identity
    (``fresh`` as for locked_by)."""
    # Only a fresh check names the flag: stubs of locked_by(agent_id) keep working.
    who = locked_by(agent.id, fresh=True) if fresh else locked_by(agent.id)
    if who:
        from brindle.agents import AgentError

        raise AgentError(message(who))


def workspace_locked(db, ws, *, fresh: bool = False) -> str | None:
    """Who a worktree belongs to when an agent that ran in it is locked. Only
    an agent's own worktree counts, never the repo's main checkout."""
    if ws is None or ws.kind != "worktree":
        return None
    for a in db.list_agents(ws.id):
        who = locked_by(a.id, fresh=True) if fresh else locked_by(a.id)
        if who:
            return who
    return None


def ensure_workspace(db, ws) -> None:
    who = workspace_locked(db, ws)
    if who:
        from brindle.agents import AgentError

        raise AgentError(message(who))
