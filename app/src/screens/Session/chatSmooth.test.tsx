import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import { useSessions } from "../../store/sessions";
import { createAppStore, snapshotTicket } from "../../store/store";
import { connectDaemon, inTestContext, renderApp, trackedSync } from "../../test/harness";
import { FakeDaemon, flush } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { clearChatDrafts } from "./Chat/Composer";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));

afterEach(() => {
  cleanup();
  clearChatDrafts();
  localStorage.clear();
  vi.restoreAllMocks();
});

function fakeSessions(count: number) {
  const workspaces = Array.from({ length: count }, (_, i) => ({
    ...root,
    id: `proj/workspace-${i}`,
    path: `${REPO}/worktree-${i}`,
    agents: [{
      ...root.agents![0],
      id: `lead-${i}`,
      window: `brindle:lead-${i}`,
      status: i < 2 ? "idle" : "processing",
    }],
  }));
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    workspaces,
    sessions: workspaces.map((ws) => ({
      id: ws.agents[0].id, workspace_id: ws.id, name: ws.id, status: "idle",
      profile: "supervisor", mode: "supervisor", created_at: 0,
    })),
  });
  daemon.data.meta = { ...daemon.data.meta, chat: true };
  return daemon;
}

it("keeps the destination composer ready while its chat capability is checked again", async () => {
  localStorage.setItem(ONBOARDED_KEY, "1");
  const daemon = fakeSessions(2);
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App client={client} store={store} refresh={sync.refresh} initialRoute={{ screen: "session", root: "lead-0", repo: REPO }} />);
  await screen.findByTestId("chat-box");
  await act(async () => { await sync.idle(); });
  const select = (id: string) =>
    fireEvent.click(document.querySelector<HTMLButtonElement>(`button[data-tree-session="${id}"]`)!);
  const box = () => screen.getByTestId("chat-box").querySelector("textarea")!;

  let rejectMeta!: (error: Error) => void;
  const pending = new Promise<typeof daemon.data.meta>((_, reject) => { rejectMeta = reject; });
  const meta = vi.spyOn(client, "meta").mockReturnValue(pending);
  fireEvent.input(box(), { target: { value: "draft A" } });
  select("lead-1");
  expect(screen.getByTestId("agent-id").textContent).toBe("lead-1");
  expect(screen.queryAllByTestId("chat-box")).toHaveLength(1);
  expect(box().value).toBe("");
  await act(async () => { rejectMeta(new Error("Metadata unavailable")); });
  expect(screen.queryAllByTestId("chat-box")).toHaveLength(1);

  let resolveMeta!: (meta: typeof daemon.data.meta) => void;
  const changed = new Promise<typeof daemon.data.meta>((resolve) => { resolveMeta = resolve; });
  meta.mockReturnValue(changed);
  select("lead-0");
  expect(box().value).toBe("draft A");
  expect(box().selectionStart).toBe("draft A".length);
  await act(async () => { resolveMeta({ ...daemon.data.meta, chat: false }); });
  expect(screen.queryAllByTestId("chat-box")).toHaveLength(0);
});

