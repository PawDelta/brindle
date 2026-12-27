"""Recover a supervisor's queued plan updates without flushing other mail."""

from brindle import agents, identity_lock, inbox, mcp_stdio, wake
from brindle.db import DB, Agent


def recover_plan_delivery(db: DB, caller: Agent, plan_id: str | None = None) -> dict:
    """Use the tool response for Codex and chats that normally use a waiter."""
    messages: list[str] = []
    delivered = 0
    with agents.delivery_lock(caller.id):
        agent = db.get_agent(caller.id)
        if agent is None or agents._delivery_held(db, agent):
            return {"delivered": 0, "messages": []}
        rows = db.conn.execute(
            "SELECT i.id, i.body, i.sender_id FROM plan_messages p JOIN inbox i ON i.id=p.message_id "
            "WHERE p.plan_id IS ? AND i.agent_id=? AND i.delivered_at IS NULL "
            "AND COALESCE(i.held, 0)=0 ORDER BY i.id", (plan_id, caller.id),
        ).fetchall()
        if agent.provider == "codex" or wake.enabled(agent) or wake.pokeable(agent) or not inbox.usable(agent):
            from brindle.mcp_server import _reply_to

            identity_lock.ensure(agent)
            claims = []

            def settle(written: bool) -> None:
                for mid, claimed in claims:
                    if written:
                        db.finish_delivery(mid)
                    else:
                        db.release_delivery(mid, claimed)

            # Reserve exactly these rows until the transport has actually
            # written the reply. A cancelled pull must leave them available.
            try:
                for row in rows:
                    claimed = db.claim_delivery(row["id"], recipient=agent.id)
                    if claimed is not None:
                        claims.append((row["id"], claimed))
                        messages.append(agents.text_delivery(row["body"], row["sender_id"]))
                rid = _reply_to.get()
                if rid is None or not mcp_stdio.after_reply(rid, settle):
                    settle(True)
            except BaseException:
                settle(False)
                raise
            delivered = len(messages)
        else:
            for row in rows:
                if not agents._deliver_to_inbox(db, agent, row["id"], row["body"], row["sender_id"]):
                    break
                delivered += 1
    return {"delivered": delivered, "messages": messages}
