/* The app's own updates in the store, so everything that counts what waits
   on the person (the Inbox, the sidebar's "Inbox · N", the tray badge) sees
   the same item: an update the shell installed by itself waits for a restart,
   then, once, "Updated to brindle X" until dismissed (src-tauri/src/updates.rs).
   Only a build that updates by itself (a release, not an rc or a staff build:
   `automatic`) has one. */

import type { AppUpdateStatus, AppUpdates } from "../api/tauri";
import { activeRows, isChat, isNoticeRow, isOwnNextStep, onTriage, unread, type ChatPrefs, type Part } from "../screens/Inbox/queue";
import { inboxActionHidden, type AppState, type AppStore } from "./store";

export interface AppUpdateItem {
  kind: "pending" | "updated";
  version: string;
}

/* The item the status calls for, if any. */
export function appUpdateItem(status: AppUpdateStatus | null): AppUpdateItem | null {
  if (!status?.automatic) return null;
  if (status.pending && !status.pending_dismissed) return { kind: "pending", version: status.pending };
  if (status.updated) return { kind: "updated", version: status.updated };
  return null;
}

/* What the person set for Team chat, as the Inbox applies it (queue.chatShown): their level, the
   conversations they muted and their pause. Kept per state object, so every reader of one state shares it. */
const prefsOf = new WeakMap<object, ChatPrefs>();
export function chatPrefs(state: Pick<AppState, "chat">): ChatPrefs {
  const chat = state.chat;
  let found = prefsOf.get(chat);
  if (!found) {
    found = { notify: chat.me?.notify ?? null, pauseUntil: chat.me?.pause_until ?? null,
      muted: new Set(Object.values(chat.convs).filter((c) => c.muted).map((c) => c.conv)) };
    prefsOf.set(chat, found);
  }
  return found;
}

function attentionRows(state: AppState, part: Part) {
  const { inbox, inboxActions } = state;
  // Docs to review count too: a new design is how the person spots work to look at.
  return activeRows(inbox.filter((item) => !inboxActionHidden(inboxActions, item)), part, null, chatPrefs(state));
}

/* Everything waiting on the person: the engine's inbox, the Team chat messages to them not read yet (a
   mention, a direct message, a reply: Team chat card c2, decided with the server's "the Inbox number is
   the count of unread rows"), and the app's own item. Other team news stops nothing and isn't counted,
   so the count can reach zero; it shows inside the Inbox. */
export const waitingCount = (state: AppState): number => attentionRows(state, "wait").filter((row) => !isNoticeRow(row)).length
  + attentionRows(state, "team").filter((row) => row.items.some(isChat) && unread(row) && !isNoticeRow(row)).length
  + (appUpdateItem(state.appUpdate) ? 1 : 0);

export const sidebarWaitingCount = (state: AppState): number => attentionRows(state, "wait")
  .filter((row) => !isOwnNextStep(row) && !isNoticeRow(row)).length;

export function subscribeInboxAttention(store: AppStore, listener: () => void): () => void {
  const unsubscribe = store.subscribe(listener);
  const stopTriage = onTriage(listener);
  return () => {
    unsubscribe();
    stopTriage();
  };
}

/* Keep the store's status current. The shell is listened to first, and only
   then asked for the status now, which counts only when no announcement came
   meanwhile: one that did is newer. Answers a function that stops. */
export function watchAppUpdates(store: AppStore, updates: AppUpdates): () => void {
  let live = true;
  let heard = false;
  let stop = () => {};
  updates
    .watch((status) => {
      heard = true;
      if (live) store.dispatch({ type: "app_update", status });
    })
    .then((unlisten) => {
      if (!live) return unlisten();
      stop = unlisten;
      return updates.status().then((status) => {
        if (live && !heard) store.dispatch({ type: "app_update", status });
      });
    })
    .catch(() => {
      // No status to show is no item: the Inbox stays as the engine has it.
    });
  return () => {
    live = false;
    stop();
  };
}
