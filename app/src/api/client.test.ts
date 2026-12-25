import { describe, expect, it, vi } from "vitest";
import { reportFunnelStep, type FunnelStep } from "./activePing";
import { DaemonClient, DaemonError, UNOWNED } from "./client";
import { logDebug, setDebugLogging, watchDebug } from "./debug";
import type { SessionDTO } from "./schema";
import { createAppStore } from "../store/store";
import { startSync } from "../store/sync";
import { BASE_URL, FakeDaemon, flush, freshProviders } from "../test/fakeDaemon";
import { REPO, root, worker } from "../test/fixtures";
import takeRequest from "../../../tests/fixtures/plan_ownership/local/take.request.json";
import assignRequest from "../../../tests/fixtures/plan_ownership/local/assign.request.json";
import buildRequest from "../../../tests/fixtures/plan_ownership/local/build.request.json";
import releaseRequest from "../../../tests/fixtures/plan_ownership/local/release.request.json";
import adminReleaseRequest from "../../../tests/fixtures/plan_ownership/local/admin-release.request.json";
import takeReply from "../../../tests/fixtures/plan_ownership/local/take.reply.json";
import takeTaken from "../../../tests/fixtures/plan_ownership/local/take.taken.json";
import releaseUnpushed from "../../../tests/fixtures/plan_ownership/local/release.unpushed.json";
import assignConflict from "../../../tests/fixtures/plan_ownership/local/assign.conflict.json";

