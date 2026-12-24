/* @brindle in the Inbox: its own messages, the requests it passes on, and old supervisors' rows. */

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { ChatRows } from "./ChatRows";
import type { Row } from "./queue";
import { WorkRequestRow } from "./WorkRequestRow";

afterEach(cleanup);

const rowOf = (kind: string, chat: Record<string, unknown>): Row => ({ key: "k", part: "team", kind,
  items: [{ kind, reason: "Answered you", item_key: "k", read: false, inbox_group: "from_team",
    chat: { key: "k", org: "o_acme", conv: "c_general", seq: 4, ...chat } } as InboxItemDTO] } as Row);
const props = { client: {} as DaemonClient, navigate: vi.fn(), onRead: vi.fn() };

it.each([
  [{ kind: "brindle" }, "brindle"],
  [{ kind: "supervisor", sub: "u_maya", handle: "maya" }, "@maya's session"],
])("a message's row names its sender: %j", (sender, name) => {
  render(<ChatRows row={rowOf("chat_answer", { sender })} {...props} />);
  expect(screen.getByTestId("chat-row").getAttribute("aria-label")).toBe(name);
});

it.each([["brindle", true], [undefined, false]])("a work request's row says it came via %s", (via, passed) => {
  render(<WorkRequestRow row={rowOf("chat_work_request", { request: "wr_1", sender: { kind: "person", sub: "u_david", handle: "david" }, via })} {...props} />);
  expect(!!document.querySelector('[data-via="brindle"]')).toBe(passed);
  expect(!!document.querySelector('[data-field="only-you"]')).toBe(passed);
});
