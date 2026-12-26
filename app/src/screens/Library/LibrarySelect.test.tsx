import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DaemonClient, type AnalysisDoc, type BulkDocResult, type BulkDocsRequest, type DocScope } from "../../api/client";
import { DocsView, type DocsClient } from "../Knowledge/DocsView";

// Selection is the list's: the person picked List (the Library opens on its board otherwise, UC-45).
beforeEach(() => localStorage.setItem("brindle.library.view", "list"));
afterEach(() => {
  cleanup();
  localStorage.removeItem("brindle.library.view");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const team: DocScope = { kind: "group", id: "t1" };
const folder = { scope: team, id: "engine" };
const docs: AnalysisDoc[] = [
  { id: "first", title: "First plan", updated_at: 3 },
  { id: "second", title: "Second plan", updated_at: 2 },
  { id: "third", title: "Third plan", updated_at: 1 },
];

const archiveBytes = "PK\x03\x04";
const archiveName = "selected-plans.zip";
const repo = "/repo with spaces";

async function library({ failure, hiddenShare, kept }: { failure?: BulkDocResult; hiddenShare?: string; kept?: boolean } = {}) {
  let remaining = kept ? [
    ...docs,
    { id: "approval-record", title: "Kept plan", kept_plan_id: "kept" },
    { id: "live", title: "Live plan", draft: { repo, session: "active" } },
  ] : docs;
  const inFolder = new Set(["first", "second"]);
  const shared = new Set(["second"]);
  const daemon = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "t",
    fetch: async (url, init) => {
      const path = new URL(String(url)).pathname;
      if (path === "/v1/plans/kept" && init?.method === "DELETE") {
        remaining = remaining.filter((doc) => doc.id !== "approval-record");
        return Response.json({ deleted: "kept" });
      }
      const body = JSON.parse(String(init?.body));
      if (body.repo !== repo) return Response.json({ error: { code: "not_found", message: "Wrong library" } }, { status: 404 });
      if (path.endsWith("/library/docs/bulk")) {
        const request = body as BulkDocsRequest;
        const { action, confirm, ids, scope } = request;
        const results = ids.map((id) => {
          if (action === "delete") {
            if (!confirm && (shared.has(id) || id === hiddenShare)) {
              return { id, ok: false, code: "confirm_shared", error: "This plan is still shared." };
            }
            if (id === failure?.id) return failure;
            remaining = remaining.filter((doc) => doc.id !== id);
          } else if (action === "move" && scope === "team:t1" && request.folder === folder.id) {
            inFolder.add(id);
          } else if (action === "share" && scope === "team:t1") {
            shared.add(id);
          } else {
            throw new Error("Unexpected bulk action");
          }
          return { id, ok: true };
        });
        return Response.json({ results });
      }
      if (path.endsWith("/library/docs/export")) {
        const { ids, format } = body;
        if (format === "zip" && ids.join(",") === "first,third") {
          return Response.json({ filename: archiveName, content_b64: btoa(archiveBytes), skipped: [] });
        }
        return Response.json({ error: { message: "Unexpected export selection" } }, { status: 400 });
      }
      throw new Error(`Unexpected daemon route ${path}`);
    },
  });
  const client: DocsClient = {
    docs: async () => ({ docs: remaining }),
    docScopes: async () => ({ scopes: [{ ...team, can_share: true }] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: false, briefed: 0, large: 0, compared: 0, similar: 0, with_brief: null, without_brief: null }),
    doc: async (id) => ({
      ...docs.find((doc) => doc.id === id), id, files: [], mentions: [],
      shared_with: shared.has(id) ? [team] : [],
      design: inFolder.has(id) ? { folder } : undefined,
    }),
    libraryFolders: async () => ({ scopes: [{ scope: team, folders: [{ id: "engine", name: "Engine", visibility: "shared" }] }] }),
    shareDoc: async () => ({}),
    unshareDoc: async () => ({}),
    deleteDoc: async () => ({}),
    exportDoc: async () => ({ filename: "" }),
    docPolicy: async () => ({}),
    docExportConfig: async () => ({ google_client_id: null, google_client_secret: null, microsoft_client_id: null }),
    bulkDocs: daemon.bulkDocs.bind(daemon),
    exportDocs: daemon.exportDocs.bind(daemon),
    deleteKeptPlan: daemon.deleteKeptPlan.bind(daemon),
  };
  await act(async () => { render(<DocsView client={client} repo={repo} />); });
}

