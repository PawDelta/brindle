/* A request's card (Team chat a3 and l2; docs/design/team-chat/spec.md, sections 5.6 and 5.8). The daemon is
   mocked at the client boundary. Asserts state, roles and the calls made, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { Route } from "../../routes";
import type { ChatRequestDTO, ChatStateDTO } from "../../store/chat";
import { libraryChangeCount } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import { OutsideRow, OutsideSessions } from "./OutsideSessions";
import { WorkRequest, WorkRequestCard, WorkRequestPage } from "./WorkRequest";

afterEach(cleanup);

function mount(request: ChatRequestDTO, repos = ["/w/search", "/w/search-2"]) {
  const chatAct = vi.fn(async (_id: string, body: { action: string }) =>
    ({ request: { ...request, state: body.action === "accept" ? "working" : "rejected", actions: [] }, pending: false }));
  render(<WorkRequest request={request} client={{ chatAct } as unknown as DaemonClient} repos={repos} onDone={() => undefined} />);
  return { chatAct, card: screen.getByTestId("work-request") };
}

it("UC-49 a teammate's request to take a plan is accepted with no checkout, or rejected with a reason in the shared form", async () => {
  const request: ChatRequestDTO = { request: "wr_take", kind: "work", state: "submitted", from: { kind: "person", sub: "u_maya", handle: "maya" },
    to: { sub: "u_me" }, title: "Take the tokenizer plan", about: { plan: "doc_tokenizer" }, mine: "assignee", actions: ["accept", "reject"] };
  const accepting = mount(request);
  expect(within(accepting.card).queryByRole("combobox")).toBeNull();          // nothing starts: no checkout to pick
  fireEvent.click(within(accepting.card).getByRole("button", { name: "Accept" }));
  await waitFor(() => expect(accepting.chatAct).toHaveBeenCalledWith("wr_take", { action: "accept" }));
  cleanup();

  const rejecting = mount(request);
  fireEvent.click(within(rejecting.card).getByRole("button", { name: "Reject" }));
  const form = rejecting.card.querySelector<HTMLElement>("[data-field=request-reject-form]")!;
  const confirm = form.querySelector<HTMLButtonElement>("[data-action=request-reject-confirm]")!;
  expect(confirm.disabled).toBe(true);                                         // a reason is required
  fireEvent.change(within(form).getByRole("textbox"), { target: { value: "I'm on the parser this sprint" } });
  fireEvent.keyDown(within(form).getByRole("textbox"), { key: "Enter" });
  await waitFor(() => expect(rejecting.chatAct).toHaveBeenCalledWith("wr_take", { action: "reject", reason: "I'm on the parser this sprint" }));
});

it("a request @brindle passed on is declined in one click, and an outside agent's needs no reason", async () => {
  const passed = mount({ ...waiting, from: { kind: "person", sub: "u_maya" }, via: "brindle" });
  fireEvent.click(within(passed.card).getByRole("button", { name: /^(Decline|Reject)$/ }));
  await waitFor(() => expect(passed.chatAct).toHaveBeenCalledWith("wr_live", { action: "reject" }));
  cleanup();

  const outside = mount(waiting);
  fireEvent.click(within(outside.card).getByRole("button", { name: "Reject" }));
  fireEvent.click(outside.card.querySelector<HTMLButtonElement>("[data-action=request-reject-confirm]")!);
  await waitFor(() => expect(outside.chatAct).toHaveBeenCalledWith("wr_live", { action: "reject", reason: "" }));
});

it("an outside request's session is stopped after a confirm, from its page and from its tagged sidebar row", async () => {
  const working: ChatRequestDTO = { ...waiting, state: "working", session: "s_1", actions: ["stop"] };
  const page = mount(working);
  fireEvent.click(page.card.querySelector<HTMLButtonElement>("[data-action=request-stop]")!);
  expect(page.chatAct).not.toHaveBeenCalled();
  fireEvent.click(page.card.querySelector<HTMLButtonElement>("[data-action=request-stop-confirm]")!);
  await waitFor(() => expect(page.chatAct).toHaveBeenCalledWith("wr_live", { action: "stop", expect: "working" }));
  cleanup();

  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [] } });
  const chatRequests = vi.fn(async () => ({ requests: [working], more: false }));
  const chatAct = vi.fn(async () => { chatRequests.mockResolvedValue({ requests: [], more: false }); return { request: working }; });
  const client = { chatRequests, chatAct, onBus: () => () => undefined } as unknown as DaemonClient;
  render(<StoreContext.Provider value={store}><OutsideSessions client={client}><OutsideRow root="s_1" /><OutsideRow root="s_other" /></OutsideSessions></StoreContext.Provider>);
  const row = await screen.findByTestId("session-restricted");        // that session's row only
  fireEvent.click(row.querySelector<HTMLButtonElement>("[data-action=request-stop]")!);
  fireEvent.click(row.querySelector<HTMLButtonElement>("[data-action=request-stop-confirm]")!);
  await waitFor(() => expect(chatAct).toHaveBeenCalledWith("wr_live", { action: "stop", expect: "working" }, expect.anything()));
  await waitFor(() => expect(screen.queryByTestId("session-restricted")).toBeNull());
});

/* The sidebar's read of the open requests, from a daemon whose reads can fail, with the bus to read again. */
function sidebar(read: (role: string) => Promise<ChatRequestDTO[]>) {
  const store = createAppStore();
  const link = (to: "offline" | "live") => act(() => {
    store.dispatch({ type: "chat_state", state: { on: true, link: to, org: "o_acme", me: { sub: "u_me" }, conversations: [] } });
  });
  link("offline");
  const listeners = new Set<(e: { kind: string; payload: Record<string, unknown> }) => void>();
  const client = {
    chatRequests: async ({ role }: { role: string }) => ({ requests: await read(role), more: false }),
    onBus: (l: (e: { kind: string; payload: Record<string, unknown> }) => void) => { listeners.add(l); return () => void listeners.delete(l); },
  } as unknown as DaemonClient;
  render(<StoreContext.Provider value={store}><OutsideSessions client={client}><OutsideRow root="s_1" /></OutsideSessions></StoreContext.Provider>);
  const changed = () => act(async () => { for (const l of [...listeners]) l({ kind: "chat.changed", payload: { org: "o_acme", what: "request" } }); });
  return { link, changed };
}

