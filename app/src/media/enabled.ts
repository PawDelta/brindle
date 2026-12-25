import { useSyncExternalStore } from "react";
import type { DaemonClient, MediaServerSession } from "../api/client";
import { DaemonError } from "../api/errors";
import { heldMediaStore, holdMediaStore } from "./serverClient";

/* Which store Media uses and whether it is on there. The daemon says both in one answer (/v1/media/server/session);
   this file keeps the newest one whole, so the sidebar and the screens never pair a store with another one's switch.
   The last value is kept across launches, with the name of its store. Off until the engine says otherwise. */
export const MEDIA_KEY = "brindle.media.on";
const STORE_KEY = "brindle.media.store";

type Click = { on: boolean; failed?: boolean };
type Media = {
  session?: MediaServerSession;
  /* The daemon has said which store it uses. An older one's answer may name none: its writes go unnamed. */
  known: boolean;
  /* Why writes wait: the store is being changed, being asked for, or couldn't be told. */
  held?: "changing" | "checking" | "unconfirmed";
  reads: number;
  writes: number;
  revision: number;
  failedChecks: number;
  /* Sign-ins and disconnects sent. */
  changes: number;
  /* The newest press of the switch, until it is applied. */
  click?: Click;
  clicks: Promise<unknown>;
};

const clients = new WeakMap<DaemonClient, Media>();
const listeners = new Set<() => void>();
const sessionListeners = new Set<(client: DaemonClient, origin?: AbortSignal) => void>();

/* Whether the engine offers Media to this person at all (staff only, for now). Not until it says so. */
let offered = false;

function mediaOf(client: DaemonClient): Media {
  let media = clients.get(client);
  if (!media) {
    media = { known: heldMediaStore(client) !== undefined, reads: 0, writes: 0, revision: 0, failedChecks: 0, changes: 0, clicks: Promise.resolve() };
    clients.set(client, media);
  }
  return media;
}

function saved(key: string): string | undefined {
  try {
    return localStorage.getItem(key) ?? undefined;
  } catch {
    return undefined;
  }
}

function save(key: string, value: string | undefined): void {
  try {
    if (value === undefined) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    // No storage: Media stays off.
  }
}

function publish() {
  for (const listener of listeners) listener();
}

export function mediaEnabled(): boolean {
  return saved(MEDIA_KEY) === "1";
}

function remember(on: boolean): void {
  save(MEDIA_KEY, on ? "1" : undefined);
}

/* Take one answer whole: its store, that store's switch, and that writes may go on. `moved`: the store is known to have
   changed, named or not. `overtaken`: a switch write ended since the read began, so only another store's value is news. */
function settle(client: DaemonClient, answer: MediaServerSession, { moved = false, overtaken = false, origin }: {
  moved?: boolean; overtaken?: boolean; origin?: AbortSignal;
} = {}): void {
  const media = mediaOf(client);
  const held = heldMediaStore(client);
  // The value on show may be from another launch. One saved without its store's name (an older app's) is kept.
  const shown = held ?? saved(STORE_KEY);
  // An older daemon names no store, but a team connected or left is another one.
  const left = moved || (!!media.session && media.session.connected !== answer.connected);
  const another = left || (shown !== undefined && shown !== answer.store);
  const renamed = left || held !== answer.store;
  holdMediaStore(client, answer.store);
  save(STORE_KEY, answer.store);
  offered = true;
  media.session = another || !overtaken ? answer : { ...answer, enabled: media.session?.enabled };
  media.known = true;
  media.held = undefined;
  if (another || !overtaken) remember(answer.enabled ?? (!another && mediaEnabled()));
  if (media.click?.failed && media.click.on === media.session.enabled) media.click = undefined;
  if (renamed) {
    media.revision++;
    for (const listener of sessionListeners) listener(client, origin);
  }
  publish();
}

async function readSession(client: DaemonClient): Promise<MediaServerSession> {
  try {
    return await client.mediaServerSession();
  } catch (error) {
    if (error instanceof DaemonError && error.code === "not_found") return { available: false, connected: false };
    throw error;
  }
}

/* The store and its switch. An older engine, which Windows may keep running, answers the switch apart: it counts only
   if the store is still the same after it. One that doesn't name its store can't tell two teams apart. */