const rowCheck = (id: string) => within(document.querySelector<HTMLElement>(`[data-doc="${id}"]`)!).getByRole<HTMLInputElement>("checkbox");
const checkedRows = () => docs.filter(({ id }) => document.querySelector(`[data-doc="${id}"] input:checked`)).map(({ id }) => id);

function submitDelete() {
  fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: /delete/i }));
}

function confirmDelete() {
  fireEvent.click(within(screen.getByRole("toolbar")).getByRole("button", { name: "Delete" }));
  submitDelete();
}

it("deletes a kept plan from its Library row after confirmation", async () => {
  await library({ kept: true });
  const row = (id: string) => within(document.querySelector<HTMLElement>(`[data-doc="${id}"]`)!);
  expect(row("live").queryByRole("button", { name: "Delete" })).toBeNull();
  fireEvent.click(row("approval-record").getByRole("button", { name: "Delete" }));
  fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  fireEvent.click(row("approval-record").getByRole("button", { name: "Delete" }));
  const confirm = within(screen.getByRole("alertdialog"));
  expect(screen.getByText("Kept plan")).toBeTruthy();
  fireEvent.click(confirm.getByRole("button", { name: /delete/i }));
  await waitFor(() => expect(screen.queryByText("Kept plan")).toBeNull());
  expect(screen.getByText("Live plan")).toBeTruthy();
});

it("shift-selects a range and confirms one bulk delete for the shared selection", async () => {
  await library();
  expect(screen.getByRole("region", { name: "Engine" })).toBeTruthy();
  fireEvent.click(rowCheck("first"));
  fireEvent.click(rowCheck("third"), { shiftKey: true });
  expect(checkedRows()).toEqual(["first", "second", "third"]);
  confirmDelete();
  await waitFor(() => expect(screen.queryAllByRole("checkbox")).toHaveLength(0));
  expect(screen.queryByRole("toolbar")).toBeNull();
});

it("selects only the rows in the chosen group and clears them on Escape", async () => {
  await library();
  const group = screen.getByRole("region", { name: "Engine" });
  const [all] = within(group).getAllByRole("checkbox");
  fireEvent.click(all);
  expect(checkedRows()).toEqual(["first", "second"]);
  fireEvent.keyDown(window, { key: "Escape" });
  expect(checkedRows()).toEqual([]);
});

it("refreshes the list and keeps only the failed row selected after a partial delete", async () => {
  await library({ failure: { id: "second", ok: false, code: "forbidden", error: "Only the owner can delete this plan." } });
  fireEvent.click(rowCheck("first"));
  fireEvent.click(rowCheck("second"));
  confirmDelete();
  await waitFor(() => expect(document.querySelector('[data-doc="first"]')).toBeNull());
  expect(checkedRows()).toEqual(["second"]);
  expect(screen.getByRole("toolbar")).toBeTruthy();
  const row = document.querySelector<HTMLElement>('[data-doc="second"]')!;
  expect(within(row).getByRole("alert").getAttribute("data-code")).toBe("forbidden");
  expect(within(document.querySelector<HTMLElement>('[data-doc="third"]')!).queryByRole("alert")).toBeNull();
});

