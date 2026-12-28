import { describe, expect, it, onTestFinished, vi } from "vitest";
import { createAppStore } from "./store";
import { startSync } from "./sync";
import { watchInbox } from "../screens/Inbox/notify";
import { BASE_URL, FakeDaemon, flush, gatedConnect } from "../test/fakeDaemon";
import { question, waiting, REPO, root, worker } from "../test/fixtures";
import { DaemonClient, DaemonError } from "../api/client";

function setup() {
  const daemon = new FakeDaemon({ workspaces: [root, worker], inbox: [question] });
  const store = createAppStore();
  const client = new DaemonClient({ baseUrl: BASE_URL, token: daemon.token, fetch: (input, init) => daemon.fetch(input, init) });
  const sync = startSync({ client, store, repo: REPO, connect: daemon.connect, backoff: () => 0 });
  onTestFinished(() => sync.stop());
  const snapshots = () => daemon.requests.filter((r) => r.path === "/snapshot").length;
  return { daemon, client, store, sync, snapshots };
}

describe("startSync", () => {
  const conversations = [{ conv: "c_general" }];
  const original = { on: true, org: "o_acme", me: { sub: "u_me", notify: "all" }, conversations } as const;
  const other = { ...original, me: { sub: "u_other", notify: "all" } } as const;
  const signedOut = { on: false, why_off: "signed_out" };
  const account = { signed_in: true, subject: original.me.sub, org_id: original.org };
  const remote = { kind: "shared_doc_comment", doc: "ad_7", reason: "Comment", excerpt: "private excerpt" };
  const approval = { kind: "waiting_approval", reason: "Approval requested", doc: "ad_8",
    waiting_approval: { plan: "v_8", version: 1, waiting_on: [{ sub: "u_other" }], approved_by: [] } };
  const mention = {
    kind: "chat_mention", reason: "Mention", inbox_group: "from_team", read: false, item_key: "chat:c_general:4",
    excerpt: "private excerpt", chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", seq: 4 },
  } as const;

  it("seeds chat silently on the first owned Inbox read while announcing new non-chat rows", async () => {
    const daemon = new FakeDaemon({ workspaces: [root, worker], inbox: [mention] });
    const store = createAppStore();
    const bodies: string[] = [];
    let badge = 0;
    onTestFinished(watchInbox(store, { notify: (_, body) => bodies.push(body), count: (n) => { badge = n; } }));
    const sync = startSync({ client: daemon.client(), store, connect: daemon.connect });
    onTestFinished(() => sync.stop());
    await flush();
    await sync.idle();
    expect(store.getState()).toMatchObject({ synced: true, inbox: [] });

    daemon.data.inbox = [mention, waiting];
    store.dispatch({ type: "chat_state", state: original });
    await sync.idle();
    expect(badge).toBe(2);
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).not.toContain(mention.excerpt);

    const key = "chat:c_general:5";
    daemon.data.inbox = [mention, waiting, { ...mention, item_key: key, excerpt: "fresh mention", chat: { ...mention.chat, key, seq: 5 } }];
    await sync.refresh();
    expect(bodies).toHaveLength(2);
    expect(bodies[1]).toContain("fresh mention");
  });

  it("inbox_actor keeps local rows without showing another user's feed before the switch event", async () => {
    const { daemon, store, sync } = setup();
    store.dispatch({ type: "chat_state", state: original });
    await flush();
    await sync.idle();

    daemon.data.chat = { state: other, messages: {}, threads: {}, pending: [], members: {}, people: [] };
    daemon.data.inbox = [waiting, mention];
    await sync.refresh();
    expect(store.getState().inbox).toEqual([waiting]);

    store.dispatch({ type: "chat_state", state: other });
    await sync.idle();
    expect(store.getState().inbox).toEqual([waiting, mention]);
  });

  it.each([
    ["sign-out", original, signedOut],
    ["same-org switch", original, other],
    ["rejoin", original, original],
    ["initial sign-out", null, signedOut],
    ["connecting to known account", { on: true, org: "o_acme" }, other],
  ] as const)("keeps local updates from a read spanning %s", async (change, start, next) => {
    const { daemon, client, store, sync } = setup();
    if (change === "connecting to known account") {
      store.dispatch({ type: "account", account });
      daemon.data.inbox = [waiting, remote, approval];
    }
    if (start) store.dispatch({ type: "chat_state", state: start });
    await flush();
    await sync.idle();
    const bodies: string[] = [];
    let badge = 0;
    onTestFinished(watchInbox(store, { notify: (_, body) => bodies.push(body), count: (n) => { badge = n; } }));
    let finish!: (items: typeof daemon.data.inbox) => void;
    vi.spyOn(client, "inbox").mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    vi.spyOn(client, "snapshot").mockResolvedValueOnce([root]);
    const fresh = { ...mention, excerpt: "current account" };
    daemon.data.inbox = [fresh];
    const read = sync.refresh();
    if (change === "connecting to known account") expect(store.getState().inbox).toEqual([waiting, remote, approval]);
    if (change === "rejoin") store.dispatch({ type: "chat_state", state: { ...original, conversations: [] } });
    store.dispatch({ type: "chat_state", state: next });
    if (change === "connecting to known account") expect.soft(store.getState().inbox).toEqual([waiting]);
    let first: ReturnType<typeof store.getState> | undefined;
    onTestFinished(store.subscribe(() => { first ??= store.getState(); }));
    finish([waiting, mention, remote, approval]);
    await read;
    expect.soft(bodies.join(" ")).not.toContain("private excerpt");
    expect.soft(badge).toBe(1);
    expect.soft(first).toMatchObject({ workspaces: [root], inbox: change === "rejoin" ? [waiting, remote, approval] : [waiting] });
    if (!next.on) store.dispatch({ type: "chat_state", state: other });
    await sync.idle();
    expect(store.getState().inbox).toEqual([fresh]);
    if (change === "rejoin") expect(bodies.join(" ")).toContain(fresh.excerpt);
  });

  it("reloads Library activity without chat rows when chat turns off for a signed-in account", async () => {
    const { daemon, store, sync } = setup();
    store.dispatch({ type: "account", account });
    store.dispatch({ type: "chat_state", state: original });
    daemon.data.inbox = [waiting, remote, mention];
    await flush();
    await sync.idle();
    expect(store.getState().inbox).toEqual([waiting, remote, mention]);
    const notice = { kind: "org_notice", notice_id: "n1", reason: "Notice" };
    daemon.data.inbox.push(notice);
    store.dispatch({ type: "chat_state", state: { on: false, org: original.org, why_off: "chat_off" } });
    await sync.idle();
    expect(store.getState().inbox).toEqual([waiting, remote, notice]);
  });

  it("discards account rows when workspaces finish after an account switch", async () => {
    const { client, store, sync } = setup();
    store.dispatch({ type: "chat_state", state: original });
    await flush();
    await sync.idle();
    const local = { kind: "org_blocked", reason: "Blocked" };
    vi.spyOn(client, "inbox").mockResolvedValueOnce([local, { kind: "org_notice", notice_id: "n1", reason: "Private" }]);
    let finish!: (rows: typeof root[]) => void;
    vi.spyOn(client, "snapshot").mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const read = sync.refresh();
    await flush();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_other", org_id: original.org } });
    let first: ReturnType<typeof store.getState> | undefined;
    onTestFinished(store.subscribe(() => { first ??= store.getState(); }));
    finish([root]);
    await read;
    expect(first).toMatchObject({ workspaces: [root], inbox: [local] });
    expect(store.getState().inbox).toEqual([question]);
  });

  it.each(["removal", "inbox_reset"])("drops revoked excerpts from stale Inbox data after %s", async (mode) => {
    const { daemon, client, store, sync } = setup();
    const request = { kind: "chat_work_request", item_key: "chat-req:r", reason: "Work", inbox_group: "needs_you",
      chat: { key: "chat-req:r", org: original.org, conv: "c_general", request: "r", waiting: true } };
    daemon.data.inbox = [mention, request, waiting];
    store.dispatch({ type: "chat_state", state: original });
    await flush();
    await sync.idle();
    if (mode === "inbox_reset") {
      expect(store.getState().inbox).toEqual(daemon.data.inbox);
      store.dispatch({ type: "chat_state", state: signedOut });
      store.dispatch({ type: "chat_state", state: { ...original, conversations: [] } });
      await sync.idle();
      expect(store.getState().inbox).toEqual([request, waiting]);
      return;
    }
    let finish!: (items: typeof daemon.data.inbox) => void;
    vi.spyOn(client, "inbox").mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
      .mockRejectedValueOnce(new Error("offline"));
    const read = sync.refresh();
    const remove = (org: string) => daemon.publish("chat.changed", { repo_root: REPO,
      payload: { what: "conv", removed: true, org, conv: "c_general" } });
    remove("o_elsewhere");
    await flush();
    expect(store.getState().inbox).toEqual(daemon.data.inbox);
    remove(original.org);
    await flush();
    expect.soft(store.getState().inbox).toEqual([request, waiting]);
    finish(daemon.data.inbox);
    await read;
    expect.soft(store.getState().inbox).toEqual([request, waiting]);
    await sync.refresh();
    expect(store.getState().error).toBeTruthy();
    expect(store.getState().inbox).toEqual([request, waiting]);
  });

  it.each(["plan offer", "visual answer", "visual dismiss", "visual read", "plan verdict"])("does not restore a settled %s from an older refresh", async (action) => {
    const { daemon, client, store, sync } = setup();
    await flush();
    await sync.idle();
    vi.spyOn(daemon, "fetch").mockResolvedValue(new Response("{}"));
    let finish!: (items: typeof daemon.data.inbox) => void;
    vi.spyOn(client, "snapshot").mockResolvedValue([root]);
    vi.spyOn(client, "inbox").mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; })).mockResolvedValue([]);
    const read = sync.refresh();
    if (action === "plan offer") await client.resolvePlanOffer("sup1", "o1", false);
    else if (action === "visual answer") await client.answerVisual("v1", 1, "yes", "");
    else if (action === "visual dismiss") await client.dismissVisual("v1", 1);
    else if (action === "plan verdict") await client.decidePlan("v1", { rev: 1, approved: true, picks: {}, comments: [], note: "" });
    else await client.markVisualRead("v1", 1);
    finish([question]);
    await read;
    expect(store.getState().inbox).toEqual([]);
  });

  it("answered visual leaves the inbox through a repo-scoped event without an Inbox screen mounted", async () => {
    const { daemon, store, sync } = setup();
    await flush();
    await sync.idle();
    expect(store.getState().inbox).toEqual([question]);
    daemon.data.inbox = [];
    // Engine publishers carry repo context (covered by test_visual_offers.py).
    daemon.publish("visual.offer_resolved", { repo_root: REPO, root_id: "sup1", payload: { offer: "o_1" } });
    await flush();
    await sync.idle();
    expect(store.getState().inbox).toEqual([]);
  });

  it.each(["agent.closed", "rewound"])("discards a snapshot started before %s even if the queued refresh fails", async (kind) => {
    const { daemon, client, store, sync } = setup();
    await flush();
    await sync.idle();
    let finish!: (rows: typeof daemon.data.workspaces) => void;
    vi.spyOn(client, "snapshot")
      .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
      .mockRejectedValueOnce(new Error("offline"));
    vi.spyOn(client, "inbox").mockResolvedValueOnce([waiting]);
    const older = sync.refresh();
    daemon.publish(kind === "rewound" ? "agent.status" : kind, { repo_root: REPO, agent_id: "w1", payload: { status: "rewound" } });
    await flush();
    const workers = () => store.getState().workspaces.flatMap((ws) => ws.agents ?? []);
    expect(workers().some((a) => a.id === "w1")).toBe(false);
    finish([root, worker]);
    await older;
    await sync.idle();
    expect(store.getState().error).toBe("offline");
    expect(workers().some((a) => a.id === "w1")).toBe(false);
    expect(store.getState().inbox.some((i) => i.agent_id === "w1")).toBe(false);
    daemon.data.inbox = [waiting];
    await sync.refresh(); // a response requested after the lifecycle event may resume the worker
    expect(workers().some((a) => a.id === "w1")).toBe(true);
    expect(store.getState().inbox).toEqual([waiting]);
    sync.stop();
  });

  it("shows no error when its first read is answered busy, and reads again once its lane is free, not another's", async () => {
    const daemon = new FakeDaemon({ workspaces: [root, worker], inbox: [question] });
    const store = createAppStore();
    const client = new DaemonClient({ baseUrl: BASE_URL, token: daemon.token, fetch: (input, init) => daemon.fetch(input, init) });
    const busy = Object.assign(new DaemonError("busy", "The daemon is busy reading", 503), { lane: "render" });
    const snapshot = vi.spyOn(client, "snapshot").mockRejectedValueOnce(busy);
    const sync = startSync({ client, store, repo: REPO, connect: daemon.connect, backoff: () => 0 });
    onTestFinished(() => sync.stop());
    await flush();
    await sync.idle();
    expect(store.getState()).toMatchObject({ error: null, workspaces: [] });
    daemon.send({ type: "resnapshot", reason: "reads_free", lanes: ["one", "list"] });     // renders still full
    await flush();
    await sync.idle();
    expect(snapshot).toHaveBeenCalledTimes(1);
    daemon.send({ type: "resnapshot", reason: "reads_free", lanes: ["render"] });     // no activity: only the daemon's word
    await flush();
    await sync.idle();
    expect(store.getState()).toMatchObject({ error: null, workspaces: [root, worker], inbox: [question] });
  });

  it.each([
    // The render lane frees before the first read's busy answer is handled, and nothing more is said:
    // it reads once more.
    ["first read", ["render"], "busy", 2],
    // An event while a stale refresh's render is out, which comes back busy: not asked again until the
    // render lane frees, as it would only be refused again.
    ["stale refresh", "event", "busy", 1],
    // Another lane frees while a stale refresh's render is out: that says nothing new about the rows,
    // so its answer is not followed by a second render.
    ["stale refresh", ["one"], "answered", 1],
    // The events connection drops and comes back before the first read's busy answer arrives: the new
    // one never says the lane freed for a read refused before it opened, so it reads once more.
    ["first read", "reconnect", "busy", 2],
  ] as const)("a %s with %j meanwhile, %s, reads the snapshot %i times", async (began, meanwhile, reply, reads) => {
    const daemon = new FakeDaemon({ workspaces: [root, worker], inbox: [question] });
    const store = createAppStore();
    const client = new DaemonClient({ baseUrl: BASE_URL, token: daemon.token, fetch: (input, init) => daemon.fetch(input, init) });
    let finish!: () => void;
    const busy = Object.assign(new DaemonError("busy", "The daemon is busy reading", 503), { lane: "render" });
    const deferred = () => new Promise<typeof daemon.data.workspaces>((resolve, reject) => {
      finish = () => (reply === "busy" ? reject(busy) : resolve([root, worker]));
    });
    const snapshot = vi.spyOn(client, "snapshot");
    if (began === "first read") snapshot.mockImplementationOnce(deferred);
    const sync = startSync({ client, store, repo: REPO, connect: daemon.connect, backoff: () => 0 });
    onTestFinished(() => sync.stop());
    await flush();
    if (began === "stale refresh") {
      await sync.idle();
      snapshot.mockClear().mockImplementationOnce(deferred);
      daemon.publish("agent.reported", { repo_root: REPO, agent_id: "w1" });     // the store goes stale and reads
      await flush();
    }
    expect(snapshot).toHaveBeenCalledTimes(1);
    if (meanwhile === "event") daemon.publish("agent.status", { repo_root: REPO, agent_id: "w1", payload: { status: "processing" } });
    else if (meanwhile === "reconnect") {
      daemon.sockets[0].hangUp();
      await vi.waitFor(() => expect([daemon.sockets.length, store.getState().connection]).toEqual([2, "open"]));     // open again before the busy answer
    }
    else daemon.send({ type: "resnapshot", reason: "reads_free", lanes: [...meanwhile] });
    await flush();
    finish();
    await flush();
    await sync.idle();
    expect(snapshot).toHaveBeenCalledTimes(reads);
    expect(store.getState().error).toBeNull();
  });

  it.each([
    ["it drops"],
    // A replacement opens and drops before the busy answer comes: still no connection to read for.
    ["it drops, a replacement opens and drops too"],
  ])("a busy answer that arrives while the events connection is down (%s) reads nothing until a new one opens, then reads", async (outage) => {
    const daemon = new FakeDaemon({ workspaces: [root, worker], inbox: [question] });
    const store = createAppStore();
    const client = new DaemonClient({ baseUrl: BASE_URL, token: daemon.token, fetch: (input, init) => daemon.fetch(input, init) });
    let refuse!: () => void;
    const busy = Object.assign(new DaemonError("busy", "The daemon is busy reading", 503), { lane: "render" });
    const snapshot = vi.spyOn(client, "snapshot").mockImplementationOnce(() => new Promise((_, reject) => { refuse = () => reject(busy); }));
    const gate = gatedConnect(daemon);
    const sync = startSync({ client, store, repo: REPO, connect: gate.connect, backoff: () => 0 });
    onTestFinished(() => sync.stop());
    await flush();
    expect(snapshot).toHaveBeenCalledTimes(1);
    if (outage !== "it drops") {
      daemon.sockets[0].hangUp(1006);
      await vi.waitFor(() => expect([store.getState().connectionOpens, store.getState().connection]).toEqual([2, "open"]));
    }
    gate.down();
    await vi.waitFor(() => expect(store.getState().connection).toBe("connecting"));
    refuse();
    await flush();
    await sync.idle();
    expect(snapshot).toHaveBeenCalledTimes(1);     // no connection yet to read for
    expect(store.getState().error).toBeNull();
    gate.up();
    await vi.waitFor(() => expect(store.getState().workspaces).toEqual([root, worker]));
    expect(snapshot).toHaveBeenCalledTimes(2);
  });

  it("loads the snapshot and inbox once the stream opens, for its repo only", async () => {
    const { daemon, store, sync } = setup();
    await flush();
    await sync.idle();
    expect(store.getState()).toMatchObject({ connection: "open", workspaces: [root, worker], inbox: [question] });
    expect(daemon.sockets[0].repo).toBe(REPO);
    expect(daemon.requests.map((r) => r.query.repo)).toEqual([REPO, REPO]);
  });

  it("patches what it can and refetches for what it can't", async () => {
    const { daemon, store, sync, snapshots } = setup();
    await flush();
    await sync.idle();
    store.dispatch({ type: "snapshot", workspaces: [root, worker], inbox: [waiting] });
    daemon.data.inbox = [];
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "w1", payload: { status: "processing" } });
    await flush();
    await sync.idle();
    expect(store.getState().inbox).toEqual([]);
    expect(snapshots()).toBe(2);

    daemon.data.inbox = [];
    daemon.publish("agent.reported", { repo_root: REPO, agent_id: "w1" });
    await flush();
    await sync.idle();
    expect(snapshots()).toBe(3);
    expect(store.getState()).toMatchObject({ stale: false, inbox: [], lastEventId: 2 });
  });

  it("applies successful reads during stream traffic and runs each queued refresh", async () => {
    const { daemon, client, store, sync } = setup();
    await flush();
    await sync.idle();
    const reads: ((items: typeof daemon.data.inbox) => void)[] = [];
    vi.spyOn(client, "inbox").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    const first = sync.refresh();
    for (let i = 0; i < 3; i++) {
      daemon.publish("message.queued", { repo_root: REPO, agent_id: "sup1" });
      await flush();
      daemon.sockets[0].deliver({ type: "liveness", agents: { sup1: true } });
      await flush();
      reads[i]([waiting]); await flush();
      expect(store.getState()).toMatchObject({ snapshotVersion: i + 2, inbox: [waiting] });
    }
    reads[3]([]);
    await first;
    await sync.idle();
    expect(store.getState().inbox).toEqual([]);
    sync.stop();
  });

  it("shows a permission whose decider died without a word, and stops looking once nothing is being decided", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    onTestFinished(() => { vi.useRealTimers(); });
    const { client, store, sync } = setup();
    const row = (deciding: boolean) => [root, { ...worker, agents: worker.agents!.map((a) => ({ ...a, status: "waiting", deciding })) }];
    const read = vi.spyOn(client, "snapshot").mockResolvedValue(row(true));
    await sync.refresh();
    expect(store.getState().workspaces[1].agents![0].deciding).toBe(true);
    read.mockResolvedValue(row(false));
    await vi.runOnlyPendingTimersAsync();
    await sync.idle();
    expect(store.getState().workspaces[1].agents![0].deciding).toBe(false);
    const reads = read.mock.calls.length;
    await vi.runOnlyPendingTimersAsync();
    expect(read).toHaveBeenCalledTimes(reads);
  });

  it("refreshes an unresolved merge even without another event from its supervisor", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    onTestFinished(() => { vi.useRealTimers(); });
    const { client, store, sync } = setup();
    const review = (review_state: string) => [root, { ...worker, review_state }];
    const read = vi.spyOn(client, "snapshot").mockResolvedValue(review("merge with supervisor"));
    await sync.refresh();
    read.mockResolvedValue(review("merge failed: checks failed"));
    await vi.runOnlyPendingTimersAsync();
    await sync.idle();
    expect(store.getState().workspaces[1].review_state).toBe("merge failed: checks failed");
    const reads = read.mock.calls.length;
    await vi.runOnlyPendingTimersAsync();
    expect(read).toHaveBeenCalledTimes(reads);
    sync.stop();
  });

  it("after a drop, resumes from the last event and takes a fresh snapshot", async () => {
    const { daemon, store, sync, snapshots } = setup();
    await flush();
    await sync.idle();
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "w1", payload: { status: "idle" } });
    await flush();
    daemon.drop();
    await flush();
    await sync.idle();
    expect(daemon.sockets.map((s) => s.since)).toEqual([0, 1]);
    expect(snapshots()).toBe(3);
    expect(store.getState().connection).toBe("open");
    sync.stop();
    expect(store.getState().connection).toBe("closed");
  });
});
