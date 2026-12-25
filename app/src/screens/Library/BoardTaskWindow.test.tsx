import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient, type AnalysisDoc, type SharedDesign } from "../../api/client";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { LibraryBoard } from "./LibraryBoard";
import type { DesignRecord } from "./libraryStages";

afterEach(cleanup);

const first = { id: "index", title: "Move the segment reader", summary: "Read the new format.", kind: "plan" };
const second = { id: "search", title: "Improve query scoring", kind: "plan" };
const privatePlan = { id: "personal", title: "Private Library plan", kind: "plan", scope: { kind: "user", id: "me" } };
const groupPlan = { id: "team-plan", title: "Team Library plan", kind: "plan", scope: { kind: "group", id: "search" } };
const directPlan = { id: "direct-plan", title: "Direct Library share", kind: "plan", scope: { kind: "user", id: "alice" } };

const design = (doc: AnalysisDoc): SharedDesign => ({
  id: doc.id, title: doc.title!, created_at: 0, lede: "", markdown: "", me: "me", state: "open", rev: 1,
  session: "", queued: 0, decisions: [], sections: [], split: [], can_comment: true, threads: [],
});

function mount(records = new Map<string, DesignRecord>()) {
  const plans = new Map([first, second].map((doc) => [doc.id, design(doc)]));
  const rejected = new Set<string>();
  const receiptOnly = new Map<string, string>();
  const offline = new Set<string>();
  const pending = new Map<string, Promise<SharedDesign>>();
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "t", fetch: async (input, init) => {
    const path = new URL(String(input)).pathname.replace(/^\/v1/, "");
    const [, doc, action] = /^\/shared-designs\/([^/]+)(?:\/(.+))?$/.exec(path) ?? [];
    if (!action && plans.has(doc)) return offline.has(doc)
      ? Response.json({ error: { code: "offline", message: "Offline" } }, { status: 503 })
      : Response.json(await (pending.get(doc) ?? plans.get(doc)));
    if (action === "comments" && init?.method === "POST") {
      if (rejected.has(doc)) return Response.json({ error: { code: "failed", message: "Write failed" } }, { status: 500 });
      const body = JSON.parse(String(init.body));
      if (receiptOnly.has(doc)) {
        offline.add(doc);
        return Response.json({ id: doc, me: receiptOnly.get(doc), outbox: [
          { client_id: body.client_id, tail: "/comments", state: "waiting", body },
        ] });
      }
      const plan = plans.get(doc)!;
      const threads: SharedDesign["threads"] = [...(plan.threads ?? []), {
        id: 1, at: 1_800_000_000, author: "me", author_name: "Sam", kind: "comment", status: "open",
        rev: body.rev, anchor: body.anchor, text: body.text,
      }];
      const saved = { ...plan, threads };
      plans.set(doc, saved);
      return Response.json(saved);
    }
    if (path === "/analysis-docs/personal") return Response.json({ ...privatePlan, mentions: [], files: [], shared_with: [] });
    if (path === "/analysis-docs/team-plan") return Response.json({ ...groupPlan, mentions: [], files: [], shared_with: [] });
    if (path === "/analysis-docs/direct-plan") return Response.json({ ...directPlan, mentions: [], files: [], scopes: [directPlan.scope, { kind: "user", id: "me" }] });
    if (path === "/chat/library/unshared/links") return Response.json({
      links: [{ doc: "unshared", kind: "plan", title: "Authorized title", access: false, stage: "approved" }],
    });
    return Response.json({ error: { code: "not_found", message: "Not found" } }, { status: 404 });
  } });
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "acme", me: { sub: "me" } } });
  render(inTestStore(<LibraryBoard docs={[first, second]} queue={new Map()} records={records} folderOf={() => ({ label: "Search / Index", private: false })}
    onOpen={vi.fn()} taskClient={client} />, store));
  const card = (doc: AnalysisDoc) => screen.getByText(doc.title!).closest("button")!;
  return { plans, rejected, pending, receiptOnly, card };
}

it.each(["me", "another-account"])("handles a receipt-only comment response for %s", async (viewer) => {
  const { plans, card, receiptOnly } = mount();
  receiptOnly.set(first.id, viewer);
  plans.set(first.id, { ...design(first), split: [{ id: "copy", title: "Copy the index" }] });
  fireEvent.click(card(first));
  const window = within(screen.getByRole("dialog"));
  const input = await window.findByRole<HTMLTextAreaElement>("textbox", { name: "Plan comment" });
  const text = "Keep the old index until verification finishes.";
  fireEvent.change(input, { target: { value: text } });
  fireEvent.click(window.getByRole("button", { name: "Send" }));
  if (viewer === "me") {
    const waiting = within(await window.findByRole("list", { name: "Plan comments" })).getByText(text);
    expect(waiting.closest("li")?.querySelector('[data-state="waiting"]')).toBeTruthy();
    expect(input.value).toBe("");
  } else {
    await window.findByRole("alert");
    expect(input.value).toBe(text);
  }
  expect(window.getByRole("textbox", { name: "Plan comment" })).toBe(input);
  expect(window.getByText("Copy the index")).toBeTruthy();
});