it("keeps the sessions feed stable through job progress and an equivalent list read", async () => {
  const daemon = fakeSessions(100);
  const harness = connectDaemon(daemon);
  const { client, sync } = harness;
  const repos = vi.spyOn(client, "repos");
  const lists = vi.spyOn(client, "sessions");
  const snapshots = vi.spyOn(client, "snapshot");
  const inbox = vi.spyOn(client, "inbox");
  let feed!: ReturnType<typeof useSessions>;
  let renders = 0;
  function Probe() {
    feed = useSessions();
    renders++;
    return null;
  }
  await act(async () => {
    render(inTestContext(<Probe />, harness, { sessions: true }));
    await flush();
    await sync.idle();
  });
  expect(feed.sessions[REPO]).toHaveLength(100);
  const initial = feed;
  const initialRenders = renders;
  repos.mockClear();
  lists.mockClear();
  snapshots.mockClear();
  inbox.mockClear();

  const progressKinds = [
    { count: 4, payload: { job: "install", provider: "claude", text: "Working" } },
    { count: 1, payload: { job: "upgrade", stage: "upgrading" } },
  ];
  for (let batch = 0; batch < 3; batch++) {
    await act(async () => {
      for (const { count, payload } of progressKinds) {
        for (let i = 0; i < count; i++) daemon.publish("job.progress", { payload });
      }
      await Promise.resolve();
      await sync.idle();
    });
  }
  const progress = { repos: repos.mock.calls.length, lists: lists.mock.calls.length, renders: renders - initialRenders };
  expect(snapshots).toHaveBeenCalledTimes(0);
  expect(inbox).toHaveBeenCalledTimes(0);
  for (const [i, kind] of ["job.progress", "job.done", "job.failed"].entries()) {
    await act(async () => {
      daemon.publish(kind, { payload: { job: `check-${i}`, text: "Checking" } });
      await Promise.resolve();
      await sync.idle();
    });
    expect(snapshots).toHaveBeenCalledTimes(i + 1);
    expect(inbox).toHaveBeenCalledTimes(i + 1);
  }
  expect(renders).toBe(initialRenders);
  repos.mockClear();
  lists.mockClear();
  await act(async () => { daemon.publish("session.changed", { agent_id: "lead-0" }); });
  const equivalent = { repos: repos.mock.calls.length, lists: lists.mock.calls.length, renders: renders - initialRenders - progress.renders };
  expect(progress).toEqual({ repos: 0, lists: 0, renders: 0 });
  expect(equivalent).toEqual({ repos: 1, lists: 1, renders: 0 });
  expect(feed).toBe(initial);

  daemon.data.sessions[0].name = "Renamed";
  await act(async () => { daemon.publish("session.changed", { agent_id: "lead-0" }); });
  expect(feed.find("lead-0")?.name).toBe("Renamed");

  // Repeated replay gaps can arrive on the same connection, with no events between them.
  repos.mockClear();
  lists.mockClear();
  const generation = harness.store.getState().connectionGeneration;
  for (const [i, name] of ["First missed change", "Second missed change"].entries()) {
    daemon.data.sessions[0].name = name;
    await act(async () => {
      daemon.send({ type: "resnapshot", reason: "events_lost" });
      await Promise.resolve();
      await sync.idle();
    });
    expect(harness.store.getState().connectionGeneration).toBe(generation);
    expect(repos).toHaveBeenCalledTimes(i + 1);
    expect(lists).toHaveBeenCalledTimes(i + 1);
    expect(feed.find("lead-0")?.name).toBe(name);
  }
});

it("applies the first startup snapshot while a replay-gap refresh is queued", async () => {
  const daemon = fakeSessions(2);
  const removed = daemon.publish("session.changed").id;
  daemon.publish("session.changed");
  daemon.prune(removed);
  const store = createAppStore();
  const client = daemon.client();
  const read = client.snapshot.bind(client);
  const reads = Array.from({ length: 2 }, () => {
    let captured!: () => void;
    let release!: () => void;
    const started = new Promise<void>((resolve) => { captured = resolve; });
    const held = new Promise<void>((resolve) => { release = resolve; });
    return { captured, release, started, held };
  });
  const gap = new Promise<void>((resolve) => {
    const unsubscribe = store.subscribe(() => {
      if (store.getState().eventLossGeneration === null) return;
      unsubscribe();
      resolve();
    });
  });
  let began = 0;
  vi.spyOn(client, "snapshot").mockImplementation(async (repo) => {
    const pending = reads[began++];
    const rows = await read(repo);
    pending?.captured();
    await pending?.held;
    return rows;
  });
  const sync = trackedSync({ client, store, connect: daemon.connect });
  try {
    await Promise.all([reads[0].started, gap]);
    expect(store.getState().eventLossGeneration).toBe(store.getState().connectionGeneration);
    expect(began).toBe(1);
    reads[0].release();
    await reads[1].started;
    expect(began).toBe(2);
    expect(store.getState().synced).toBe(true);
    expect(store.getState().workspaces).toHaveLength(2);
  } finally {
    for (const pending of reads) pending.release();
    await sync.idle();
  }
});

