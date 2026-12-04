import { expect, it, vi } from "vitest";
import { BASE_URL, FakeDaemon } from "../test/fakeDaemon";
import { REPO } from "../test/fixtures";
import { sendActivePingOnUse } from "./activePing";
import { DaemonClient } from "./client";

it.each([
  ["starting a session", (client: DaemonClient) => client.startSession({ repo: REPO })],
  ["starting a demo", (client: DaemonClient) => client.startDemo()],
  ["sending terminal input", async (client: DaemonClient) => {
    const { terminal } = await client.openShell(REPO);
    await client.terminalInput(terminal, "pwd");
  }],
] as const)("asks for a daily ping when %s", async (_action, use) => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });

  await use(daemon.client());

  expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/active-ping/send")).toHaveLength(1);
});

it("allows a new daily ping after UTC midnight while the app stays open", async () => {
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
  vi.useFakeTimers({ toFake: ["Date"] });
  try {
    vi.setSystemTime(new Date("2026-12-04T23:59:00Z"));
    await sendActivePingOnUse(client);
    await sendActivePingOnUse(client);
    expect(pings).toBe(1);

    vi.setSystemTime(new Date("2026-12-05T00:01:00Z"));
    await sendActivePingOnUse(client);
    expect(pings).toBe(2);
  } finally {
    vi.useRealTimers();
  }
});
