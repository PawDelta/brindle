/* Keeps the store in step with one daemon: the event stream feeds it, and a
   fresh snapshot and inbox are fetched whenever the stream (re)opens or the
   store goes stale. Fetches never overlap: one asked for during another runs
   once it ends. */

import type { DaemonClient } from "../api/client";
import { debugRecording } from "../api/debug";
import { EventStream, type EventStreamOptions } from "../api/events";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "./chatAccount";
import { MERGE_WITH_SUPERVISOR } from "./overview";
import { BusyReads, inboxRelatedAccount, snapshotTicket, type AppStore } from "./store";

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

/* How soon the rows are read again while a permission request is still being decided for the person. Whoever
   decides it says when it is the person's; one that died says nothing, and this read shows it. */
const DECIDING_RECHECK_MS = 10_000;
const MERGE_RECHECK_MS = 60_000;

export function startSync({ client, store, repo, connect, backoff }: SyncOptions): Sync {
  let running: Promise<void> | null = null;
  let again = false;
  let lastOwner: ChatAccount | null | undefined;
  let lastInboxGen = store.getState().chat.gen;
  let lastOrg: string | null = null;
  let lastRejoins = store.getState().chat.rejoins;
  const busy = new BusyReads(() => store.getState());
  let recheck: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;

  /* True when the reads were answered busy and now wait for their lane to free. */
  const fetchOnce = async (): Promise<boolean> => {
    // `since`: what the bus had said when these reads began (a visual settled after it stays out).
    const state = store.getState();
    const { lifecycleVersion: version, snapshotVersion: applied, lastEventId: since, chat } = state;
    const chatOwner = verifiedChatAccount(chat);
    const relatedAccount = inboxRelatedAccount(state);
    lastOwner = chatOwner;
    lastInboxGen = chat.gen;
    lastOrg = chat.org;
    lastRejoins = chat.rejoins;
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
      // Rejoining makes the conversation visible again, but a mention from the
      // previous membership must never reach the notification watcher.
      const { rejoins } = store.getState().chat;
      const currentInbox = rejoins === chat.rejoins ? inbox : inbox.filter((item) =>
        !item.chat || item.kind === "chat_work_request" || item.kind === "permission" || item.kind === "chat_unsent"
        || rejoins.get(item.chat.conv) === chat.rejoins.get(item.chat.conv));
      store.dispatch({ type: "snapshot", workspaces, inbox: currentInbox, began, since, chatOwner, inboxGen: chat.gen, relatedAccount });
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
      clearTimeout(recheck);
      const { workspaces } = store.getState();
      const deciding = workspaces.some((ws) => ws.agents?.some((a) => a.deciding));
      const mergeWithSupervisor = workspaces.some((ws) => ws.review_state === MERGE_WITH_SUPERVISOR);
      const interval = deciding ? DECIDING_RECHECK_MS : mergeWithSupervisor ? MERGE_RECHECK_MS : null;
      recheck = interval !== null && !stopped && !busy.holding ? setTimeout(() => void refresh(), interval) : undefined;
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
      if (message.type === "liveness" && typeof message.debug_enabled === "boolean") {
        debugRecording(client, message.debug_enabled);
      }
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
  // Queue a fresh read for the new owner or membership even during an older read.
  const unsubscribe = store.subscribe(() => {
    if (lastOwner === undefined) return;
    const { chat, account } = store.getState();
    // The org switch may refresh before the account read finishes. Replace
    // the discarded feed on account switches and when chat turns off. Chat already off at the start
    // names its org only now: a feed read before that left out what was never sent.
    const reloadLibrary = !chat.on && chat.whyOff !== "signed_out"
      && ((lastInboxGen !== chat.gen && account?.signed_in) || (chat.org !== null && chat.org !== lastOrg));
    lastInboxGen = chat.gen;
    lastOrg = chat.org;
    if (lastOwner && chatAccountFresh(chat, lastOwner) && lastRejoins === chat.rejoins) return;
    lastOwner = verifiedChatAccount(chat);
    lastRejoins = chat.rejoins;
    if ((lastOwner || reloadLibrary) && !busy.holding) void refresh();
  });
  stream.start();

  return {
    stop: () => {
      stopped = true;
      clearTimeout(recheck);
      unsubscribe();
      stream.stop();
    },
    refresh,
    idle: async () => {
      while (running) await running;
    },
  };
}
