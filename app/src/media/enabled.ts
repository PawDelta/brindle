import { useSyncExternalStore } from "react";
import type { DaemonClient } from "../api/client";

/* The Media switch, as the app reads it. The engine owns it (Media's marker file, `brindle media on|off`,
   GET and PUT /v1/media/switch); this file keeps the last value the engine reported, so the sidebar and
   the screens draw at once and redraw when it flips. Off until the engine says otherwise. */
export const MEDIA_KEY = "brindle.media.on";

const listeners = new Set<() => void>();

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
  for (const l of listeners) l();
}

/* A write is the person's own act and its answer wins. A read that began while a write was pending, or that a
   write overtook before it answered, is dropped: it may have seen the marker before the engine changed it. */
let writing = 0;
let writes = 0;
let reads = 0;
const intents = new WeakMap<DaemonClient, { on: boolean }>();
const switchWrites = new WeakMap<DaemonClient, Promise<boolean>>();

/* Hold background reads during a store change. An explicit switch action may have reached the old store,
   so apply the latest intent to the new store before readers see it. */
export async function withMediaSwitchWrite<T>(client: DaemonClient, change: () => Promise<T>, enable?: (result: T) => boolean) {
  const before = intents.get(client);
  writing++;
  writes++;
  try {
    const result = await change();
    let intent: ReturnType<typeof intents.get>;
    let on: boolean | undefined;
    let applied: boolean;
    do {
      intent = intents.get(client);
      on = intent !== before ? intent?.on : enable?.(result) ? true : undefined;
      applied = await applyMediaSwitch(on, client, true);
    } while (intent !== intents.get(client));
    const switchState = on === false ? "off" : on === true ? (applied ? "on" : "failed") : undefined;
    return { result, switchState } as const;
  } finally {
    writing--;
  }
}

/* Ask the engine for its switch and show it. An engine that can't answer leaves what was last known. */
export async function syncMediaEnabled(client: DaemonClient): Promise<void> {
  if (writing > 0) return;
  const seen = writes;
  const mine = ++reads;
  try {
    const { enabled, available } = await client.mediaSwitch();
    // Only the newest read counts: an older one answering late may carry a value the engine has since left.
    if (writing === 0 && writes === seen && mine === reads) remember(available === true && enabled, available === true);
  } catch {
    // Keep the last value.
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
    let current: Awaited<ReturnType<DaemonClient["mediaSwitch"]>> | undefined;
    try {
      if (readFirst) {
        if (mine !== writes) return false;
        // Sign-in has just changed stores. Read the new switch under the same guard as the write.
        try {
          current = await client.mediaSwitch();
        } catch {
          // Try the write if the engine couldn't report its switch.
        }
        if (mine !== writes) return false;
        if (on === undefined) {
          if (current) remember(current.available === true && current.enabled, current.available === true);
          return !!current;
        }
        if (current?.available === true && current.enabled === on) {
          remember(on);
          return true;
        }
      }
      if (on === undefined) return false;
      const { enabled } = await client.setMediaSwitch(on);
      if (mine !== writes) return false;
      remember(enabled);
      return enabled === on;
    } catch {
      if (current && mine === writes && on !== false) {
        remember(current.available === true && current.enabled, current.available === true);
      }
      return false;
    }
  }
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
