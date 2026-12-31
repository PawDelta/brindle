import { connectDaemon, inTestContext } from "../../test/harness";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { DaemonClient, DaemonError } from "../../api/client";
import { scopesFor } from "../../api/permissions";
import type { AskGroupDTO, InboxItemDTO, SessionDTO, SharedDesignDTO } from "../../api/schema";
import { Sidebar } from "../../components/Sidebar";
import { setTimeFormat } from "../../lib/timeFormat";
import { sidebarWaitingCount } from "../../store/appUpdates";
import { createAppStore, type AppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { UsageProvider } from "../../store/usage";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, permission, permissionInTerminal, question, root, worker } from "../../test/fixtures";
import { WorkRequestCard } from "../Chat/WorkRequest";
import { useChatSync } from "../Chat/useChat";
import { routeOf } from "./ChatRows";
import { InboxScreen } from "./InboxScreen";
import { itemKey } from "./items";
import { watchInbox } from "./notify";
import { QuietThreads } from "./QuietThreads";
import { laterTimes, resetTriage } from "./queue";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  // Each test starts with fresh Inbox storage.
  localStorage.clear();
});
beforeEach(() => resetTriage());

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };
const asked: InboxItemDTO = { ...question, detail: "Which database should the cache use?", inbox_group: "needs_you", request_id: "1" };
const review: InboxItemDTO = {
  kind: "review_requested", reason: "Review requested", inbox_group: "needs_you", doc: "ad_2", detail: "CSV export",
  from_person: { sub: "u_ana", name: "Ana Ruiz" }, item_key: "review:ad_2", read: false,
};
const progress: InboxItemDTO = {
  kind: "signoff_progress", reason: "2 of 3 signed off", inbox_group: "from_team", doc: "ad_5", detail: "Rate limits",
  from_person: { sub: "u_chen", name: "Chen Wei" }, item_key: "signoffs:ad_5", read: false,
  signoff: { rev: 1, signed: 2, required: 3, waiting: [{ sub: "u_sam", name: "Sam Ortiz" }] },
};
const comment = (thread: number, sub: string, key: string): InboxItemDTO => ({
  kind: "shared_doc_comment", reason: "Commented", inbox_group: "from_team", doc: "ad_7", detail: "Webhook delivery",
  from_person: { sub, name: sub }, item_key: key, read: false, thread_id: thread, excerpt: "Then we need a separate cap.",
});

function mount(inbox: InboxItemDTO[], data: ConstructorParameters<typeof FakeDaemon>[0] = {}, wrap?: (daemon: FakeDaemon, client: DaemonClient) => DaemonClient, inboxSession?: string, chatStarting = false) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox, ...data });
  const { client, store, sync } = connectDaemon(daemon, wrap ? wrap(daemon, daemon.client()) : daemon.client());
  if (!chatStarting) store.dispatch({ type: "chat_state", state: { on: false } });
  const onOpen = vi.fn();
  const onNavigate = vi.fn();
  const openUrl = vi.fn(async () => {});
  const view = (session?: string, workRequest?: string) => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onOpen={onOpen} onNavigate={onNavigate} openUrl={openUrl} session={session} workRequest={workRequest} />, { client, store }, { daemon: true, sessions: true }));
  const { unmount } = view(inboxSession);
  return { daemon, client, store, sync, view, unmount, onOpen, onNavigate, openUrl };
}

function mountSidebar(client: DaemonClient, store: AppStore) {
  render(inTestContext(
    <UsageProvider client={client}>
      <Sidebar route={{ screen: "inbox" }} navigate={vi.fn()} />
    </UsageProvider>, { client, store }, { daemon: true, sessions: true, providers: true },
  ));
}

const row = (kind: string) => document.querySelector<HTMLElement>(`[data-testid="inbox-row"][data-kind="${kind}"]`)!;
function expandTeam() {
  const toggle = within(screen.getByTestId("inbox-team")).getByRole("button", { name: /from the team/i });
  if (toggle.getAttribute("aria-expanded") === "false") fireEvent.click(toggle);
}
function expandThreads() {
  const fold = screen.getByTestId<HTMLDetailsElement>("inbox-quiet-threads");
  if (!fold.open) {
    fold.open = true;
    fireEvent(fold, new Event("toggle"));
  }
}
/* The row open, where its answers are (the first waiting row opens by itself). */
const expandRow = (kind: string) => {
  if (row(kind).closest("[data-testid=inbox-team]")) expandTeam();
  if (!row(kind).dataset.open) fireEvent.click(within(row(kind)).getByTestId("row-summary"));
  return row(kind);
};
const opened = async (kind: string) => {
  await waitFor(() => expect(row(kind)).toBeTruthy());
  return expandRow(kind);
};
const posts = (daemon: FakeDaemon, path: string) => daemon.requests.filter((r) => r.method === "POST" && r.path === path);

