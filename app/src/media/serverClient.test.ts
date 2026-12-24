import { invoke } from "@tauri-apps/api/core";
import { expect, it, vi } from "vitest";
import { tauriClient } from "../api/tauri";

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