it("never applies an older status while a burst has one snapshot in flight", async () => {
  const daemon = fakeSessions(100);
  const { client, store, sync } = connectDaemon(daemon);
  await flush();
  await sync.idle();
  const read = client.snapshot.bind(client);
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  let captured!: () => void;
  const hasRows = new Promise<void>((resolve) => { captured = resolve; });
  let active = 0;
  let peak = 0;
  const snapshot = vi.spyOn(client, "snapshot").mockImplementation(async (repo) => {
    peak = Math.max(peak, ++active);
    try {
      const rows = await read(repo);
      captured();
      await held;
      return rows;
    } finally {
      active--;
    }
  });
  const status = () => store.getState().workspaces[0].agents![0].status;
  const observed: string[] = [];
  const unsubscribe = store.subscribe(() => observed.push(status()));
  try {
    const settled = sync.refresh();
    await hasRows;
    const agent = daemon.data.workspaces[0].agents![0];
    agent.status = "processing";
    const processing = daemon.publish("agent.status", { agent_id: agent.id, payload: { status: agent.status } });
    // Exceed the recent-event buffer while the first response is held.
    for (let i = 1; i <= 64; i++) {
      const other = daemon.data.workspaces[i].agents![0];
      other.status = "waiting";
      daemon.publish("agent.status", { agent_id: other.id, payload: { status: other.status } });
    }
    await Promise.resolve(); // The fake socket delivers its queued frames in microtasks.
    expect(status()).toBe("processing");
    expect(snapshot).toHaveBeenCalledTimes(1);
    release();
    await settled;
    expect(snapshot).toHaveBeenCalledTimes(2);
    expect(peak).toBe(1);
    expect(observed.filter((value, i) => value === "idle" && observed[i - 1] === "processing")).toHaveLength(0);
    expect(status()).toBe("processing");

    // Recovery can also apply a read of just the open session.
    const began = snapshotTicket();
    const workspace = store.getState().workspaces[0];
    agent.status = "waiting";
    daemon.publish("agent.status", { agent_id: agent.id, payload: { status: agent.status } });
    await Promise.resolve();
    store.dispatch({ type: "session_view", root: agent.id, began, workspace });
    expect(status()).toBe("waiting");
    await sync.idle();

    for (const boundary of ["gap", "reopen", "account"] as const) {
      const next = createAppStore();
      next.dispatch({ type: "connection", state: "open" });
      next.dispatch({ type: "account", account: { signed_in: true, subject: "before" } });
      next.dispatch({ type: "snapshot", workspaces: [root] });
      const began = snapshotTicket();
      const old = { ...processing, id: 100, agent_id: "sup1" };
      next.dispatch({ type: "stream", message: old });
      expect(next.getState().workspaces[0].agents![0].status).toBe("processing");
      if (boundary === "gap") next.dispatch({ type: "stream", message: { type: "resnapshot", reason: "events_lost" } });
      else if (boundary === "reopen") {
        next.dispatch({ type: "connection", state: "closed" });
        next.dispatch({ type: "connection", state: "open" });
      } else next.dispatch({ type: "account", account: { signed_in: true, subject: "after" } });
      next.dispatch({ type: "snapshot", workspaces: [root], began, since: 0 });
      expect(next.getState().workspaces[0].agents![0].status, boundary).toBe("idle");
      if (boundary === "gap") {
        const beforeEvent = snapshotTicket();
        next.dispatch({ type: "stream", message: { ...old, id: 1 } });
        // The new daemon can number events below the retained bus cursor.
        next.dispatch({ type: "snapshot", workspaces: [root], began: beforeEvent, since: 100 });
        expect(next.getState().workspaces[0].agents![0].status).toBe("processing");
        next.dispatch({ type: "snapshot", workspaces: [root], began: snapshotTicket(), since: 100 });
        expect(next.getState().workspaces[0].agents![0].status).toBe("idle");
      }
    }
  } finally {
    release();
    unsubscribe();
  }
});
