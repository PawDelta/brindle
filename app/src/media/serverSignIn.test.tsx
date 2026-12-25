import { invoke } from "@tauri-apps/api/core";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { createHash } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../api/client";
import { tauriClient } from "../api/tauri";
import { MEDIA_KEY, mediaEnabled, mediaStoreBlock, mediaStoreChanging, setMediaEnabled, syncMediaEnabled, withMediaSwitchWrite } from "./enabled";
import { heldMediaStore, holdMediaStore } from "./serverClient";
import { disconnectMediaServer, mediaSessionRevision, signInToMedia, signInToMediaServer, syncMediaStore, useCaptureMediaAction } from "./serverSignIn";
import { MediaServerSetting } from "./settings/MediaServerSetting";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
afterEach(() => {
  cleanup();
  localStorage.removeItem(MEDIA_KEY);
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

it("blocks writes when a disconnect's outcome can't be read, until trying again finds the new store", async () => {
  let store = "team";
  let readable = true;
  let storeReads = 0;
  const saved: string[] = [];
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as { method: string; path: string };
    if (path === "/v1/media/server/session") {
      if (method === "DELETE") {
        store = "local";
        readable = false;
        throw new Error("The reply was lost");
      }
      storeReads++;
      if (!readable) throw new Error("The daemon didn't answer");
      return { status: 200, body: JSON.stringify({ available: true, connected: store === "team", store }) };
    }
    if (path.startsWith("/v1/media/sources")) saved.push(new URL(path, "http://daemon.test").searchParams.get("_media_store")!);
    return { status: 200, body: JSON.stringify({ available: true, enabled: store === "team" }) };
  });
  const client = tauriClient();
  holdMediaStore(client, undefined);
  await syncMediaEnabled(client);
  expect(mediaEnabled()).toBe(true);
  const { result: capture } = renderHook(() => useCaptureMediaAction(client));
  render(<MediaServerSetting client={client} />);
  const disconnect = await screen.findByRole("button", { name: "Disconnect" });
  const queued = capture.current();
  fireEvent.click(disconnect);

  const tryAgain = () => within(screen.getByRole("alert")).getByRole<HTMLButtonElement>("button");
  await waitFor(() => expect(document.querySelector("[data-store-unconfirmed]")).toBeTruthy());
  await act(async () => tryAgain().click());      // still no answer
  const beforeLocalRefusal = storeReads;
  await act(async () => {
    await expect(client.addMediaSource("example.com")).rejects.toMatchObject({ code: "media_store_changing" });
  });
  expect(storeReads).toBe(beforeLocalRefusal);

  readable = true;
  await act(async () => tryAgain().click());
  await waitFor(() => expect(document.querySelector("[data-store-unconfirmed]")).toBeNull());
  expect(await queued.acceptReply()).toBe(false);
  expect(mediaEnabled()).toBe(false);
  await client.addMediaSource("example.com");
  expect(saved).toEqual(["local"]);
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
  holdMediaStore(client, undefined);
  await syncMediaStore(client);
  const { result: capture } = renderHook(() => useCaptureMediaAction(client));
  const queued = capture.current();
  expect(queued.canWrite()).toBe(true);

  store = "team";
  await act(async () => { await name(client); });
  expect(capture.current().canWrite()).toBe(true);
  expect(await queued.acceptReply()).toBe(false);
});

it("publishes the replacement store and its switch when the connection change's switch write is refused", async () => {
  let store = "local";
  let churn = false;
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as { method: string; path: string };
    if (path === "/v1/media/server/session") {
      if (method === "POST") store = "team";
      return { status: 200, body: JSON.stringify({ available: true, connected: store !== "local", store }) };
    }
    if (method === "PUT") {
      store = "replacement";
      return { status: 409, body: JSON.stringify({ error: { code: "media_store_changing" } }) };
    }
    const enabled = store === "replacement" && !churn;
    if (churn && store === "replacement") store = "another";
    return { status: 200, body: JSON.stringify({ available: true, enabled }) };
  });
  const client = tauriClient();
  holdMediaStore(client, undefined);
  try {
    const published = vi.fn(() => ({ store: heldMediaStore(client), enabled: mediaEnabled(), gated: mediaStoreChanging(client) }));
    const connect = () => withMediaSwitchWrite(client, () => client.exchangeMediaSession("code", "verifier"), {
      intent: () => true, onConfirmed: published,
    });
    const { result } = await connect();
    expect(result).toMatchObject({ store: "replacement" });
    expect(published.mock.results.map(({ value }) => value)).toEqual([{ store: "replacement", enabled: true, gated: true }]);
    expect(mediaStoreChanging(client)).toBe(false);

    churn = true;
    await expect(connect()).rejects.toMatchObject({ code: "media_store_changing" });
    expect(published).toHaveBeenCalledOnce();
    expect(heldMediaStore(client)).toBe("replacement");
    await syncMediaEnabled(client);
    expect(mediaEnabled()).toBe(true);
    expect(mediaStoreBlock(client)).toBeTruthy();
    expect(mediaStoreChanging(client)).toBe(true);
  } finally {
    holdMediaStore(client, undefined);
  }
});

