import { useCallback, useRef, useSyncExternalStore } from "react";
import { oauthLoopback, pkce, randomOAuthValue } from "../api/loopback";
import { openExternal } from "../api/open";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { captureMediaSwitchIntent, mediaStoreChanging, waitForMediaStoreChange, withMediaSwitchWrite } from "./enabled";

const shell = { ...oauthLoopback, openUrl: openExternal };
let signingIn = false;
const revisions = new WeakMap<DaemonClient, number>();
const sessionListeners = new Set<(client: DaemonClient, origin?: AbortSignal) => void>();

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
      signal.throwIfAborted();
      options.onExchange?.();
      const { result: session, switchState } = await withMediaSwitchWrite(client, () => client.exchangeMediaSession(code, verifier), {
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

export async function signInToMedia<T>(
  exchange: (code: string, verifier: string) => Promise<T>,
  signal: AbortSignal,
  deps = shell,
): Promise<T> {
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
