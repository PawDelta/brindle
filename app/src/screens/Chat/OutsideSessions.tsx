/* The sidebar's restricted sessions: those on this machine working on an outside agent's accepted
   request, each tagged and stoppable from its row (Team chat card a3). Mounted all along, it also
   watches the requests about plans, either way. */

import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { alert } from "../../components/ui";
import type { ChatRequestDTO } from "../../store/chat";
import { verifiedChatAccount } from "../../store/chatAccount";
import { libraryChanged } from "../../store/libraryReader";
import { useStore } from "../../store/useStore";
import { StopRequest } from "./StopRequest";
import { useOpenRequests } from "./useOpenRequests";
import { senderName } from "./WorkRequest";

interface Outside { requests: Map<string, ChatRequestDTO>; stop(request: string): Promise<void> }

const OutsideContext = createContext<Outside>({ requests: new Map(), stop: async () => undefined });

const BOTH = ["assignee", "sender"] as const;

export function OutsideSessions({ client, children }: { client: DaemonClient | null; children: ReactNode }): ReactElement {
  const store = useStore();
  const { requests: open, reload } = useOpenRequests(client, BOTH);
  const requests = useMemo(() => new Map(open.flatMap((r) => (r.session && r.actions?.includes("stop") ? [[r.session, r] as const] : []))), [open]);

  // A request about a plan that has left the list (accepted, say) may have moved the plan: the board reads its owner again.
  const plans = useRef<string[]>([]);
  useEffect(() => {
    const now = open.filter((r) => r.about?.plan).map((r) => r.request);
    if (plans.current.some((id) => !now.includes(id))) libraryChanged();
    plans.current = now;
  }, [open]);

  const stop = async (request: string) => {
    const account = verifiedChatAccount(store.getState().chat);
    if (!client || !account) return;
    await client.chatAct(request, { action: "stop", expect: "working" }, account);
    reload();
  };

  return <OutsideContext.Provider value={{ requests, stop }}>{children}</OutsideContext.Provider>;
}

/* Under session `root`'s row; nothing for any other session. */
export function OutsideRow({ root }: { root: string }): ReactElement | null {
  const { requests, stop } = useContext(OutsideContext);
  const request = requests.get(root);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!request?.request) return null;
  return (
    <div className="flex basis-full flex-wrap items-center gap-2 pl-s3" data-testid="session-restricted">
      <span className="shrink-0 rounded-sm border border-line px-1 text-[10.5px] text-ink-3">restricted</span>
      <StopRequest label="Stop" sender={senderName(request.from)} busy={busy}
        onStop={() => {
          setBusy(true);
          setError(null);
          stop(request.request).catch((e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
        }} />
      {error && <p className={alert} role="alert">{error}</p>}
    </div>
  );
}
