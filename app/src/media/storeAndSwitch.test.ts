import { invoke } from "@tauri-apps/api/core";
import { afterEach, expect, it, vi } from "vitest";
import { tauriClient } from "../api/tauri";
import { MEDIA_KEY, mediaEnabled, mediaStoreChanging, setMediaEnabled } from "./enabled";
import { heldMediaStore, holdMediaStore } from "./serverClient";
import { disconnectMediaServer, signInToMediaServer, subscribeMediaSession, syncMediaStore } from "./serverSignIn";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(), isTauri: () => true }));
afterEach(() => {
  holdMediaStore(tauriClient(), undefined);
  localStorage.clear();
});

type Call = { method: string; path: string; body: string };

function gate() {
  let open!: () => void;
  const opened = new Promise<void>((resolve) => { open = resolve; });
  return { open, opened };
}

/* A daemon by its own rules: the store it uses, each store's switch (null: can't be read), and a write that names
   another store refused. `on` takes a call first, and may change the store under it. */
function engine(store: string, switches: Record<string, boolean | null>, on: (call: Call) => Promise<unknown> | void = () => undefined) {
  const daemon = { store, switches, names: true, saved: undefined as string | undefined, loseWriteReply: false, writes: [] as string[] };
  const reply = (data: unknown, status = 200) => ({ status, body: JSON.stringify(data) });
  const session = () => ({
    available: true, connected: daemon.store !== "local", store: daemon.store,
    ...(daemon.names ? { enabled: daemon.switches[daemon.store] } : {}),
  });
  let opened: URL;
  vi.mocked(invoke).mockImplementation(async (command, args) => {
    if (command === "oauth_listen") return 5199;
    if (command === "open_url") { opened = new URL((args as { url: string }).url); return; }
    if (command === "oauth_cancel") return;
    if (command === "oauth_wait") {
      await on({ method: "WAIT", path: "", body: "" });
      const redirect = new URL(opened.searchParams.get("redirect_uri")!);
      redirect.searchParams.set("code", "code-from-browser");
      return redirect.search.slice(1);
    }
    const call = args as Call;
    const url = new URL(call.path, "http://daemon.test");
    const answer = call.method === "GET" && url.pathname === "/v1/media/server/session" ? session() : undefined;
    await on({ ...call, path: url.pathname });
    if (url.pathname === "/v1/media/server/session") return reply(answer ?? { ...session(), ...(call.method === "POST" && daemon.names ? { saved: daemon.saved ?? daemon.store } : {}) });
    const named = url.searchParams.get("_media_store");
    if (call.method === "PUT") {
      if (named !== null && named !== daemon.store) return reply({ error: { code: "media_store_changing" } }, 409);
      daemon.switches[daemon.store] = (JSON.parse(call.body) as { enabled: boolean }).enabled;
      daemon.writes.push(named ?? "");
      if (daemon.loseWriteReply) throw new Error("The reply was lost");
    }
    const enabled = daemon.switches[daemon.store];
    return enabled === null ? reply({ error: { code: "unavailable" } }, 503) : reply({ enabled, available: true });
  });
  return daemon;
}

it.each(["a check between them", "the first one's refusal"])("sends neither of two queued presses to a team connected after them, found by %s", async (found) => {
  const first = gate();
  const sent = gate();
  const daemon = engine("team-a", { "team-a": false, "team-b": true }, ({ method }) => {
    if (method === "PUT") { sent.open(); return first.opened; }
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const on = setMediaEnabled(true, client);
  const off = setMediaEnabled(false, client);
  await sent.opened;
  daemon.store = "team-b";      // another caller's sign-in
  const check = found === "a check between them" ? syncMediaStore(client) : undefined;
  if (check) await vi.waitFor(() => expect(heldMediaStore(client)).toBe("team-b"));
  first.open();
  await Promise.all([on, off, check]);

  expect(await off).toBe(false);
  expect(daemon.writes).toEqual([]);
  expect(daemon.switches["team-b"]).toBe(true);
  expect(heldMediaStore(client)).toBe("team-b");
  expect(mediaEnabled()).toBe(true);
});

it("shows a new team Off while its switch can't be read, and its own value from the next check that can", async () => {
  const daemon = engine("team-a", { "team-a": true, "team-b": null });
  const client = tauriClient();
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);

  daemon.switches["team-a"] = null;      // the same team's value outlasts a read that fails
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);

  daemon.store = "team-b";
  await syncMediaStore(client);
  expect(heldMediaStore(client)).toBe("team-b");
  expect(mediaEnabled()).toBe(false);

  daemon.switches["team-b"] = true;
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);
});

