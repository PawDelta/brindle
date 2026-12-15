import { useSyncExternalStore } from "react";

/* The Media switch, as the app reads it. Off unless the person turned Media on, in Settings › General
   (MediaSetting.tsx). Until the engine reports its own switch (Media's marker file, `brindle media on|off`)
   to the app, the app keeps the person's choice here, and the screens read fixtures. */
export const MEDIA_KEY = "brindle.media.on";

const listeners = new Set<() => void>();

export function mediaEnabled(): boolean {
  try {
    return localStorage.getItem(MEDIA_KEY) === "1";
  } catch {
    return false;
  }
}

export function setMediaEnabled(on: boolean): void {
  try {
    if (on) localStorage.setItem(MEDIA_KEY, "1");
    else localStorage.removeItem(MEDIA_KEY);
  } catch {
    // No storage: Media stays off.
  }
  for (const l of listeners) l();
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