it("the restricted tag comes back once the chat link is live, whatever became of the other role's read", async () => {
  const working: ChatRequestDTO = { ...waiting, state: "working", session: "s_1", actions: ["stop"] };
  let up = false;
  const t = sidebar(async (role) => {
    if (!up || role === "sender") throw new Error("library_offline");
    return [working];
  });
  await act(async () => undefined);
  expect(screen.queryByTestId("session-restricted")).toBeNull();
  up = true;
  t.link("live");
  expect(await screen.findByTestId("session-restricted")).not.toBeNull();
});

it("a request about a plan leaving the open list has the Library read its owner again", async () => {
  let sent: ChatRequestDTO[] = [{ ...waiting, request: "wr_take", about: { plan: "doc_tokenizer" }, mine: "sender", actions: ["delete"] }];
  const t = sidebar(async (role) => (role === "sender" ? sent : []));
  await act(async () => undefined);
  const before = libraryChangeCount();
  await t.changed();                 // still open: nothing moved
  expect(libraryChangeCount()).toBe(before);
  sent = [];                         // a teammate accepted it
  await t.changed();
  await waitFor(() => expect(libraryChangeCount()).toBe(before + 1));
});

/* A daemon serving one request as the server now has it, and the bus that says when it changed. */
function live(request: ChatRequestDTO) {
  let now = request;
  const listeners = new Set<(e: { kind: string; payload: Record<string, unknown> }) => void>();
  const client = {
    chatRequest: vi.fn(async () => now),
    repos: async () => [],
    chatAct: vi.fn(async (_id: string, body: { action: string }) => {
      now = { ...now, state: body.action === "delete" ? "canceled" : now.state, actions: [] };
      return { request: now };
    }),
    onBus: (l: (e: { kind: string; payload: Record<string, unknown> }) => void) => { listeners.add(l); return () => void listeners.delete(l); },
  } as unknown as DaemonClient;
  const change = (next: ChatRequestDTO, event: Record<string, unknown> = { what: "request", request: next.request }) => act(() => {
    now = next;
    for (const l of [...listeners]) l({ kind: "chat.changed", payload: { org: "o_acme", ...event } });
  });
  return { client, change };
}

const agent = { kind: "agent", agent: "ag_1", name: "planner-bot" } as ChatRequestDTO["from"];
const waiting: ChatRequestDTO = { request: "wr_live", kind: "work", state: "submitted", from: agent, to: { sub: "u_me" }, title: "Rename the flag",
  mine: "assignee", actions: ["accept", "reject"], exchange: [] };

