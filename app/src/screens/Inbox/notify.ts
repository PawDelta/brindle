/* System notifications and the tray badge for the Inbox. An item whose key
   wasn't in the previous snapshot is new. PR decisions survive
   push gaps and relaunches. The first owned read catches up on missed mentions and DMs. */

import { invoke } from "@tauri-apps/api/core";
import { isPermissionGranted, onAction, registerActionTypes, requestPermission, sendNotification } from "@tauri-apps/plugin-notification";
import type { DaemonClient } from "../../api/client";
import { openExternal, type OpenUrl } from "../../api/open";
import type { InboxItemDTO } from "../../api/schema";
import { CHAT_PREFIX, INBOX_LINK, chatLink } from "../../lib/deeplink";
import { chatPrefs, subscribeInboxAttention, waitingCount } from "../../store/appUpdates";
import type { ChatHere, ChatPostDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import type { AppStore } from "../../store/store";
import { chatPreview } from "../Chat/chatPreview";
import { describeItem, isPlan, isShelfOnly, itemKey, kindLabel, prDecision } from "./items";
import { activeRows, chatNotifies, chatPaused, partOf, type ChatPrefs } from "./queue";

/* The reads an @here notification makes of its message. */
export type ChatReader = Pick<DaemonClient, "chatMessages" | "chatThread" | "chatPeople">;

/* The Inbox rows that are one message, which an @here may also be: they open it, and notify once. */
const MESSAGE_KINDS = new Set(["chat_mention", "chat_direct", "chat_thread_reply"]);

const STOPPED_WORK = new Set([
  "permission", "question", "paused", "waiting", "credentials", "failed", "login", "setup",
  "plan_paused", "plan_revision_requested", "provider_switch", "handover", "plan_offer", "review", "review_requested",
  "changes_requested", "github_review", "access_requested", "pr_ready", "pr_failed", "merge_failed", "job_incident",
  "local_model_running",
]);

// A visual notifies once, when it first arrives (its key is the visual, not its revision).
const needsAttention = (item: InboxItemDTO) => STOPPED_WORK.has(item.kind) || isPlan(item) || item.kind === "visual";

/* One message of one membership: after leaving and rejoining, it may be said again. */
const toldKey = (org: string, conv: string, membership: number | undefined, seq: number) => `${org}/${conv}/${membership ?? 0}/${seq}`;

/* Whether chat's level and mute let `item` notify (the pause is the caller's). */
const allowed = (item: InboxItemDTO, prefs: ChatPrefs) =>
  (prefs.notify === "all" || prefs.notify === "mentions") && chatNotifies(item, prefs);

export interface InboxSink {
  /* `link`: the page the notification is about (a PR to review), for a sink that can offer it as an action,
     or the chat message (a brindle://chat link) a click on it opens.
     `session`: the session (root id) whose item it is, for a sink whose click shows it. */
  notify(title: string, body: string, link?: string, session?: string, current?: () => boolean | Delivery, failed?: (reason: "denied" | "error") => void): void;
  /* The tray / menu-bar badge (src-tauri set_inbox_count). */
  count(n: number): void;
}

type Delivery = { title: string; body: string; link?: string; session?: string; delivered: () => void };

export const READY_TITLE = "Ready for a pull request";
const PR_FAILURE_HISTORY_KEY = "brindle.inbox.pr-failure-history";
// Visuals already announced, kept across launches, the newest last and at most VISUALS_TOLD_MOST.
const VISUALS_TOLD_KEY = "brindle.inbox.visuals-told";
const VISUALS_TOLD_MOST = 500;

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

// Only an Inbox read owned by this person can advance their last-seen time.
function recordChatRead(org: string, sub: string, first: boolean, write = true): number | null {
  const key = `brindle.inbox.chat-last-seen.${JSON.stringify([org, sub])}`;
  const now = Math.floor(Date.now() / 1000);
  try {
    const saved = first ? localStorage.getItem(key) : null;
    if (write) localStorage.setItem(key, JSON.stringify(now));
    if (!saved) return null;
    const previous = JSON.parse(saved);
    return Number.isSafeInteger(previous) && previous > 0 && previous <= now ? previous : null;
  } catch {
    return null;
  }
}

export function watchInbox(store: AppStore, sink: InboxSink, client?: ChatReader | null): () => void {
  // @here messages already looked at, those a pause kept waiting, and the messages (org/conv/seq) a
  // notification was raised for.
  const heard = new WeakSet<ChatHere>();
  const waited = new WeakSet<ChatHere>();
  const told = new Set<string>();
  // Seconds: an @here sent before the app started is history.
  const startedAt = Math.floor(Date.now() / 1000);
  let seen: Set<string> | null = null;
  // Visuals already announced: reading one drops it from the feed, and its next revision must not alert again.
  const toldVisuals = loadPrHistory(VISUALS_TOLD_KEY);
  // Choices announced and still open: once answered, a new choice on the same visual alerts again.
  const openChoices = new Set<string>();
  let seenChat = false;
  let pendingMissed = false;
  // An actual delivery error leaves the old mark for the next launch; denial is handled.
  let markBlocked = false;
  const seenDecisions = savedPrDecisions();
  let last: InboxItemDTO[] | null = null;
  let counted: number | null = null;
  // Missed messages are grouped on the first owned read. A pause defers both these and live rows.
  const held = new Map<string, "missed" | "live">();
  // The chat generation (store/chat.ts gen) they were held under.
  let heldGen = store.getState().chat.gen;
  let wake: ReturnType<typeof setTimeout> | undefined;
  let wakeFor = 0;

  let stopped = false;
  type Notice = { title: string; body: string; link?: string; session?: string; current: () => boolean };
  const raise = (item: InboxItemDTO, missed?: Notice[]) => {
    const body = describe(item);
    const title = item.kind === "pr_ready" ? READY_TITLE : kindLabel(item);
    if (!item.chat) {
      sink.notify(title, body, item.kind === "github_review" ? item.url ?? undefined : undefined, item.root_id ?? undefined);
      return;
    }
    // Permission and a failed native toast can each outlive this account or membership.
    const { chat } = store.getState();
    const account = verifiedChatAccount(chat);
    const { conv, org, root, seq, thread_seq } = item.chat;
    if (!account || account.org !== org) return;
    const membership = chat.rejoins.get(conv);
    const key = itemKey(item);
    let link: string | undefined;
    if (MESSAGE_KINDS.has(item.kind)) {
      if (seq) {
        const message = toldKey(org, conv, membership, seq);
        if (told.has(message)) return;
        told.add(message);
      }
      // A thread's link numbers the reply (thread_seq), not the channel; a row without it opens the thread.
      link = chatLink({ org, conv, ...(root ? { root, seq: thread_seq ?? undefined } : seq ? { seq } : {}) });
    }
    const current = () => {
      const state = store.getState();
      const now = state.chat;
      if (stopped || !state.chatInboxSynced || !chatAccountFresh(now, account)
        || now.removed.get(org)?.has(conv) || now.rejoins.get(conv) !== membership) return false;
      const prefs = chatPrefs(state);
      if (missed && prefs.muted?.has(conv)) return false;
      if (chatPaused(prefs) || (prefs.notify !== "all" && prefs.notify !== "mentions")) return false;
      return activeRows(state.inbox, partOf(item), null, prefs).some((row) => row.items.some((live) =>
        live.chat?.org === org && live.chat.conv === conv && itemKey(live) === key && live.kind === item.kind
        && (live.chat.root ?? 0) === (root ?? 0) && live.chat.seq === seq
        && !live.read && chatNotifies(live, prefs) && describe(live) === body));
    };
    if (missed) missed.push({ title, body, link, session: item.root_id ?? undefined, current });
    else sink.notify(title, body, link, item.root_id ?? undefined, current);
  };

  /* A new @here message has no Inbox row: it notifies like a mention, under the same level, mute, pause
     and account guard. One that arrives during a pause stays unheard until it ends, and is raised then if
     it is still unread. */
  const announce = async (event: ChatHere) => {
    const { chat } = store.getState();
    const account = verifiedChatAccount(chat);
    if (!account || !client) return;
    const { conv, seq, root, reply } = event;
    const org = account.org;
    const membership = chat.rejoins.get(conv);
    const item: InboxItemDTO = { kind: "chat_here", reason: "", chat: { key: "", org, conv, seq } };
    const current = () => {
      const state = store.getState();
      const now = state.chat;
      const row = now.convs[conv];
      const prefs = chatPrefs(state);
      return !stopped && !!row && chatAccountFresh(now, account) && !now.removed.get(org)?.has(conv)
        && now.rejoins.get(conv) === membership && event.at >= Math.max(startedAt, row.joined_at ?? 0)
        // Held through a pause: dropped if read since. A thread reply has no read marker here (the channel's
        // says nothing of it), so it is raised.
        && (!waited.has(event) || !!root || seq > (row.read_seq ?? 0)) && !chatPaused(prefs) && allowed(item, prefs);
    };
    const key = toldKey(org, conv, membership, seq);
    if (told.has(key) || !current()) return;
    const at = root ? reply : seq;
    if (!at) return;
    let message: ChatPostDTO | undefined;
    let handle: string | undefined;
    try {
      const range = { after: at - 1, limit: 1 };
      const page = root ? await client.chatThread(conv, root, range, account) : await client.chatMessages(conv, range, account);
      message = page.messages?.find((m) => m.seq === at);
      const sub = message?.by?.sub;
      handle = message?.by?.handle
        ?? (sub ? (await client.chatPeople("", conv, account)).people.find((p) => p.sub === sub)?.handle : undefined);
    } catch {
      // Without the message, or its sender's name, the notification still says where it is.
    }
    // A pause that began during the read keeps it waiting too.
    if (!stopped && chatPaused(chatPrefs(store.getState()))) {
      heard.delete(event);
      check();
      return;
    }
    // Its Inbox row, or a second hearing, may have said it during the read.
    if (told.has(key) || message?.deleted || !current()) return;
    told.add(key);
    const said: InboxItemDTO = { ...item, kind: "chat_mention", reason: "@here", excerpt: message?.text,
      chat: { ...item.chat!, conv_name: store.getState().chat.convs[conv].name, sender: { kind: message?.by?.kind, handle } } };
    sink.notify(kindLabel(said), describe(said, 200), chatLink({ org, conv, root, seq: at }), undefined, current);
  };

  const check = () => {
    const quiet = chatPaused(chatPrefs(store.getState()));
    for (const event of store.getState().chat.here) {
      if (heard.has(event)) continue;
      if (quiet) {
        waited.add(event);
        continue;
      }
      heard.add(event);
      void announce(event);
    }
    const state = store.getState();
    const { inbox, synced, chat } = state;
    if (!synced) return;
    // A held key can recur for another person in the same organization.
    if (state.chat.gen !== heldGen) {
      heldGen = state.chat.gen;
      held.clear();
      told.clear();
      pendingMissed = false;
      markBlocked = false;
    }
    const prefs = chatPrefs(state);
    const canNotify = (item: InboxItemDTO) => {
      if (isShelfOnly(item)) return false;
      if (!item.chat) return needsAttention(item);
      if (item.read === true && !item.chat.waiting) return false;
      if (!seenChat || !chat.on || !chat.org || chat.org !== item.chat.org || !chat.me?.sub) return false;
      return allowed(item, prefs);
    };
    const paused = chatPaused(prefs);
    if (inbox !== last) {
      last = inbox;
      const keys = new Set(inbox.filter((item) => item.chat || needsAttention(item)).map(itemKey));
      for (const key of held.keys()) if (!keys.has(key)) held.delete(key);
      const account = state.chatInboxSynced && verifiedChatAccount(chat);
      const since = account ? recordChatRead(account.org, account.sub, !seenChat, false) : null;
      const active = new Set([...activeRows(inbox, "wait", null, prefs), ...activeRows(inbox, "team", null, prefs)].flatMap((row) => row.items));
      let decisionsChanged = false;
      const shownChoices = new Set<string>();
      let visualsChanged = false;
      for (const item of inbox) {
        const failed = item.kind === "pr_failed";
        const ready = item.kind === "pr_ready";
        const token = prDecision(item);
        const legacyFailure = `legacy:${item.url ?? itemKey(item)}`;
        if (item.kind === "pr_opened" && item.url && item.checks_state === "passed") {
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
        // A visual alerts once, whatever it first asked, and again for each choice it later asks you to make.
        const visual = item.kind === "visual" && item.visual_id && !isPlan(item) ? item.visual_id : null;
        const choice = !!visual && (item.visual_has_choice ?? item.reason === "asks you to choose");
        const isNew = decision ? !seenDecisions.has(decision)
          : visual ? (choice ? !openChoices.has(visual) : !toldVisuals.has(visual)) : !seen?.has(itemKey(item));
        if (visual && !toldVisuals.has(visual)) {
          toldVisuals.add(visual);
          visualsChanged = true;
        }
        if (choice && visual) {
          openChoices.add(visual);
          shownChoices.add(visual);
        }
        if (since !== null && item.chat && (item.kind === "chat_mention" || item.kind === "chat_direct")
          && (item.created_at ?? 0) > since && !item.read && active.has(item) && !prefs.muted?.has(item.chat.conv)
          && allowed(item, prefs)) {
          held.set(itemKey(item), "missed");
        } else if (seen && isNew && !alreadyAnnounced && active.has(item) && !item.plan_writing && canNotify(item)) {
          if (item.chat && (paused || pendingMissed)) held.set(itemKey(item), "live");
          else raise(item);
        }
        // Seed decision history on initial sync without announcing old items.
        if (decision && isNew) {
          seenDecisions.add(decision);
          decisionsChanged = true;
        }
      }
      if (decisionsChanged) savePrHistory(PR_FAILURE_HISTORY_KEY, [...seenDecisions]);
      // A choice answered (gone from the feed, or back to ready) is forgotten: a new choice alerts again.
      for (const id of openChoices) if (!shownChoices.has(id)) openChoices.delete(id);
      if (visualsChanged) {
        for (const id of [...toldVisuals].slice(0, Math.max(0, toldVisuals.size - VISUALS_TOLD_MOST))) toldVisuals.delete(id);
        savePrHistory(VISUALS_TOLD_KEY, [...toldVisuals]);
      }
      seen = keys;
      // The first owned read establishes which chat keys were already waiting.
      seenChat = state.chatInboxSynced;
      if (account && !pendingMissed && !markBlocked && !held.size) recordChatRead(account.org, account.sub, false);
    }
    // The pause over: what arrived meanwhile and still shows, unread, is raised now. While it lasts, the
    // badge and the Inbox still update, and a wake is set for its end.
    if (held.size && !paused && !pendingMissed) {
      const shown = new Set([...activeRows(inbox, "wait", null, prefs), ...activeRows(inbox, "team", null, prefs)].flatMap((row) => row.items));
      const missed: Notice[] = [];
      const missedItems: InboxItemDTO[] = [];
      const live: { notices: Notice[]; items: InboxItemDTO[]; source: "live" | "missed" }[] = [];
      for (const item of inbox) {
        const source = held.get(itemKey(item));
        if (!source || !shown.has(item) || item.read || !canNotify(item)) continue;
        if (source === "live") {
          const notices: Notice[] = [];
          raise(item, notices);
          if (notices.length) live.push({ notices, items: [item], source });
        } else if (item.chat && !prefs.muted?.has(item.chat.conv)) { raise(item, missed); missedItems.push(item); }
      }
      held.clear();
      const groups = [...(missed.length ? [{ notices: missed, items: missedItems, source: "missed" as const }] : []), ...live];
      if (!groups.length && !pendingMissed && !markBlocked) {
        const account = state.chatInboxSynced && verifiedChatAccount(chat);
        if (account) recordChatRead(account.org, account.sub, false);
      }
      if (groups.length) {
        const account = verifiedChatAccount(chat);
        const generation = heldGen;
        const markAt = Math.floor(Date.now() / 1000);
        pendingMissed = true;
        let remainingGroups = groups.length;
        const delivered = () => {
          if (!account || stopped || heldGen !== generation || !chatAccountFresh(store.getState().chat, account)) return;
          if (--remainingGroups) return;
          pendingMissed = false;
          if (!held.size && !markBlocked) {
            try { localStorage.setItem(`brindle.inbox.chat-last-seen.${JSON.stringify([account.org, account.sub])}`, JSON.stringify(markAt)); } catch { /* Storage may be unavailable. */ }
          }
          if (held.size) check();
        };
        for (const group of groups) {
          const select = (): boolean | Delivery => {
            if (!stopped && heldGen === generation && account && chatAccountFresh(store.getState().chat, account) && chatPaused(chatPrefs(store.getState()))) {
              for (const item of group.items) {
                if (!item.chat) continue;
                held.set(itemKey(item), group.source);
                if (item.chat.seq) told.delete(toldKey(item.chat.org, item.chat.conv, chat.rejoins.get(item.chat.conv), item.chat.seq));
              }
              delivered();
              return false;
            }
            const remaining = group.notices.filter((notice) => notice.current());
            if (!remaining.length) { if (!stopped && !chatPaused(chatPrefs(store.getState()))) delivered(); return false; }
            if (remaining.length === 1) return { ...remaining[0], delivered };
            return { title: "Team chat", body: `${remaining.length} new messages for you`, link: INBOX_LINK, delivered };
          };
          const first = group.notices[0];
          const failed = (reason: "denied" | "error") => {
            if (stopped || heldGen !== generation || !account || !chatAccountFresh(store.getState().chat, account)) return;
            if (reason === "error") markBlocked = true;
            delivered();
          };
          sink.notify(first.title, first.body, group.notices.length === 1 ? first.link : INBOX_LINK, first.session, select, failed);
        }
      }
    }
    const until = paused && (held.size || chat.here.some((e) => !heard.has(e))) ? (prefs.pauseUntil ?? 0) * 1000 : 0;
    if (until !== wakeFor) {
      clearTimeout(wake);
      wakeFor = until;
      wake = until ? setTimeout(check, Math.max(0, until - Date.now())) : undefined;
    }
    // The badge counts the app's own update item too (store/appUpdates.ts).
    const count = waitingCount(state);
    if (count !== counted) {
      counted = count;
      sink.count(count);
    }
  };

  check();
  const stop = subscribeInboxAttention(store, check);
  return () => {
    stopped = true;
    stop();
    clearTimeout(wake);
  };
}

function describe(item: InboxItemDTO, messageLimit = Infinity): string {
  // A Team chat row: who, where, and the message's words.
  if (item.chat) {
    const c = item.chat;
    const who = c.sender?.handle ? `@${c.sender.handle}` : c.sender?.kind === "brindle" ? "brindle" : "";
    const where = c.conv_name ? `#${c.conv_name}` : "";
    return [[who, where].filter(Boolean).join(" in "), chatPreview(item.excerpt || item.reason).text.slice(0, messageLimit)].filter(Boolean).join(": ");
  }
  const who = item.agent_id ? `${item.agent_id}: ` : "";
  if (item.kind === "review_requested") return `${who}${item.detail || describeItem(item)}`;
  if (["question", "paused", "waiting", "local_model_running"].includes(item.kind) && item.detail) return `${who}${item.detail}`;
  return `${who}${item.reason}`;
}

/* The notification calls the sink uses: the plugin's, or a fake in a test. */
export interface NotificationApi {
  isPermissionGranted(): Promise<boolean>;
  requestPermission(): Promise<string>;
  sendNotification(options: { title: string; body: string; actionTypeId?: string; extra?: Record<string, unknown> }): void;
  registerActionTypes(types: { id: string; actions: { id: string; title: string }[] }[]): Promise<void>;
  onAction(cb: (event: { actionId: string; notification: { extra?: Record<string, unknown> } | null }) => void): Promise<unknown>;
}

const PR_ACTIONS = "pr-opened";
const inAppLink = (link: string) => link === INBOX_LINK || link.startsWith(CHAT_PREFIX);
export const OPEN_ON_GITHUB = "open-github";

/* A notification the shell shows itself (src-tauri notifications.rs). */
export type ShellToast = (n: { title: string; body: string; link?: string; session?: string }) => Promise<unknown>;

/* Windows: the shell's own toasts, whose click brings the window forward to what they are about
   (the plugin's hear no click once they leave the screen, and none before a PR's). */
const windowsToast: ShellToast | null =
  typeof navigator !== "undefined" && /Windows/.test(navigator.userAgent) ? (n) => invoke("notification_show", n) : null;

/* The real sink inside the Tauri shell. Notification permission is asked for
   once, the first time there is something to say. On Windows the shell shows it
   (`toast`); if it can't, or elsewhere, the plugin does. There a notification with
   a `link` (an opened PR) carries an "Open on GitHub" action, and a click on it
   opens the link in the system browser (the desktop plugin reports clicks and
   actions only for notifications shown while a listener exists, so it is set up first). */
export function tauriSink(api: NotificationApi = { isPermissionGranted, requestPermission, sendNotification, registerActionTypes, onAction } as NotificationApi, open: OpenUrl = openExternal, toast: ShellToast | null = windowsToast,
  inApp: (link: string) => void = () => {},
  reveal: () => void = () => void invoke("show_window")?.catch(() => {})): InboxSink {
  let granted: Promise<boolean> | null = null;
  let listening: Promise<unknown> | null = null;
  const permitted = () =>
    (granted ??= api.isPermissionGranted().then(async (ok) => ok || (await api.requestPermission()) === "granted"));
  const listen = () =>
    (listening ??= Promise.all([
      api.registerActionTypes([{ id: PR_ACTIONS, actions: [{ id: OPEN_ON_GITHUB, title: "Open on GitHub" }] }]),
      api.onAction((event) => {
        const url = event.notification?.extra?.url;
        if (event.actionId !== OPEN_ON_GITHUB && event.actionId !== "tap") return;
        reveal();
        if (typeof url !== "string") return;
        if (inAppLink(url)) inApp(url);
        else void open(url);
      }),
    ]).catch(() => {
      // Without actions the notification still shows, as text.
    }));
  return {
    notify(title, body, link, session, current = () => true, failed = () => {}) {
      void permitted().then(async (ok) => {
        if (!ok) { granted = null; failed("denied"); return; }
        if (toast) {
          const selected = current();
          if (!selected) return;
          try {
            const notice = typeof selected === "object" ? selected : { title, body, link, session };
            await toast({ title: notice.title, body: notice.body, link: notice.link, session: notice.session });
            if (typeof selected === "object") selected.delivered();
            return;
          } catch {
            // The plugin's notification still says it.
          }
        }
        if (link) await listen();
        const selected = current();
        if (!selected) return;
        if (typeof selected === "object") ({ title, body, link, session } = selected);
        if (link) {
          api.sendNotification({ title, body, ...(inAppLink(link) ? {} : { actionTypeId: PR_ACTIONS }), extra: { url: link } });
        } else api.sendNotification({ title, body });
        if (typeof selected === "object") selected.delivered();
      }).catch(() => { granted = null; failed("error"); });
    },
    count(n) {
      invoke("set_inbox_count", { count: n }).catch(() => {
        // A badge that didn't update is not worth an error.
      });
    },
  };
}
