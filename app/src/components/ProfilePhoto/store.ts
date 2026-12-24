/* The profile photo as the app holds it: one value per daemon client, read from the engine once and
   changed by the editor, so every avatar (Dev's and Media's sidebars, Settings) shows the same picture.
   A read still in flight when the photo is saved or removed is dropped: it began before the change. */

import { useContext, useEffect, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { StoreContext } from "../../store/useStore";

class PhotoStore {
  photo: string | null = null;
  private loaded = false;
  private loading = false;
  private version = 0;
  private listeners = new Set<() => void>();

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => void this.listeners.delete(listener);
  };

  snapshot = () => this.photo;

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

  async load(client: DaemonClient) {
    if (this.loaded || this.loading) return;
    this.loading = true;
    const began = this.version;
    try {
      const { photo } = await client.profilePhoto();
      if (began === this.version) {
        this.photo = photo;
        this.loaded = true;
        this.emit();
      }
    } catch {
      // the engine isn't answering: the photo stays as it was, and is read again when the connection opens
    } finally {
      this.loading = false;
    }
  }
}

const stores = new WeakMap<DaemonClient, PhotoStore>();
const none = new PhotoStore();

export function photoStoreOf(client: DaemonClient | null): PhotoStore {
  if (!client) return none;
  let store = stores.get(client);
  if (!store) stores.set(client, (store = new PhotoStore()));
  return store;
}

const never = () => () => undefined;

/* The kept photo (a data URL), or null. Reads it from the engine when first used and when the connection opens. */
export function useProfilePhoto(): string | null {
  const client = useContext(DaemonContext);
  const app = useContext(StoreContext);
  const connection = useSyncExternalStore(app?.subscribe ?? never, () => app?.getState().connection ?? "idle");
  const store = photoStoreOf(client);
  useEffect(() => {
    if (client && (connection === "open" || connection === "idle")) void store.load(client);
  }, [client, connection, store]);
  return useSyncExternalStore(store.subscribe, store.snapshot);
}
