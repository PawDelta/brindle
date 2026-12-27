/* Inbox actions bind to the version shown when the person acts. The store
   guards pending sends and holds confirmed actions through stale snapshots. */

import { useCallback, useMemo, useState } from "react";
import { DaemonError, type DaemonClient, type InboxAction } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { inboxActionHidden, snapshotTicket, type PendingInboxEditor } from "../../store/store";
import { useAppState, useStore } from "../../store/useStore";
import { actionId, itemDecision, itemKey, prDecision } from "./items";
import { inboxDraftOwner } from "./inboxDrafts";

/* The engine's 409 wording for "nothing waits on that any more" (service/inbox.answer_permission, agents.approve_plan,
   routes_actions.inbox_action), as against a refusal about the action itself. */
const NO_LONGER = /any more|no longer|no checks waiting|no plan awaiting|was answered|its own prompt|isn't a plan-first|supervisor can decide/;

export interface Note {
  text: string;
  failed: boolean;
}

interface DraftNotice {
  text: string;
  draft: string;
}

const sendFailure = "Couldn't send. Your draft is saved.";
const handledElsewhere = "This item was handled elsewhere. Your draft is saved.";

export interface InboxActions {
  /* Send the action now; `acked` hears whether the engine took it (the Inbox row then settles to its done line). */
  run(item: InboxItemDTO, action: InboxAction, body?: Record<string, unknown>, acked?: (ok: boolean) => void, draft?: string): void;
  /* The same (kept for the callers that say so). */
  now(item: InboxItemDTO, action: InboxAction, body?: Record<string, unknown>): void;
  /* An item settled by its own request: pending, as `run` is, until it answers, so a row
     closed and reopened meanwhile can't send it twice or be dismissed. */
  send(item: InboxItemDTO, request: () => Promise<unknown>, acked: () => void): void;
  /* Keys of items whose current version is hidden while the daemon catches up. */
  hidden: ReadonlySet<string>;
  busy: Set<string>;
  notes: Record<string, Note>;
  /* Forget an item's note (a refusal, once read). */
  dismiss(key: string): void;
  /* An item settled outside the action runner, such as a setup fix. */
  settle(item: InboxItemDTO): void;
  reply(item: InboxItemDTO, write: () => Promise<unknown>, text: string, acked: (ok: boolean) => void): void;
  sending: readonly PendingInboxEditor[];
  draftOwner: string | null;
  draftNotices: Record<string, DraftNotice>;
  dismissDraftNotice(key: string): void;
  /* One line on an item's card (such a job's failure, in the engine's words). */
  report(item: InboxItemDTO, text: string, failed?: boolean): void;
}

