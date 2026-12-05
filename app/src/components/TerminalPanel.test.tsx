import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DaemonClient } from "../api/client";
import { PtyViewsProvider, type PtyViews } from "../api/ptyView";
import type { WorkspaceDTO } from "../api/schema";
import { BASE_URL, FakeDaemon, TOKEN } from "../test/fakeDaemon";
import { standInViews } from "../test/panes";
import type { PtyTerminalProps } from "./PtyTerminal";
import { TerminalPanel, TerminalProvider, TerminalToggle, shellPlace } from "./TerminalPanel";

/* PtyTerminal's stand-in: it names the pane it shows, and says its view is live, or (a target in `unattached`) that it couldn't attach.
   With `real.on`, the real PtyTerminal (xterm.js in jsdom), its xterm.js recorded in `xterms`, to select in it. */
const unattached = vi.hoisted(() => new Set<string>());
const real = vi.hoisted(() => ({ on: false }));
const xterms = vi.hoisted(() => [] as import("@xterm/xterm").Terminal[]);
vi.mock("@xterm/xterm", async (original) => {
  const actual = await original<typeof import("@xterm/xterm")>();
  class Recorded extends actual.Terminal {
    constructor(...args: ConstructorParameters<typeof actual.Terminal>) {
      super(...args);
      xterms.push(this);
    }
  }
  return { ...actual, Terminal: Recorded };
});
vi.mock("./PtyTerminal", async (original) => {
  const actual = await original<typeof import("./PtyTerminal")>();
  return {
    PtyTerminal: (props: PtyTerminalProps) => {
      const { at, onView } = props;
      useEffect(() => {
        if (!real.on) onView?.(unattached.has(at.target) ? { kind: "error", message: `can't find pane: ${at.target}` } : { kind: "live" });
      }, [at.target, onView]);
      return real.on ? <actual.PtyTerminal {...props} /> : <div data-testid="terminal" data-target={at.target} />;
    },
  };
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  unattached.clear();
  real.on = false;
  xterms.length = 0;
  vi.unstubAllGlobals();
});

const REPO = "/home/sam/Projects/pawdelta";
const WORKTREE = `${REPO}/.brindle/worktrees/docs/readme`;
const repos = [{ repo_root: REPO, name: "pawdelta" }];
const workspaces: WorkspaceDTO[] = [
  { id: "pawdelta/main", name: "main", branch: "main", path: REPO, agents: [{ id: "sup-42" } as never] },
  { id: "pawdelta/docs-readme", name: "docs-readme", branch: "docs/readme", path: WORKTREE, agents: [{ id: "a7aaa807" } as never] },
];
const here = shellPlace({ screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" }, repos, workspaces);

/* The panel and its toggle over the fake daemon, whose routes in `failing` ("POST /v1/terminals/shell") fail once
   with a 500, and those in `holding` answer only on release(), all together. */
function setup(views: PtyViews = standInViews) {
  const daemon = new FakeDaemon({ repos, workspaces });
  const failing: string[] = [];
  const holding: string[] = [];
  let release: () => void = () => {};
  const held = new Promise<void>((ok) => (release = ok));
  const fetch: typeof globalThis.fetch = async (input, init) => {
    const key = `${init?.method ?? "GET"} ${new URL(String(input)).pathname}`;
    if (holding.includes(key)) await held;
    const at = failing.indexOf(key);
    if (at < 0) return daemon.fetch(input, init);
    failing.splice(at, 1);
    return new Response(JSON.stringify({ error: { code: "internal", message: "tmux said no" } }), { status: 500 });
  };
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch });
  const ui = (v: PtyViews, place = here) => (
    <PtyViewsProvider value={v}>
      <TerminalProvider client={client} here={place}>
        <TerminalToggle />
        <TerminalPanel />
      </TerminalProvider>
    </PtyViewsProvider>
  );
  const view = render(ui(views));
  return { daemon, failing, holding, release, rerender: (v: PtyViews, place = here) => view.rerender(ui(v, place)) };
}