it("asks for shared deletion confirmation when the bulk API discovers a share", async () => {
  await library({ hiddenShare: "first" });
  fireEvent.click(rowCheck("first"));
  confirmDelete();
  const row = document.querySelector<HTMLElement>('[data-doc="first"]')!;
  expect((await within(row).findByRole("alert")).getAttribute("data-code")).toBe("confirm_shared");
  expect(checkedRows()).toEqual(["first"]);
  submitDelete();
  await waitFor(() => expect(document.querySelector('[data-doc="first"]')).toBeNull());
});

it("downloads the selected plans as a ZIP through the daemon client", async () => {
  await library();
  let blob: Blob | undefined;
  let filename = "";
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL(value: Blob) { blob = value; return "blob:library"; }
    static revokeObjectURL() {}
  });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    filename = this.download;
  });
  fireEvent.click(rowCheck("first"));
  fireEvent.click(rowCheck("third"));
  fireEvent.click(screen.getByRole("button", { name: "Download" }));
  await waitFor(() => expect(filename).toBe(archiveName));
  expect(blob?.type).toBe("application/zip");
  expect(await blob?.text()).toBe(archiveBytes);
});

it("moves selected plans into the chosen folder and refreshes the groups", async () => {
  await library();
  const group = screen.getByRole("region", { name: "Engine" });
  const third = rowCheck("third");
  expect(group.contains(third)).toBe(false);
  fireEvent.click(third);
  fireEvent.click(screen.getByRole("button", { name: "Move to folder" }));
  fireEvent.click(within(screen.getByRole("group", { name: "Move to folder" })).getByRole("button", { name: "Engine" }));
  await waitFor(() => expect(group.contains(rowCheck("third"))).toBe(true));
});

it("offers to stop sharing a plan after it has been bulk shared", async () => {
  await library();
  fireEvent.click(rowCheck("first"));
  fireEvent.click(screen.getByRole("button", { name: "Share / Stop sharing" }));
  fireEvent.click(within(screen.getByRole("group", { name: "Share with" })).getByRole("button", { name: /^Share with / }));
  await waitFor(() => expect(checkedRows()).toEqual([]));
  fireEvent.click(rowCheck("first"));
  fireEvent.click(screen.getByRole("button", { name: "Share / Stop sharing" }));
  expect(await within(screen.getByRole("group", { name: "Share with" })).findByRole("button", { name: /^Stop sharing with / })).toBeTruthy();
});

it("keeps successful bulk changes when a later batch fails", async () => {
  const ids = Array.from({ length: 501 }, (_, i) => `doc-${i}`);
  const remaining = new Set(ids);
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "t",
    fetch: async (_url, init) => {
      const batch = JSON.parse(String(init?.body));
      if (batch.repo !== repo || batch.ids.length > 500 || batch.ids.includes(ids[500])) {
        return Response.json({ error: { code: "invalid", message: "Batch refused" } }, { status: 400 });
      }
      return Response.json({ results: batch.ids.map((id: string) => ({ id, ok: remaining.delete(id) })) });
    },
  });

  const result = await client.bulkDocs({ action: "delete", ids, repo });
  expect([...remaining]).toEqual([ids[500]]);
  expect(result.results.filter(({ ok }) => !ok)).toEqual([expect.objectContaining({ id: ids[500], code: "invalid" })]);
});

it("downloads successful archives from each batch of a large selection", async () => {
  const ids = Array.from({ length: 501 }, (_, i) => `doc-${i}`);
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "t",
    fetch: async (_url, init) => {
      const batch = JSON.parse(String(init?.body));
      if (batch.repo !== repo || batch.ids.length > 500) {
        return Response.json({ error: { code: "invalid", message: "Batch refused" } }, { status: 400 });
      }
      return Response.json({ filename: archiveName, content_b64: btoa(batch.ids.join(",")), skipped: [] });
    },
  });

  const { downloads, skipped } = await client.exportDocs(ids, "zip", "download", repo);
  expect(skipped).toEqual([]);
  expect(downloads.flatMap(({ content_b64 }) => atob(content_b64).split(","))).toEqual(ids);
});
