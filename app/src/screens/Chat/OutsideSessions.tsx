/* The sidebar's restricted sessions: those on this machine working on an outside agent's accepted
   request, each tagged and stoppable from its row (Team chat card a3). */

import { createContext, useContext, useEffect, useState, type ReactElement, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { CHAT_CHANGED } from "../../api/events";
import { alert } from "../../components/ui";
import type { ChatRequestDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { StopRequest } from "./StopRequest";
import { senderName } from "./WorkRequest";

interface Outside { requests: Map<string, ChatRequestDTO>; stop(request: string): Promise<void> }

const OutsideContext = createContext<Outside>({ requests: new Map(), stop: async () => undefined });

const NONE = new Map<string, ChatRequestDTO>();

export function OutsideSessions({ client, children }: { client: DaemonClient | null; children: ReactNode }): ReactElement {
  const store = useStore();
  const access = useAppState((s) => { const a = verifiedChatAccount(s.chat); return a && JSON.stringify(a); });
  const [read, setRead] = useState<{ access: string; requests: Map<string, ChatRequestDTO> } | null>(null);
  const [turn, setTurn] = useState(0);

  useEffect(() => {
    const account = verifiedChatAccount(store.getState().chat);
    if (!client || !access || !account) return;
    let live = true;
    client.chatRequests({ role: "assignee", open: true }, account).then((got) => {
      if (!live || !chatAccountFresh(store.getState().chat, account)) return;
      setRead({ access, requests: new Map(got.requests.flatMap((r) => (r.session && r.actions?.includes("stop") ? [[r.session, r]] : []))) });
    }, () => undefined);      // the rows stay as they were last read
    return () => { live = false; };
  }, [client, access, store, turn]);

  useEffect(() => {
    if (!client || !access) return;
    return client.onBus((e) => {
      if (e.kind === "resnapshot" || (e.kind === CHAT_CHANGED && e.payload.what === "request")) setTurn((t) => t + 1);
    });
  }, [client, access]);

  const stop = async (request: string) => {
    const account = verifiedChatAccount(store.getState().chat);
    if (!client || !account) return;
    await client.chatAct(request, { action: "stop", expect: "working" }, account);
    setTurn((t) => t + 1);
  };

  return <OutsideContext.Provider value={{ requests: read && read.access === access ? read.requests : NONE, stop }}>{children}</OutsideContext.Provider>;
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