describe("TerminalPanel", () => {
  it("terminal follows the session's worktree on opening and navigation, including a paused supervisor and pending starts", async () => {
    const other = { ...workspaces[1], id: "pawdelta/session-b", path: `${REPO}/.brindle/worktrees/session-b`, agents: [] };
    const session = { id: "sup-b", workspace_id: other.id };
    const route = { screen: "session", root: session.id, repo: REPO } as const;
    const places = [...workspaces, { ...other, agents: [{ id: session.id } as never] }];
    const second = shellPlace(route, repos, places);
    const { daemon, holding, release, rerender } = setup();
    daemon.data.workspaces = places;
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    await screen.findByTestId("terminal");
    const firstTarget = daemon.actions[0].target;

    // Same repo, different session: create its own shell while the panel stays open.
    holding.push("POST /v1/terminals/shell");
    rerender(standInViews, second);
    expect(screen.queryByTestId("terminal")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Another shell" }));
    // Back to A before B answers: the late shell must not take over A's panel.
    rerender(standInViews, here);
    expect(screen.getByTestId("terminal").dataset.target).toBe(firstTarget);
    release();
    await waitFor(() => expect(daemon.shells).toHaveLength(2));
    expect(daemon.shells.map((s) => s.cwd)).toEqual([WORKTREE, other.path]);
    expect(screen.getByTestId("terminal").dataset.target).toBe(firstTarget);

    // A paused supervisor leaves the live agent list; the session row still owns its checkout.
    const paused = shellPlace(route, repos, [...workspaces, other], session);
    expect(paused?.cwd).toBe(other.path);
    rerender(standInViews, paused);
    const secondTarget = daemon.actions[1].target;
    expect(screen.getByTestId("terminal").dataset.target).toBe(secondTarget);
    // A selected worker that disappeared also falls back to that supervisor.
    expect(shellPlace({ ...route, agent: "gone" }, repos, [...workspaces, other], session)?.cwd).toBe(other.path);

    // Collapsed navigation is lazy; opening chooses the folder, even after selecting another tab.
    fireEvent.click(screen.getByRole("button", { name: "Hide the Terminal" }));
    rerender(standInViews, here);
    fireEvent.keyDown(window, { key: "`", code: "Backquote", ctrlKey: true });
    expect(screen.getByTestId("terminal").dataset.target).toBe(firstTarget);
    fireEvent.click(screen.getAllByRole("tab")[1]);
    expect(screen.getByTestId("terminal").dataset.target).toBe(secondTarget);
    fireEvent.click(screen.getByRole("button", { name: "Hide the Terminal" }));
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    expect(screen.getByTestId("terminal").dataset.target).toBe(firstTarget);
    expect(daemon.shells).toHaveLength(2);

    // An unresolved session must never open a shell at the repo root.
    const unknown = shellPlace({ ...route, root: "unknown" }, repos, places);
    expect(unknown).toBeNull();
    rerender(standInViews, unknown);
    expect(screen.queryByTestId("terminal")).toBeNull();
    rerender(standInViews, paused);
    expect(screen.getByTestId("terminal").dataset.target).toBe(secondTarget);
    // + still opens in the screen's folder after manually viewing a different shell.
    fireEvent.click(screen.getAllByRole("tab")[0]);
    fireEvent.click(screen.getByRole("button", { name: "Another shell" }));
    await waitFor(() => expect(daemon.shells).toHaveLength(3));
    expect(daemon.shells[2].cwd).toBe(other.path);
    expect(screen.getByTestId("terminal").dataset.target).toBe(daemon.actions[2].target);
  });

  it("opens shells with the toggle and +, with tab close controls that close an inactive shell and report failures", async () => {
    const { daemon, failing } = setup();
    const calls = () => daemon.requests.filter((r) => r.path.startsWith("/terminals")).map((r) => `${r.method} ${r.path}`);
    expect(screen.queryByTestId("terminal-panel")).toBeNull();

    // Open: a shell in a7aaa807's worktree, its tab named by the repo, the bar saying where it started.
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    const panel = await screen.findByTestId("terminal-panel");
    await waitFor(() => expect(within(panel).getAllByRole("tab")).toHaveLength(1));
    expect(daemon.shells).toEqual([{ terminal: daemon.actions[0].id, cwd: WORKTREE }]);
    expect(within(panel).getByRole("tab").textContent).toBe(">_Terminalpawdelta");
    expect(screen.getByTestId("terminal-where").textContent).toBe("zsh, started in a7aaa807's worktree~/Projects/pawdelta/.brindle/worktrees/docs/readme");
    expect(within(panel).getByTestId("terminal").dataset.target).toBe(daemon.actions[0].target);
    expect(screen.getByTestId("terminal-toggle").getAttribute("aria-pressed")).toBe("true");

    // + refused: it says so, and the shell shown stays.
    failing.push("POST /v1/terminals/shell");
    fireEvent.click(within(panel).getByRole("button", { name: "Another shell" }));
    expect((await within(panel).findByRole("alert")).textContent).toBe("Couldn't start a shell: tmux said no.");
    expect(within(panel).getAllByRole("tab")).toHaveLength(1);
    expect(within(panel).getByTestId("terminal").dataset.target).toBe(daemon.actions[0].target);

    // + again: another shell in the same place, shown.
    fireEvent.click(within(panel).getByRole("button", { name: "Another shell" }));
    await waitFor(() => expect(within(panel).getAllByRole("tab")).toHaveLength(2));
    expect(within(panel).queryByRole("alert")).toBeNull();
    expect(within(panel).getAllByRole("tab")[1].getAttribute("aria-selected")).toBe("true");
    expect(within(panel).getByTestId("terminal").dataset.target).toBe(daemon.actions[1].target);

    const tabs = within(panel).getAllByRole("tab");
    const closes = tabs.map((tab) => {
      const name = tab.textContent!.replace(">_Terminal", "");
      const control = within(tab.parentElement!).getByRole("button", { name: `Close ${name}` });
      expect(control.parentElement).toBe(tab.parentElement);
      control.focus();
      expect(document.activeElement).toBe(control);
      return control;
    });
    expect(within(panel).getAllByRole("button", { name: /^Close / })).toHaveLength(2);
    const strip = within(panel).getByRole("tablist", { name: "Shells" });
    expect(strip.classList.contains("overflow-x-auto")).toBe(true);
    expect(strip.classList.contains("min-w-0")).toBe(true);
    for (const name of ["Another shell", "Hide the Terminal"]) {
      const control = within(panel).getByRole("button", { name });
      expect(strip.contains(control)).toBe(false);
      expect(control.classList.contains("flex-none")).toBe(true);
    }

    // Closing an inactive tab must never select it, even while the close fails.
    failing.push(`DELETE /v1/terminals/${daemon.actions[0].id}`);
    fireEvent.click(closes[0]);
    expect(within(panel).getByTestId("terminal").dataset.target).toBe(daemon.actions[1].target);
    expect((await within(panel).findByRole("alert")).textContent).toBe("Couldn't close the shell: tmux said no.");
    expect(within(panel).getAllByRole("tab")).toHaveLength(2);
    expect(daemon.closedTerminals).toEqual([]);

    // × again: the inactive shell closes; the shown shell stays selected.
    fireEvent.click(closes[0]);
    await waitFor(() => expect(daemon.closedTerminals).toEqual([daemon.actions[0].id]));
    await waitFor(() => expect(within(panel).getAllByRole("tab")).toHaveLength(1));
    expect(within(panel).getByTestId("terminal").dataset.target).toBe(daemon.actions[1].target);
    expect(calls()).toEqual(["POST /terminals/shell", "POST /terminals/shell", `DELETE /terminals/${daemon.actions[0].id}`]);

    // Collapsed (⌃`), the shell keeps running; open again, it is shown again without a new one.
    fireEvent.keyDown(window, { key: "`", code: "Backquote", ctrlKey: true });
    await waitFor(() => expect(screen.queryByTestId("terminal-panel")).toBeNull());
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    expect(within(await screen.findByTestId("terminal-panel")).getByTestId("terminal").dataset.target).toBe(daemon.actions[1].target);
    expect(calls()).toHaveLength(3);
  });

  it("keeps a shell started on + while the shell before it closes, the two answers landing together", async () => {
    const { daemon, holding, release } = setup();
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    const panel = await screen.findByTestId("terminal-panel");
    await waitFor(() => expect(within(panel).getAllByRole("tab")).toHaveLength(1));
    const first = daemon.actions[0].id;

    // × on the first and + for a second, both answered only once both are asked; then together.
    holding.push(`DELETE /v1/terminals/${first}`, "POST /v1/terminals/shell");
    fireEvent.click(within(panel).getByRole("button", { name: "Close pawdelta" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Another shell" }));
    release();
    await waitFor(() => expect(daemon.closedTerminals).toEqual([first]));
    await waitFor(() => expect(daemon.actions).toHaveLength(2));
    const second = daemon.actions[1];
    // The second shell's tab alone, shown, the panel still open.
    await waitFor(() => expect(within(screen.getByTestId("terminal-panel")).getByTestId("terminal").dataset.target).toBe(second.target));
    expect(within(screen.getByTestId("terminal-panel")).getAllByRole("tab")).toHaveLength(1);
    expect(within(screen.getByTestId("terminal-panel")).getByRole("tab").getAttribute("aria-selected")).toBe("true");
    expect(screen.getByTestId("terminal-toggle").getAttribute("aria-pressed")).toBe("true");
  });

  it("resizes on a drag of the grip when the panel's own parent has no box", async () => {
    // As in App.tsx: the panel sits in a `display: contents` wrapper, whose rect is all zeros (jsdom's for every
    // element), inside the column that has the height.
    setup();
    const column = vi.spyOn(document.body, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 800, 1000));
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    const panel = await screen.findByTestId("terminal-panel");
    fireEvent.mouseDown(screen.getByTestId("terminal-grip"));
    fireEvent.mouseMove(window, { clientY: 400 });
    fireEvent.mouseUp(window);
    expect(panel.style.height).toBe("60%");
    column.mockRestore();
  });

  it("says why a shell can't be shown, keeps its tab, and tries again", async () => {
    const recheck = vi.fn();
    const unusable: PtyViews = { ...standInViews, status: { kind: "unusable", message: "tmux 3.2 or later is needed." }, recheck };
    const { daemon, rerender } = setup(unusable);
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    const panel = await screen.findByTestId("terminal-panel");

    // No pty view here: why, and Check again asks the shell again.
    expect((await within(panel).findByTestId("terminal-unusable")).textContent).toContain("The shell can't be shown here: tmux 3.2 or later is needed.");
    expect(within(panel).queryByTestId("terminal")).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Check again" }));
    expect(recheck).toHaveBeenCalledTimes(1);

    // Ready, but the view can't attach: why, the tab kept; Try again attaches afresh.
    const target = daemon.actions[0].target;
    unattached.add(target);
    rerender({ ...standInViews, recheck });
    expect((await within(panel).findByTestId("terminal-view-error")).textContent).toContain(`Couldn't show the shell: can't find pane: ${target}.`);
    expect(within(panel).getAllByRole("tab")).toHaveLength(1);
    unattached.clear();
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    expect((await within(panel).findByTestId("terminal")).dataset.target).toBe(target);
    expect(recheck).toHaveBeenCalledTimes(2);
    expect(daemon.closedTerminals).toEqual([]);
  });

});
