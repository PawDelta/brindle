/* Runs inbox actions (POST /inbox/{id}/{action}) the moment they are
   clicked: no undo window, no delayed request, no interim state. The card
   acted on stays out while the daemon catches up. A decision binds to what
   the card showed: an item the engine has replaced since (its detail,
   reason or request id differ in the inbox as it now stands) isn't acted
   on from the old card. The engine's refusal that nothing waits on it any
   more (a stale plan, no checks waiting, a permission request that moved
   on) drops the card and refetches the inbox; any other refusal brings the
   card back with its message in one line. */

import { useCallback, useMemo, useState } from "react";
import { DaemonError, type DaemonClient, type InboxAction } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { inboxActionHidden, snapshotTicket } from "../../store/store";
import { useAppState, useStore } from "../../store/useStore";
import { actionId, itemDecision, itemKey, prDecision } from "./items";

/* The engine's 409 wording for "nothing waits on that any more" (service/inbox.answer_permission, agents.approve_plan,
   routes_actions.inbox_action), as against a refusal about the action itself. */
const NO_LONGER = /any more|no longer|no checks waiting|no plan awaiting|was answered|its own prompt|isn't a plan-first|supervisor can decide/;

export interface Note {
  text: string;
  failed: boolean;
}

export interface InboxActions {
  /* Send the action now; `acked` hears whether the engine took it (the Inbox row then settles to its done line). */
  run(item: InboxItemDTO, action: InboxAction, body?: Record<string, unknown>, acked?: (ok: boolean) => void): void;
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
  /* An item settled outside POST /inbox, such as a setup fix or a reply.
     Replied comments stay hidden until read, removed, or changed. */
  settle(item: InboxItemDTO, until?: "snapshot" | "read"): void;
  /* One line on an item's card (such a job's failure, in the engine's words). */
  report(item: InboxItemDTO, text: string, failed?: boolean): void;
}

export function useInboxActions(client: DaemonClient, refresh: () => Promise<void>): InboxActions {
  const store = useStore();
  const inbox = useAppState((state) => state.inbox);
  const entries = useAppState((state) => state.inboxActions);
  const [notes, setNotes] = useState<Record<string, Note>>({});

  const run = useCallback<InboxActions["run"]>(
    (item, action, body = {}, acked) => {
      const key = itemKey(item);
      const chosen = itemDecision(item);
      const state = store.getState();
      if (state.inboxActions.get(key)?.phase === "pending") return;
      setNotes((n) => {
        const { [key]: _, ...rest } = n;
        return rest;
      });
      // The decision binds to what the card showed: an item the engine has since replaced (another plan, other
      // checks, a different request) isn't acted on from the old card; it says so and shows the new one.
      const now = state.inbox.find((i) => itemKey(i) === key);
      if (!now || itemDecision(now) !== chosen) {
        setNotes((n) => ({ ...n, [key]: { text: "This changed while you decided; have another look.", failed: true } }));
        acked?.(false);
        return;
      }
      store.dispatch({ type: "inbox_action", key, entry: { decision: chosen, phase: "pending", hide: action === "pr-not-now" } });
      const acknowledge = () => store.dispatch({ type: "inbox_action", key, entry: {
        decision: chosen, phase: "settled", after: snapshotTicket(), until: action === "dismiss" || action === "pr-not-now" ? "removed" : "snapshot",
      } });
      const requestId = action === "pr-not-now" ? prDecision(item) : null;
      void client
        .inboxAction(actionId(item) || "item", action, requestId ? { ...body, request_id: requestId } : body)
        .then(() => {
          acknowledge();
          acked?.(true);
          void refresh();
        }, (e: unknown) => {
          acked?.(false);
          // The engine has moved on from the snapshot the card came from: drop it and fetch the truth.
          if (e instanceof DaemonError && e.status === 409 && NO_LONGER.test(e.message)) {
            acknowledge();
            void refresh();
            return;
          }
          store.dispatch({ type: "inbox_action", key, entry: null });
          setNotes((n) => ({ ...n, [key]: { text: e instanceof Error ? e.message : String(e), failed: true } }));
        });
    },
    [client, refresh, store],
  );

  const dismiss = useCallback((key: string) => {
    setNotes((n) => {
      const { [key]: _, ...rest } = n;
      return rest;
    });
  }, []);

  const settle = useCallback<InboxActions["settle"]>((item, until = "snapshot") => {
    const key = itemKey(item);
    const chosen = itemDecision(item);
    setNotes((n) => {
      const { [key]: _, ...rest } = n;
      return rest;
    });
    if (store.getState().inboxActions.get(key)?.phase === "pending") return;
    store.dispatch({ type: "inbox_action", key, entry: {
      decision: chosen, phase: "settled", after: snapshotTicket(), until,
    } });
  }, [store]);

  const report = useCallback((item: InboxItemDTO, text: string, failed = true) => {
    setNotes((n) => ({ ...n, [itemKey(item)]: { text, failed } }));
  }, []);

  const send = useCallback<InboxActions["send"]>((item, request, acked) => {
    const key = itemKey(item);
    const chosen = itemDecision(item);
    if (store.getState().inboxActions.get(key)?.phase === "pending") return;
    dismiss(key);
    store.dispatch({ type: "inbox_action", key, entry: { decision: chosen, phase: "pending", hide: false } });
    void request().then(() => {
      store.dispatch({ type: "inbox_action", key, entry: {
        decision: chosen, phase: "settled", after: snapshotTicket(), until: "snapshot",
      } });
      acked();
    }, (e: unknown) => {
      store.dispatch({ type: "inbox_action", key, entry: null });
      report(item, e instanceof Error ? e.message : String(e));
    });
  }, [store, dismiss, report]);

  const hidden = useMemo(() => {
    return new Set(inbox.filter((item) => inboxActionHidden(entries, item)).map(itemKey));
  }, [inbox, entries]);
  const busy = useMemo(() => new Set([...entries].filter(([, entry]) => entry.phase === "pending").map(([key]) => key)), [entries]);
  return { run, now: run, send, hidden, busy, notes, dismiss, settle, report };
}
