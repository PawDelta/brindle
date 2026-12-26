/* The library doc open in the Docs reader right now (its id), or null: DocsView keeps it
   current as the person opens a row or a connected doc and goes back, and the Library rail
   reads it to know which design "Move here" moves. */

import { useContext, useMemo, useSyncExternalStore } from "react";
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

// Account resets and switches verified by chat both advance chat.gen. Reads made
// while signed out must also stay separate from the following sign-in.
function signInKey(store: AppStore | null) {
  const state = store?.getState();
  return JSON.stringify([state?.chat.gen, state?.account?.signed_in === false,
    state?.chat.me?.sub || state?.chatAccount.sub, state?.chat.org || state?.chatAccount.org,
    // The account's organization too: org_id as well as the list's current row, since the list is
    // empty when it can't be read.
    state?.account?.email ?? null, state?.account?.org_id ?? null,
    state?.account?.orgs?.find((o) => o.current)?.id ?? null]);
}

export function useLibrarySignIn() {
  const store = useContext(StoreContext);
  const key = useSyncExternalStore(store?.subscribe ?? noSubscribe, () => signInKey(store));
  return useMemo(() => ({
    key,
    current: () => key === signInKey(store),
    generation: (changes: number, plan?: string) => JSON.stringify([key, changes, plan]),
  }), [key, store]);
}

export function useLibraryDocChanges(doc: string): number {
  const reader = usePlanReader(true);
  return useSyncExternalStore(reader?.subscribe ?? noSubscribe, () => reader?.documents().get(doc) ?? 0);
}

/* How long a plan's events must stop before the Library reads again. One action (a plan shared, signed off,
   taken) sends several events within a second, and each read of the Library costs the person a call to the
   server per design and per scope (F-library-rules-6), so a burst of them is read once. */
export const PLAN_EVENTS_SETTLE_MS = 400;
/* A steady stream of them is read at least this often, so the Library never waits on it for good. */
export const PLAN_EVENTS_MOST_MS = 2000;

/* Wake the rail and board together. With one timer per view, the first listing can
   finish before the other timer fires, leaving no in-flight request to share. */
function planChanges(store: AppStore) {
  const read = () => {
    const state = store.getState();
    return `${state.eventLossGeneration}:${state.libraryPlanEvent}`;
  };
  const listeners = new Set<() => void>();
  let settled = read(), pending = settled;
  let documents = store.getState().libraryDocChanges;
  let since: number | undefined, timer: number | undefined;
  let stop: (() => void) | undefined;
  const changed = () => {
    const next = read();
    if (pending === next) return;
    pending = next;
    // Local actions update their message cards immediately. Channel notices arrive in bursts.
    const state = store.getState();
    if (documents !== state.libraryDocChanges && state.recent.at(-1)?.kind !== "chat.changed") {
      documents = state.libraryDocChanges;
      listeners.forEach(notify => notify());
    }
    since ??= Date.now();
    window.clearTimeout(timer);
    const wait = Math.min(PLAN_EVENTS_SETTLE_MS, Math.max(0, since + PLAN_EVENTS_MOST_MS - Date.now()));
    timer = window.setTimeout(() => {
      since = undefined;
      settled = pending;
      documents = store.getState().libraryDocChanges;
      listeners.forEach(notify => notify());
    }, wait);
  };
  return {
    snapshot: () => stop ? settled : read(),
    documents: () => stop ? documents : store.getState().libraryDocChanges,
    subscribe: (notify: () => void) => {
      listeners.add(notify);
      if (!stop) {
        settled = pending = read();
        documents = store.getState().libraryDocChanges;
        stop = store.subscribe(changed);
      }
      return () => {
        listeners.delete(notify);
        if (!listeners.size) {
          stop?.();
          stop = undefined;
          since = undefined;
          window.clearTimeout(timer);
        }
      };
    },
  };
}

const readers = new WeakMap<AppStore, ReturnType<typeof planChanges>>();
const noPlan = () => "";

function usePlanReader(active: boolean) {
  const store = useContext(StoreContext);
  let reader = active && store ? readers.get(store) : undefined;
  if (active && store && !reader) {
    reader = planChanges(store);
    readers.set(store, reader);
  }
  return reader;
}

export function useLibraryPlanChanges(active: boolean): string {
  const reader = usePlanReader(active);
  return useSyncExternalStore(reader?.subscribe ?? noSubscribe, reader?.snapshot ?? noPlan);
}
