/* The profile photo as the app holds it: one value per daemon client, read from the engine once and
   changed by the editor, so every avatar (Dev's and Media's sidebars, Settings) shows the same picture.
   A read still in flight when the photo is saved or removed is dropped: it began before the change. */

import { useContext, useEffect, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonContext } from "../../api/context";
import type { ChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";

class PhotoStore {
  photo: string | null = null;
  private loaded = false;
  private loading = false;
  private refreshQueued = false;
  private version = 0;
  private listeners = new Set<() => void>();

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };

  snapshot = () => this.photo;
  loadedSnapshot = () => this.loaded;

  private emit() {
    for (const listener of this.listeners) listener();
  }

  /* What the engine now keeps (after a save or a remove). */
  set(photo: string | null) {
    this.version += 1;
    this.photo = photo;
    this.loaded = true;
    this.emit();
  }

  async load(client: DaemonClient, account?: ChatAccount, refresh = false) {
    if (!refresh && this.loaded) return;
    if (this.loading) {
      this.refreshQueued ||= refresh;
      return;
    }
    if (refresh && this.loaded) {
      this.loaded = false;
      this.emit();
    }
    this.loading = true;
    const began = this.version;
    try {
      const { photo } = await client.profilePhoto(account);
      if (began === this.version) {
        this.photo = photo;
        this.loaded = true;
        this.emit();
      }
    } catch {
      // the engine isn't answering: the photo stays as it was, and is read again when the connection opens
    } finally {
      this.loading = false;
      if (this.refreshQueued) {
        this.refreshQueued = false;
        void this.load(client, account, true);
      }
    }
  }
}

const stores = new WeakMap<DaemonClient, Map<string, PhotoStore>>();
const none = new PhotoStore();

export function photoStoreOf(client: DaemonClient | null, account?: ChatAccount): PhotoStore {
  if (!client) return none;
  let scoped = stores.get(client);
  if (!scoped) stores.set(client, (scoped = new Map()));
  const key = account ? JSON.stringify([account.org, account.sub, account.gen]) : "local";
  let store = scoped.get(key);
  if (!store) scoped.set(key, (store = new PhotoStore()));
  return store;
}

const never = () => () => undefined;

/* The kept photo (a data URL), or null. Reads it from the engine when first used and when the connection opens. */
export function useProfilePhoto(account?: ChatAccount): string | null {
  const client = useContext(DaemonContext);
  const app = useContext(StoreContext);
  const connection = useSyncExternalStore(app?.subscribe ?? never, () => app?.getState().connection ?? "idle");
  const revision = useSyncExternalStore(app?.subscribe ?? never, () => app?.getState().chat.avatarRevision ?? 0);
  const store = photoStoreOf(client, account);
  useEffect(() => {
    if (client && (connection === "open" || connection === "idle")) void store.load(client, account, !!account && connection === "open");
  }, [client, connection, store, account?.org, account?.sub, account?.gen, revision]);
  return useSyncExternalStore(store.subscribe, store.snapshot);
}

export function useProfilePhotoLoaded(account?: ChatAccount): boolean {
  const client = useContext(DaemonContext);
  const store = photoStoreOf(client, account);
  return useSyncExternalStore(store.subscribe, store.loadedSnapshot);
}
