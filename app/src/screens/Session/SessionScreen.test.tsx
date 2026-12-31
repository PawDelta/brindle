import { connectDaemon, inTestContext } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { type ReactNode, useContext, useState } from "react";
import { DaemonContext } from "../../api/context";
import type { AppUpdates } from "../../api/tauri";
import { AppUpdateProvider } from "../../components/AppUpdateBanner";
import { Sidebar } from "../../components/Sidebar";
import { UsageProvider } from "../../store/usage";
import { PanesReadyContext, type PanesReady } from "../../store/panes";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createAppStore } from "../../store/store";
import { DaemonClient } from "../../api/client";
import { type PtyStatus, type PtyViewHandlers, type PtyViews, type PtyViewTarget } from "../../api/ptyView";
import type { AgentDTO, GoalDTO, InboxItemDTO, SessionDTO } from "../../api/schema";
import type { SheetRef } from "../../routes";
import { BASE_URL, PANE_DEAD_LINE, TOKEN, flush, FakeDaemon, FakeSocket, type DaemonData, type Pane } from "../../test/fakeDaemon";
import { REPO, permission, permissionInTerminal, root, windowOf, windowed, worker } from "../../test/fixtures";
import { appThemeSheet, token } from "../../test/themes";
import { NO_SHELL, NO_WINDOW } from "./ProviderSurface";
import { SessionScreen } from "./SessionScreen";
import { agentIds, sessionTree, sessionWork } from "./tree";
import { clearChatDrafts } from "./Chat/ChatBox";
import { liveWorkers } from "../../store/overview";
import { SessionContext, sidebarChanges } from "../../components/SessionContext";
import type { NativeEvent } from "./Native/events";

describe("sessionWork", () => {
  it.each(["tree", "worker list", "worker count"])("excludes past workers from the %s while keeping their running children", (place) => {
    const past = { ...worker.agents![0], status: "rewound" };
    const dismissed = { ...past, id: "closed", status: "processing", dismissed_at: 1 };
    const child = { ...worker.agents![0], id: "child", parent_id: past.id };
    const workspaces = [root, { ...worker, agents: [past, dismissed, child] }];
    if (place === "tree") expect([...agentIds(sessionTree(workspaces, "sup1"))]).toEqual(["sup1", "child"]);
    if (place === "worker list") expect(sessionWork(workspaces, "sup1", root.id).agents.map((a) => a.id)).toEqual(["sup1", "child"]);
    if (place === "worker count") expect(liveWorkers([past, dismissed, child, { ...child, id: "gone", status: "exited" }], {})).toBe(1);
  });

  const agent = (id: string, parent_id: string | null = null): AgentDTO => ({ id, profile: "claude", provider: "claude", surface: "terminal", status: "processing", mode: "worker", parent_id, subagents: [] });
  const ws = (id: string, ...agents: ReturnType<typeof agent>[]) => ({ id, name: id, branch: id, path: `/r/${id}`, agents });

  it("finds a session's agents and workspaces with its root out of the snapshot, across left-out ancestors, each workspace once", () => {
    const snapshot = [
      ws("proj"), // the paused root's own checkout: no agent left in it
      ws("proj/a", agent("w1", "sup0"), agent("w2", "w1")),
      ws("proj/b", agent("w4", "w3")), // w3 was closed: its parent is known only through `hidden`
      ws("proj/c", agent("x1", "sup9")), // another session's
    ];
    const got = sessionWork(snapshot, "sup0", "proj", { w3: "w1", sup0: null });
    expect(got.agents.map((a) => a.id)).toEqual(["w1", "w2", "w4"]);
    expect(got.workspaces.map((w) => w.id)).toEqual(["proj", "proj/a", "proj/b"]);
    // An agent whose chain stops short of the root (an unknown left-out parent) isn't counted.
    expect(sessionWork(snapshot, "sup0", null, {}).agents.map((a) => a.id)).toEqual(["w1", "w2"]);
  });
});

/* jsdom has neither WebGL nor a canvas: xterm.js is replaced by a recorder,
   and the WebGL addon fails as it does where WebGL2 is missing. */
const fake = vi.hoisted(() => {
  type Listener<T> = (value: T) => void;
  class Xterm {
    static all: Xterm[] = [];
    cols = 80;
    rows = 24;
    written = "";
    disposed = false;
    private typed: Listener<string>[] = [];
    /* xterm.js's cell size, as PtyTerminal reads it to place its masks. */
    _core = {
      _renderService: { dimensions: { css: { cell: { width: 8, height: 16 } } } },
      coreService: { onUserInput: () => ({ dispose() {} }) },
    };
    options: { theme?: { background?: string } } = {};
    follow?: (event: MouseEvent, uri: string) => void;
    constructor(options: { theme?: { background?: string }; linkHandler?: { activate(event: MouseEvent, uri: string): void } } = {}) {
      this.follow = options.linkHandler?.activate;
      this.options = options;
      Xterm.all.push(this);
    }
    resize(cols: number, rows: number) {
      this.cols = cols;
      this.rows = rows;
    }
    textarea: HTMLTextAreaElement | undefined;
    open(host: HTMLElement) {
      const input = host.ownerDocument.createElement("textarea");
      input.className = "xterm-helper-textarea";
      // Like xterm, translate Escape in capture after consulting the custom key handler.
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || this.keys?.(event) === false) return;
        event.preventDefault();
        event.stopPropagation();
        this.type("\x1b");
      }, true);
      input.addEventListener("keyup", (event) => this.keys?.(event), true);
      host.append(input);
      this.textarea = input;
    }
    loadAddon(addon: { activate(term: unknown): void }) {
      addon.activate(this);
    }
    write(data: string | Uint8Array) {
      this.written += typeof data === "string" ? data : new TextDecoder().decode(data);
    }
    /* The screen it shows, as rows of text: nothing parses what is written; draw() sets it. */
    private shown: string[] = [];
    private parsed: Listener<void>[] = [];
    private keys: ((e: KeyboardEvent) => boolean) | undefined;
    buffer = { active: { type: "normal", viewportY: 0, getLine: (y: number) => ({ translateToString: () => this.shown[y] ?? "" }) } };
    onWriteParsed(fn: Listener<void>) {
      this.parsed.push(fn);
      return { dispose: () => (this.parsed = this.parsed.filter((f) => f !== fn)) };
    }
    /* tmux has the terminal (its alternate screen) and a write drew these rows. */
    draw(rows: string[]) {
      this.buffer.active.type = "alternate";
      this.shown = rows;
      for (const fn of this.parsed) fn();
    }
    /* A key pressed in the view: whether xterm.js would go on to send it to the pane. */
    press(key: string) {
      return this.keys?.(new KeyboardEvent("keydown", { key, cancelable: true })) ?? true;
    }
    /* The recorder parses nothing: hooks into its parser (the clipboard addon's OSC 52) never fire. */
    parser = {
      registerCsiHandler: () => ({ dispose() {} }),
      registerEscHandler: () => ({ dispose() {} }),
      registerOscHandler: () => ({ dispose() {} }),
    };
    /* The Unicode addon registers its widths here; the recorder measures nothing. */
    unicode = { register() {}, activeVersion: "6" };
    onBinary(_fn: Listener<string>) {
      return { dispose() {} };
    }
    onKey(_fn: Listener<{ key: string; domEvent: KeyboardEvent }>) {
      return { dispose() {} };
    }
    onData(fn: Listener<string>) {
      this.typed.push(fn);
      return { dispose: () => (this.typed = this.typed.filter((f) => f !== fn)) };
    }
    onResize(_fn: Listener<{ cols: number; rows: number }>) {
      return { dispose() {} };
    }
    /* The recorder never scrolls and nothing in it is selected. */
    onScroll(_fn: Listener<number>) {
      return { dispose() {} };
    }
    onSelectionChange(_fn: () => void) {
      return { dispose() {} };
    }
    hasSelection() {
      return false;
    }
    attachCustomKeyEventHandler(fn: (e: KeyboardEvent) => boolean) {
      this.keys = fn;
    }
    attachCustomWheelEventHandler() {}
    /* What xterm.js says the person typed: a key, a paste, a mouse report. */
    type(data: string) {
      for (const fn of this.typed) fn(data);
    }
    dispose() {
      this.disposed = true;
    }
  }
  /* FitAddon: the recorder keeps its size, unless a test says what the view fits. */
  class Addon {
    static fits: { cols: number; rows: number } | undefined;
    activate() {}
    dispose() {}
    fit() {}
    proposeDimensions() {
      return Addon.fits;
    }
  }
  /* jsdom has no ResizeObserver. */
  class Observer {
    observe() {}
    disconnect() {}
  }
  return { Xterm, Addon, Observer };
});

vi.mock("@xterm/xterm", () => ({ Terminal: fake.Xterm }));
vi.mock("@xterm/addon-fit", () => ({ FitAddon: fake.Addon }));
vi.mock("@xterm/addon-web-links", () => ({ WebLinksAddon: fake.Addon }));
vi.mock("@xterm/addon-webgl", () => ({ WebglAddon: class { constructor() { throw new Error("WebGL2 not supported"); } } }));

