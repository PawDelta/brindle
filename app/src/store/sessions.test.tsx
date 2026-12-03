import { inTestContext } from "../test/harness";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { DaemonClient, DaemonError } from "../api/client";
import { BASE_URL, FakeDaemon, TOKEN } from "../test/fakeDaemon";
import { REPO } from "../test/fixtures";
import { useSessions } from "./sessions";
import { createAppStore } from "./store";
import { startSync } from "./sync";

afterEach(cleanup);

const OTHER = "/home/me/other";

describe("SessionsProvider", () => {
  it("shows no error while the daemon's reads are busy, and loads the lists once it says they are free", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    let busy = true;
    const client = new DaemonClient({
      baseUrl: BASE_URL, token: TOKEN,
      fetch: async (input, init) => {
        if (!busy) return daemon.fetch(input, init);
        busy = false;
        return new Response(JSON.stringify({ error: { code: "busy", message: "The daemon is busy reading" } }), { status: 503 });
      },
    });
    const store = createAppStore();
    // The snapshot's renders stay busy throughout, so the store stays stale: the lists still read again
    // once the daemon says reads are free (here, for the lists' kind).
    const syncClient = daemon.client();
    vi.spyOn(syncClient, "snapshot").mockRejectedValue(new DaemonError("busy", "The daemon is busy reading", 503));
    const sync = startSync({ client: syncClient, store, connect: daemon.connect });
    onTestFinished(() => sync.stop());
    await sync.idle();
    daemon.send({ type: "resnapshot", reason: "events_lost" });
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
    expect(store.getState().stale).toBe(true);
    await act(async () => {
      daemon.send({ type: "resnapshot", reason: "reads_free" });     // no activity: only the daemon's word
      await sync.idle();
    });
    expect(feed.error).toBeNull();
    expect(feed.repos?.map((r) => r.repo_root)).toEqual([REPO]);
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
});
