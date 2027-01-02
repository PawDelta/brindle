import { act, render } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import { createAppStore, initialState, type AppStore } from "../../store/store";
import { BASE_URL, TOKEN } from "../../test/fakeDaemon";
import { root, worker } from "../../test/fixtures";
import { usePrReadiness } from "./review";

const rootId = root.agents![0].id;

function readinessClient() {
  const responses: Array<(response: Response) => void> = [];
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN,
    fetch: () => new Promise<Response>((resolve) => responses.push(resolve)) });
  const reply = (index: number, ready: boolean) => act(async () => {
    responses[index](Response.json({ root_id: rootId, ready, reasons: [] }));
  });
  return { client, responses, reply };
}

function Consumer({ client, store }: { client: DaemonClient; store: AppStore }) {
  return <span>{usePrReadiness(client, rootId, store).state}</span>;
}

it("shares a session read and coalesces its checkout changes during that read", async () => {
  const { client, responses, reply } = readinessClient();
  const unrelated = { ...worker, id: "other-worker", agents: [
    { ...worker.agents![0], id: "other-worker", parent_id: "other-root" },
  ] };
  const behindClosed = { ...worker, id: "nested-worker", agents: [
    { ...worker.agents![0], id: "nested-worker", parent_id: "closed-worker" },
  ] };
  const otherRoot = { ...root, id: "other-root", agents: [
    { ...root.agents![0], id: "other-root" },
  ] };
  const store = createAppStore({ ...initialState, workspaces: [root, worker, behindClosed, otherRoot, unrelated] });
  const git = (workspace_id: string, ahead: number) => store.dispatch({
    type: "stream", message: { type: "git", workspace_id,
      status: { branch: "main", base: "main", ahead, behind: 0, dirty_files: [], unpushed: null } },
  });
  const view = render(<>{[1, 2, 3].map((i) => <Consumer key={i} client={client} store={store} />)}</>);
  expect(responses).toHaveLength(1);
  act(() => {
    git(root.id, 1);
    git(root.id, 2);
    git(root.id, 3);
    git(worker.id, 3);
  });
  expect(responses).toHaveLength(1);
  await reply(0, true);
  expect(responses).toHaveLength(2);
  expect(view.getAllByText("unknown")).toHaveLength(3);
  await reply(1, false);
  expect(view.getAllByText("not_ready")).toHaveLength(3);
  act(() => git(unrelated.id, 1));
  expect(responses).toHaveLength(2);
  act(() => git(worker.id, 4));
  expect(responses).toHaveLength(3);
  await reply(2, true);
  expect(view.getAllByText("ready")).toHaveLength(3);
  act(() => git(behindClosed.id, 1));
  expect(responses).toHaveLength(4);
  await reply(3, true);
  const queued = (id: number, caller_id: string) => store.dispatch({ type: "stream", message: {
    type: "event", id, ts: 1, kind: "task.queued", repo_root: root.path, root_id: null,
    agent_id: null, workspace_id: null, task_id: "task", payload: { caller_id },
  } });
  act(() => store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "refresh" } }));
  await reply(4, true);
  act(() => queued(1, "other-worker"));
  expect(responses).toHaveLength(5);
  act(() => queued(2, "nested-worker"));
  expect(responses).toHaveLength(6);
});

it("refreshes after a new worker and an unscoped task queued by that worker", async () => {
  const { client, responses, reply } = readinessClient();
  const store = createAppStore({ ...initialState, workspaces: [root] });
  const view = render(<Consumer client={client} store={store} />);
  await reply(0, true);
  expect(view.getByText("ready")).toBeTruthy();
  act(() => store.dispatch({ type: "snapshot", workspaces: [root, worker] }));
  expect(responses).toHaveLength(2);
  act(() => store.dispatch({ type: "snapshot", workspaces: structuredClone([root, { ...worker, ahead: 9 }]) }));
  await reply(1, true);
  expect(responses).toHaveLength(3);
  await reply(2, true);
  act(() => store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "refresh" } }));
  expect(responses).toHaveLength(4);
  await reply(3, true);
  expect(store.getState().stale).toBe(true);
  act(() => store.dispatch({ type: "stream", message: {
    type: "event", id: 1, ts: 1, kind: "task.queued", repo_root: root.path, root_id: null,
    agent_id: null, workspace_id: null, task_id: "task", payload: { caller_id: worker.agents![0].id },
  } }));
  expect(responses).toHaveLength(5);
  await reply(4, false);
  expect(view.getByText("not_ready")).toBeTruthy();
});

it("replaces a request that never finishes after a reconnect", async () => {
  const { client, responses, reply } = readinessClient();
  const store = createAppStore({ ...initialState, workspaces: [root], connectionOpens: 1 });
  const view = render(<Consumer client={client} store={store} />);
  act(() => store.dispatch({ type: "connection", state: "connecting" }));
  act(() => store.dispatch({ type: "connection", state: "open" }));
  expect(responses).toHaveLength(2);
  await reply(1, false);
  await reply(0, true);
  expect(view.getByText("not_ready")).toBeTruthy();
});

it("reads again after a request that never finishes, without a reconnect", async () => {
  vi.useFakeTimers();
  try {
    const { client, responses, reply } = readinessClient();
    const store = createAppStore({ ...initialState, workspaces: [root] });
    const view = render(<Consumer client={client} store={store} />);
    act(() => store.dispatch({ type: "snapshot", workspaces: [root, worker] }));
    expect(responses).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(responses).toHaveLength(2);
    await reply(1, false);
    await reply(0, true);
    expect(view.getByText("not_ready")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it("can read again on remount when the previous request is still pending", async () => {
  const { client, responses, reply } = readinessClient();
  const store = createAppStore({ ...initialState, workspaces: [root] });
  const first = render(<Consumer client={client} store={store} />);
  first.unmount();
  const next = render(<Consumer client={client} store={store} />);
  expect(responses).toHaveLength(2);
  await reply(1, false);
  await reply(0, true);
  expect(next.getByText("not_ready")).toBeTruthy();
});
