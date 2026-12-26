import { useCallback, useRef } from "react";
import { oauthLoopback, pkce, randomOAuthValue } from "../api/loopback";
import type { OpenUrl } from "../api/open";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { changeMediaStore, mediaSessionRevision, mediaStoreChanging, waitForMediaStoreChange } from "./enabled";

export { mediaSessionRevision, recoverMediaStore, subscribeMediaSession, syncMediaStore, useMediaSessionRevision } from "./enabled";

/* The sign-in or disconnect under way. */
let signingIn: symbol | undefined;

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

export function isEncoreSignedOut(error: unknown): boolean {
  return error instanceof DaemonError && error.code === "signed_out";
}

export async function signInToMediaServer(client: DaemonClient, signal: AbortSignal, options: {
  onExchange?: () => void;
} = {}) {
  if (signingIn) throw new Error("An Encore sign-in is already in progress.");
  const attempt = signingIn = Symbol();
  const free = () => { if (signingIn === attempt) signingIn = undefined; };
  try {
    return await signInToMedia((code, verifier) => {
      // Navigation can cancel browser continuation after submission. Readers still need the saved session, so the change
      // goes on, and the next one waits for it.
      signal.addEventListener("abort", free, { once: true });
      return changeMediaStore(client, (enable) => {
        options.onExchange?.();
        return client.exchangeMediaSession(code, verifier, enable);
      }, signal);
    }, signal);
  } finally {
    signal.removeEventListener("abort", free);
    free();
  }
}

export async function disconnectMediaServer(client: DaemonClient) {
  if (signingIn) throw new Error("An Encore sign-in is already in progress.");
  signingIn = Symbol();
  try {
    return (await changeMediaStore(client, () => client.disconnectMediaServer())).session;
  } finally {
    signingIn = undefined;
  }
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
