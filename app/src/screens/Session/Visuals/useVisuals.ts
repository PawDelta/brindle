import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { VisualDTO } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import type { BusEvent } from "../../../api/events";
import type { AppState } from "../../../store/store";
import { useAppState, useStore } from "../../../store/useStore";
import type { VisualsClient } from "./client";

export interface Visuals {
  /* null until read, and while the engine has no visuals (an older one: the route is missing). */
  visuals: VisualDTO[] | null;
  reload(): void;
  /* A row the engine just answered with (an answer, a Keep): in place at once, then the list read
     afresh, any older read dropped. */
  put(visual: VisualDTO): void;
  /* The engine marked this revision read: its dot goes, then the list is read afresh. */
  read(id: string, rev: number): void;
}

const about = (e: BusEvent, root: string) => e.kind.startsWith("visual.") && (e.root_id === root || e.payload.session === root);
// A task's queueing or start changes the holding count of a plan. task.* events carry the caller, not
// the session, so every one reads the list again: a read is one GET, and only while this session is open.
const holdsChange = (e: BusEvent) => e.kind.startsWith("task.");

// Keep only the most recently updated lists for each live client.
const remembered = new WeakMap<VisualsClient, Map<string, VisualDTO[]>>();
const MAX_REMEMBERED = 16;

const accountScope = ({ account }: AppState) => {
  // Without a confirmed identity, follow account changes but don't share lists across mounts.
  if (!account || (account.signed_in && !account.subject && !account.email)) return account;
  return JSON.stringify([account.signed_in, account.subject, account.subject ? null : account.email,
    account.org_id ?? account.orgs?.find((o) => o.current)?.id]);
};

function remember(client: VisualsClient, key: string | null, visuals: VisualDTO[] | null) {
  if (key === null) return;
  let lists = remembered.get(client);
  if (!lists) remembered.set(client, (lists = new Map()));
  lists.delete(key);
  if (visuals === null) return;
  lists.set(key, visuals);
  if (lists.size > MAX_REMEMBERED) lists.delete(lists.keys().next().value!);
}

export function useVisuals(client: VisualsClient, root: string): Visuals {
  // The engine leaves out kept plans the signed-in account can't open, so another account reads its own list.
  const store = useStore();
  const account = useAppState(accountScope);
  // A session belongs to the provider sign-in that ran it, whatever the brindle account: null while the
  // snapshot doesn't list it, so nothing remembered shows until the engine has said it may.
  const locked = useAppState((s) => {
    const agent = s.workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === root);
    return agent ? !!agent.locked : null;
  });
  const barred = locked === true;
  const session = useMemo(() => ({ client, root, account, store,
    key: !barred && typeof account === "string" ? JSON.stringify([root, account]) : null,
  }), [client, root, account, store, barred]);
  const prior = locked === false && session.key !== null ? remembered.get(client)?.get(session.key) ?? null : null;
  const [got, setGot] = useState<{ session: typeof session; visuals: VisualDTO[] | null } | null>(null);
  const active = useRef<{ session: typeof session; running: boolean; pending: boolean; edits: number; visuals: VisualDTO[] | null } | null>(null);
  useLayoutEffect(() => {
    active.current = { session, running: false, pending: false, edits: 0, visuals: prior };
    return () => { active.current = null; };
  }, [session]);
  const publish = useCallback((visuals: VisualDTO[] | null) => {
    const reads = active.current;
    if (!reads || reads.session !== session || accountScope(session.store.getState()) !== session.account) return;
    reads.visuals = visuals;
    remember(session.client, session.key, visuals);
    setGot({ session, visuals });
  }, [session]);
  // The last visual.* event about this session, or task event, and each snapshot applied (a recovery
  // after missed events, which brings no event of its own): a new one reads the list again.
  const changed = useAppState((s) => `${s.recent.filter((e) => about(e, root) || holdsChange(e)).at(-1)?.id ?? 0}:${s.snapshotVersion}`);
  const reload = useCallback(async () => {
    const reads = active.current;
    if (!reads || reads.session !== session) return;
    reads.pending = true;
    if (reads.running) return;
    reads.running = true;
    // Let an effect torn down in the same commit retire before it sends a request.
    await Promise.resolve();
    // Events queue one more read. Only a local edit can invalidate the result of this read.
    while (active.current === reads && reads.pending && accountScope(session.store.getState()) === session.account) {
      reads.pending = false;
      const edits = reads.edits;
      try {
        const visuals = await session.client.visuals(session.root);
        if (active.current === reads && reads.edits === edits) publish(visuals);
      } catch (error) {
        if (active.current === reads && reads.edits === edits && error instanceof DaemonError
          && (error.status === 404 || error.code === "locked")) publish(null);
      }
    }
    reads.running = false;
  }, [session, publish]);
  useEffect(() => { void reload(); }, [reload, changed]);
  // A read begun before a local edit could put back the row that the engine just changed.
  const change = useCallback(
    (id: string, edit: (v: VisualDTO) => VisualDTO | null) => {
      const reads = active.current;
      if (!reads || reads.session !== session) return;
      reads.edits += 1;
      if (reads.visuals) publish(reads.visuals.map((v) => (v.id === id ? (edit(v) ?? v) : v)));
      void reload();
    },
    [session, publish, reload],
  );
  // An answer to an older revision, landing after a newer one was read, doesn't put the old one back.
  const put = useCallback((visual: VisualDTO) => change(visual.id, (v) => (visual.rev >= v.rev ? visual : null)), [change]);
  const read = useCallback((id: string, rev: number) => change(id, (v) => (v.rev === rev ? { ...v, unread: false } : null)), [change]);
  return { visuals: got?.session === session ? got.visuals : prior, reload, put, read };
}

/* Open: still asks the person (or asks nothing and isn't answered). Decided: answered. */
export const decided = (v: VisualDTO): boolean => !!v.answer || !!v.answered_in_chat;
