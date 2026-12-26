import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import { DeepLinkInbox, useDeepLinks } from "../../lib/deeplink";
import { createAppStore } from "../../store/store";
import { AccountsView } from "../AccountsView";
import { disconnectMediaServer } from "../serverSignIn";
import type { MediaAccount } from "../types";
import { handleMediaConnectLink, resetOfficialConnect, startOfficialConnect, useOfficialConnect } from "./officialConnect";

vi.mock("../../api/open", () => ({ openExternal: async () => {} }));

afterEach(() => {
  cleanup();
  resetOfficialConnect();
});

const accounts: MediaAccount[] = [
  { id: "first", name: "First account", handle: "@first", group: "Bluesky", platform: "bluesky", state: "not-connected", settings: [] },
  { id: "second", name: "Second account", handle: "@second", group: "Bluesky", platform: "bluesky", state: "not-connected", settings: [] },
];

function Connect({ client, inbox, focus }: { client: DaemonClient; inbox?: DeepLinkInbox; focus?: string }) {
  useDeepLinks(inbox, () => {}, () => null, () => createAppStore().getState().chat);
  const login = useOfficialConnect();
  const listed = login.account ? [...accounts, { ...accounts[0], id: login.account.account_id,
    name: login.account.handle, handle: login.account.handle, state: "connected" as const }] : accounts;
  return <><output data-testid="revision" role="none">{login.revision}</output>
    <AccountsView accounts={listed} login={login} focus={focus} onConnect={({ id, platform }) =>
      void startOfficialConnect(client, { view: "accounts", accountId: id, platform })} /></>;
}

it("ignores a callback with another flow's state", async () => {
  const state = "s".repeat(43);
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url) => {
    if (String(url).includes("/finish")) throw new Error("Unexpected finish");
    return Response.json({ authorize_url: `https://network.example/login?state=${state}`, expires_at: Math.ceil(Date.now() / 1000) + 60, state, session: "session" });
  } });
  let nudge = () => {};
  const waiting: string[] = [];
  const inbox = new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } });
  render(<Connect client={client} inbox={inbox} />);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));

  fireEvent.click(screen.getByRole("button", { name: /Second account/ }));
  expect(screen.getByRole("region", { name: "Second account details" })).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
  await act(async () => { waiting.push(`brindle://media/connect?state=${"x".repeat(43)}&code=unrelated`); nudge(); });

  fireEvent.click(screen.getByRole("button", { name: /First account/ }));
  expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("cancelled");
});

it.each(["error=access_denied", "code=accepted"])("keeps a newer login's result when an earlier one comes back late with %s", async (answer) => {
  const states: string[] = [];
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url, init) => {
    if (String(url).includes("/finish")) {
      const second = JSON.parse(String(init?.body)).state === states[1];
      return Response.json({ account: { account_id: second ? "new" : "other", platform: "bluesky", handle: second ? "@new" : "@other", status: "connected" } });
    }
    states.push(String(states.length).repeat(43));
    return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + 60, state: states.at(-1), session: "session" });
  } });
  render(<Connect client={client} />);
  const state = () => screen.queryByRole("status")?.getAttribute("data-connect-state");
  for (const account of [/First account/, /Second account/]) {
    fireEvent.click(screen.getByRole("button", { name: account }));
    fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
    await waitFor(() => expect(state()).toBe("waiting"));
  }
  act(() => { handleMediaConnectLink(`brindle://media/connect?state=${states[1]}&code=accepted`); });
  await waitFor(() => expect(state()).toBe("connected"));

  // the person has moved on to another row: the late answer doesn't take them back
  fireEvent.click(screen.getByRole("button", { name: /First account/ }));
  const settled = vi.spyOn(client, "finishMediaConnect");
  await act(async () => {
    handleMediaConnectLink(`brindle://media/connect?state=${states[0]}&${answer}`);
    await Promise.all(settled.mock.results.map((r) => r.value));
  });
  expect(screen.getByRole("region", { name: "First account details" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /@new/ }));
  expect(state()).toBe("connected");
});

