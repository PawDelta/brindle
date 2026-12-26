import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { DocHistoryEntry, DocRevisionComparison, LiveChannel, LiveHandlers, SharedDesign } from "../../../api/client";
import { SharedDesignReader } from "./SharedDesignReader";

afterEach(cleanup);

const plan: SharedDesign = {
  id: "design", session: "", title: "Delivery plan", rev: 3, state: "open", markdown: "",
  lede: "", sections: [{ id: "context", title: "Context", markdown: "Current delivery." }],
  decisions: [], split: [], queued: 0, created_at: 1,
  me: "viewer", author: "owner", can_comment: false, can_suggest: false, can_sign_off: false, signed_off: false,
  revisions: [{ rev: 2, title: "Move delivery to a queue", author: "supervisor", source: "edit", changed: ["context"], at: 2 }],
};
const events: DocHistoryEntry[] = [
  { id: "r2", kind: "revision", actor: "supervisor", at: 2, rev: 2, version: null },
  { id: "r3", kind: "revision", actor: "person", at: 200_000, rev: 3, version: null },
  { id: "f3", kind: "freeze", actor: "person", at: 200_001, rev: 3, version: 1 },
];
const baseline = [{ id: "context", title: "Context", markdown: "Direct delivery." }];
const revised = [{ id: "context", title: "Context", markdown: "Queued delivery." }, { id: "same", title: "Unchanged", markdown: "Keep logging." }];
const compare = async (id: string, rev: number): Promise<DocRevisionComparison> => {
  if (id !== plan.id) throw new Error("Unknown plan");
  if (rev === 3) return { revision: plan, previous: { ...plan, rev: 2 }, changes: [] };
  if (rev !== 2) throw new Error("Unknown revision");
  return {
    revision: { ...plan, rev, sections: revised },
    previous: { ...plan, rev: 1, sections: baseline },
    changes: [{
      section: "context", before: baseline[0], after: revised[0],
      spans: [{ kind: "replace", before_start: 0, before_end: 6, start: 0, end: 6, before: "Direct", after: "Queued" }],
    }],
  };
};

const client = (canEdit: boolean) => ({
  sharedDesign: async () => ({ ...plan, can_edit: canEdit }),
  writeSharedDesign: async () => plan,
  libraryPeople: async () => ({ people: [] }),
  sharedDesignHistory: async () => ({ events }),
  sharedDesignRevisionChanges: compare,
  restoreSharedDesign: async () => plan,
});

async function openHistory() {
  fireEvent.click((await screen.findByTestId("plan-rev")).closest("button")!);
  const menu = screen.getByTestId("plan-history-menu");
  await act(async () => fireEvent.click(within(menu).getByRole("button", { name: "Open full history" })));
  return screen.getByRole("region", { name: "History" });
}

async function selectOlder(history: HTMLElement) {
  const list = within(history).getByRole("region", { name: "Revision history" });
  const older = list.querySelector<HTMLButtonElement>('[data-revision="2"] button')!;
  await act(async () => fireEvent.click(older));
  expect(older.getAttribute("aria-pressed")).toBe("true");
  return within(history).getByRole("region", { name: "Revision preview" });
}

