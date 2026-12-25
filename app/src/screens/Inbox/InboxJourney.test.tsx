import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished } from "vitest";
import type { InboxItemDTO, SharedDesignDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { question } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";
import { resetTriage } from "./queue";

afterEach(cleanup);

it("reviews a plan, waits for a revision, then approves the new version", async () => {
  resetTriage();
  onTestFinished(resetTriage);
  const author = { sub: "ana", name: "Ana Ruiz" };
  const requested: InboxItemDTO = {
    kind: "review_requested", reason: "Review requested", doc: "csv", detail: "Add CSV export to reports",
    item_key: "review:csv", plan_version: 1, from_person: author, read: false,
  };
  const waitingApproval = { plan: "csv", version: 1, waiting_on: [author], approved_by: [], needs: "revision" as const };
  const waiting: InboxItemDTO = {
    kind: "waiting_approval", reason: "Approval requested", doc: requested.doc, detail: requested.detail, read: true,
    waiting_approval: waitingApproval,
  };
  let design: SharedDesignDTO = {
    id: "csv", title: requested.detail!, rev: 1, author: author.sub, me: "reviewer", state: "open",
    can_comment: true, can_sign_off: true, created_at: 0, lede: "Download a CSV report.", markdown: "",
    queued: 0, sections: [], session: "csv", split: [], decisions: [{
      id: "rows", title: "Which rows?", options: [{ id: "all", label: "All rows" }, { id: "visible", label: "Visible rows" }],
      votes: { all: [author.sub] },
    }],
  };
  let feedback = "";
  const daemon = new FakeDaemon({ inbox: [], libraryDocs: [{ doc_id: design.id, title: design.title }] });
  const client = daemon.client();
  client.sharedDesign = async () => design;
  client.writeSharedDesign = async (_id, tail, body) => {
    if (body.rev !== design.rev) throw new Error("Stale review");
    if (tail === "votes") {
      const decision = design.decisions[0];
      design = { ...design, decisions: [{ ...decision, confirmed: String(body.option) }] };
    } else if (tail === "comments" && body.request_changes) {
      feedback = String(body.text);
      design = { ...design, outbox: [{ tail: "/comments", state: "sent", client_id: String(body.client_id), body }] };
      daemon.data.inbox = [{ ...waiting, waiting_approval: { ...waitingApproval, requested: feedback } }];
    } else if (tail === "sign-offs") {
      design = { ...design, signed_off: true };
      daemon.data.inbox = [];
    }
    return design;
  };
  const { store, sync } = connectDaemon(daemon, client);
  store.dispatch({ type: "chat_state", state: { on: false } });
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { client, store }, { daemon: true, sessions: true }));
  await act(() => sync.refresh());
  expect(screen.queryByTestId("inbox-row")).toBeNull();

  daemon.data.inbox = [requested];
  await act(() => sync.refresh());
  const first = await screen.findByTestId("inbox-row");
  if (!first.dataset.open) fireEvent.click(within(first).getByTestId("row-summary"));
  const vote = await screen.findByRole<HTMLInputElement>("radio", { name: /Visible rows/ });
  await act(async () => fireEvent.click(vote));
  expect(vote.checked).toBe(true);
  fireEvent.click(within(screen.getByRole("heading", { name: "Overview" }).parentElement!).getByRole("button", { name: "Comment" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Your comment" }), { target: { value: "Specify a size limit." } });
  fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
  fireEvent.click(screen.getByRole("button", { name: "Request changes" }));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send" })));

  expect(feedback).toContain("Visible rows");
  expect(feedback).toContain("Specify a size limit.");
  const shelf = screen.getByRole("region", { name: "You're waiting on" });
  fireEvent.click(within(shelf).getByText(design.title));
  expect(within(shelf).getByText(/Specify a size limit/)).toBeTruthy();
  expect(within(shelf).queryByRole("button", { name: "Withdraw" })).toBeNull();
  fireEvent.click(within(shelf).getByText(design.title));
  expect(screen.queryByTestId("inbox-row")).toBeNull();

  design = { ...design, rev: 2, lede: "Download up to 10,000 rows.", outbox: [] };
  daemon.data.inbox = [{ ...requested, plan_version: 2 }];
  await act(() => sync.refresh());
  expect(screen.queryByRole("region", { name: "You're waiting on" })).toBeNull();
  const revised = await screen.findByTestId("inbox-row");
  expect(revised.dataset.new).toBe("true");
  if (!revised.dataset.open) fireEvent.click(within(revised).getByTestId("row-summary"));
  expect(await within(revised).findByText(design.lede)).toBeTruthy();
  await act(async () => fireEvent.click(within(revised).getByRole("button", { name: "Approve" })));
  expect(design.signed_off).toBe(true);
  expect(screen.queryByTestId("inbox-row")).toBeNull();
});

it("advances to the next question when setting one aside and reopens the original on Put back", async () => {
  resetTriage();
  onTestFinished(resetTriage);
  const next = { ...question, agent_id: "next-agent", request_id: "next", detail: "Choose a deployment window" };
  const daemon = new FakeDaemon({ inbox: [question, next] });
  const { client, store, sync } = connectDaemon(daemon);
  store.dispatch({ type: "chat_state", state: { on: false } });
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { client, store }, { daemon: true, sessions: true }));
  await act(() => sync.refresh());

  const [first, second] = screen.getAllByTestId("inbox-row");
  const draft = within(first).getByTestId<HTMLTextAreaElement>("answer-box");
  draft.focus();
  fireEvent.change(draft, { target: { value: "Wednesday morning" } });
  draft.setSelectionRange(3, 8);
  fireEvent.select(draft);
  fireEvent.click(within(first).getByTestId("row-later"));
  fireEvent.click(within(screen.getByTestId("later-menu")).getAllByRole("menuitem")[0]);
  expect(second.dataset.open).toBe("true");
  expect(screen.getByTestId("inbox-later").querySelector("[data-key]")?.getAttribute("data-key")).toBe(first.dataset.key);

  fireEvent.keyDown(window, { key: "u" });

  const restored = screen.getAllByTestId("inbox-row").find((row) => row.dataset.key === first.dataset.key);
  expect(restored?.dataset.open).toBe("true");
  expect(screen.queryByTestId("inbox-later")).toBeNull();
  const box = within(restored!).getByTestId<HTMLTextAreaElement>("answer-box");
  expect(box.value).toBe("Wednesday morning");
  expect([box.selectionStart, box.selectionEnd]).toEqual([3, 8]);
});
