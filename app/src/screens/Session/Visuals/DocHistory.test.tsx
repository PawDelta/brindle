import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DocHistoryEntry, DocRevisionComparison } from "../../../api/client";
import { DocHistoryComparison, DocumentHistory, LastRelease, type HistoryClient } from "./DocHistory";

afterEach(cleanup);

const comparison = (rev: number): DocRevisionComparison => ({
  revision: { rev, lede: "", sections: [{ id: "summary", title: "Summary", kind: "markdown", markdown: "🦊 The new text." }], markdown: "", decisions: [], split: [] },
  previous: { rev: rev - 1, lede: "", sections: [{ id: "summary", title: "Summary", kind: "markdown", markdown: "🦊 The old text." }], markdown: "", decisions: [], split: [] },
  changes: [
    { section: "summary", before: { title: "Summary", markdown: "🦊 The old text." }, after: { title: "Summary", markdown: "🦊 The new text." }, spans: [
      { kind: "replace", before_start: 6, before_end: 9, start: 6, end: 9, before: "old", after: "new" },
    ] },
    { section: "removed", before: { title: "Removed", markdown: "Earlier passage" }, after: null, spans: [
      { kind: "delete", before_start: 0, before_end: 15, start: 0, end: 0, before: "Earlier passage", after: "" },
    ] },
  ],
});
const events: DocHistoryEntry[] = [
  { id: "r2", kind: "revision", actor: "supervisor", at: 2, rev: 2, version: null },
  { id: "s2", kind: "sign_off", actor: "teammate:Dana", at: 4, rev: 2, version: 8 },
  { id: "f2", kind: "freeze", actor: "person", at: 3, rev: 2, version: 8 },
  { id: "r3", kind: "revision", actor: "person", at: 5, rev: 3, version: null },
  { id: "o2", kind: "reopen", actor: "person", at: 6, rev: 2, version: 8 },
];
const settle = async () => { await act(async () => {}); };

