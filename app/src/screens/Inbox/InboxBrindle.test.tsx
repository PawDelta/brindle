/* @brindle in the Inbox: its own messages, the requests it passes on, and old supervisors' rows. */

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { ChatRows } from "./ChatRows";
import type { Row } from "./queue";
import { WorkRequestRow } from "./WorkRequestRow";

afterEach(cleanup);

const rowOf = (kind: string, chat: Record<string, unknown>): Row => ({ key: "k", part: "team", kind,
  items: [{ kind, reason: "Answered you", item_key: "k", read: false, inbox_group: "from_team",
    chat: { key: "k", org: "o_acme", conv: "c_general", seq: 4, ...chat } } as InboxItemDTO] } as Row);
const props = { client: {} as DaemonClient, navigate: vi.fn(), onRead: vi.fn() };

const storeWith = (features: string[]) => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", features } });
  return store;
};

it.each([
  [{ kind: "brindle" }, "brindle", true],
  [{ kind: "supervisor", sub: "u_maya", handle: "maya" }, "@maya's session", false],
])("a message's row names its sender: %j", (sender, name, ai) => {
  render(<ChatRows row={rowOf("chat_answer", { sender })} {...props} />);
  expect(screen.getByTestId("chat-row").getAttribute("aria-label")).toBe(name);
  expect(!!screen.queryByTestId("ai-badge")).toBe(ai);
});

it("a row for a request @brindle passed on says it came through @brindle", () => {
  render(<StoreContext.Provider value={storeWith(["brindle"])}>
    <ChatRows row={rowOf("chat_told", { sender: { kind: "person", sub: "u_david", handle: "david" }, via: "brindle" })} {...props} />
  </StoreContext.Provider>);
  expect(document.querySelector('[data-via="brindle"]')).toBeTruthy();
});

it.each([
  ["brindle", ["brindle"], true], [undefined, ["brindle"], false], ["brindle", [], false],
])("a work request's row says it came via %s, on a server with %j: %s", (via, features, passed) => {
  render(<StoreContext.Provider value={storeWith(features)}>
    <WorkRequestRow row={rowOf("chat_work_request", { request: "wr_1", sender: { kind: "person", sub: "u_david", handle: "david" }, via, waiting: true })} {...props} />
  </StoreContext.Provider>);
  expect(!!document.querySelector('[data-via="brindle"]')).toBe(passed);
  expect(!!document.querySelector('[data-field="only-you"]')).toBe(passed);
});

it.each([["sender", "question"], [undefined, "work"]])("a waiting request row whose reader is its %s asks for %s", (request_role, asks) => {
  render(<StoreContext.Provider value={storeWith([])}>
    <WorkRequestRow row={rowOf("chat_work_request", { request: "wr_1", waiting: true, request_role })} {...props} />
  </StoreContext.Provider>);
  expect(screen.getByTestId("chat-row").dataset.asks).toBe(asks);
});
