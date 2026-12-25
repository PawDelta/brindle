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

/* Changing account stores can briefly report the old engine's switch. Hold reads until it is restored. */
export async function withMediaSwitchWrite<T>(change: () => Promise<T>): Promise<T> {
  writing++;
  writes++;
  try {
    return await change();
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
export async function setMediaEnabled(on: boolean, client?: DaemonClient, { ifNeeded = false } = {}): Promise<boolean> {
  if (!client) {
    remember(on);
    return true;
  }
  writing++;
  const mine = ++writes;
  let current: Awaited<ReturnType<DaemonClient["mediaSwitch"]>> | undefined;
  try {
    if (ifNeeded) {
      // Sign-in has just changed stores. Read the new switch under the same guard as the write.
      try {
        current = await client.mediaSwitch();
      } catch {
        // Try the write if the engine couldn't report its switch.
      }
      if (mine !== writes) return false;
      if (current?.available === true && current.enabled === on) {
        remember(on);
        return true;
      }
    }
    const { enabled } = await client.setMediaSwitch(on);
    if (mine !== writes) return false;
    remember(enabled);
    return enabled === on;
  } catch {
    if (current && mine === writes) remember(current.available === true && current.enabled, current.available === true);
    return false;
  } finally {
    writing--;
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
