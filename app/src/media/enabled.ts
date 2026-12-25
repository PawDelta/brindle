import { useSyncExternalStore } from "react";
import type { DaemonClient } from "../api/client";
import { heldMediaStore, holdMediaStore, type StoreSession } from "./serverClient";

/* The Media switch, as the app reads it. The engine owns it (Media's marker file, `brindle media on|off`,
   GET and PUT /v1/media/switch); this file keeps the last value the engine reported, so the sidebar and
   the screens draw at once and redraw when it flips. Off until the engine says otherwise. */
export const MEDIA_KEY = "brindle.media.on";

const listeners = new Set<() => void>();
const switchFailures = new WeakMap<DaemonClient, boolean>();
const changingStores = new WeakSet<DaemonClient>();

/* Whether the engine offers Media to this person at all (staff only, for now). Not until it says so. */
let offered = false;

export function mediaEnabled(): boolean {
  try {
    return localStorage.getItem(MEDIA_KEY) === "1";
  } catch {
    return false;
  }
}

function remember(on: boolean, available = true): void {
  offered = available;
  try {
    if (on) localStorage.setItem(MEDIA_KEY, "1");
    else localStorage.removeItem(MEDIA_KEY);
  } catch {
    // No storage: Media stays off.
  }
  publish();
}

function publish() {
  for (const listener of listeners) listener();
}

/* A write is the person's own act and its answer wins. A read that began while a write was pending, or that a
   write overtook before it answered, is dropped: it may have seen the marker before the engine changed it. */
let writing = 0;
let writes = 0;
let reads = 0;
const intents = new WeakMap<DaemonClient, { on: boolean }>();
const switchWrites = new WeakMap<DaemonClient, Promise<boolean>>();
const confirmingSwitchWrites = new WeakSet<DaemonClient>();

export function isConfirmingMediaSwitch(client: DaemonClient): boolean {
  return confirmingSwitchWrites.has(client);
}

export function captureMediaSwitchIntent(client: DaemonClient) {
  const before = intents.get(client);
  // A sign-in carries an On preference. Turning a team off takes an explicit switch action.
  const initial = switchWrites.has(client) ? before?.on : mediaEnabled() || undefined;
  return () => {
    const latest = intents.get(client);
    return latest !== before ? latest?.on : initial;
  };
}

export function mediaStoreChanging(client: DaemonClient | null | undefined): boolean {
  return !!client && changingStores.has(client);
}

function waitUntil(done: () => boolean): Promise<void> {
  return new Promise((resolve) => {
    const check = () => {
      if (!done()) return;
      listeners.delete(check);
      resolve();
    };
    listeners.add(check);
    check();
  });
}

export function waitForMediaStoreChange(client: DaemonClient): Promise<void> {
  return waitUntil(() => !mediaStoreChanging(client));
}

export function waitForMediaStoreCheck(client: DaemonClient): Promise<void> {
  return waitUntil(() => !mediaStoreChanging(client) || !!mediaStoreBlock(client));
}

export function useMediaStoreChanging(client: DaemonClient | null | undefined): boolean {
  return useSyncExternalStore(subscribe, () => mediaStoreChanging(client));
}

/* A change that failed while the daemon couldn't say which store it left us with. The client stays among the changing
   stores until an answer arrives. Each block is its own object, so a read begun before it can't lift it. */
const unconfirmed = new WeakMap<DaemonClient, object>();

export function mediaStoreBlock(client: DaemonClient | null | undefined): object | undefined {
  return client ? unconfirmed.get(client) : undefined;
}

export function useMediaStoreUnconfirmed(client: DaemonClient | null | undefined): boolean {
  return useSyncExternalStore(subscribe, () => !!mediaStoreBlock(client));
}

/* Whether this client's daemon has said which store it uses. A write sent before that would name none, so the client
   counts among the changing stores while the first answer is out. An older daemon's answer names no store: it is
   "known" too, and its writes go unnamed. */
const identity = new WeakMap<DaemonClient, "asking" | "known">();

export function firstMediaStoreCheck(client: DaemonClient): boolean {
  return identity.get(client) === "asking";
}

/* Gate writes until the first answer, or until a refusal's stale store can be checked. */
export function beginMediaStoreCheck(client: DaemonClient, refused = false): boolean {
  if (mediaStoreChanging(client)) return false;
  const first = !identity.has(client) && heldMediaStore(client) === undefined;
  if (!first && !refused) return false;
  if (first) identity.set(client, "asking");
  changingStores.add(client);
  publish();
  return true;
}

/* The store can't be told: writes stay blocked until an answer arrives. */
export function blockMediaStore(client: DaemonClient): void {
  unconfirmed.set(client, {});
  publish();
}

/* The daemon has the store this app holds, so waiting actions carry on. Not `known`: Media isn't offered here, and the
   next check asks again. */
export function resumeMediaStore(client: DaemonClient, known = true): void {
  if (known) identity.set(client, "known");
  else identity.delete(client);
  unconfirmed.delete(client);
  if (changingStores.delete(client)) publish();
}

