import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { ChannelsPage } from "./ChannelsPage";

afterEach(cleanup);

const mine = { conv: "mine", type: "channel", name: "my-channel", visibility: "private" } as const;
const support = { conv: "support", name: "support", topic: "Customer questions" };
const state = { on: true, org: "first", me: { sub: "me" }, conversations: [mine] };

function setup(respond: (url: URL, init?: RequestInit) => Response | Promise<Response>, settings?: Record<string, unknown>) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { ...state, settings } });
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "test", fetch: async (input, init) => respond(new URL(String(input)), init) });
  const navigate = vi.fn();
  const view = (hidden: boolean) => <div hidden={hidden}>
    <StoreContext.Provider value={store}><ChannelsPage client={client} navigate={navigate} /></StoreContext.Provider>
  </div>;
  const { rerender } = render(view(false));
  return { store, navigate, hide: () => rerender(view(true)) };
}

const listed = (...conversations: (typeof support)[]) => Response.json({ conversations });
const failed = () => Response.json({ error: { code: "offline", message: "Disconnected" } }, { status: 503 });

it("joins an open channel found by its topic and opens it as a member", async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { complete = resolve; });
  let joins = 0;
  const { store, navigate } = setup((url) => {
    if (url.pathname.endsWith("/conversations/open")) return listed(support);
    if (url.pathname.endsWith("/conversations/support/join")) { joins++; return pending; }
    return failed();
  });
  await screen.findByText("Customer questions");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "questions" } });
  const join = screen.getByRole("button", { name: "Join support" });
  fireEvent.click(join);
  fireEvent.click(join);
  await act(async () => { complete(Response.json({ ...support, type: "channel", head: 4 })); });
  expect(joins).toBe(1);
  expect(store.getState().chat.convs.support).toMatchObject({ head: 4 });
  expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: "support" });
  expect(screen.getByRole("button", { name: "Open support" })).toBeTruthy();
});

it("shows joined channels only when they match a search while the directory is available", async () => {
  const { store } = setup(() => listed(support));
  await act(async () => { store.dispatch({ type: "chat_conv", conv: support.conv, row: { ...support, type: "channel", visibility: "open" } }); });
  expect(screen.getByRole("status").dataset.state).toBe("empty");
  expect(screen.queryByRole("button", { name: "Open support" })).toBeNull();
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "support" } });
  expect(screen.getByRole("button", { name: "Open support" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Join support" })).toBeNull();
});

it("creates and opens a channel from a name with no match", async () => {
  const { store, navigate } = setup((url, init) => {
    if (url.pathname.endsWith("/conversations/open")) return listed(support);
    if (url.pathname.endsWith("/conversations") && init?.method === "POST") {
      const { name, type, visibility } = JSON.parse(String(init.body));
      return Response.json({ conv: name, name, type, visibility });
    }
    return failed();
  });
  await screen.findByRole("button", { name: "Join support" });
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Query Logs" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Create private channel" })); });
  expect(store.getState().chat.convs["query-logs"]).toMatchObject({ type: "channel", visibility: "private" });
  expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: "query-logs" });
});

it("keeps the typed name after creation fails from New channel", async () => {
  const { navigate } = setup((url) => url.pathname.endsWith("/conversations/open") ? listed(support) : failed(), { private_channels: false });
  await screen.findByRole("button", { name: "Join support" });
  fireEvent.click(screen.getByRole("button", { name: "New channel" }));
  const name = screen.getByRole("textbox");
  expect(document.activeElement).toBe(name);
  fireEvent.change(name, { target: { value: "Support tools" } });
  expect(screen.queryByRole("button", { name: "Create private channel" })).toBeNull();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Create open channel" })); });
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(name).toHaveProperty("value", "Support tools");
  expect(navigate).not.toHaveBeenCalled();
});

it("keeps your channels openable when the directory fails and can load it again", async () => {
  let online = false;
  const { navigate } = setup(() => online ? listed(support) : failed());
  fireEvent.click(await screen.findByRole("button", { name: "Open my-channel" }));
  expect(navigate).toHaveBeenCalledWith({ screen: "chat", conv: mine.conv });
  online = true;
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("button", { name: "Join support" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
});

it("drops a directory response that arrives after the organization changes", async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { complete = resolve; });
  const { store } = setup((url) => url.searchParams.get("expected_org") === "first" ? pending : listed(support));
  act(() => store.dispatch({ type: "chat_state", state: { ...state, org: "second", conversations: [] } }));
  await screen.findByRole("button", { name: "Join support" });
  await act(async () => { complete(listed({ conv: "old", name: "old-channel", topic: "Old topic" })); });
  expect(screen.queryByRole("button", { name: "Join old-channel" })).toBeNull();
  expect(screen.getByRole("button", { name: "Join support" })).toBeTruthy();
});

it("remembers a completed join without navigating away from Settings", async () => {
  let complete!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { complete = resolve; });
  const { store, navigate, hide } = setup((url) => url.pathname.endsWith("/conversations/open") ? listed(support) : pending);
  fireEvent.click(await screen.findByRole("button", { name: "Join support" }));
  hide();
  await act(async () => { complete(Response.json({ ...support, type: "channel" })); });
  expect(store.getState().chat.convs.support).toBeDefined();
  expect(navigate).not.toHaveBeenCalled();
});
