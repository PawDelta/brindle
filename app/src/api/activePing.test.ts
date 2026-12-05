import { createHash, webcrypto } from "node:crypto";
import { expect, it, vi } from "vitest";
import { BASE_URL, FakeDaemon } from "../test/fakeDaemon";
import { REPO } from "../test/fixtures";
import { noteDesktopPrompt, sendActivePingOnUse } from "./activePing";
import { DaemonClient } from "./client";

it("reports the desktop draft fingerprint without sending the draft text", async () => {
  const received: unknown[] = [];
  const client = new DaemonClient({
    baseUrl: BASE_URL, token: "test",
    fetch: async (input, init) => {
      received.push({ path: new URL(String(input)).pathname, body: JSON.parse(String(init?.body)) });
      return Response.json({ ok: true });
    },
  });
  vi.stubGlobal("crypto", webcrypto);
  try {
    await noteDesktopPrompt(client, "agent", "%1", "inspect\r\nlogs", 10);
  } finally {
    vi.unstubAllGlobals();
  }
  expect(received).toEqual([{ path: "/v1/active-ping/prompt", body: {
    agent: "agent", pane: "%1", digest: createHash("sha256").update("inspect\nlogs").digest("hex"), expires_at: 10,
  } }]);
});

it.each([
  ["starting a session", (client: DaemonClient) => client.startSession({ repo: REPO })],
  ["starting a demo", (client: DaemonClient) => client.startDemo()],
] as const)("asks for a daily ping when %s", async (_action, use) => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });

  await use(daemon.client());

  expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/active-ping/send")).toHaveLength(1);
});

it("forwards action terminal input without asking for a daily ping", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
  const client = daemon.client();
  const { terminal } = await client.openShell(REPO);
  await client.terminalInput(terminal, "pwd");

  expect(daemon.inputs).toEqual([{ terminal, text: "pwd" }]);
  expect(daemon.requests.some((r) => r.path === "/active-ping/send")).toBe(false);
});

it("allows a new daily ping at local midnight within the same UTC day", async () => {
  let pings = 0;
  const client = new DaemonClient({
    baseUrl: BASE_URL,
    token: "test",
    fetch: async (input, init) => {
      if (new URL(String(input)).pathname !== "/v1/active-ping/send" || init?.method !== "POST") {
        return new Response(null, { status: 404 });
      }
      pings++;
      return Response.json({ ok: true });
    },
  });
  vi.stubEnv("TZ", "Etc/GMT+5");
  vi.useFakeTimers({ toFake: ["Date"] });
  try {
    vi.setSystemTime(new Date("2026-12-05T04:59:00Z"));
    expect(new Date().getDate()).toBe(4);
    await sendActivePingOnUse(client);
    await sendActivePingOnUse(client);
    expect(pings).toBe(1);

    vi.setSystemTime(new Date("2026-12-05T05:01:00Z"));
    await sendActivePingOnUse(client);
    expect(pings).toBe(2);
  } finally {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  }
});
