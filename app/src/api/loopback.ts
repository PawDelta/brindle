import { invoke } from "@tauri-apps/api/core";

export const oauthLoopback = {
  listen: () => invoke<number>("oauth_listen"),
  wait: (port: number) => invoke<string>("oauth_wait", { port }),
  cancel: (port: number) => void invoke("oauth_cancel", { port }).catch(() => undefined),
};

const b64url = (bytes: Uint8Array) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

export const randomOAuthValue = (length = 32) => b64url(crypto.getRandomValues(new Uint8Array(length)));

export async function pkce(): Promise<{ verifier: string; challenge: string }> {
  const verifier = randomOAuthValue();
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return { verifier, challenge: b64url(new Uint8Array(digest)) };
}
