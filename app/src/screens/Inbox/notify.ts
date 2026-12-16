/* System notifications and the tray badge for the Inbox. An item whose key
   wasn't in the previous snapshot is new. PR openings and decisions survive
   push gaps and relaunches. The first snapshot records what is already waiting. */

import { invoke } from "@tauri-apps/api/core";
import { isPermissionGranted, onAction, registerActionTypes, requestPermission, sendNotification } from "@tauri-apps/plugin-notification";
import { openExternal, type OpenUrl } from "../../api/open";
import type { InboxItemDTO } from "../../api/schema";
import { chatPrefs, subscribeInboxAttention, waitingCount } from "../../store/appUpdates";
import type { AppStore } from "../../store/store";
import { OWNERSHIP_KINDS, describeItem, itemKey, kindLabel, prDecision } from "./items";
import { activeRows, chatNotifies, chatPaused } from "./queue";

export interface InboxSink {
  /* `link`: the page the notification is about (an opened PR), for a sink that can offer it as an action.
     `session`: the session (root id) whose item it is, for a sink whose click shows it. */
  notify(title: string, body: string, link?: string, session?: string): void;
  /* The tray / menu-bar badge (src-tauri set_inbox_count). */
  count(n: number): void;
}

export const READY_TITLE = "Ready for a pull request";
const PR_OPENED_HISTORY_KEY = "brindle.inbox.pr-opened-history";
const PR_FAILURE_HISTORY_KEY = "brindle.inbox.pr-failure-history";

function savedPrDecisions(): Set<string> {
  const decisions = loadPrHistory(PR_FAILURE_HISTORY_KEY);
  for (const key of decisions) {
    if (!key.startsWith("[")) continue;
    try {
      const [url, , detail] = JSON.parse(key);
      if (typeof url === "string" && typeof detail === "string") {
        decisions.delete(key);
        decisions.add(`legacy:${url}`);
      }
    } catch {
      // Ignore malformed entries from earlier versions.
    }
  }
  return decisions;
}

function loadPrHistory(storageKey: string): Set<string> {
  try {
    const saved: unknown = JSON.parse(localStorage.getItem(storageKey) ?? "[]");
    if (Array.isArray(saved)) {
      return new Set(saved.filter((key): key is string => typeof key === "string"));
    }
  } catch {
    // The watcher can still remember PRs for this launch.
  }
  return new Set();
}

function savePrHistory(storageKey: string, history: string[]): void {
  try {
    localStorage.setItem(storageKey, JSON.stringify(history));
  } catch {
    // Storage may be unavailable, but this launch still has its history.
  }
}

export function watchInbox(store: AppStore, sink: InboxSink): () => void {
  let seen: Set<string> | null = null;
  const seenPrs = loadPrHistory(PR_OPENED_HISTORY_KEY);
  const seenDecisions = savedPrDecisions();
  let last: InboxItemDTO[] | null = null;
  let counted: number | null = null;
  // Team chat's pause (card c2): the chat rows that arrived while paused, by key, raised when it ends.
  const held = new Set<string>();
  let wake: ReturnType<typeof setTimeout> | undefined;
  let wakeFor = 0;

  const raise = (item: InboxItemDTO) =>
    sink.notify(kindLabel(item), describe(item), item.kind === "pr_opened" ? item.url ?? undefined : undefined, item.root_id ?? undefined);

  const check = () => {
    const state = store.getState();
    const { inbox, synced } = state;
    if (!synced) return;
    const prefs = chatPrefs(state);
    const paused = chatPaused(prefs);
    if (inbox !== last) {
      last = inbox;
      const keys = new Set(inbox.map(itemKey));
      const active = new Set([...activeRows(inbox, "wait", null, prefs), ...activeRows(inbox, "team", null, prefs)].flatMap((row) => row.items));
      let prsChanged = false;
      let decisionsChanged = false;
      for (const item of inbox) {
        const opened = item.kind === "pr_opened" ? item.url : null;
        const failed = item.kind === "pr_failed";
        const ready = item.kind === "pr_ready";
        const token = prDecision(item);
        const legacyFailure = `legacy:${item.url ?? itemKey(item)}`;
        if (opened && item.checks_state === "passed") {
          decisionsChanged = seenDecisions.delete(legacyFailure) || decisionsChanged;
        } else if (!token && !item.url && (failed || ready)) {
          const previous = itemKey({ ...item, kind: failed ? "pr_ready" : "pr_failed" });
          decisionsChanged = seenDecisions.delete(`legacy:${previous}`) || decisionsChanged;
        }
        const hadLegacyFailure = failed && !!item.url && !!token && seenDecisions.delete(legacyFailure);
        if (hadLegacyFailure) decisionsChanged = true;
        // A legacy announcement covers the daemon's initial failure only.
        const alreadyAnnounced = hadLegacyFailure && token?.endsWith(":1");
        const decision = failed || ready ? (token ? `decision:${item.kind}:${token}` : legacyFailure) : null;
        const isNew = decision ? !seenDecisions.has(decision) : opened ? !seenPrs.has(opened) : !seen?.has(itemKey(item));
        if (seen && isNew && !alreadyAnnounced && active.has(item) && !item.plan_writing && chatNotifies(item, prefs)) {
          if (item.chat && paused) held.add(itemKey(item));
          else sink.notify(ready ? READY_TITLE : kindLabel(item), describe(item), opened ?? undefined, item.root_id ?? undefined);