describe("DaemonClient", () => {
  it("asks for a comparison baseline only when one is named", async () => {
    const asked: string[] = [];
    const client = new DaemonClient({ baseUrl: BASE_URL, token: "t", fetch: async (input) => {
      const url = new URL(String(input));
      asked.push(url.pathname + url.search);
      return new Response("{}");
    } });
    await client.planRevisionChanges("p1", 4);
    await client.planRevisionChanges("p1", 4, 1);
    await client.sharedDesignRevisionChanges("d1", 4, "/r");
    await client.sharedDesignRevisionChanges("d1", 4, undefined, 1);
    expect(asked).toEqual([
      "/v1/plans/p1/revisions/4/changes", "/v1/plans/p1/revisions/4/changes?against=1",
      "/v1/shared-designs/d1/revisions/4/changes?repo=%2Fr", "/v1/shared-designs/d1/revisions/4/changes?against=1",
    ]);
    // Refused here, not sent: a null would be left out of the query and compare with the default.
    for (const against of [null, 0, -1, NaN, 2 ** 53] as number[]) {
      await expect(client.planRevisionChanges("p1", 4, against), String(against)).rejects.toMatchObject({ code: "invalid", status: 400 });
      await expect(client.sharedDesignRevisionChanges("d1", 4, undefined, against), String(against)).rejects.toMatchObject({ code: "invalid", status: 400 });
    }
    expect(asked).toHaveLength(4);
  });

  it("sends app debug logs after a late staff grant and stops when switched off", async () => {
    const daemon = new FakeDaemon({ debug: { staff: false, enabled: false } });
    let finishPut!: () => void;
    let pendingPut = new Promise<void>((resolve) => { finishPut = resolve; });
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: daemon.token,
      fetch: async (input, init) => {
        if (init?.method === "PUT" && new URL(String(input)).pathname === "/v1/debug") {
          await pendingPut;
        }
        return daemon.fetch(input, init);
      },
    });
    const sync = startSync({ client, store: createAppStore(), connect: daemon.connect });
    const sent = () => daemon.requests.filter((request) => request.path === "/debug/log").length;
    try {
      watchDebug(client);
      await flush();
      logDebug("pty_view", "info", "before staff check");
      expect(sent()).toBe(0);

      daemon.data.debug = { staff: true, enabled: true };
      const grant = { type: "liveness" as const, agents: {}, gone: [], debug_enabled: true };
      daemon.send(grant);
      await Promise.resolve();
      logDebug("pty_view", "info", "after staff check");
      expect(daemon.data.debugLog).toHaveLength(1);

      const switchedOff = setDebugLogging(client, false);
      logDebug("pty_view", "info", "while switch off is saving");
      daemon.send({ ...grant, debug_enabled: false });
      await Promise.resolve();
      daemon.send(grant);
      await Promise.resolve();
      logDebug("pty_view", "info", "after liveness changes while switch off is saving");
      const sentWhileSaving = sent();
      finishPut();
      await switchedOff;
      expect(sentWhileSaving).toBe(1);
      daemon.send(grant);
      await Promise.resolve();
      logDebug("pty_view", "info", "after switch off");
      expect(sent()).toBe(1);

      daemon.send({ ...grant, debug_enabled: false });
      await Promise.resolve();
      daemon.data.debug = { staff: true, enabled: true };
      daemon.send(grant);
      await Promise.resolve();
      logDebug("pty_view", "info", "after logging is enabled elsewhere");
      expect(daemon.data.debugLog).toHaveLength(2);

      pendingPut = new Promise<void>((resolve) => { finishPut = resolve; });
      const switchedOffAgain = setDebugLogging(client, false);
      daemon.send({ ...grant, debug_enabled: false });
      await Promise.resolve();
      finishPut();
      await switchedOffAgain;

      daemon.data.debug = { staff: true, enabled: true };
      daemon.send(grant);
      await Promise.resolve();
      logDebug("pty_view", "info", "after an off confirmation arrived before the PUT reply");
      expect(daemon.data.debugLog).toHaveLength(3);
    } finally {
      sync.stop();
    }
  });

  it("posts each milestone name once for simultaneous reports of the same step", async () => {
    const steps: FunnelStep[] = ["opened", "sign_in_shown", "signed_in", "first_session"];
    const attempts: FunnelStep[] = [];
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: "test",
      fetch: async (input, init) => {
        if (new URL(String(input)).pathname !== "/v1/active-ping/funnel" || init?.method !== "POST") {
          return new Response(null, { status: 404 });
        }
        const { step } = JSON.parse(String(init.body)) as { step: FunnelStep };
        attempts.push(step);
        return Response.json({ recorded: true });
      },
    });
    await Promise.all(steps.flatMap((step) => [reportFunnelStep(client, step), reportFunnelStep(client, step)]));
    expect(attempts).toEqual(steps);
  });

  it("reports a first session when the daemon starts one instead of opening an existing session", async () => {
    let existing = true;
    const steps: FunnelStep[] = [];
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: "test",
      fetch: async (input, init) => {
        const path = new URL(String(input)).pathname;
        if (path === "/v1/sessions") return Response.json(existing ? { opened: root } : { ...root, notes: [] });
        if (path === "/v1/active-ping/funnel") {
          steps.push(JSON.parse(String(init?.body)).step);
          return Response.json({ recorded: true });
        }
        return new Response(null, { status: 404 });
      },
    });
    await client.startSession({ repo: REPO });
    expect(steps).toEqual([]);
    existing = false;
    await client.startSession({ repo: REPO });
    expect(steps).toEqual(["first_session"]);
  });

  it.each([
    ["take", (c: DaemonClient) => c.takePlan("doc_plan1"), takeRequest],
    ["assign", (c: DaemonClient) => c.assignPlan("doc_plan1", "u_jon", { expectedOwner: "u_priya" }), assignRequest],
    ["build", (c: DaemonClient) => c.buildFromBoard("doc_plan1", 3), buildRequest],
    ["release", (c: DaemonClient) => c.releasePlan("doc_plan1", { note: "w3 is half done on its branch, pushed.", stopWorkers: true, expectedOwner: "u_priya" }), releaseRequest],
    ["admin-release", (c: DaemonClient) => c.adminReleasePlan("doc_plan1", "Sam has left the team.", UNOWNED), adminReleaseRequest],
    // An assign answering a 409 "unpushed": `push: false` is sent, not dropped as absent.
    ["assign of a build held here", (c: DaemonClient) => c.assignPlan("doc_plan1", "u_jon", { stopWorkers: true, push: false }),
      { method: "POST", path: "/v1/library/designs/doc_plan1/ownership/assign", body: { to: "u_jon", stop_workers: true, push: false } }],
    // A release answering a 409 "release_running" the person takes over: the record's token goes with it.
    ["release taking over an earlier one", (c: DaemonClient) => c.releasePlan("doc_plan1", { takeOver: "tok_1" }),
      { method: "POST", path: "/v1/library/designs/doc_plan1/ownership/release", body: { take_over: "tok_1" } }],
  ])("plan ownership %s sends the contract's request", async (_route, call, request) => {
    const sent: { method?: string; path: string; body: unknown }[] = [];
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: "t",
      fetch: async (input, init) => {
        sent.push({ method: init?.method, path: new URL(String(input)).pathname, body: JSON.parse(String(init?.body)) });
        return Response.json(takeReply.body);
      },
    });
    await call(client);
    expect(sent).toEqual([request]);
  });

  it.each([
    ["who holds the plan", takeTaken, (e: DaemonError) => [e.code, e.holder], ["taken", { id: "u_sam", name: "Sam" }]],
    ["the workers whose merge isn't pushed", releaseUnpushed, (e: DaemonError) => [e.code, e.workers], ["unpushed", ["w2"]]],
    ["the plan's block now, when it changed hands", assignConflict, (e: DaemonError) => [e.code, e.ownership?.owner?.id], ["conflict", "u_jon"]],
    ["the record of an earlier release it can't tell has ended", { status: 409, body: { error: { code: "release_running", message: "held", take_over: "tok_1" } } },
      (e: DaemonError) => [e.code, e.takeOver], ["release_running", "tok_1"]],
  ] as const)("a plan ownership refusal keeps its code and %s", async (_what, fixture, read, expected) => {
    const client = new DaemonClient({ baseUrl: BASE_URL, token: "t", fetch: async () => Response.json(fixture.body, { status: fixture.status }) });
    const refused = await client.takePlan("doc_plan1").catch((e: unknown) => e);
    expect(refused).toBeInstanceOf(DaemonError);
    expect(read(refused as DaemonError)).toEqual(expected);
  });

  it("sends the token and the repo, and returns the route's JSON", async () => {
    const daemon = new FakeDaemon({ workspaces: [root, worker, { ...root, id: "other", path: "/elsewhere" }] });
    const snapshot = await daemon.client().snapshot(REPO);
    expect(snapshot.map((ws) => ws.id)).toEqual(["proj", "proj/feat-ls"]);
    expect(daemon.requests).toEqual([{ method: "GET", path: "/snapshot", query: { repo: REPO } }]);
  });

  it.each([
    ["a wrong token", (d: FakeDaemon) => d.client("nope").meta(), "unauthorized", 401],
    ["an engine error", (d: FakeDaemon) => d.client().agent("ghost"), "not_found", 404],
    ["a missing required query", (d: FakeDaemon) => d.client().sessions(""), "invalid", 400],
    [
      "no daemon",
      () => new DaemonClient({ baseUrl: BASE_URL, token: "t", fetch: () => Promise.reject(new TypeError("refused")) }).meta(),
      "unreachable",
      0,
    ],
  ])("throws a DaemonError for %s", async (_case, call, code, status) => {
    const err = await call(new FakeDaemon()).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DaemonError);
    expect(err).toMatchObject({ code, status });
  });

  it.each([
    ["the routing's supervisor choice", { routingConfig: { user: { supervisor: "chat-codex" }, repo: {}, local: {} } }, null],
    ["the remembered pick", { supervisorPick: "codex" }, null],
    // Set in the local scope: the choice lands in the user's file, its fallbacks in the local one, and
    // OpenCode isn't installed, so its Codex fallback is the one that runs.
    ["a fallback set in another scope than its choice", {}, { model: "chat-opencode", fallbacks: ["chat-codex"] }],
  ])("starts a provider-less session on %s over Claude when both are usable", async (_case, data, supervisor) => {
    const both = freshProviders({ claude: { path: "/bin/claude", version: "2" }, codex: { path: "/bin/codex", version: "1" } });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [{ ...root, agents: [] }],
      providers: both,
      routingProfiles: [
        { name: "chat-codex", provider: "codex", model: "gpt-x", cost_tier: "medium", installed: true, signed_in: true },
        { name: "chat-opencode", provider: "opencode", model: "oc-x", cost_tier: "medium", installed: false, signed_in: false },
      ],
      ...data,
    });
    if (supervisor) await daemon.client().putRouting({ repo: REPO, scope: "local", kinds: { supervisor } });
    const usable = await (await daemon.fetch(`${BASE_URL}/v1/providers/usable?repo=${encodeURIComponent(REPO)}`, { headers: { authorization: `Bearer ${daemon.token}` } })).json();
    expect(usable).toEqual({ usable: ["codex", "claude"], default: "codex" });
    await daemon.client().startSession({ repo: REPO });
    expect(daemon.data.workspaces.flatMap((ws) => ws.agents ?? []).map((a) => a.provider)).toEqual(["codex"]);
  });

  it("tells the engine each new session's own click, however overlapping starts' conflicts settle", async () => {
    const OTHER = "/home/u/other";
    const running = (id: string, workspace_id: string): SessionDTO =>
      ({ id, workspace_id, profile: "supervisor", status: "idle", mode: "interactive", created_at: 1, goal: null });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }],
      sessions: [running("sup1", "proj"), running("sup2", "other")],
      workspaces: [{ ...root, agents: [] }, { ...root, id: "other", path: OTHER, agents: [] }],
    });
    const client = daemon.client();
    // Two starts met conflicts at once (clicked at 1 and at 2); their answers come in the other order.
    const conflicted = (repo: string, clicked: number) => client.startSession({ repo }, { clicked }).then(
      () => { throw new Error("expected a conflict"); },
      (e: DaemonError) => e.conflict!.sessions[0].id);
    const [inProj, inOther] = await Promise.all([conflicted(REPO, 1), conflicted(OTHER, 2)]);
    const second = await client.startSession({ repo: OTHER, choice: "n", session_id: inOther }, { clicked: 2 });
    const first = await client.startSession({ repo: REPO, choice: "n", session_id: inProj }, { clicked: 1 });
    if ("opened" in first || "opened" in second) throw new Error("expected new sessions");
    client.sessionAttached(first.id);
    client.sessionAttached(second.id);
    const words = () => daemon.requests.filter((r) => r.path === "/sessions/attached").map((r) => r.body);
    await vi.waitFor(() => expect(words()).toHaveLength(2));
    expect(words()).toEqual([
      { root: first.id, at: expect.any(Number), clicked: 1 },
      { root: second.id, at: expect.any(Number), clicked: 2 },
    ]);
  });

  it("addresses a workspace whose id has a slash", async () => {
    const diff = await new FakeDaemon({ workspaces: [worker] }).client().diff("proj/feat-ls");
    expect(diff).toMatchObject({ workspace_id: "proj/feat-ls", base: "main" });
  });

  it("builds the events URL with since and repo but never the token", () => {
    const url = new URL(new DaemonClient({ baseUrl: `${BASE_URL}/`, token: "secret" }).eventsUrl(42, REPO));
    expect(`${url.protocol}//${url.host}${url.pathname}`).toBe("ws://127.0.0.1:47321/v1/events");
    expect(Object.fromEntries(url.searchParams)).toEqual({ since: "42", repo: REPO });
    expect(url.toString()).not.toContain("secret");
  });
});
