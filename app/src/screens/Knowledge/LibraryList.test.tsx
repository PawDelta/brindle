import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { DaemonClient, type FolderGroup, type Plan, type VisualDTO } from "../../api/client";
import { AppRoot } from "../../components/AppRoot";
import { LibraryRail } from "../../components/LibraryRail";
import { useLibraryDocs } from "../../components/useLibraryDocs";
import type { Route } from "../../routes";
import { PLAN_EVENTS_SETTLE_MS, useLibraryChanges } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { stageCounts } from "../Library/libraryStages";
import { LibraryDesign } from "../Session/Visuals/LibraryDesign";
import { MessageRow } from "../Chat/MessageRow";
import { ChatPeopleProvider } from "../Chat/people";
import { DocsView } from "./DocsView";
import shareTraffic from "./shareRequests.test.json";

// The list's folders: the person picked List (the Library opens on its board otherwise, UC-45).
beforeEach(() => localStorage.setItem("brindle.library.view", "list"));
afterEach(() => {
  cleanup();
  localStorage.removeItem("brindle.library.view");
});

it.each(["approval", "team share", "team share with panel dismissed"])("shows a draft in its destination folder and refreshes it after %s", async (transition) => {
  const sharing = transition !== "approval";
  const repo = "/src/payments";
  const repos = [{ name: "Payments", repo_root: repo }];
  const owner = { kind: "user", id: "user_1" } as const;
  const team = { kind: "group", id: "t_1", name: "Payments team", can_share: true } as const;
  const destination = { id: "designs", name: "Designs", repo: sharing ? null : repo, visibility: "private" } as const;
  const folders: FolderGroup[] = [{ scope: owner, folders: [destination] }];
  const saved = { doc_id: "saved", title: "Saved plan", kind: "design", plan_repo: repo };
  const plan: Plan = {
    id: "v_checkout", title: "Checkout rollout", session: "boss", rev: 1, state: "open",
    created_at: 1, queued: 0, markdown: "", lede: "Update the checkout flow.", decisions: [], split: [],
    sections: [{ id: "rollout", title: "Rollout", markdown: "Start with one region." }],
  };
  const visual: VisualDTO = { id: plan.id, title: plan.title, session: plan.session, kind: "plan", by: "boss", rev: 1, kept: false, unread: false, created_at: 1 };
  let filed = false;
  let draftingPlan = true;
  const shareRequests: string[] = [];
  let finishSync!: () => void;
  const syncGate = new Promise<void>(resolve => { finishSync = resolve; });
  let deliverShare!: () => void;
  const shareReply = new Promise<void>(resolve => { deliverShare = resolve; });
  const filedDoc = { doc_id: "filed", title: plan.title, kind: "design", plan_repo: repo };
  const dismissed = transition.includes("dismissed");
  const sharedPlan = { ...plan, shared: true, ...(dismissed ? { gate: { state: "ready", required: 0, signed: 0 } } : {}) };
  const syncedShare = async () => {
    await syncGate;
    store.dispatch({ type: "stream", message: { type: "event", id: 2, kind: "visual.plan_changed", ts: 2,
      repo_root: repo, root_id: plan.session, agent_id: null, workspace_id: null, task_id: null,
      payload: { visual: plan.id, rev: 1, doc_id: filedDoc.doc_id, library_refresh_deferred: true } } });
    await shareReply;
    store.dispatch({ type: "stream", message: { type: "event", id: 3, kind: "library.plan_filed", ts: 3,
      repo_root: repo, root_id: plan.session, agent_id: null, workspace_id: null, task_id: null,
      payload: { visual: plan.id, doc_id: filedDoc.doc_id } } });
    return Response.json({ ...sharedPlan, access: { shared: true, people: [], scopes: [team] } });
  };
  const client = new DaemonClient({ baseUrl: "http://daemon.test", token: "t", fetch: async (input, init) => {
    const url = new URL(String(input));
    if (filed || url.pathname.endsWith("/share")) shareRequests.push([init?.method ?? "GET", url.pathname + url.search, init?.body].filter(Boolean).join(" "));
    switch (url.pathname) {
      case "/v1/meta": return Response.json({ api_version: "1.1" });
      case "/v1/account": return Response.json({ subject: owner.id, org_id: "org_1" });
      case "/v1/chat/library/saved/links": return Response.json({ links: [{ doc: "saved", access: true, stage: "approved" }] });
      case "/v1/chat/people": return Response.json({ people: [{ kind: "person", sub: owner.id, name: "Owner" }] });
      case "/v1/chat/conversations/general/members": return Response.json({ members: [] });
      case "/v1/analysis-docs":
        return Response.json({ docs: [saved, ...(filed ? [filedDoc] : []), ...(url.searchParams.get("drafts") === "true" ? [
          ...(draftingPlan ? [{ doc_id: plan.id, kind: "design", title: plan.title, draft: { repo, session: plan.session } }] : []),
          { doc_id: "v_other", kind: "design", title: "Another draft", draft: { repo: "/src/another", session: "other" } },
        ] : [])] });
      case "/v1/analysis-docs/saved":
        // A held task the session started anyway doesn't make it a build.
        return Response.json({ id: saved.doc_id, plan_phase: "approved", as_built: true, tasks: [{ id: "w1", state: "working" }],
          design: { folder: { id: destination.id, scope: owner }, rev: 1, ready: true, sign_offs: [{ sub: owner.id, rev: 1 }] } });
      case "/v1/analysis-docs/filed":
        return Response.json({ id: filedDoc.doc_id, ...(sharing
          ? { scope: owner, scopes: [owner, team],
            design: { folder: { id: destination.id, scope: owner }, rev: plan.rev, ready: true, reviewers: [], sign_offs: [] } }
          : { verdict: { approved: true } }) });
      case "/v1/sessions/boss/visuals": return Response.json([visual]);
      case `/v1/plans/${plan.id}`: return Response.json(filed && sharing ? sharedPlan : plan);
      case `/v1/plans/${plan.id}/access`: return Response.json({ shared: false, people: [], scopes: [] });
      case `/v1/plans/${plan.id}/share`:
        draftingPlan = false;
        filed = true;
        if (JSON.parse(String(init?.body)).include_access) return syncedShare();
        store.dispatch({ type: "stream", message: { type: "event", id: 1, kind: "library.plan_filed", ts: 1,
          repo_root: repo, root_id: plan.session, agent_id: null, workspace_id: null, task_id: null,
          payload: { visual: plan.id, doc_id: filedDoc.doc_id } } });
        return Response.json({ ...plan, shared: true });
      case `/v1/plans/${plan.id}/sync`: return JSON.parse(String(init?.body)).include_access ? syncedShare() : Response.json(sharedPlan);
      case `/v1/plans/${plan.id}/invites`: return Response.json({ people: [] });
      case "/v1/library/work-items": return Response.json({ items: {}, remaining: [] });
      case "/v1/analysis-docs/scopes": return Response.json({ scopes: [team] });
      case "/v1/library/folders": return Response.json({ scopes: folders });
      case "/v1/library/people": return Response.json({ people: [] });
      default: return Response.json({}, { status: 404 });
    }
  } });
  function Library() {
    const [route, navigate] = useState<Route>({ screen: "knowledge", view: "docs" });
    const { docs, records } = useLibraryDocs(client, true, useLibraryChanges());
    if (route.screen !== "knowledge") throw new Error("Expected the Library route");
    return <>
      {sharing && <ChatPeopleProvider client={client} conv="general">
        <MessageRow client={client} me={owner.id} navigate={navigate} message={{ id: "general:1", seq: 1, at: 1,
          text: "The earlier plan", by: { kind: "person", sub: owner.id }, library: [{ doc: saved.doc_id }] }} />
      </ChatPeopleProvider>}
      <LibraryRail route={route} navigate={navigate} onBack={() => {}} folders={folders} docs={docs} records={records} repos={repos}
        counts={{ all: docs.length, stages: stageCounts(docs, new Map(), records) }} />
      <DocsView client={client} folder={route.folder} inRepo={route.repo} repos={repos}
        designReader={(id, title, onBack, place, options) => <LibraryDesign key={id} client={client} docId={id} title={title} repo={place} onBack={onBack} {...options} />}
      />
    </>;
  }
  const store = createAppStore();
  if (sharing) store.dispatch({ type: "chat_state", state: {
    on: true, org: "org_1", me: { sub: owner.id }, conversations: [{ conv: "general", type: "channel" }],
  } });
  render(inTestStore(<AppRoot><Library /></AppRoot>, store));

  const folderButton = () => within(screen.getByTestId(`folders-${repo}`)).getByRole("button", { name: /Designs/ });
  await waitFor(() => expect(folderButton().textContent).toContain("2"));
  fireEvent.click(folderButton());
  const folder = await screen.findByRole("region", { name: "Payments / Designs" });
  expect(within(folder).getAllByRole("listitem").map((item) => item.getAttribute("data-doc"))).toEqual(expect.arrayContaining([saved.doc_id, plan.id]));
  const row = folder.querySelector(`[data-doc="${plan.id}"]`)!;
  expect(row.getAttribute("data-stage")).toBe("drafting");
  // Approved as the code has it, never built: not shown as waiting for a Build.
  await waitFor(() => expect(folder.querySelector(`[data-doc="${saved.doc_id}"] [data-as-built]`)).not.toBeNull());
  expect(row.querySelector('[data-field="shared-with"]')?.textContent).toBe("Only me");
  expect(screen.queryByText("Another draft")).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Board" }));
  const drafting = screen.getByRole("region", { name: "Drafting" });
  expect(within(drafting).getByRole("button", { name: /Checkout rollout/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "List" }));

  fireEvent.click(within(screen.getByRole("region", { name: "Payments / Designs" })).getByRole("button", { name: "Share" }));
  const reader = await screen.findByTestId("plan-reader");
  expect(await within(reader).findByRole("complementary", { name: "Share" })).toBeTruthy();
  expect(within(reader).getByRole("button", { name: "Share", expanded: true })).toBeTruthy();

  if (transition === "approval") {
    draftingPlan = false;
    act(() => store.dispatch({ type: "stream", message: { type: "event", id: 1, kind: "visual.answered", ts: 1,
      repo_root: repo, root_id: plan.session, agent_id: null, workspace_id: null, task_id: null,
      payload: { visual: plan.id, option: "approved" } } }));
  } else {
    expect(screen.getByTestId("chat-library-card").querySelector("[data-stage]")?.getAttribute("data-stage")).toBe("approved");
    const teamRow = await within(reader).findByTestId(`share-team-${team.kind}-${team.id}`);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    try {
      await act(async () => { fireEvent.click(within(teamRow).getByRole("button", { name: "Share" })); });
      if (dismissed) {
        fireEvent.keyDown(window, { key: "Escape" });
        expect(within(reader).queryByRole("complementary", { name: "Share" })).toBeNull();
      }
      await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
      await act(async () => { finishSync(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
      await act(async () => { deliverShare(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
    } finally {
      vi.useRealTimers();
    }
  }
  const rail = within(screen.getByTestId("library-rail"));
  await waitFor(() => expect(within(rail.getByRole("button", { name: /Drafting/ })).getByText("1")).toBeTruthy());
  if (transition === "team share") expect(shareRequests).toEqual(shareTraffic);
  if (dismissed) expect(shareRequests).toEqual(shareTraffic.filter(request => !request.endsWith("/invites")));
  fireEvent.click(folderButton());
  expect(screen.queryByTestId("plan-reader")).toBeNull();
  if (transition === "approval") {
    await waitFor(() => expect(screen.getByRole("region", { name: "Payments / Designs" }).querySelector(`[data-doc="${plan.id}"]`)).toBeNull());
    expect(within(folderButton()).getByText("1")).toBeTruthy();
    filed = true;
    act(() => store.dispatch({ type: "stream", message: { type: "event", id: 2, kind: "library.plan_filed", ts: 2,
      repo_root: repo, root_id: plan.session, agent_id: null, workspace_id: null, task_id: null, payload: {} } }));
  }
  await waitFor(() => expect(screen.getByRole("region", { name: "Payments / Designs" })
    .querySelector(`[data-doc="${filedDoc.doc_id}"]`)?.getAttribute("data-stage"))
    .toBe(sharing ? "in-review" : "approved"));
  await waitFor(() => expect(within(folderButton()).getByText("2")).toBeTruthy());
  expect(screen.getByRole("region", { name: "Payments / Designs" }).querySelector(`[data-doc="${plan.id}"]`)).toBeNull();
});