it("posts to the selected plan and attaches only links the viewer can identify", async () => {
  const { plans, card } = mount();
  fireEvent.click(card(first));
  const window = within(screen.getByRole("dialog"));
  const comment = await window.findByRole("textbox", { name: "Plan comment" });
  const text = "See https://github.com/example/search/pull/419, brindle://doc/unshared, brindle://doc/personal, brindle://doc/team-plan and brindle://doc/direct-plan";
  fireEvent.change(comment, { target: { value: text } });
  fireEvent.click(window.getByRole("button", { name: "Send" }));
  expect(await within(await window.findByRole("list", { name: "Plan comments" })).findByText(text)).toBeTruthy();
  expect(plans.get(first.id)?.threads?.map((thread) => thread.text)).toEqual([text]);
  expect(plans.get(second.id)?.threads).toEqual([]);
  const attached = within(window.getByRole("region", { name: "Attached" }));
  expect(await attached.findByRole("button", { name: "example/search #419" })).toBeTruthy();
  const title = (await attached.findByText("Authorized title")).closest("li")!;
  expect(within(title).getByRole("button", { name: "Ask for access" })).toBeTruthy();
  expect(within(title).queryByText(/approved/i)).toBeNull();
  expect(attached.queryByText(privatePlan.title)).toBeNull();
  expect(await attached.findByRole("button", { name: groupPlan.title })).toBeTruthy();
  expect(await attached.findByRole("button", { name: directPlan.title })).toBeTruthy();
});

it("shows only the builder's reported states for a teammate's steps", async () => {
  const build = { at: 1, by: { id: "maya" }, rev: 1, state: "building" as const, total: 2, merged: 1,
    step_status: [{ id: "copy", state: "merged" }] };
  const { plans, card } = mount(new Map([[first.id, {
    design: { ownership: { author: { id: "maya" }, owner: { id: "maya" }, can: {}, build } },
  }]]));
  plans.set(first.id, { ...design(first), split: [
    { id: "copy", title: "Copy the index" },
    { id: "switch", title: "Switch readers", state: "queued" },
  ] });
  fireEvent.click(card(first));
  const steps = within(await screen.findByRole("region", { name: "Steps" }));
  expect(within(steps.getByText("Copy the index").closest("li")!).getByText("merged")).toBeTruthy();
  expect(within(steps.getByText("Switch readers").closest("li")!).queryByText("queued")).toBeNull();
});

it("drops a late read from the window that was closed before the next card opened", async () => {
  const { pending, card } = mount();
  let resolve!: (value: SharedDesign) => void;
  pending.set(first.id, new Promise((done) => { resolve = done; }));
  const trigger = card(first);
  fireEvent.click(trigger);
  const previous = screen.getByRole("dialog");
  fireEvent.keyDown(previous, { key: "Escape" });
  expect(document.activeElement).toBe(trigger);
  fireEvent.click(card(second));
  const window = within(screen.getByRole("dialog"));
  await window.findByRole("textbox", { name: "Plan comment" });
  await act(async () => { resolve({ ...design(first), lede: "Late details from the previous card" }); });
  expect(window.getByRole("heading", { name: second.title })).toBeTruthy();
  expect(window.queryByText("Late details from the previous card")).toBeNull();
});

it("keeps a failed comment through dismissal and returns focus to the card", async () => {
  const { rejected, card } = mount();
  rejected.add(first.id);
  const trigger = card(first);
  fireEvent.click(trigger);
  const dialog = screen.getByRole("dialog");
  const window = within(dialog);
  const comment = await window.findByRole<HTMLTextAreaElement>("textbox", { name: "Plan comment" });
  const text = "Can we measure the migration first?";
  fireEvent.change(comment, { target: { value: text } });
  fireEvent.click(window.getByRole("button", { name: "Send" }));
  await window.findByRole("alert");
  expect(comment.value).toBe(text);
  // Neither Escape in a field with text nor a selection dragged out onto the backdrop closes the window.
  fireEvent.keyDown(comment, { key: "Escape" });
  fireEvent.mouseDown(comment);
  fireEvent.click(dialog);
  expect(screen.getByRole("dialog")).toBe(dialog);
  fireEvent.mouseDown(dialog);
  fireEvent.click(dialog);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(trigger);
  fireEvent.click(trigger);
  const reopened = within(screen.getByRole("dialog"));
  expect((await reopened.findByRole<HTMLTextAreaElement>("textbox", { name: "Plan comment" })).value).toBe(text);
  fireEvent.click(reopened.getByRole("button", { name: "Close task window" }));
  expect(document.activeElement).toBe(trigger);
});
