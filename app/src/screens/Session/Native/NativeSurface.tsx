/* A native agent's session as brindle draws it (agent.surface "native"): the
   live conversation (useNativeConversation), its permission card answered in
   place (permission.permissionPort), the request brindle is resending with
   Retry now (POST /agents/{id}/resend), and Try again on a turn the endpoint
   stopped, which is the session's Continue: the runner has ended by then.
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
  recovery: Pick<Recovery, "resume">;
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

export function NativeSurface({ agent, name, recovery, inbox = [], where }: NativeSurfaceProps) {
  const client = useContext(DaemonContext);
  const { conversation, error } = useNativeConversation(client, agent.id);
  const last = conversation.turns[conversation.turns.length - 1];
  const now = useNow(!!last && isOpen(last));
  const asked = pendingPermission(conversation);
  const permission = client && asked ? permissionPort(client, agent.id, asked, inbox) : null;
  const resending = resendingOf(conversation, agent.route ?? name, now);
  const resendId = resending?.id ?? null;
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
          where={where}
          now={now}
          permission={permission}
          resending={resending}
          onResendNow={client && resendId ? () => void client.resendNative(agent.id, resendId).catch(() => {}) : undefined}
          onTryAgain={() => void recovery.resume()}
        />
      )}
    </div>
  );
}
