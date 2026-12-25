import { useCallback, useRef, useSyncExternalStore } from "react";
import { oauthLoopback, pkce, randomOAuthValue } from "../api/loopback";
import type { OpenUrl } from "../api/open";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import {
  beginMediaStoreCheck, blockMediaStore, captureMediaSwitchIntent, firstMediaStoreCheck, isConfirmingMediaSwitch, mediaStoreBlock, mediaStoreChanging,
  resumeMediaStore, waitForMediaStoreChange, waitForMediaStoreCheck, withMediaSwitchWrite,
} from "./enabled";
import { heldMediaStore, type StoreSession } from "./serverClient";

let signingIn = false;
const revisions = new WeakMap<DaemonClient, number>();
const sessionListeners = new Set<(client: DaemonClient, origin?: AbortSignal) => void>();
type StoreRefusal = { store: string | undefined };
const storeChecks = new WeakMap<DaemonClient, { refusal?: StoreRefusal; done: Promise<void> }>();

export function subscribeMediaSession(listener: (client: DaemonClient, origin?: AbortSignal) => void) {
  sessionListeners.add(listener);
  return () => { sessionListeners.delete(listener); };
}

export function mediaSessionRevision(client: DaemonClient | null | undefined) {
  return client ? revisions.get(client) ?? 0 : 0;
}

export type MediaAction = {
  canWrite(): boolean;
  acceptReply(): Promise<boolean>;
};

// Take this before queueing or awaiting work so its continuations stay with the original store.
export function useCaptureMediaAction(client: DaemonClient | null | undefined) {
  const latest = useRef(client);
  latest.current = client;
  return useCallback((): MediaAction => {
    const revision = mediaSessionRevision(client);
    const sameSession = () => client === latest.current && revision === mediaSessionRevision(client);
    return {
      canWrite: () => sameSession() && !mediaStoreChanging(client),
      async acceptReply() {
        while (client && sameSession() && mediaStoreChanging(client)) await waitForMediaStoreChange(client);
        return sameSession();
      },
    };
  }, [client]);
}

export function useMediaSessionRevision(client: DaemonClient | null | undefined) {
  return useSyncExternalStore(subscribeMediaSession, () => mediaSessionRevision(client));
}

function publishSession(client: DaemonClient, origin?: AbortSignal) {
  revisions.set(client, mediaSessionRevision(client) + 1);
  for (const listener of sessionListeners) listener(client, origin);
}

export function isEncoreSignedOut(error: unknown): boolean {
  return error instanceof DaemonError && error.code === "signed_out";
}

export async function signInToMediaServer(client: DaemonClient, signal: AbortSignal, options: {
  onExchange?: () => void;
} = {}) {
  if (signingIn) throw new Error("An Encore sign-in is already in progress.");
  signingIn = true;
  try {
    const intent = captureMediaSwitchIntent(client);
    return await signInToMedia(async (code, verifier) => {
      const { result: session, switchState } = await withMediaSwitchWrite(client, () => {
        options.onExchange?.();
        return client.exchangeMediaSession(code, verifier);
      }, {
        signal,
        intent: (result) => result.connected ? intent() : undefined,
        // Navigation can cancel browser continuation after submission. Readers still need the saved session.
        onConfirmed: () => publishSession(client, signal),
      });
      return { session, switchState };
    }, signal);
  } finally {
    signingIn = false;
  }
}

export async function disconnectMediaServer(client: DaemonClient) {
  if (signingIn) throw new Error("An Encore sign-in is already in progress.");
  signingIn = true;
  try {
    const { result } = await withMediaSwitchWrite(client, () => client.disconnectMediaServer(), {
      onConfirmed: () => publishSession(client),
    });
    return result;
  } finally {
    signingIn = false;
  }
}

export function syncMediaStore(client: DaemonClient): Promise<void> {
  return storeChecks.get(client)?.done ?? checkMediaStore(client);
}