beforeEach(() => {
  fake.Xterm.all = [];
  fake.Addon.fits = undefined;
  vi.stubGlobal("ResizeObserver", fake.Observer);
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  clearChatDrafts();
  vi.useRealTimers();
  sidebarChanges.shown = false;
  delete document.documentElement.dataset.theme;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const live: Pane = { live: true, screen: "$ claude\nhello\n", cursor: [2, 1] };
/* A pane as the app's tmux client draws it on attaching (the fake daemon's). */
const drawnLive = "\x1b[?1049h\x1b[H\x1b[2J$ claude\r\nhello\x1b[2;3H";
const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

/* Under the app the sidebar's tree picks the agent and the route carries it;
   here a row of buttons stands in for the tree, and one for the sidebar's Changes row. */
function Harness({ client, root, repo, refresh, store, agents, onOpen }: {
  client: DaemonClient;
  root: string;
  repo: string;
  refresh: () => Promise<void>;
  store: ReturnType<typeof createAppStore>;
  agents: string[];
  onOpen(root: string, repo: string): void;
}) {
  const [picked, setPicked] = useState<{ agent: string; sheet: SheetRef | null }>({ agent: root, sheet: null });
  return (
    <>
      {sidebarChanges.shown && <SessionContext session={{ root, repo }} route={{ screen: "session", root, repo }} navigate={() => {}} refresh={refresh} split={330} />}
      <div data-testid="tree">
        {agents.map((id) => (
          <button key={id} type="button" data-agent={id} onClick={() => setPicked({ agent: id, sheet: null })}>
            {id}
          </button>
        ))}
        <button type="button" data-testid="open-changes" onClick={() => setPicked((p) => ({ ...p, sheet: p.sheet?.kind === "changes" ? null : { kind: "changes" } }))}>
          Changes
        </button>
      </div>
      <SessionScreen client={client} root={root} repo={repo} refresh={refresh} store={store} agent={picked.agent} sheet={picked.sheet} onSelect={(agent, sheet) => setPicked({ agent, sheet })} onOpen={onOpen} />
    </>
  );
}

/* The session over the fake daemon, its panes shown through its PtyViews
   (`views` in their place; null: none, a browser tab's). */
function mount(terminals: Record<string, Pane>, data: Partial<DaemonData> = {}, fetch?: (daemon: FakeDaemon) => typeof globalThis.fetch, sessionRoot = "sup1", agents = ["sup1", "w1"], repo = REPO, views?: PtyViews | null, wrap = (node: ReactNode) => node) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], terminals, ...data, workspaces: windowed(data.workspaces ?? [root, worker]) });
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: fetch?.(daemon) ?? daemon.fetch });
  const { store, sync } = connectDaemon(daemon, client);
  // The sessions the view asked the app to open (a handover's).
  const opened: [string, string][] = [];
  render(
    inTestContext(wrap(<Harness client={client} root={sessionRoot} repo={repo} refresh={sync.refresh} store={store} agents={agents} onOpen={(r, repo) => opened.push([r, repo])} />), { client, store }, { daemon: true, sessions: true, views: views === undefined ? daemon.ptyViews() : views }),
  );
  const term = () => fake.Xterm.all.at(-1)!;
  return { daemon, sync, term, opened, store };
}

/* The app's sidebar beside the session, on that session's route. */
function WithSidebar({ children }: { children: ReactNode }) {
  const client = useContext(DaemonContext)!;
  return (
    <AppUpdateProvider updates={{} as AppUpdates}>
      <UsageProvider client={client}>
        <Sidebar route={{ screen: "session", root: "sup1", repo: REPO, agent: "sup1" }} navigate={() => {}} />
        {children}
      </UsageProvider>
    </AppUpdateProvider>
  );
}
const sessionRowOf = (id: string) => document.querySelector(`button[data-tree-session="${id}"]`);

const pick = (id: string) => fireEvent.click(within(screen.getByTestId("tree")).getByText(id));
const shownAgent = () => screen.getByTestId("agent-id").textContent;
const surface = () => screen.getByTestId("provider-surface");
const title = () => screen.getByTestId("surface-title").textContent;

