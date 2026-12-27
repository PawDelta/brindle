/* The chat screens' hold on the store (docs/design/team-chat/spec.md, section 5.7): the conversation rows
   read from GET /v1/chat whenever the slice asks for them again (`reread`), and each open window (a
   conversation, or one of its threads) read from the daemon's cache when a chat.changed names it. A read
   is dispatched with the `gen` and the window's `opened` it was asked under, so the reducer drops one for
   a window the person has since left or moved from. */

import { createElement, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { BusEvent } from "../../api/events";
import { chatWindow, gapAt, isHeld, type ChatPageDTO, type ChatPostDTO, type ChatWindow } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { createAppStore, type AppStore } from "../../store/store";
import { StoreContext, useAppState, useStore } from "../../store/useStore";
import type { Chosen } from "./MessageList";

/* How many rows a window's first read, and each older page, asks for. */
export const PAGE = 50;

/* The most rows a window keeps of those that arrive on their own (its live tail); the history the person
   asks for (older pages, a search hit, a gap filled) is kept beyond it. A refresh that finds more than this past the
   window's newest row reads the log's newest page in place of the rows between. */
export const WINDOW = 10 * PAGE;

/* GET /v1/chat into the slice: on mount and each time the slice asks again. Reads may overlap; an answer
   to a read begun before the one last applied is older than it and dropped. */
export function useChatSync(client: DaemonClient | null, store: AppStore): void {
  const [reread, setReread] = useState(() => store.getState().chat.reread);
  useEffect(() => store.subscribe(() => setReread(store.getState().chat.reread)), [store]);
  const reads = useRef({ begun: 0, applied: 0 });
  useEffect(() => {
    const { account, chatAccount: { generation }, chat: { removed } } = store.getState();
    if (!client || account?.signed_in === false) return;
    const mine = ++reads.current.begun;
    Promise.resolve().then(() => client.chatState()).then((state) => {
      // An earlier connecting response can advance chat.gen while this newer read is still valid.
      const current = store.getState();
      if (mine < reads.current.applied || current.chatAccount.generation !== generation) return;
      // A removal asks for a new read. An older answer cannot grant that membership back.
      const lost = state.org ? current.chat.removed.get(state.org) : undefined;
      const before = state.org ? removed.get(state.org) : undefined;
      if (lost?.size && lost !== before && state.conversations?.some((row) =>
        !row.ended_at && lost.has(row.conv) && (current.chat.reread !== reread || !before?.has(row.conv)))) return;
      reads.current.applied = mine;
      store.dispatch({ type: "chat_state", state });
    }, () => {
      // Unreachable or refused: the rows shown stay, and the next chat.changed asks again.
      if (mine === reads.current.begun && store.getState().chatAccount.generation === generation) {
        store.dispatch({ type: "chat_state_failed" });
      }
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
  /* Ask for the page into a gap: the one after the row `after` (ChatWindow.gaps), or the first. */
  newer(after?: number): void;
  /* Hold the row `seq` if it is shown, or ask for older pages, or pages into its gap, until the row `seq` is in the window, or the cache holds no more. Settles when it is
     shown or no longer reachable; a window since closed or opened again ends it. */
  through(seq: number): Promise<"missing" | void>;
}

/* Stop waiting for an unreachable row only for this pick and this opening of the log. */
export function useScrollTarget({ window, through }: WindowHold, at?: Chosen): Chosen | undefined {
  const opened = window?.loaded ? window.opened : undefined;
  const [missing, setMissing] = useState<{ at: Chosen; opened: number }>();
  useEffect(() => {
    if (!at || opened === undefined) return;
    let active = true;
    void through(at.seq).then((result) => {
      if (active && result === "missing") setMissing({ at, opened });
    });
    return () => { active = false; };
    // through is recreated on each page. Only a new pick or opening begins another walk.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [at, opened]);
  return missing && missing.at === at && missing.opened === opened ? undefined : at;
}

/* The most rows one read may ask for (routes_chat.PAGE_MAX). */
const PAGE_MAX = 200;

type Query = { before?: number; after?: number; limit?: number };

/* `conv`'s window (or, with `root`, one of its threads), opened while the screen shows it and closed when
   it stops (the slice keeps a copy to show at once next time), and read whenever the slice marks it stale. A single change can include both edits to rows
   already shown and several pages of new posts. Publish the whole read together. What arrives on its own is
   held to WINDOW rows, so a catch-up that fills the cache never loads, or rereads, the whole log; what the
   person asked for stays, and is read again with the tail. A read that
   fails is not asked again until the bus next names this conversation. */
export function useChatWindow(client: DaemonClient, conv: string, root?: number): WindowHold {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  const known = !!account && chat.convs[conv] !== undefined;
  const w = chatWindow(chat, conv, root);
  const current = () => {
    const now = store.getState().chat;
    return account && chatAccountFresh(now, account) ? chatWindow(now, conv, root) : undefined;
  };
  // Before the paint, so a kept window is there on the first frame.
  useLayoutEffect(() => {
    if (!known) return;
    store.dispatch({ type: "chat_open", conv, root });
    return () => store.dispatch({ type: "chat_close", conv, root });
  }, [store, known, conv, root, chat.gen]);

  const inflight = useRef<number | null>(null);
  // The read in flight, so a caller that needs older rows can wait for it instead of dropping its ask.
  const flight = useRef<Promise<void> | null>(null);
  // The window as it was when a read failed: the slice makes a new one whenever the bus names it again.
  const [failedAt, setFailedAt] = useState<ChatWindow | null>(null);
  const [settled, setSettled] = useState(0);

  /* `fill`: `query` reads into the gap after this row. */
  const run = async (window: ChatWindow, query?: Query, fill?: number) => {
    if (!account || current()?.opened !== window.opened) return;
    const { gen } = account;
    const key = window.opened;
    inflight.current = key;
    const ask = (q: Query) => root ? client.chatThread(conv, root, q, account) : client.chatMessages(conv, q, account);
    try {
      let page!: ChatPageDTO;
      let covered: number | undefined;   // how far a read of the foot proved it reached
      // The gap past the window's newest row is longer than a window holds: its newest page replaces the tail.
      let replace = false;
      if (query) {
        page = await ask(query);
      } else if (window.restored) {
        // A kept copy is not trusted: one read of the newest page, as a first open makes, replaces it.
        replace = true;
        page = await ask({ limit: PAGE });
      } else {
        // The rows shown are read again for their edits and deletes, a run of neighbouring rows at a time (a run
        // ends at a gap, and where held rows meet the live tail): the held runs first, then the tail's. A run's
        // read stops at its last row, so it never reads into a gap.
        const runs: { rows: ChatPostDTO[]; held: boolean }[] = [];
        for (const m of window.messages) {
          const held = isHeld(window, m.seq);
          const run = runs[runs.length - 1];
          if (run && run.held === held && !window.gaps.includes(run.rows[run.rows.length - 1].seq)) run.rows.push(m);
          else runs.push({ rows: [m], held });
        }
        const messages: ChatPostDTO[] = [];
        let more = window.more;
        const reread = async (rows: ChatPostDTO[]) => {
          const last = rows[rows.length - 1].seq;
          for (let i = 0; i < rows.length; i += PAGE_MAX) {
            const limit = Math.min(PAGE_MAX, rows.length - i);
            const shown = await ask({ after: rows[i].seq - 1, limit });
            if (current()?.opened !== key) return false;
            if (rows[i] === window.messages[0]) more = !!shown.more;
            messages.push(...(shown.messages ?? []).filter((m) => m.seq <= last));
          }
          return true;
        };
        for (const run of runs) if (run.held && !await reread(run.rows)) return;
        replace = window.named - window.newest > WINDOW;
        if (!replace) {
          for (const run of runs) if (!run.held && !await reread(run.rows)) return;
          // 'more' points backwards. Advance by returned seq, since edits leave gaps in the log.
          let after = window.newest;
          let through: number | undefined;
          for (;;) {
            page = await ask({ after, limit: PAGE_MAX });
            if (current()?.opened !== key) return;
            through ??= Math.max(window.named, page.have ?? page.head ?? 0);
            // A cache that grew quietly (nothing named) past what a window holds.
            if (through - window.newest > WINDOW) { replace = true; break; }
            const rows = page.messages ?? [];
            messages.push(...rows);
            const last = rows.at(-1)?.seq;
            if (!last) { covered = page.have ?? page.head ?? after; break; }   // nothing past `after`: the foot
            if (last <= after) { covered = after; break; }
            // Stopped on a full page: only what was returned is read, however far `have` has grown since.
            if (last >= through) { covered = last; break; }
            after = last;
          }
        }
        if (replace) {
          const newest = await ask({ limit: PAGE });
          const held = messages.filter((m) => isHeld(window, m.seq));
          // Above the oldest held row: its own read says, unless tail rows above it are dropped now.
          const above = window.messages.length && isHeld(window, window.messages[0].seq) ? more : true;
          page = { ...newest, messages: [...held, ...(newest.messages ?? [])], more: held.length ? above : !!newest.more };
        } else {
          page = { ...page, messages, more };
        }
      }
      if (current()?.opened !== key) return;
      const asked = query?.before || fill !== undefined ? window.asked : window.named;
      // A second event can name the same seq (or no seq for a thread). Keep its refresh outstanding.
      // A read of the foot (not an older page) covers every event up to where it proved it reached, edits and
      // deletes too, which `page.messages` does not show. Never the remote head or an event named but not read.
      const through = query?.before || fill !== undefined ? undefined : covered ?? page.have ?? page.head ?? 0;
      store.dispatch({ type: "chat_page", conv, root, page, gen, asked, opened: key, changed: current() !== window, through,
        replace, fill, keep: WINDOW });
      setFailedAt(null);
    } catch (error) {
      // Refused: the person is out of the conversation, so nothing kept of it stays on screen, ahead of the
      // event that says so. Any other failure leaves the rows shown.
      if (error instanceof DaemonError && error.code === "not_a_member" && current()?.opened === key) {
        store.dispatch({ type: "chat_conv", conv, row: null });
      } else if (current() === window) setFailedAt(window);
    } finally {
      if (inflight.current === key) inflight.current = null;
      setSettled((n) => n + 1);
    }
  };

  const begin = (window: ChatWindow, query?: Query, fill?: number) => {
    const read = run(window, query, fill).finally(() => { if (flight.current === read) flight.current = null; });
    flight.current = read;
    return read;
  };

  useEffect(() => {
    const window = current();
    if (!window || !window.stale || inflight.current === window.opened || failedAt === window) return;
    void begin(window, window.loaded ? undefined : { limit: PAGE });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [w, settled, failedAt, conv, root, account?.org, account?.sub, account?.gen]);

  return {
    window: w,
    failed: failedAt !== null && failedAt === w,
    older: () => {
      const window = current();
      if (!window || !window.more || inflight.current === window.opened) return;
      void begin(window, { before: window.oldest, limit: PAGE });
    },
    newer: (after) => {
      const window = current();
      const gap = after ?? window?.gaps[0];
      if (!window || gap === undefined || !window.gaps.includes(gap) || inflight.current === window.opened) return;
      void begin(window, { after: gap, limit: PAGE }, gap);
    },
    through: async (seq) => {
      const first = current();
      if (!first || first.opened !== w?.opened) return;
      for (;;) {
        const window = current();
        // Gone, replaced by another opening, or not read yet.
        if (!window || window.opened !== first.opened || !window.loaded) return;
        // Shown: held, so the live tail's bound never drops the row the person picked.
        if (window.messages.some((m) => m.seq === seq)) {
          store.dispatch({ type: "chat_hold", conv, root, opened: window.opened, seq });
          return;
        }
        // In a gap: read on from the row before it. Else older pages, unless the cache holds no more.
        const gap = gapAt(window, seq);
        if (gap === undefined && (!window.more || window.oldest <= seq)) return "missing";
        if (flight.current) {
          await flight.current;
          continue;
        }
        await begin(window, gap !== undefined ? { after: gap, limit: PAGE } : { before: window.oldest, limit: PAGE }, gap);
        // A page that added nothing (the read failed) ends the walk instead of asking again.
        const now = current();
        if (!now || now.opened !== first.opened) return;
        if (now.messages.length === window.messages.length && now.oldest === window.oldest && now.gaps.join() === window.gaps.join()) return "missing";
      }
    },
  };
}
