import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import { connectDaemon, renderApp } from "../../test/harness";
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

it("switches between live drafts while metadata reads are held", async () => {
  localStorage.setItem(ONBOARDED_KEY, "1");
  const daemon = fakeSessions(2);
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App client={client} store={store} refresh={sync.refresh} initialRoute={{ screen: "session", root: "lead-0", repo: REPO }} />);
  await screen.findByTestId("chat-box");

  vi.spyOn(client, "meta").mockReturnValue(new Promise(() => {}));
  const select = (id: string) =>
    fireEvent.click(document.querySelector<HTMLButtonElement>(`button[data-tree-session="${id}"]`)!);
  const box = () => screen.getByTestId("chat-box").querySelector("textarea")!;
  fireEvent.input(box(), { target: { value: "draft A" } });
  select("lead-1");
  expect(screen.getByTestId("agent-id").textContent).toBe("lead-1");
  expect(screen.queryAllByTestId("chat-box")).toHaveLength(1);
  expect(box().value).toBe("");
  fireEvent.input(box(), { target: { value: "draft B" } });
  select("lead-0");
  expect(box().value).toBe("draft A");
  select("lead-1");
  expect(box().value).toBe("draft B");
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
    for (let i = 1; i <= 24; i++) {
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
  } finally {
    release();
    unsubscribe();
  }
});
