import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { BusNote } from "../../api/client";
import type { ChatRequestDTO } from "../../store/chat";
import { chatWindow } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { AskTeammate } from "./AskTeammate";

afterEach(cleanup);

it("keeps a queued part recipient guarded across a stale loaded window and early request refresh", async () => {
  const store = createAppStore();
  const conv = { conv: "c_search", type: "channel" as const };
  store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: "me" }, conversations: [conv] } });
  store.dispatch({ type: "chat_open", conv: conv.conv });
  const opened = chatWindow(store.getState().chat, conv.conv)!.opened;
  store.dispatch({ type: "chat_page", conv: conv.conv, page: { messages: [], pending: [] }, gen: store.getState().chat.gen, asked: 0, opened });
  const chatMembers = vi.fn(async () => ({ members: [{ sub: "sam", name: "Sam", can_take_part: true }] }));
  let listener: ((event: BusNote) => void) | undefined;
  const onBus = (onEvent: (event: BusNote) => void) => { listener = onEvent; return () => { listener = undefined; }; };
  const chatRequests = vi.fn(async () => ({ requests: [], more: false }));
  const offer = vi.fn(async () => ({ client_id: "part-request", conv: conv.conv, state: "waiting" as const }));
  render(<StoreContext.Provider value={store}><AskTeammate client={{ chatMembers, chatRequests, onBus, chatAskTeammate: vi.fn() }}
    docId="doc_plan" title="Plan" convs={[conv]} conversation={conv.conv}
    panel account={{ org: "team", sub: "me", gen: store.getState().chat.gen }}
    part={{ id: "schema", offer }} /></StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate" }));
  fireEvent.click(await screen.findByRole("radio", { name: "Sam" }));
  fireEvent.click(screen.getByRole("button", { name: "Ask" }));
  await waitFor(() => expect(offer).toHaveBeenCalled());
  await act(async () => listener?.({ kind: "chat.changed", payload: { org: "team", what: "request" } }));
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate" }));
  expect((await screen.findByRole<HTMLInputElement>("radio", { name: /Sam/ })).disabled).toBe(true);
  expect(chatRequests).toHaveBeenCalled();
});

it("offers nobody when the roster has no plan eligibility and still offers to open sharing", async () => {
  const store = createAppStore();
  const conv = { conv: "c_search", type: "channel" as const };
  store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: "me" }, conversations: [conv] } });
  const chat = store.getState().chat;
  const onShare = vi.fn();
  const chatMembers = vi.fn(async () => ({ members: [{ sub: "other", name: "Other" }] }));
  const chatAskTeammate = vi.fn();
  render(<StoreContext.Provider value={store}><AskTeammate client={{ chatMembers, chatAskTeammate }}
    docId="doc_plan" title="Plan" convs={[conv]} conversation={conv.conv} onShare={onShare}
    account={{ org: "team", sub: "me", gen: chat.gen }} /></StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate…" }));
  const share = await screen.findByRole("button", { name: "Open the plan to share it" });
  expect(screen.queryByRole("radio")).toBeNull();
  expect((screen.getByRole("button", { name: "Ask" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(share);
  expect(onShare).toHaveBeenCalled();
});

it("keeps the panel action available and disables recipients until their offers settle", async () => {
  const store = createAppStore();
  const conv = { conv: "c_search", type: "channel" as const };
  store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: "me" }, conversations: [conv] } });
  const chatMembers = vi.fn(async () => ({ members: [
    { sub: "jon", name: "Jon Park", can_take_plan: true }, { sub: "wei", name: "Wei Chen", can_take_plan: true },
  ] }));
  const offer = (sub: string, name: string): ChatRequestDTO =>
    ({ request: sub, offer: "plan", state: "submitted", to: { sub, name }, about: { plan: "doc_plan" } });
  let offers = [offer("jon", "Jon Park")];
  let listUnavailable = false;
  let listener: ((event: BusNote) => void) | undefined;
  const chatRequests = vi.fn(async () => {
    if (listUnavailable) throw new Error("unavailable");
    return { requests: offers, more: false };
  });
  const chatAskTeammate = vi.fn(async () => {
    listUnavailable = true;
    return { client_id: "k", conv: conv.conv, state: "sent" as const };
  });
  const onBus = (onEvent: (event: BusNote) => void) => {
    listener = onEvent;
    return () => { listener = undefined; };
  };
  render(<StoreContext.Provider value={store}><AskTeammate client={{ chatMembers, chatAskTeammate, chatRequests, onBus }}
    docId="doc_plan" title="Plan" convs={[conv]} conversation={conv.conv} panel
    account={{ org: "team", sub: "me", gen: store.getState().chat.gen }} /></StoreContext.Provider>);
  await screen.findByText("Asked Jon");
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate" }));
  const picker = within(screen.getByRole("group", { name: "Ask a teammate to take it" }));
  const radio = await picker.findByRole<HTMLInputElement>("radio", { name: "Wei Chen" });
  expect(screen.getByRole("group", { name: "Ask a teammate to take it" }).contains(document.activeElement)).toBe(true);
  expect(picker.getByRole<HTMLInputElement>("radio", { name: /Jon Park/ }).disabled).toBe(true);
  const row = radio.closest("label")!;
  expect(row.querySelector('[data-avatar="person"]')).toBeTruthy();
  fireEvent.click(radio);
  expect(radio.checked).toBe(true);
  expect(row.querySelector("svg")).toBeTruthy();
  expect(picker.getByRole("textbox", { name: "Add a note" })).toBeTruthy();
  fireEvent.click(picker.getByRole("button", { name: "Ask" }));
  await screen.findByText("Asked Jon and Wei");
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate" }));
  expect((await screen.findByRole<HTMLInputElement>("radio", { name: /Wei Chen/ })).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Ask a teammate" }));
  listUnavailable = false;
  offers = [offer("jon", "Jon Park")];
  await act(async () => listener?.({ kind: "chat.changed", payload: { org: "team", what: "request" } }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Asked Jon"));
  offers = [];
  await act(async () => listener?.({ kind: "chat.changed", payload: { org: "team", what: "request" } }));
  expect(screen.queryByRole("status")).toBeNull();
});
