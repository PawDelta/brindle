import { useSyncExternalStore } from "react";
import type { DaemonClient } from "../api/client";

/* The Media switch, as the app reads it. The engine owns it (Media's marker file, `brindle media on|off`,
   GET and PUT /v1/media/switch); this file keeps the last value the engine reported, so the sidebar and
   the screens draw at once and redraw when it flips. Off until the engine says otherwise. */
export const MEDIA_KEY = "brindle.media.on";

const listeners = new Set<() => void>();

export function mediaEnabled(): boolean {
  try {
    return localStorage.getItem(MEDIA_KEY) === "1";
  } catch {
    return false;
  }
}

function remember(on: boolean): void {
  try {
    if (on) localStorage.setItem(MEDIA_KEY, "1");
    else localStorage.removeItem(MEDIA_KEY);
  } catch {
    // No storage: Media stays off.
  }
  for (const l of listeners) l();
}

/* Each read or write is numbered: an answer that a newer one has overtaken is dropped, so a slow read
   can't undo a switch the person has just flipped. */
let latest = 0;

/* Ask the engine for its switch and show it. An engine that can't answer leaves what was last known. */
export async function syncMediaEnabled(client: DaemonClient): Promise<void> {
  const mine = ++latest;
  try {
    const { enabled } = await client.mediaSwitch();
    if (mine === latest) remember(enabled);
  } catch {
    // Keep the last value.
  }
}

/* Flip the switch in the engine, and show what it answers. Without a client (the demo) only the app's copy changes. */
export async function setMediaEnabled(on: boolean, client?: DaemonClient): Promise<void> {
  if (!client) return remember(on);
  const mine = ++latest;
  try {
    const { enabled } = await client.setMediaSwitch(on);
    if (mine === latest) remember(enabled);
  } catch {
    // The engine refused or is away: the switch stays where it was.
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

/* The switch, and the app redraws when it flips. */
export function useMediaEnabled(): boolean {
  return useSyncExternalStore(subscribe, mediaEnabled);
}
