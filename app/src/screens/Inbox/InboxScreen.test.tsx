import { connectDaemon, inTestContext, inTestStore } from "../../test/harness";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { DaemonClient, type Plan, type VisualDTO } from "../../api/client";
import { scopesFor } from "../../api/permissions";
import { providerLabel } from "../../api/providers";
import type { AskDTO, AskDecisionDTO, AskGroupDTO, GoalDTO, InboxItemDTO, SessionDTO } from "../../api/schema";
import type { AppUpdateStatus, AppUpdates } from "../../api/tauri";
import { AppUpdateBanner, AppUpdateProvider } from "../../components/AppUpdateBanner";
import { BASE_URL, FakeDaemon, TOKEN } from "../../test/fakeDaemon";
import { REPO, paneEscalation, permission, permissionInTerminal, question, root, waiting, worker } from "../../test/fixtures";
import { Permissions } from "../Settings/Permissions";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";
import { useMarkVisualRead } from "../Session/Visuals/chrome";
import { forgetReclaimable } from "../../store/storage";
import { InboxScreen, type InboxScreenProps } from "./InboxScreen";
import { tauriSink, watchInbox } from "./notify";
import { usePermissionAsks } from "./PermissionAsks";
import { forgetAnswered, resetTriage } from "./queue";

afterEach(() => {
  cleanup();
  resetTriage();
});

