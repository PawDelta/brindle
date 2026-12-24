/* A native agent's session as brindle draws it (agent.surface "native"): the
   live conversation (useNativeConversation), its permission card answered in
   place (permission.permissionPort), the request brindle is resending with
   Retry now (POST /agents/{id}/resend), and Continue when the runner exits.
   Stop is the message box's (ChatBox onStop). The terminal pane is still
   there behind "Show raw" in the ⋯ menu. */

import { useContext, useEffect, useState } from "react";
import { DaemonContext } from "../../../api/context";
import type { AgentDTO, InboxItemDTO } from "../../../api/schema";
import type { Recovery } from "../useContinue";
import { Conversation } from "./Conversation";
import { permissionPort } from "./permission";
import { isOpen, pendingPermission, resendingOf } from "./turns";
import { useNativeConversation } from "./useNativeConversation";

export interface NativeSurfaceProps {
  agent: AgentDTO;
  /* What the header calls it: "developer". */
  name: string;
  recovery: Pick<Recovery, "resume" | "busy">;
  /* The Inbox, for a request held by the Inbox card rather than the app (permission.ts). */
  inbox?: InboxItemDTO[];
  /* "ledger · fix/rollup-rounding": where its commands run. */
  where?: string;
}

/* The time now in Unix seconds, ticking each second while `running` (a call's time, a resend's countdown). */
function useNow(running: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!running) return;
    setNow(Date.now() / 1000);
    const tick = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(tick);
  }, [running]);
  return now;
}

/* Retry now's progress, kept for the agent and the wait (the backoff event's id) it was for. */
interface Release {
  agent: string;
  id: string;
  state: "sending" | "sent" | "unconfirmed" | "failed";
}

export function NativeSurface({ agent, name, recovery, inbox = [], where }: NativeSurfaceProps) {
  const client = useContext(DaemonContext);
  const { conversation, error } = useNativeConversation(client, agent.id);
  const last = conversation.turns[conversation.turns.length - 1];
  const now = useNow(!!last && isOpen(last));
  const asked = pendingPermission(conversation);
  const permission = client && asked ? permissionPort(client, agent.id, asked, inbox) : null;
  const canContinue = agent.status === "paused" || agent.status === "failed" || agent.status === "exited";
  const waiting = resendingOf(conversation, agent.route ?? name, now);
  const resendId = waiting?.id ?? null;
  const [release, setRelease] = useState<Release | null>(null);
  // Only for this wait: the next backoff has its own id, so an old answer never speaks for it.
  const released = release && release.agent === agent.id && release.id === resendId ? release.state : null;
  const resending = waiting && { ...waiting, release: released };
  const resendNow = (id: string) => {
    if (!client || released === "sending" || released === "sent" || released === "unconfirmed") return;    // one at a time
    const target = agent.id;
    setRelease({ agent: target, id, state: "sending" });
    const settle = (state: Release["state"]) =>
      setRelease((cur) => (cur && cur.agent === target && cur.id === id ? { ...cur, state } : cur));
    // delivered: the wait is released and the request is going now. Not delivered: brindle holds no
    // such wait (it lost it, or the wait ended first), so the runner keeps its own deadline.
    client.resendNative(target, id).then(({ delivered }) => settle(delivered ? "sent" : "unconfirmed"), () => settle("failed"));
  };
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden" data-testid="provider-surface" data-card="native">
      {error ? (
        <p className="m-auto max-w-[480px] text-center text-[13px] text-ink-2" role="status" data-state={error}>
          This conversation can't be followed here. Show raw, in the ⋯ menu, opens its terminal.
        </p>
      ) : (
        <Conversation
          conversation={conversation}
          agent={name}
          role={agent.parent_id ? "worker" : "lead"}
          where={where}
          now={now}
          permission={permission}
          resending={resending}
          onResendNow={client && resendId ? () => resendNow(resendId) : undefined}
          onContinue={canContinue ? () => void recovery.resume() : undefined}
          continuing={recovery.busy}
        />
      )}
    </div>
  );
}
