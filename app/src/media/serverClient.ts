import type { DaemonClient, MediaServerSession } from "../api/client";

/* `store` is the daemon's opaque name for the store Media uses now. An older daemon sends none. */
export type StoreSession = MediaServerSession & { store?: string };

/* The store each daemon last confirmed to this app. Every Media request names it, so the daemon can refuse a write
   that was meant for a store it has since left. */
const stores = new Map<string, string>();

export function heldMediaStore(client: DaemonClient): string | undefined {
  return stores.get(new URL(client.baseUrl).origin);
}

export function holdMediaStore(client: DaemonClient, store: string | undefined): void {
  const daemon = new URL(client.baseUrl).origin;
  if (store === undefined) stores.delete(daemon);
  else stores.set(daemon, store);
}

/** Let the daemon choose the Media store while it keeps the session in the keychain. */
export function mediaServerUrl(url: string): string {
  const target = new URL(url);
  const path = target.pathname;
  if (path.startsWith("/v1/media/") &&
      path !== "/v1/media/server/session" &&
      path !== "/v1/media/release-link" && !path.startsWith("/v1/media/release-link/")) {
    target.searchParams.set("_media_source", "server-if-connected");
    const store = stores.get(target.origin);
    if (store !== undefined) target.searchParams.set("_media_store", store);
    return target.href;
  }
  return url;
}