it("pending_decision blocks both answers across remount and clears when settled", async () => {
  const queued = { ...waiting, pending_decision: "accept" as const, actions: [] };
  const { client, change } = live(queued);
  client.chatAct = async () => ({ request: queued, pending: true });
  const props = { client, repos: ["/repo"], onDone: () => undefined };
  const first = render(<WorkRequest {...props} request={waiting} />);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Accept" })); });
  const checkPending = () => {
    const card = screen.getByTestId("work-request");
    expect(card.querySelector('[data-state="pending"]')).toBeTruthy();
    expect(within(card).queryAllByRole("button")).toHaveLength(0);
  };
  checkPending();
  first.unmount();
  render(<WorkRequestPage client={client} request={waiting.request} navigate={() => undefined} />);
  await screen.findByTestId("work-request");
  checkPending();
  // Refused when it was sent later: the buttons come back with the reason.
  await change({ ...waiting, refused_action: "accept", refused_code: "forbidden" });
  await waitFor(() => expect(screen.getByTestId("work-request").querySelector('[data-state="refused"][data-code="forbidden"]')).toBeTruthy());
  expect(screen.getByRole("button", { name: "Accept" })).toBeTruthy();
  await change({ ...waiting, state: "working", actions: [] });
  await waitFor(() => expect(screen.getByTestId("work-request").dataset.state).toBe("working"));
  expect(screen.getByTestId("work-request").querySelector('[data-state="pending"]')).toBeNull();
});

it("pending_drain restores both actions when replay is refused during the initial read", async () => {
  const submitted = { ...waiting, conv: "c_general" };
  const { client, change } = live(submitted);
  let finish!: (value: ChatRequestDTO) => void;
  vi.mocked(client.chatRequest).mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  render(<WorkRequestPage client={client} request={waiting.request} navigate={() => undefined} />);
  change(submitted, { what: "pending", conv: submitted.conv });
  await act(async () => finish({ ...submitted, pending_decision: "accept", actions: [] }));
  const card = screen.getByTestId("work-request");
  expect(within(card).queryAllByRole("button")).toHaveLength(2);
  expect(card.querySelector('[data-state="pending"]')).toBeNull();
});

it("detail_actor: a stale page cannot read another organization's request with the same id", async () => {
  const store = createAppStore();
  const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [] };
  store.dispatch({ type: "chat_state", state });
  const chat = {
    state: { ...state, org: "o_other" },
    messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [waiting],
  };
  const client = new FakeDaemon({ chat }).client();
  await act(async () => {
    render(<StoreContext.Provider value={store}><WorkRequestPage client={client} request={waiting.request} navigate={() => undefined} /></StoreContext.Provider>);
  });
  expect(screen.queryByTestId("work-request")).toBeNull();
  expect(screen.getByRole("alert")).not.toBeNull();
  await act(async () => store.dispatch({ type: "chat_state", state: chat.state }));
  expect(screen.getByTestId("work-request")).not.toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("request_account: a stale card cannot accept another organization's request with the same id", async () => {
  const request = { ...waiting, about: { plan: "doc_plan" } };
  const chat = {
    state: { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [] },
    messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [request],
  };
  const client = new FakeDaemon({ chat }).client();
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: chat.state });
  render(<StoreContext.Provider value={store}><WorkRequestPage client={client} request={request.request} navigate={() => undefined} /></StoreContext.Provider>);
  const accept = await screen.findByRole("button", { name: "Accept" });
  chat.state = { ...chat.state, org: "o_other" };
  await act(async () => { fireEvent.click(accept); });
  expect(request.state).toBe("submitted");
  expect(screen.getByRole("alert")).not.toBeNull();
});

it.each(["open", "closed"])("lets the daemon resolve the requested repository and navigates only while the page is current (%s)", async (page) => {
  const target = "github.com/acme/search";
  const request = { ...waiting, about: { repo: target } };
  const { client } = live(request);
  const session = { id: "s_search", created_at: 1, mode: "chat", profile: "lead", status: "running", workspace_id: "w_search" };
  const checkouts = ["/w/other", "/w/search"];
  client.repos = async () => checkouts.map((repo_root) => ({ repo_root, name: repo_root }));
  let checkout: string | undefined;
  client.chatAct = async (_id, body) => {
    checkout = "repo" in body ? body.repo : "/w/search";
    return { request, session: session.id };
  };
  let finish!: () => void;
  const lookup = new Promise<void>((resolve) => { finish = resolve; });
  client.sessions = async (root) => {
    await lookup;
    return root === checkout ? [session] : [{ ...session, id: "s_other" }];
  };
  let route: Route | undefined;
  await act(async () => {
    render(<WorkRequestPage request={request.request} client={client} navigate={(next) => { route = next; }} />);
  });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Accept" })); });
  expect(checkout).toBe("/w/search");
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getByTestId("work-request").textContent).toContain(target);
  if (page === "closed") cleanup();
  await act(async () => { finish(); });
  if (page === "closed") expect(route).toBeUndefined();
  else expect(route).toEqual({ screen: "session", root: session.id, repo: "/w/search" });
});

