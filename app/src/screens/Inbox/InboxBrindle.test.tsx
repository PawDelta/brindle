/* @brindle in the Inbox: its own messages, the requests it passes on, and old supervisors' rows. */

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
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
const props = { client: {} as DaemonClient, navigate: vi.fn(), onRead: vi.fn(), stacked: false };
const closed = { open: false, onToggle: () => undefined };

const storeWith = (features: string[]) => {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", me: { sub: "u_me" }, features } });
  return store;
};

it.each([
  [{ kind: "brindle" }, "brindle", true],
  [{ kind: "supervisor", sub: "u_maya", handle: "maya" }, "@maya's session", false],
])("a message's row names its sender: %j", (sender, name, ai) => {
  render(<ChatRows row={rowOf("chat_answer", { sender })} {...props} {...closed} />);
  expect(screen.getByTestId("chat-row").getAttribute("aria-label")).toBe(name);
  expect(!!screen.queryByTestId("ai-badge")).toBe(ai);
});

it("opens a collapsed plan offer from the request listing without a separate read", async () => {
  const onToggle = vi.fn();
  render(<WorkRequestRow row={rowOf("chat_work_request", { request: "wr_plan", sender: { kind: "person", handle: "maya" } })}
    {...props} offerListed open={false} onToggle={onToggle} />);
  const open = await screen.findByRole("button", { name: "Open" });
  expect(screen.getByTestId("chat-row").getAttribute("aria-label")).toContain("asks you to take this plan");
  fireEvent.click(open);
  expect(onToggle).toHaveBeenCalled();
});

it("a row for a request @brindle passed on says it came through @brindle", () => {
  render(<StoreContext.Provider value={storeWith(["brindle"])}>
    <ChatRows row={rowOf("chat_told", { sender: { kind: "person", sub: "u_david", handle: "david" }, via: "brindle" })} {...props} {...closed} />
  </StoreContext.Provider>);
  expect(document.querySelector('[data-via="brindle"]')).toBeTruthy();
});

it.each([
  ["brindle", ["brindle"], true, "brindle"],
  [undefined, ["brindle"], false, undefined],
  ["brindle", [], false, "brindle"],
  [undefined, ["brindle"], false, "brindle"],
])("a work request's row says it came via %s, on a server with %j: %s (request via %s)", async (via, features, passed, requestVia) => {
  const client = {
    chatRequest: async () => ({ request: "wr_1", via: requestVia, mine: "assignee", actions: ["accept", "reject"] }),
    onBus: () => () => undefined,
    repos: async () => [],
  } as unknown as DaemonClient;
  const store = storeWith(features);
  const view = (open: boolean) => <StoreContext.Provider value={store}>
    <WorkRequestRow row={rowOf("chat_work_request", { request: "wr_1", waiting: true, sender: { kind: "person", sub: "u_david", handle: "david" }, via })}
      {...props} client={client} open={open} onToggle={() => undefined} />
  </StoreContext.Provider>;
  const { rerender } = render(view(false));
  const row = screen.getByTestId("chat-row");
  expect(!!row.querySelector('[data-via="brindle"]')).toBe(passed);
  rerender(view(true));
  await screen.findByRole("button", { name: "Accept" });
  const showsBrindle = passed || (features.includes("brindle") && requestVia === "brindle");
  expect(row.textContent?.match(/asks for work/g)).toHaveLength(1);
  expect(row.querySelectorAll('[data-via="brindle"]')).toHaveLength(showsBrindle ? 1 : 0);
});

it.each([["sender", "question"], [undefined, "work"]])("a waiting request row whose reader is its %s asks for %s", (request_role, asks) => {
  render(<StoreContext.Provider value={storeWith([])}>
    <WorkRequestRow row={rowOf("chat_work_request", { request: "wr_1", waiting: true, request_role })} {...props} open={false} onToggle={() => undefined} />
  </StoreContext.Provider>);
  expect(screen.getByTestId("chat-row").dataset.asks).toBe(asks);
});