/* A failed change may still have reached the daemon. Only its store's name tells. */
async function changeStore(client: DaemonClient, change: () => Promise<StoreSession>): Promise<StoreSession> {
  if (heldMediaStore(client) === undefined) {
    await client.mediaServerSession().then((now: StoreSession) => holdMediaStore(client, now.store), () => undefined);
  }
  let session: StoreSession;
  try {
    session = await change();
  } catch (error) {
    try {
      session = await client.mediaServerSession();
    } catch {
      unconfirmed.set(client, {});
      throw error;
    }
    if (session.store === heldMediaStore(client)) throw error;
  }
  return session;
}

/* Hold background reads during a store change. An explicit switch action may have reached the old store,
   so apply the latest intent to the new store before readers see it. */
export async function withMediaSwitchWrite(client: DaemonClient, change: StoreSession | (() => Promise<StoreSession>), options: {
  intent?: (result: StoreSession) => boolean | undefined;
  onConfirmed: () => void;
}) {
  // A store check hands off its own gate. An explicit change must wait for that gate.
  const explicit = typeof change === "function";
  if (explicit) {
    while (mediaStoreChanging(client) && !mediaStoreBlock(client)) await waitForMediaStoreCheck(client);
    identity.delete(client);
  }
  const before = intents.get(client);
  const held = heldMediaStore(client);
  let confirmed = false;
  writing++;
  writes++;
  unconfirmed.delete(client);
  changingStores.add(client);
  try {
    publish();
    const result = explicit ? await changeStore(client, change) : change;
    holdMediaStore(client, result.store);
    let intent: ReturnType<typeof intents.get>;
    let on: boolean | undefined;
    let applied: boolean;
    do {
      intent = intents.get(client);
      if (explicit) on = intent !== before ? intent?.on : options.intent?.(result);
      applied = await applyMediaSwitch(on, client, true);
    } while (intent !== intents.get(client));
    const switchState = on === undefined ? undefined : !applied ? "failed" : on ? "on" : "off";
    confirmed = true;
    options.onConfirmed();
    return { result, switchState } as const;
  } finally {
    writing--;
    // A change that failed can still have been the first to name the store. What was read before may be another's.
    if (!confirmed && heldMediaStore(client) !== held) options.onConfirmed();
    if (mediaStoreBlock(client)) publish();
    else resumeMediaStore(client);
  }
}

/* Ask the engine for its switch and show it. An engine that can't answer leaves what was last known. */
export async function syncMediaEnabled(client: DaemonClient): Promise<void> {
  if (writing > 0) return;
  const seen = writes;
  const mine = ++reads;
  const current = await readMediaSwitch(client);
  // Only the newest read counts: an older one answering late may carry a value the engine has since left.
  if (current && writing === 0 && writes === seen && mine === reads) {
    remember(current.available === true && current.enabled, current.available === true);
  }
}

/* Flip the switch in the engine, and show what it answers. Without a client (the demo) only the app's copy changes. */
export async function setMediaEnabled(on: boolean, client?: DaemonClient): Promise<boolean> {
  if (!client) {
    writes++;
    remember(on);
    return true;
  }
  intents.set(client, { on });
  // The client lets a switch write through during a store change, but this one couldn't name its store yet.
  if (firstMediaStoreCheck(client)) await waitForMediaStoreChange(client);
  return applyMediaSwitch(on, client);
}

async function applyMediaSwitch(on: boolean | undefined, client: DaemonClient, readFirst = false): Promise<boolean> {
  writing++;
  const mine = ++writes;
  // Keep the engine writes ordered too. A newer Off must land after an already submitted On.
  const previous = switchWrites.get(client);
  const write = previous ? previous.then(apply) : apply();
  switchWrites.set(client, write);
  try {
    return await write;
  } finally {
    if (switchWrites.get(client) === write) switchWrites.delete(client);
    writing--;
  }

  async function apply(): Promise<boolean> {
    // A store change needs the new store's state even if applying the person's intent fails.
    if (readFirst && mine !== writes) return false;
    let current = readFirst ? await readMediaSwitch(client) : undefined;
    if (readFirst && mine !== writes) return false;
    let applied = false;
    if (on !== undefined) {
      if (current?.available === true && current.enabled === on) {
        applied = true;
      } else {
        if (readFirst) confirmingSwitchWrites.add(client);
        try {
          const { enabled } = await client.setMediaSwitch(on);
          current = { enabled, available: true };
          applied = enabled === on;
        } catch {
          if (mine !== writes) return false;
          current ??= await readMediaSwitch(client);
        } finally {
          if (readFirst) confirmingSwitchWrites.delete(client);
        }
      }
    }
    if (mine !== writes) return false;
    if (on !== undefined) {
      if (applied) switchFailures.delete(client);
      else switchFailures.set(client, on);
    }
    if (current) remember(current.available === true && current.enabled, current.available === true);
    else publish();
    return applied;
  }
}

async function readMediaSwitch(client: DaemonClient) {
  try {
    return await client.mediaSwitch();
  } catch {
    // Keep the last value when the engine can't report its switch.
    return undefined;
  }
}

export function useMediaSwitchFailure(client: DaemonClient | null | undefined) {
  return useSyncExternalStore(subscribe, () => client ? switchFailures.get(client) : undefined);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

/* Whether to show anything of Media in Settings, where the switch itself lives. */
export function useMediaOffered(): boolean {
  return useSyncExternalStore(subscribe, () => offered || mediaEnabled());
}

/* The switch, and the app redraws when it flips. */
export function useMediaEnabled(): boolean {
  return useSyncExternalStore(subscribe, mediaEnabled);
}