it("selects the account returned by the server when its handle differs", async () => {
  const state = "s".repeat(43);
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url) =>
    String(url).includes("/finish")
      ? Response.json({ account: { account_id: "third", platform: "bluesky", handle: "@third", status: "connected" } })
      : Response.json({ authorize_url: `https://network.example/login?state=${state}`, expires_at: Math.ceil(Date.now() / 1000) + 60, state, session: "session" }) });
  let nudge = () => {};
  const waiting: string[] = [];
  const inbox = new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } });
  render(<Connect client={client} inbox={inbox} />);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));

  await act(async () => { waiting.push(`brindle://media/connect?state=${state}&code=accepted`); nudge(); });

  const details = await screen.findByRole("region", { name: "@third details" });
  expect(within(details).getByRole("status").getAttribute("data-connect-state")).toBe("connected");
  fireEvent.click(screen.getByRole("button", { name: /First account/ }));
  expect(screen.queryByRole("status")).toBeNull();

  cleanup();
  render(<Connect client={client} focus="second" />);
  expect(screen.getByRole("region", { name: "Second account details" })).toBeTruthy();
});

it("finishes a network callback after a pending disconnect fails", async () => {
  const state = "s".repeat(43);
  let release!: () => void;
  const disconnectGate = new Promise<void>((resolve) => { release = resolve; });
  let finishes = 0;
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url, init) => {
    if (init?.method === "DELETE") {
      await disconnectGate;
      return Response.json({ error: { code: "unavailable" } }, { status: 503 });
    }
    if (new URL(String(url)).pathname.endsWith("/server/session")) {
      return Response.json({ available: true, connected: true, enabled: true });
    }
    if (new URL(String(url)).pathname.endsWith("/finish")) {
      finishes++;
      return Response.json({ account: { account_id: "third", platform: "bluesky", handle: "@third", status: "connected" } });
    }
    return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + 60, state, session: "session" });
  } });
  render(<Connect client={client} />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ })));
  expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting");

  const disconnect = disconnectMediaServer(client).catch((error) => error);
  try {
    const callback = `brindle://media/connect?state=${state}&code=accepted`;
    await act(async () => {
      handleMediaConnectLink(callback);
      handleMediaConnectLink(callback);
    });
    expect(finishes).toBe(0);
  } finally {
    await act(async () => { release(); await disconnect; });
  }
  expect(await disconnect).toMatchObject({ code: "unavailable" });
  expect(finishes).toBe(1);
  expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("connected");
});

it.each([
  ["still waits", 0, "waiting"],
  ["has expired", 90_000, undefined],
])("finishes an earlier account's login while a later one %s, with one login per account", async (_later, passed, after) => {
  const states: string[] = [];
  const finished: string[] = [];
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url, init) => {
    if (String(url).includes("/finish")) {
      finished.push(JSON.parse(String(init?.body)).state);
      return Response.json({ account: { account_id: "first", platform: "bluesky", handle: "@first", status: "connected" } });
    }
    states.push(String(states.length).repeat(43));
    return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + (states.length === 1 ? 120 : 60), state: states.at(-1), session: "session" });
  } });
  let nudge = () => {};
  const waiting: string[] = [];
  const inbox = new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } });
  render(<Connect client={client} inbox={inbox} />);
  const state = () => screen.queryByRole("status")?.getAttribute("data-connect-state");
  const revision = () => Number(screen.getByTestId("revision").textContent);
  for (const account of [/First account/, /Second account/, /First account/, /Second account/]) {
    fireEvent.click(screen.getByRole("button", { name: account }));
    fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
    await waitFor(() => expect(state()).toBe("waiting"));
  }
  expect(states).toHaveLength(2);

  const now = Date.now() + passed;
  const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
  const before = revision();
  const callback = `brindle://media/connect?state=${states[0]}&code=accepted`;
  await act(async () => { waiting.push(callback, callback); nudge(); });
  await waitFor(() => expect(revision()).toBe(before + 1));
  expect(finished).toEqual([states[0]]);
  expect(state()).toBe(after);
  clock.mockRestore();
});

it("shows that the network is unavailable when start returns its specific 404", async () => {
  const client = new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async () =>
    Response.json({ error: { code: "platform_unavailable" } }, { status: 404 }) });
  render(<Connect client={client} />);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));

  expect((await screen.findByRole("alert")).getAttribute("data-connect-state")).toBe("unavailable");
});
