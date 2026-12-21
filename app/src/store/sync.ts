/* Keeps the store in step with one daemon: the event stream feeds it, and a
   fresh snapshot and inbox are fetched whenever the stream (re)opens or the
   store goes stale. Fetches never overlap: one asked for during another runs
   once it ends. */

import type { DaemonClient } from "../api/client";
import { EventStream, type EventStreamOptions } from "../api/events";
import type { ChatState } from "./chat";
import { BusyReads, snapshotTicket, type AppStore } from "./store";

export interface SyncOptions {
  client: DaemonClient;
  store: AppStore;
  /* Only this repo's workspaces, inbox and events; all repos when omitted. */
  repo?: string;
  connect?: EventStreamOptions["connect"];
  backoff?: EventStreamOptions["backoff"];
}

export interface Sync {
  stop(): void;
  /* Fetch the snapshot and inbox now (a retry, or after an action's ack). */
  refresh(): Promise<void>;
  /* Settles when no snapshot fetch is in flight or queued (for tests). */
  idle(): Promise<void>;
}

function inboxOwner(chat: ChatState) {
  return chat.on && chat.org && chat.me?.sub ? { gen: chat.gen, org: chat.org, sub: chat.me.sub } : null;
}

export function startSync({ client, store, repo, connect, backoff }: SyncOptions): Sync {
  let running: Promise<void> | null = null;
  let again = false;
  let lastOwner: ReturnType<typeof inboxOwner> | undefined;
  const busy = new BusyReads(() => store.getState());

  /* True when the reads were answered busy and now wait for their lane to free. */
  const fetchOnce = async (): Promise<boolean> => {
    // `since`: what the bus had said when these reads began (a visual settled after it stays out).
    const { lifecycleVersion: version, snapshotVersion: applied, lastEventId: since, chat } = store.getState();
    const chatOwner = inboxOwner(chat);
    lastOwner = chatOwner;
    const acknowledged = client.inboxGeneration;
    const began = snapshotTicket();
    const lanes = busy.mark();
    try {
      // The daemon may have switched accounts before its event reaches this store.
      const [workspaces, inbox] = await Promise.all([client.snapshot(repo), client.inbox(repo, chatOwner ?? undefined)]);
      // Only action completions invalidate reads: ordinary queued refreshes
      // must still apply, even when stream traffic never becomes quiet.
      if (acknowledged !== client.inboxGeneration) {
        again = true;
        return false;
      }
      // A close/rewind applied while these reads were pending is newer than
      // their rows. The queued fetch may resume an agent; this one cannot.
      if (version !== store.getState().lifecycleVersion) return false;
      // Likewise a snapshot someone else applied meanwhile (the panes gate's, read after
      // recovery): this read began before it and could put older windows back.
      // Its inbox is dropped with it, so read again rather than leave the inbox unsynced.
      if (applied !== store.getState().snapshotVersion) {
        again = true;
        return false;
      }
      busy.clear();
      store.dispatch({ type: "snapshot", workspaces, inbox, began, since, chatOwner });
      return false;
    } catch (e) {
      // Busy: the rows shown stay, with no error, and the store stays stale: read again once the
      // daemon says the lane that refused them is free (at once if it already has).
      const held = busy.hold(e, lanes);
      if (held === "again") again = true;
      else if (held === "error") store.dispatch({ type: "error", message: e instanceof Error ? e.message : String(e) });
      return held === "wait";
    }
  };

  const refresh = (): Promise<void> => {
    if (running) {
      again = true;
      return running;
    }
    running = (async () => {
      do {
        again = false;
        // Held on a busy lane: what came in meanwhile is read once the lane frees, not refused again now.
        if (await fetchOnce()) break;
      } while (again);
      running = null;
    })();
    return running;
  };

  const stream = new EventStream({
    url: (since) => client.eventsUrl(since, repo),
    token: client.token,
    since: store.getState().lastEventId,
    connect,
    backoff,
    onState(state) {
      store.dispatch({ type: "connection", state });
      if (state === "open") void refresh();
    },
    onMessage(message) {
      store.dispatch({ type: "stream", message });
      if (message.type === "event") client.emitBus({ kind: message.kind, payload: message.payload });
      else if (message.type === "resnapshot") client.emitBus({ kind: "resnapshot", payload: { reason: message.reason } });
      // A lane freeing reads again only what it refused. And while a read waits on a busy lane, asking
      // again before it frees would only be refused again.
      if (message.type === "resnapshot" && message.reason === "reads_free") {
        if (busy.freed()) void refresh();
      } else if (!busy.holding && store.getState().stale) void refresh();
    },
  });
  // Startup and direct account switches can both race an Inbox read. Queue one
  // read for the new owner, even if the previous owner's read is still running.
  const unsubscribe = store.subscribe(() => {
    if (lastOwner === undefined) return;
    const owner = inboxOwner(store.getState().chat);
    if (!owner || (owner.gen === lastOwner?.gen && owner.org === lastOwner.org && owner.sub === lastOwner.sub)) return;
    lastOwner = owner;
    if (!busy.holding) void refresh();
  });
  stream.start();

  return {
    stop: () => {
      unsubscribe();
      stream.stop();
    },
    refresh,
    idle: async () => {
      while (running) await running;
    },
  };
}
