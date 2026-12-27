import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import stepScript from "../../../src-tauri/src/visual_step.js?raw";
import { FakeDaemon } from "../../test/fakeDaemon";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { KeptVisuals } from "./KeptVisuals";

/* Which pictures are on screen is the test's to say. */
let observers: { callback: IntersectionObserverCallback; margin?: string; target?: Element }[] = [];
const scrollTo = async (row: Element, where: "view" | "near" | "away") => act(async () => {
  for (const o of observers.filter(o => row.contains(o.target!))) {
    const isIntersecting = o.margin ? where !== "away" : where === "view";
    o.callback([{ isIntersecting } as IntersectionObserverEntry], {} as IntersectionObserver);
  }
});

beforeEach(() => {
  observers = [];
  vi.stubGlobal("IntersectionObserver", class {
    entry: (typeof observers)[number];
    constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) { this.entry = { callback, margin: options?.rootMargin }; }
    observe(target: Element) { this.entry.target = target; observers.push(this.entry); }
    disconnect() { observers = observers.filter(o => o !== this.entry); }
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function draft() {
  const daemon = new FakeDaemon({});
  daemon.keptVisualRows = [{ id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: "/repo", answer: null, kept_at: 400 }];
  daemon.keptVisualPages.k_1 = [
    { rev: 4, at: 400, by: "Dana", html: "<p>Published</p>" },
    { rev: 3, at: 300, by: null, html: null },
    { rev: 2, at: 200, by: "Alex", html: "<p onclick='x()'>Reviewed</p><script>x()</script>" },
    { rev: 1, at: 100, by: "Bo", html: "<div id=app></div><script>draw()</script>" },
  ];
  return daemon.client();
}

async function openHistory(client: ReturnType<typeof draft>, store = createAppStore()) {
  render(<StoreContext.Provider value={store}><KeptVisuals client={client} /></StoreContext.Provider>);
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

it("version history of a kept doc opens a picked version beside the list and Esc returns to the latest", async () => {
  const rows = await openHistory(draft());
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Published");
  expect(rows.map(row => row.closest("li")?.dataset.revision)).toEqual(["4", "3", "2", "1"]);
  expect(rows[1].disabled).toBe(true);
  fireEvent.click(rows[2]);
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Reviewed");
  // Down steps to the next older one, up comes back over the unsaved one.
  fireEvent.keyDown(window, { key: "ArrowDown" });
  expect(rows[3].getAttribute("aria-pressed")).toBe("true");
  fireEvent.keyDown(window, { key: "ArrowUp" });
  fireEvent.keyDown(window, { key: "ArrowUp" });
  expect(rows[0].getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(rows[2]);
  fireEvent.keyDown(window, { key: "Escape" });
  expect(screen.queryByRole("region", { name: "History" })).toBeNull();
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Published");
});

it("version history of a kept doc reloads the latest page when its draft is typed in, never an older one", async () => {
  const client = draft();
  const store = createAppStore();
  const rows = await openHistory(client, store);
  await screen.findByTitle("Release flow");
  const { versions } = await client.keptVisualVersions("k_1");
  vi.spyOn(client, "keptVisualVersions").mockResolvedValue({ versions, current_rev: null });
  let html = "<p>Typed once</p>";
  const read = vi.spyOn(client, "keptVisualPage").mockImplementation(async (_id, rev) =>
    rev == null ? html : rev === 4 ? "<p>Published</p>" : "<p>Reviewed</p>");
  // The kept page changes under the same revision.
  const typed = (id: number) => act(async () => store.dispatch({ type: "stream", message: { type: "event", id, ts: 400 + id, kind: "visual.kept",
    repo_root: "/repo", root_id: "sup1", agent_id: null, workspace_id: null, task_id: null, payload: { visual: "k_1", kept: true } } }));
  await typed(1);
  expect(page()).toContain("Typed once");
  fireEvent.click(rows[2]);
  const older = await screen.findByTitle("Release flow");
  read.mockClear();
  html = "<p>Typed twice</p>";
  await typed(2);
  expect(screen.getByTitle("Release flow")).toBe(older);
  expect(read).not.toHaveBeenCalled();
  fireEvent.click(rows[0]);
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Published");
  await scrollTo(rows[0], "view");
  expect(rows[0].querySelector("iframe")?.getAttribute("srcdoc")).toContain("Published");
  fireEvent.keyDown(window, { key: "ArrowUp" });
  await screen.findByTitle("Release flow");
  expect(page()).toContain("Typed twice");
});

it("version history follows the kept copy when newer archive rows were discarded or refused", async () => {
  for (const saved of [true, false]) {
    const client = draft();
    const history = {
      current_rev: 2,
      versions: [{ rev: 4, at: 400, by: null, saved }, { rev: 2, at: 200, by: null, saved: true }],
    };
    vi.spyOn(client, "keptVisualVersions").mockResolvedValue(history);
    let live = "<p>Current</p>";
    vi.spyOn(client, "keptVisualPage").mockImplementation(async (_id, rev) =>
      rev === 4 ? "<p>Discarded</p>" : rev === 2 ? "<p>Earlier snapshot</p>" : live);
    const store = createAppStore();
    const [newest, current] = await openHistory(client, store);
    await screen.findByTitle("Release flow");
    expect(page()).toContain("Current");
    // Picking the current row shows its own saved copy, and a live edit leaves reader and picture on it.
    fireEvent.click(current);
    await screen.findByTitle("Release flow");
    expect(page()).toContain("Earlier snapshot");
    live = "<p>Edited</p>";
    await act(async () => store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 500, kind: "visual.kept",
      repo_root: "/repo", root_id: "sup1", agent_id: null, workspace_id: null, task_id: null, payload: { visual: "k_1", kept: true } } }));
    expect(page()).toContain("Earlier snapshot");
    await scrollTo(current, "view");
    expect(current.querySelector("iframe")?.getAttribute("srcdoc")).toContain("Earlier snapshot");
    if (saved) {
      fireEvent.click(newest);
      await screen.findByTitle("Release flow");
      expect(page()).toContain("Discarded");
      expect(newest.getAttribute("aria-pressed")).toBe("true");
      fireEvent.keyDown(window, { key: "ArrowUp" });
      expect(page()).toContain("Discarded");
      await scrollTo(newest, "view");
      expect(newest.querySelector("iframe")?.getAttribute("srcdoc")).toContain("Discarded");
      fireEvent.keyDown(window, { key: "ArrowDown" });
      await screen.findByTitle("Release flow");
      expect(page()).toContain("Earlier snapshot");
    }
    expect(current.getAttribute("aria-pressed")).toBe("true");
    await scrollTo(current, "view");
    expect(current.querySelector("iframe")?.getAttribute("srcdoc")).toContain("Earlier snapshot");
    fireEvent.keyDown(window, { key: "ArrowUp" });
    expect(newest.getAttribute("aria-pressed")).toBe(String(saved));
    expect(current.getAttribute("aria-pressed")).toBe(String(!saved));
    expect(newest.disabled).toBe(!saved);
    cleanup();
  }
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

it("version history of a kept doc draws an inert picture only for a row near view", async () => {
  const client = draft();
  const read = vi.spyOn(client, "keptVisualPage");
  const rows = await openHistory(client);
  await screen.findByTitle("Release flow");
  read.mockClear();
  const drawn = (row: Element) => row.querySelector("iframe");
  await scrollTo(rows[2], "view");
  expect(read.mock.calls).toEqual([["k_1", 2]]);
  expect(drawn(rows[2])!.getAttribute("sandbox")).toBe("");
  expect(drawn(rows[2])!.getAttribute("srcdoc")).not.toMatch(/<script|onclick/i);
  // Nothing but scripts would have drawn this one.
  await scrollTo(rows[3], "view");
  expect(drawn(rows[3])).toBeNull();
  await scrollTo(rows[2], "near");
  expect(drawn(rows[2])).toBeTruthy();
  await scrollTo(rows[2], "away");
  expect(drawn(rows[2])).toBeNull();
  // A record queued before History closed still reaches a disconnected observer.
  const queued = observers.filter(o => !o.margin && rows[2].contains(o.target!));
  fireEvent.keyDown(window, { key: "Escape" });
  read.mockClear();
  await act(async () => queued.forEach(o => o.callback([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver)));
  expect(queued.length).toBe(1);
  expect(read).not.toHaveBeenCalled();
});

it("version history of a kept doc never reads the picture of a row scrolled off while it waited", async () => {
  const client = draft();
  vi.spyOn(client, "keptVisualVersions").mockResolvedValue({ versions: [5, 4, 3, 2, 1].map(rev => ({ rev, at: rev, by: null, saved: true })) });
  const rows = await openHistory(client);
  await screen.findByTitle("Release flow");
  const finish: ((html: string) => void)[] = [];
  const read = vi.spyOn(client, "keptVisualPage").mockClear().mockImplementation(() => new Promise(resolve => { finish.push(resolve); }));
  for (const row of rows) await scrollTo(row, "view");
  // Three at a time: the other two wait, and one of them leaves the screen.
  // A slot frees in the same act, so before React has rendered anything for the row leaving.
  await act(async () => {
    await scrollTo(rows[3], "near");
    finish.forEach(resolve => resolve("<p>Page</p>"));
  });
  expect(read.mock.calls.map(([, rev]) => rev)).toEqual([5, 4, 3, 1]);
});

it("version history of a kept doc steps on arrows the page has no use for", () => {
  const send = vi.fn();
  // The prelude runs it as an expression, with its own `send`.
  const added: Parameters<typeof window.addEventListener>[] = [];
  const add = window.addEventListener.bind(window);
  const spy = vi.spyOn(window, "addEventListener").mockImplementation((...args) => { added.push(args); add(...args); });
  (0, eval)(`(${stepScript.replace(/^\/\/.*$/gm, "")})`)(send);
  document.body.innerHTML = "<input><main style='overflow-y:auto'><p>Text</p></main><p id=taken>Text</p>";
  const main = document.querySelector("main")!;
  Object.defineProperties(main, { scrollHeight: { value: 900 }, clientHeight: { value: 300 } });
  document.getElementById("taken")!.addEventListener("keydown", event => event.preventDefault());
  for (const target of ["input", "main p", "#taken"]) fireEvent.keyDown(document.querySelector(target)!, { key: "ArrowDown" });
  // An arrow the page stopped must not make the next key a step.
  document.getElementById("taken")!.addEventListener("keydown", event => event.stopPropagation());
  fireEvent.keyDown(document.getElementById("taken")!, { key: "ArrowDown" });
  fireEvent.keyDown(document.body, { key: "a" });
  expect(send).not.toHaveBeenCalled();
  fireEvent.keyDown(document.body, { key: "ArrowUp" });
  expect(send.mock.calls).toEqual([[{ type: "brindle.step", dir: "up" }]]);
  spy.mockRestore();
  for (const [type, listener, options] of added) window.removeEventListener(type, listener, options);
  document.body.innerHTML = "";
});
