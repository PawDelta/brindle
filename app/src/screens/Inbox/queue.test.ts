import { describe, expect, it } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import { seenAt } from "./items";
import { chatNotifies, rowsOf } from "./queue";

const reply: InboxItemDTO = {
  kind: "chat_thread_reply", reason: "replied", inbox_group: "from_team", item_key: "chat-thread:c_general:2", read: false,
  excerpt: "the cache is warm",
  chat: { key: "chat-thread:c_general:2", org: "o_acme", conv: "c_general", conv_name: "general", seq: 4, root: 2,
    sender: { kind: "person", sub: "u_jon", handle: "jon" }, sender_kind: "person" },
};

it("uses the feed timestamp, clamped to this window's clock", () => {
  const dated = { ...reply, created_at: 120 };
  expect(seenAt(dated, 180_000)).toBe(120_000);
  expect(seenAt(dated, 100_000)).toBe(100_000);
});

describe("the notification level decides notifications only", () => {
  it("lists a followed thread's reply in the Inbox at the default (mentions) level", () => {
    const rows = rowsOf([reply], "team", { notify: "mentions" });
    expect(rows.map((row) => row.kind)).toEqual(["chat_thread_reply"]);
  });

  it("does not notify for that reply at the mentions level, but does at all", () => {
    expect(chatNotifies(reply, { notify: "mentions" })).toBe(false);
    expect(chatNotifies(reply, { notify: "all" })).toBe(true);
  });
});
