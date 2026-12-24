/* The person's open work requests (sent to them, by them or both), read again when one changes: the
   sidebar's restricted sessions and the Library board's requests to take a plan. Empty while Team chat
   is off, and never another account's. */

import { useContext, useEffect, useState, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { CHAT_CHANGED } from "../../api/events";
import type { ChatRequestDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";

export type RequestRole = "assignee" | "sender";
export type RequestsClient = Partial<Pick<DaemonClient, "chatRequests" | "onBus">>;

/* A role's list can run to further pages, the sender's especially: read on, but not without end. */
const PAGES = 5;
const NONE: ChatRequestDTO[] = [];

export function useOpenRequests(client: RequestsClient | null | undefined, roles: readonly RequestRole[]): { requests: ChatRequestDTO[]; reload(): void } {
  const store = useContext(StoreContext);
  const access = useSyncExternalStore(store ? store.subscribe : () => () => undefined, () => {
    const account = store && verifiedChatAccount(store.getState().chat);
    return account ? JSON.stringify(account) : null;
  });
  const [read, setRead] = useState<{ access: string; requests: ChatRequestDTO[] } | null>(null);
  const [turn, setTurn] = useState(0);

  useEffect(() => {
    const account = store && verifiedChatAccount(store.getState().chat);
    if (!client?.chatRequests || !access || !account) return;
    let live = true;
    const fresh = () => live && chatAccountFresh(store.getState().chat, account);
    void (async () => {
      const all: ChatRequestDTO[] = [];
      for (const role of roles) {
        let cursor: string | undefined;
        for (let page = 0; page < PAGES && fresh(); page++) {
          const got = await client.chatRequests!({ role, open: true, ...(cursor ? { cursor } : {}) }, account);
          all.push(...got.requests);
          if (!got.more || !got.cursor) break;
          cursor = got.cursor;
        }
      }
      if (fresh()) setRead({ access, requests: all });
    })().catch(() => undefined);      // what was last read stays
    return () => { live = false; };
  }, [client, access, store, roles, turn]);

  useEffect(() => {
    if (!client?.onBus || !access) return;
    return client.onBus((e) => {
      if (e.kind === "resnapshot" || (e.kind === CHAT_CHANGED && e.payload.what === "request")) setTurn((t) => t + 1);
    });
  }, [client, access]);

  return { requests: read && read.access === access ? read.requests : NONE, reload: () => setTurn((t) => t + 1) };
}
