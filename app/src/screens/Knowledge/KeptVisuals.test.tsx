import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { KeptVisuals } from "./KeptVisuals";

afterEach(cleanup);

function draft() {
  const daemon = new FakeDaemon({});
  daemon.keptVisualRows = [{ id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: "/repo", answer: null, kept_at: 400 }];
  daemon.keptVisualPages.k_1 = [
    { rev: 4, at: 400, by: "Dana", html: "<p>Published</p>" },
    { rev: 3, at: 300, by: null, html: null },
    { rev: 2, at: 200, by: "Alex", html: "<p>Reviewed</p>" },
    { rev: 1, at: 100, by: "Bo", html: "<p>Draft</p>" },
  ];
  return daemon.client();
}

async function openHistory(client: ReturnType<typeof draft>) {
  render(<StoreContext.Provider value={createAppStore()}><KeptVisuals client={client} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByTestId("kept-k_1"));
  fireEvent.click(await screen.findByRole("button", { name: "History" }));
  return Array.from(document.querySelectorAll<HTMLButtonElement>("[data-revision] button"));
}

const page = () => screen.getByTitle("Release flow").getAttribute("srcdoc");

it("version history of a kept doc refreshes the open title and answer on a new revision", async () => {
  const store = createAppStore();
  const daemon = new FakeDaemon({});
  const row = { id: "k_1", title: "Draft", from_session_name: "Ship it", repo: "/repo", kept_at: 100 };
  daemon.keptVisualRows = [row];
  render(<StoreContext.Provider value={store}><KeptVisuals client={daemon.client()} /></StoreContext.Provider>);
  fireEvent.click(await screen.findByTestId("kept-k_1"));
  daemon.keptVisualRows = [{ ...row, title: "Approved flow", answer: { option: "Ship", note: "", at: 200 } }];
  await act(async () => store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 200, kind: "visual.published",
    repo_root: "/repo", root_id: "sup1", agent_id: null, workspace_id: null, task_id: null, payload: {} } }));
  expect(screen.getByRole("heading").textContent).toBe("Approved flow");
  expect(screen.getByText("Ship")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "History" })).toBeNull();
  // Old engines keep the same URL and kept_at even when the saved HTML changes.
  const previous = screen.getByTestId("visual-frame");
  daemon.keptVisualRows = [{ ...row, title: "Final flow", answer: null }];
  await act(async () => store.dispatch({ type: "stream", message: { type: "event", id: 2, ts: 300, kind: "visual.kept",
    repo_root: "/repo", root_id: "sup1", agent_id: null, workspace_id: null, task_id: null, payload: { visual: row.id, kept: true } } }));
  expect(screen.getByRole("heading").textContent).toBe("Final flow");
  const refreshed = screen.getByTestId("visual-frame");
  expect(refreshed).not.toBe(previous);
  // Enough unrelated events to retire the re-keep from the notification buffer.
  await act(async () => {
    for (let id = 3; id < 63; id++) store.dispatch({ type: "stream", message: { type: "event", id, ts: 300 + id,
      kind: "visual.published", repo_root: "/repo", root_id: "sup1", agent_id: null, workspace_id: null, task_id: null,
      payload: { visual: "other" } } });
  });
  expect(screen.getByTestId("visual-frame")).toBe(refreshed);
  await act(async () => store.dispatch({ type: "snapshot", workspaces: [] }));
  expect(screen.getByTestId("visual-frame")).not.toBe(refreshed);
});

it("version history of a kept doc opens a saved version and returns to the latest", async () => {
  const rows = await openHistory(draft());
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Published");
  expect(rows.map(row => row.closest("li")?.dataset.revision)).toEqual(["4", "3", "2", "1"]);
  expect(rows[1].disabled).toBe(true);
  fireEvent.click(rows[2]);
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Reviewed");
  fireEvent.click(screen.getByRole("button", { name: /back to the latest/i }));
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Published");
});

it("version history of a kept doc drops a late page after another selection", async () => {
  const client = draft();
  const rows = await openHistory(client);
  let finish!: (html: string) => void;
  vi.spyOn(client, "keptVisualPage").mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  fireEvent.click(rows[3]);
  fireEvent.click(rows[2]);
  await screen.findByTitle("Release flow");
  await act(async () => finish("<p>Draft</p>"));
  expect(page()).toContain("Reviewed");
});