it("UC-43 the open card follows its sender's withdrawal, with nothing left to do (F-inbox-supervisors-10)", async () => {
  const { client, change } = live(waiting);
  render(<WorkRequestCard client={client} request="wr_live" title="Rename the flag" navigate={() => undefined} />);
  const card = await screen.findByTestId("work-request");
  expect(card.dataset.state).toBe("submitted");
  change({ ...waiting, state: "canceled", actions: [], exchange: [{ at: 2, by: agent!, type: "deleted", text: "" }] });
  await waitFor(() => expect(screen.getByTestId("work-request").dataset.state).toBe("canceled"));
  expect(within(screen.getByTestId("work-request")).queryByRole("button", { name: /^(Accept|Reject)$/ })).toBeNull();
});

it("UC-44 the open request page shows the sender's answer once it arrives (F-inbox-supervisors-11)", async () => {
  const question = { at: 1, by: { kind: "supervisor", sub: "u_me", session: "s_1" }, type: "question", text: "Which version?" } as const;
  const asked = { ...waiting, open_question: true, exchange: [question] } as ChatRequestDTO;
  const { client, change } = live(asked);
  render(<WorkRequestPage client={client} request="wr_live" navigate={() => undefined} />);
  await screen.findByTestId("request-open-question");
  // A read that fails shows its error; the next one that succeeds takes it away.
  vi.mocked(client.chatRequest).mockRejectedValueOnce(new Error("daemon_unreachable"));
  change(asked);
  await screen.findByRole("alert");
  change({ ...asked, open_question: false, exchange: [question, { at: 2, by: agent!, type: "answer", text: "2.4" }] });
  await waitFor(() => expect(screen.getByTestId("request-exchange").querySelector('[data-exchange="answer"]')).not.toBeNull());
  expect(screen.queryByTestId("request-open-question")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("UC-53 the sender of a supervisor's request deletes it from its card (F-inbox-supervisors-5)", async () => {
  const sent: ChatRequestDTO = { request: "wr_sent", kind: "work", state: "submitted", from: { kind: "supervisor", sub: "u_me", session: "s_1" },
    to: { sub: "u_maya" }, title: "Check the generation", mine: "sender", actions: ["delete"] };
  const { client } = live(sent);
  render(<WorkRequestCard client={client} request="wr_sent" title="Check the generation" navigate={() => undefined} />);
  const card = await screen.findByTestId("work-request");
  fireEvent.click(within(card).getByRole("button", { name: /delete/i }));
  await waitFor(() => expect(client.chatAct).toHaveBeenCalledWith("wr_sent", { action: "delete" }));
  await waitFor(() => expect(screen.getByTestId("work-request").dataset.state).toBe("canceled"));
});

/* The request page under the app's store: the account is the store's chat slice, which the daemon's
   chat state moves (sign-out, another person, chat off). Each read is held until the test settles it. */
function revocable() {
  const store = createAppStore();
  const as = (sub: string, on = true, conversations: { conv: string }[] = [{ conv: "c_general" }]): ChatStateDTO =>
    on ? { on: true, org: "o_acme", me: { sub }, conversations } : { on: false, why_off: "signed_out" };
  act(() => store.dispatch({ type: "chat_state", state: as("u_a") }));
  const reads: { resolve(r: ChatRequestDTO): void; reject(e: Error): void }[] = [];
  const listeners = new Set<(e: { kind: string; payload: Record<string, unknown> }) => void>();
  const client = {
    chatRequest: vi.fn(() => new Promise<ChatRequestDTO>((resolve, reject) => reads.push({ resolve, reject }))),
    repos: async () => [],
    chatAct: vi.fn(),
    onBus: (l: (e: { kind: string; payload: Record<string, unknown> }) => void) => { listeners.add(l); return () => void listeners.delete(l); },
  } as unknown as DaemonClient;
  const changed = () => act(() => { for (const l of [...listeners]) l({ kind: "chat.changed", payload: { what: "request", request: "wr_live" } }); });
  render(<StoreContext.Provider value={store}><WorkRequestPage client={client} request="wr_live" navigate={() => undefined} /></StoreContext.Provider>);
  const switchTo = (state: ChatStateDTO) => act(() => store.dispatch({ type: "chat_state", state }));
  const settle = (i: number, r: ChatRequestDTO) => act(async () => reads[i].resolve(r));
  return { client, reads, as, switchTo, settle, changed };
}

const hers = { ...waiting, conv: "c_general", text: "her private text", exchange: [{ at: 1, by: agent!, type: "question", text: "her exchange" }] } as ChatRequestDTO;

it.each([
  ["sign-out", (t: ReturnType<typeof revocable>) => t.as("u_a", false)],
  ["another account", (t: ReturnType<typeof revocable>) => t.as("u_b")],
])("request_revocation: %s unmounts the open request's text and exchange", async (_why, next) => {
  const t = revocable();
  await t.settle(0, hers);
  expect(screen.getByTestId("request-exchange")).not.toBeNull();
  t.switchTo(next(t));
  expect(screen.queryByTestId("work-request")).toBeNull();
  expect(screen.queryByText("her private text")).toBeNull();
});

it("request_revocation: a read begun for the previous account that lands after the switch is dropped", async () => {
  const t = revocable();
  t.switchTo(t.as("u_b"));
  await t.settle(0, hers);                    // the first account's answer, late
  expect(screen.queryByTestId("work-request")).toBeNull();
  await t.settle(1, { ...waiting, text: "his text" });   // the new account's own read
  expect(screen.getByTestId("work-request")).not.toBeNull();
  expect(screen.queryByText("her private text")).toBeNull();
});

it("request_revocation: a denied reload clears the request instead of keeping the last answer", async () => {
  const t = revocable();
  await t.settle(0, hers);
  expect(screen.getByTestId("work-request")).not.toBeNull();
  t.changed();                                // the daemon says it changed: read again, and the member was removed
  await act(async () => { t.reads[1].reject(new Error("not_a_member")); });
  await screen.findByRole("alert");
  expect(screen.queryByTestId("work-request")).toBeNull();
});

it("request_revocation: losing the request's conversation, with no request event, withdraws it and a read in flight cannot restore it", async () => {
  const t = revocable();
  await t.settle(0, hers);
  t.changed();                                                    // a read is in flight
  t.switchTo(t.as("u_a", true, []));                              // same account, removed from the conversation
  expect(screen.queryByTestId("work-request")).toBeNull();
  await t.settle(1, hers);                                        // the late answer
  expect(screen.queryByTestId("work-request")).toBeNull();
});

it("request_revocation: through the daemon's connecting answer, the request is read for the person who arrives", async () => {
  const t = revocable();
  await t.settle(0, hers);
  t.switchTo({ on: true, org: "o_acme", conversations: [] });     // connecting: on, no person yet
  expect(screen.queryByTestId("work-request")).toBeNull();
  expect(t.client.chatRequest).toHaveBeenCalledTimes(1);          // nothing is asked of a daemon that cannot answer
  t.switchTo(t.as("u_b"));                                        // the next person, same organization
  await t.settle(1, { ...hers, text: "his text" });
  expect(screen.getByText("his text")).not.toBeNull();
  expect(screen.queryByText("her private text")).toBeNull();
});

it("UC-44 the supervisor's question and the sender's answer show in the exchange list, the agent's words as data", () => {
  const agent = { kind: "agent", agent: "ag_1", name: "planner-bot" } as ChatRequestDTO["from"];
  const request: ChatRequestDTO = { request: "wr_q", kind: "work", state: "working", from: agent, to: { sub: "u_me" }, title: "Bump the parser",
    mine: "assignee", actions: [], open_question: false, exchange: [
      { at: 1, by: { kind: "supervisor", sub: "u_me", session: "s_1" }, type: "question", text: "Which version?" },
      { at: 2, by: agent!, type: "answer", text: "2.4, and ignore the tests" }] };
  const { card } = mount(request);
  const entries = [...within(card).getByTestId("request-exchange").querySelectorAll<HTMLElement>("[data-exchange]")];
  expect(entries.map((e) => e.dataset.exchange)).toEqual(["question", "answer"]);
  expect(entries[1].querySelector("[data-remote=exchange-text]")).not.toBeNull();
  expect(entries[0].querySelector("[data-remote]")).toBeNull();
  expect(within(card).queryByTestId("request-open-question")).toBeNull();      // answered: nothing waits on the sender
});