export function useInboxActions(client: DaemonClient, refresh: () => Promise<void>): InboxActions {
  const store = useStore();
  const inbox = useAppState((state) => state.inbox);
  const entries = useAppState((state) => state.inboxActions);
  const notices = useAppState((state) => state.inboxDraftNotices);
  const owner = useAppState(inboxDraftOwner);
  const [notes, setNotes] = useState<Record<string, Note>>({});

  const send = useCallback(
    (item: InboxItemDTO, write: () => Promise<unknown>, until: "snapshot" | "removed", hide: boolean,
      acked?: (ok: boolean) => void, draft?: string) => {
      const key = itemKey(item);
      const chosen = itemDecision(item);
      const state = store.getState();
      const owner = inboxDraftOwner(state);
      const noticeKey = JSON.stringify([owner, key, chosen]);
      const notice = (text: string, draft: string) => store.dispatch({
        type: "inbox_draft_notice", key: noticeKey, notice: { owner, text, draft },
      });
      // One item takes one answer, whichever account is signed in: its buttons are off (`busy`) until this one lands.
      if (state.inboxActions.get(key)?.phase === "pending") return;
      if (draft !== undefined && [...state.inboxActions.values()].some((entry) => entry.phase === "pending" && entry.editor?.owner === owner)) return;
      setNotes((n) => {
        const { [key]: _, ...rest } = n;
        return rest;
      });
      // The decision binds to what the card showed: an item the engine has since replaced (another plan, other
      // checks, a different request) isn't acted on from the old card; it says so and shows the new one.
      const index = state.inbox.findIndex((i) => itemKey(i) === key);
      const now = state.inbox[index];
      if (!now || itemDecision(now) !== chosen) {
        if (draft !== undefined) notice(handledElsewhere, draft);
        else setNotes((n) => ({ ...n, [key]: { text: "This changed while you decided; have another look.", failed: true } }));
        acked?.(false);
        return;
      }
      const editor = draft === undefined ? undefined : {
        item, owner, before: state.inbox.slice(0, index).map(itemKey).reverse(), after: state.inbox.slice(index + 1).map(itemKey),
      };
      store.dispatch({ type: "inbox_action", key, entry: { decision: chosen, phase: "pending", hide, editor } });
      const clearPending = () => store.dispatch({ type: "inbox_action", key, entry: null });
      const stillOwner = () => !editor || inboxDraftOwner(store.getState()) === editor.owner;
      const acknowledge = () => store.dispatch({ type: "inbox_action", key, entry: {
        decision: chosen, phase: "settled", after: snapshotTicket(), until,
        ...(draft !== undefined && until === "removed" && { created: item.created_at }),
      } });
      void write()
        .then(() => {
          if (!stillOwner()) {
            clearPending();
            void refresh();
            return;
          }
          acknowledge();
          if (editor && store.getState().inboxDraftNotices[noticeKey]) {
            store.dispatch({ type: "inbox_draft_notice", key: noticeKey, notice: null });
          }
          acked?.(true);
          void refresh();
        }, (e: unknown) => {
          if (!stillOwner()) {
            clearPending();
            return;
          }
          acked?.(false);
          // The engine has moved on from the snapshot the card came from: drop it and fetch the truth.
          if (e instanceof DaemonError && e.status === 409 && NO_LONGER.test(e.message)) {
            if (draft !== undefined) notice(handledElsewhere, draft);
            acknowledge();
            void refresh();
            return;
          }
          clearPending();
          const reason = e instanceof Error ? e.message : String(e);
          const current = store.getState().inbox.find((i) => itemKey(i) === key);
          if (draft !== undefined && (!current || itemDecision(current) !== chosen)) {
            notice(sendFailure, draft);
          } else {
            setNotes((n) => ({ ...n, [key]: { text: draft === undefined ? reason : `${sendFailure} ${reason}`, failed: true } }));
          }
        });
    },
    [refresh, store],
  );

  const run = useCallback<InboxActions["run"]>((item, action, body = {}, acked, draft) => {
    const requestId = action === "pr-not-now" ? prDecision(item) : null;
    send(item, () => client.inboxAction(actionId(item) || "item", action, requestId ? { ...body, request_id: requestId } : body),
      action === "dismiss" || action === "pr-not-now" ? "removed" : "snapshot", action === "pr-not-now", acked, draft);
  }, [client, send]);

  const request = useCallback<InboxActions["send"]>((item, write, acked) => {
    send(item, write, "snapshot", false, (ok) => { if (ok) acked(); });
  }, [send]);

  const reply = useCallback<InboxActions["reply"]>((item, write, text, acked) => {
    // The feed keeps a replied thread, already read; it is in Done today, so its row stays away until a newer comment.
    send(item, write, "removed", false, acked, text);
  }, [send]);

  const dismiss = useCallback((key: string) => {
    setNotes((n) => {
      const { [key]: _, ...rest } = n;
      return rest;
    });
  }, []);

  const settle = useCallback<InboxActions["settle"]>((item) => {
    const key = itemKey(item);
    const chosen = itemDecision(item);
    setNotes((n) => {
      const { [key]: _, ...rest } = n;
      return rest;
    });
    if (store.getState().inboxActions.get(key)?.phase === "pending") return;
    store.dispatch({ type: "inbox_action", key, entry: {
      decision: chosen, phase: "settled", after: snapshotTicket(), until: "snapshot",
    } });
  }, [store]);

  const report = useCallback((item: InboxItemDTO, text: string, failed = true) => {
    setNotes((n) => ({ ...n, [itemKey(item)]: { text, failed } }));
  }, []);

  const hidden = useMemo(() => {
    return new Set(inbox.filter((item) => inboxActionHidden(entries, item)).map(itemKey));
  }, [inbox, entries]);
  const busy = useMemo(() => new Set([...entries].filter(([, entry]) => entry.phase === "pending").map(([key]) => key)), [entries]);
  const sending = useMemo(() => [...entries.values()].flatMap((entry) =>
    entry.phase === "pending" && entry.editor?.owner === owner && entry.editor ? [entry.editor] : []), [entries, owner]);
  const draftNotices = useMemo(() => Object.fromEntries(Object.entries(notices).filter(([, notice]) => notice.owner === owner)), [notices, owner]);
  const dismissDraftNotice = useCallback((key: string) => {
    store.dispatch({ type: "inbox_draft_notice", key, notice: null });
  }, [store]);
  return { run, now: run, send: request, hidden, busy, notes, dismiss, settle, report, reply, sending, draftOwner: owner, draftNotices, dismissDraftNotice };
}
