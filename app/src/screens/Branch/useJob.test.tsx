import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import type { Job } from "../../api/client";
import { RECENT_EVENTS, createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { useJob } from "./useJob";

describe("useJob", () => {
  it("does not lose a job completion that arrives before its response and is evicted from recent events", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => {
      resolveJob = resolve;
    });
    const onDone = vi.fn();
    let id = 0;

    const publish = (kind: string, payload: Record<string, unknown>) =>
      act(() => store.dispatch({
        type: "stream",
        message: {
          type: "event",
          id: ++id,
          ts: 0,
          kind,
          repo_root: null,
          root_id: null,
          agent_id: null,
          workspace_id: null,
          task_id: null,
          payload,
        },
      }));

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;

    const { result } = renderHook(() => useJob(), { wrapper });

    act(() => {
      void result.current.start("Test job", run, onDone);
    });

    publish("job.done", { job: "job-1", result: "finished" });

    for (let n = 0; n < RECENT_EVENTS + 10; n++) {
      publish("unrelated.event", { n });
    }

    await act(async () => {
      resolveJob({ job: "job-1", kind: "test" });
      await Promise.resolve();
    });

    expect(result.current.job?.status).toBe("done");
    expect(result.current.job?.result).toBe("finished");
    expect(onDone).toHaveBeenCalledOnce();
  });

  it("replays early progress in order and preserves an early failure", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => { resolveJob = resolve; });
    const done = vi.fn();
    const onCompleted = vi.fn();
    let id = 0;

    const publish = (kind: string, payload: Record<string, unknown>) =>
      act(() => store.dispatch({
        type: "stream",
        message: {
          type: "event", id: ++id, ts: 0, kind,
          repo_root: null, root_id: null, agent_id: null,
          workspace_id: null, task_id: null, payload,
        },
      }));

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result } = renderHook(() => useJob(), { wrapper });

    act(() => { void result.current.start("Test job", run, done); });
    publish("job.progress", { job: "job-2", text: "first" });
    publish("job.progress", { job: "job-2", url: "https://example.test" });
    publish("job.failed", {
      job: "job-2",
      error: { message: "installation failed", code: "installer_error" },
    });

    for (let n = 0; n < RECENT_EVENTS + 10; n++) {
      publish("unrelated.event", { n });
    }

    await act(async () => {
      resolveJob({ job: "job-2", kind: "test", onCompleted });
      await Promise.resolve();
    });

    expect(result.current.job?.status).toBe("failed");
    expect(result.current.job?.progress).toEqual(["first", "https://example.test"]);
    expect(result.current.job?.error).toBe("installation failed");
    expect(result.current.job?.code).toBe("installer_error");
    expect(done).not.toHaveBeenCalled();
    expect(onCompleted).not.toHaveBeenCalled();
  });

  it("runs onCompleted when the job finishes after the hook unmounts", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => { resolveJob = resolve; });
    const done = vi.fn();
    const onCompleted = vi.fn();
    let id = 0;

    const publish = (kind: string, payload: Record<string, unknown>) =>
      act(() => store.dispatch({
        type: "stream",
        message: {
          type: "event", id: ++id, ts: 0, kind,
          repo_root: null, root_id: null, agent_id: null,
          workspace_id: null, task_id: null, payload,
        },
      }));

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result, unmount } = renderHook(() => useJob(), { wrapper });

    act(() => { void result.current.start("Test job", run, done); });
    await act(async () => {
      resolveJob({ job: "job-3", kind: "test", onCompleted });
      await Promise.resolve();
    });

    unmount();
    publish("job.done", { job: "job-3", result: "finished" });

    expect(onCompleted).toHaveBeenCalledOnce();
    expect(done).not.toHaveBeenCalled();
  });

  it("keeps the subscription through the response-to-effect transition", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => { resolveJob = resolve; });
    let id = 0;

    const dispatch = (kind: string, payload: Record<string, unknown>) =>
      store.dispatch({
        type: "stream",
        message: {
          type: "event", id: ++id, ts: 0, kind,
          repo_root: null, root_id: null, agent_id: null,
          workspace_id: null, task_id: null, payload,
        },
      });

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result } = renderHook(() => useJob(), { wrapper });

    act(() => { void result.current.start("Test job", run); });
    await act(async () => {
      resolveJob({ job: "job-handoff", kind: "test" });
      await Promise.resolve();
      dispatch("job.done", { job: "job-handoff", result: "finished" });
      for (let n = 0; n < RECENT_EVENTS + 1; n++) dispatch("unrelated.event", { n });
    });

    expect(result.current.job?.status).toBe("done");
    expect(result.current.job?.result).toBe("finished");
  });

  it("runs Job.onCompleted after unmount while the HTTP response is still pending", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => { resolveJob = resolve; });
    const done = vi.fn();
    const onCompleted = vi.fn();
    let id = 0;

    const publish = (kind: string, payload: Record<string, unknown>) =>
      act(() => store.dispatch({
        type: "stream",
        message: {
          type: "event", id: ++id, ts: 0, kind,
          repo_root: null, root_id: null, agent_id: null,
          workspace_id: null, task_id: null, payload,
        },
      }));

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result, unmount } = renderHook(() => useJob(), { wrapper });

    act(() => { void result.current.start("Test job", run, done); });
    unmount();
    publish("job.done", { job: "job-pending", result: "finished" });
    for (let n = 0; n < RECENT_EVENTS + 1; n++) publish("unrelated.event", { n });

    await act(async () => {
      resolveJob({ job: "job-pending", kind: "test", onCompleted });
      await Promise.resolve();
    });

    expect(onCompleted).toHaveBeenCalledOnce();
    expect(done).not.toHaveBeenCalled();
  });

  it("runs onCompleted when an early completion is evicted before the response arrives", async () => {
    const store = createAppStore();
    let resolveJob!: (job: Job) => void;
    const run = () => new Promise<Job>((resolve) => { resolveJob = resolve; });
    const onCompleted = vi.fn();
    let id = 0;

    const publish = (kind: string, payload: Record<string, unknown>) =>
      act(() => store.dispatch({
        type: "stream",
        message: {
          type: "event", id: ++id, ts: 0, kind,
          repo_root: null, root_id: null, agent_id: null,
          workspace_id: null, task_id: null, payload,
        },
      }));

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result } = renderHook(() => useJob(), { wrapper });

    act(() => { void result.current.start("Test job", run); });
    publish("job.done", { job: "job-4", result: "finished" });

    for (let n = 0; n < RECENT_EVENTS + 10; n++) {
      publish("unrelated.event", { n });
    }

    await act(async () => {
      resolveJob({ job: "job-4", kind: "test", onCompleted });
      await Promise.resolve();
    });

    expect(onCompleted).toHaveBeenCalledOnce();
  });

  it("keeps the newest job when requests resolve out of order", async () => {
    const store = createAppStore();
    let resolveFirst!: (job: Job) => void;
    let resolveSecond!: (job: Job) => void;
    const firstRun = () => new Promise<Job>((resolve) => { resolveFirst = resolve; });
    const secondRun = () => new Promise<Job>((resolve) => { resolveSecond = resolve; });

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result } = renderHook(() => useJob(), { wrapper });

    act(() => {
      void result.current.start("First job", firstRun);
      void result.current.start("Second job", secondRun);
    });

    await act(async () => {
      resolveSecond({ job: "job-second", kind: "test" });
      await Promise.resolve();
    });
    await act(async () => {
      resolveFirst({ job: "job-first", kind: "test" });
      await Promise.resolve();
    });

    expect(result.current.job?.label).toBe("Second job");
    expect(result.current.job?.id).toBe("job-second");
  });
  it("unsubscribes every overlapping job when the hook unmounts", async () => {
    const store = createAppStore();
    const unsubscribers: ReturnType<typeof vi.fn>[] = [];
    const subscribe = store.subscribe.bind(store);

    vi.spyOn(store, "subscribe").mockImplementation((listener) => {
      const unsubscribe = subscribe(listener);
      const tracked = vi.fn(unsubscribe);
      unsubscribers.push(tracked);
      return tracked;
    });

    let resolveFirst!: (job: Job) => void;
    let resolveSecond!: (job: Job) => void;
    const firstRun = () => new Promise<Job>((resolve) => { resolveFirst = resolve; });
    const secondRun = () => new Promise<Job>((resolve) => { resolveSecond = resolve; });

    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result, unmount } = renderHook(() => useJob(), { wrapper });

    act(() => {
      void result.current.start("First job", firstRun);
      void result.current.start("Second job", secondRun);
    });

    await act(async () => {
      resolveFirst({ job: "job-first", kind: "test" });
      resolveSecond({ job: "job-second", kind: "test" });
      await Promise.resolve();
    });

    unmount();

    expect(unsubscribers).toHaveLength(2);
    expect(unsubscribers[0]).toHaveBeenCalledOnce();
    expect(unsubscribers[1]).toHaveBeenCalledOnce();
  });

  it.each(["cleared", "replaced"])("does not run the follow-up of a %s job", async (how) => {
    const store = createAppStore();
    const done = vi.fn();
    const wrapper = ({ children }: { children: ReactNode }) =>
      <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;
    const { result } = renderHook(() => useJob(), { wrapper });

    await act(() => result.current.start("Old job", async () => ({ job: "job-old", kind: "test" }), done));
    if (how === "cleared") act(() => result.current.clear());
    else await act(() => result.current.start("New job", async () => ({ job: "job-new", kind: "test" })));
    act(() => store.dispatch({
      type: "stream",
      message: {
        type: "event", id: 1, ts: 0, kind: "job.done",
        repo_root: null, root_id: null, agent_id: null,
        workspace_id: null, task_id: null, payload: { job: "job-old" },
      },
    }));

    expect(done).not.toHaveBeenCalled();
  });
});
