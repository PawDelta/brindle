/* A request's card (Team chat a3 and l2; docs/design/team-chat/spec.md, sections 5.6 and 5.8). The daemon is
   mocked at the client boundary. Asserts state, roles and the calls made, never wording. */

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatRequestDTO } from "../../store/chat";
import { WorkRequest } from "./WorkRequest";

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
