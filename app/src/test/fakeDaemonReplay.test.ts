import { expect, it } from "vitest";
import { BASE_URL, FakeDaemon, TOKEN } from "./fakeDaemon";
import type { RoutingRule } from "../api/schema";

const headers = { authorization: `Bearer ${TOKEN}` };
const path = "/v1/routing/rules/medium";
const doctorPath = "/v1/agents/doctor?repo=demo";
const rule = { if_busy: "dev.gpt-sol", always: "dev.claude-sonnet" } satisfies RoutingRule;

it("serves the selected preview and replays a recording in order", async () => {
  const daemon = new FakeDaemon();
  await daemon.loadScenario("unavailable-reviewer");
  const get = (path: string) => daemon.fetch(BASE_URL + path, { headers });
  const routing = await (await get("/v1/routing?repo=demo")).json();
  const doctor = await (await get(doctorPath)).json();
  expect(doctor.findings[0].fallback.reviewer).toBe(routing.sizes.reviewer.pick);

  await daemon.replayTranscript("set-medium-preference");
  const saved = await daemon.fetch(BASE_URL + path, {
    method: "PUT", headers, body: JSON.stringify({ repo: "demo", rule }),
  });
  expect(saved.status).toBe(200);
  expect(await saved.json()).toEqual({ previous: null });
  expect(await (await get(doctorPath)).json()).toEqual({ findings: [] });
  daemon.assertReplayComplete();
  await expect(get(doctorPath)).rejects.toThrow(/end of transcript.*actual:.*agents\/doctor/);
});

it("closes the upgrade scenario's notice on dismiss and brings it back on Undo", async () => {
  const daemon = new FakeDaemon();
  await daemon.loadScenario("upgrade");
  const client = daemon.client();
  expect((await client.routing("demo", { scope: "user" })).migration).toBeTruthy();
  await client.dismissRoutingMigration();
  expect((await client.routing("demo", { scope: "user" })).migration).toBeNull();
  await client.dismissRoutingMigration(false);
  expect((await client.routing("demo", { scope: "user" })).migration).toBeTruthy();
});

it("reports the expected and actual requests without consuming a mismatched step", async () => {
  const daemon = new FakeDaemon();
  await daemon.replayTranscript("set-medium-preference");
  await expect(daemon.fetch(BASE_URL + doctorPath, { headers }))
    .rejects.toThrow(/rules\/medium.*actual:.*agents\/doctor/);
  await expect(daemon.fetch(BASE_URL + path, { method: "PUT", headers, body: '{"avoid":42}' }))
    .rejects.toThrow(/dev\.claude-sonnet.*actual:.*"avoid":42/);
  expect(() => daemon.assertReplayComplete()).toThrow(path);
  const invalid = { repo: "demo", rule: { avoid: 42 } };
  await daemon.replayTranscript([{ request: { method: "PUT", path, body: invalid }, reply: { status: 200, body: {} } }]);
  await expect(daemon.fetch(BASE_URL + path, { method: "PUT", headers, body: JSON.stringify(invalid) }))
    .rejects.toThrow(/"avoid":42.*actual:.*"avoid":42/);
  expect(() => daemon.assertReplayComplete()).toThrow(path);
});