describe("the Inbox queue", () => {
  it.each([
    "uv run python scripts/check_new_tests.py --scoped",
    'cd "checkout; path" && uv run python scripts/check_new_tests.py --scoped',
  ])("keeps failed check output behind an expander and links the named session (%s)", async (command) => {
    const log = `$ ${command}\n` + "Detailed diagnostic output\n".repeat(20);
    const goal = "Improve Inbox summaries";
    const { onOpen } = mount([{
      kind: "pr_failed", reason: `PR checks failed: ${command}`, detail: log,
      root_id: "sup1", agent_id: "sup1", workspace_id: "proj", checks_state: "failed",
    }], { sessions: [{ ...session, name: "? @ ?", goal }] });
    const failed = await opened("pr_failed");
    // The check's name stands in the two lines; the raw output only behind the expander.
    const lines = within(failed).getByTestId("row-summary").textContent;
    expect(lines).toContain("Checks failed: check_new_tests");
    expect(lines).not.toContain("Detailed diagnostic output");
    const output = failed.querySelector("details");
    expect(output?.open).toBe(false);
    expect(output?.textContent).toContain(log.trim());
    expect(within(screen.getByRole("combobox", { name: "Filter Inbox by session" })).getByRole("option", { name: goal })).toBeTruthy();
    fireEvent.click(within(failed).getByRole("button", { name: "Open the session" }));
    expect(onOpen).toHaveBeenCalledWith("sup1", REPO, "sup1");
  });

  it("tells two running local models apart, with no agent to name them", () => {
    const first: InboxItemDTO = { kind: "local_model_running", reason: "Local model still running", request_id: "a:1" };
    expect(itemKey(first)).not.toBe(itemKey({ ...first, request_id: "b:2" }));
  });

  it("keeps separate waiting plan identities within one session", () => {
    const first: InboxItemDTO = {
      kind: "waiting_approval", reason: "Approval requested", root_id: "sup1",
      waiting_approval: { plan: "v_audit", version: 1, waiting_on: [{ sub: "ana" }], approved_by: [] },
    };
    const second = { ...first, waiting_approval: { ...first.waiting_approval!, plan: "v_pricing" } };
    const revised = { ...first, waiting_approval: { ...first.waiting_approval!, version: 2 } };

    expect(itemKey(first)).not.toBe(itemKey(second));
    expect(itemKey(first)).toBe(itemKey(revised));
  });

  it("opens a GitHub review request on GitHub, and Done dismisses that one only", async () => {
    const request = (id: string, url: string): InboxItemDTO => ({
      kind: "github_review", reason: "Review requested", inbox_group: "needs_you", request_id: id, url,
      detail: "Cache the index", repository: "acme/app", from_name: "ana", created_at: 1,
    });
    const url = "https://github.com/acme/app/pull/7";
    const { daemon, openUrl } = mount([request("E1", url), request("E2", "https://github.com/acme/app/pull/8")]);
    const rows = () => [...document.querySelectorAll<HTMLElement>('[data-kind="github_review"][data-testid="inbox-row"]')];

    await waitFor(() => expect(rows()).toHaveLength(2));
    const first = within(await opened("github_review"));
    fireEvent.click(first.getByTestId("row-go"));
    expect(openUrl).toHaveBeenCalledWith(url);
    fireEvent.click(first.getByTestId("row-done"));

    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(posts(daemon, "/inbox/E1/dismiss")).toHaveLength(1);
  });

  it("brings a permission cleared with Done back after midnight, while the Inbox stays open", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    onTestFinished(() => { vi.useRealTimers(); });
    vi.setSystemTime(new Date(2026, 5, 10, 23, 0));
    const { client, store, sync, view, unmount } = mount([permission]);
    // The sidebar drops records of answered prompts on every update: a pending one keeps its Done.
    mountSidebar(client, store);
    fireEvent.click(within(await opened("permission")).getByTestId("row-done"));
    await act(() => sync.refresh());
    unmount();
    view();
    expect(row("permission")).toBeNull();
    // Crossing local midnight: the cleared request is pending still, so it comes back without another update.
    act(() => vi.advanceTimersByTime(60 * 60 * 1000 + 1000));
    expect(row("permission")).toBeTruthy();
  });

  it("opens the weekly digest under Media", async () => {
    const digest: InboxItemDTO = {
      kind: "media_digest", product: "media", inbox_group: "from_team", request_id: "2026-12-07",
      reason: "Weekly digest", detail: "241 impressions",
    };
    mount([asked, digest]);

    fireEvent.click(await screen.findByRole("tab", { name: /Encore/ }));

    expect(row("question")).toBeNull();
    const report = within(await opened("media_digest"));
    expect(report.getByTestId("row-body").textContent).toContain(digest.detail);
    expect(report.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("filters to a Media batch and approves the edited revision from its story", async () => {
    const draft = { id: "draft-1", platform: "x", revision: 1, text: "CSV export is available." };
    const story = { id: "story-1", title: "CSV export", drafts: [draft] };
    const item: InboxItemDTO = {
      kind: "media_batch", product: "media", reason: "A Media draft",
      request_id: "2026-12-15", media_stories: [story],
    };
    let current: typeof draft | undefined = draft;
    mount([asked, item], {}, (_, client) => {
      client.inbox = async () => current ? [asked, {
        ...item, media_stories: [{ ...story, drafts: [current] }],
      }] : [asked];
      client.inboxAction = async (id, action, body) => {
        if (!current || id !== item.request_id || body?.draft_id !== current.id || body.revision !== current.revision) {
          throw new Error("Stale draft");
        }
        if (action === "media-edit") {
          current = { ...current, text: String(body.text), revision: current.revision + 1 };
        } else if (action === "media-approve") {
          current = undefined;
        }
        return {};
      };
      return client;
    });

    fireEvent.click(await screen.findByRole("tab", { name: /Encore/ }));
    expect(row("question")).toBeNull();
    const media = within(await opened("media_batch"));
    fireEvent.click(media.getByRole("button", { name: "Edit" }));
    fireEvent.change(media.getByRole("textbox"), { target: { value: "CSV export is here." } });
    fireEvent.click(media.getByRole("button", { name: "Save edit" }));
    await media.findByText("CSV export is here.");
    fireEvent.click(media.getByRole("button", { name: "Approve" }));

    await waitFor(() => expect(row("media_batch")).toBeNull());
    expect(row("question")).toBeTruthy();
  });

  it("settles worker onboarding through the existing consent card", async () => {
    const consent = { id: "claude.onboarding", kind: "consent", provider: "claude", title: "Security notes", detail: "Confirm before starting the worker" } as const;
    const item = { kind: "setup", reason: consent.title, root_id: session.id, preflight: consent };
    const { client } = mount([item], { preflight: { claude: [{ ...consent, label: consent.title, done: false }] } }, (_, client) => {
      client.inbox = async () => (await client.preflight("claude")).ok ? [] : [item];
      return client;
    });

    const setup = within(await opened("setup"));
    expect(setup.queryByTestId("row-done")).toBeNull();
    const card = setup.getByTestId("preflight");
    fireEvent.click(within(card).getByRole("checkbox"));
    await waitFor(() => expect(row("setup")).toBeNull());
    expect((await client.preflight("claude")).ok).toBe(true);
  });

  it("marks a ready plan shipped from its card", async () => {
    const ready: InboxItemDTO = { kind: "plan_ship_ready", reason: "ready to ship?", plan_id: "v_1", title: "Webhook retries",
      plan_version: 3, merged: 5, total: 6, not_done: ["Server route"], agent_id: "sup1", root_id: "sup1", workspace_id: "proj" };
    const { daemon } = mount([ready]);
    const card = await opened("plan_ship_ready");
    expect(card.querySelector<HTMLElement>("[data-total]")!.dataset).toMatchObject({ merged: "5", total: "6" });
    expect(within(card).getByTestId("not-done").children).toHaveLength(1);
    expect(within(card).getAllByTestId("row-later")).toHaveLength(1);
    expect(card.querySelectorAll('[data-action="not-yet"]')).toHaveLength(1);

    fireEvent.click(card.querySelector('[data-action="ship"]')!);

    await waitFor(() => expect(row("plan_ship_ready")).toBeNull());
    expect(posts(daemon, "/plans/v_1/ship").map((r) => r.body)).toEqual([{ to: "shipped", version: 3 }]);
  });

  it("holds a ship still out while its row is closed and reopened: no second send, no dismissal", async () => {
    const ready: InboxItemDTO = { kind: "plan_ship_ready", reason: "ready to ship?", plan_id: "v_1", title: "Webhook retries",
      merged: 1, total: 1, not_done: [], agent_id: "sup1", root_id: "sup1", workspace_id: "proj" };
    const { daemon, client } = mount([ready]);
    const ship = vi.spyOn(client, "shipPlan").mockImplementation(() => new Promise(() => {}));
    fireEvent.click((await opened("plan_ship_ready")).querySelector('[data-action="ship"]')!);

    fireEvent.click(within(row("plan_ship_ready")).getByTestId("row-summary"));
    expect(row("plan_ship_ready").dataset.open).toBeUndefined();
    const card = await opened("plan_ship_ready");
    fireEvent.click(card.querySelector('[data-action="ship"]')!);
    await act(async () => { fireEvent.keyDown(window, { key: "e" }); });

    expect(ship).toHaveBeenCalledTimes(1);
    expect(posts(daemon, "/inbox/sup1/dismiss")).toHaveLength(0);
    expect(row("plan_ship_ready")).toBeTruthy();
  });

  it("switches to the team from an empty Inbox", async () => {
    const personal = { id: "org_personal", name: "Personal", plan: "free", personal: true, current: true, role: "owner" };
    const team = { id: "org_acme", name: "Acme Robotics", plan: "team", personal: false, current: false, role: "member" };
    const { daemon } = mount([], {
      account: { signed_in: true, org_id: personal.id, orgs: [personal, team] },
      orgs: { [team.id]: { account: { signed_in: true, org_id: team.id, orgs: [
        { ...personal, current: false }, { ...team, current: true },
      ] }, costEntitled: true } },
    }, (daemon, client) => {
      client.inbox = async () => daemon.orgSwitches.includes(team.id) ? [review] : [];
      return client;
    });
    expect(await screen.findByTestId("all-clear")).toBeTruthy();
    const prompt = await screen.findByTestId("org-switch-prompt");
    await act(async () => fireEvent.click(within(prompt).getByRole("button")));

    expect(daemon.orgSwitches).toEqual([team.id]);
    expect(screen.queryByTestId("org-switch-prompt")).toBeNull();
    expect((await screen.findByTestId("inbox-row")).dataset.kind).toBe("review_requested");
  });

  it("opens Account when there is more than one team org", async () => {
    const { daemon, onNavigate } = mount([], {
      account: { signed_in: true, org_id: "org_personal", orgs: [
        { id: "org_acme", name: "Acme", plan: "team", personal: false, current: false, role: "member" },
        { id: "org_paw", name: "Paw", plan: "enterprise", personal: false, current: false, role: "member" },
      ] },
    });
    const prompt = await screen.findByTestId("org-switch-prompt");
    expect(within(prompt).queryByRole("button")).toBeNull();
    fireEvent.click(within(prompt).getByRole("link"));
    expect(onNavigate).toHaveBeenCalledWith({ screen: "account" });
    expect(daemon.orgSwitches).toEqual([]);
  });

  it("gives the title its own line before the action in a narrow queue", async () => {
    let resize: ((width: number) => void) | undefined;
    vi.stubGlobal("ResizeObserver", class {
      constructor(private callback: ResizeObserverCallback) {}

      observe(target: Element) {
        resize = (width) => this.callback(
          [{ target, contentRect: { width } } as ResizeObserverEntry],
          this as unknown as ResizeObserver,
        );
      }

      disconnect() {}
    });
    mount([comment(11, "u_chen", "c:11")]);
    const item = await screen.findByTestId("inbox-row");

    act(() => resize?.(408));

    expect(item.dataset.layout).toBe("stacked");
    const summary = within(item).getByTestId("row-summary");
    const title = summary.querySelector('[data-field="title"]')!;
    expect(title.compareDocumentPosition(summary.querySelector(".iq-age")!)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(within(summary).queryByTestId("row-go")).toBeNull();

    act(() => resize?.(1088));

    expect(item.dataset.layout).toBe("inline");
  });

  it.each(["grant", "decline"])("resolves a reader's requested access from the author Inbox: %s", async (action) => {
    let resolution: string | null = null;
    mount([{ kind: "access_requested", reason: "Asked to edit", doc: "ad_1", detail: "Plan",
      item_key: "access:ad_1:reader", access_role: "edit", from_person: { sub: "reader", name: "Reader" } }], {}, (_daemon, client) => {
      client.writeSharedDesign = async (_id, tail, body) => {
        if (body.role === "edit") resolution = tail.endsWith("/grant") ? "grant" : "decline";
        return {} as SharedDesignDTO;
      };
      return client;
    });
    const request = await opened("access_requested");
    await act(async () => fireEvent.click(within(request).getByRole("button", { name: action === "grant" ? "Grant edit access" : "Decline" })));
    expect(resolution).toBe(action);
  });

  it.each(["passed", "failed", "running", null])("renders the PR's actual checks state: %s", async (checks) => {
    const pr = { kind: "pr_ready", reason: "PR ready", agent_id: "sup1", root_id: "sup1", workspace_id: "proj",
      file_count: 14, checks_state: checks } as InboxItemDTO;
    mount([pr]);
    const ready = await opened("pr_ready");
    expect(ready.querySelectorAll(".iq-ok")).toHaveLength(checks === "passed" ? 2 : 0);
    const states = ready.querySelectorAll<HTMLElement>("[data-checks]");
    expect([...states].map((s) => s.dataset.checks)).toEqual(checks ? [checks, checks] : []);
    expect(ready.querySelector<HTMLElement>("[data-file-count]")?.dataset.fileCount).toBe("14");
  });

  it("shows the review's decision count and the notice's sender", async () => {
    const { store } = mount([asked, comment(11, "u_chen", "c:11"), { ...review, decision_count: 3 } as InboxItemDTO,
      { kind: "org_notice", reason: "Policy updated", notice_id: "n1", from_name: "Priya Nair" } as InboxItemDTO]);
    const state = { on: true, org: "o_acme", me: { sub: "u_me" } };
    act(() => store.dispatch({ type: "chat_state", state }));
    await opened("review_requested");
    expect(row("review_requested").querySelector<HTMLElement>("[data-decision-count]")?.dataset.decisionCount).toBe("3");
    expect(row("org_notice").querySelector("[data-notice-sender]")?.textContent).toBe("Priya Nair");
    expect(row("shared_doc_comment")).toBeTruthy();
    act(() => store.dispatch({ type: "chat_state", state: { ...state, me: { sub: "u_other" } } }));
    expect(screen.getAllByTestId("inbox-row").map((r) => r.dataset.kind)).toEqual(["question"]);
  });

  it("lists a session brindle paused as stopped work, saying why, with no way to clear it", async () => {
    const { onOpen } = mount([review, { ...asked, kind: "paused", reason: "paused", detail: "Over budget: $5 of $5 spent" }]);
    await opened("paused");
    // The open row has one way to its session: the text link, with no button beside it.
    const link = await within(row("paused")).findByTestId("open-session");
    expect(within(within(row("paused")).getByTestId("row-body")).getAllByRole("button")).toEqual([link]);
    fireEvent.click(link);
    expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1");
    const waiting = screen.getByTestId("inbox-waiting");
    expect(within(waiting).getAllByTestId("inbox-row").map((r) => r.dataset.kind)).toEqual(["paused", "review_requested"]);
    // The headline is the note itself: brindle makes up no question about it.
    expect(row("paused").querySelector("[data-field=title]")?.textContent).toBe("Over budget: $5 of $5 spent");
    expect(row("paused").dataset.open).toBeTruthy();
    expect(within(row("paused")).queryByTestId("row-done")).toBeNull();
    expect(within(row("paused")).getByTestId("row-later")).toBeTruthy();
    const other = within(await opened("review_requested"));
    for (const control of ["row-done", "row-later"]) expect(other.getByTestId(control)).toBeTruthy();
  });

  it("folds plans one person shared into one row, each still opening its own plan", async () => {
    const shared = (doc: string, detail: string): InboxItemDTO => ({ kind: "shared_with_you", reason: "Shared with you", inbox_group: "needs_you",
      doc, detail, share_role: "comment", from_person: { sub: "u_dl", name: "Dee Lane" }, item_key: `shared:${doc}`, read: false });
    const viewOnly = (doc: string): InboxItemDTO => ({ ...shared(doc, doc), inbox_group: "from_team", share_role: "view", read: true });
    const { daemon, onNavigate } = mount([shared("ad_1", "Media plans"), shared("ad_2", "Running workflows"), shared("ad_3", "Strategy"), viewOnly("ad_8"), viewOnly("ad_9")]);
    await waitFor(() => expect(row("shared_with_you")).toBeTruthy());
    expect(within(screen.getByTestId("inbox-waiting")).getAllByTestId("inbox-row")).toHaveLength(1);
    expandTeam();
    // Shares already read stay one row each under From the team, where Done hides a row by its key.
    const team = within(screen.getByTestId("inbox-team")).getAllByTestId("inbox-row");
    expect(team.map((r) => r.dataset.kind)).toEqual(["shared_with_you", "shared_with_you"]);
    const body = within(await opened("shared_with_you"));
    // Opening the Needs you row leaves the From the team rows closed.
    expect(screen.getAllByTestId("row-body")).toHaveLength(1);
    const opens = body.getAllByRole("button", { name: /open plan/i });
    expect(opens).toHaveLength(3);
    fireEvent.click(opens[1]);
    expect(onNavigate.mock.calls.at(-1)?.[0]).toMatchObject({ doc: "ad_2" });
    // Only the opened plan is read: the others still wait on you.
    await waitFor(() => expect(posts(daemon, "/inbox/read")).toHaveLength(1));
    expect(JSON.stringify(posts(daemon, "/inbox/read")[0].body)).toContain("shared:ad_2");
    expect(JSON.stringify(posts(daemon, "/inbox/read")[0].body)).not.toMatch(/shared:ad_[13]/);
  });

  it("puts each row in its part, threads on one design in one row, sign-off progress as dots", async () => {
    mount([{ ...progress, from_person: { sub: "u_chen", name: null }, signoff: { ...progress.signoff!, waiting: [{ sub: "u_sam", name: null }, { sub: "unknown", name: null }] } },
      { ...comment(11, "u_chen", "c:11"), from_person: { sub: "u_chen", name: null } }, review, asked, comment(12, "u_sam", "c:12"),
      { kind: "shared_with_you", reason: "Shared with you", doc: "ad_feedback", share_role: "comment" }], {}, (_daemon, client) => {
      vi.spyOn(client, "libraryPeople").mockResolvedValue({ people: [{ sub: "u_chen", first_name: "Chen", last_name: "Wei", email: "chen@example.test" }, { sub: "u_sam", email: "sam@example.test" }] });
      return client;
    });
    const waiting = await screen.findByTestId("inbox-waiting");
    const team = screen.getByTestId("inbox-team");
    // What's stopped comes first: the agent's question before the review request.
    expect(within(waiting).getAllByTestId("inbox-row").map((r) => r.dataset.kind)).toEqual(["question", "review_requested", "shared_with_you"]);
    expect(within(team).getAllByTestId("inbox-row").map((r) => r.dataset.kind)).toEqual(["signoff_progress", "shared_doc_comment"]);
    expect(within(row("question")).getByRole("img", { name: "Needs you" })).toBeTruthy();
    const pips = within(row("signoff_progress")).getByTestId("signoff-pips");
    expect([pips.dataset.signed, pips.dataset.required]).toEqual(["2", "3"]);
    expect(pips.querySelectorAll("i.on")).toHaveLength(2);
    await waitFor(() => expect(row("signoff_progress").textContent).toContain("Chen Wei"));
    expect(row("signoff_progress").querySelector('[data-av="person"]')?.textContent).toBe("CW");
    expect(row("signoff_progress").textContent).toContain("sam@example.test");
    expect(row("signoff_progress").textContent).toContain("A teammate");
    expect(row("shared_doc_comment").textContent).toContain("Chen Wei");
  });

  it("opens the first waiting row with its answer box, and Enter sends the answer to the agent", async () => {
    const { daemon } = mount([review, asked]);
    await waitFor(() => expect(row("question").dataset.open).toBe("true"));
    expect(row("review_requested").dataset.open).toBeUndefined();
    const box = within(row("question")).getByTestId("answer-box");
    fireEvent.change(box, { target: { value: "Use Redis." } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(posts(daemon, "/inbox/sup1/answer").map((r) => r.body)).toEqual([{ text: "Use Redis.", request_id: asked.request_id, typed: true }]));
    // The row settles to its line where it stood, and the next row opens.
    await waitFor(() => expect(document.querySelector<HTMLElement>("[data-testid=inbox-line]")?.dataset.what).toBe("Answered"));
    expect(row("question")).toBeNull();
    expect(row("review_requested").dataset.open).toBe("true");
  });

  it.each([
    ["a paste brought back by undo", [["", "deleteContentBackward"], ["Use Redis.", "historyUndo"]], false],
    ["fresh words after undo emptied the box", [["", "historyUndo"], ["Use Redis.", "insertText"]], true],
  ] as const)("%s: sent as typed only when the person keyed it in", async (_name, edits, typed) => {
    const { daemon } = mount([asked]);
    await waitFor(() => expect(row("question").dataset.open).toBe("true"));
    const box = within(row("question")).getByTestId("answer-box");
    fireEvent.paste(box);
    for (const [value, inputType] of [["Use Redis.", "insertFromPaste"], ...edits]) fireEvent.input(box, { target: { value }, inputType });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(posts(daemon, "/inbox/sup1/answer").map((r) => (r.body as { typed?: boolean }).typed)).toEqual([typed]));
  });

  const menu: InboxItemDTO = { ...asked, request_id: "q7", choices: [{ id: "1", label: "Redis" }, { id: "2", label: "SQLite" }] };

  it("question card shows its source and full prompt without a loaded session", async () => {
    const detail = "Before deploying the production cache in both regions, which storage backend should we use?";
    const { onOpen } = mount([{ ...asked, detail, root_id: "sup1", session_title: "Release", session_repo: "/work/catalog",
      session_goal: "Ship the cache", worker_name: "developer", worker_task: "Choose storage" }],
      { sessions: [], workspaces: [] });
    const question = await opened("question");
    for (const part of [detail, "Release", "developer"])
      expect(question.textContent).toContain(part);
    // No crumb line repeating where it came from.
    for (const crumb of ["catalog", "Ship the cache", "Choose storage"])
      expect(question.textContent).not.toContain(crumb);
    fireEvent.click(within(question).getByTestId("open-session"));
    expect(onOpen).toHaveBeenLastCalledWith("sup1", "/work/catalog", "sup1");
  });

  it("answers a menu question with one key press", async () => {
    expect(itemKey(menu)).not.toBe(itemKey(asked));
    const { daemon } = mount([menu]);
    const card = await within(await opened("question")).findByTestId("question-card");
    expect(within(card).queryByTestId("answer-box")).toBeNull();
    // The session is named without a branch.
    expect(row("question").querySelector(".mono")).toBeNull();
    const picks = within(card).getAllByTestId("question-choice");
    expect(picks.map((b) => b.dataset.choice)).toEqual(["1", "2"]);
    fireEvent.keyDown(window, { key: "2" });
    await waitFor(() => expect(posts(daemon, "/inbox/sup1/choose").map((r) => r.body)).toEqual([{ token: "q7", choice: "2" }]));
    await waitFor(() => expect(document.querySelector<HTMLElement>("[data-testid=inbox-line]")?.dataset.what).toBe("Answered"));
  });

  it("a menu question's other answer goes to the question menu, not as a message", async () => {
    const { daemon } = mount([menu]);
    fireEvent.click(within(await opened("question")).getByTestId("question-other"));
    const box = within(row("question")).getByTestId("answer-box");
    expect(document.activeElement).toBe(box);
    fireEvent.change(box, { target: { value: "Postgres" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(posts(daemon, "/inbox/sup1/choose").map((r) => r.body)).toEqual([{ token: "q7", text: "Postgres" }]));
    expect(posts(daemon, "/inbox/sup1/answer")).toEqual([]);
  });

  it("does not answer the next question when an answer key repeats", async () => {
    const next = { ...menu, agent_id: "next", request_id: "q8" };
    const { daemon } = mount([menu, next]);
    await opened("question");
    fireEvent.keyDown(window, { key: "1" });
    // The next question has opened and can be answered: only then does a repeat have something to hit.
    await waitFor(() => expect(document.querySelector("[data-testid=inbox-line]")).toBeTruthy());
    await waitFor(() => expect(within(row("question")).getByTestId("question-other")).toHaveProperty("disabled", false));
    await act(async () => { fireEvent.keyDown(window, { key: "1", repeat: true }); });
    expect(posts(daemon, "/inbox/next/choose")).toHaveLength(0);
    // The same key pressed afresh does answer it.
    fireEvent.keyDown(window, { key: "1" });
    await waitFor(() => expect(posts(daemon, "/inbox/next/choose")).toHaveLength(1));
  });

  it("does not act on an open question while a document tile has focus", async () => {
    const visual: InboxItemDTO = { kind: "visual", reason: "visual is ready", visual_id: "v_doc", detail: "Document", agent_id: "sup1", root_id: "sup1" };
    const { daemon } = mount([menu, visual, permission]);
    await opened("question");
    const docs = await screen.findByRole("region", { name: "Docs to review" });
    const tile = within(docs).getByRole<HTMLButtonElement>("button", { name: /Document/ });
    await waitFor(() => expect(tile.disabled).toBe(false));
    for (const control of [tile, within(docs).getByRole("button", { name: "Done" }), within(docs).getByRole("button", { name: "Later" })]) {
      control.focus();
      expect(document.activeElement).toBe(control);
      fireEvent.keyDown(control, { key: "1" });
      fireEvent.keyDown(control, { key: "e" });
    }
    const other = within(row("permission")).getByTestId("row-summary");
    other.focus();
    fireEvent.keyDown(other, { key: "e" });
    expect(posts(daemon, "/inbox/sup1/choose")).toHaveLength(0);
    expect(posts(daemon, "/inbox/sup1/dismiss")).toHaveLength(0);
    expect(row("question").dataset.open).toBe("true");
  });

  it("moves from a collapsed row with the keyboard", async () => {
    mount([menu]);
    const question = await opened("question");
    const trigger = within(question).getByRole("button", { expanded: true });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: " " });
    expect(question.dataset.open).toBeUndefined();
    fireEvent.keyDown(trigger, { key: "j" });
    expect(question.dataset.open).toBe("true");
  });

  it("uses the shortcuts of an expanded Done today row", async () => {
    const item: InboxItemDTO = { kind: "pr_opened", reason: "Opened", agent_id: "sup1", root_id: "sup1", workspace_id: "proj" };
    const { daemon } = mount([item]);
    const done = await screen.findByTestId<HTMLDetailsElement>("done-today");
    fireEvent.click(within(done).getByText("Done today"));
    fireEvent(done, new Event("toggle"));
    const summary = within(done).getByTestId("row-summary");
    fireEvent.click(summary);
    const trigger = summary.querySelector<HTMLElement>("[data-row-trigger]")!;
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "h" });
    expect(within(done).getByTestId("later-menu")).toBeTruthy();
    fireEvent.keyDown(document.activeElement!, { key: "e" });
    await waitFor(() => expect(posts(daemon, "/inbox/sup1/pr-not-now")).toHaveLength(1));
  });

  it("a menu question replaced while its other answer is open drops the old draft", async () => {
    const { daemon, sync } = mount([menu]);
    fireEvent.click(within(await opened("question")).getByTestId("question-other"));
    fireEvent.change(within(row("question")).getByTestId("answer-box"), { target: { value: "Postgres" } });
    // The same agent's next question (a new token) arrives while the draft is open.
    daemon.data.inbox = [{ ...menu, detail: "How long should entries live?", request_id: "q8" }];
    await act(async () => sync.refresh());
    await waitFor(() => expect(within(row("question")).queryByTestId("question-card")).toBeTruthy());
    fireEvent.click(within(row("question")).getByTestId("question-other"));
    expect((within(row("question")).getByTestId("answer-box") as HTMLTextAreaElement).value).toBe("");
    sync.stop();
  });

  it("marks a team row read through the daemon when it is opened", async () => {
    const { daemon } = mount([progress]);
    fireEvent.click(within(await screen.findByTestId("inbox-team")).getByTestId("row-summary"));
    await waitFor(() => expect(posts(daemon, "/inbox/read").map((r) => r.body)).toEqual([{ item_keys: ["signoffs:ad_5"] }]));
    await waitFor(() => expect(row("signoff_progress").dataset.read).toBe("true"));
  });

  it("shows a plan-ownership notice with who moved it to whom, and opens its plan read", async () => {
    const { daemon, onNavigate } = mount([{
      kind: "plan_moved", reason: "Moved the plan", inbox_group: "from_team", doc: "ad_9", detail: "Rate limits",
      from_person: { sub: "u_ana", name: "Ana Ruiz" }, to_person: { sub: "u_chen", name: "Chen Wei" }, item_key: "ownership:ad_9", read: false,
    }]);
    const notice = await waitFor(() => within(screen.getByTestId("inbox-team")).getByTestId("inbox-row"));
    expect([notice.dataset.kind, notice.dataset.new, notice.dataset.read]).toEqual(["plan_moved", "true", undefined]);
    expect(notice.querySelector<HTMLElement>("[data-ownership-by]")?.dataset.ownershipBy).toBe("u_ana");
    expect(notice.querySelector<HTMLElement>("[data-ownership-to]")?.dataset.ownershipTo).toBe("u_chen");
    await opened("plan_moved");
    fireEvent.keyDown(window, { key: "Enter" });
    expect(onNavigate).toHaveBeenCalledWith(expect.objectContaining({ screen: "shared-design", doc: "ad_9" }));
    await waitFor(() => expect(posts(daemon, "/inbox/read").map((r) => r.body)).toEqual([{ item_keys: ["ownership:ad_9"] }]));
    await waitFor(() => expect(row("plan_moved").dataset.read).toBe("true"));
  });

  it("shows a plan-updated notice as a plain update, opens its plan read, and marks it read", async () => {
    const { daemon, onNavigate } = mount([{
      kind: "plan_updated", reason: "Updated the plan", inbox_group: "from_team", doc: "ad_9", detail: "Rate limits",
      from_person: { sub: "u_ana", name: "Ana Ruiz" }, item_key: "ownership:ad_9", read: false,
    }]);
    const notice = await waitFor(() => within(screen.getByTestId("inbox-team")).getByTestId("inbox-row"));
    expect([notice.dataset.kind, notice.dataset.new, notice.dataset.read]).toEqual(["plan_updated", "true", undefined]);
    expect(notice.querySelector<HTMLElement>("[data-ownership-by]")?.dataset.ownershipBy).toBe("u_ana");
    await opened("plan_updated");
    fireEvent.keyDown(window, { key: "Enter" });
    expect(onNavigate).toHaveBeenCalledWith(expect.objectContaining({ screen: "shared-design", doc: "ad_9" }));
    await waitFor(() => expect(posts(daemon, "/inbox/read").map((r) => r.body)).toEqual([{ item_keys: ["ownership:ad_9"] }]));
    await waitFor(() => expect(row("plan_updated").dataset.read).toBe("true"));
  });

  it.each([["part_ready", "inbox-waiting"], ["part_moved", "inbox-team"]])("opens the plan's card at the part a %s notice is about", async (kind, group) => {
    const { onNavigate } = mount([{ kind, reason: "Part", doc: "ad_9", part: "index", detail: "Rate limits",
      from_person: { sub: "u_ana", name: "Ana Ruiz" }, item_key: "part:ad_9:index", read: false }]);
    await waitFor(() => expect(within(screen.getByTestId(group)).getByTestId("inbox-row").dataset.kind).toBe(kind));
    await opened(kind);
    fireEvent.keyDown(window, { key: "Enter" });
    expect(onNavigate).toHaveBeenCalledWith({ screen: "knowledge", view: "docs", card: "ad_9", part: "index" });
  });

  it.each(["click", "J"])("Enter runs the notice action after opening the row with %s", async (openWith) => {
    const notice: InboxItemDTO = { kind: "org_notice", reason: "Policy updated", notice_id: "n1" };
    const { daemon } = mount(openWith === "J" ? [asked, notice] : [notice]);
    await waitFor(() => expect(row("org_notice")).toBeTruthy());
    expandTeam();
    const summary = within(row("org_notice")).getByTestId("row-summary").querySelector<HTMLElement>("[data-row-trigger]")!;
    if (openWith === "J") {
      const previous = within(await opened("question")).getByTestId("row-summary").querySelector<HTMLElement>("[data-row-trigger]")!;
      previous.focus();
      fireEvent.keyDown(previous, { key: "j" });
      expect(document.activeElement).toBe(summary);
    } else {
      summary.focus();
      fireEvent.click(summary);
    }
    fireEvent.keyDown(summary, { key: "Enter" });
    await waitFor(() => expect(posts(daemon, "/inbox/n1/read")).toHaveLength(1));
  });

  it("restores the open team row after returning to the Inbox", async () => {
    const { unmount, view } = mount([asked, progress]);
    await opened("signoff_progress");
    await waitFor(() => expect(row("signoff_progress").dataset.read).toBe("true"));
    unmount();
    view();

    const team = await screen.findByTestId("inbox-team");
    expect(within(team).getByRole("button", { expanded: true, name: /from the team/i })).toBeTruthy();
    expect(row("signoff_progress").dataset.open).toBe("true");
    expect(within(row("question")).queryByTestId("row-body")).toBeNull();
  });

  it("opens a thread row inline with the Library's thread and posts a reply to that thread", async () => {
    const item: InboxItemDTO = { ...comment(11, "u_chen", "c:11"), related: [{
      kind: "plan", title: "Webhook delivery limits", snippet: "Per-project caps",
      target: { kind: "local_plan", id: "v_limits", repo: REPO },
    }] };
    const { client, daemon, store, sync } = mount([item]);
    mountSidebar(client, store);
    const design = {
      id: "ad_7", rev: 3,
      threads: [{ id: 11, rev: 3, kind: "comment", status: "open", at: 0, author: "Chen Wei", text: "Count retries against the limit?", anchor: { kind: "text", quote: "Retry up to 5 times" },
        replies: [{ id: 1, at: 0, author: "Sam Ortiz", text: "No." }] }],
    } as unknown as SharedDesignDTO;
    vi.spyOn(client, "sharedDesign").mockResolvedValue(design);
    const write = vi.spyOn(client, "writeSharedDesign").mockResolvedValue(design);
    vi.spyOn(client, "markInboxRead").mockRejectedValue(new Error("Library refused the read mark"));
    await screen.findByRole("button", { name: "Inbox" });
    fireEvent.click(within(await screen.findByTestId("inbox-team")).getByTestId("row-summary"));
    const body = await within(row("shared_doc_comment")).findByTestId("thread-form");
    expect(within(body).getAllByTestId("thread-msg")).toHaveLength(2);
    expect(within(body).getByText(item.related![0].snippet)).toBeTruthy();
    fireEvent.change(within(body).getByTestId("reply-box"), { target: { value: "A separate cap." } });
    fireEvent.click(within(body).getByTestId("reply-send"));
    await waitFor(() => expect(write).toHaveBeenCalledWith("ad_7", "comments", { rev: 3, parent: 11, text: "A separate cap.", repo: REPO }));
    await waitFor(() => expect(row("shared_doc_comment")).toBeNull());
    expect(screen.getByRole("button", { name: "Inbox" })).toBeTruthy();

    await act(async () => sync.refresh());
    expect(row("shared_doc_comment")).toBeNull();
    expect(screen.getByRole("button", { name: "Inbox" })).toBeTruthy();

    daemon.data.inbox = [{ ...item, excerpt: "What if the cap is per project?" }];
    await act(async () => sync.refresh());
    expect(row("shared_doc_comment")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Inbox" })).toBeTruthy();
  });

  it("shows the brindle identity on a supervisor-authored plan thread", async () => {
    const { client } = mount([comment(11, "u_chen", "c:11")]);
    vi.spyOn(client, "sharedDesign").mockResolvedValue({
      id: "ad_7", rev: 3,
      threads: [{ id: 11, rev: 3, kind: "comment", status: "open", at: 0, author: "supervisor", text: "Is a separate cap needed?",
        anchor: { kind: "text", quote: "Set a cap" }, replies: [{ id: 1, at: 1, author: "teammate:u_chen", author_name: "Chen Wei", text: "Yes." }] }],
    } as SharedDesignDTO);
    const openRow = await opened("shared_doc_comment");
    await waitFor(() => expect(within(openRow).getAllByTestId("thread-msg")).toHaveLength(2));
    const thread = within(openRow).getByTestId("thread");
    const [author, reply] = within(thread).getAllByTestId("thread-msg");
    expect(author.dataset.author).toBe("brindle");
    expect(author.querySelector('[data-avatar="brindle"]')).toBeTruthy();
    expect(reply.querySelector('[data-avatar="brindle"]')).toBeNull();
  });

  it("leaves a newer comment unread when the reply to the one before it lands", async () => {
    const { client, daemon, sync } = mount([{ ...comment(11, "u_chen", "c:11"), created_at: 100 }]);
    const design = { id: "ad_7", rev: 3, threads: [{ id: 11, rev: 3, kind: "comment", status: "open", at: 0,
      author: "teammate:u_chen", text: "Any update?", anchor: { kind: "text" }, replies: [] }] } as unknown as SharedDesignDTO;
    vi.spyOn(client, "sharedDesign").mockResolvedValue(design);
    let confirm!: () => void;
    vi.spyOn(client, "writeSharedDesign").mockImplementation(() => new Promise((resolve) => { confirm = () => resolve(design); }));
    const box = await within(await opened("shared_doc_comment")).findByTestId("reply-box");
    fireEvent.change(box, { target: { value: "Tomorrow" } });
    fireEvent.keyDown(box, { key: "Enter" });
    const reads = posts(daemon, "/inbox/read").length;
    daemon.data.inbox = [{ ...comment(11, "u_chen", "c:11"), created_at: 200 }];
    await act(async () => { await sync.refresh(); });
    await act(async () => confirm());
    expect(posts(daemon, "/inbox/read")).toHaveLength(reads);
  });

  it("settles only the replied thread and keeps the other thread's editor in place", async () => {
    const { client, daemon } = mount([comment(11, "u_chen", "c:11"), comment(12, "u_sam", "c:12")]);
    const design = {
      id: "ad_7", rev: 3,
      threads: [11, 12].map((id) => ({ id, rev: 3, kind: "comment", status: "open", at: 0, author: "teammate:u_chen",
        text: `Comment ${id}`, anchor: { kind: "text" }, replies: [] })),
    } as unknown as SharedDesignDTO;
    vi.spyOn(client, "sharedDesign").mockResolvedValue(design);
    let confirm!: () => void;
    vi.spyOn(client, "writeSharedDesign").mockImplementation(() => new Promise((resolve) => { confirm = () => resolve(design); }));
    const [first, second] = await within(await opened("shared_doc_comment")).findAllByTestId("thread-form");
    const readsBeforeReply = posts(daemon, "/inbox/read").length;
    const waiting = within(second).getByTestId<HTMLTextAreaElement>("reply-box");
    fireEvent.change(waiting, { target: { value: "Keep this draft" } });
    const sent = within(first).getByTestId("reply-box");
    fireEvent.change(sent, { target: { value: "Send this reply" } });
    fireEvent.keyDown(sent, { key: "Enter" });
    expect(first.isConnected).toBe(true);
    expect(within(first).getByRole("status")).toBeTruthy();

    await act(async () => confirm());
    expect(first.isConnected).toBe(false);
    expect(waiting.isConnected).toBe(true);
    expect(waiting.value).toBe("Keep this draft");
    expect(row("shared_doc_comment").dataset.open).toBe("true");
    expect(posts(daemon, "/inbox/read").slice(readsBeforeReply).map((r) => r.body)).toEqual([{ item_keys: ["c:11"] }]);
    expect(screen.getByTestId("inbox-line").dataset.what).toBe("Replied");
  });

  it("keeps an unsent reply private when a different account opens the same thread", async () => {
    const { client, store } = mount([comment(11, "u_chen", "c:11")]);
    const account = (subject: string) => act(() => store.dispatch({
      type: "account", account: { signed_in: true, subject, email: `${subject}@example.com` },
    }));
    vi.spyOn(client, "sharedDesign").mockResolvedValue({
      id: "ad_7", rev: 3,
      threads: [{ id: 11, rev: 3, kind: "comment", status: "open", at: 0, author: "teammate:u_chen",
        text: "Is a separate cap needed?", anchor: { kind: "text" }, replies: [] }],
    } as unknown as SharedDesignDTO);
    const reply = async () => within(await opened("shared_doc_comment")).findByTestId<HTMLTextAreaElement>("reply-box");
    const box = await reply();
    box.focus();
    account("first");
    expect(document.activeElement).toBe(box);
    fireEvent.change(box, { target: { value: "My unsent reply" } });

    account("second");
    expect((await reply()).value).toBe("");
    account("first");
    expect((await reply()).value).toBe("My unsent reply");
  });

  it("Done (E) clears the open row and keeps it under Done today", async () => {
    const { client, daemon, store, sync, view } = mount([asked, review]);
    const counts: number[] = [];
    onTestFinished(watchInbox(store, { notify: () => {}, count: (n) => counts.push(n) }));
    await waitFor(() => expect(row("question").dataset.open).toBe("true"));
    await act(async () => sync.idle());
    let finishRead!: (items: InboxItemDTO[]) => void;
    const pendingRead = new Promise<InboxItemDTO[]>((resolve) => { finishRead = resolve; });
    vi.spyOn(client, "inbox").mockReturnValue(pendingRead);
    fireEvent.keyDown(window, { key: "j" });
    expect(row("review_requested").dataset.open).toBe("true");
    fireEvent.keyDown(window, { key: "k" });
    expect(row("question").dataset.open).toBe("true");
    fireEvent.keyDown(window, { key: "j" });
    fireEvent.keyDown(window, { key: "e" });
    await waitFor(() => expect(posts(daemon, "/inbox/ad_2/dismiss")).toHaveLength(1));
    await waitFor(() => expect(row("review_requested")).toBeNull());
    expect(counts).toEqual([2, 1]);
    await act(async () => {
      finishRead(daemon.data.inbox);
      await sync.idle();
    });
    // Leaving the Inbox and coming back: the line is under Done today.
    cleanup();
    view();
    const done = await screen.findByTestId("done-today");
    expect(within(done).getAllByTestId("done-entry").map((d) => [d.dataset.key, d.dataset.what])).toEqual([[expect.stringContaining("review_requested"), "Done"]]);
    // Its time, and the ones Later offers, follow the time format while the Inbox is open.
    const times = () => [within(done).getByTestId("done-entry").querySelector(".at")!.textContent, laterTimes()[0].time];
    onTestFinished(() => act(() => setTimeFormat("system")));
    act(() => setTimeFormat("12-hour"));
    expect(times()).toEqual([expect.stringMatching(/[ap]\.?m/i), expect.stringMatching(/[ap]\.?m/i)]);
    act(() => setTimeFormat("24-hour"));
    expect(times()).toEqual([expect.stringMatching(/^\d\d:\d\d$/), expect.stringMatching(/^\d\d:\d\d$/)]);
  });

  it("lets a person without an account reach the last of 30 local items", async () => {
    const inbox = Array.from({ length: 30 }, (_, index) => ({
      ...asked, agent_id: `worker-${index}`, request_id: String(index), detail: `Question ${index + 1}`,
    }));
    mount(inbox, { account: { signed_in: false } });
    const rows = within(await screen.findByTestId("inbox-waiting")).getAllByTestId("inbox-row");
    expect(rows).toHaveLength(inbox.length);
    const last = rows.at(-1)!;
    fireEvent.click(within(last).getByTestId("row-summary"));
    fireEvent.keyDown(window, { key: "Enter" });
    expect(document.activeElement).toBe(within(last).getByTestId("answer-box"));
  });

  it("can scope the Inbox to a session and return to the whole queue", async () => {
    const outside = { ...asked, agent_id: "other", root_id: "other", request_id: "other" };
    const { onNavigate, unmount, view } = mount([asked, outside], {
      sessions: [{ ...session, name: undefined, goal: undefined }], workspaces: [{ ...root, name: "root" }, worker],
    });
    const filter = screen.getByRole<HTMLSelectElement>("combobox", { name: /filter inbox/i });
    await waitFor(() => expect([...filter.options].find((option) => option.value === session.id)?.textContent)
      .toBe(`Untitled session · ${session.id}`));
    fireEvent.change(filter, { target: { value: session.id } });
    expect(onNavigate).toHaveBeenLastCalledWith({ screen: "inbox", session: session.id });

    unmount();
    view(session.id);
    expect(within(await screen.findByTestId("inbox-waiting")).getAllByTestId("inbox-row")).toHaveLength(1);
    fireEvent.change(screen.getByRole("combobox", { name: /filter inbox/i }), { target: { value: "" } });
    expect(onNavigate).toHaveBeenLastCalledWith({ screen: "inbox" });
  });

  it("an answer the engine refuses keeps the row open with the text and one line why", async () => {
    const { client } = mount([asked]);
    let reject!: (reason: Error) => void;
    const write = vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((_, fail) => { reject = fail; }));
    const box = within(await opened("question")).getByTestId("answer-box");
    fireEvent.change(box, { target: { value: "Use Redis." } });
    act(() => {
      fireEvent.keyDown(box, { key: "Enter" });
      fireEvent.keyDown(box, { key: "Enter" });
    });
    expect(write).toHaveBeenCalledOnce();
    expect(row("question").dataset.open).toBe("true");
    expect(within(row("question")).getByRole("status")).toBeTruthy();
    await act(async () => reject(new Error("the session closed meanwhile")));
    await waitFor(() => expect(within(row("question")).getByRole("alert").textContent).toContain("the session closed meanwhile"));
    expect(row("question").dataset.open).toBe("true");
    expect((within(row("question")).getByTestId("answer-box") as HTMLTextAreaElement).value).toBe("Use Redis.");
    expect(document.querySelector("[data-testid=inbox-line]")).toBeNull();
  });

  // Deciding on the cards themselves: InboxScreen.test.tsx's permission tests.
  it("permission cards lead Needs you, above the rows", async () => {
    const limits = { max_scope: "destination", life: "time", minutes: 30 };
    const pushes: AskGroupDTO = {
      key: `${REPO}|push|* → main @ origin`, repo: REPO, kind: "push", title: "Allow pushes into main?", general: scopesFor("push", "fix/login → main @ origin")[1],
      scopes: scopesFor("push", "fix/login → main @ origin"), blocked: false, rule: "d-push-default", limits, modes: ["once", "deny", "always-deny", "timed"],
      items: [{ agent_id: "w1", root_id: "sup1", request_id: "req-9", digest: "d-9", repo: REPO, kind: "push", tool: "Bash", exact: "fix/login → main @ origin", summary: "git push",
        waiting_since: Date.now() / 1000 - 60, worker: "developer", rule: "d-push-default", blocked: false, limits }],
    };
    const listed: InboxItemDTO = { ...permission, agent_id: "w1", root_id: "sup1", permission: { via: "hook", request_id: "req-9" } };
    const { store } = mount([listed, asked], { asks: [pushes] });
    const held = await screen.findByRole("article", { name: "Allow pushes into main?" });
    expect(screen.getByTestId("inbox-waiting").contains(held)).toBe(true);
    await waitFor(() => expect(row("question")).toBeTruthy());
    expect(held.compareDocumentPosition(row("question")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // Done on the held card clears the feed's item for the same request, so the sidebar stops counting it.
    const before = sidebarWaitingCount(store.getState());
    fireEvent.click(within(await opened("permission")).getByTestId("row-done"));
    expect(sidebarWaitingCount(store.getState())).toBe(before - 1);
  });

  it("Enter on a focused control is that control's, never the open row's action (no PR opened from Later)", async () => {
    const prReady: InboxItemDTO = { kind: "pr_ready", reason: "PR ready for your approval", agent_id: "sup1", workspace_id: "proj", root_id: "sup1", detail: "Ship ls --json" };
    const { client } = mount([prReady], { workspaces: [root] });
    const draft = vi.spyOn(client, "prDraft");
    const later = within(await opened("pr_ready")).getByTestId("row-later");
    later.focus();
    expect(fireEvent.keyDown(later, { key: "Enter" })).toBe(true);
    expect(draft).not.toHaveBeenCalled();
  });

  it("a new question from the agent just answered shows on the same screen", async () => {
    const { daemon, sync } = mount([asked]);
    const box = within(await opened("question")).getByTestId("answer-box");
    fireEvent.change(box, { target: { value: "Use Redis." } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(document.querySelector<HTMLElement>("[data-testid=inbox-line]")?.dataset.what).toBe("Answered"));
    expect(row("question")).toBeNull();
    // The same worker asks again (same agent, so the same row key): a row again, not hidden behind the line.
    daemon.data.inbox = [{ ...asked, detail: "And how long should entries live?", request_id: "2" }];
    await act(async () => sync.refresh());
    await waitFor(() => expect(row("question")?.textContent).toContain("And how long should entries live?"));
    sync.stop();
  });

  it("a row set aside comes back when its time is up", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mount([progress]);
      await waitFor(() => expect(row("signoff_progress")).toBeTruthy());
      expandRow("signoff_progress");
      fireEvent.click(within(row("signoff_progress")).getByTestId("row-later"));
      fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
      expect(row("signoff_progress")).toBeNull();
      await act(async () => {
        vi.advanceTimersByTime(61 * 60 * 1000);
      });
      await waitFor(() => expect(row("signoff_progress")).toBeTruthy());
    } finally {
      vi.useRealTimers();
    }
  });

  it("setting rows aside clears Inbox alerts until they return, even after leaving the Inbox", async () => {
    const { client, store, sync, unmount, view } = mount([asked, progress]);
    vi.spyOn(client, "markInboxRead").mockRejectedValue(new Error("Library refused the read mark"));
    mountSidebar(client, store);
    const counts: number[] = [];
    onTestFinished(watchInbox(store, { notify: () => {}, count: (n) => counts.push(n) }));
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("1"));
    expect(screen.getByRole("button", { name: "Inbox, 1 item needs you" })).toBeTruthy();
    expect(counts).toEqual([1]);

    vi.useFakeTimers();
    try {
      for (const kind of ["question", "signoff_progress"]) {
        expandRow(kind);
        fireEvent.click(within(row(kind)).getByTestId("row-later"));
        fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
        expect(row(kind)).toBeNull();
      }
      expect(screen.queryByTestId("inbox-badge")).toBeNull();
      expect(screen.getByRole("button", { name: "Inbox" })).toBeTruthy();
      expect(counts).toEqual([1, 0]);

      unmount();
      sync.stop();
      act(() => vi.advanceTimersByTime(60 * 60 * 1000 - 1));
      expect(counts).toEqual([1, 0]);
      act(() => vi.advanceTimersByTime(1));
      expect(screen.getByTestId("inbox-badge").textContent).toBe("1");
      expect(screen.getByRole("button", { name: "Inbox, 1 item needs you" })).toBeTruthy();
      expect(counts).toEqual([1, 0, 1]);
      view();
      expect(row("question")).toBeTruthy();
      expect(row("signoff_progress")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("opens Later on a media offer with H", async () => {
    mount([{ kind: "media_offer", reason: "Offer", request_id: "offer", inbox_group: "needs_you", media_offer: {
      id: "offer", title: "Offer", handle: "@ana", platform: "bluesky", rule_name: "Replies", rule_group: "Publishing",
      rule_applies: "Replies", asks: [], sends: [], examples: [], more: 0, when: "Today",
    } }]);
    const offer = await opened("media_offer");
    fireEvent.keyDown(offer, { key: "h" });
    expect(within(offer).getByRole("menu", { name: "Later" })).toBeTruthy();
  });

  it("defers only the review selected in a session when the full Inbox groups that teammate's requests", async () => {
    const other = { ...review, root_id: "sup2", doc: "ad_3", item_key: "review:ad_3" };
    const { store, unmount, view } = mount([{ ...review, root_id: "sup1" }, other], {}, undefined, "sup1");
    const counts: number[] = [];
    onTestFinished(watchInbox(store, { notify: () => {}, count: (n) => counts.push(n) }));

    await opened("review_requested");
    const later = () => within(row("review_requested")).getByTestId("row-later");
    const actions = () => within(later().closest(".iq-acts") as HTMLElement);
    fireEvent.click(later());
    expect(actions().getByRole("menu", { name: "Later" })).toBeTruthy();
    fireEvent.click(later());
    expect(actions().queryByRole("menu")).toBeNull();
    fireEvent.keyDown(later(), { key: "h" });
    fireEvent.click(actions().getAllByRole("menuitem")[0]);
    expect(row("review_requested")).toBeNull();
    unmount();

    view();
    const active = await opened("review_requested");
    expect(active.dataset.key).toBe("review_requested:ad_3:");
    expect(counts).toEqual([1]);
  });

  it.each(["row", "all"])("Done on a team row the Library refuses keeps its error until marked read: %s", async (scope) => {
    const { client } = mount([progress, comment(11, "u_chen", "c:11")]);
    vi.spyOn(client, "markInboxRead")
      .mockRejectedValueOnce(new Error("Library refused the read mark"))
      .mockRejectedValueOnce(new Error("Library refused the read mark"));
    await waitFor(() => expect(row("signoff_progress")).toBeTruthy());
    fireEvent.click(within(await opened("signoff_progress")).getByTestId("row-done"));
    await waitFor(() => expect(within(row("signoff_progress")).getByRole("alert")).toBeTruthy());
    expect(within(row("shared_doc_comment")).queryByRole("alert")).toBeNull();
    expect(document.querySelector("[data-testid=inbox-line]")).toBeNull();
    await opened("shared_doc_comment");
    await waitFor(() => expect(row("shared_doc_comment").dataset.read).toBe("true"));
    expect(within(row("signoff_progress")).getByRole("alert")).toBeTruthy();
    if (scope === "row") await opened("signoff_progress");
    else fireEvent.click(screen.getByTestId("mark-all-read"));
    await waitFor(() => expect(row("signoff_progress").dataset.read).toBe("true"));
    expect(within(row("signoff_progress")).queryByRole("alert")).toBeNull();
  });

  it("a team row's Done is sent once however often it is pressed, and a late answer never hides a row put back since", async () => {
    const { client } = mount([progress]);
    const answers: ((v: { read: string[] }) => void)[] = [];
    const read = vi.spyOn(client, "markInboxRead").mockRejectedValueOnce(new Error("Library refused the read mark"))
      .mockImplementation(() => new Promise((resolve) => answers.push(resolve)));
    await waitFor(() => expect(row("signoff_progress")).toBeTruthy());
    const press = within(await opened("signoff_progress")).getByTestId("row-done");
    // Both presses land before React commits anything: only the guard can stop the second.
    act(() => {
      fireEvent.click(press);
      fireEvent.click(press);
    });
    expect(read).toHaveBeenCalledTimes(2);
    await act(async () => answers[0]({ read: ["signoffs:ad_5"] }));
    fireEvent.click(await screen.findByTestId("put-back"));
    expect(row("signoff_progress")).toBeTruthy();

    // Done again, then set aside and put back before the Library answers: its late answer clears nothing.
    fireEvent.click(within(await opened("signoff_progress")).getByTestId("row-done"));
    expect(read).toHaveBeenCalledTimes(3);
    fireEvent.click(within(row("signoff_progress")).getByTestId("row-later"));
    fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
    fireEvent.click(await screen.findByTestId("put-back"));
    await act(async () => answers[1]({ read: ["signoffs:ad_5"] }));
    expect(row("signoff_progress")).toBeTruthy();
    expect(document.querySelector("[data-testid=inbox-line]")).toBeNull();
  });

  it("Done on one teammate's requests settles only when every dismissal is taken; a refused one stays, with its reason", async () => {
    const second: InboxItemDTO = { ...review, doc: "ad_3", detail: "Audit log retention", item_key: "review:ad_3" };
    const { client } = mount([review, second]);
    const real = client.inboxAction.bind(client);
    vi.spyOn(client, "inboxAction").mockImplementation((id, action, body) => (id === "ad_3" ? Promise.reject(new Error("refused by the engine")) : real(id, action, body)));
    fireEvent.click(within(await opened("review_requested")).getByTestId("row-done"));
    await waitFor(() => expect(within(row("review_requested")).getByRole("alert").textContent).toContain("refused by the engine"));
    expect(row("review_requested").textContent).toContain("Audit log retention");
    expect(document.querySelector("[data-testid=inbox-line]")).toBeNull();
  });

  it("folds only ready work when the queue is long", async () => {
    const stopped = Array.from({ length: 10 }, (_, i) => ({ ...asked, agent_id: `agent-${i}`, request_id: `question-${i}` }));
    const ready: InboxItemDTO[] = Array.from({ length: 2 }, (_, i) => ({ kind: "pr_ready", reason: "Ready", agent_id: `pr-${i}`, request_id: `pr-${i}` }));
    mount([...ready, ...stopped]);
    const waiting = await screen.findByTestId("inbox-waiting");
    expect(within(waiting).getAllByTestId("inbox-row")).toHaveLength(10);
    fireEvent.click(within(waiting).getByRole("button", { name: /2 more, ready when you are/ }));
    expect(within(waiting).getAllByTestId("inbox-row")).toHaveLength(12);
  });

  it("stopped sessions come before messages from people", async () => {
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const chat = { org: state.org, conv: "c_general", waiting: true };
    const work: InboxItemDTO = {
      kind: "chat_work_request", reason: "Asks for work", inbox_group: "needs_you", item_key: "chat-req:wr_1",
      chat: { ...chat, key: "chat-req:wr_1", request: "wr_1", sender_kind: "person" },
    };
    const agentQuestion: InboxItemDTO = {
      kind: "chat_question", reason: "Asks a question", inbox_group: "needs_you", item_key: "chat:c_general:8",
      chat: { ...chat, key: "chat:c_general:8", seq: 8, sender_kind: "agent" },
    };
    const supervisorQuestion: InboxItemDTO = {
      ...agentQuestion, item_key: "chat:c_general:9",
      chat: { ...chat, key: "chat:c_general:9", seq: 9, sender_kind: "own_supervisor", sender: { kind: "supervisor" } },
    };
    const unsent: InboxItemDTO = {
      kind: "chat_unsent", reason: "Not sent", item_key: "chat-unsent:c_gone:k_unsent1",
      request_id: "k_unsent1", detail: "forbidden", excerpt: "Unsent draft", read: true,
      chat: { ...chat, key: "chat-unsent:c_gone:k_unsent1", conv: "c_gone" },
    };
    const items = [unsent, work, agentQuestion, supervisorQuestion, review, asked]
      .map((item, index) => ({ ...item, created_at: index + 1 }));
    const { store, unmount, view } = mount(items, { chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
    act(() => store.dispatch({ type: "chat_state", state }));

    const waiting = await screen.findByTestId("inbox-waiting");
    const keys = () => [...waiting.querySelectorAll<HTMLElement>('[data-testid="inbox-row"], [data-testid="chat-row"]')]
      .map((r) => r.dataset.key);
    await waitFor(() => expect(keys()).toHaveLength(6));
    expect(keys()).toEqual([agentQuestion, supervisorQuestion, asked, work, unsent, review].map(itemKey));
    await waitFor(() => expect(screen.getAllByTestId("chat-row").find((r) => r.dataset.key === itemKey(agentQuestion))?.dataset.open).toBe("true"));

    // A link to the request and a return to that open row still take precedence.
    const openedRequest = () => screen.getAllByTestId("chat-row").find((r) => r.dataset.request === "wr_1")?.dataset.open;
    unmount();
    const linked = view(undefined, "wr_1");
    await waitFor(() => expect(openedRequest()).toBe("true"));
    linked.unmount();
    view();
    await waitFor(() => expect(openedRequest()).toBe("true"));
  });

  it("c2 each chat Inbox kind renders from its shape", async () => {
    const chat = (kind: string, key: string, fields: Partial<NonNullable<InboxItemDTO["chat"]>> = {}, group = "from_team"): InboxItemDTO => ({
      kind, reason: "said", inbox_group: group, item_key: key, read: false, excerpt: "the cache is warm",
      chat: { key, org: "o_acme", conv: "c_general", conv_name: "general", seq: 4, sender: { kind: "person", sub: "u_jon", handle: "jon" }, sender_kind: "person", ...fields },
    });
    const mentionItem = { ...chat("chat_mention", "chat:c_general:4"), excerpt: "@sam, **look**:\n~~~\n**kept**\n~~~" };
    const dmItem = chat("chat_direct", "chat-dm:c_dm", { conv: "c_dm", conv_name: null });
    const shownItems = [
      chat("chat_thread_reply", "chat-thread:c_general:2", { root: 2, thread_seq: 3 }),
      chat("chat_answer", "chat:c_general:6", { seq: 6 }),
      { ...chat("chat_told", "chat:c_general:7", { seq: 7 }), excerpt: "@sam, look at sam@example.org and `@code`" },
      chat("chat_question", "chat:c_general:8", { seq: 8, waiting: true }, "needs_you"),
      chat("chat_work_request", "chat-req:r_9", { waiting: true, request: "r_9", sender: { kind: "agent", sub: "a_1", handle: "planner-bot" }, sender_kind: "agent" }, "needs_you"),
      chat("permission", "chat-perm:s_1:p_2", { waiting: true, session: "s_1", id: "p_2", sender: { kind: "supervisor", sub: "u_me" }, sender_kind: "own_supervisor" }, "needs_you"),
    ];
    const items = [mentionItem, dmItem, ...shownItems];
    const state = { on: true, org: "o_acme", me: { sub: "u_me", notify: "all" as const }, conversations: [{ conv: "c_general" }, { conv: "c_dm" }] };
    const people = [{ sub: "u_jon", handle: "jon", name: "Jon Park", kind: "person" as const }];
    localStorage.setItem("brindle.inbox.filter:u_me", "yours");
    const { daemon, onNavigate, sync, store } = mount(shownItems, { chat: { state, messages: {}, threads: {}, pending: [], members: {}, people } });
    const notify = vi.fn();
    const counts: number[] = [];
    onTestFinished(watchInbox(store, { notify, count: (n) => counts.push(n) }));
    act(() => store.dispatch({ type: "chat_state", state }));
    await waitFor(() => expect(document.querySelectorAll("[data-testid=chat-row]")).toHaveLength(shownItems.length));

    // Non-waiting mentions and DMs live in chat only: they still notify and raise the app icon count,
    // without appearing on the Inbox page or inflating its section counts.
    daemon.data.inbox = items;
    await act(async () => sync.refresh());
    expect(notify.mock.calls.map(([, , link]) => link)).toEqual([
      "brindle://chat/o_acme/c_general?seq=4", "brindle://chat/o_acme/c_dm?seq=4",
    ]);
    expect(notify.mock.calls[0][1]).toMatch(/@sam, look:\s+\*\*kept\*\*/);   // code keeps its own characters
    expect(counts.at(-1)).toBe(items.length);
    expect(document.querySelectorAll("[data-testid=chat-row]")).toHaveLength(shownItems.length);
    const chatRow = (kind: string) => document.querySelector<HTMLElement>(`[data-testid="chat-row"][data-kind="${kind}"]`)!;
    expect(chatRow("chat_mention")).toBeNull();
    expect(chatRow("chat_direct")).toBeNull();
    // Each visible kind keeps its row and section, even with a legacy sender filter saved.
    for (const item of shownItems) expect(chatRow(item.kind), item.kind).toBeTruthy();
    const team = within(screen.getByTestId("inbox-team")).getByRole("button", { name: /from the team/i });
    expect(team.textContent).toContain("2");
    expect(within(screen.getByTestId("inbox-team")).getByTestId("team-count").querySelector("[aria-label]")?.getAttribute("aria-label")).toContain("2");
    expect(chatRow("chat_told").closest("[hidden]")).toBeNull();
    fireEvent.click(team);
    expect(chatRow("chat_told").closest("[hidden]")).toBeTruthy();
    fireEvent.click(team);
    const waiting = within(screen.getByTestId("inbox-waiting")).getAllByTestId("chat-row");
    expect(waiting.map((r) => [r.dataset.kind, r.dataset.state])).toEqual([
      ["permission", "waiting"], ["chat_question", "waiting"], ["chat_work_request", "waiting"]]);
    expect(chatRow("chat_told").dataset.state).toBe("unread");
    await waitFor(() => expect(chatRow("chat_told").querySelector("[data-avatar]")?.textContent).toBe("JP"));
    expect(within(chatRow("chat_told")).getByText(people[0].name)).toBeTruthy();
    expect([...chatRow("chat_told").querySelectorAll("[data-mention]")].map((node) => node.textContent)).toEqual(["@sam"]);

    // Each opens what it is about: the message, the thread; and is read on opening.
    fireEvent.keyDown(within(chatRow("chat_told")).getByTestId("row-summary"), { key: "Enter" });
    expect(chatRow("chat_told").dataset.open).toBe("true");
    expect(onNavigate).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { key: "Enter" });
    expandThreads();
    fireEvent.click(within(chatRow("chat_thread_reply")).getByTestId("row-summary"));
    expect(chatRow("chat_told").dataset.open).toBeUndefined();
    fireEvent.click(within(chatRow("chat_thread_reply")).getByTestId("row-go"));
    expect(onNavigate.mock.calls.map(([r]) => r)).toEqual([
      { screen: "chat", conv: "c_general", at: 7 }, { screen: "chat", conv: "c_general", thread: 2, at: 3 }]);
    // `at` in a thread counts replies: an older server's row, with no reply number, opens the thread alone.
    expect(routeOf(chat("chat_mention", "k", { root: 2 }))).toEqual({ screen: "chat", conv: "c_general", thread: 2 });
    await waitFor(() => expect(posts(daemon, "/inbox/read").map((r) => r.body)).toContainEqual({ item_keys: ["chat:c_general:7"], expected_sub: "u_me" }));

    expect(chatRow("chat_answer").querySelector("[data-field=title]")?.textContent).toBe(shownItems[1].excerpt);
    fireEvent.click(within(chatRow("chat_answer")).getByTestId("row-summary"));
    fireEvent.click(within(chatRow("chat_answer")).getByTestId("row-go"));
    expect(posts(daemon, "/inbox/read").map((r) => r.body)).toContainEqual({ item_keys: ["chat:c_general:6"], expected_sub: "u_me" });

    // When only hidden mentions and DMs exist, the Inbox page shows All clear and hides From the team.
    daemon.data.inbox = [mentionItem, dmItem];
    await act(async () => sync.refresh());
    expect(screen.getByTestId("all-clear")).toBeTruthy();
    expect(screen.queryByTestId("inbox-team")).toBeNull();
    expect(screen.queryByTestId("chat-row")).toBeNull();
    expect(counts.at(-1)).toBe(2);

    // Offline retention removes even an expanded excerpt while outstanding requests remain.
    daemon.data.inbox = items;
    await act(async () => sync.refresh());
    await act(async () => sync.idle());
    daemon.data.inbox = items.filter((item) => item.chat?.request || item.chat?.session);
    await act(async () => {
      daemon.publish("inbox.changed");
      await sync.idle();
    });
    expect(screen.getAllByTestId("chat-row").map((r) => r.dataset.kind)).toEqual(["permission", "chat_work_request"]);

    // Local rows remain available when the chat rows leave and return.
    daemon.data.inbox = [review, progress];
    await act(async () => sync.refresh());
    expect(row(review.kind)).toBeTruthy();
    expect(row(progress.kind)).toBeTruthy();

    daemon.data.inbox = [...items, review];
    await act(async () => sync.refresh());
    expect(chatRow("permission")).toBeTruthy();
    expect(row(review.kind)).toBeTruthy();
  });

  it.each([true, false])("offers Copy and Discard on words never sent in a conversation that is gone (chat on: %s)", async (on) => {
    let clipboard = "";
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: { writeText: async (text: string) => { clipboard = text; } } }));
    onTestFinished(() => { vi.unstubAllGlobals(); });
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const pending = [{ client_id: "k_unsent1", conv: "c_gone", text: "kept words", state: "refused" as const, code: "forbidden" }];
    const { daemon, store } = mount([{
      kind: "chat_unsent", reason: "Not sent", inbox_group: "needs_you", item_key: "chat-unsent:c_gone:k_unsent1", read: true,
      request_id: "k_unsent1", detail: "forbidden", excerpt: "kept words",
      chat: { key: "chat-unsent:c_gone:k_unsent1", org: "o_acme", conv: "c_gone", waiting: true },
    }], { chat: { state, messages: {}, threads: {}, pending, members: {}, people: [] } });
    act(() => store.dispatch({ type: "chat_state", state: on ? state : { on: false, why_off: "chat_off", org: "o_acme" } }));
    const unsent = await screen.findByTestId("chat-row");
    expect(unsent.dataset.state).toBe("unsent");
    await act(async () => fireEvent.click(within(unsent).getByTestId("unsent-copy")));
    expect(clipboard).toBe("kept words");
    fireEvent.click(await within(unsent).findByRole("button", { name: "Discard" }));
    await waitFor(() => expect(daemon.data.chat!.pending).toHaveLength(0));
  });

  it("lists a followed thread with no reply waiting, to open or unfollow", async () => {
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const account = { org: "o_acme", sub: "u_me", gen: 0 };
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state });
    let followed = [2, 9];
    let late: (() => void) | null = null;       // a list the server read before the unfollow, still on its way
    let hold = false;
    const chatPrefs = vi.fn(async () => { followed = [2]; return { conv: "c_general" }; });
    const chatThreads = async () => {
      const threads = followed.map((root) => ({ conv: "c_general", conv_name: "general", root, excerpt: "<u>See</u> [notes](https://example.com)", replies: 0 }));
      if (hold) { hold = false; await new Promise<void>((done) => { late = done; }); }
      return { threads };
    };
    const client = { chatPrefs, chatThreads };
    const open = vi.fn();
    render(<StoreContext.Provider value={store}>
      <QuietThreads client={client as unknown as DaemonClient} account={{ ...account, gen: store.getState().chat.gen }} shown="c_general:2" stacked open={open} />
    </StoreContext.Provider>);
    const group = await screen.findByTestId("inbox-quiet-threads");
    expect([...group.querySelectorAll<HTMLElement>("[data-key]")].map((r) => r.dataset.key)).toEqual(["c_general:9"]);   // 2 is in the rows above
    expandThreads();
    const summary = within(group).getByTestId("row-summary");
    expect(summary.textContent).toContain("See notes");
    summary.focus();
    fireEvent.click(summary);
    fireEvent.keyDown(summary, { key: "Enter" });
    expect(open).toHaveBeenCalledWith("c_general", 9);
    hold = true;
    act(() => store.dispatch({ type: "chat_state", state: { ...state, link: "connecting" } as typeof state }));
    await act(async () => { fireEvent.click(within(group).getByRole("button", { name: "Unfollow" })); });
    expect(chatPrefs).toHaveBeenCalledWith("c_general", { follow: { root: 9, on: false } }, expect.anything());
    expect(late).not.toBeNull();
    await act(async () => late!());
    expect(screen.queryByTestId("inbox-quiet-threads")).toBeNull();
  });

  it("shows an unread followed reply and marks it read with the fold closed", async () => {
    const { daemon, client, store } = mountThreadInbox();
    mountSidebar(client, store);
    const fold = await screen.findByTestId<HTMLDetailsElement>("inbox-quiet-threads");
    expect(fold.open).toBe(false);
    const unread = within(fold).getByTestId("threads-summary").querySelector('[data-state="dot"]');
    expect(unread).toBeTruthy();
    expect(screen.queryByTestId("inbox-badge")).toBeNull();
    fireEvent.click(screen.getByTestId("mark-all-read"));
    await waitFor(() => expect(unread?.isConnected).toBe(false));
    expect(fold.open).toBe(false);
    expect(posts(daemon, "/inbox/read")).toHaveLength(1);
  });

  function mountThreadInbox() {
    const key = "chat-thread:c_general:2";
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const { daemon, client, store, sync } = mount([{
      kind: "chat_thread_reply", reason: "reply", inbox_group: "from_team", item_key: key, read: false,
      chat: { key, org: state.org, conv: "c_general", root: 2 },
    }], { chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
    act(() => store.dispatch({ type: "chat_state", state: { ...state, me: { ...state.me } } }));
    return { daemon, client, store, sync, state };
  }

  async function mountThread() {
    const inbox = mountThreadInbox();
    await screen.findByTestId("inbox-quiet-threads");
    expandThreads();
    fireEvent.click(within(await screen.findByTestId("chat-row")).getByTestId("row-summary"));
    const unfollow = await screen.findByTestId("row-unfollow");
    return { ...inbox, unfollow };
  }

  it("read_actor keeps the unfollowing person on the read when only the daemon has switched", async () => {
    const { daemon, store, unfollow } = await mountThread();
    await act(async () => {
      fireEvent.click(unfollow);
      expect(daemon.chatFollows).toHaveLength(1);
      daemon.data.chat!.state.me = { sub: "u_other" };
    });
    expect(store.getState().chat.me?.sub).toBe("u_me");
    expect(posts(daemon, "/inbox/read").map((r) => r.body)).toEqual([
      { item_keys: ["chat-thread:c_general:2"], expected_sub: "u_me" },
    ]);
    expect(daemon.data.inbox[0].read).toBe(false);
  });

  it("notification_account prevents unfollowing a thread for another person", async () => {
    const { daemon, unfollow } = await mountThread();
    daemon.data.chat!.state.me = { sub: "u_other" };
    await act(async () => { fireEvent.click(unfollow); });
    expect(daemon.chatFollows).toEqual([]);
    expect(screen.getByTestId("row-unfollow").hasAttribute("disabled")).toBe(false);
  });

  it("notification_account ignores an unfollow completion for a matching thread after a switch", async () => {
    const { daemon, store, sync, state, unfollow } = await mountThread();
    await act(async () => {
      fireEvent.click(unfollow);
      daemon.data.chat!.state = { ...state, me: { sub: "u_other" } };
      store.dispatch({ type: "chat_state", state: daemon.data.chat!.state });
      await sync.idle();
    });
    expect(daemon.chatFollows).toHaveLength(1);
    expandThreads();
    fireEvent.click(within(screen.getByTestId("chat-row")).getByTestId("row-summary"));
    expect(screen.getByTestId("row-unfollow").hasAttribute("disabled")).toBe(false);
    expect(daemon.data.inbox[0].read).toBe(false);
  });

  it("a request set aside with Later that leaves the inbox does not set aside the next one under its key (UC-24)", async () => {
    // A window prompt has no request id: the agent's next prompt comes under the same key.
    const prompt: InboxItemDTO = { ...permissionInTerminal, permission: { ...permissionInTerminal.permission!, request_id: undefined } };
    const { daemon, client, store, sync, view, unmount } = mount([prompt]);
    mountSidebar(client, store);
    fireEvent.click(within(await opened("permission")).getByTestId("row-later"));
    fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
    // Answered and asked again while the Inbox is closed.
    unmount();
    daemon.data.inbox = [];
    await act(async () => sync.refresh());
    daemon.data.inbox = [prompt];
    await act(async () => sync.refresh());
    view();
    await waitFor(() => expect(row("permission")).toBeTruthy());
  });

  it.each(["synced", "failed"] as const)("chooses an Inbox row after local rows arrive before chat status (%s)", async (chatRead) => {
    const item: InboxItemDTO = {
      kind: "chat_work_request", reason: "asks for work", inbox_group: "needs_you", item_key: "chat-req:wr_1", excerpt: "Add a changelog entry",
      chat: { key: "chat-req:wr_1", org: "o_acme", conv: "c_general", request: "wr_1", waiting: true },
    };
    let deliver!: (items: InboxItemDTO[]) => void;
    const feed = new Promise<InboxItemDTO[]>((resolve) => { deliver = resolve; });
    const state = { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const request = { request: "wr_1", kind: "work" as const, state: "submitted", title: "Add a changelog entry",
      to: { sub: "u_me" }, mine: "assignee" as const, actions: ["accept", "reject"] };
    const { client, store } = mount([asked], { chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [request] } }, (_, client) => {
      client.inbox = (_, account) => account ? feed : Promise.resolve([asked]);
      return client;
    }, undefined, true);
    await waitFor(() => expect(row("question")).toBeTruthy());
    expect(store.getState().chatInboxSynced).toBe(false);
    expect(row("question").dataset.open).toBeUndefined();

    if (chatRead === "failed") vi.spyOn(client, "chatState").mockRejectedValue(new Error("Chat unavailable"));
    renderHook(() => useChatSync(client, store));
    if (chatRead === "failed") {
      await waitFor(() => expect(row("question").dataset.open).toBe("true"));
      return;
    }
    await act(async () => deliver([asked, item]));
    const line = await screen.findByTestId("chat-row");
    expect(row("question").dataset.open).toBe("true");
    fireEvent.click(within(line).getByTestId("row-summary"));
    expect(await within(line).findByRole("button", { name: "Accept" })).toBeTruthy();
    expect(row("question").dataset.open).toBeUndefined();
  });

  it("recognizes a collapsed offer missing its Inbox marker after the request listing recovers", async () => {
    const offer = { request: "wr_offer", offer: "plan" as const, state: "completed", conv: "c_general", to: { sub: "u_me" } };
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: offer.conv }] };
    const item: InboxItemDTO = { kind: "chat_work_request", reason: "Asked for work", inbox_group: "from_team",
      item_key: "chat-req:wr_offer", excerpt: "Update the cache",
      chat: { key: "chat-req:wr_offer", org: state.org, conv: offer.conv, request: offer.request, waiting: false,
        sender: { kind: "person", sub: "u_maya" } } };
    const { daemon, client, store } = mount([item], {
      chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [offer] },
    }, (_daemon, client) => {
      vi.spyOn(client, "chatRequests").mockRejectedValueOnce(new Error("offline"))
        .mockImplementation(async ({ open } = {}) => ({ requests: open ? [] : [offer], more: false }));
      return client;
    });
    act(() => store.dispatch({ type: "chat_state", state }));
    const row = await screen.findByTestId("chat-row");
    await waitFor(() => expect(client.chatRequests).toHaveBeenCalled());
    expect(row.dataset.offer).toBeUndefined();
    expect(screen.queryByTestId("work-request")).toBeNull();
    act(() => daemon.publish("chat.changed", { payload: { org: state.org, what: "request", request: offer.request } }));
    await waitFor(() => expect(row.dataset.offer).toBe("plan"));
    expect(within(row).getByTestId("row-summary").getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByTestId("work-request")).toBeNull();
  });

  it("opens an offered plan, shows sign-offs for its revision, and handles queue shortcuts only while visible", async () => {
    const offer = { request: "wr_offer", kind: "work" as const, offer: "plan" as const, state: "submitted", conv: "c_general",
      from: { kind: "person" as const, sub: "u_maya" }, to: { sub: "u_me" }, mine: "assignee" as const,
      title: "Update the cache", about: { plan: "doc_plan" }, actions: ["accept", "reject"] };
    const state = { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: offer.conv }] };
    const item: InboxItemDTO = { kind: "chat_work_request", reason: "Asked you to take this plan",
      inbox_group: "needs_you", item_key: "chat-req:wr_offer", excerpt: offer.title,
      chat: { key: "chat-req:wr_offer", org: state.org, conv: offer.conv, request: offer.request, waiting: true, offer: "plan" } };
    const measures = new Map<Element, (width: number) => void>();
    vi.stubGlobal("ResizeObserver", class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(target: Element) {
        const measure = (width: number) => this.callback(
          [{ target, contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver,
        );
        measures.set(target, measure);
        measure(460);
      }
      disconnect() {}
    });
    const { daemon, store, onNavigate } = mount([review, item], {
      chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [offer] },
    }, (_daemon, client) => {
      vi.spyOn(client, "sharedDesign").mockResolvedValue({
        id: "doc_plan", title: offer.title, lede: "Limit the cache size.", markdown: "", split: [], sections: [], decisions: [],
        rev: 2, state: "approved", session: "", me: "u_me", created_at: 1, queued: 0,
        sign_offs: [{ sub: "u_old", rev: 1, at: 1 }, { sub: "u_current", rev: 2, at: 2 }],
        teammate_names: { u_old: "Old Reviewer", u_current: "Current Reviewer" },
      });
      return client;
    });
    act(() => store.dispatch({ type: "chat_state", state }));
    const card = await screen.findByTestId("work-request");
    expect(within(card).getByRole("button", { name: "Accept" })).toBeTruthy();
    const viewPlan = within(card).getByRole("button", { name: "View the plan" });
    const list = screen.getByLabelText("Queue");
    list.scrollTop = 64;
    viewPlan.focus();
    fireEvent.click(viewPlan);
    const plan = within(await screen.findByTestId("request-plan-panel"));
    expect(await plan.findByText("Limit the cache size.")).toBeTruthy();
    expect(plan.getByText(/Current Reviewer/).textContent).not.toContain("Old Reviewer");
    expect(onNavigate).not.toHaveBeenCalled();

    expect(screen.getByTestId("inbox-queue").closest("[hidden]")).toBeTruthy();
    fireEvent.keyDown(window, { key: "j" });
    await act(async () => { fireEvent.keyDown(window, { key: "e" }); });
    expect(posts(daemon, "/inbox/ad_2/dismiss")).toHaveLength(0);

    list.scrollTop = 0;
    fireEvent.click(plan.getByRole("button", { name: "Back to Inbox" }));
    expect(list.scrollTop).toBe(64);
    expect(document.activeElement).toBe(viewPlan);
    fireEvent.click(viewPlan);
    act(() => measures.get(screen.getByTestId("inbox-layout"))?.(840));
    expect(screen.getByTestId("inbox-queue").closest("[hidden]")).toBeNull();
    fireEvent.keyDown(window, { key: "j" });
    fireEvent.keyDown(window, { key: "e" });
    await waitFor(() => expect(posts(daemon, "/inbox/ad_2/dismiss")).toHaveLength(1));
  });

  it.each(["accepted", "refused"])("keeps an offer in its original section until the pending decision settles (%s)", async (outcome) => {
    const offer = { request: "wr_offer", kind: "work" as const, offer: "plan" as const, state: "submitted", conv: "c_general",
      to: { sub: "u_me" }, mine: "assignee" as const, title: "Update the cache", about: { plan: "doc_plan" }, actions: ["accept", "reject"] };
    const state = { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: offer.conv }] };
    const chat = { key: "chat-req:wr_offer", org: state.org, conv: offer.conv, request: offer.request, waiting: true, offer: offer.offer };
    const item: InboxItemDTO = { kind: "chat_work_request", reason: "Asked you to take this plan", inbox_group: "needs_you",
      item_key: chat.key, excerpt: offer.title, chat };
    let finish!: () => void;
    const reply = new Promise<void>((resolve) => { finish = resolve; });
    const { daemon, store, sync } = mount([item], {
      chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [offer] },
    }, (_daemon, client) => {
      client.chatAct = async () => {
        await reply;
        offer.state = "completed";
        if (outcome === "refused") throw new DaemonError("request_settled", "The request is completed.", 409);
        return { request: { ...offer }, session: null, provider: null, pending: false };
      };
      return client;
    });
    act(() => store.dispatch({ type: "chat_state", state }));
    const waiting = await screen.findByTestId("inbox-waiting");
    const card = await within(waiting).findByTestId("work-request");
    fireEvent.click(within(card).getByRole("button", { name: "Accept" }));
    daemon.data.inbox = [{ ...item, inbox_group: "from_team", chat: { ...chat, waiting: false } }];
    await act(async () => sync.refresh());
    expect(within(waiting).getByTestId("work-request")).toBe(card);
    daemon.data.inbox = [];
    await act(async () => sync.refresh());
    expect(within(waiting).getByTestId("work-request")).toBe(card);

    await act(async () => finish());
    const team = within(await screen.findByTestId("inbox-team"));
    await waitFor(() => expect(team.getByTestId("work-request").dataset.state).toBe("completed"));
    fireEvent.click(within(team.getByTestId("chat-row")).getByRole("button", { expanded: true }));
    expect(screen.queryByTestId("work-request")).toBeNull();
  });

  it("shows what became of a request the person sent as news from the team, which asks nothing of them", async () => {
    const settled: InboxItemDTO = {
      kind: "chat_work_request", reason: "a work request", inbox_group: "from_team", item_key: "chat-req:wr_2", read: false, excerpt: "Add a changelog entry",
      chat: { key: "chat-req:wr_2", org: "o_acme", conv: "c_general", conv_name: "general", seq: 4, request: "wr_2", waiting: false, request_role: "sender",
        sender: { kind: "person", sub: "u_maya", handle: "maya" }, sender_kind: "person" },
    };
    const { store } = mount([settled]);
    act(() => store.dispatch({ type: "chat_state", state: { on: true, org: "o_acme", me: { sub: "u_me" }, conversations: [] } }));
    const news = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('[data-testid="chat-row"][data-request="wr_2"]');
      expect(found).toBeTruthy();
      return found!;
    });
    expect([news.dataset.part, news.dataset.state, news.dataset.asks]).toEqual(["team", "unread", undefined]);
  });

  it.each(["accept", "reject", "failed", "withdrawn"] as const)("a3 handles a work request in both surfaces (%s)", async (answer) => {
    const item: InboxItemDTO = {
      kind: "chat_work_request", reason: "asks for work", inbox_group: "needs_you", item_key: "chat-req:wr_1", read: false, excerpt: "Add a changelog entry",
      chat: { key: "chat-req:wr_1", org: "o_acme", conv: "c_general", conv_name: "general", seq: 3, request: "wr_1", waiting: true,
        sender: { kind: "agent", sub: "ag_1", handle: "planner-bot" }, sender_kind: "agent" },
    };
    const request = { request: "wr_1", kind: "work" as const, state: "submitted", from: { kind: "agent" as const, agent: "ag_1" }, to: { sub: "u_me" },
      title: "Add a changelog entry", text: "Please add an entry for 0.7.", mine: "assignee" as const, actions: ["accept", "reject"] };
    const state = { on: true, link: "live" as const, org: "o_acme", me: { sub: "u_me" }, conversations: [{ conv: "c_general" }] };
    const addedSession = { ...session, id: "req-wr_1" };
    let finish!: () => void;
    const reply = new Promise<void>((resolve) => { finish = resolve; });
    const signed = mount([asked, item], { sessions: [session, addedSession], chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [request] } }, (daemon, client) => {
      const actRequest = client.chatAct.bind(client);
      client.chatAct = async (...args) => {
        if (answer === "failed") {
          daemon.data.inbox = [];
          daemon.publish("inbox.changed");
          await reply;
          throw new Error("Session could not start");
        }
        const result = await actRequest(...args);
        if (answer === "accept") await reply;
        return result;
      };
      return client;
    });
    // The request is read for the person signed in to Team chat.
    const { client, daemon, store, sync, onNavigate } = signed;
    act(() => { store.dispatch({ type: "chat_state", state }); });
    const channelView = render(inTestContext(<WorkRequestCard client={client} request={request.request} title={request.title} navigate={onNavigate} />, { client, store }));
    const channel = await within(channelView.container).findByTestId("work-request");
    const line = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('[data-testid="chat-row"][data-kind="chat_work_request"]');
      expect(found?.dataset.state).toBe("waiting");
      return found!;
    });
    fireEvent.click(within(line).getByTestId("row-summary"));
    const card = await within(line).findByTestId("work-request");
    expect(within(card).getByText("Please add an entry for 0.7.").dataset.remote).toBe("request-text");
    expect(within(card).getByRole("button", { name: "Accept" })).toBeTruthy();
    if (answer === "withdrawn") {
      await act(async () => {
        request.state = "canceled";
        daemon.publish("chat.changed", { payload: { org: state.org, what: "request", request: request.request } });
      });
      expect(card.querySelector('[data-request-state="canceled"]')).toBeTruthy();
      expect(within(card).queryByRole("button", { name: "Accept" })).toBeNull();
      return;
    }
    if (answer === "accept" || answer === "failed") {
      await act(async () => { fireEvent.click(within(card).getByRole("button", { name: "Accept" })); });
      await waitFor(() => expect(store.getState().inbox.some((row) => row.kind === item.kind)).toBe(false));
      await act(async () => sync.idle());
      expect(line.isConnected).toBe(true);
      await act(async () => finish());
      if (answer === "failed") {
        expect(within(card).getByRole("alert").textContent).toContain("Session could not start");
        expect(onNavigate).not.toHaveBeenCalled();
        return;
      }
      await waitFor(() => expect(onNavigate).toHaveBeenCalledWith({ screen: "session", root: addedSession.id, repo: REPO }));
    } else {
      fireEvent.click(within(card).getByRole("button", { name: "Decline" }));
      fireEvent.change(within(card).getByRole("textbox"), { target: { value: "Not this sprint" } });
      fireEvent.click(within(card).getByRole("button", { name: "Decline" }));
      await waitFor(() => expect(request).toMatchObject({ state: "rejected", exchange: [{ type: "rejected", text: "Not this sprint" }] }));
    }
    await waitFor(() => expect(channel.dataset.state).toBe(answer === "accept" ? "working" : "rejected"));
    expect(within(channel).queryByRole("button", { name: "Accept" })).toBeNull();
    await waitFor(() => expect(line.isConnected).toBe(false));
    if (answer === "accept") {
      onNavigate.mockClear();
      fireEvent.click(within(channel).getByRole("button", { name: "Open the session" }));
      await waitFor(() => expect(onNavigate).toHaveBeenCalledWith({ screen: "session", root: addedSession.id, repo: REPO }));
    }
  });

});