it.each(["refused PUT", "replacement verification"])("applies a newer switch intent to the replacement store during %s", async (pause) => {
  const client = tauriClient();
  holdMediaStore(client, "local");
  let store = "local";
  let enabled = false;
  let replacementReads = 0;
  let reachedPause!: () => void;
  const paused = new Promise<void>((resolve) => { reachedPause = resolve; });
  let releasePause!: () => void;
  const gate = new Promise<void>((resolve) => { releasePause = resolve; });
  let savedStore: string | undefined;
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path, body } = args as { method: string; path: string; body: string };
    const url = new URL(path, "http://daemon.test");
    if (url.pathname === "/v1/media/server/session") {
      if (method === "POST") {
        store = "team";
      } else if (pause === "replacement verification") {
        if (++replacementReads === 1) store = "team";
        if (replacementReads === 2) {
          reachedPause();
          await gate;
        }
      }
      return { status: 200, body: JSON.stringify({ available: true, connected: true, store }) };
    }
    if (method === "PUT") {
      const requested = (JSON.parse(body) as { enabled: boolean }).enabled;
      if (requested) {
        if (pause === "refused PUT") {
          reachedPause();
          await gate;
        }
        store = "replacement";
        enabled = true;
      }
      if (url.searchParams.get("_media_store") !== store) {
        return { status: 409, body: JSON.stringify({ error: { code: "media_store_changing" } }) };
      }
      savedStore = store;
      enabled = requested;
    }
    return { status: 200, body: JSON.stringify({ available: true, enabled }) };
  });
  const connect = withMediaSwitchWrite(client, () => client.exchangeMediaSession("code", "verifier"), {
    intent: () => true, onConfirmed: () => undefined,
  });
  try {
    await paused;
    let flipped!: Promise<unknown>;
    await act(async () => {
      flipped = setMediaEnabled(false, client).catch((error: unknown) => error);
    });
    releasePause();
    const reconciled = pause === "refused PUT" ? "replacement" : "team";
    expect((await connect).result).toMatchObject({ store: reconciled });
    expect(await flipped).toBe(true);
    expect(savedStore).toBe(reconciled);
    expect(mediaEnabled()).toBe(false);
  } finally {
    releasePause();
    await connect;
    holdMediaStore(client, undefined);
  }
});

it("leaves the checked store in place if sign-in is cancelled while waiting for the store check", async () => {
  const client = tauriClient();
  holdMediaStore(client, undefined);
  let opened: URL;
  let store = "local";
  let releaseCheck!: () => void;
  const heldCheck = new Promise<void>((resolve) => { releaseCheck = resolve; });
  let browserFinished!: () => void;
  const answered = new Promise<void>((resolve) => { browserFinished = resolve; });
  let check: Promise<void> | undefined;
  vi.mocked(invoke).mockImplementation(async (command, args) => {
    if (command === "oauth_listen") return 5199;
    if (command === "open_url") {
      opened = new URL((args as { url: string }).url);
      return;
    }
    if (command === "oauth_wait") {
      const redirect = new URL(opened.searchParams.get("redirect_uri")!);
      redirect.searchParams.set("code", "code-from-browser");
      return redirect.search.slice(1);
    }
    if (command === "oauth_cancel") {
      check = syncMediaStore(client);
      browserFinished();
      return;
    }
    const { method, path } = args as { method: string; path: string };
    if (path === "/v1/media/server/session") {
      if (method === "POST") store = "team";
      else await heldCheck;
      return { status: 200, body: JSON.stringify({ available: true, connected: store === "team", store }) };
    }
    return { status: 200, body: JSON.stringify({ available: true, enabled: store === "local" }) };
  });
  const controller = new AbortController();
  const onExchange = vi.fn();
  const attempt = signInToMediaServer(client, controller.signal, { onExchange }).catch((error: unknown) => error);
  try {
    await answered;
    expect(mediaStoreChanging(client)).toBe(true);
    controller.abort();
    releaseCheck();
    await check;
    expect(store).toBe("local");
    expect(await attempt).toMatchObject({ name: "AbortError" });
    expect(onExchange).not.toHaveBeenCalled();
    expect(heldMediaStore(client)).toBe("local");
    expect(mediaEnabled()).toBe(true);
    expect(mediaSessionRevision(client)).toBe(1);
    expect(mediaStoreChanging(client)).toBe(false);
  } finally {
    releaseCheck();
    await attempt;
    holdMediaStore(client, undefined);
  }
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
