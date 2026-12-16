import { describe, expect, it, vi } from "vitest";
import { EventStream, type StreamMessage, type StreamState } from "./events";
import { FakeDaemon, flush } from "../test/fakeDaemon";

function stream(daemon: FakeDaemon, token = daemon.token, since = 0, backoff: (attempt: number) => number = () => 0) {
  const client = daemon.client(token);
  const messages: StreamMessage[] = [];
  const states: StreamState[] = [];
  const s = new EventStream({
    url: (n) => client.eventsUrl(n),
    token,
    since,
    connect: daemon.connect,
    backoff,
    onMessage: (m) => messages.push(m),
    onState: (st) => states.push(st),
  });
  s.start();
  return { s, messages, states };
}

const ids = (messages: StreamMessage[]) => messages.map((m) => (m.type === "event" ? m.id : m.type));

describe("EventStream", () => {
  it("reconnects after a drop, resuming from the last event it saw", async () => {
    const daemon = new FakeDaemon();
    daemon.publish("agent.status");
    daemon.publish("agent.status");
    daemon.publish("agent.result");
    const { s, messages, states } = stream(daemon, daemon.token, 1);
    await flush();
    expect(ids(messages)).toEqual([2, 3]);
    expect(states).toEqual(["connecting", "open"]);
    expect(daemon.sockets[0].frames).toEqual([daemon.token]);
    expect(daemon.sockets[0].url.toString()).not.toContain(daemon.token);
    daemon.drop();
    daemon.publish("agent.result"); // while the app is away
    await flush();
    expect(daemon.sockets.map((sock) => sock.since)).toEqual([1, 3]);
    expect(ids(messages)).toEqual([2, 3, 4]);
    daemon.publish("review.submitted");
    await flush();
    expect(ids(messages)).toEqual([2, 3, 4, 5]);
    expect(s.since).toBe(5);
  });

  it("is told to resnapshot when the events it missed were pruned", async () => {
    const daemon = new FakeDaemon();
    const { messages } = stream(daemon);
    daemon.publish("agent.status");
    await flush();
    daemon.drop();
    daemon.publish("agent.status");
    daemon.publish("agent.status");
    daemon.prune(2);
    await flush();
    expect(ids(messages)).toEqual([1, "resnapshot"]);
  });

  it("reconnects with backoff when the first-frame deadline expires", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const daemon = new FakeDaemon();
      daemon.publish("agent.status");
      vi.spyOn(daemon, "authenticate")
        .mockImplementationOnce((socket) => socket.close(4408))
        .mockImplementationOnce((socket) => socket.close(4408));
      const { messages, states } = stream(daemon, daemon.token, 0, (attempt) => 250 * (attempt + 1));

      await vi.advanceTimersByTimeAsync(250);
      expect(daemon.sockets).toHaveLength(2);
      await vi.advanceTimersByTimeAsync(250);
      expect(daemon.sockets).toHaveLength(2);
      await vi.advanceTimersByTimeAsync(250);
      expect(ids(messages)).toEqual([1]);
      expect(states).toEqual(["connecting", "open", "closed", "connecting", "open", "closed", "connecting", "open"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops for good when the daemon refuses its token", async () => {
    const daemon = new FakeDaemon();
    const { states } = stream(daemon, "stale-token");
    await flush();
    expect(states).toEqual(["connecting", "open", "unauthorized"]);
    expect(daemon.sockets).toHaveLength(1);
  });
});
