import { invoke } from "@tauri-apps/api/core";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { createHash } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../api/client";
import { tauriClient } from "../api/tauri";
import { mediaEnabled } from "./enabled";
import { holdMediaStore } from "./serverClient";
import { disconnectMediaServer, signInToMedia, syncMediaStore, useCaptureMediaAction } from "./serverSignIn";
import { MediaServerSetting } from "./settings/MediaServerSetting";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
afterEach(() => {
  cleanup();
  holdMediaStore(tauriClient(), undefined);
  localStorage.clear();
});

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
      const submitted = JSON.parse(body) as { code: string; code_verifier: string; enable: boolean };
      enabled = submitted.enable;
      const expected = createHash("sha256").update(submitted.code_verifier).digest("base64url");
      connected = opened?.origin === "https://encore.getbrindle.io" &&
        opened.pathname === "/auth/signin/brindle" && opened.searchParams.get("code_challenge_method") === "S256" &&
        opened.searchParams.get("code_challenge") === expected && submitted.code === "code-from-browser";
      if (!connected) return { status: 403, body: "{}" };
    }
    return { status: 200, body: JSON.stringify({ available: true, connected, enabled }) };
  });

  const client = tauriClient();
  render(<MediaServerSetting client={client} />);
  await act(() => syncMediaStore(client));
  fireEvent.click(await screen.findByRole("button", { name: "Connect to Encore" }));
  expect(await screen.findByRole("button", { name: "Disconnect" })).toBeTruthy();
  expect(mediaEnabled()).toBe(false);
});

it.each(["local", "team"])("blocks writes until a failed disconnect is checked again and finds %s", async (confirmedStore) => {
  let store = "team";
  let readable = true;
  let storeReads = 0;
  const saved: string[] = [];
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as { method: string; path: string };
    if (path === "/v1/media/server/session") {
      if (method === "DELETE") {
        store = confirmedStore;
        readable = false;
        throw new Error("The reply was lost");
      }
      storeReads++;
      if (!readable) throw new Error("The daemon didn't answer");
      return { status: 200, body: JSON.stringify({ available: true, connected: store === "team", store, enabled: store === "team" }) };
    }
    if (path.startsWith("/v1/media/sources")) saved.push(new URL(path, "http://daemon.test").searchParams.get("_media_store")!);
    return { status: 200, body: "{}" };
  });
  const client = tauriClient();
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);
  const { result: capture } = renderHook(() => useCaptureMediaAction(client));
  render(<MediaServerSetting client={client} />);
  const disconnect = await screen.findByRole("button", { name: "Disconnect" });
  const queued = capture.current();
  fireEvent.click(disconnect);

  const tryAgain = () => within(screen.getByRole("alert")).getByRole<HTMLButtonElement>("button");
  await waitFor(() => expect(document.querySelector("[data-store-unconfirmed]")).toBeTruthy());
  let accepted: boolean | undefined;
  const reply = queued.acceptReply().then((keep) => { accepted = keep; });
  await act(async () => tryAgain().click());      // still no answer
  const acceptedWhileUnconfirmed = accepted;
  const beforeLocalRefusal = storeReads;
  await act(async () => {
    await expect(client.addMediaSource("example.com")).rejects.toMatchObject({ code: "media_store_changing" });
  });
  expect(storeReads).toBe(beforeLocalRefusal);

  readable = true;
  await act(async () => tryAgain().click());
  await waitFor(() => expect(document.querySelector("[data-store-unconfirmed]")).toBeNull());
  await reply;
  expect(acceptedWhileUnconfirmed).toBeUndefined();
  expect(accepted).toBe(confirmedStore === "team");
  expect(mediaEnabled()).toBe(confirmedStore === "team");
  await client.addMediaSource("example.com");
  expect(saved).toEqual([confirmedStore]);
});

it.each([
  ["a later check", (client: DaemonClient) => syncMediaStore(client)],
  ["a change that is then refused", (client: DaemonClient) => disconnectMediaServer(client).catch(() => undefined)],
])("drops actions taken before the daemon named its store, once it is named by %s", async (_which, name) => {
  let store: string | undefined;      // an older daemon names none, until it is updated
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as { method: string; path: string };
    if (path === "/v1/media/server/session" && method === "DELETE") return { status: 503, body: "{}" };
    return { status: 200, body: JSON.stringify({ available: true, connected: true, enabled: true, store }) };
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const { result: capture } = renderHook(() => useCaptureMediaAction(client));
  const queued = capture.current();
  expect(queued.canWrite()).toBe(true);

  store = "team";
  await act(async () => { await name(client); });
  expect(capture.current().canWrite()).toBe(true);
  expect(await queued.acceptReply()).toBe(false);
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
