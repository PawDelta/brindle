import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { AccountInfo, VisualDTO } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import type { BusEvent } from "../../../api/events";
import { useAppState } from "../../../store/useStore";
import type { VisualsClient } from "./client";

export interface Visuals {
  /* null until read, and while the engine has no visuals (an older one: the route is missing). */
  visuals: VisualDTO[] | null;
  loading: boolean;
  /* The list isn't read yet, but this session had docs when it was last read, or a read failed and may
     be tried again: the way in can show at once. */
  expected: boolean;
  /* The last read failed, for a reason that may pass: `reload` tries again. */
  failed: boolean;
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

/* The sessions (by account) whose last read listed docs, kept across launches. Only that they had some:
   whether this account and provider sign-in may see the docs themselves is the engine's to say, on every read. */
const HAD_DOCS_KEY = "brindle.docs.sessions";
const MAX_HAD_DOCS = 200;

function readHadDocs(): string[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(HAD_DOCS_KEY) ?? "[]");
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

function writeHadDocs(known: string, has: boolean): void {
  const had = readHadDocs();
  if (had.includes(known) === has) return;
  try {
    localStorage.setItem(HAD_DOCS_KEY, JSON.stringify(has ? [...had, known].slice(-MAX_HAD_DOCS) : had.filter((k) => k !== known)));
  } catch {
    // No storage: the button waits for the list.
  }
}

const orgOf = (account: AccountInfo | null | undefined) => account?.org_id ?? account?.orgs?.find((o) => o.current)?.id;

export function useVisuals(client: VisualsClient, root: string): Visuals {
  // The engine leaves out kept plans the signed-in account can't open, so another account reads its own list.
  const account = useAppState((s) => JSON.stringify([s.account?.signed_in, s.account?.subject ?? s.account?.email, orgOf(s.account)]));
  const session = useMemo(() => ({ client, root, account }), [client, root, account]);
  const [got, setGot] = useState<{ session: typeof session; visuals: VisualDTO[] | null } | null>(null);
  const [failed, setFailed] = useState<{ session: typeof session; reading: boolean } | null>(null);
  const active = useRef<{ session: typeof session; running: boolean; pending: boolean; edits: number } | null>(null);
  useLayoutEffect(() => {
    active.current = { session, running: false, pending: false, edits: 0 };
    return () => { active.current = null; };
  }, [session]);
  // The last visual.* event about this session, or task event, and each snapshot applied (a recovery
  // after missed events, which brings no event of its own): a new one reads the list again.
  const changed = useAppState((s) => `${s.recent.filter((e) => about(e, root) || holdsChange(e)).at(-1)?.id ?? 0}:${s.snapshotVersion}`);
  // Saved, so the account by its opaque id only, never its email; one not known (yet) has no hint.
  const known = useAppState((s) => !s.account || (s.account.signed_in && !s.account.subject) ? null
    : JSON.stringify(s.account.signed_in ? [root, s.account.subject, orgOf(s.account) ?? null] : [root, "signed-out"]));
  const show = useCallback((visuals: VisualDTO[] | null) => {
    if (known) writeHadDocs(known, !!visuals?.length);
    setGot({ session, visuals });
    setFailed(null);
  }, [session, known]);
  const reload = useCallback(async () => {
    const reads = active.current;
    if (!reads || reads.session !== session) return;
    reads.pending = true;
    if (reads.running) return;
    reads.running = true;
    // Let an effect torn down in the same commit retire before it sends a request.
    await Promise.resolve();
    // Events queue one more read. Only a local edit can invalidate the result of this read.
    while (active.current === reads && reads.pending) {
      reads.pending = false;
      const edits = reads.edits;
      setFailed((f) => f && { ...f, reading: true });
      try {
        const visuals = await session.client.visuals(session.root);
        if (active.current === reads && reads.edits === edits) show(visuals);
      } catch (error) {
        if (active.current !== reads || reads.edits !== edits) continue;
        if (error instanceof DaemonError && (error.status === 404 || error.code === "locked")) show(null);
        else setFailed({ session, reading: false });
      }
    }
    reads.running = false;
  }, [session, show]);
  useEffect(() => { void reload(); }, [reload, changed]);
  // A read begun before a local edit could put back the row that the engine just changed.
  const change = useCallback(
    (id: string, edit: (v: VisualDTO) => VisualDTO | null) => {
      const reads = active.current;
      if (!reads || reads.session !== session) return;
      reads.edits += 1;
      setGot((g) => (g?.session === session && g.visuals ? { ...g, visuals: g.visuals.map((v) => (v.id === id ? (edit(v) ?? v) : v)) } : g));
      void reload();
    },
    [session, reload],
  );
  // An answer to an older revision, landing after a newer one was read, doesn't put the old one back.
  const put = useCallback((visual: VisualDTO) => change(visual.id, (v) => (visual.rev >= v.rev ? visual : null)), [change]);
  const read = useCallback((id: string, rev: number) => change(id, (v) => (v.rev === rev ? { ...v, unread: false } : null)), [change]);
  const visuals = got?.session === session ? got.visuals : null;
  const hinted = useMemo(() => !!known && readHadDocs().includes(known), [known, got]);
  const missed = failed?.session === session ? failed : null;
  const loading = got?.session !== session && (!missed || missed.reading);
  return { visuals, loading, expected: !visuals && (hinted || !!missed), failed: !!missed && !missed.reading, reload, put, read };
}

/* Open: still asks the person (or asks nothing and isn't answered). Decided: answered. */
export const decided = (v: VisualDTO): boolean => !!v.answer || !!v.answered_in_chat;
