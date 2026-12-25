import { invoke } from "@tauri-apps/api/core";
import { expect, it, vi } from "vitest";
import { tauriClient } from "../api/tauri";
import { withMediaSwitchWrite } from "./enabled";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

it("gets connected team data through the daemon and uses local Media when disconnected", async () => {
  const local = {
    "/v1/media/today": { posts: [{ id: "local-post" }] },
    "/v1/media/review": { stories: [{ id: "local-story" }] },
  };
  const team = {
    "/v1/media/today": { posts: [{ id: "team-post" }] },
    "/v1/media/review": { stories: [{ id: "team-story" }] },
  };
  let connected = false;
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const url = new URL((args as { path: string }).path, "http://daemon.test");
    const desktopMedia = url.searchParams.get("_media_source") === "server-if-connected";
    const data = connected && desktopMedia ? team : local;
    return { status: 200, body: JSON.stringify(data[url.pathname as keyof typeof data]) };
  });
  const client = tauriClient();

  expect((await client.mediaToday()).posts).toEqual(local["/v1/media/today"].posts);
  expect((await client.mediaReview()).stories).toEqual(local["/v1/media/review"].stories);
  connected = true;
  expect((await client.mediaToday()).posts).toEqual(team["/v1/media/today"].posts);
  expect((await client.mediaReview()).stories).toEqual(team["/v1/media/review"].stories);
  connected = false;
  expect((await client.mediaReview()).stories).toEqual(local["/v1/media/review"].stories);
});

it("saves a write in neither store when the session changes before the daemon routes it", async () => {
  let store = "local";
  let exchanges = 0;
  let storeReads = 0;
  const saved: string[] = [];
  let arrive!: () => void;
  const transport = new Promise<void>((resolve) => { arrive = resolve; });
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as { method: string; path: string };
    const url = new URL(path, "http://daemon.test");
    const reply = (data: unknown, status = 200) => ({ status, body: JSON.stringify(data) });
    if (url.pathname === "/v1/media/switch") return reply({ enabled: true, available: true });
    if (url.pathname === "/v1/media/server/session") {
      if (method === "POST") store = `team-${++exchanges}`;
      else storeReads++;
      return reply({ available: true, connected: store !== "local", store });
    }
    await transport;
    // The daemon's own rule: a write that names a store reaches only that store.
    const expected = url.searchParams.get("_media_store");
    if (expected !== null && expected !== store) {
      return reply({ error: { code: "media_store_changing", message: "The Media store changed." } }, 409);
    }
    saved.push(store);
    return reply({});
  });
  const client = tauriClient();
  const connect = () => withMediaSwitchWrite(client, () => client.exchangeMediaSession("code", "verifier"), {
    onConfirmed: () => undefined,
  });

  await connect();
  const write = client.addMediaSource("example.com").catch((error: unknown) => error);
  await connect();
  const readsAfterConnect = storeReads;
  arrive();
  expect(await write).toMatchObject({ code: "media_store_changing" });
  expect(storeReads).toBe(readsAfterConnect);
  expect(saved).toEqual([]);
});
