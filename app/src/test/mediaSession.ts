import type { FakeDaemon } from "./fakeDaemon";

// The old store handles the first write, but its reply arrives after the session changes.
export function holdMediaWrite(daemon: FakeDaemon, firstPath: string) {
  let written!: () => void;
  let release!: () => void;
  const firstWrite = new Promise<void>((resolve) => { written = resolve; });
  const reply = new Promise<void>((resolve) => { release = resolve; });
  const writes: string[] = [];
  const fetch = daemon.fetch;
  daemon.fetch = async (url, init) => {
    const path = new URL(String(url)).pathname;
    if (path === "/v1/media/server/session" && init?.method === "DELETE") {
      return Response.json({ available: true, connected: false });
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
  return { firstWrite, release, writes };
}
