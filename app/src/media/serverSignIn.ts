import { oauthLoopback, pkce, randomOAuthValue } from "../api/loopback";
import { openExternal } from "../api/open";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { setMediaEnabled, withMediaSwitchWrite } from "./enabled";

const shell = { ...oauthLoopback, openUrl: openExternal };
let signingIn = false;

export function isEncoreSignedOut(error: unknown): boolean {
  return error instanceof DaemonError && error.code === "signed_out";
}

export async function signInToMediaServer(client: DaemonClient, signal: AbortSignal, options: {
  onExchange?: () => void;
  enable?: boolean;
} = {}) {
  if (signingIn) throw new Error("An Encore sign-in is already in progress.");
  signingIn = true;
  try {
    return await signInToMedia(async (code, verifier) => {
      signal.throwIfAborted();
      options.onExchange?.();
      const exchange = async () => {
        const session = await client.exchangeMediaSession(code, verifier);
        const enabled = options.enable && session.connected ? await setMediaEnabled(true, client, { ifNeeded: true }) : undefined;
        return { session, enabled };
      };
      return options.enable ? withMediaSwitchWrite(exchange) : exchange();
    }, signal);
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