it("opens full history below the reader bar, compares the selected revision, and returns to the plan", async () => {
  render(<SharedDesignReader client={client(true)} docId={plan.id} onBack={() => {}} />);
  await screen.findByText("Current delivery.");
  const doc = screen.getByTestId("plan-doc");
  doc.scrollTop = 123;
  const history = await openHistory();
  expect(screen.getByTestId("plan-history-menu").hidden).toBe(true);
  expect(screen.getByTestId("plan-rev").closest("header")).toBeTruthy();
  expect(doc.closest("[hidden]")).toBeTruthy();
  const list = within(history).getByRole("region", { name: "Revision history" });
  expect(within(list).getAllByRole("list").map((day) => [...day.querySelectorAll("li")].map((row) => row.dataset.kind))).toEqual([
    ["freeze", "revision"], ["revision"],
  ]);
  expect(list.querySelector('[data-revision="2"]')?.textContent).toContain(plan.revisions![0].title);
  expect(list.querySelector('[data-revision="2"] svg')).toBeNull();

  expect(list.querySelector('[aria-pressed="true"]')?.closest("li")?.dataset.revision).toBe("3");
  const preview = await selectOlder(history);
  const changed = within(preview).getByRole("region", { name: "Revision comparison" });
  expect(changed.dataset.revision).toBe("2");
  expect(changed.querySelector("del")?.textContent).toBe("Direct");
  expect(changed.querySelector("ins")?.textContent).toBe("Queued");
  expect(changed.querySelector('[data-section="same"]')).toBeNull();
  expect(within(preview).getByRole("button", { name: "Restore" })).toHaveProperty("disabled", false);

  fireEvent.click(within(history).getByRole("button", { name: "Back to the plan" }));
  expect(screen.queryByRole("region", { name: "History" })).toBeNull();
  expect(doc.closest("[hidden]")).toBeNull();
  expect(doc.scrollTop).toBe(123);

  const reopenedPreview = await selectOlder(await openHistory());
  fireEvent.click(within(reopenedPreview).getByRole("button", { name: "View" }));
  const original = within(doc).getByRole("region", { name: "Revision comparison" });
  expect(original.dataset.state).toBe("original");
  expect(original.querySelector('[data-section="same"]')).toBeTruthy();
});

it("offers View only to someone with viewing access even when the host supports restore", async () => {
  render(<SharedDesignReader client={client(false)} docId={plan.id} onBack={() => {}} />);
  const preview = await selectOlder(await openHistory());
  expect(within(preview).getAllByRole("button")).toEqual([within(preview).getByRole("button", { name: "View" })]);
});

it("keeps View active and associates disabled Restore with the freeze reason", async () => {
  const frozenClient = {
    ...client(true),
    visualLive: (_id: string, handlers: LiveHandlers): LiveChannel => {
      handlers.onState?.({ author: "owner", lock: "sign_off", version: null });
      return { sendUpdate() {}, sendAwareness() {}, freeze() {}, reopen() {}, refresh() {}, close() {} };
    },
  };
  render(<SharedDesignReader client={frozenClient} docId={plan.id} onBack={() => {}} />);
  await screen.findByTestId("doc-lock-strip");
  const preview = await selectOlder(await openHistory());
  // DocPresence is loaded lazily: the frozen state reaches the reader only once its module has.
  const restore = await waitFor(() => {
    const button = within(preview).getByRole("button", { name: "Restore" });
    expect(button).toHaveProperty("disabled", true);
    return button;
  });
  expect(within(preview).getByRole("button", { name: "View" })).toHaveProperty("disabled", false);
  const reason = document.getElementById(restore.getAttribute("aria-describedby")!);
  expect(preview.contains(reason)).toBe(true);
  expect(reason?.textContent?.trim()).toBeTruthy();
});

it("opens on the newest revision that wasn't discarded, and still opens a discarded one when picked", async () => {
  const discarded: DocHistoryEntry = { id: "r4", kind: "revision", actor: "person", at: 200_002, rev: 4, version: null, discarded: true };
  const asked: number[] = [];
  const reader = {
    ...client(true),
    sharedDesignHistory: async () => ({ events: [...events, discarded] }),
    sharedDesignRevisionChanges: async (_id: string, rev: number): Promise<DocRevisionComparison> => {
      asked.push(rev);
      return { revision: { ...plan, rev }, previous: { ...plan, rev: rev - 1 }, changes: [] };
    },
  };
  render(<SharedDesignReader client={reader} docId={plan.id} onBack={() => {}} />);
  const history = await openHistory();
  const row = (rev: number) => history.querySelector<HTMLButtonElement>(`[data-revision="${rev}"] button`)!;
  expect(row(3).getAttribute("aria-pressed")).toBe("true");
  expect(asked).toEqual([3]);

  await act(async () => fireEvent.click(row(4)));
  expect(row(4).getAttribute("aria-pressed")).toBe("true");
  expect(asked).toEqual([3, 4]);
  expect(within(history).getByRole("region", { name: "Revision comparison" }).dataset.revision).toBe("4");
});
