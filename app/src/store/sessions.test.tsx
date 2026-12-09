import { inTestContext } from "../test/harness";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { DaemonClient } from "../api/client";
import { BASE_URL, FakeDaemon, TOKEN, flush, gatedConnect } from "../test/fakeDaemon";
import { REPO, root } from "../test/fixtures";
import { useSessions } from "./sessions";
import { createAppStore } from "./store";
import { startSync } from "./sync";

afterEach(cleanup);

const OTHER = "/home/me/other";

describe("SessionsProvider", () => {
  it("shows no error while the daemon's reads are busy, and loads the lists once their lane is free, not another's", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    let busy = true;
    let asked = 0;
    const client = new DaemonClient({
      baseUrl: BASE_URL, token: TOKEN,
      fetch: async (input, init) => {
        asked++;
        if (!busy) return daemon.fetch(input, init);
        busy = false;
        return new Response(JSON.stringify({ error: { code: "busy", message: "The daemon is busy reading", lane: "list" } }), { status: 503 });
      },
    });
    const store = createAppStore();
    const sync = startSync({ client: daemon.client(), store, connect: daemon.connect });
    onTestFinished(() => sync.stop());
    await sync.idle();
    let feed!: ReturnType<typeof useSessions>;
    function Probe() {
      feed = useSessions();
      return null;
    }
    await act(async () => {
      render(inTestContext(<Probe />, { client, store }, { sessions: true }));
    });
    expect(feed.error).toBeNull();
    expect(feed.repos).toBeNull();
    const before = asked;
    await act(async () => {
      daemon.send({ type: "resnapshot", reason: "reads_free", lanes: ["one", "render"] });     // not the lists'
      await sync.idle();
    });
    expect(asked).toBe(before);
    await act(async () => {
      daemon.send({ type: "resnapshot", reason: "reads_free", lanes: ["list"] });     // no activity: only the daemon's word
      await sync.idle();
    });
    expect(feed.error).toBeNull();
    expect(feed.repos?.map((r) => r.repo_root)).toEqual([REPO]);
  });

  it.each([
    // Their lane frees before the busy answer is handled, and nothing more is said: they load once more.
    ["their lane freeing", true],
    // An event while the load is out: the busy answer is not followed by another load, refused again.
    ["an event", false],
    // The events connection drops and comes back while the load is out: the new one never says the
    // lane freed for a read refused before it opened, so the busy answer is followed by a load.
    ["a reconnect", true],
  ])("after %s while a load is out that comes back busy, loads the lists again at once: %s", async (meanwhile, again) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    let refuse!: () => void;
    let asked = 0;
    const client = new DaemonClient({
      baseUrl: BASE_URL, token: TOKEN,
      fetch: async (input, init) => {
        if (++asked > 1) return daemon.fetch(input, init);
        await new Promise<void>((resolve) => { refuse = resolve; });
        return new Response(JSON.stringify({ error: { code: "busy", message: "The daemon is busy reading", lane: "list" } }), { status: 503 });
      },
    });
    const store = createAppStore();
    const sync = startSync({ client: daemon.client(), store, connect: daemon.connect, backoff: () => 0 });
    onTestFinished(() => sync.stop());
    await sync.idle();
    let feed!: ReturnType<typeof useSessions>;
    function Probe() {
      feed = useSessions();
      return null;
    }
    await act(async () => {
      render(inTestContext(<Probe />, { client, store }, { sessions: true }));
    });
    expect(asked).toBe(1);
    await act(async () => {
      if (meanwhile === "their lane freeing") daemon.send({ type: "resnapshot", reason: "reads_free", lanes: ["list"] });
      else if (meanwhile === "an event") daemon.publish("agent.reported", { repo_root: REPO, agent_id: "w1" });
      else {
        daemon.sockets[0].hangUp();
        await vi.waitFor(() => expect([daemon.sockets.length, store.getState().connection]).toEqual([2, "open"]));     // open again before the busy answer
      }
      await flush();
      await sync.idle();
    });
    await act(async () => {
      refuse();
      await flush();
    });
    expect(feed.error).toBeNull();
    expect(asked > 1).toBe(again);
    if (again) await waitFor(() => expect(feed.repos?.map((r) => r.repo_root)).toEqual([REPO]));
  });

  it("while the lists wait on a busy lane, loads them again once a new events connection opens, not on an event or while it is down", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    let asked = 0;
    const client = new DaemonClient({
      baseUrl: BASE_URL, token: TOKEN,
      fetch: async (input, init) => {
        if (++asked > 1) return daemon.fetch(input, init);
        return new Response(JSON.stringify({ error: { code: "busy", message: "The daemon is busy reading", lane: "list" } }), { status: 503 });
      },
    });
    const store = createAppStore();
    const gate = gatedConnect(daemon);
    const sync = startSync({ client: daemon.client(), store, connect: gate.connect, backoff: () => 0 });
    onTestFinished(() => sync.stop());
    await sync.idle();
    let feed!: ReturnType<typeof useSessions>;
    function Probe() {
      feed = useSessions();
      return null;
    }
    await act(async () => {
      render(inTestContext(<Probe />, { client, store }, { sessions: true }));
    });
    expect(asked).toBe(1);
    await act(async () => {
      daemon.publish("agent.reported", { repo_root: REPO, agent_id: "w1" });     // would only be refused again
      await sync.idle();
    });
    expect(asked).toBe(1);
    await act(async () => {
      gate.down();
      await vi.waitFor(() => expect(store.getState().connection).toBe("connecting"));
      await flush();
    });
    expect(asked).toBe(1);     // nothing to read for while the connection is down
    act(() => {
      // A replacement opens and drops before the lists' effect runs: still nothing to read for.
      store.dispatch({ type: "connection", state: "open" });
      store.dispatch({ type: "connection", state: "connecting" });
    });
    await act(async () => {
      await flush();
    });
    expect(asked).toBe(1);
    // A new events connection only says a lane is free for reads it saw refused: no word would come.
    await act(async () => {
      gate.up();
      await flush();
      await sync.idle();
    });
    await waitFor(() => expect(feed.repos?.map((r) => r.repo_root)).toEqual([REPO]));
    expect(feed.error).toBeNull();
  });

  it("loads the sessions once at a time, however many events arrive while a load is out", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }],
      sessions: [{ id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship it" }],
    });
    // Hold captured responses until released: every request through the app's shell
    // is a connection open until it answers (src-tauri/src/daemon.rs).
    let hold = false;
    const pending: (() => void)[] = [];
    let inFlight = 0;
    let peak = 0;
    const gated: typeof fetch = async (input, init) => {
      inFlight++;
      peak = Math.max(peak, inFlight);
      try {
        const response = await daemon.fetch(input, init);
        if (hold) await new Promise<void>((resolve) => pending.push(resolve));
        return response;
      } finally {
        inFlight--;
      }
    };
    const answerPending = () => act(async () => {
      for (const resolve of pending.splice(0)) resolve();
    });
    const paths = () => daemon.requests.filter((r) => r.path === "/repos" || r.path === "/sessions").map((r) => r.path);
    const store = createAppStore();
    const sync = startSync({ client: daemon.client(), store, connect: daemon.connect });
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: gated });
    let feed!: ReturnType<typeof useSessions>;
    function Probe() {
      feed = useSessions();
      return null;
    }
    await act(async () => {
      render(
        inTestContext(<><Probe /></>, { client, store }, { sessions: true }),
      );
      await sync.idle();
    });
    expect(daemon.open.length).toBe(1);
    expect(feed.repos?.length).toBe(2);
    expect(inFlight).toBe(0);
    daemon.requests.length = 0;
    peak = 0;
    hold = true;

    // Each act delivers a separate bus event and runs the provider's effect.
    // Further events must queue one follow-up while /repos is still pending.
    for (const status of ["processing", "waiting"]) {
      await act(async () => {
        const event = daemon.publish("agent.status", { agent_id: "sup1", payload: { status } });
        await Promise.resolve();
        expect(store.getState().lastEventId).toBe(event.id);
      });
      expect(inFlight).toBe(1);
      expect(paths()).toEqual(["/repos"]);
    }
    await answerPending();
    expect(inFlight).toBe(2);
    expect(pending.length).toBe(2);

    // These responses already contain idle. Changes announced while both repo
    // lists are pending can only appear through the follow-up refresh.
    for (const status of ["processing", "paused"]) {
      daemon.data.sessions[0] = { ...daemon.data.sessions[0], status };
      await act(async () => {
        const event = daemon.publish("agent.status", { agent_id: "sup1", payload: { status } });
        await Promise.resolve();
        expect(store.getState().lastEventId).toBe(event.id);
      });
      expect(inFlight).toBe(2);
      expect(paths()).toEqual(["/repos", "/sessions", "/sessions"]);
    }
    await answerPending();
    expect(feed.find("sup1")?.status).toBe("idle");
    expect(inFlight).toBe(1);
    await answerPending();
    expect(inFlight).toBe(2);
    await answerPending();

    // Exactly one follow-up load, with at most the two repo lists in flight.
    expect(peak).toBe(2);
    expect(inFlight).toBe(0);
    expect(pending.length).toBe(0);
    expect(paths()).toEqual([
      "/repos", "/sessions", "/sessions", "/repos", "/sessions", "/sessions",
    ]);
    expect(feed.find("sup1")?.status).toBe("paused");
    expect(feed.sessions[OTHER]).toEqual([]);
    sync.stop();
  });

  it("never brings back a closed session from a list read begun before its close, while the snapshot still has its root", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [{ id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship it" }],
    });
    // The lists' answers, held once asked; the close itself answers at once.
    let hold = false;
    const pending: (() => void)[] = [];
    const gated: typeof fetch = async (input, init) => {
      const response = await daemon.fetch(input, init);
      if (hold && new URL(String(input)).pathname.endsWith("/sessions")) await new Promise<void>((resolve) => pending.push(resolve));
      return response;
    };
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: gated });
    // A snapshot that lags the close: it still has the session's root.
    const store = createAppStore();
    store.dispatch({ type: "snapshot", workspaces: [root] });
    let feed!: ReturnType<typeof useSessions>;
    function Probe() {
      feed = useSessions();
      return null;
    }
    render(inTestContext(<><Probe /></>, { client, store }, { sessions: true }));
    await waitFor(() => expect(feed.find("sup1")).not.toBeNull());

    // A read begun before the close, answered (still listing it) only after the close is done.
    hold = true;
    let read!: Promise<boolean>;
    act(() => {
      read = feed.reload();
    });
    await waitFor(() => expect(pending.length).toBe(1));
    let closed!: Promise<void>;
    act(() => {
      closed = feed.close("sup1");
    });
    await waitFor(() => expect(daemon.data.closed.some((a) => a.id === "sup1")).toBe(true));
    hold = false;
    await act(async () => {
      for (const resolve of pending.splice(0)) resolve();
      await read;
      await closed;
    });

    expect(feed.find("sup1")).toBeNull();
  });
});