it("asks before restoring an older revision and sends the confirmed revision pair once", async () => {
  const client: HistoryClient = { planHistory: async () => ({ events }), planRevisionChanges: async (_, rev) => comparison(rev) };
  const restored: number[][] = [];
  let finish!: (success: boolean) => void;
  const { rerender } = render(<DocumentHistory client={client} planId="doc" latest={3} />);
  await settle();
  const timeline = screen.getByTestId("doc-history");
  const older = timeline.querySelector('[data-revision="2"]') as HTMLElement;
  expect(within(older).getAllByRole("button")).toHaveLength(1);
  expect(timeline.querySelector('[aria-current="true"] button')?.getAttribute("aria-pressed")).toBe("true");

  const restore = {
    run: (rev: number, from: number) => {
      restored.push([rev, from]);
      return new Promise<boolean>((resolve) => { finish = resolve; });
    },
  };
  rerender(<DocumentHistory client={client} planId="doc" latest={3} restore={restore} />);
  await act(async () => fireEvent.click(within(older).getByRole("button")));
  fireEvent.click(screen.getByRole("button", { name: "Restore" }));
  const confirm = within(screen.getByRole("dialog")).getAllByRole<HTMLButtonElement>("button")[1];
  expect(restored).toEqual([]);
  fireEvent.click(confirm);
  expect(confirm.disabled).toBe(true);
  fireEvent.click(confirm);
  expect(restored).toEqual([[3, 2]]);
  await act(async () => finish(true));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("keeps View available and explains why Restore is disabled while frozen", async () => {
  const client: HistoryClient = { planHistory: async () => ({ events }), planRevisionChanges: async (_, rev) => comparison(rev) };
  render(<DocumentHistory client={client} planId="doc" latest={3} restore={{ run: async () => false, blocked: "Frozen" }} />);
  await settle();
  const older = screen.getByTestId("doc-history").querySelector('[data-revision="2"]') as HTMLElement;
  const view = within(older).getByRole<HTMLButtonElement>("button");
  await act(async () => fireEvent.click(view));
  const restore = screen.getByRole<HTMLButtonElement>("button", { name: "Restore" });
  expect(view.disabled).toBe(false);
  expect(restore.disabled).toBe(true);
  const reason = document.getElementById(restore.getAttribute("aria-describedby")!);
  expect(reason?.textContent).toBeTruthy();
  expect(screen.getByTestId("history-scroll").contains(reason)).toBe(false);
});

it("says what each version changed and expands the selected version in place", async () => {
  const summary: DocHistoryEntry["summary"] = [
    { kind: "added", text: "Offline `reading`" }, { kind: "removed", text: "Background sync" },
    { kind: "changed", text: "Send queued messages in order." },
  ];
  const formatted = (rev: number) => {
    const result = comparison(rev);
    const section = result.revision.sections[0];
    section.markdown += "\n\n### Delivery\n\n- **Queue** each `event`.";
    result.changes[0].after!.markdown = section.markdown;
    const table = { id: "limits", title: "Limits", markdown: "Delivery limits\n\n| Attempts |\n| --- |\n| 4 |" };
    const start = table.markdown.indexOf("4");
    result.revision.sections.push(table);
    result.changes.push({ section: table.id, before: { ...table, markdown: table.markdown.replace("4", "3") }, after: table,
      spans: [{ kind: "replace", before_start: start, before_end: start + 1, start, end: start + 1, before: "3", after: "4" }] });
    const plain = { id: "format", title: "Formatting", markdown: "Queue events" };
    result.revision.sections.push(plain);
    result.changes.push({ section: plain.id, before: { ...plain, markdown: "**Queue** events" }, after: plain,
      spans: [0, 5].map((start, i) => ({ kind: "delete", start, end: start,
        before_start: start + i * 2, before_end: start + i * 2 + 2, before: "**", after: "" })) });
    const sample = { id: "sample", title: "Sample", markdown: "```js\nconst rate = 2;\n\nrate * count\n```\n\nTotal cost." };
    const star = sample.markdown.indexOf("*");
    result.revision.sections.push(sample);
    result.changes.push({ section: sample.id, before: { ...sample, markdown: sample.markdown.slice(0, star) + sample.markdown.slice(star + 1) }, after: sample,
      spans: [{ kind: "insert", start: star, end: star + 1, before_start: star, before_end: star, before: "", after: "*" }] });
    return result;
  };
  const client: HistoryClient = {
    planHistory: async () => ({ events: events.map(e => e.kind === "revision" ? { ...e, summary } : e) }),
    planRevisionChanges: async (_, rev) => formatted(rev),
  };
  render(<DocumentHistory client={client} planId="doc" latest={3} />);
  await settle();
  const [latest, older] = within(screen.getByTestId("doc-history")).getAllByRole("button");
  const excerpts = (row: HTMLElement) => [...row.querySelectorAll("[data-change]")].map(node => node.textContent);
  expect(latest.querySelector("code")?.textContent).toBe("reading");
  expect(excerpts(latest)).toEqual(summary.map(line => line.text.replaceAll("`", "")));
  expect(excerpts(older)).toEqual(summary.slice(0, 2).map(line => line.text.replaceAll("`", "")));
  expect(older.querySelector("[data-more]")?.getAttribute("data-more")).toBe("1");
  await act(async () => fireEvent.click(older));
  expect(excerpts(older)).toEqual(summary.map(line => line.text.replaceAll("`", "")));
  expect(excerpts(latest)).toHaveLength(2);
  const body = screen.getByTestId("revision-body");
  expect(body.querySelector("ins")?.textContent).toBe("new");
  expect(body.querySelector("li strong")?.textContent).toBe("Queue");
  expect(body.querySelector("li code")?.textContent).toBe("event");
  expect(body.querySelector("del table td")?.textContent).toBe("3");
  expect(body.querySelector("ins table td")?.textContent).toBe("4");
  expect(within(body).getByText("Delivery limits").closest("ins, del")).toBeNull();
  expect(within(body).getByRole("heading", { name: "Delivery" })).toBeTruthy();
  const format = body.querySelector('[data-section="format"]')!;
  expect(format.querySelector("del strong")?.textContent).toBe("Queue");
  expect(format.querySelector("ins")?.textContent).toBe("Queue events");
  expect(format.querySelector("ins strong")).toBeNull();
  const sample = body.querySelector('[data-section="sample"]')!;
  expect(sample.querySelector("ins pre")?.textContent).toBe("const rate = 2;\n\nrate * count");
  expect(sample.querySelector("p")?.textContent).toBe("Total cost.");
});

it("loads one timeline and lets a revision show its changes and its read-only original", async () => {
  const client: HistoryClient = { planHistory: async () => ({ events }), planRevisionChanges: async (_, rev) => comparison(rev) };
  const { container, rerender } = render(<DocumentHistory client={client} planId="doc" latest={4} />);
  await settle();
  const timeline = screen.getByTestId("doc-history");
  expect([...timeline.querySelectorAll("li")].map((li) => li.dataset.kind)).toEqual(["reopen", "revision", "sign_off", "freeze", "revision"]);
  expect(timeline.querySelectorAll("button")).toHaveLength(2);
  fireEvent.click(timeline.querySelectorAll("button")[1]);
  await settle();
  expect(screen.getByRole("region", { name: "Revision comparison" }).dataset.revision).toBe("2");
  expect(container.querySelector("ins")?.textContent).toBe("new");
  expect(container.querySelector('[data-section="summary"] p')?.textContent).toBe("🦊 The oldnew text.");
  expect([...container.querySelectorAll("del")].map((node) => node.textContent)).toEqual(expect.arrayContaining(["old", "Earlier passage"]));
  fireEvent.click(screen.getByRole("switch"));
  expect(container.querySelectorAll("ins, del")).toHaveLength(0);
  expect(container.querySelector('[data-section="removed"]')).toBeNull();
  expect(screen.getByRole("region", { name: "Revision comparison" }).dataset.state).toBe("original");
  fireEvent.click(screen.getByRole("switch"));
  client.planRevisionChanges = async (_, rev) => ({ ...comparison(rev), previous: null, changes: [], baseline_available: false });
  fireEvent.click(timeline.querySelectorAll("button")[0]);
  await settle();
  expect(screen.getByRole("region", { name: "Revision comparison" }).dataset.state).toBe("unavailable-baseline");
  expect(container.querySelector('[data-section="summary"] p')?.textContent).toBe("🦊 The new text.");
  expect(container.querySelectorAll("ins, del")).toHaveLength(0);
  expect(screen.getByRole("status").textContent).toBeTruthy();

  const first = comparison(1).revision;
  const section = first.sections[0];
  const end = Array.from(section.markdown).length;
  rerender(<DocHistoryComparison comparison={{ revision: first, previous: null, baseline_available: true,
    changes: [{ section: section.id, before: null, after: section, spans: [
      { kind: "insert", start: 0, end, before_start: 0, before_end: 0, before: "", after: section.markdown },
    ] }] }} />);
  expect(screen.getByRole("status").textContent).toBeTruthy();
  expect(container.querySelector("ins p")?.textContent).toBe(section.markdown);
});

it("discards out-of-order revision responses and responses for a document that was closed", async () => {
  const pending = new Map<number, (result: DocRevisionComparison) => void>();
  const client: HistoryClient = {
    planHistory: async () => ({ events }),
    planRevisionChanges: (_, rev) => new Promise((resolve) => pending.set(rev, resolve)),
  };
  const onCompare = vi.fn();
  const view = render(<DocumentHistory client={client} planId="one" latest={4} onCompare={onCompare} />);
  await settle();
  const buttons = screen.getByTestId("doc-history").querySelectorAll("button");
  fireEvent.click(buttons[1]);
  fireEvent.click(buttons[0]);
  await act(async () => pending.get(3)!(comparison(3)));
  await act(async () => pending.get(2)!(comparison(2)));
  expect(onCompare.mock.calls.filter(([value]) => value).map(([value]) => value.revision.rev)).toEqual([3]);
  fireEvent.click(buttons[1]);
  view.rerender(<DocumentHistory client={client} planId="two" latest={4} onCompare={onCompare} />);
  await act(async () => pending.get(2)!(comparison(2)));
  expect(onCompare.mock.calls.filter(([value]) => value)).toHaveLength(1);
});

it("an update to match the code is one line, though it is recorded as a verdict too", async () => {
  const updated: DocHistoryEntry[] = [
    { id: "verdict:4", kind: "sign_off", actor: "person", at: 8, rev: 4, version: null },
    { id: "as_built:4", kind: "sign_off", actor: "person", at: 8, rev: 4, version: 2 },
  ];
  render(<DocumentHistory client={{ planHistory: async () => ({ events: updated }), planRevisionChanges: async (_, rev) => comparison(rev) }} planId="doc" latest={4} />);
  await settle();
  expect(screen.getByTestId("doc-history").querySelectorAll("li")).toHaveLength(1);
});

it("lists the plan changing hands, and an admin's reason on the release the Library last recorded", async () => {
  // plan_ownership's lines: built from the board, passed to Jon, back here, released twice (the second by an admin).
  const owned: DocHistoryEntry[] = [
    { id: "built:1796000000", kind: "built", actor: "u_priya", at: 10, rev: 1, version: 1 },
    { id: "taken:1796000200:approved", kind: "passed", actor: "teammate:u_jon", at: 11, rev: 1, version: null },
    { id: "returned:1796000300", kind: "returned", actor: "person", at: 12, rev: 1, version: null },
    { id: "taken:1796000350:approved", kind: "released", actor: "person", at: 13, rev: 1, version: null },
    { id: "taken:1796000400:approved", kind: "released", actor: "teammate:u_alex", at: 14, rev: 1, version: null },
  ];
  const client: HistoryClient = { planHistory: async () => ({ events: owned }), planRevisionChanges: async (_, rev) => comparison(rev) };
  const names: Record<string, string> = { u_jon: "Jon", u_alex: "Alex" };
  render(
    <LastRelease.Provider value={{ by: { id: "u_alex", name: "Alex" }, at: 1796000400, note: null, done: [], branches: [], reason: "Sam has left the team." }}>
      <DocumentHistory client={client} planId="doc" latest={1} nameOf={(sub) => names[sub] ?? sub} />
    </LastRelease.Provider>,
  );
  await settle();
  const lines = [...screen.getByTestId("doc-history").querySelectorAll("li")];
  expect(lines.map((li) => li.dataset.kind)).toEqual(["released", "released", "returned", "passed", "built"]);
  // Not revisions: nothing to view or restore.
  expect(screen.getByTestId("doc-history").querySelectorAll("button")).toHaveLength(0);
  expect(lines.map((li) => li.querySelector("b")?.textContent)).toEqual(["Alex", "you", "You", "Jon", "You"]);
  expect(lines.map((li) => li.textContent?.includes("Sam has left the team."))).toEqual([true, false, false, false, false]);
});
