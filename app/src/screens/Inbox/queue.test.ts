import { describe, expect, it, vi } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import { permission } from "../../test/fixtures";
import { seenAt } from "./items";
import { activeRows, chatNotifies, clearRow, clearedSig, hiddenByTriage, resetTriage, rowsOf } from "./queue";

const reply: InboxItemDTO = {
  kind: "chat_thread_reply", reason: "replied", inbox_group: "from_team", item_key: "chat-thread:c_general:2", read: false,
  excerpt: "the cache is warm",
  chat: { key: "chat-thread:c_general:2", org: "o_acme", conv: "c_general", conv_name: "general", seq: 4, root: 2,
    sender: { kind: "person", sub: "u_jon", handle: "jon" }, sender_kind: "person" },
};

it("brings a cleared permission back the next day while it is still pending", () => {
  vi.useFakeTimers();
  try {
    vi.setSystemTime(new Date(2026, 5, 10, 12));
    resetTriage();
    const [row] = rowsOf([permission], "wait");
    clearRow(row.key, clearedSig(row));
    expect(hiddenByTriage(row)).toBe(true);
    // The Inbox's own grey line (the settled map) lapses too, while the row is still pending.
    const settled = new Map([[row.key, clearedSig(row)]]);
    expect(activeRows([permission], "wait", settled)).toHaveLength(0);
    vi.setSystemTime(new Date(2026, 5, 11, 12));
    expect(hiddenByTriage(row)).toBe(false);
    expect(activeRows([permission], "wait", settled)).toHaveLength(1);
  } finally {
    resetTriage();
    vi.useRealTimers();
  }
});

it("uses the feed timestamp, clamped to this window's clock", () => {
  const dated = { ...reply, created_at: 120 };
  expect(seenAt(dated, 180_000)).toBe(120_000);
  expect(seenAt(dated, 100_000)).toBe(100_000);
});

it("orders paused work ahead of waiting workers and ready work, oldest first within a level", () => {
  const items: InboxItemDTO[] = [
    { kind: "pr_ready", reason: "ready", created_at: 1 },
    { kind: "question", reason: "newer", created_at: 30 },
    { kind: "paused", reason: "paused", created_at: 40 },
    { kind: "question", reason: "older", created_at: 20 },
  ];
  expect(rowsOf(items, "wait").map((row) => row.items[0].reason)).toEqual(["paused", "older", "newer", "ready"]);
});

it("keeps dated questions ordered when another question has no timestamp", () => {
  const items: InboxItemDTO[] = [
    { kind: "question", reason: "new", agent_id: "new", created_at: 20 },
    { kind: "question", reason: "unknown", agent_id: "unknown" },
    { kind: "question", reason: "old", agent_id: "old", created_at: 10 },
  ];
  expect(rowsOf(items, "wait").map((row) => row.items[0].reason)).toEqual(["old", "new", "unknown"]);
});

it("prioritizes the decision holding the most queued work", () => {
  const items: InboxItemDTO[] = [
    { kind: "question", reason: "one", agent_id: "one", created_at: 1 },
    { kind: "plan_paused", reason: "two", agent_id: "two", held_tasks: 2, created_at: 2 },
    { kind: "plan_paused", reason: "four", agent_id: "four", held_tasks: 4, created_at: 3 },
    { kind: "paused", reason: "session", agent_id: "session", created_at: 4 },
  ];
  expect(rowsOf(items, "wait").map((row) => row.items[0].reason)).toEqual(["session", "four", "two", "one"]);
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
