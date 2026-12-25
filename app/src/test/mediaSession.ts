import { act } from "@testing-library/react";
import type { DaemonClient } from "../api/client";
import { holdMediaStore } from "../media/serverClient";
import { disconnectMediaServer } from "../media/serverSignIn";
import type { FakeDaemon } from "./fakeDaemon";

/* What the disconnect does: succeeds (false), is refused (true), or commits but its reply never arrives ("lost"). */
export type DisconnectFails = boolean | "lost";

// The store handles the first write before the test lets the reply reach the app.
export function holdMediaWrite(daemon: FakeDaemon, firstPath: string, disconnectFails: DisconnectFails = false) {
  let written!: () => void;
  let release!: () => void;
  const firstWrite = new Promise<void>((resolve) => { written = resolve; });
  const reply = new Promise<void>((resolve) => { release = resolve; });
  let disconnectReply: Promise<Response> | undefined;
  let store = "team";
  holdMediaStore(daemon.client(), store);      // the app confirms its store as it opens, before any screen can write
  const session = () => Response.json({ available: true, connected: store === "team", store, enabled: daemon.mediaOn });
  const disconnected = () => {
    store = "local";
    return session();
  };
  const writes: string[] = [];
  const fetch = daemon.fetch;
  daemon.fetch = async (url, init) => {
    const path = new URL(String(url)).pathname;
    if (path === "/v1/media/server/session") {
      return init?.method === "DELETE" ? disconnectReply ?? disconnected() : session();
    }
    if (init?.method && init.method !== "GET" && path.startsWith("/v1/media/") && path !== "/v1/media/switch") {
      writes.push(path);
      if (writes.length === 1 && path === firstPath) {
        const result = await fetch(url, init);
        written();
        await reply;
        return result;
      }
    }
    return fetch(url, init);
  };
  async function disconnectAroundReply(client: DaemonClient) {
    let finishDisconnect!: (response: Response) => void;
    let loseReply!: (error: Error) => void;
    disconnectReply = new Promise<Response>((resolve, reject) => { finishDisconnect = resolve; loseReply = reject; });
    let done!: Promise<boolean>;
    const before = writes.length;
    await act(async () => { done = disconnectMediaServer(client).then(() => true, () => false); });
    await act(async () => release());
    const during = writes.length;
    await act(async () => {
      if (disconnectFails === "lost") {
        disconnected();
        loseReply(new TypeError("Failed to fetch"));
      } else {
        finishDisconnect(disconnectFails
          ? Response.json({ code: "unavailable", message: "Disconnect failed" }, { status: 503 })
          : disconnected());
      }
      if (await done === disconnectFails) throw new Error("Unexpected disconnect result");
    });
    if (during !== before) throw new Error("A follow-up write started while disconnect was pending");
  }
  return { firstWrite, release, writes, disconnectAroundReply };
}