async function complete(client: DaemonClient, session: MediaServerSession): Promise<MediaServerSession> {
  if (session.enabled !== undefined) return session;
  const own = await client.mediaSwitch().catch(() => undefined);
  if (own && !own.available) throw new DaemonError("forbidden", "Encore isn't offered here.", 403);
  const after = await readSession(client).catch(() => undefined);
  const same = after?.store === session.store && after?.connected === session.connected &&
    (session.store !== undefined || !session.connected);
  return { ...(after ?? session), enabled: same && own?.available ? own.enabled : null };
}

function hold(client: DaemonClient, held: Media["held"]): void {
  const media = mediaOf(client);
  media.held = held;
  if (held === "unconfirmed") {
    media.failedChecks++;
    if (media.click) media.click.failed = true;
  }
  publish();
}

/* Ask the daemon for its store and switch, and show the newest answer. Writes wait for the first one. An engine that
   can't answer leaves what was last known; if writes are waiting, they stay blocked until one arrives. */
export async function syncMediaStore(client: DaemonClient): Promise<void> {
  const media = mediaOf(client);
  if (media.held === "changing") return;      // the change's own answer is newer
  if (!media.known && !media.held) hold(client, "checking");
  const read = ++media.reads;
  const writes = media.writes;
  try {
    const answer = await complete(client, await readSession(client));
    if (read === media.reads) settle(client, answer, { overtaken: writes !== media.writes });
  } catch (error) {
    if (read !== media.reads) return;
    if (error instanceof DaemonError && error.code === "forbidden") {
      // Not offered here. The daemon refuses every Media write itself, and the next check asks again.
      offered = media.known = false;
      media.session = undefined;
      remember(false);
      hold(client, undefined);
    } else if (media.held) {
      hold(client, "unconfirmed");
    }
  }
}

/* A refusal proves the store the request named is stale, unless a newer answer has already replaced it. */
export function recoverMediaStore(client: DaemonClient, routed: string): void {
  const named = new URL(routed).searchParams.get("_media_store") ?? undefined;
  if (named !== heldMediaStore(client) || mediaStoreChanging(client)) return;
  hold(client, "checking");
  void syncMediaStore(client);
}

/* Change the store: a sign-in (`signIn`) or a disconnect. Its answer, or a read after its failure, is the newest there
   is. The daemon turns Encore on for the store a sign-in connects if the person has it on now (`enable`). */
export async function changeMediaStore(
  client: DaemonClient, send: (enable: boolean) => Promise<MediaServerSession>, signIn?: AbortSignal,
) {
  const media = mediaOf(client);
  const held = heldMediaStore(client);
  const { click } = media;
  const enable = click && !click.failed ? click.on : mediaEnabled();
  let writes = media.writes;
  media.reads++;
  media.changes++;
  hold(client, "changing");
  let session: MediaServerSession;
  let legacy = false;
  try {
    const reply = await send(enable);
    session = await complete(client, reply);
    legacy = reply.enabled === undefined;
  } catch (error) {
    // The change may have gone through all the same. Only the store's name tells.
    writes = media.writes;
    try {
      session = await complete(client, await readSession(client));
    } catch {
      hold(client, "unconfirmed");
      throw error;
    }
    if (held === undefined || session.store === held) {
      settle(client, session, { overtaken: writes !== media.writes });
      throw error;
    }
  }
  const stillOn = enable && (!media.click || media.click.failed || media.click.on);
  if (signIn && legacy && stillOn && session.connected && session.store && session.enabled === false) {
    try {
      const { enabled } = await client.setMediaSwitch(true, session.store);
      session = { ...session, enabled };
    } catch (error) {
      if (error instanceof DaemonError && error.code === "media_store_changing") {
        const current = await readSession(client).catch(() => undefined);
        if (!current) {
          hold(client, "unconfirmed");
          throw error;
        }
        session = { ...current, enabled: null };
      } else {
        // The switch may have been saved even if its reply was lost.
        const current = await readSession(client).then((answer) => complete(client, answer)).catch(() => undefined);
        if (current) session = current.store === session.store ? current : { ...current, enabled: null };
      }
    }
  }
  const carried = media.click === click;
  const wanted = carried ? enable : media.click?.on;
  // An Off still waiting its turn isn't carried: it finds its store gone, and says so.
  if (signIn && carried && (enable || click?.failed)) {
    media.click = enable && !session.enabled ? { on: true, failed: true } : undefined;
  }
  settle(client, session, { moved: true, origin: signIn });
  // A press sent before the change may have reached the same team after its switch was read.
  if (writes !== media.writes) void syncMediaStore(client);
  return { session, switchState: !wanted ? "off" : session.enabled ? "on" : "failed" } as const;
}

