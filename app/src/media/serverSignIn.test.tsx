import { invoke } from "@tauri-apps/api/core";
import { fireEvent, render, screen } from "@testing-library/react";
import { createHash } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import { tauriClient } from "../api/tauri";
import { MEDIA_KEY, mediaEnabled } from "./enabled";
import { signInToMedia } from "./serverSignIn";
import { MediaServerSetting } from "./settings/MediaServerSetting";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
afterEach(() => localStorage.removeItem(MEDIA_KEY));

it("connects Media through the system browser and exchanges the loopback code with its PKCE verifier", async () => {
  const port = 5199;
  let opened: URL | undefined;
  let connected = false;
  let enabled = false;
  vi.mocked(invoke).mockImplementation(async (command, args) => {
    if (command === "oauth_listen") return port;
    if (command === "open_url") {
      opened = new URL((args as { url: string }).url);
      return;
    }
    if (command === "oauth_wait") {
      const redirect = new URL(opened!.searchParams.get("redirect_uri")!);
      expect(redirect.origin + redirect.pathname).toBe(`http://127.0.0.1:${port}/callback`);
      redirect.searchParams.set("code", "code-from-browser");
      return redirect.search.slice(1);
    }
    if (command === "oauth_cancel") return;
    const { method, path, body } = args as { method: string; path: string; body: string };
    if (path === "/v1/media/server/session" && method === "POST") {
      const submitted = JSON.parse(body) as { code: string; code_verifier: string };
      const expected = createHash("sha256").update(submitted.code_verifier).digest("base64url");
      connected = opened?.origin === "https://encore.getbrindle.io" &&
        opened.pathname === "/auth/signin/brindle" && opened.searchParams.get("code_challenge_method") === "S256" &&
        opened.searchParams.get("code_challenge") === expected && submitted.code === "code-from-browser";
      if (!connected) return { status: 403, body: "{}" };
    }
    if (path.startsWith("/v1/media/switch") && method === "PUT") {
      enabled = (JSON.parse(body) as { enabled: boolean }).enabled;
    }
    return { status: 200, body: JSON.stringify({ available: true, connected, enabled }) };
  });

  localStorage.removeItem(MEDIA_KEY);
  render(<MediaServerSetting client={tauriClient()} />);
  fireEvent.click(await screen.findByRole("button", { name: "Connect to Encore" }));
  expect(await screen.findByRole("button", { name: "Disconnect" })).toBeTruthy();
  expect(mediaEnabled()).toBe(false);
});

it("rejects a loopback callback for a different sign-in and releases the listener", async () => {
  const exchange = vi.fn();
  const cancel = vi.fn();
  await expect(signInToMedia(exchange, new AbortController().signal, {
    listen: async () => 5199,
    openUrl: async () => undefined,
    wait: async () => "state=wrong&code=some-code",
    cancel,
  })).rejects.toThrow();
  expect(exchange).not.toHaveBeenCalled();
  expect(cancel).toHaveBeenCalledOnce();
});
