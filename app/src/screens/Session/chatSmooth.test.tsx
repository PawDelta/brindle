import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useSessions } from "../../store/sessions";
import { snapshotTicket } from "../../store/store";
import { connectDaemon, inTestContext } from "../../test/harness";
import { FakeDaemon, flush } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";

afterEach(() => {
  cleanup();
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

it("keeps the sessions feed stable through job progress and an equivalent list read", async () => {
  const daemon = fakeSessions(100);
  const harness = connectDaemon(daemon);
  const { client, sync } = harness;
  const repos = vi.spyOn(client, "repos");
  const lists = vi.spyOn(client, "sessions");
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

  for (let batch = 0; batch < 3; batch++) {
    await act(async () => {
      for (let i = 0; i < 4; i++) daemon.publish("job.progress", { payload: { job: "check", text: "Working" } });
      await Promise.resolve();
      await sync.idle();
    });
  }
  const progress = { repos: repos.mock.calls.length, lists: lists.mock.calls.length, renders: renders - initialRenders };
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
    daemon.publish("agent.status", { agent_id: agent.id, payload: { status: agent.status } });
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
  } finally {
    release();
    unsubscribe();
  }
});