/* Flip the switch of the store the person sees, in the order of their presses, and show what it answers. A press whose
   store is gone by its turn is not sent. One made before the daemon first named its store is for the one it names, unless
   a sign-in or disconnect came between.
   Without a client (the demo) only the app's copy changes. */
export function setMediaEnabled(on: boolean, client?: DaemonClient): Promise<boolean> {
  if (!client) {
    remember(on);
    publish();
    return Promise.resolve(true);
  }
  const media = mediaOf(client);
  const click: Click = { on, failed: media.held === "unconfirmed" };
  // A failed check also invalidates presses still queued behind an earlier write.
  const failedChecks = media.failedChecks;
  const pressed = media.known ? media.revision : undefined;
  const changes = media.held === "changing" ? undefined : media.changes;
  media.click = click;
  const write = media.clicks.then(() => apply(client));
  media.clicks = write;
  return write;

  async function apply(daemon: DaemonClient): Promise<boolean> {
    const canApply = () => !click.failed && failedChecks === media.failedChecks;
    while (canApply() && mediaStoreChanging(daemon)) {
      await waitForMediaStoreChange(daemon, () => !canApply());
    }
    const { revision } = media;
    let own: boolean | undefined;
    if (canApply() && (pressed === undefined ? changes === media.changes : pressed === revision)) {
      try {
        const { enabled } = await daemon.setMediaSwitch(on);      // names the store on show: nothing ran in between
        media.writes++;
        if (revision === media.revision) own = enabled;
        else await syncMediaStore(daemon);      // the same team may be connected anew
      } catch (error) {
        media.writes++;
        // A refused store is read again as the refusal arrives (api/client.ts).
        if (!(error instanceof DaemonError && error.code === "media_store_changing")) await syncMediaStore(daemon);
      }
    }
    if (own !== undefined) {
      if (media.session) media.session = { ...media.session, enabled: own };
      remember(own);
    }
    // One that wasn't sent, or failed, may still find the switch as it asked.
    const applied = own !== undefined ? own === on : canApply() && media.session?.enabled === on;
    if (media.click === click) media.click = applied ? undefined : { on, failed: true };
    publish();
    return applied;
  }
}

export function mediaStoreChanging(client: DaemonClient | null | undefined): boolean {
  return !!client && !!clients.get(client)?.held;
}

export function waitForMediaStoreChange(client: DaemonClient, stop = () => false): Promise<void> {
  return new Promise((resolve) => {
    const check = () => {
      if (mediaStoreChanging(client) && !stop()) return;
      listeners.delete(check);
      resolve();
    };
    listeners.add(check);
    check();
  });
}

export function mediaSessionRevision(client: DaemonClient | null | undefined): number {
  return client ? clients.get(client)?.revision ?? 0 : 0;
}

export function subscribeMediaSession(listener: (client: DaemonClient, origin?: AbortSignal) => void) {
  sessionListeners.add(listener);
  return () => { sessionListeners.delete(listener); };
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

export function useMediaStoreChanging(client: DaemonClient | null | undefined): boolean {
  return useSyncExternalStore(subscribe, () => mediaStoreChanging(client));
}

export function useMediaStoreUnconfirmed(client: DaemonClient | null | undefined): boolean {
  return useSyncExternalStore(subscribe, () => !!client && clients.get(client)?.held === "unconfirmed");
}

export function useMediaSessionRevision(client: DaemonClient | null | undefined): number {
  return useSyncExternalStore(subscribe, () => mediaSessionRevision(client));
}

/* The newest answer about the store, once there is one. */
export function useMediaServerSession(client: DaemonClient): MediaServerSession | undefined {
  return useSyncExternalStore(subscribe, () => clients.get(client)?.session);
}

/* What the person's last press asked for, if it couldn't be done. */
export function useMediaSwitchFailure(client: DaemonClient | null | undefined): boolean | undefined {
  return useSyncExternalStore(subscribe, () => {
    const click = client ? clients.get(client)?.click : undefined;
    return click?.failed ? click.on : undefined;
  });
}

/* Whether to show anything of Media in Settings, where the switch itself lives. */
export function useMediaOffered(): boolean {
  return useSyncExternalStore(subscribe, () => offered || mediaEnabled());
}

/* The switch, and the app redraws when it flips. */
export function useMediaEnabled(): boolean {
  return useSyncExternalStore(subscribe, mediaEnabled);
}
