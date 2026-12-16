/* The chat screens' hold on the store (docs/design/team-chat/spec.md, section 5.7): the conversation rows
   read from GET /v1/chat whenever the slice asks for them again (`reread`), and each open window (a
   conversation, or one of its threads) read from the daemon's cache when a chat.changed names it. A read
   is dispatched with the `gen` and the window's `opened` it was asked under, so the reducer drops one for
   a window the person has since left or moved from. */

import { createElement, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import type { BusEvent } from "../../api/events";
import { chatWindow, type ChatPageDTO, type ChatWindow } from "../../store/chat";
import { createAppStore, type AppStore } from "../../store/store";
import { StoreContext, useAppState, useStore } from "../../store/useStore";

/* How many rows a window's first read, and each older page, asks for. */
export const PAGE = 50;

/* GET /v1/chat into the slice: on mount and each time the slice asks again. Reads may overlap; an answer
   to a read begun before the one last applied is older than it and dropped. */
export function useChatSync(client: DaemonClient | null, store: AppStore): void {
  const [reread, setReread] = useState(() => store.getState().chat.reread);
  useEffect(() => store.subscribe(() => setReread(store.getState().chat.reread)), [store]);
  const reads = useRef({ begun: 0, applied: 0 });
  useEffect(() => {
    if (!client) return;
    const mine = ++reads.current.begun;
    Promise.resolve().then(() => client.chatState()).then((state) => {
      if (mine < reads.current.applied) return;
      reads.current.applied = mine;
      store.dispatch({ type: "chat_state", state });
    }, () => {
      // Unreachable or refused: the rows shown stay, and the next chat.changed asks again.
    });
  }, [client, store, reread]);
}

/* A chat screen rendered without the app's store (a test, a preview) keeps a store of its own, fed by the
   client's bus; inside the app it uses the app's store, which App.tsx keeps in step. */
export function ChatScope({ client, children }: { client: DaemonClient; children: ReactNode }) {
  const shared = useContext(StoreContext);
  if (shared) return children;
  return createElement(OwnStore, { client, children });
}

function OwnStore({ client, children }: { client: DaemonClient; children: ReactNode }) {
  const [store] = useState(createAppStore);
  useChatSync(client, store);
  useEffect(() => client.onBus((e) => {
    const message = e.kind === "resnapshot"
      ? { type: "resnapshot" as const, reason: typeof e.payload.reason === "string" ? e.payload.reason : "events_lost" }
      : ({ type: "event", id: 0, ts: Date.now() / 1000, kind: e.kind, payload: e.payload, repo_root: null, root_id: null,
          agent_id: null, workspace_id: null, task_id: null } satisfies BusEvent);
    store.dispatch({ type: "stream", message });
  }), [client, store]);
  return createElement(StoreContext.Provider, { value: store }, children);
}

export interface WindowHold {
  window: ChatWindow | undefined;
  /* The last read failed; the next chat.changed for this window reads again. */
  failed: boolean;
  /* Ask for the page before the window's oldest row. */
  older(): void;
}

/* The most rows one read may ask for (routes_chat.PAGE_MAX). */
const PAGE_MAX = 200;

type Query = { before?: number; after?: number; limit?: number };

/* `conv`'s window (or, with `root`, one of its threads), opened while the screen shows it and closed when
   it stops, and read whenever the slice marks it stale: the first read takes the newest page, a later one
   what is past its newest row. When that finds nothing new, the change was to a row already shown (an edit
   or a delete names an older row, or moves only the head), so the rows shown are read again. A read that
   fails is not asked again until the bus next names this conversation. */
export function useChatWindow(client: DaemonClient, conv: string, root?: number): WindowHold {
  const store = useStore();
  const known = useAppState((s) => s.chat.convs[conv] !== undefined);
  const w = useAppState((s) => chatWindow(s.chat, conv, root));
  useEffect(() => {
    if (!known) return;
    store.dispatch({ type: "chat_open", conv, root });
    return () => store.dispatch({ type: "chat_close", conv, root });
  }, [store, known, conv, root]);

  const inflight = useRef<number | null>(null);
  // The window as it was when a read failed: the slice makes a new one whenever the bus names it again.
  const [failedAt, setFailedAt] = useState<ChatWindow | null>(null);
  const [settled, setSettled] = useState(0);

  const run = async (window: ChatWindow, reads: (ask: (query: Query, asked: number) => Promise<ChatPageDTO>) => Promise<unknown>) => {
    const { gen } = store.getState().chat;
    const key = window.opened;
    inflight.current = key;
    const ask = async (query: Query, asked: number) => {
      const page = await (root ? client.chatThread(conv, root, query) : client.chatMessages(conv, query));
      store.dispatch({ type: "chat_page", conv, root, page, gen, asked, opened: key });
      return page;
    };
    try {
      await reads(ask);
      setFailedAt(null);
    } catch {
      setFailedAt(chatWindow(store.getState().chat, conv, root) ?? null);
    } finally {
      if (inflight.current === key) inflight.current = null;
      setSettled((n) => n + 1);
    }
  };

  useEffect(() => {
    const window = chatWindow(store.getState().chat, conv, root);
    if (!window || !window.stale || inflight.current === window.opened || failedAt === window) return;
    if (window.messages.length === 0) {
      const head = root ? 0 : store.getState().chat.convs[conv]?.head ?? 0;
      void run(window, (ask) => ask({ limit: PAGE }, Math.max(head, window.named)));
      return;
    }
    void run(window, async (ask) => {
      const page = await ask({ after: window.newest }, window.named);
      if (page.messages?.length) return;
      const shown = window.messages.slice(-PAGE_MAX);
      await ask({ after: shown[0].seq - 1, limit: shown.length }, window.named);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [w, settled, failedAt, conv, root]);

  return {
    window: w,
    failed: failedAt !== null && failedAt === w,
    older: () => {
      const window = chatWindow(store.getState().chat, conv, root);
      if (!window || !window.more || inflight.current === window.opened) return;
      void run(window, (ask) => ask({ before: window.oldest, limit: PAGE }, window.asked));
    },
  };
}