/* A refusal proves the request's store was stale. A newer confirmation may already have replaced it. */
export async function recoverMediaStore(client: DaemonClient, routed: string): Promise<void> {
  try {
    const url = new URL(routed);
    // The active confirmation handles its own switch refusal before releasing the gate.
    if (url.pathname === "/v1/media/switch" && isConfirmingMediaSwitch(client)) return;
    const store = url.searchParams.get("_media_store") ?? undefined;
    if (store !== heldMediaStore(client)) return;
    const pending = storeChecks.get(client);
    await (pending?.refusal && pending.refusal.store === store ? pending.done : checkMediaStore(client, { store }));
  } catch {
    // Recovery runs alongside the refused request, which still reports its own error.
  }
}

function checkMediaStore(client: DaemonClient, refusal?: StoreRefusal): Promise<void> {
  const check = { refusal, done: confirm().finally(() => {
    if (storeChecks.get(client) === check) storeChecks.delete(client);
  }) };
  storeChecks.set(client, check);
  return check.done;

  async function confirm() {
    if (refusal) {
      while (mediaStoreChanging(client) && !mediaStoreBlock(client)) await waitForMediaStoreCheck(client);
      if (refusal.store !== heldMediaStore(client)) return;
    }
    await confirmMediaStore(client, !!refusal, () => storeChecks.get(client) === check);
  }
}

/* Writes wait for the first answer, or for a fresh answer after a refusal. A different store also needs its switch. */
async function confirmMediaStore(client: DaemonClient, refused: boolean, current: () => boolean): Promise<void> {
  const begun = beginMediaStoreCheck(client, refused);
  const block = mediaStoreBlock(client);
  if (mediaStoreChanging(client) && !block && !begun) return;
  const first = firstMediaStoreCheck(client);
  const held = heldMediaStore(client);
  const revision = mediaSessionRevision(client);
  let session: StoreSession | undefined;
  let failure: unknown;
  try {
    session = await client.mediaServerSession();
  } catch (error) {
    failure = error;
  }
  // An ungated focus read may have been overtaken by a refusal. A change that began or ended also wins.
  if ((!begun && !current()) || block !== mediaStoreBlock(client) || (mediaStoreChanging(client) && !block && !begun) ||
      held !== heldMediaStore(client) || revision !== mediaSessionRevision(client)) return;
  if (!session) {
    const code = failure instanceof DaemonError ? failure.code : undefined;
    if (first && code === "not_found") resumeMediaStore(client);      // a daemon from before team sessions
    else if (first && code === "forbidden") resumeMediaStore(client, false);      // refuses every Media write itself
    else if (begun) blockMediaStore(client);
    return;
  }
  if (session.store === held) return resumeMediaStore(client);
  await withMediaSwitchWrite(client, session, { onConfirmed: () => publishSession(client) });
}

export async function signInToMedia<T>(
  exchange: (code: string, verifier: string) => Promise<T>,
  signal: AbortSignal,
  shell?: typeof oauthLoopback & { openUrl: OpenUrl },
): Promise<T> {
  const deps = shell ?? { ...oauthLoopback, openUrl: (await import("../api/open")).openExternal };
  const { verifier, challenge } = await pkce();
  const state = randomOAuthValue();
  signal.throwIfAborted();
  const port = await deps.listen();
  let listening = true;
  const cancel = () => {
    if (!listening) return;
    listening = false;
    deps.cancel(port);
  };
  signal.addEventListener("abort", cancel, { once: true });
  let code: string;
  try {
    signal.throwIfAborted();
    // The Media server preserves query parameters on the desktop redirect URI.
    const redirect = new URL(`http://127.0.0.1:${port}/callback`);
    redirect.searchParams.set("state", state);
    const start = new URL("https://encore.getbrindle.io/auth/signin/brindle");
    start.search = new URLSearchParams({
      redirect_uri: redirect.href,
      code_challenge: challenge,
      code_challenge_method: "S256",
    }).toString();
    await deps.openUrl(start.href);
    signal.throwIfAborted();
    const reply = new URLSearchParams(await deps.wait(port));
    signal.throwIfAborted();
    const states = reply.getAll("state");
    const codes = reply.getAll("code");
    if (states.length !== 1 || states[0] !== state || codes.length !== 1 || !codes[0] || reply.has("error")) {
      throw new Error("Encore sign-in returned an invalid answer.");
    }
    code = codes[0];
  } finally {
    signal.removeEventListener("abort", cancel);
    cancel();
  }
  return exchange(code, verifier);
}
