import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { inboxMain } from "../../../shots/inbox";
import type { InboxItemDTO } from "../../api/schema";
import { PageOnTop } from "../../lib/inFront";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";

afterEach(cleanup);

const ready: InboxItemDTO = {
  ...inboxMain.find((item) => item.kind === "pr_ready")!,
  agent_id: "sup1",
  root_id: "sup1",
  workspace_id: root.id,
  request_id: '["sup1", "feature", null, "prep"]:1',
  checks_state: "passed",
};

it("opens the created PR even when the daemon suppresses its follow-up Inbox item", async () => {
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    sessions: [{ id: "sup1", workspace_id: root.id, profile: "supervisor", status: "idle", mode: "interactive", created_at: 0 }],
    workspaces: [root],
    inbox: [ready],
  });
  const { client, store, sync } = connectDaemon(daemon);
  const openUrl = vi.fn(async (_url: string) => {});
  const openSessionPr = client.openSessionPr.bind(client);
  const open = vi.spyOn(client, "openSessionPr").mockImplementation(async (...args) => {
    const job = await openSessionPr(...args);
    // The real daemon dismisses the newly opened PR for the person who opened it.
    daemon.data.inbox = [];
    return job;
  });
  daemon.readyForPr("sup1");
  render(inTestContext(
    <InboxScreen client={client} refresh={sync.refresh} openUrl={openUrl} />,
    { client, store }, { daemon: true, sessions: true },
  ));

  const row = await screen.findByTestId("inbox-row");
  if (!row.dataset.open) fireEvent.click(within(row).getByTestId("row-summary"));
  fireEvent.click(within(row).getByTestId("open-pr"));

  await waitFor(() => expect(daemon.prs).toHaveLength(1));
  expect(open.mock.calls.map(([rootId]) => rootId)).toEqual(["sup1"]);
  await screen.findByTestId("done-entry");
  expect(openUrl).toHaveBeenCalledWith(daemon.prs[0].url);
});

const goal = "Changes from the missing session";

function mountFailedPr() {
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    // The fake's session list omits done sessions, but its review endpoints still resolve them.
    sessions: [{ id: "sup1", workspace_id: root.id, profile: "supervisor", status: "done", mode: "interactive", created_at: 0, goal }],
    workspaces: [root],
    inbox: [{ ...ready, kind: "pr_failed", agent_id: "worker1", url: null, checks_state: "failed", detail: "Check output" }],
  });
  const { client, store, sync } = connectDaemon(daemon);
  const onOpen = vi.fn();
  store.dispatch({ type: "chat_state", state: { on: false } });
  daemon.readyForPr("sup1");
  const tree = (onTop: boolean) => inTestContext(
    <PageOnTop.Provider value={onTop}><InboxScreen client={client} refresh={sync.refresh} onOpen={onOpen} /></PageOnTop.Provider>,
    { client, store }, { daemon: true, sessions: true },
  );
  const view = render(tree(true));
  return { client, daemon, onOpen, sync, page: (onTop: boolean) => view.rerender(tree(onTop)) };
}

async function openFailedPrReview() {
  const row = await screen.findByTestId("inbox-row");
  if (!row.dataset.open) fireEvent.click(within(row).getByTestId("row-summary"));
  const body = within(within(row).getByTestId("row-body"));
  fireEvent.click(body.getByTestId("review-pr"));

  return within(await screen.findByTestId("review-sheet"));
}

it("shows stalled PR checks without resubmitting and accepts a late result", async () => {
  const { client, daemon } = mountFailedPr();
  vi.spyOn(client, "openSessionPr").mockResolvedValueOnce({ job: "checking", kind: "session.pr" });
  const sheet = await openFailedPrReview();
  await sheet.findByDisplayValue(goal);
  const open = sheet.getByTestId("open-pr") as HTMLButtonElement;
  vi.useFakeTimers();
  try {
    await act(async () => { fireEvent.click(open); });
    await act(async () => {
      daemon.publish("job.progress", { payload: { job: "checking", text: "check 1/2: build" } });
    });
    expect(sheet.getByText("check 1/2: build")).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(document.querySelector('[data-state="quiet"]')).toBeTruthy();
    expect(open.hasAttribute("aria-busy")).toBe(false);
    expect(open.disabled).toBe(true);
    const url = "https://github.com/example/project/pull/42";
    await act(async () => {
      daemon.publish("job.done", { payload: { job: "checking", job_kind: "session.pr", result: { url } } });
    });
    expect(document.querySelector('[data-state="quiet"]')).toBeNull();
    expect(sheet.getByRole("link").getAttribute("href")).toBe(url);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the failed item's root review open when opening the PR removes its Inbox row", async () => {
  const { client, daemon, onOpen, sync } = mountFailedPr();
  const openSessionPr = client.openSessionPr.bind(client);
  vi.spyOn(client, "openSessionPr").mockImplementation(async (...args) => {
    const job = await openSessionPr(...args);
    daemon.data.inbox = [];
    return job;
  });
  const sheet = await openFailedPrReview();
  await sheet.findByDisplayValue(goal);
  expect(onOpen).not.toHaveBeenCalled();
  expect(daemon.prs).toHaveLength(0);

  fireEvent.click(sheet.getByTestId("open-pr"));
  await waitFor(() => expect(daemon.data.inbox).toHaveLength(0));
  await act(() => sync.refresh());
  expect(screen.queryByTestId("inbox-row")).toBeNull();

  const opened = await within(screen.getByTestId("review-sheet")).findByTestId("pr-opened");
  expect(within(opened).getByRole("link").getAttribute("href")).toBe(daemon.prs[0].url);
});

// The sheet is drawn on the body, so hiding the Inbox's page under another doesn't hide it by itself.
it("hides the PR review while its Inbox is covered, and keeps what was typed", async () => {
  const { page } = mountFailedPr();
  const sheet = await openFailedPrReview();
  const title = await sheet.findByDisplayValue(goal);
  fireEvent.change(title, { target: { value: "Typed title" } });

  page(false);
  expect(title.closest("[hidden]")).toBeTruthy();
  page(true);
  expect(sheet.getByDisplayValue("Typed title")).toBe(title);
  expect(title.closest("[hidden]")).toBeNull();
});

it("keeps Inbox shortcuts out of failed PR review after focus leaves the dialog", async () => {
  const { daemon } = mountFailedPr();
  const sheet = await openFailedPrReview();
  fireEvent.click(sheet.getByTestId("review-changes"));

  await act(async () => { fireEvent.keyDown(document.body, { key: "e" }); });
  expect(daemon.requests.some(({ path }) => path.endsWith("/pr-not-now"))).toBe(false);
  expect(screen.getByTestId("inbox-row")).toBeTruthy();
  expect(screen.getByTestId("review-sheet")).toBeTruthy();

  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(screen.queryByTestId("review-sheet")).toBeNull();
});