const notice: InboxItemDTO = { kind: "org_notice", reason: "Reviewer profiles now default to reviewer-codex.", detail: "admin", notice_id: "n-18" };
const prOpened: InboxItemDTO = { kind: "pr_opened", reason: "PR opened", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", detail: "#408 Ship ls --json", url: "https://github.com/o/r/pull/408" };
const prReady: InboxItemDTO ={ kind: "pr_ready", reason: "PR ready for your approval", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", detail: "Ship ls --json" };
const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

function mount(daemon: FakeDaemon, client: DaemonClient = daemon.client(), props: Partial<InboxScreenProps> = {}) {
  const { store, sync } = connectDaemon(daemon, client);
  const onOpen = vi.fn();
  const onNavigate = vi.fn();
  const onOpenRule = vi.fn();
  const view = () => render(
    inTestContext(<><InboxScreen client={client} refresh={sync.refresh} onOpen={onOpen} onNavigate={onNavigate} onOpenRule={onOpenRule} {...props} /></>, { client, store }, { daemon: true, sessions: true }),
  );
  const { unmount } = view();
  return { store, sync, onOpen, onNavigate, onOpenRule, unmount, view };
}

/* Held requests as GET /permissions/asks groups them: two pushes into main (w1's is the `permission` fixture's
   hold) under the push rule's 30-minute limit, and a read the credential deny blocks. */
const now = Date.now() / 1000;
const limits = { max_scope: "destination", life: "time", minutes: 30 };
const ask = (agent_id: string, request_id: string, kind: string, exact: string, since: number, rule: string, blocked = false): AskDTO => ({
  agent_id, root_id: "sup1", request_id, digest: `d-${request_id}`, repo: REPO, kind, tool: kind === "read" ? "Read" : "Bash", exact,
  summary: exact, waiting_since: now - since, worker: agent_id === "w1" ? "developer" : "supervisor", rule, blocked, limits: blocked ? null : limits,
});
const pushes: AskGroupDTO = {
  key: `${REPO}|push|* → main @ origin`, repo: REPO, kind: "push", title: "Allow pushes into main?", general: scopesFor("push", "fix/login → main @ origin")[1],
  scopes: scopesFor("push", "fix/login → main @ origin"), blocked: false, rule: "d-push-default", limits, modes: ["once", "deny", "always-deny", "timed"],
  items: [ask("w1", "req-1", "push", "fix/login → main @ origin", 600, "d-push-default"), ask("sup1", "req-2", "push", "chore/ci → main @ origin", 120, "d-push-default")],
};

const posts = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "POST");
/* The one queue row an item gets, whatever its kind (InboxQueue.tsx). */
const card = (kind: string) => document.querySelector<HTMLElement>(`[data-testid="inbox-row"][data-kind="${kind}"]`)!;
/* The row open, where its answers are (one row is open at a time; the first waiting one opens by itself). */
const expandRow = (row: HTMLElement) => {
  const fold = row.closest("[data-testid=inbox-team]")?.querySelector('[aria-expanded="false"].iq-team-toggle');
  if (fold) fireEvent.click(fold);
  if (!row.dataset.open) fireEvent.click(within(row).getByTestId("row-summary"));
  return row;
};
const openRow = (kind: string) => expandRow(card(kind));
const opened = async (kind: string) => {
  await waitFor(() => expect(card(kind)).toBeTruthy());
  return openRow(kind);
};
const done = (kind: string) => fireEvent.click(within(openRow(kind)).getByTestId("row-done"));
/* Permission requests are rows of the queue too: the `at`th one, or the one asking `title`, opened. */
const permissionRows = () => [...document.querySelectorAll<HTMLElement>('[data-testid="inbox-row"][data-kind="permission"]')];
/* A held push's row is headed by its session, not by the engine's title. */
const PUSH_ROW = / wants to push/;
const asksFor = (row: HTMLElement, which: string | RegExp) => {
  const label = row.getAttribute("aria-label") ?? "";
  return typeof which === "string" ? label === which : which.test(label);
};
const permissionCard = async (which: number | string | RegExp = 0) => {
  const find = () => (typeof which === "number" ? permissionRows()[which] : permissionRows().find((r) => asksFor(r, which)));
  await waitFor(() => expect(find()).toBeTruthy());
  expandRow(find()!);
  return within(find()!).findByTestId("permission-card");
};

describe("inbox", () => {
  it("labels and links each session even before its snapshot loads", async () => {
    const docs = { root_id: "docs-root", agent_id: "docs-root", session_title: "Documentation refresh", session_repo: "/repos/docs" };
    const web = { root_id: "web-root", agent_id: "web-root", session_repo: "/repos/web" };
    const daemon = new FakeDaemon({ sessions: [], workspaces: [], inbox: [
      { ...permission, ...docs }, { ...permission, ...web },
      { ...prOpened, ...docs }, { kind: "idle_stopped", reason: "Archive has been idle", ...web },
    ] });
    const { sync, onOpen } = mount(daemon);
    try {
      await waitFor(() => expect(permissionRows()).toHaveLength(2));
      // The engine's plain reason isn't said a second time under the command.
      expect(within(await permissionCard(0)).queryByTestId("permission-why")).toBeNull();
      fireEvent.click(within(await permissionCard(0)).getByRole("button", { name: "Open the session" }));
      expect(onOpen).toHaveBeenLastCalledWith("docs-root", "/repos/docs", "docs-root");
      fireEvent.click(within(await permissionCard(1)).getByRole("button", { name: "Open the session" }));
      expect(onOpen).toHaveBeenLastCalledWith("web-root", "/repos/web", "web-root");
      for (const [kind, label, id, repo] of [
        ["pr_opened", "Documentation refresh", "docs-root", "/repos/docs"],
        ["idle_stopped", "Untitled session · web-root", "web-root", "/repos/web"],
      ]) {
        const item = await opened(kind);
        expect(within(item).getByTestId("row-summary").textContent).toContain(label);
        fireEvent.click(within(item).getByRole("button", { name: "Open the session" }));
        expect(onOpen).toHaveBeenLastCalledWith(id, repo, id);
      }
    } finally {
      sync.stop();
    }
  });

  it("links every session represented in a grouped permission card", async () => {
    const group = { ...pushes, items: [
      { ...pushes.items[0], root_id: "docs-root", repo: "/repos/docs" },
      { ...pushes.items[1], root_id: "web-root", repo: "/repos/web" },
    ] };
    const inbox = group.items.map((ask) => ({ ...permission, agent_id: ask.agent_id, root_id: ask.root_id,
      permission: { ...permission.permission!, request_id: ask.request_id }, worker_task: `Publish ${ask.kind} for ${ask.agent_id}` }));
    const daemon = new FakeDaemon({ sessions: [], workspaces: [], asks: [group], inbox });
    const { sync, onOpen } = mount(daemon);
    try {
      const held = await permissionCard(group.title);
      expect(permissionRows()).toHaveLength(1);
      for (const ask of group.items) {
        expect(held.textContent).toContain(ask.repo.split("/").pop());
        expect(held.textContent).toContain(`Publish ${ask.kind} for ${ask.agent_id}`);
        fireEvent.click(within(held).getByRole("button", { name: `Untitled session · ${ask.root_id.slice(-8)}` }));
        expect(onOpen).toHaveBeenLastCalledWith(ask.root_id, ask.repo, ask.root_id);
      }
      expect(posts(daemon)).toEqual([]);
    } finally {
      sync.stop();
    }
  });

  it.each([
    "doc", "review_requested", "changes_requested", "signed_off", "waiting", "question",
    "review", "merge_failed", "pr_ready", "pr_failed", "pr_opened", "proposed_checks", "credentials",
    "login", "org_notice", "org_blocked", "setup", "idle_stopped", "plan_offer", "visual", "failed",
    "sync_conflict", "permission", "permission-window", "permission-group", "update-pending", "update-updated", "storage",
  ])("offers a way to clear %s", async (kind) => {
    forgetReclaimable();
    const item: InboxItemDTO = kind.startsWith("permission") ? (kind === "permission-window" ? permissionInTerminal : permission)
      : { kind, reason: "Needs attention", agent_id: "w1", workspace_id: worker.id, root_id: "sup1", request_id: "dr1", notice_id: "n1", doc: "d1" };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: kind.startsWith("update-") || kind === "storage" ? [] : [item], asks: kind === "permission-group" ? [pushes] : [] });
    const client = daemon.client();
    if (kind === "storage") vi.spyOn(client, "storage").mockResolvedValue({ worktrees: [], categories: [], reclaimable: 10 * 1024 ** 3, free_bytes: null, low_disk: null, dead_branches: [] });
    const { store, sync } = mount(daemon, client, { appUpdates: {} as AppUpdates });
    if (kind.startsWith("update-")) act(() => store.dispatch({ type: "app_update", status: { version: "0.6.2", automatic: true, available: null, pending: kind === "update-pending" ? "0.6.3" : null, updated: kind === "update-updated" ? "0.6.2" : null, later: false, checking: false, last_checked: null } }));
    if (kind.startsWith("permission")) await permissionCard(kind === "permission-group" ? PUSH_ROW : 0);
    const target = kind === "storage" ? await screen.findByTestId("storage-nudge")
      : kind.startsWith("update-") ? await screen.findByTestId("app-update-card")
      : await opened(kind.startsWith("permission") ? "permission" : kind);
    // A queue row: Done (an org notice: Mark read, its one action); a card of its own: Dismiss.
    if (target.dataset.testid === "inbox-row") expect(within(target).getByTestId(kind === "org_notice" ? "row-go" : "row-done")).toBeTruthy();
    else expect(within(target).getByRole("button", { name: "Dismiss" })).toBeTruthy();
    sync.stop();
  });

  it.each(["permission-group", "permission"])("UC-24 Later sets a %s aside, still listed and answerable after coming back (F-inbox-supervisors-14)", async (kind) => {
    const group = kind === "permission-group";
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [permission], asks: group ? [pushes] : [] });
    const { sync, unmount, view } = mount(daemon);
    // The group's row by name: until the groups load, its hold stands as a row of its own.
    const held = () => permissionCard(group ? PUSH_ROW : 0);
    await held();
    fireEvent.click(within(permissionRows()[0]).getByTestId("row-later"));
    fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
    // Away and back: still set aside, still listed under Later, nothing sent to the daemon.
    unmount();
    view();
    const later = await screen.findByTestId("inbox-later");
    expect(permissionRows()).toEqual([]);
    fireEvent.click(within(later).getByRole("button", { name: "Bring back" }));
    expect(within(await held()).getByRole("button", { name: "Allow" })).toBeTruthy();
    expect(posts(daemon)).toEqual([]);
    sync.stop();
  });

  it("keeps a whole group in Later through a feed update, and brings it back whole when a request joins it", async () => {
    const held = (request: number) => ({ ...permission, agent_id: pushes.items[request].agent_id,
      permission: { ...permission.permission!, request_id: pushes.items[request].request_id } });
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [held(0), held(1)], asks: [pushes] });
    const { sync } = mount(daemon);
    await permissionCard(PUSH_ROW);
    fireEvent.click(within(permissionRows()[0]).getByTestId("row-later"));
    fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
    // The sidebar's reconciliation, on what the feed lists.
    act(() => forgetAnswered(daemon.data.inbox));
    expect(permissionRows()).toEqual([]);
    daemon.data.asks = [{ ...pushes, items: [...pushes.items, ask("w1", "req-3", "push", "release → main @ origin", 1, "d-push-default")] }];
    daemon.data.inbox = [...daemon.data.inbox, { ...held(0), permission: { ...permission.permission!, request_id: "req-3" } }];
    await act(async () => sync.refresh());
    const shown = await permissionCard(PUSH_ROW);
    for (const exact of ["fix/login", "chore/ci", "release"]) expect(shown.textContent).toContain(exact);
    expect(screen.queryByTestId("inbox-later")).toBeNull();
    sync.stop();
  });

  it("renders a provider-switch notice with Switch back now and Dismiss, and the offer without them", async () => {
    const route = { method: "POST", path: "/v1/sessions/sup1/provider-switch" };
    /* Two sessions on one limit, switched to different providers: one notice names both. */
    const switchNotice: InboxItemDTO = { kind: "provider_switch_back", reason: "Switched 2 sessions to codex and antigravity · claude's limit resets at 09:30", detail: "notice: claude → codex+antigravity · 09:30 · 2 sessions: sup1 → codex, sup2 → antigravity", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", request_id: "sw1", action: route };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [switchNotice] });
    const answers: unknown[] = [];
    const realFetch = globalThis.fetch;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (String(input).endsWith("/provider-switch")) { answers.push(JSON.parse(String(init?.body))); return new Response("{}", { status: 200 }); }
      return realFetch(input, init);
    });
    const { sync } = mount(daemon);
    const row = await opened("provider_switch_back");
    expect(within(row).getByTestId("provider-switch").dataset.variant).toBe("notice");
    const reset = new Date("2000-01-01T09:30:00Z").toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit", timeZone: "UTC" }).replace(/\s/g, "").toLowerCase();
    expect(row.textContent).toContain(`Switched 2 sessions to ${providerLabel("codex")} and ${providerLabel("antigravity")}, each to its own · Claude’s limit resets at ${reset}`);
    const switched = within(row).getByTestId("provider-switch-sessions").textContent;
    expect(switched).toContain(`sup1 → ${providerLabel("codex")}`);
    expect(switched).toContain(`sup2 → ${providerLabel("antigravity")}`);
    expect(row.textContent).not.toContain("has quota again");
    expect(within(row).queryByRole("button", { name: "Switch" })).toBeNull();
    fireEvent.click(within(row).getByRole("button", { name: "Switch back now" }));
    await waitFor(() => expect(answers).toEqual([{ offer: "sw1", accept: true }]));
    expect(within(within(row).getByTestId("provider-switch")).getByRole("button", { name: "Dismiss" })).toBeTruthy();
    sync.stop();
    vi.restoreAllMocks();
  });

  it.each([
    ["provider_switch", "claude → opencode · billed per token: opencode", "has no known reset"],
    ["provider_switch", "claude → codex", "resets at", new Date(2026, 10, 16, 9).getTime() / 1000],
    ["provider_switch_back", "opencode → claude", "has quota again"],
  ])("a %s offer's row (%s) says what it costs and why it is offered", async (kind, detail, why, limited_until?: number) => {
    const offer: InboxItemDTO = { kind, reason: "Switch provider or choose Not now", detail, limited_until,
agent_id: "sup1", workspace_id: "proj", root_id: "sup1", request_id: "sw1" };
    const { sync } = mount(new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [offer] }));
    await waitFor(() => expect(card(kind)).toBeTruthy());
    const summary = within(card(kind)).getByTestId("row-summary").textContent;
    const reset = limited_until === undefined ? "" : new Date(limited_until * 1000)
      .toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }).replace(/\s/g, "").toLowerCase();
    expect(summary).toContain(reset ? `${why} ${reset}` : why);
    expect(summary?.includes("billed per token")).toBe(detail.includes("billed per token"));
    expect(screen.getByTestId("inbox-waiting").contains(card(kind))).toBe(true);   // a live offer isn't filed as done
    sync.stop();
  });

  it("shows one limit's card with every session and waiting worker it answers, and sends the workers' answer to all", async () => {
    const route = { method: "POST", path: "/v1/sessions/sup1/provider-switch" };
    const alert: InboxItemDTO = { kind: "provider_switch", reason: "Switch provider or choose Not now for 3 sessions",
      detail: "claude → codex+antigravity · 3 sessions: sup1 → codex, sup2 → codex, sup3 → antigravity · 2 workers: w1 → developer-codex (billed per token), w2 → developer-codex (billed per token)",
      agent_id: "sup1", workspace_id: "proj", root_id: "sup1", request_id: "sw1", action: route,
      choices: [{ id: "continue", label: "Continue on developer-codex (billed per token)" }, { id: "wait", label: "Wait for its provider" }, { id: "stop", label: "Stop" }] };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [alert] });
    const answers: unknown[] = [];
    const realFetch = globalThis.fetch;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      if (String(input).endsWith("/provider-switch")) { answers.push(JSON.parse(String(init?.body))); return new Response("{}", { status: 200 }); }
      return realFetch(input, init);
    });
    const { sync } = mount(daemon);
    const row = await opened("provider_switch");
    const members = within(row).getByTestId("provider-switch-members");
    for (const id of ["sup1", "sup2", "sup3", "w1", "w2"]) expect(members.textContent).toContain(id);
    /* Each session with its own destination; each worker with what continuing costs, before Continue. */
    const sessions = within(row).getByTestId("provider-switch-sessions").textContent;
    expect(sessions).toContain(`sup2 → ${providerLabel("codex")}`);
    expect(sessions).toContain(`sup3 → ${providerLabel("antigravity")}`);
    expect(within(row).getByTestId("provider-switch-workers").textContent).toContain("w2 → developer-codex (billed per token)");
    fireEvent.click(within(row).getByRole("button", { name: "Workers: Wait for its provider" }));
    await waitFor(() => expect(answers).toEqual([{ offer: "sw1", workers: "wait" }]));
    sync.stop();
    vi.restoreAllMocks();
  });

  it("says a session is waiting for quota, with or without a known reset, but not while it works", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root, worker],
      sessions: [{ ...session, quota_wait: { reset: 0, stays: false } }, { ...session, id: "sup2", quota_wait: { reset: Date.now() / 1000 + 3600, stays: false } }] });
    const waitOf = (id: string) => document.querySelector<HTMLElement>(`[data-testid="quota-wait"][data-session="${id}"]`);
    const { sync } = mount(daemon);
    /* Known from the session list alone: no event says so to an app opened after the wait began. */
    await waitFor(() => expect([waitOf("sup1"), waitOf("sup2")].map((w) => w?.dataset.state)).toEqual(["waiting", "waiting"]));
    act(() => {
      daemon.data.sessions = [{ ...daemon.data.sessions[0], status: "processing" }, session];
      daemon.publish("agent.status", { root_id: "sup1", agent_id: "sup1", payload: { status: "processing" } });
    });
    await waitFor(() => expect(waitOf("sup1")).toBeNull());
    sync.stop();
  });

  it("dismisses a notification through the daemon and keeps it gone after another snapshot", async () => {
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [question] });
    const { sync } = mount(daemon);
    await waitFor(() => expect(card("question")).toBeTruthy());
    done("question");
    await waitFor(() => expect(card("question")).toBeNull());
    expect(daemon.data.inbox).toEqual([]);
    await act(async () => sync.refresh());
    expect(card("question")).toBeNull();
    sync.stop();
  });

  it("keeps a deferred update actionable, then replaces the offer with the installed card", async () => {
    const updates = { updateNow: async () => null } as unknown as AppUpdates;
    const { store } = mount(new FakeDaemon(), undefined, { appUpdates: updates });
    render(inTestStore(<><AppUpdateProvider updates={updates}><AppUpdateBanner openUrl={async () => {}} /></AppUpdateProvider></>, store));
    const status: AppUpdateStatus = { version: "0.6.2", automatic: true, available: { version: "0.6.3", notes: null }, pending: null, updated: null, later: false, checking: false, last_checked: null };
    act(() => store.dispatch({ type: "app_update", status }));
    expect(screen.getByTestId("app-update-now")).toBeTruthy();
    act(() => store.dispatch({ type: "app_update", status: { ...status, later: true } }));
    fireEvent.click(screen.getByTestId("app-update-now"));
    expect(screen.getByTestId("app-update-banner").dataset.phase).toBe("downloading");
    act(() => store.dispatch({ type: "app_update", status: { ...status, pending: "0.6.3" } }));
    expect(screen.getByTestId("app-update-card").dataset.kind).toBe("pending");
    expect(screen.queryByTestId("app-update-banner")).toBeNull();
    await act(async () => {});
  });

  it("inbox dismiss clears the PR card while a read from before Dismiss finishes", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [prReady, { ...prReady, kind: "pr_failed" }] });
    const client = daemon.client(), reads: ((items: InboxItemDTO[]) => void)[] = [];
    const { store, sync, unmount, view } = mount(daemon, client);
    const counts: number[] = [];
    onTestFinished(watchInbox(store, { notify: () => {}, count: (n) => counts.push(n) }));
    await waitFor(() => expect(card("pr_ready")).toBeTruthy()); await act(async () => sync.idle()); vi.spyOn(client, "inbox").mockImplementation(() => new Promise((resolve) => reads.push(resolve))); act(() => { void sync.refresh(); });
    expect(within(openRow("pr_failed")).getByTestId("row-done")).toBeTruthy();
    done("pr_ready");
    await waitFor(() => expect(posts(daemon)).toEqual([{ method: "POST", path: "/inbox/sup1/pr-not-now", query: {}, body: {} }]));
    await waitFor(() => expect(card("pr_ready")).toBeNull());
    expect(counts).toEqual([2, 1]);
    unmount();
    expect(counts).toEqual([2, 1]);
    await act(async () => reads[0]([prReady, { ...prReady, kind: "pr_failed" }]));
    expect(counts).toEqual([2, 1]);
    view();
    expect(card("pr_ready")).toBeNull();
    await act(async () => { reads[1](daemon.data.inbox); await sync.idle(); });
    expect(card("pr_failed")).toBeTruthy();
    expect(counts).toEqual([2, 1]);
  });

  it("dismisses a failed PR and opens an existing PR on GitHub", async () => {
    const failed: InboxItemDTO = { ...prOpened, kind: "pr_failed" };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root], inbox: [failed] });
    const openUrl = vi.fn(async () => {});
    const { sync, onOpen } = mount(daemon, undefined, { openUrl });
    const buttons = within(await opened("pr_failed"));
    expect(buttons.getByTestId("row-done")).toBeTruthy();
    fireEvent.click(buttons.getByRole("button", { name: "Open on GitHub" }));
    expect(openUrl).toHaveBeenCalledWith(failed.url);
    expect(onOpen).not.toHaveBeenCalled();
    // Opening it on GitHub dismisses the card.
    await waitFor(() => expect(card("pr_failed")).toBeNull());
    sync.stop();
    cleanup();
    daemon.data.inbox = [{ ...failed, url: null }];
    const { sync: noReviewSync } = mount(daemon, undefined, { onOpen: undefined });
    // A linkless failed PR can still be dismissed without visiting its session.
    await opened("pr_failed");
    done("pr_failed");
    await waitFor(() => expect(card("pr_failed")).toBeNull());
    noReviewSync.stop();
  });

  it("dismisses an opened PR without a URL", async () => {
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root], inbox: [{ ...prOpened, url: null }] });
    mount(daemon);
    await opened("pr_opened");
    expect(within(card("pr_opened")).queryByRole("button", { name: "Open on GitHub" })).toBeNull();
    done("pr_opened");
    await waitFor(() => expect(card("pr_opened")).toBeNull());
  });

  it.each([["rewound", "card"], ["dismissed", "card"], ["rewound", "permission group"], ["dismissed", "permission group"]])("omits stale Inbox %s worker %s", async (reason, surface) => {
    const past = { ...worker.agents![0], status: reason === "rewound" ? "rewound" : "exited", dismissed_at: reason === "dismissed" ? 1 : null };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, { ...worker, agents: [past] }], inbox: [question, waiting], asks: surface === "permission group" ? [{ ...pushes, items: [pushes.items[0]] }] : [] });
    const { store } = mount(daemon);
    await waitFor(() => expect(store.getState().synced).toBe(true));
    await act(async () => {});
    expect(screen.queryByTestId("permission-card")).toBeNull();
    expect(card("waiting")).toBeNull();
    expect(card("question")).toBeTruthy();
  });

  it.each(["reload", "inbox", "client"])("discards older permission groups after a newer %s response", async (trigger) => {
    const client = new FakeDaemon().client();
    const other = new FakeDaemon().client();
    const answers: ((groups: AskGroupDTO[]) => void)[] = [];
    const request = () => new Promise<AskGroupDTO[]>((resolve) => answers.push(resolve));
    vi.spyOn(client, "permissionAsks").mockImplementation(request);
    vi.spyOn(other, "permissionAsks").mockImplementation(request);
    const { result, rerender } = renderHook(({ client, inbox }) => usePermissionAsks(client, inbox), {
      initialProps: { client, inbox: [permission] },
    });
    await act(async () => answers[0]([pushes]));
    expect(result.current.groups).toEqual([pushes]);
    let older!: Promise<void>;
    act(() => { older = result.current.reload(); });
    let newer: Promise<void> | undefined;
    if (trigger === "reload") act(() => { newer = result.current.reload(); });
    else {
      const previousReload = result.current.reload;
      rerender({ client: trigger === "client" ? other : client, inbox: [] });
      // A decision started on the old daemon can finish after switching.
      if (trigger === "client") act(() => { void previousReload(); });
    }
    await act(async () => { answers[2]([]); await newer; });
    expect(result.current.groups).toEqual([]);
    await act(async () => { answers[1]([pushes]); await older; });
    expect(result.current.groups).toEqual([]);
  });

  it.each([42, "d1"])("opens requested document %s at its section, replies in the session and dismisses the request", async (reference) => {
    const doc: InboxItemDTO = { kind: "doc", reason: "Check the storage design.", agent_id: "w1", workspace_id: "proj/feat-ls", root_id: "sup1", request_id: "dr1", doc: reference, section: "Storage" };
    // A paused session remains in the sessions feed after all its agents leave the snapshot.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [{ ...session, status: typeof reference === "string" ? "paused" : "idle" }], workspaces: typeof reference === "string" ? [] : [root, worker], inbox: [doc] });
    const { onOpen, onNavigate } = mount(daemon);
    await opened("doc");
    fireEvent.click(within(card("doc")).getByTestId("row-go"));
    expect(onNavigate).toHaveBeenLastCalledWith({ screen: "knowledge", view: "docs", doc: reference, section: "Storage" });
    // The reply goes to the agent in its session, which the sessions feed may load after the inbox.
    fireEvent.click(await within(card("doc")).findByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "w1");
    done("doc");
    await waitFor(() => expect(posts(daemon)).toEqual([{ method: "POST", path: "/inbox/dr1/dismiss", query: {}, body: {} }]));
    await waitFor(() => expect(card("doc")).toBeNull());
  });

  it("review requested card opens the shared doc, and the author's cards open it too", async () => {
    const asked: InboxItemDTO = { kind: "review_requested", reason: "Review requested", detail: "Org presets", doc: "lib-1", request_id: "p1" };
    const changes: InboxItemDTO = { kind: "changes_requested", reason: "Changes requested", detail: "Other plan", doc: "lib-2",
      item_key: "changes:lib-2:8", from_person: { sub: "u_david", name: "David" }, excerpt: "Cover rollback." };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [asked, changes] });
    const { sync, onNavigate } = mount(daemon);
    await opened("review_requested");
    expect(card("changes_requested").textContent).toContain(changes.excerpt);
    fireEvent.click(within(card("review_requested")).getByRole("button", { name: /^Open plan/ }));
    expect(onNavigate).toHaveBeenLastCalledWith({ screen: "shared-design", doc: "lib-1", title: "Org presets" });
    fireEvent.click(within(openRow("changes_requested")).getByTestId("row-go"));
    expect(onNavigate).toHaveBeenLastCalledWith({ screen: "knowledge", view: "docs", doc: "lib-2" });
    sync.stop();
  });

  it("each row goes to its session and agent, a prepared PR opens in one press, and an org notice is read with Mark read", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session],
      workspaces: [root, worker],
      inbox: [question, waiting, notice, prReady],
    });
    const openUrl = vi.fn(async () => {});
    const { onOpen } = mount(daemon, daemon.client(), { openUrl });
    await waitFor(() => expect(card("pr_ready")).toBeTruthy());
    // Waits first (what's stopped leads), the notice under From the team.
    expect(within(screen.getByTestId("inbox-waiting")).getAllByTestId("inbox-row").map((r) => r.dataset.kind)).toEqual(["question", "waiting", "pr_ready"]);
    expect(screen.getByTestId("inbox-team").contains(card("org_notice"))).toBe(true);
    // The PR brindle prepared (its checks passed, nothing pushed): one press of Open PR opens it, no review sheet.
    expect(card("pr_ready").textContent).toContain("PR ready");
    expect(card("pr_ready").textContent).toContain("Ship ls --json");
    expect(within(openRow("pr_ready")).getByTestId("row-done")).toBeTruthy();
    daemon.readyForPr("sup1");
    fireEvent.click(within(card("pr_ready")).getByRole("button", { name: "Open PR" }));
    expect(within(card("pr_ready")).getByRole("button", { name: "Opening…" })).toHaveProperty("disabled", true);
    await waitFor(() => expect(daemon.prs).toHaveLength(1));
    expect(daemon.prs[0].title).toBe("Ship ls --json");
    // The job ended with a real PR: the row becomes "PR opened" (the PR, Open on GitHub, Done), no review sheet.
    await waitFor(() => expect(card("pr_opened")).toBeTruthy());
    expect(card("pr_ready")).toBeNull();
    expect(card("pr_opened").textContent).toContain("PR opened");
    expect(card("pr_opened").textContent).toContain("#1 Ship ls --json");
    expect(within(card("pr_opened")).queryByRole("button", { name: "Review & open PR" })).toBeNull();
    expect(within(openRow("pr_opened")).getByTestId("row-done")).toBeTruthy();
    fireEvent.click(within(card("pr_opened")).getByRole("button", { name: "Open on GitHub" }));
    expect(openUrl).toHaveBeenCalledWith("https://github.com/example/proj/pull/1");
    expect(onOpen).not.toHaveBeenCalled();

    // A row: what is asked, the session, and the way to the agent in its session, by its link or Enter; nothing
    // is answered on a row that only links (no answer box).
    const w = openRow("waiting");
    expect(w.getAttribute("aria-label")).toMatch(/^Answer the /);
    expect(w.textContent).toContain("Ship ls --json");
    expect(within(w).queryByTestId("answer-box")).toBeNull();
    fireEvent.click(within(w).getByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "w1");
    onOpen.mockClear();
    fireEvent.keyDown(window, { key: "Enter" });
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "w1");
    const q = openRow("question");
    expect(within(q).getByTestId("row-summary").querySelector('[data-avatar="brindle"]')).toBeTruthy();
    fireEvent.click(within(q).getByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1");
    expect(screen.queryByRole("dialog")).toBeNull();

    // An org notice has no session: a row to read, with Mark read as its one action.
    expect(within(card("org_notice")).queryByTestId("open-session")).toBeNull();
    fireEvent.click(within(openRow("org_notice")).getByTestId("row-go"));
    await waitFor(() => expect(posts(daemon).filter((p) => p.path.startsWith("/inbox/"))).toEqual([
      { method: "POST", path: "/inbox/sup1/pr-not-now", query: {}, body: {} },   // opening the PR on GitHub dismissed its row
      { method: "POST", path: "/inbox/n-18/read", query: {}, body: {} }]));
    await waitFor(() => expect(card("org_notice")).toBeNull());
  });

  it("keeps the compare page available when gh fails and links GitHub review notifications to the PR", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [prReady] });
    daemon.readyForPr("sup1");
    const client = daemon.client(), openUrl = vi.fn(async () => {});
    vi.spyOn(client, "openSessionPr").mockResolvedValue({ job: "j9", kind: "session.pr" } as never);
    const { store } = mount(daemon, client, { openUrl });
    await waitFor(() => expect(card("pr_ready")).toBeTruthy());
    openRow("pr_ready");
    fireEvent.click(within(card("pr_ready")).getByRole("button", { name: "Open PR" }));
    await waitFor(() => expect(client.openSessionPr).toHaveBeenCalled());
    const compare = "https://github.com/o/r/compare/main...sess?expand=1";
    act(() => daemon.publish("job.done", { root_id: "sup1", agent_id: "sup1", payload: { job: "j9", job_kind: "session.pr", result: { url: compare } } }));
    await waitFor(() => expect(within(card("pr_ready")).getByRole("alert").textContent).toContain("compare page"));
    fireEvent.click(within(card("pr_ready")).getByRole("button", { name: "Open on GitHub" }));
    expect(openUrl).toHaveBeenCalledWith(compare);

    const notes: unknown[] = [];
    const stop = watchInbox(store, { notify: (_, _body, link, session) => notes.push({ link, session }), count: () => undefined });
    act(() => store.dispatch({ type: "snapshot", workspaces: [], inbox: [prReady] }));
    act(() => store.dispatch({ type: "snapshot", workspaces: [], inbox: [prReady, prOpened] }));
    expect(notes).toHaveLength(0);
    act(() => store.dispatch({ type: "snapshot", workspaces: [], inbox: [{ ...prOpened, kind: "github_review" }] }));
    expect(notes).toEqual([{ link: prOpened.url, session: prOpened.root_id }]);
    stop();

    // The real sink: the link rides in the notification, and the Open on GitHub action opens it in the browser.
    let performed: ((e: { actionId: string; notification: { extra?: Record<string, unknown> } | null }) => void) | undefined;
    const shown: unknown[] = [];
    const opened = vi.fn(async () => {});
    const api = {
      isPermissionGranted: async () => true,
      requestPermission: async () => "granted",
      sendNotification: (o: unknown) => shown.push(o),
      registerActionTypes: async () => {},
      onAction: async (cb: NonNullable<typeof performed>) => { performed = cb; },
    };
    const sink = tauriSink(api, opened, null);
    sink.notify("Pull request", "PR opened", "https://github.com/o/r/pull/408", "sup1");
    await waitFor(() => expect(shown).toEqual([{ title: "Pull request", body: "PR opened", actionTypeId: "pr-opened", extra: { url: "https://github.com/o/r/pull/408" } }]));
    performed!({ actionId: "open-github", notification: { extra: { url: "https://github.com/o/r/pull/408" } } });
    expect(opened).toHaveBeenCalledWith("https://github.com/o/r/pull/408");

    // Windows: the shell shows it, with what a click brings the window forward to; the plugin's only if the shell can't.
    shown.length = 0;
    const toasts: unknown[] = [];
    let shellFails = false;
    const windows = tauriSink(api, opened, async (n) => {
      toasts.push(n);
      if (shellFails) throw new Error("no toast");
    });
    windows.notify("Pull request", "PR opened", "https://github.com/o/r/pull/408", "sup1");
    await waitFor(() => expect(toasts).toEqual([{ title: "Pull request", body: "PR opened", link: "https://github.com/o/r/pull/408", session: "sup1" }]));
    shellFails = true;
    windows.notify("Needs you", "sup1: asks");
    await waitFor(() => expect(shown).toEqual([{ title: "Needs you", body: "sup1: asks" }]));
    expect(toasts).toHaveLength(2);
  });

  it("expands the document grid in newest-first order", async () => {
    const visuals: InboxItemDTO[] = Array.from({ length: 10 }, (_, i) => ({
      kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: `v_${i}`,
      reason: "visual is ready", detail: `Design ${i}`, created_at: i + 1,
    }));
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: visuals });
    mount(daemon);
    const docs = await screen.findByRole("region", { name: "Docs to review" });
    expect(within(docs).getAllByTestId("inbox-row").map((node) => node.textContent?.match(/Design \d+/)?.[0]))
      .toEqual(["Design 9", "Design 8", "Design 7", "Design 6", "Design 5", "Design 4", "Design 3", "Design 2"]);
    fireEvent.click(within(docs).getByRole("button", { name: "Show all 10" }));
    expect(within(docs).getAllByTestId("inbox-row")).toHaveLength(10);
  });

  it("keeps completed work folded under Done today", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [prOpened] });
    mount(daemon);
    const done = await screen.findByTestId<HTMLDetailsElement>("done-today");
    expect(done.open).toBe(false);
    expect(within(done).getByTestId("inbox-row").dataset.kind).toBe("pr_opened");
    fireEvent.click(within(done).getByText("Done today"));
    expect(done.open).toBe(true);
  });

  it("places a paused session ahead of a grouped permission", async () => {
    const paused = { ...question, kind: "paused", reason: "paused", detail: "Session paused" };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [paused, permission], asks: [pushes] });
    mount(daemon);
    await waitFor(() => expect(permissionRows()).toHaveLength(1));
    expect(card("paused").compareDocumentPosition(permissionRows()[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("visual ready card opens the reader and dismisses independently on a read refresh", async () => {
    const visualItem: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "v_8f2c", reason: "visual is ready", detail: "Flow A" };
    const visualB = { ...visualItem, visual_id: "v_b", detail: "Flow B" };
    const decision = { ...visualItem, visual_id: "v_question", reason: "asks you to choose", detail: "Pick a flow" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [decision, visualItem, visualB, question] });
    const { sync, onOpen } = mount(daemon);
    await waitFor(() => expect(card("visual")).toBeTruthy());
    const docs = screen.getByRole("region", { name: "Docs to review" });
    expect(within(docs).queryByText("Pick a flow")).toBeNull();
    const flowA = within(docs).getByRole<HTMLButtonElement>("button", { name: /Flow A/ });
    await waitFor(() => expect(flowA.disabled).toBe(false));
    fireEvent.click(flowA);
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1", { kind: "visual", id: "v_8f2c" });
    await act(async () => {
      // While the reader was open, its notice was read and the decision was answered.
      daemon.data.inbox = [visualB, question];
      daemon.publish("visual.read", { root_id: "sup1", payload: { visual: visualItem.visual_id } });
      await sync.idle();
    });
    expect(screen.queryByText("Flow A")).toBeNull();
    expect(screen.getByText("Flow B")).toBeTruthy();
    expect(screen.queryByText("Pick a flow")).toBeNull();
  });

  it.each([
    ["a read doc leaves the Inbox before any event says so", {}, false],
    ["a question stays once read, until it is answered", { options: [{ id: "a", label: "A" }] }, true],
    ["a doc published again since stays", { unread: true }, true],
    ["a doc whose newer card came before the older read's reply stays", {}, true, 2],
  ])("%s", async (_, reply, stays, newest = 1) => {
    const visual: VisualDTO = { id: "v_8f2c", session: "sup1", kind: "visual", title: "Flow A", rev: 1, unread: true, by: "sup1", created_at: now, kept: false };
    const item: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: visual.id, visual_rev: 1, reason: "visual is ready", detail: "Flow A" };
    const compare: InboxItemDTO = { kind: "plan_compare", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: visual.id, request_id: "1", reason: "compare", detail: "Flow A" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [item, compare] });
    const client = daemon.client();
    const { store, sync } = mount(daemon, client);
    const read = vi.spyOn(client, "markVisualRead").mockImplementation(async () => {
      // The Inbox is read again before the reply lands, and no publication event has come.
      daemon.data.inbox = [{ ...item, visual_rev: newest }, compare];
      await sync.refresh();
      return { ...visual, unread: false, ...reply };
    });
    await waitFor(() => expect(card("visual")).toBeTruthy());
    const Reader = () => { useMarkVisualRead(client, visual); return null; };
    await act(async () => { render(inTestContext(<Reader />, { client, store })); });
    await act(async () => { await read.mock.results[0]!.value; });
    // Another task about the same visual is its own card, not this read's to clear.
    expect(store.getState().inbox.some((i) => i.kind === "plan_compare")).toBe(true);
    const waits = () => store.getState().inbox.some((i) => i.kind === "visual");
    expect(waits()).toBe(stays);
    if (newest === 1) return;
    // The older read's own event, later still and with an Inbox read out, takes neither the card nor its row in that read.
    const reads: ((items: InboxItemDTO[]) => void)[] = [];
    const held = vi.spyOn(client, "inbox").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    const readEvent = (rev?: number) => daemon.publish("visual.read", { repo_root: REPO, root_id: "sup1", payload: { visual: visual.id, visual_rev: rev, pending: false } });
    // Nor does an older plan verdict whose plan had edits of its own, or either one recorded before events named the card's revision.
    const verdict = (visual_rev?: number) => daemon.publish("visual.answered", { repo_root: REPO, root_id: "sup1", payload: { visual: visual.id, rev: 3, visual_rev, option: "redirected" } });
    await act(async () => { void sync.refresh(); readEvent(1); readEvent(); verdict(1); verdict(); });
    expect(waits()).toBe(true);
    await act(async () => reads[0]!(daemon.data.inbox));
    expect(waits()).toBe(true);
    // The newer revision's read stands, though an older one's event comes after it: the read still out can't put it back.
    await act(async () => { readEvent(2); readEvent(1); });
    await act(async () => reads[1]!(daemon.data.inbox));
    expect(waits()).toBe(false);
    held.mockRestore();
    daemon.data.inbox = [];
    await act(async () => { reads.slice(2).forEach((resolve) => resolve([])); await sync.idle(); });
  });

  it("a waiting plan opens in the planning view and offers no approve/deny here", async () => {
    const plan: InboxItemDTO = { kind: "plan", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "plan_1", reason: "plan awaiting approval", detail: "Ship it" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [plan] });
    const { onOpen } = mount(daemon);
    await screen.findByText("Ship it");
    const article = openRow("plan");
    expect(within(article).queryByRole("button", { name: /approve|deny|yes|no\b/i })).toBeNull();
    // The button stays disabled until the plan's session has loaded (by design: see the next test).
    await waitFor(() => expect((within(article).getByRole("button", { name: "Open plan" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(within(article).getByRole("button", { name: "Open plan" }));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1", { kind: "visual", id: "plan_1" });
  });

  it("clears the Inbox notice when its owner reads the plan in the Library", async () => {
    const visual: VisualDTO = {
      id: "v_local", session: "sup1", kind: "plan", title: "Rollout", rev: 2, unread: true,
      by: "sup1", created_at: now, kept: false,
    };
    const plan: Plan = {
      ...visual, rev: 1, state: "open", markdown: "", lede: "", queued: 0, decisions: [], split: [], sections: [],
    };
    const item: InboxItemDTO = {
      kind: "visual", visual_kind: "plan", visual_id: visual.id, request_id: "2", reason: "plan is ready",
      agent_id: "sup1", workspace_id: "proj",
    };
    const daemon = new FakeDaemon({ inbox: [item] });
    daemon.visualRows.push(visual);
    daemon.libraryPlans.set("doc_local", visual.id);
    const client = daemon.client();
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "markVisualRead").mockImplementation(async (id, rev) => {
      if (id === visual.id && rev === visual.rev) {
        daemon.data.inbox = [];
        daemon.publish("visual.read", { root_id: "sup1", payload: { visual: id, pending: false } });
      }
      return { ...visual, unread: false };
    });
    const { store, sync } = mount(daemon, client);
    await waitFor(() => expect(card("visual")).toBeTruthy());
    await act(async () => {
      render(inTestContext(<LibraryDesign client={client} docId="doc_local" onBack={() => {}} />, { client, store }));
      await sync.idle();
    });
    await screen.findByTestId("plan-doc");
    expect(store.getState().inbox).toEqual([]);
    expect(card("visual")).toBeNull();
  });

  it("opens an updated plan from its visual notice with the plan action", async () => {
    const planUpdate: InboxItemDTO = {
      kind: "visual", visual_kind: "plan", agent_id: "sup1", root_id: "sup1",
      workspace_id: "proj", visual_id: "v_plan", reason: "plan is ready", detail: "Revised rollout",
    };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [planUpdate] });
    const { onOpen } = mount(daemon);
    await screen.findByText("Revised rollout");
    const article = openRow("visual");
    const button = within(article).getByRole("button", { name: "Open plan" }) as HTMLButtonElement;
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1", { kind: "visual", id: "v_plan" });
  });

  it("a visual decision whose session hasn't loaded yet waits to open and never reads as answered", async () => {
    const visualItem: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "v_8f2c", reason: "asks you to choose" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [], inbox: [visualItem] });
    mount(daemon);
    await screen.findAllByTestId("inbox-row");
    expect((within(openRow("visual")).getByRole("button", { name: "Open visual" }) as HTMLButtonElement).disabled).toBe(true);
    expect(card("visual").textContent).not.toContain("answered in its session");
  });

  it.each([[true, "Yes", false], [false, "Not now", false], [true, "Yes", true]])("plan offer opens the session after the answer (failure: %s)", async (accepted, label, fails) => {
    const context = { session_name: "Command tools", goal: "Ship ls --json", detail: "Support shell scripts", workers: 3, repos: 2,
      milestones: [{ title: "Parse arguments", verified: true }, { title: "Encode output", verified: false }],
      reasons: ["This work spans 2 repositories.", "3 workers have been assigned to this goal."] };
    const offer: InboxItemDTO = { kind: "plan_offer", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", request_id: "o1", reason: "This looks big: plan it first?", detail: context.goal, plan_offer: context };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [offer], goal: { root_id: "sup1", plan_offer: "o1" } as GoalDTO });
    const client = daemon.client();
    const actionClient = fails
      ? new DaemonClient({ baseUrl: client.baseUrl, token: client.token, fetch: async (input, init) => {
        if (String(input).endsWith("/goal/plan-offer")) throw new Error("offer unavailable");
        return daemon.fetch(input, init);
      } })
      : client;
    const { onOpen } = mount(daemon, actionClient);
    await opened("plan_offer");
    const body = within(openRow("plan_offer")).getByTestId("card-detail");
    for (const value of [context.session_name, context.goal, context.detail, ...context.milestones.map((m) => m.title), ...context.reasons]) {
      expect(body.textContent).toContain(value);
    }
    expect(body.querySelectorAll("li")).toHaveLength(context.milestones.length);
    expect(within(body).getByTestId("offer-progress").textContent?.match(/\d+/g)).toEqual(["1", "2"]);
    expect(within(body).getByTestId("offer-scale").textContent?.match(/\d+/g)).toEqual([String(context.workers), String(context.repos)]);
    expect(body.className).not.toContain("line-clamp");
    // The link appears once the session list has loaded, which may land after the inbox.
    fireEvent.click(await within(card("plan_offer")).findByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1");
    onOpen.mockClear();
    act(() => {
      const button = within(card("plan_offer")).getByRole("button", { name: label });
      fireEvent.click(button);
      fireEvent.click(button);
    });
    if (fails) {
      expect(await screen.findByText("offer unavailable")).toBeTruthy();
      expect(onOpen).not.toHaveBeenCalled();
      expect(card("plan_offer")).toBeTruthy();
    } else {
      await waitFor(() => expect(posts(daemon).find((r) => r.path === "/goal/plan-offer")?.body).toMatchObject({ root: "sup1", offer: "o1", accept: accepted }));
      expect(posts(daemon).filter((r) => r.path === "/goal/plan-offer")).toHaveLength(1);
      await waitFor(() => expect(onOpen).toHaveBeenCalledTimes(1));
      expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1");
    }
  });

  it("a handover card answers with one of its own choices, once", async () => {
    const item: InboxItemDTO = { kind: "handover", reason: "Its provider ran out a third time, after 2 handovers", agent_id: "w1", workspace_id: worker.id, root_id: "sup1", request_id: "h1",
      action: { method: "POST", path: "/v1/handovers/h1" },
      choices: [{ id: "continue", label: "Continue on developer-opencode" }, { id: "wait", label: "Wait for its provider" }, { id: "stop", label: "Stop" }] };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [item] });
    const client = daemon.client();
    const answered: unknown[] = [];
    const actionClient = new DaemonClient({ baseUrl: client.baseUrl, token: client.token, fetch: async (input, init) => {
      if (String(input).endsWith("/v1/handovers/h1")) {
        answered.push(JSON.parse(String(init?.body)));
        return new Response(JSON.stringify({ done: "started" }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return daemon.fetch(input, init);
    } });
    mount(daemon, actionClient);
    const row = await opened("handover");
    expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual(expect.arrayContaining(["Continue on developer-opencode", "Wait for its provider", "Stop"]));
    act(() => {
      const wait = within(row).getByRole("button", { name: "Wait for its provider" });
      fireEvent.click(wait);
      fireEvent.click(wait);
    });
    await waitFor(() => expect(answered).toEqual([{ choice: "wait" }]));
  });

  it("starts a sign-in from its card", async () => {
    // As the engine's permission-items branch emits a lapsed sign-in: no detail, the sign-in route named on the
    // item; the worker is on Codex (its record), so the sign-in must be Codex's, never Claude's.
    const codexWorker = { ...worker, agents: [{ ...worker.agents![0], provider: "codex", profile: "developer-codex" }] };
    const credentials: InboxItemDTO = { kind: "credentials", reason: "credentials need attention", agent_id: "w1", workspace_id: "proj/feat-ls", root_id: "sup1", detail: null, action: { method: "POST", path: "/v1/providers/codex/login" } };
    const login: InboxItemDTO = { kind: "login", reason: "cloud login expired", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", detail: "brindle account login" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, codexWorker], inbox: [credentials, login, notice] });
    mount(daemon);

    // A lapsed sign-in: Sign in starts that provider CLI's own login on the engine (Codex, as the engine's route
    // and the worker's record say).
    const signIn = await opened("credentials");
    expect(signIn.getAttribute("aria-label")).toContain("Codex");
    expect(within(signIn).queryByRole("button", { name: "Sign in to Claude" })).toBeNull();
    fireEvent.click(within(signIn).getByRole("button", { name: "Sign in to Codex" }));
    await waitFor(() => expect(daemon.actions.map((a) => a.kind)).toEqual(["login codex"]));
    expect(within(signIn).getByTestId("sign-in-flow")).toBeTruthy();

    // brindle's own cloud sign-in: the card starts it (a job on the daemon; its browser URL is followed) and says so.
    const cloud = openRow("login");
    fireEvent.click(within(cloud).getByRole("button", { name: "Sign in to brindle" }));
    await waitFor(() => expect(posts(daemon).map((r) => r.path)).toContain("/account/login"));
    await waitFor(() => expect(within(cloud).getByTestId("cloud-login").textContent).toContain("Signed in again"));
  });

  it("offers a key's replacement, not a sign-in, and checks a sign-in for its own agent", async () => {
    const key = (action: NonNullable<InboxItemDTO["preflight"]>["action"], id: string): InboxItemDTO => ({
      kind: "credentials", reason: "credentials need attention", agent_id: id, workspace_id: "proj/feat-ls", root_id: "sup1", action: null,
      preflight: { kind: "key", id: "key.ANTHROPIC_API_KEY", provider: "claude", title: `Replace ANTHROPIC_API_KEY for ${id}`, detail: `Set in ${id}.`, action },
    });
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [key(null, "w1")] });
    const { unmount } = mount(daemon);
    const own = await opened("credentials");
    expect(own.textContent).toContain("Set in w1.");
    expect(within(own).queryByRole("button", { name: /Sign in/ })).toBeNull();
    // The profile's own key wins over a stored one: no field that would save one in vain.
    expect(within(own).queryByLabelText("ANTHROPIC_API_KEY value")).toBeNull();
    unmount();

    daemon.data.inbox = [key({ name: "set_key", method: "PUT", path: "/v1/keys/ANTHROPIC_API_KEY", body: {} }, "w1")];
    const stored = mount(daemon);
    await waitFor(() => expect(within(openRow("credentials")).getByLabelText("ANTHROPIC_API_KEY value")).toBeTruthy());
    stored.unmount();

    const body = { repo: REPO, profile: "developer", agent: "w1" };
    daemon.data.inbox = [{ ...key(null, "w1"), action: { method: "POST", path: "/v1/providers/claude/login" },
      preflight: { kind: "signin", id: "claude.signin", provider: "claude", title: "Sign in again", detail: "", action: { name: "login", method: "POST", path: "/v1/providers/claude/login", body } } }];
    mount(daemon);
    const row = await opened("credentials");
    const signIn = within(row).getByRole("button", { name: "Sign in to Claude" });
    vi.useFakeTimers();
    onTestFinished(() => { vi.useRealTimers(); });
    await act(async () => { fireEvent.click(signIn); await vi.advanceTimersByTimeAsync(3000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(posts(daemon).find((r) => r.path === "/providers/claude/preflight")?.body).toEqual(body);
    expect(posts(daemon).find((r) => r.path === "/providers/claude/login")?.body).toEqual(body);
  });

  it("accepts or declines proposed checks, on the card, at once; a refusal comes back as one line on the card", async () => {
    const checks: InboxItemDTO = { kind: "proposed_checks", reason: "checks proposed", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", detail: "npm test\nnpm run build" };
    const review: InboxItemDTO = { kind: "review", reason: "to review", agent_id: "w1", workspace_id: "proj/feat-ls", root_id: "sup1" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [{ ...session, name: "Login fix" }], workspaces: [root, worker], inbox: [checks, review] });
    const { onOpen } = mount(daemon);
    // A named session is named by its name, not its goal.
    await waitFor(() => expect(card("review")?.textContent).toContain("Login fix"));
    // The checks are shown whole in the open row, never cut short.
    expect(within(openRow("proposed_checks")).getByTestId("card-detail").className).not.toContain("line-clamp");
    // Proposed checks: Accept or Decline. The engine's refusal (nothing waiting any more) comes back on the card.
    daemon.data.inbox = daemon.data.inbox.filter((i) => i.kind !== "proposed_checks");
    fireEvent.click(within(card("proposed_checks")).getByRole("button", { name: "Decline" }));
    await waitFor(() => expect(within(card("proposed_checks")).getByRole("alert").textContent).toContain("no agent sup1"));
    // A branch to review only goes to the session.
    expect(within(card("review")).queryByRole("button", { name: /Request review|Merge/ })).toBeNull();
    fireEvent.click(within(openRow("review")).getByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "w1");
  });

  it("self-repair: a setup problem the engine can fix is a card with one Fix, a job on the engine; the card clears when it is done, or shows the job's error", async () => {
    // As the engine's M10 inbox lists it (service/inbox._setup_items): no agent, a fix the app has a button for.
    const setupItem: InboxItemDTO = { kind: "setup", fix: "codex_hook_trust", reason: "Codex's trust of brindle's permission hook was removed from Codex's config", action: { method: "POST", path: "/v1/setup/codex-hook" } };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [setupItem, question] });
    daemon.deferFixes = true;
    daemon.fixFails = true;
    mount(daemon);
    const setup = await opened("setup");
    expect(setup.textContent).toContain("Codex's trust of brindle's permission hook was removed");
    expect(setup.textContent).toContain("Fix makes Codex trust brindle's permission hook again");
    // Inline repair and dismissal; setup has no session to open.
    expect(within(setup).getByRole("button", { name: "Fix" })).toBeTruthy();
    expect(within(setup).getByTestId("row-done")).toBeTruthy();
    expect(within(setup).queryByTestId("open-session")).toBeNull();
    fireEvent.click(within(setup).getByRole("button", { name: "Fix" }));
    await waitFor(() => expect(posts(daemon)).toEqual([{ method: "POST", path: "/setup/codex-hook", query: {}, body: {} }]));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByTestId("upgrade-card")).toBeNull();
    // While the engine writes Codex's config the button waits, as any card's does while its request is out.
    await waitFor(() => expect(within(setup).getByRole("button", { name: "Fix" })).toHaveProperty("disabled", true));
    // The job fails: its error, in the engine's words, is the one line on the card, and Fix is there to press again.
    daemon.completeFixes();
    await waitFor(() => expect(within(card("setup")).getByRole("alert").textContent).toContain("couldn't trust brindle's Codex hook: codex isn't installed"));
    expect(within(card("setup")).getByRole("button", { name: "Fix" })).toHaveProperty("disabled", false);
    // Pressed again, it goes through: job.done, and the card is gone (the engine no longer lists the problem).
    daemon.fixFails = false;
    fireEvent.click(within(card("setup")).getByRole("button", { name: "Fix" }));
    await waitFor(() => expect(daemon.fixes).toHaveLength(2));
    daemon.completeFixes();
    await waitFor(() => expect(card("setup")).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    // The question's card is untouched by any of it.
    expect(card("question")).toBeTruthy();
    expect(posts(daemon).map((r) => r.path)).toEqual(["/setup/codex-hook", "/setup/codex-hook"]);
  });

  it("one permission row per source: a held request (Allow, Deny, Allow ▾, details collapsed, answered by key) and an agent-window prompt (a way to the window)", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission, permissionInTerminal], asks: [pushes] });
    const { onOpen } = mount(daemon);
    // The prompt only the agent's window can take: no decision, the way to that window instead.
    await permissionCard(PUSH_ROW);
    expect(permissionRows()).toHaveLength(2);
    const other = permissionRows().findIndex((r) => !asksFor(r, PUSH_ROW));
    const prompt = await permissionCard(other);
    expect(prompt.dataset.source).toBe("window");
    expect(within(prompt).queryByRole("group", { name: "Decision" })).toBeNull();
    // The way to the window comes with the agent's session, which the store syncs on its own.
    fireEvent.click(await within(prompt).findByRole("button", { name: /^Open / }));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1");

    // The held row: the three actions, and the requests under collapsed details.
    const held = await permissionCard(PUSH_ROW);
    expect(held.dataset.source).toBe("hook");
    expect([...held.querySelectorAll<HTMLElement>("[data-answer-key]")].map((b) => b.dataset.answerKey)).toEqual(["1", "3", "2"]);
    expect(held.querySelector("details")!.open).toBe(false);

    fireEvent.keyDown(held, { key: "1" });
    await waitFor(() => expect(posts(daemon).find((r) => r.path === "/permissions/asks/decide")?.body).toEqual({ key: pushes.key, scope: "general", mode: "once" }));
  });

  it("two pushes from one session are told apart in the list, and a once-only rule still says why", async () => {
    const reason = "Your rule only lets this be approved once.";
    const push = (key: string, request: string, exact: string): AskGroupDTO => ({
      ...pushes, key, modes: ["once", "deny"], save_reason: reason,
      items: [{ ...pushes.items[0], request_id: request, summary: `git push origin HEAD:${key}`, exact }],
    });
    const asks = [push("main", "req-1", "? → main @ origin"), push("release", "req-2", "? → release @ origin")];
    mount(new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [permission], asks }));
    const held = await permissionCard(PUSH_ROW);
    for (const [row, command] of [[0, "HEAD:main"], [1, "HEAD:release"]] as const) {
      if (!permissionRows()[row].hasAttribute("data-open")) expect(permissionRows()[row].textContent).toContain(command);
    }
    expect(permissionRows()).toHaveLength(2);
    expect(within(held.querySelector("details")!).getByText(reason)).toBeTruthy();
  });

  it("a bare push is headed by its session, offers only Allow and Deny, and translates a stale refusal", async () => {
    const reason = "This push doesn't name its branch, so it can only be allowed once.";
    const exact = { ...pushes.scopes[0], pattern: "? → ? @ ?", modes: ["once", "deny"] };
    const bare: AskGroupDTO = {
      ...pushes, general: exact, scopes: [exact], modes: ["once", "deny"], limits: null,
      save_reason: reason, rule: null, items: [{ ...pushes.items[0], summary: "git push", exact: exact.pattern }],
    };
    const daemon = new FakeDaemon({ sessions: [session], workspaces: [root, worker], inbox: [permission], asks: [bare] });
    const client = daemon.client();
    vi.spyOn(client, "decidePermissionAsks").mockRejectedValue(new Error("nothing in this scope can be approved: pushes outside this scope"));
    const { onOpenRule } = mount(daemon, client);
    const held = await permissionCard(PUSH_ROW);
    expect(within(within(held).getByRole("group", { name: "Decision" })).getAllByRole("button").map((b) => b.dataset.answerKey)).toEqual(["1", "2"]);
    // A push with no rule can still be given one, from Details.
    fireEvent.click(within(held.querySelector("details")!).getByRole("button", { name: "Add a rule", hidden: true }));
    expect(onOpenRule).toHaveBeenCalledWith(undefined);
    // Nothing explains what brindle doesn't know: the headline is the session and the push.
    expect(within(held).queryByText(reason)).toBeNull();
    expect(permissionRows()[0].getAttribute("aria-label")).toBe("Untitled session · sup1 wants to push");
    // The request shows the command that was held, not its unknown names.
    expect(within(held).getByRole("list", { name: "Requests" }).querySelector("code")?.textContent).toBe("git push");
    fireEvent.click(within(held).getByRole("button", { name: "Allow" }));
    const refusal = await screen.findByRole("alert");
    expect(refusal.textContent).not.toContain("nothing in this scope can be approved");
    expect(refusal.textContent).not.toContain("pushes outside this scope");
    expect(refusal.textContent).toContain("Allow");
  });

  it.each([
    ["the groups entry's reason", null, "the shell/unchecked baseline is ask"],
    ["the engine's d-shell-syntax rule", "d-shell-syntax", "shell syntax cannot be checked safely"],
  ])("unchecked commands opt-in: the ask (%s) offers only Deny and Allow, and a link to the Settings row", async (_, rule, reason) => {
    const unchecked: AskGroupDTO = { ...pushes, kind: "bash", key: "k-unchecked", title: "Allow this unchecked command?", modes: ["once", "deny"], rule, items: pushes.items.map((a) => ({ ...a, rule, reason })) };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission], asks: [unchecked] });
    const { onOpenRule } = mount(daemon);
    const held = await permissionCard("Allow this unchecked command?");
    expect([...held.querySelectorAll<HTMLElement>("[data-answer-key]")].map((b) => b.dataset.answerKey)).toEqual(["1", "2"]);
    fireEvent.click(within(held).getByRole("button", { name: "Stop asking for these…" }));
    expect(within(held).queryByRole("button", { name: /rule/ })).toBeNull();
    expect(onOpenRule).toHaveBeenCalledWith("unchecked-commands");
  });

  it("a worker's own prompt the engine read: its sentence is the headline, why included, and Allow answers exactly that request", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [paneEscalation] });
    mount(daemon);
    const card = await permissionCard();
    // The engine's sentence, its reason and sandbox context with it, not a bare "wants to run <command>".
    expect(permissionRows()[0].getAttribute("aria-label")).toContain(paneEscalation.permission!.wording);
    card.focus();
    fireEvent.keyDown(card, { key: "1" });
    await waitFor(() => expect(daemon.permissionAnswers).toEqual([{ agent: "w1", request: "pane-0123456789abcdef", choice: "allow_once" }]));
  });

  it("a hold with no group: the request is in the headline, Allow never saves a grant by itself, and a refusal shows on the card", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission, permissionInTerminal] });
    mount(daemon);
    await waitFor(() => expect(permissionRows()).toHaveLength(2));
    // Both requests are named with their rows closed.
    for (const command of ["npx playwright install chromium", "uv run alembic upgrade head"])
      expect(permissionRows().some((r) => r.textContent?.includes(command))).toBe(true);
    const held = await permissionCard(permissionRows().findIndex((r) => r.textContent?.includes("playwright")));
    // The menu only opens: no choice is sent, least of all Allow always.
    fireEvent.click(within(held).getByRole("button", { name: "More ways to allow" }));
    expect(within(held).getByRole("menuitem", { name: /Allow always/ })).toBeTruthy();
    expect(posts(daemon)).toEqual([]);
    // The engine refuses (the request is gone): its reason is on the card.
    daemon.data.inbox = [];
    fireEvent.click(within(held).getByRole("button", { name: "Deny" }));
    await waitFor(() => expect(within(held).getByRole("alert")).toBeTruthy());
  });

  it("a decision out blocks a second one from the menu's duration button", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission], asks: [pushes] });
    const client = daemon.client();
    let settle!: (got: AskDecisionDTO) => void;
    const decide = vi.spyOn(client, "decidePermissionAsks").mockImplementation(() => new Promise<AskDecisionDTO>((resolve) => (settle = resolve)));
    mount(daemon, client);
    const item = await permissionCard(PUSH_ROW);
    fireEvent.click(within(item).getByRole("button", { name: "More ways to allow" }));
    fireEvent.click(within(item).getByRole("menuitem", { name: /^For 30 minutes/ }));
    const submit = within(item).getByRole("button", { name: /^Allow for 30 minutes/ });
    // Both clicks land before React commits anything: only the guard can stop the second.
    act(() => {
      fireEvent.click(submit);
      fireEvent.click(submit);
    });
    expect(decide).toHaveBeenCalledTimes(1);
    // Once the first is answered, the next decision goes out.
    await act(async () => settle({ mode: "timed", scope: pushes.general, resumed: [] }));
    await waitFor(() => expect(within(item).getByRole("button", { name: "Allow" })).toHaveProperty("disabled", false));
    fireEvent.click(within(item).getByRole("button", { name: "Allow" }));
    expect(decide).toHaveBeenCalledTimes(2);
  });

  it("Always for <group item> sets that subcategory's override through the group baselines, then resumes the request", async () => {
    const install: AskGroupDTO = {
      key: `${REPO}|bash|npm install`, repo: REPO, kind: "bash", title: "Allow npm install?", general: scopesFor("bash", "npm install left-pad")[0],
      scopes: scopesFor("bash", "npm install left-pad"), blocked: false, rule: null, limits: null, modes: ["once", "deny", "session"],
      items: [{ ...ask("w1", "req-1", "bash", "npm install left-pad", 60, "d-none"), rule: null, limits: null, reason: "the shell/install baseline is ask" }],
    };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission], asks: [install] });
    mount(daemon);
    const item = await permissionCard("Allow npm install?");
    expect(within(item).getByTestId("permission-chip")).toBeTruthy();
    fireEvent.click(within(item).getByRole("button", { name: "More ways to allow" }));
    fireEvent.click(within(item).getByRole("menuitem", { name: /^Always for / }));
    await waitFor(() => expect(daemon.requests.find((r) => r.method === "PUT" && r.path === "/permissions/groups")?.body).toEqual({ groups: { shell: { subcategories: { install: "allow" } } } }));
    await waitFor(() => expect(daemon.data.asks).toEqual([]));
    // An override, not a saved action.
    expect(daemon.data.policy.saved).toEqual([]);
    expect(daemon.data.policy.groups?.shell.subcategories).toEqual({ install: "allow" });
  });

  it("org policy shown to member: an org Ask is labelled with the org and its reason, saves only what the org allows; a Block is one calm notice; Settings shows locked rows", async () => {
    const org = { name: "Acme", what: "local git changes", decision: "ask", reason: "commits are audited" };
    const commits: AskGroupDTO = {
      key: `${REPO}|bash|family: git/local`, repo: REPO, kind: "bash", title: "Allow local git changes?", general: scopesFor("bash", "git add -A")[0],
      scopes: scopesFor("bash", "git add -A"), blocked: false, rule: "org-git-local", limits: { life: "time", minutes: 15 }, modes: ["once", "deny", "always-deny", "timed"], org,
      items: [{ ...ask("w1", "req-1", "bash", "git add -A", 60, "org-git-local"), limits: { life: "time", minutes: 15 } }],
    };
    const blocked: InboxItemDTO = { kind: "org_blocked", reason: "Blocked by Acme policy: installs go through platform review", detail: "3 requests stopped today. Agents were told to work around it." };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [permission, blocked], asks: [commits] });
    daemon.data.policy.org_controls = [org, { name: "Acme", what: "package installs", decision: "deny", reason: "installs go through platform review" }];
    const { sync } = mount(daemon);
    const item = await permissionCard("Allow local git changes?");
    const why = within(item).getByTestId("org-why");
    expect([why.dataset.org, why.dataset.reason, why.dataset.setting]).toEqual(["Acme", "commits are audited", "ask"]);
    // Offered: what the org allows (no lasting save), and no way into the member's own rules.
    expect(within(item).queryByRole("button", { name: /rule/ })).toBeNull();
    fireEvent.click(within(item).getByRole("button", { name: "More ways to allow" }));
    expect(within(item).getAllByRole("menuitem")).toHaveLength(1);   // a timed approval, its only save
    expect(within(item).getByRole("button", { name: "Allow" })).toBeTruthy();
    // A Block: one quiet row, however many requests it stopped, with nothing to answer.
    expect(document.querySelectorAll('[data-kind="org_blocked"]')).toHaveLength(1);
    expect(within(card("org_blocked")).queryByTestId("row-go")).toBeNull();
    sync.stop();
    cleanup();

    render(<Permissions client={daemon.client()} />);
    const rows = [...(await screen.findByTestId("org-controls")).querySelectorAll<HTMLElement>("[data-locked]")];
    expect(rows.map((r) => [r.dataset.org, r.dataset.what, r.dataset.setting, r.dataset.reason])).toEqual([
      ["Acme", "local git changes", "ask", "commits are audited"], ["Acme", "package installs", "deny", "installs go through platform review"]]);
    expect(rows.flatMap((r) => [...r.querySelectorAll("button, input, select")])).toEqual([]);   // locked: nothing to change
  });

  it("counts starting and working agents together in their listed session", async () => {
    const starting = { ...root.agents![0], status: "starting" };
    const standalone = { ...worker.agents![0], id: "review", parent_id: null };
    mount(new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session],
      workspaces: [{ ...root, agents: [starting, standalone] }, worker] }));
    await waitFor(() => expect(screen.getByTestId("all-clear").textContent?.match(/\d+/g)).toEqual(["1"]));
  });

  it("shows a failed load with a retry that fetches again, and all clear when nothing waits", async () => {
    const daemon = new FakeDaemon({ inbox: [question] });
    let down = true;
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => (down ? Promise.reject(new TypeError("connection refused")) : daemon.fetch(input, init)),
    });
    mount(daemon, client);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("connection refused"));
    down = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(card("question")).toBeTruthy());
    daemon.data.inbox = [];
    daemon.publish("message.queued", { agent_id: "sup1" });
    await waitFor(() => expect(screen.getByTestId("all-clear")).toBeTruthy());
  });

});
