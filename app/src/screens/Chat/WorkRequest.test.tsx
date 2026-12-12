/* A request's card (Team chat a3 and l2; docs/design/team-chat/spec.md, sections 5.6 and 5.8). The daemon is
   mocked at the client boundary. Asserts state, roles and the calls made, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatRequestDTO } from "../../store/chat";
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
  const change = (next: ChatRequestDTO) => act(() => {
    now = next;
    for (const l of [...listeners]) l({ kind: "chat.changed", payload: { org: "o_acme", what: "request", request: next.request } });
  });
  return { client, change };
}

const agent = { kind: "agent", agent: "ag_1", name: "planner-bot" } as ChatRequestDTO["from"];
const waiting: ChatRequestDTO = { request: "wr_live", kind: "work", state: "submitted", from: agent, to: { sub: "u_me" }, title: "Rename the flag",
  mine: "assignee", actions: ["accept", "reject"], exchange: [] };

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