describe("SessionScreen", () => {
  it("labels the session header with the agent role and model display", async () => {
    const reviewer = {
      ...worker.agents![0],
      id: "review-agent",
      profile: "review.gpt",
      provider: "codex",
      role: "reviewer",
      model_display: "GPT‑6.1 Sol",
      status: "idle",
    };
    mount({ sup1: live, "review-agent": live }, {
      workspaces: [root, { ...worker, agents: [reviewer] }],
    }, undefined, "sup1", ["sup1", "review-agent"]);

    pick("review-agent");
    await waitFor(() => expect(shownAgent()).toBe("review-agent"));
    const title = screen.getByTestId("surface-title").firstElementChild as HTMLElement;
    expect(title.dataset.role).toBe("reviewer");
    expect(title.dataset.modelDisplay).toBe("GPT‑6.1 Sol");
    expect(title.textContent).not.toContain("review.gpt");
    expect(screen.getByTestId("agent-id").textContent).toBe("review-agent");
    expect(screen.getByTestId("session-status").dataset.state).toBe("idle");
  });

  it.each(["rewound", "dismissed"])("drops a %s selection from the surface and agent menu without a stopped badge or worker tab", async (reason) => {
    const past = { ...worker.agents![0], status: reason === "rewound" ? "rewound" : "exited", dismissed_at: reason === "dismissed" ? 1 : null };
    mount({ sup1: live }, { workspaces: [root, { ...worker, agents: [past] }] });
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    pick("w1");
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByText("stopped", { exact: true })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.queryByRole("menuitem", { name: "Rewind…" })).toBeNull();
  });

  it("shows live session changes before PR readiness in the chat's place, goes back to the chat with ← Chat or Esc keeping drafts, and edits hunks in either layout", async () => {
    sidebarChanges.shown = true;
    let holdDiff: Promise<void> | null = null;
    let diffReads = 0;
    const { daemon, term } = mount({ sup1: live, w1: live }, {
      workspaces: [{ ...root, branch: "brindle/session-18" }, worker],
      sessionReview: { sup1: { ready: false, reasons: ["work in progress"], branch: "brindle/session-18", base: "main", diff: "" } },
      sessionBase: { sup1: { "src/a.ts": "old\ncontext\n" } },
      sessionFiles: { sup1: { "src/a.ts": "new\ncontext\n", "docs/readme.md": "hello\n" } },
    }, (daemon) => async (input, init) => {
      if (String(input).endsWith("/sessions/sup1/diff")) {
        diffReads++;
        if (holdDiff) await holdDiff;
      }
      return daemon.fetch(input, init);
    });
    await waitFor(() => expect(term().written).toBe(drawnLive));
    // The chat alone: no tabs, no changes, no way back to show.
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByTestId("session-changes")).toBeNull();
    expect(screen.queryByTestId("back-to-chat")).toBeNull();
    const openChanges = () => fireEvent.click(screen.getByTestId("open-changes"));
    // The screen and sidebar share one initial read and one per change event.
    await waitFor(() => expect(screen.getByTestId("changes-count").textContent).toBe("2 files +2 −1"));
    expect(diffReads).toBe(1);
    pick("w1");
    const terminal = term();
    const readsBefore = diffReads;
    daemon.data.sessionFiles.sup1["docs/readme.md"] = "hello\nworld\n";
    daemon.publish("session.changed", { root_id: "sup1" });
    await waitFor(() => expect(screen.getByTestId("changes-count").textContent).toBe("2 files +3 −1"));
    expect(diffReads).toBe(readsBefore + 1);
    openChanges();
    const changes = () => within(screen.getByTestId("session-changes"));
    const summary = () => changes().getByTestId("changes-summary").textContent;
    await waitFor(() => expect(summary()).toBe("2 files changed against main · +3 −1"));
    // In the chat's place: the chat is hidden, not gone, and the bar offers the way back.
    expect(screen.getByTestId("back-to-chat").textContent).toBe("← Chat");
    expect(shownAgent()).toBe("w1");
    const files = await changes().findByRole("navigation", { name: "Changed files" });
    fireEvent.click(within(files).getByRole("button", { name: "src/" }));
    expect(within(files).queryByTitle("src/a.ts")).toBeNull();
    fireEvent.click(within(files).getByRole("button", { name: "src/" }));
    fireEvent.click(within(files).getByTitle("src/a.ts"));
    await waitFor(() => expect(changes().getByRole("button", { name: /@@/ })).toHaveProperty("disabled", false));
    fireEvent.click(changes().getByRole("button", { name: "Split" }));
    const split = changes().getByTestId("split-diff");
    expect(within(split).getByLabelText("Old version").textContent).toContain("old");
    expect(within(split).getByLabelText("New version").textContent).toContain("new");
    daemon.publish("agent.status", { root_id: "sup1", agent_id: "sup1", payload: { status: "processing" } });
    await waitFor(() => expect(changes().getByRole("button", { name: /@@/ })).toHaveProperty("disabled", true));
    expect(changes().getByTestId("split-diff")).toBeTruthy();
    daemon.publish("agent.status", { root_id: "sup1", agent_id: "sup1", payload: { status: "idle" } });
    await waitFor(() => expect(changes().getByRole("button", { name: /@@/ })).toHaveProperty("disabled", false));
    fireEvent.click(changes().getByRole("button", { name: /@@/ }));
    fireEvent.change(changes().getByRole("textbox"), { target: { value: "edited\ncontext\nextra" } });
    fireEvent.click(changes().getByRole("button", { name: /Save/ }));
    await waitFor(() => expect(daemon.sessionEdits).toHaveLength(1));
    expect(daemon.data.sessionFiles.sup1["src/a.ts"]).toBe("edited\ncontext\nextra\n");
    await waitFor(() => expect(summary()).toContain("+4 −1"));
    fireEvent.click(changes().getByRole("button", { name: "Unified" }));
    await waitFor(() => expect(changes().queryByTestId("hunk-editor")).toBeNull());
    expect(changes().getByTestId("hunk").textContent).toContain("+edited");
    expect(changes().queryByTestId("split-diff")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();

    // Esc taken by an edit box closes only the box.
    const shown = () => !screen.getByTestId("session-changes").hidden;
    await waitFor(() => expect(changes().getByRole("button", { name: /@@/ })).toHaveProperty("disabled", false));
    fireEvent.click(changes().getByRole("button", { name: /@@/ }));
    fireEvent.keyDown(changes().getByRole("textbox"), { key: "Escape" });
    expect(changes().queryByTestId("hunk-editor")).toBeNull();
    expect(shown()).toBe(true);

    // An unsaved draft; ← Chat: the changes are hidden (kept, with the draft), the same chat is back (never torn
    // down), and the way back goes with them.
    fireEvent.click(changes().getByRole("button", { name: /@@/ }));
    fireEvent.change(changes().getByRole("textbox"), { target: { value: "keep this draft" } });
    fireEvent.click(screen.getByTestId("back-to-chat"));
    expect(shown()).toBe(false);
    expect(screen.getByTestId("session-changes").className).toContain("hidden");
    expect(screen.queryByTestId("back-to-chat")).toBeNull();
    expect(term()).toBe(terminal);
    expect(terminal.disposed).toBe(false);
    expect(shownAgent()).toBe("w1");
    // Reopened, the draft is as it was left.
    openChanges();
    expect(shown()).toBe(true);
    expect(changes().getByRole("textbox")).toHaveProperty("value", "keep this draft");
    // Esc (not in a box) goes back to the chat the same way; the draft stays through it too.
    fireEvent.keyDown(window, { key: "Escape" });
    expect(shown()).toBe(false);
    expect(term()).toBe(terminal);
    expect(terminal.disposed).toBe(false);
    openChanges();
    expect(changes().getByRole("textbox")).toHaveProperty("value", "keep this draft");
    fireEvent.click(screen.getByTestId("back-to-chat"));
    // An external amend can change content without changing any git-status field.
    vi.useFakeTimers();
    // Opening reads afresh; an amend arrives through the stream.
    await act(async () => {
      openChanges();
      await vi.advanceTimersByTimeAsync(0);
    });
    daemon.data.sessionFiles.sup1["docs/readme.md"] = "amended\nsecond\nthird\n";
    await act(async () => { daemon.publish("session.changed", { root_id: "sup1" }); await vi.advanceTimersByTimeAsync(0); });
    expect(summary()).toContain("+5 −1");
    fireEvent.click(changes().getByTitle("docs/readme.md"));
    expect(changes().getByTestId("hunk").textContent).toContain("+amended");
    fireEvent.click(changes().getByTitle("src/a.ts"));
    expect(changes().getByRole("textbox")).toHaveProperty("value", "keep this draft");

    // Events and opening refreshes share one in-flight request and one queued refresh.
    let release!: () => void;
    holdDiff = new Promise<void>((resolve) => { release = resolve; });
    await act(async () => { daemon.publish("session.changed", { root_id: "sup1" }); await vi.advanceTimersByTimeAsync(0); });
    const pendingReads = diffReads;
    fireEvent.click(screen.getByTestId("back-to-chat"));
    await act(async () => {
      openChanges();
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(diffReads).toBe(pendingReads);
    holdDiff = null;
    await act(async () => { release(); await vi.advanceTimersByTimeAsync(0); });
    expect(diffReads).toBe(pendingReads + 1);

    // Opening Changes reads immediately, without advancing the periodic clock.
    fireEvent.click(screen.getByTestId("back-to-chat"));
    daemon.data.sessionFiles.sup1["docs/readme.md"] = "on activation\n";
    await act(async () => {
      openChanges();
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(summary()).toContain("+3 −1");
    expect(changes().getByRole("textbox")).toHaveProperty("value", "keep this draft");
    fireEvent.click(changes().getByTitle("docs/readme.md"));
    expect(changes().getByTestId("hunk").textContent).toContain("+on activation");
    cleanup();
    const stoppedReads = diffReads;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(diffReads).toBe(stoppedReads);
  });

  it("shows the selected agent's pane, bare, named by role and model, through a tmux client on its window, and types into it as is", async () => {
    const child = { ...worker.agents![0], id: "c1", parent_id: "w1", provider: "codex", window: windowOf("c1") };
    const panes = { sup1: live, w1: { ...live, screen: "worker" }, c1: { ...live, screen: "reviewer" } };
    const { daemon, term } = mount(panes, { workspaces: [{ ...root, agents: [{ ...root.agents![0], status: "starting" }] }, { ...worker, agents: [...worker.agents!, child] }], inbox: [permissionInTerminal, permission] }, undefined, "sup1", ["sup1", "w1", "c1"]);
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    expect(screen.getByTestId("surface-title").querySelector('[data-role="supervisor"]')).toBeTruthy();
    // The title already says "brindle", so the header carries no brindle mark beside it.
    expect(screen.getByTestId("surface-title").querySelector("[data-avatar=brindle]")).toBeNull();
    // The provider session alone fills the view: no panel beside it.
    expect(screen.queryByRole("complementary")).toBeNull();

    await waitFor(() => expect(term().written).toBe(drawnLive));
    const [view] = daemon.viewers("sup1");
    expect(view.at).toEqual({ server: "brindle", target: windowOf("sup1") });
    expect(screen.getByTestId("terminal").dataset.renderer).toBe("dom");
    expect(screen.getByTestId("terminal").dataset.pty).toBe("1");
    // The provider's screen alone: no header of the app's naming the pane, no state card over it.
    await waitFor(() => expect(surface().dataset.card).toBe("live"));
    for (const status of ["waiting", "processing", "idle", "unknown"]) {
      act(() => daemon.publish("agent.status", { root_id: "sup1", agent_id: "sup1", payload: { status } }));
      await flush();
      expect(surface().dataset.card).toBe("live");
    }
    expect(screen.queryByTestId("state-card")).toBeNull();
    expect(surface().textContent).not.toContain("sup1");

    // What xterm.js says the person typed goes to the client as is: keys, a paste, a wheel report.
    term().type("\r");
    term().type("ls -la");
    term().type("\x1b[200~one\ntwo\x1b[201~");
    term().type("\x1b[<64;10;5M");
    expect(view.written).toEqual(["\r", "ls -la", "\x1b[200~one\ntwo\x1b[201~", "\x1b[<64;10;5M"]);
    daemon.print("sup1", "\x1b[1mdone\x1b[0m");
    await waitFor(() => expect(term().written).toContain("\x1b[1mdone\x1b[0m"));

    // Another agent picked (by the sidebar's tree, in the app): its pane, named by its branch; the view before it closed.
    pick("w1");
    await waitFor(() => expect(term().written).toBe("\x1b[?1049h\x1b[H\x1b[2Jworker\x1b[2;3H"));
    expect(shownAgent()).toBe("w1");
    expect(title()).toBe("developer · Claude Code");
    expect(view.closed).toBe(true);
    expect(daemon.viewers("w1")).toHaveLength(1);
    for (const id of ["c1", "sup1", "w1"] as const) {
      pick(id);
      await waitFor(() => expect(shownAgent()).toBe(id));
      await waitFor(() => expect(term().written).toContain(panes[id].screen.trimEnd().replaceAll("\n", "\r\n")));
      const open = daemon.views.filter((v) => !v.closed);
      expect(open).toHaveLength(1);
      expect(open[0]).toMatchObject({ pane: id, at: { server: "brindle", target: windowOf(id) } });
      if (id === "c1") expect(title()).toBe("developer · Codex");
    }
  });

  it("leaves the open view as it is when the person asks for a plan, the draft waiting in the visuals list", async () => {
    const { daemon } = mount({ sup1: live });
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    const chat = screen.getByTestId("chat-area");
    const shownClass = chat.className;
    // The engine's begin(): the draft is published (and listed), then plan.requested names it.
    daemon.visualRows.push({ id: "v_plan", session: "sup1", title: "Plan", by: "supervisor", kind: "plan", rev: 1, answer: null, kept: false, unread: true, created_at: 1 });
    act(() => daemon.publish("visual.published", { repo_root: REPO, root_id: "sup1", agent_id: "sup1", payload: { visual: "v_plan" } }));
    act(() => daemon.publish("plan.requested", { repo_root: REPO, root_id: "sup1", agent_id: "sup1", payload: { visual: "v_plan" } }));
    fireEvent.click(await screen.findByTestId("visuals-button"));
    expect(within(screen.getByTestId("visuals-panel")).getByTestId("visual-row-v_plan")).toBeTruthy();
    await flush();
    expect(chat.className).toBe(shownClass);
  });

  it("opens a linked visual from another session and ignores a late lookup", async () => {
    let finish!: (response: Response) => void;
    const row = { id: "v_other", session: "sup2", title: "Other design", by: "supervisor", kind: "visual",
      rev: 1, answer: null, kept: false, unread: false, created_at: 1 };
    const { term } = mount({ sup1: live }, {}, daemon => (input, init) => {
      if (String(input).endsWith("/visuals/v_first/linked?session=sup1")) return new Promise<Response>(resolve => { finish = resolve; });
      if (String(input).endsWith("/visuals/v_other/linked?session=sup1")) return Promise.resolve(Response.json(row));
      if (String(input).endsWith("/visuals/v_other/r/1")) return Promise.resolve(new Response("<p>Other</p>"));
      return daemon.fetch(input, init);
    });
    await waitFor(() => expect(term().written).toBe(drawnLive));
    const open = (id: string) => act(() => term().follow!(new MouseEvent("click", { ctrlKey: true, metaKey: true }), `brindle://visual/${id}`));
    open("v_first");
    open("v_other");
    expect(await screen.findByRole("heading", { name: row.title })).toBeTruthy();
    await act(async () => {
      finish(Response.json({ ...row, id: "v_first", title: "First" }));
      await flush();
    });
    expect(screen.getByRole("heading", { name: row.title })).toBeTruthy();
    fireEvent.click(screen.getByTestId("visual-back"));
    expect(screen.queryByTestId("visuals-button")).toBeNull();
  });

  it.each(["reader", "inline iframe"])("keeps Escape from the PTY when closing a visual from the %s", async (origin) => {
    const { daemon, term } = mount({ sup1: live }, {}, daemon => (input, init) =>
      String(input).endsWith("/visuals/v_escape/r/1") ? Promise.resolve(new Response("<p>Release choices</p>"))
        : daemon.fetch(input, init));
    await waitFor(() => expect(term().written).toBe(drawnLive));
    const [view] = daemon.viewers("sup1");
    daemon.visualRows.push({
      id: "v_escape", session: "sup1", title: "Release choices", by: "supervisor", kind: "visual",
      rev: 1, answer: null, kept: false, unread: true, created_at: 1,
      ...(origin === "inline iframe" ? {
        choices: [{ id: "release", question: "When?", options: [{ id: "today", label: "Today" }] }],
      } : {}),
    });
    act(() => daemon.publish("visual.published", { repo_root: REPO, root_id: "sup1", payload: { visual: "v_escape" } }));
    fireEvent.click(await screen.findByTestId("visuals-button"));
    fireEvent.click(screen.getByTestId("visual-row-v_escape"));
    const reader = await screen.findByTestId("visual-reader");
    let from = within(reader).getByTestId("visual-back");
    if (origin === "inline iframe") {
      const frame = await within(reader).findByTitle<HTMLIFrameElement>("Release choices");
      fireEvent.load(frame);
      from = frame.contentDocument!.body;
      from.tabIndex = -1;
    }
    from.focus();
    const escaped = fireEvent.keyDown(from, { key: "Escape" });
    expect(screen.queryByTestId("visual-reader")).toBeNull();

    // The session restores terminal focus before the held key finishes.
    const input = term().textarea!;
    expect(document.activeElement).toBe(input);
    fireEvent.keyDown(input, { key: "Escape", repeat: true });
    fireEvent.keyUp(input, { key: "Escape" });
    expect(view.written).toEqual([]);
    expect(escaped).toBe(false);

    fireEvent.keyDown(input, { key: "Escape" });
    fireEvent.keyDown(input, { key: "Escape", repeat: true });
    fireEvent.keyUp(input, { key: "Escape" });
    expect(view.written).toEqual(["\x1b", "\x1b"]);
  });

  it.each([true, false])("observes Codex submissions with Docs enabled (%s) and typed model input with Docs off", async (enabled) => {
    const submitted: string[] = [];
    let bytesAtRecording: string | null = null;
    let release: () => void = () => {};
    const codex = { ...root, agents: root.agents!.map(a => ({ ...a, provider: "codex" })) };
    const { daemon, term } = mount({ sup1: live }, { workspaces: [codex] }, daemon => async (input, init) => {
      if (String(input).endsWith("/meta")) return Response.json({
        ...(await (await daemon.fetch(input, init)).json()),
        visuals: enabled, model_choice_input_terms: ["opus", "default"],
      });
      if (String(input).endsWith("/visual-input")) {
        if (JSON.parse(String(init?.body)).begin || JSON.parse(String(init?.body)).refresh) return Response.json({ generation: 1 });
        bytesAtRecording = daemon.viewers("sup1")[0].written.join("");
        submitted.push(JSON.parse(String(init?.body)).text);
        await new Promise<void>(ok => { release = ok; });
        return Response.json({ observed: true });
      }
      return daemon.fetch(input, init);
    });
    await waitFor(() => expect(term().written).toBe(drawnLive));
    const [view] = daemon.viewers("sup1");
    term().type("Make a visual");
    term().type("\r");
    if (enabled) {
      await waitFor(() => expect(submitted).toHaveLength(1));
      expect(bytesAtRecording).toBe("Make a visual");
      await act(async () => release());
    }
    await waitFor(() => expect(view.written.join("")).toBe("Make a visual\r"));
    term().type("\r"); term().type("y\r");
    if (enabled) {
      await waitFor(() => expect(submitted).toHaveLength(2));
      await act(async () => release());
    }
    await waitFor(() => expect(view.written.join("")).toBe("Make a visual\r\ry\r"));
    daemon.print("sup1", "Make a visual\r");
    await waitFor(() => expect(term().written).toContain("Make a visual"));
    if (!enabled) {
      term().type("Use Opus");
      term().type("\r");
      await waitFor(() => expect(view.written.join("")).toContain("Use Opus\r"));
      expect(submitted).toEqual([]);

      for (const key of "Use Opus") term().type(key);
      term().type("\r");
      await waitFor(() => expect(submitted).toEqual(["Use Opus"]));
      expect(bytesAtRecording).toBe("Make a visual\r\ry\rUse Opus\rUse Opus");
      await act(async () => release());
    }
  });

  it("puts the message box under a Claude Code agent's live pane once the engine says it takes its messages, where a file dropped on the session waits for Send; another CLI's pane has none", async () => {
    const child = { ...worker.agents![0], id: "c1", parent_id: "w1", provider: "codex", window: windowOf("c1") };
    const workspaces = [root, { ...worker, agents: [...worker.agents!, child] }];
    // An engine whose chat routes aren't real yet: no composer that can't deliver.
    mount({ sup1: live }, { workspaces });
    await waitFor(() => expect(surface().dataset.card).toBe("live"));
    await flush();
    expect(screen.queryByTestId("chat-box")).toBeNull();
    // The live session sits in its card (ChatPane's TerminalFrame) with or without the box.
    expect(getComputedStyle(screen.getByTestId("terminal-surface")).borderRadius).toBe("10px");
    cleanup();
    const meta = { ...new FakeDaemon().data.meta, chat: true };
    const { daemon } = mount({ sup1: live, w1: live, c1: live }, { workspaces, meta }, undefined, "sup1", ["sup1", "w1", "c1"]);
    const box = await screen.findByTestId("chat-box");
    // A screenshot's thumbnail dropped over the terminal: bytes, no path.
    const shot = new File([new Uint8Array([137, 80, 78, 71])], "Screenshot.png", { type: "image/png" });
    fireEvent.drop(screen.getByTestId("terminal-surface"), { dataTransfer: { types: ["Files"], files: [shot], items: [] } });
    await within(box).findByTestId("attachment-chip");
    expect(daemon.chatDelivered).toEqual([]);
    fireEvent.click(within(box).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(daemon.chatDelivered).toEqual([{ agent: "sup1", text: "", attachments: ["Screenshot.png"] }]));
    await waitFor(() => expect(within(box).queryByTestId("attachment-chip")).toBeNull());
    pick("c1");
    await waitFor(() => expect(shownAgent()).toBe("c1"));
    expect(screen.queryByTestId("chat-box")).toBeNull();
  });

  it("crops Claude Code's prompt box from the pane while the message box stands in for it, typing going to the box, and shows a picker with the keyboard back", async () => {
    fake.Addon.fits = { cols: 80, rows: 20 };
    const meta = { ...new FakeDaemon().data.meta, chat: true };
    mount({ sup1: live }, { meta });
    const box = await screen.findByTestId("chat-box");
    const term = fake.Xterm.all.at(-1)!;
    const view = () => screen.getByTestId("terminal").dataset;
    // Claude Code 2.1.327's box as it draws it (tmux capture-pane, colours dropped), a numbered message typed in it,
    // drawn under a short transcript with blank rows below: hidden from its first rule down.
    const rule = "─".repeat(80);
    act(() => term.draw(["╭ Claude Code", rule, "❯ 1. Fix the bug", rule, "  ⏵⏵ auto mode on (shift+tab to cycle)", ...Array(15).fill("")]));
    await waitFor(() => expect(view().cropRows).toBe("4"));
    expect(view().cropFrom).toBe("1");
    // More transcript: the same box two rows lower, the mask with it, the client the same size.
    act(() => term.draw(["╭ Claude Code", "● Done.", "", rule, "❯ 1. Fix the bug", rule, "  ⏵⏵ auto mode on (shift+tab to cycle)", ...Array(17).fill("")]));
    await waitFor(() => expect(view().cropFrom).toBe("3"));
    expect([view().cropRows, term.rows]).toEqual(["4", 24]);
    expect(term.press("h")).toBe(false);
    const draft = within(box).getByRole<HTMLTextAreaElement>("textbox");
    await waitFor(() => expect(draft.value).toBe("h"));
    expect(document.activeElement).toBe(draft);
    // /model's picker in the box's place: every row shown, keys to the pane.
    act(() => term.draw([...Array(14).fill(""), "▔".repeat(80), "  Select model", "", "    1.  Default (recommended)", "  ❯ 2.  Opus 5.5 ✔", "    3.  Fable 5.2", "", "  Enter to save · Esc to cancel", "", ""]));
    await waitFor(() => expect(view().cropRows).toBe("0"));
    expect(term.press("1")).toBe(true);
    expect(draft.value).toBe("h");
  });

  it("keeps the draft typed in the message box when a screenshot is dropped, pasted or picked after it", async () => {
    const meta = { ...new FakeDaemon().data.meta, chat: true };
    mount({ sup1: live }, { meta });
    const box = await screen.findByTestId("chat-box");
    const draft = within(box).getByRole("textbox") as HTMLTextAreaElement;
    fireEvent.change(draft, { target: { value: "Look at this" } });
    const shot = (n: string) => new File([new Uint8Array([137, 80, 78, 71])], n, { type: "image/png" });
    const types = ["Files"];
    const area = screen.getByTestId("terminal-surface");
    const lit = () => within(box).getByTestId("chat-composer").hasAttribute("data-dropping");
    // The screen-reader announcement lives in a region mounted before any drag: it gains the drop word on enter and loses it on leave.
    const announcer = within(box).getByTestId("chat-drop-live");
    const announced = () => announcer.textContent !== "";
    expect(announced()).toBe(false);
    fireEvent.dragEnter(area, { dataTransfer: { types, files: [shot("a.png")], items: [{ kind: "file", type: "image/png" }] } });
    expect(lit()).toBe(true);
    expect(announced()).toBe(true);
    // The draft has text, so the placeholder is hidden: the prompt shows in the box's status line instead.
    expect(within(box).getByTestId("chat-drop-prompt").hasAttribute("data-dropping")).toBe(true);
    fireEvent.dragLeave(area, { dataTransfer: { types, files: [shot("a.png")], items: [] } });
    expect(lit()).toBe(false);
    expect(announced()).toBe(false);
    fireEvent.dragEnter(area, { dataTransfer: { types, files: [shot("a.png")], items: [{ kind: "file", type: "image/png" }] } });
    fireEvent.drop(area, { dataTransfer: { types, files: [shot("a.png")], items: [] } });
    await waitFor(() => expect(within(box).getAllByTestId("attachment-chip")).toHaveLength(1));
    expect(lit()).toBe(false);
    expect(announced()).toBe(false);
    expect(draft.value).toBe("Look at this");
    fireEvent.paste(draft, { clipboardData: { getData: () => "", files: [shot("b.png")] } });
    await waitFor(() => expect(within(box).getAllByTestId("attachment-chip")).toHaveLength(2));
    expect(draft.value).toBe("Look at this");
    fireEvent.change(within(box).getByTestId("chat-file-picker"), { target: { files: [shot("c.png")] } });
    await waitFor(() => expect(within(box).getAllByTestId("attachment-chip")).toHaveLength(3));
    expect((within(box).getByRole("textbox") as HTMLTextAreaElement).value).toBe("Look at this");
  });

  it("shows a native card, never a shell, for an agent whose process isn't running, with what it left behind a disclosure", async () => {
    // The supervisor's process is gone (liveness says so, the pane is dead): an ended card with Continue.
    const { daemon, term } = mount({ sup1: { live: false, text: "$ \n" } });
    await waitFor(() => expect(daemon.open.length).toBeGreaterThan(0));
    daemon.send({ type: "liveness", agents: { sup1: false } });
    const card = await screen.findByTestId("state-card");
    expect(card.dataset.kind).toBe("ended");
    expect(card.textContent).toContain("Claude Code ended");
    expect(screen.queryByTestId("terminal")).toBeNull(); // nothing of the dead pane (its shell prompt) is on screen
    expect(daemon.viewers("sup1")).toEqual([]);
    expect(within(card).getByRole("button", { name: "Continue" })).toBeTruthy();
    // What it left: the dead pane tmux kept, through a tmux client on its window.
    fireEvent.click(within(card).getByRole("button", { name: "Show what it left" }));
    await waitFor(() => expect(term().written).toBe(`\x1b[?1049h\x1b[H\x1b[2J$ \r\n\r\n${PANE_DEAD_LINE}`));
    expect(daemon.viewers("sup1")).toHaveLength(1);
    expect(screen.getByTestId("session-status").textContent).toContain("stopped");

    // Continue: the pane is live again (the chat came back); the card goes, and a fresh view shows it.
    daemon.data.terminals.sup1 = live;
    fireEvent.click(within(screen.getByTestId("state-card")).getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST").map((r) => r.path)).toEqual(["/sessions/sup1/continue"]));
    daemon.send({ type: "liveness", agents: { sup1: true } });
    await waitFor(() => expect(screen.queryByTestId("state-card")).toBeNull());
    await waitFor(() => expect(term().written).toBe(drawnLive));
    expect(daemon.viewers("sup1")).toHaveLength(1);
  });

  it("reopens a view whose client exited on request: a fresh view, the pane drawn again", async () => {
    const { daemon, term } = mount({ sup1: live });
    await waitFor(() => expect(term().written).toBe(drawnLive));
    const [first] = daemon.viewers("sup1");
    // The client exits (its view session went): a card over the surface, not a bare pane, with Reconnect.
    act(() => first.handlers.onExit(1));
    const card = await screen.findByTestId("state-card");
    expect(card.dataset.kind).toBe("disconnected");
    expect(card.textContent).toContain("The app's view of its pane closed.");
    fireEvent.click(within(card).getByRole("button", { name: "Reconnect" }));
    await waitFor(() => expect(screen.queryByTestId("state-card")).toBeNull());
    await waitFor(() => expect(daemon.viewers("sup1")).toHaveLength(1));
    expect(daemon.viewers("sup1")[0]).not.toBe(first);
    expect(first.closed).toBe(true);
    await waitFor(() => expect(term().written).toBe(drawnLive));
    daemon.print("sup1", "more");
    await waitFor(() => expect(term().written).toContain("more"));
  });

  it("shows a locked agent as a card, and a failed one saying why, with nothing popping up over it", async () => {
    // Another agent's item, on the same CLI but another key: never the failed worker's to show.
    const credentials: InboxItemDTO = { kind: "credentials", reason: "credentials need attention", agent_id: "w9", workspace_id: "proj/other", detail: `${worker.agents![0].provider} auth login` };
    const failed = { ...worker, agents: [{ ...worker.agents![0], status: "failed", failed_why: "auth" }] };
    const locked = { ...root, agents: [{ ...root.agents![0], locked: "sam@example.com" }] };
    const { daemon } = mount({ sup1: live, w1: live }, { workspaces: [locked, failed], inbox: [credentials] });
    const card = await screen.findByTestId("state-card");
    expect(card.textContent).toContain("Locked by sam@example.com");
    expect(within(card).queryByRole("button", { name: "Continue" })).toBeNull();
    // Nothing of its conversation is opened.
    expect(daemon.views).toEqual([]);

    // The failed worker: its card says why; the sign-in itself is the Inbox card's, nothing opens over the session.
    pick("w1");
    const why = await screen.findByTestId("state-card");
    expect(why.dataset.kind).toBe("failed");
    expect(why.textContent).not.toContain(credentials.detail);
    expect(why.textContent).not.toContain("Sign in");
    expect(screen.getByTestId("session-status").textContent).toContain("credentials need attention");
    expect(screen.queryByTestId("terminal")).toBeNull(); // its pane, a shell prompt by now, is never the surface
    expect(within(why).queryByRole("button", { name: /Sign in/ })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([
    ["Close", "Confirm close", "/agents/w1/close"],
    ["Kill", "Confirm kill", "/agents/w1/kill"],
  ])("%s falls back to the supervisor", async (label, confirm, path) => {
    const { daemon } = mount({ sup1: live, w1: live });
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    pick("w1");
    await waitFor(() => expect(shownAgent()).toBe("w1"));

    // Close and kill wait behind the agent card's ⋯ menu, then ask once more.
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: label }));
    fireEvent.click(screen.getByRole("button", { name: confirm }));
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    expect(daemon.requests.filter((r) => r.method === "POST")).toEqual([{ method: "POST", path, query: {}, body: {} }]);
  });

  it("rewinds a worker from its ⋯ to a turn, on a profile, with a note, saying first what goes; a turn it has no snapshot of is said, and the fresh worker is shown", async () => {
    const profiles = [
      { name: "claude", description: "Claude Code", provider: "claude" },
      { name: "codex", description: "Codex", provider: "codex" },
    ];
    const { daemon, term } = mount({ sup1: live, w1: { ...live, screen: "worker pane" } }, { turns: { w1: 3 }, profiles });
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    pick("w1");
    await waitFor(() => expect(shownAgent()).toBe("w1"));

    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.queryByRole("menuitem", { name: "Hand over…" })).toBeNull(); // the supervisor's alone
    fireEvent.click(screen.getByRole("menuitem", { name: "Rewind…" }));
    const dialog = screen.getByRole("dialog", { name: "Confirm rewind" });
    const go = () => within(dialog).getByRole("button", { name: /^Rewind to turn/ });
    expect((go() as HTMLButtonElement).disabled).toBe(true); // no turn yet
    await waitFor(() => expect(within(dialog).getByRole("option", { name: "codex" })).toBeTruthy());
    expect(within(dialog).queryByRole("option", { name: "claude" })).toBeNull(); // "Same (claude)" stands for it

    fireEvent.change(within(dialog).getByLabelText("Turn"), { target: { value: "5" } });
    fireEvent.change(within(dialog).getByLabelText("Profile"), { target: { value: "codex" } });
    fireEvent.change(within(dialog).getByLabelText("Note"), { target: { value: "keep the old flag" } });
    expect(screen.getByTestId("rewind-consequence").textContent).toContain("w1 is stopped and its worktree goes back to how it was after turn 5");
    fireEvent.click(go());
    // The job fails (rewind.rewind's own refusal): said in the dialog, nothing else changes.
    await waitFor(() => expect(within(dialog).getByText("w1 has no turn 5; its snapshots: 1, 2, 3")).toBeTruthy());
    expect(shownAgent()).toBe("w1");

    fireEvent.change(within(dialog).getByLabelText("Turn"), { target: { value: "2" } });
    fireEvent.click(go());
    expect(daemon.requests.filter((r) => r.method === "POST").map((r) => [r.path, r.body])).toEqual([
      ["/agents/w1/rewind", { to: 5, profile: "codex", note: "keep the old flag" }],
      ["/agents/w1/rewind", { to: 2, profile: "codex", note: "keep the old flag" }],
    ]);
    // The fresh worker takes w1's place, on codex, and is the one shown, streaming its own pane.
    await waitFor(() => expect(shownAgent()).toMatch(/^w1-r\d+$/));
    const fresh = shownAgent()!;
    expect(daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === fresh)?.profile).toBe("codex");
    await waitFor(() => expect(daemon.viewers(fresh)).toHaveLength(1));
    await waitFor(() => expect(term().written).toContain("worker pane"));
  });

  it("keeps a rewind's card through its worker leaving the tree, saying how it ended either way, with the profiles of the worker's own repo", async () => {
    // The worker works in an attached repo with its own profiles, not the session's.
    const LIB = "/home/u/lib";
    const away = { ...worker, id: "lib/feat-ls", path: `${LIB}/.brindle/worktrees/feat/ls` };
    const { daemon, sync } = mount(
      { sup1: live, w1: live },
      {
        repos: [{ repo_root: REPO, name: "proj" }, { repo_root: LIB, name: "lib" }],
        workspaces: [root, away],
        turns: { w1: 3 },
        profilesByRepo: { [REPO]: [{ name: "proj-local", description: "", provider: "claude" }], [LIB]: [{ name: "lib-local", description: "", provider: "claude" }] },
      },
    );
    daemon.holdJobs = true;
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    pick("w1");
    await waitFor(() => expect(shownAgent()).toBe("w1"));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Rewind…" }));
    const dialog = () => screen.getByRole("dialog", { name: "Confirm rewind" });
    await waitFor(() => expect(within(dialog()).getByRole("option", { name: "lib-local" })).toBeTruthy());
    expect(within(dialog()).queryByRole("option", { name: "proj-local" })).toBeNull();
    expect(daemon.requests.filter((r) => r.path === "/profiles").map((r) => r.query.repo)).toEqual([LIB]);

    // Dismissed before its fresh worker exists: the view falls back to the supervisor, the card stays.
    fireEvent.change(within(dialog()).getByLabelText("Turn"), { target: { value: "2" } });
    fireEvent.change(within(dialog()).getByLabelText("Profile"), { target: { value: "lib-local" } });
    fireEvent.click(within(dialog()).getByRole("button", { name: "Rewind to turn 2" }));
    const dismissed = (id: string) => !daemon.data.workspaces.some((w) => w.agents?.some((a) => a.id === id));
    await waitFor(() => expect(dismissed("w1")).toBe(true));
    await act(() => sync.refresh()); // a snapshot taken in between
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    expect(within(dialog()).getByRole("button", { name: "Rewinding…" })).toBeTruthy();
    daemon.releaseJobs();
    await waitFor(() => expect(shownAgent()).toBe("w1-r2"));
    expect(screen.getByRole("dialog", { name: "Result" }).textContent).toContain("Rewound to turn 2: w1-r2 starts fresh");

    // Again, the spawn failing after the worker was dismissed: the failure is said in the card, over the supervisor.
    daemon.data.rewindFails = "claude isn't signed in";
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Rewind…" }));
    fireEvent.change(within(dialog()).getByLabelText("Turn"), { target: { value: "1" } });
    fireEvent.click(within(dialog()).getByRole("button", { name: "Rewind to turn 1" }));
    await waitFor(() => expect(dismissed("w1-r2")).toBe(true));
    await act(() => sync.refresh());
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    daemon.releaseJobs();
    await waitFor(() => expect(within(dialog()).getByText("claude isn't signed in")).toBeTruthy());
    expect(shownAgent()).toBe("sup1");
  });

  it("transfer: moves a scratch session's work into a repo from the supervisor's ⋯, saying first what happens; a folder outside a repo is refused there", async () => {
    const SCRATCH = "/home/u/.brindle/scratch/notes-20261020";
    const scratch = { ...root, id: "notes-20261020", name: "notes-20261020", path: SCRATCH, agents: [{ ...root.agents![0], id: "s1" }] };
    const { daemon, sync } = mount(
      { s1: live },
      {
        repos: [{ repo_root: REPO, name: "proj" }, { repo_root: SCRATCH, name: "notes-20261020" }],
        sessions: [{ ...session, id: "s1", workspace_id: "notes-20261020" }],
        workspaces: [scratch],
      },
      undefined,
      "s1",
      ["s1"],
      SCRATCH,
    );
    await waitFor(() => expect(shownAgent()).toBe("s1"));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Move to a repo…" }));
    const dialog = screen.getByRole("dialog", { name: "Confirm transfer" });
    // The repos to move into: the real ones only, and any other folder.
    expect(within(dialog).getAllByRole("option").map((o) => o.textContent)).toEqual(["proj", "Another folder…"]);
    expect(screen.getByTestId("transfer-consequence").textContent).toContain("replayed onto a new branch brindle/from-notes-20261020 of proj");

    fireEvent.change(within(dialog).getByLabelText("Repository"), { target: { value: "" } });
    fireEvent.change(within(dialog).getByLabelText("Repository path"), { target: { value: "/home/u/Downloads" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Move the work" }));
    await waitFor(() => expect(within(dialog).getByText(/\/home\/u\/Downloads isn't inside a git repository/)).toBeTruthy());

    fireEvent.change(within(dialog).getByLabelText("Repository"), { target: { value: REPO } });
    fireEvent.change(within(dialog).getByLabelText("Branch"), { target: { value: "feat/notes" } });
    // The scratch root is paused and leaves the snapshot before the job ends: the card stays and says how it went.
    daemon.holdJobs = true;
    fireEvent.click(within(dialog).getByRole("button", { name: "Move the work" }));
    await waitFor(() => expect(daemon.data.workspaces.flatMap((w) => w.agents ?? []).some((a) => a.id === "s1")).toBe(false));
    await act(() => sync.refresh());
    await waitFor(() => expect(screen.queryByTestId("agent-id")).toBeNull());
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull(); // no agent left to act on
    expect(within(screen.getByRole("dialog", { name: "Confirm transfer" })).getByRole("button", { name: "Moving…" })).toBeTruthy();
    daemon.holdJobs = false;
    daemon.releaseJobs();
    await waitFor(() => expect(screen.getByRole("dialog", { name: "Result" }).textContent).toContain("Moved 2 commits into proj on feat/notes"));
    expect(daemon.requests.filter((r) => r.method === "POST").map((r) => [r.path, r.body])).toEqual([
      ["/sessions/s1/transfer", { target_path: "/home/u/Downloads" }],
      ["/sessions/s1/transfer", { target_path: REPO, branch: "feat/notes" }],
    ]);
    expect(daemon.data.workspaces.some((w) => w.id === "proj/feat-notes")).toBe(true);
    expect(daemon.data.sessions.find((s) => s.id === "s1")?.status).toBe("paused");

    // As the engine answers while one runs: the same target again is that job, another a 409.
    const direct = daemon.client();
    const [first, again, elsewhere] = await Promise.allSettled([
      direct.transfer("s1", { target_path: REPO, branch: "feat/more" }),
      direct.transfer("s1", { target_path: REPO, branch: "feat/more" }),
      direct.transfer("s1", { target_path: REPO, branch: "feat/other" }),
    ]);
    expect(first.status === "fulfilled" && again.status === "fulfilled" && again.value.job === first.value.job).toBe(true);
    expect(elsewhere.status === "rejected" && (elsewhere.reason as { status: number }).status).toBe(409);
  });

  it("hands the session over from the supervisor's ⋯: a destination is required, the request carries it and the note, and the new session opens", async () => {
    const { daemon, opened } = mount({ sup1: live, w1: live });
    await waitFor(() => expect(shownAgent()).toBe("sup1"));
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Hand over…" }));
    const dialog = screen.getByRole("dialog", { name: "Confirm handover" });
    const confirm = within(dialog).getByRole("button", { name: "Confirm handover" }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(within(dialog).getByLabelText("Branch or worktree"), { target: { value: "dev/next" } });
    fireEvent.change(within(dialog).getByLabelText("Handoff note"), { target: { value: "merge w1 first" } });
    fireEvent.click(confirm);
    await waitFor(() => expect(opened).toEqual([["new1", REPO]]));
    expect(daemon.requests.filter((r) => r.method === "POST").map((r) => [r.path, r.body])).toEqual([["/sessions/sup1/handover", { to: "dev/next", note: "merge w1 first" }]]);
  });

  it.each(["accessible", "locked"] as const)("reads a paused native session outside the live snapshot when it is %s", async (access) => {
    const native: AgentDTO = { ...root.agents![0], provider: "native", surface: "native" };
    let pausedDetail: AgentDTO | undefined;
    const events: NativeEvent[] = [
      { v: 1, seq: 1, ts: 1, type: "turn_start", content: "go" },
      { v: 1, seq: 2, ts: 2, type: "error", kind: "CredentialError", credential: "aws", message: "Credentials unavailable" },
      { v: 1, seq: 3, ts: 3, type: "turn_end", reason: "error", steps: 0 },
    ];
    const { daemon, sync } = mount({}, { workspaces: [{ ...root, agents: [native] }] }, (daemon) => {
      vi.stubGlobal("WebSocket", class extends FakeSocket {
        constructor(url: string) { super(daemon, url); }
        send(frame: string) {
          super.send(frame);
          if (this.authed && this.url.searchParams.get("agent") === native.id) {
            this.deliver({ type: "agent_events", agent_id: native.id, events });
          }
        }
      });
      return async (input, init) => {
        if (pausedDetail && String(input).endsWith(`/agents/${native.id}`)) return Response.json(pausedDetail);
        return daemon.fetch(input, init);
      };
    });
    expect((await screen.findByTestId("stopped")).dataset.state).toBe("credentials");

    pausedDetail = { ...native, status: "exited", locked: access === "locked" ? "another identity" : undefined };
    daemon.data.workspaces = [{ ...root, agents: [] }];
    daemon.data.sessions = [{ ...session, status: "paused" }];
    await act(async () => {
      daemon.publish("session.paused", { root_id: native.id });
      await sync.refresh();
    });
    await screen.findByTestId("session-id");
    await waitFor(() => expect(screen.getByTestId("session-status").dataset.state).toBe("paused"));

    if (access === "locked") {
      const card = await screen.findByRole("region", { name: /Locked by/ });
      expect(within(card).queryByRole("button", { name: "Continue" })).toBeNull();
      expect(screen.queryByTestId("native-conversation")).toBeNull();
      return;
    }
    const card = await screen.findByTestId("stopped");
    expect(card.dataset.state).toBe("credentials");
    await act(async () => fireEvent.click(within(card).getByRole("button", { name: "Continue" })));
    expect(daemon.data.sessions[0].status).toBe("idle");
    expect(daemon.data.workspaces[0].agents?.some((agent) => agent.id === native.id)).toBe(true);
  });

  it("offers Continue in a native session's header and keeps its sidebar row when it pauses before the lists say so", async () => {
    const native: AgentDTO = { ...root.agents![0], provider: "native", surface: "native", model_display: "Claude Sonnet 4.5" };
    const withSidebar = (node: ReactNode) => <WithSidebar>{node}</WithSidebar>;
    const { daemon, sync } = mount({}, { workspaces: [{ ...root, agents: [native] }] }, undefined, "sup1", ["sup1"], REPO, undefined, withSidebar);
    const header = await screen.findByTestId("native-header");
    await within(header).findByRole("button", { name: "Pause" });
    await waitFor(() => expect(sessionRowOf("sup1")).not.toBeNull());

    // Its runner stopped on a sign-in failure: the snapshot has the root paused, and the lists, read
    // in the moment between the chat exiting and the session pausing, have it in neither list.
    daemon.data.sessions = [];
    daemon.data.workspaces = [{ ...root, agents: [{ ...native, status: "paused" }] }];
    const reads = () => daemon.requests.filter((r) => r.method === "GET" && r.path === "/sessions").length;
    const before = reads();
    await act(async () => {
      daemon.publish("agent.status", { agent_id: native.id, root_id: native.id, payload: { status: "paused" } });
      // Its runner has exited: the liveness sweep says its pane is gone.
      daemon.send({ type: "liveness", agents: { [native.id]: false } });
      await sync.refresh();
    });
    // The lists have been read again since (without it).
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
    await act(flush);

    await within(screen.getByTestId("native-header")).findByRole("button", { name: "Continue" });
    expect(within(screen.getByTestId("native-header")).queryByRole("button", { name: "Pause" })).toBeNull();
    expect(sessionRowOf("sup1")).not.toBeNull();
    // Its row, still in the live group, says paused as the header does.
    expect(screen.getByTestId("session-mark").dataset.state).toBe("paused");
  });

  it("shows a paused session as a card that names it, and continues it from the bar: the engine's preflight first when it asks", async () => {
    const paused: SessionDTO = { ...session, id: "sup0", status: "paused", goal: "Refactor the cache" };
    const goal: GoalDTO = { root_id: "sup0", enabled: false, goal: "Refactor the cache", state: "paused", progress: 0, milestones: [{ id: 1, position: 1, title: "Read it", status: "passed" }, { id: 2, position: 2, title: "Write it", status: "pending" }] };
    const { daemon } = mount({}, { sessions: [session, paused], goal, preflight: { claude: [{ id: "trust", kind: "trust", label: "Trust the folder /home/u/proj", detail: "Claude Code asks once per folder.", done: false }] } }, undefined, "sup0");
    // The card says "isn't running" until the sessions list reports the pause, which can be after the status
    // line says it: wait for the card itself.
    await waitFor(() => expect(screen.getByTestId("state-card").textContent).toContain("is paused"));
    const card = screen.getByTestId("state-card");
    expect(card.dataset.kind).toBe("ended");
    expect(fake.Xterm.all).toHaveLength(0);
    expect(screen.getByTestId("session-status").textContent).toContain("paused");
    expect(screen.getByTestId("session-bar").textContent).not.toContain("Refactor the cache"); // the goal is the sidebar's
    // A paused root is in no snapshot, so with nothing of its own here every paused session would look the same.
    expect(screen.getByTestId("session-id").textContent).toBe("sup0");
    expect(screen.getByTestId("state-card-session").textContent).toBe("Refactor the cache");
    // A paused session's changes open too, read-only; ← Chat brings the card back.
    fireEvent.click(screen.getByTestId("open-changes"));
    await within(screen.getByTestId("session-changes")).findByRole("navigation", { name: "Changed files" });
    expect(screen.getByTestId("new-file")).toHaveProperty("disabled", true);
    fireEvent.click(screen.getByTestId("back-to-chat"));
    expect(screen.getByTestId("session-changes").hidden).toBe(true);
    expect(screen.getByTestId("state-card")).toBeTruthy();

    // Continue, from the bar this time, is refused until Claude Code's preflight is settled: the engine's items
    // as native UI on the surface, no launch.
    fireEvent.click(within(screen.getByTestId("session-bar")).getByRole("button", { name: "Continue" }));
    const preflight = await screen.findByTestId("preflight");
    expect(preflight.textContent).toContain("Before Claude Code can start");
    expect(preflight.textContent).toContain("Trust the folder /home/u/proj");
    expect(within(preflight).getByRole("button", { name: "Continue" })).toHaveProperty("disabled", true);
    fireEvent.click(within(preflight).getByRole("button", { name: "Trust this folder" }));
    await waitFor(() => expect(within(preflight).getByRole("button", { name: "Continue" })).toHaveProperty("disabled", false));
    expect(preflight.textContent).toContain("Claude Code is ready");
    fireEvent.click(within(preflight).getByRole("button", { name: "Continue" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST").map((r) => r.path)).toEqual(["/sessions/sup0/continue", "/providers/claude/preflight/trust", "/sessions/sup0/continue"]));
    await waitFor(() => expect(screen.getByTestId("session-status").textContent).toContain("idle"));
    expect(screen.queryByTestId("preflight")).toBeNull();
  });

  it("keeps a session the restarted engine is bringing back restarting, not paused with Continue or Reopen, until it is live; paused after that, it is paused", async () => {
    // The app's gate as /v1/meta reads after an update: resuming, with this session still to come back.
    const gate: { set?: (p: PanesReady) => void } = {};
    function Gate({ children }: { children: ReactNode }) {
      const [panes, set] = useState<PanesReady>({ ready: false, epoch: 0, recovery: { done: 0, total: 1 }, pending: ["sup1"] });
      gate.set = set;
      return <PanesReadyContext.Provider value={panes}>{children}</PanesReadyContext.Provider>;
    }
    // The last daemon paused it on its way out: its row says paused and its root is in no snapshot.
    const { daemon, sync } = mount({ sup1: live }, { sessions: [{ ...session, status: "paused" }], workspaces: [{ ...root, agents: [] }] }, undefined, "sup1", ["sup1"], REPO, undefined, (node) => <Gate>{node}</Gate>);
    await waitFor(() => expect(screen.getByTestId("session-status").dataset.state).toBe("restarting"));
    expect((await screen.findByTestId("state-card")).dataset.kind).toBe("returning");
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reopen" })).toBeNull();

    // Released ahead of another session still to come back, before its row is read again: still restarting.
    act(() => gate.set!({ ready: false, epoch: 0, recovery: { done: 1, total: 2 }, pending: ["other"], back: ["sup1"], stale: ["sup1"] }));
    expect(screen.getByTestId("session-status").dataset.state).toBe("restarting");
    // Back: the engine lists it live with its pane, and the feed's row has been read again.
    daemon.data.sessions = [session];
    daemon.data.workspaces = windowed([root]);
    act(() => daemon.publish("session.changed", { root_id: "sup1" }));
    await act(() => sync.refresh());
    act(() => gate.set!({ ready: false, epoch: 0, recovery: { done: 1, total: 2 }, pending: ["other"], back: ["sup1"], stale: [] }));
    await waitFor(() => expect(surface().dataset.card).toBe("live"));
    expect(screen.getByTestId("session-status").dataset.state).not.toBe("restarting");
    expect(screen.queryByRole("button", { name: "Reopen" })).toBeNull();

    // Paused by the person while the other is still coming back: paused, with Continue and Reopen.
    fireEvent.click(within(screen.getByTestId("session-bar")).getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Reopen" })).toBeTruthy());
    expect(screen.getByTestId("session-status").dataset.state).not.toBe("restarting");
    expect(within(screen.getByTestId("session-bar")).getByRole("button", { name: "Continue" })).toBeTruthy();
  });
});

/* The app's pane view: a real tmux client on a pty, opened through PtyViews (the shell's in the app). */
describe("SessionScreen, the pty view", () => {
  it("draws the live pane on the app canvas and follows a theme switch", async () => {
    const sheet = appThemeSheet();
    try {
      document.documentElement.dataset.theme = "light";
      const { term } = mount({ sup1: live, w1: live });
      await waitFor(() => expect(surface().dataset.card).toBe("live"));
      const canvas = document.createElement("div");
      canvas.style.background = token("--canvas");
      const terminalSurface = screen.getByTestId("terminal-surface");
      const terminal = term();
      expect(terminal.options.theme?.background).toBe(token("--canvas"));
      expect(terminalSurface.style.background).toBe(canvas.style.background);
      act(() => { document.documentElement.dataset.theme = "dark"; });
      await waitFor(() => expect(terminal.options.theme?.background).toBe(token("--canvas")));
      expect(term()).toBe(terminal);
      expect(terminalSurface.style.background).toBe("");
    } finally {
      sheet.remove();
    }
  });

  it("replaces a missing pane at launch and follows recovery without applying an old pane check", async () => {
    const v = views({ kind: "ready", tmux: "tmux 3.8" });
    let pane = "%96";
    let status = "idle";
    let release: (() => void) | undefined;
    let hold = false;
    const { daemon, sync } = mount({}, { workspaces: [{ ...root, agents: [{ ...root.agents![0], window: pane }] }] }, (daemon) => async (input, init) => {
      if (String(input).endsWith("/agents/sup1")) {
        const response = new Response(JSON.stringify({ ...root.agents![0], window: pane, status, tmux_server: "brindle" }));
        if (hold) {
          hold = false;
          await new Promise<void>((resolve) => { release = resolve; });
        }
        return response;
      }
      return daemon.fetch(input, init);
    }, "sup1", ["sup1"], REPO, v.value);
    await waitFor(() => expect(screen.getByTestId("terminal").dataset.target).toBe("%96"));
    pane = "%102";
    act(() => v.opened[0].handlers.onError("tmux couldn't make the view: can't find pane: %96"));
    await waitFor(() => expect(screen.getByTestId("terminal").dataset.target).toBe("%102"));
    expect(screen.queryByTestId("state-card")).toBeNull();
    status = "paused";
    act(() => v.opened.at(-1)!.handlers.onError("tmux couldn't make the view: can't find pane: %102"));
    await waitFor(() => expect(screen.getByTestId("state-card").dataset.kind).toBe("ended"));
    expect(screen.queryByTestId("terminal")).toBeNull();
    expect(within(screen.getByTestId("state-card")).getByRole("button", { name: "Continue" })).toBeTruthy();
    hold = true;
    daemon.data.workspaces[0].agents![0].status = "waiting";
    act(() => daemon.publish("agent.status", { agent_id: "sup1", payload: { status: "waiting" } }));
    await waitFor(() => expect(release).toBeTruthy());
    await act(() => sync.idle());
    const oldView = v.opened.at(-1)!;
    status = "idle";
    pane = "%103";
    daemon.data.workspaces[0].agents![0].status = "idle";
    act(() => daemon.publish("agent.status", { agent_id: "sup1", payload: { status: "idle" } }));
    await act(() => sync.refresh());
    await waitFor(() => expect(screen.getByTestId("terminal").dataset.target).toBe("%103"));
    await act(async () => release?.());
    act(() => oldView.handlers.onError("old view closed"));
    expect(screen.queryByTestId("state-card")).toBeNull();
    status = "done";
    daemon.data.workspaces[0].agents![0].status = "done";
    act(() => daemon.publish("agent.status", { agent_id: "sup1", payload: { status: "done" } }));
    await act(() => sync.refresh());
    act(() => v.opened.at(-1)!.handlers.onError("can't find pane: %103"));
    expect(screen.queryByTestId("terminal")).toBeNull();
  });

  /* PtyViews recording each view the surface opens. */
  function views(status: PtyStatus) {
    const opened: { at: PtyViewTarget; size: { cols: number; rows: number }; handlers: PtyViewHandlers; written: string[]; closed: boolean }[] = [];
    const copied: string[] = [];
    const rechecks = { n: 0 };
    const value: PtyViews = {
      recheck: () => void rechecks.n++,
      status,
      open(at, size, handlers) {
        const view = { at, size, handlers, written: [] as string[], closed: false };
        opened.push(view);
        return { write: (d) => view.written.push(d), resize() {}, focus() {}, close: () => void (view.closed = true) };
      },
      copy: (text) => (copied.push(text), Promise.resolve()),
      paste: () => Promise.resolve(""),
    };
    return { value, opened, copied, rechecks };
  }

  it("says a browser tab, with no shell, can't show a pane, and neither can a window the engine names none for, offering to look again", async () => {
    const { sync } = mount({ sup1: live, w1: live }, {}, undefined, "sup1", ["sup1", "w1"], REPO, null);
    let card = await screen.findByTestId("state-card");
    expect(card.dataset.kind).toBe("failed");
    expect(card.textContent).toContain("Claude Code can't be shown");
    expect(card.textContent).toContain(NO_SHELL);
    expect(within(card).queryByRole("button", { name: "Restart" })).toBeNull();
    expect(screen.queryByTestId("terminal")).toBeNull();
    sync.stop();
    cleanup();

    const v = views({ kind: "ready", tmux: "tmux 3.8" });
    const unnamed = { ...worker, agents: worker.agents!.map((a) => ({ ...a, window: null })) };
    const again = mount({ sup1: live, w1: live }, { workspaces: [root, unnamed] }, undefined, "sup1", ["sup1", "w1"], REPO, v.value);
    await waitFor(() => expect(v.opened).toHaveLength(1));
    pick("w1");
    card = await screen.findByTestId("state-card");
    expect(card.textContent).toContain(NO_WINDOW);
    expect(within(card).getByRole("button", { name: "Check again" })).toBeTruthy();
    expect(v.opened).toHaveLength(1);
    again.sync.stop();
  });

  it("says why a view couldn't open (the agents' tmux too old), and offers to look again, which opens it afresh, not to restart the agent", async () => {
    const v = views({ kind: "ready", tmux: "tmux 3.8" });
    mount({ sup1: live, w1: live }, {}, undefined, "sup1", ["sup1", "w1"], REPO, v.value);
    await waitFor(() => expect(v.opened).toHaveLength(1));
    const message = "The agents' tmux server is tmux 3.0a, and brindle needs tmux 3.2 or newer to show a session. Update tmux, then reopen the session.";
    act(() => v.opened[0].handlers.onError(message));
    await waitFor(() => expect(screen.getByTestId("state-card").dataset.kind).toBe("failed"));
    const card = screen.getByTestId("state-card");
    expect(card.textContent).toContain("Claude Code can't be shown");
    expect(card.textContent).toContain(message);
    expect(within(card).queryByRole("button", { name: "Restart" })).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "Check again" }));
    expect(v.rechecks.n).toBe(1);
    // A fresh view, the pane shown again once it opens.
    await waitFor(() => expect(v.opened).toHaveLength(2));
    expect(v.opened[1].at).toEqual(v.opened[0].at);
    expect(screen.queryByTestId("state-card")).toBeNull();
    expect(screen.getByTestId("terminal").dataset.pty).toBe("1");
  });

});
