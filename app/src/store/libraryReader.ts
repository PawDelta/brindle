/* The library doc open in the Docs reader right now (its id), or null: DocsView keeps it
   current as the person opens a row or a connected doc and goes back, and the Library rail
   reads it to know which design "Move here" moves. */

import { useContext, useEffect, useRef, useState, useSyncExternalStore } from "react";
import type { AppStore } from "./store";
import { StoreContext } from "./useStore";

let current: string | null = null;
const listeners = new Set<() => void>();

export function setReaderDoc(id: string | null): void {
  if (id === current) return;
  current = id;
  listeners.forEach((l) => l());
}

export const useReaderDoc = (): string | null =>
  useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => current,
  );

/* How many times a row of the Library's designs was picked in its sidebar: each one closes a
   design open in the reader, so what was picked shows. */
let picks = 0;
const pickListeners = new Set<() => void>();

export function libraryPicked(): void {
  picks++;
  pickListeners.forEach((l) => l());
}

export const useLibraryPicks = (): number =>
  useSyncExternalStore(
    (l) => {
      pickListeners.add(l);
      return () => pickListeners.delete(l);
    },
    () => picks,
  );

/* How many times the Library's folders or a design's place changed here (a folder made, a design
   moved): everything that read them (the sidebar's counts, the list and board) reads them again. */
let changes = 0;
const changeListeners = new Set<() => void>();

export function libraryChanged(): void {
  changes++;
  changeListeners.forEach((l) => l());
}

/* How many changes so far, for a read made outside a render (api/libraryReads' generation). */
export const libraryChangeCount = (): number => changes;

export const useLibraryChanges = (): number =>
  useSyncExternalStore(
    (l) => {
      changeListeners.add(l);
      return () => changeListeners.delete(l);
    },
    () => changes,
  );

const noSubscribe = () => () => {};

/* How long a plan's events must stop before the Library reads again. One action (a plan shared, signed off,
   taken) sends several events within a second, and each read of the Library costs the person a call to the
   server per design and per scope (F-library-rules-6), so a burst of them is read once. */
export const PLAN_EVENTS_SETTLE_MS = 400;
/* A steady stream of them is read at least this often, so the Library never waits on it for good. */
export const PLAN_EVENTS_MOST_MS = 2000;

/* Readers and background sharing can change a draft while either Library view is open: the latest plan
   event once a burst of them has settled. Turning on (a view opening) or off is answered at once. */
export function useLibraryPlanChanges(active: boolean): string {
  const store = useContext(StoreContext);
  const current = active ? store : null;
  const live = useSyncExternalStore(current?.subscribe ?? noSubscribe, () => {
    const state = current?.getState();
    return state ? `${state.eventLossGeneration}:${state.libraryPlanEvent}` : "";
  });
  const [settled, setSettled] = useState(live);
  const shown = live && settled ? settled : live;
  const since = useRef<number | null>(null);
  useEffect(() => {
    if (shown === live) {
      since.current = null;
      if (settled !== live) setSettled(live);
      return;
    }
    since.current ??= Date.now();
    const wait = Math.min(PLAN_EVENTS_SETTLE_MS, Math.max(0, since.current + PLAN_EVENTS_MOST_MS - Date.now()));
    const later = window.setTimeout(() => setSettled(live), wait);
    return () => window.clearTimeout(later);
  }, [live, settled, shown]);
  return shown;
}

/* Who the Library is read for: signed in or not, the account and its current organization. A shared read
   (api/libraryReads) is keyed with it, so a read begun for one account or organization is never the answer
   for the next; and the Library views start over when it changes, so nothing from before shows. */
function signInKey(store: AppStore | null): string {
  const account = store?.getState().account;
  // org_id as well as the list's current row: the list is empty when it can't be read.
  return JSON.stringify([account?.signed_in ?? null, account?.email ?? null, account?.org_id ?? null, account?.orgs?.find((o) => o.current)?.id ?? null]);
}

export function useLibrarySignIn(): string {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store?.subscribe ?? noSubscribe, () => signInKey(store));
}