it("never shows an older daemon's switch for a store it left between the two reads", async () => {
  const daemon = engine("team-a", { "team-a": false, "team-b": false, "team-c": true }, ({ method, path }) => {
    if (method === "GET" && path === "/v1/media/switch" && daemon.store === "team-b") daemon.store = "team-c";
  });
  daemon.names = false;
  const client = tauriClient();
  await syncMediaStore(client);
  daemon.store = "team-b";
  const shown: [string | undefined, boolean][] = [];
  const stop = subscribeMediaSession(() => shown.push([heldMediaStore(client), mediaEnabled()]));
  await syncMediaStore(client);
  stop();

  expect(shown).not.toContainEqual(["team-b", true]);
  expect(heldMediaStore(client)).toBe("team-c");
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);
});

it("doesn't take the switch of a connected team its daemon doesn't name, but still turns it on", async () => {
  let team = "a";
  vi.mocked(invoke).mockImplementation(async (_command, args) => {
    const { method, path } = args as Call;
    const url = new URL(path, "http://daemon.test");
    if (url.pathname === "/v1/media/server/session") {
      return { status: 200, body: JSON.stringify({ available: true, connected: true }) };
    }
    const enabled = method === "PUT" || team === "a";
    if (method === "GET") team = "b";      // unseen: both session answers around this read say the same
    return { status: 200, body: JSON.stringify({ enabled, available: true }) };
  });
  const client = tauriClient();
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(false);
  expect(await setMediaEnabled(true, client)).toBe(true);
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);
});

it("drops the last value when a daemon that names no store connects a team whose switch can't be read", async () => {
  vi.mocked(invoke).mockResolvedValueOnce({ status: 200, body: JSON.stringify({ available: true, connected: false, enabled: true }) })
    .mockResolvedValueOnce({ status: 200, body: JSON.stringify({ available: true, connected: true, enabled: null }) });
  const client = tauriClient();
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(false);
});

it.each([
  ["failed before it, and so goes by the switch on show", true, "on"],
  ["is still on its way, and so doesn't turn the team on", false, "off"],
])("signs in after an Off that %s", async (_what, failed, state) => {
  const put = gate();
  const sent = gate();
  const enables: boolean[] = [];
  const daemon = engine("local", { local: true, team: true }, ({ method, body }) => {
    if (method === "POST") {
      enables.push((JSON.parse(body) as { enable: boolean }).enable);
      daemon.store = "team";
    }
    if (method !== "PUT") return;
    if (failed) throw new Error("The daemon didn't answer");
    sent.open();
    return put.opened;
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const off = setMediaEnabled(false, client);
  if (failed) await off;
  else await sent.opened;
  const { switchState } = await signInToMediaServer(client, new AbortController().signal);
  put.open();
  await off;
  expect([switchState, enables]).toEqual([state, [failed]]);
});

it.each([
  ["keeps a value saved before stores had names", undefined, true],
  ["drops a value saved for another store", "team-a", false],
])("%s when the first check after a restart can't read the switch", async (_what, before, expected) => {
  const daemon = engine("team-a", { "team-a": true, "team-b": null });
  localStorage.setItem(MEDIA_KEY, "1");
  if (before) await syncMediaStore(tauriClient());
  holdMediaStore(tauriClient(), undefined);
  daemon.store = "team-b";
  const restarted = tauriClient();
  await syncMediaStore(restarted);
  expect(heldMediaStore(restarted)).toBe("team-b");
  expect(mediaEnabled()).toBe(expected);
});

it.each(["before", "after"] as const)("frees the sign-in at once when it is cancelled %s its exchange, whatever store check is pending", async (when) => {
  const check = gate();
  const browser = gate();
  const waiting = gate();
  const exchanging = gate();
  let checks = 0;
  const daemon = engine("local", { local: false, team: true }, ({ method, path }) => {
    if (method === "WAIT") { waiting.open(); return browser.opened; }
    if (path !== "/v1/media/server/session") return;
    if (method === "POST") { daemon.store = "team"; exchanging.open(); }
    else if (++checks === 1) return check.opened;
  });
  const client = tauriClient();
  const pending = syncMediaStore(client);      // answers "local", late
  const cancel = new AbortController();
  let settled = false;
  const attempt = signInToMediaServer(client, cancel.signal).then(() => "saved", () => "stopped")
    .finally(() => { settled = true; });
  try {
    await waiting.opened;
    if (when === "before") cancel.abort();
    browser.open();
    if (when === "after") {
      await Promise.race([exchanging.opened, new Promise((resolve) => setImmediate(resolve))]);
      cancel.abort();
    }
    for (let turn = 0; turn < 5 && !settled; turn++) await new Promise((resolve) => setImmediate(resolve));
    expect(settled).toBe(true);
    // The lock is free: the next sign-in gets as far as its own cancelled signal.
    await expect(signInToMediaServer(client, AbortSignal.abort())).rejects.toMatchObject({ name: "AbortError" });
  } finally {
    check.open();
    await pending;
  }
  const kept = when === "after";
  expect(await attempt).toBe(kept ? "saved" : "stopped");
  expect(daemon.store).toBe(kept ? "team" : "local");
  // The late answer about the store before the exchange changes nothing.
  expect([heldMediaStore(client), mediaEnabled()]).toEqual(kept ? ["team", true] : ["local", false]);
  expect(mediaStoreChanging(client)).toBe(false);
});

it("lets the next sign-in start once one is cancelled mid-exchange, and saves it after that one", async () => {
  const exchanging = gate();
  const reply = gate();
  const browser = gate();
  const events: string[] = [];
  const daemon = engine("local", { local: false, "team-1": true, "team-2": true }, async ({ method }) => {
    if (method === "WAIT" && events.length) { events.push("browser 2"); browser.open(); }
    if (method !== "POST") return;
    if (events.length) { events.push("exchange 2"); daemon.store = "team-2"; return; }
    events.push("exchange 1");
    exchanging.open();
    await reply.opened;
    events.push("saved 1");
    daemon.store = "team-1";
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const cancel = new AbortController();
  const first = signInToMediaServer(client, cancel.signal);
  await exchanging.opened;
  cancel.abort();
  const second = signInToMediaServer(client, new AbortController().signal);
  try {
    await Promise.race([browser.opened, second]);
    // The cancelled one's end doesn't free the sign-in now under way.
    for (let turn = 0; turn < 5; turn++) await new Promise((resolve) => setImmediate(resolve));
  } finally {
    reply.open();
    await first;
  }
  await expect(signInToMediaServer(client, new AbortController().signal)).rejects.toThrow();
  expect((await second).session.store).toBe("team-2");
  expect(events).toEqual(["exchange 1", "browser 2", "saved 1", "exchange 2"]);
  expect([heldMediaStore(client), mediaStoreChanging(client)]).toEqual(["team-2", false]);
});

it.each(["before", "during"] as const)("doesn't send an Off pressed %s an exchange that overtakes the first check to the team it connects", async (when) => {
  const check = gate();
  const exchanging = gate();
  const reply = gate();
  let checks = 0;
  const daemon = engine("team-a", { "team-a": true, "team-b": true }, ({ method, path }) => {
    if (path !== "/v1/media/server/session") return;
    if (method === "POST") { daemon.store = "team-b"; exchanging.open(); return reply.opened; }
    if (++checks === 1) return check.opened;
  });
  const client = tauriClient();
  const pending = syncMediaStore(client);
  const early = when === "before" ? setMediaEnabled(false, client) : undefined;
  const exchange = signInToMediaServer(client, new AbortController().signal);
  await exchanging.opened;
  const off = early ?? setMediaEnabled(false, client);
  reply.open();
  await exchange;
  expect(await off).toBe(false);
  check.open();
  await pending;
  expect(daemon.writes).toEqual([]);
  expect([daemon.switches["team-b"], mediaEnabled()]).toEqual([true, true]);
});

it("doesn't send the second of two presses made before the first check to a team connected after it", async () => {
  const check = gate();
  const sent = gate();
  const first = gate();
  let checks = 0;
  const daemon = engine("team-a", { "team-a": true, "team-b": true }, ({ method, path }) => {
    if (method === "PUT") { sent.open(); return first.opened; }
    if (path === "/v1/media/server/session" && ++checks === 1) return check.opened;
  });
  const client = tauriClient();
  const pending = syncMediaStore(client);
  const on = setMediaEnabled(true, client);
  const off = setMediaEnabled(false, client);
  check.open();
  await pending;
  await sent.opened;
  daemon.store = "team-b";      // another caller's sign-in
  await syncMediaStore(client);
  first.open();
  await Promise.all([on, off]);
  expect(daemon.writes).toEqual([]);
  expect([daemon.switches["team-b"], mediaEnabled()]).toEqual([true, true]);
});

it("publishes a replacement store and its own switch together when a change's reply is lost", async () => {
  const daemon = engine("team", { team: false, replacement: true }, ({ method }) => {
    if (method !== "DELETE") return;
    daemon.store = "replacement";      // another caller signed in as this one disconnected
    throw new Error("The reply was lost");
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const published = vi.fn(() => [heldMediaStore(client), mediaEnabled()]);
  const stop = subscribeMediaSession(published);
  expect(await disconnectMediaServer(client)).toMatchObject({ store: "replacement" });
  stop();
  expect(published.mock.results.map(({ value }) => value)).toEqual([["replacement", true]]);
  expect(mediaStoreChanging(client)).toBe(false);
});

it("fails a queued switch press when neither the exchange nor the recovery read answers", async () => {
  const exchanging = gate();
  const reply = gate();
  let readable = true;
  const daemon = engine("team-a", { "team-a": false }, async ({ method, path }) => {
    if (path !== "/v1/media/server/session") return;
    if (method === "POST") {
      exchanging.open();
      await reply.opened;
      readable = false;
    }
    if (!readable) throw new Error("The daemon didn't answer");
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const exchange = signInToMediaServer(client, new AbortController().signal).catch((error) => error);
  await exchanging.opened;
  let applied: boolean | undefined;
  const press = setMediaEnabled(true, client).then((result) => { applied = result; return result; });
  reply.open();
  try {
    expect(await exchange).toMatchObject({ code: "unreachable" });
    expect(mediaStoreChanging(client)).toBe(true);
    expect(applied).toBe(false);
  } finally {
    readable = true;
    await syncMediaStore(client);
    await press;
  }
  expect(daemon.writes).toEqual([]);
  expect(mediaEnabled()).toBe(false);
});

it.each(["nothing", "the write's reply", "the switch read"])("carries On into a replacement team on an old engine that loses %s", async (lost) => {
  let unread = false;
  const daemon = engine("team-a", { "team-a": true, "team-b": false }, ({ method, path }) => {
    if (method === "POST") { daemon.store = "team-b"; unread = lost === "the switch read"; }
    if (unread && method === "GET" && path === "/v1/media/switch") { unread = false; throw new Error("The daemon didn't answer"); }
  });
  daemon.names = false;
  daemon.loseWriteReply = lost === "the write's reply";
  const client = tauriClient();
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(true);

  const { session, switchState } = await signInToMediaServer(client, new AbortController().signal);
  expect(switchState).toBe("on");
  expect(session).toMatchObject({ store: "team-b", enabled: true });
  expect(mediaEnabled()).toBe(true);
  expect(daemon.writes).toEqual(["team-b"]);
});

it("doesn't carry a queued press into a sign-in once its team was replaced", async () => {
  const first = gate();
  const sent = gate();
  const enables: unknown[] = [];
  const daemon = engine("team-a", { "team-a": true, "team-b": false, "team-c": false }, ({ method, body }) => {
    if (method === "PUT") { sent.open(); return first.opened; }
    if (method === "POST") { enables.push((JSON.parse(body) as { enable?: boolean }).enable); daemon.store = "team-c"; }
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const off = setMediaEnabled(false, client);
  const on = setMediaEnabled(true, client);
  await sent.opened;
  daemon.store = "team-b";      // another caller's sign-in
  await syncMediaStore(client);
  try {
    await signInToMediaServer(client, new AbortController().signal);
  } finally {
    first.open();
  }
  await Promise.all([off, on]);
  expect(enables).toEqual([false]);
});

it("shows the switch of a team connected while an old engine's sign-in was carrying On to another", async () => {
  const daemon = engine("team-a", { "team-a": true, "team-b": false, "team-c": true }, ({ method }) => {
    if (method === "POST") daemon.store = "team-b";
    if (method === "PUT") daemon.store = "team-c";      // another caller's sign-in: the write is refused
  });
  daemon.names = false;
  const client = tauriClient();
  await syncMediaStore(client);

  const { session, switchState } = await signInToMediaServer(client, new AbortController().signal);
  expect(session).toMatchObject({ store: "team-c", enabled: true });
  expect(switchState).toBeUndefined();      // an account isn't connected to a team nobody here signed in to
  expect([heldMediaStore(client), mediaEnabled()]).toEqual(["team-c", true]);
  expect(daemon.writes).toEqual([]);
});

it.each(["the answer", "a refusal"])("doesn't take another caller's team for the one signed in to (seen in %s)", async (seen) => {
  const daemon = engine("team-a", { "team-a": true, "team-c": true }, ({ method }) => {
    if (method !== "POST") return;
    daemon.store = "team-c";
    daemon.saved = "team-b";
    if (seen === "a refusal") throw new Error("Refused");
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const { session, switchState } = await signInToMediaServer(client, new AbortController().signal);
  expect([session.store, heldMediaStore(client), mediaEnabled()]).toEqual(["team-c", "team-c", true]);
  expect(switchState).toBeUndefined();
});

it("keeps writes waiting when an old engine's team can't be read again after its switch", async () => {
  let refused = false;
  let readable = true;
  const daemon = engine("team-a", { "team-a": true, "team-b": false, "team-c": true, "team-d": true }, ({ method, path }) => {
    if (!readable) throw new Error("The daemon didn't answer");
    if (method === "POST") daemon.store = "team-b";
    if (method === "PUT") { daemon.store = "team-c"; refused = true; }
    if (refused && method === "GET" && path === "/v1/media/switch") { daemon.store = "team-d"; readable = false; }
  });
  daemon.names = false;
  const client = tauriClient();
  await syncMediaStore(client);
  const signIn = await signInToMediaServer(client, new AbortController().signal).then(() => "saved", () => "failed");
  expect([signIn, mediaStoreChanging(client)]).toEqual(["failed", true]);
  readable = true;
  refused = false;
  await syncMediaStore(client);
  expect([heldMediaStore(client), mediaStoreChanging(client)]).toEqual(["team-d", false]);
});

it("keeps the confirmed result of a switch write sent before a failed store check", async () => {
  const sent = gate();
  const reply = gate();
  let readable = true;
  engine("team-a", { "team-a": false }, async ({ method, path }) => {
    if (method === "PUT") {
      sent.open();
      await reply.opened;
    }
    if (path !== "/v1/media/server/session") return;
    if (method === "DELETE") readable = false;
    if (!readable) throw new Error("The daemon didn't answer");
  });
  const client = tauriClient();
  await syncMediaStore(client);
  const press = setMediaEnabled(true, client);
  await sent.opened;
  try {
    await expect(disconnectMediaServer(client)).rejects.toMatchObject({ code: "unreachable" });
  } finally {
    reply.open();
  }
  expect(await press).toBe(true);
  expect(mediaEnabled()).toBe(true);
});
