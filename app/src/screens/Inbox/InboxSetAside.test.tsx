import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, onTestFinished } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";

beforeEach(() => localStorage.clear());
afterEach(cleanup);

const request: InboxItemDTO = {
  kind: "sent_work_request", reason: "Work requested", detail: "Tidy the export docs",
  request_id: "wr_export", to_person: { sub: "sam", name: "Sam Ortiz" },
  set_aside: true, set_aside_at: "2026-12-26T12:00:00Z", set_aside_until: "2026-12-28",
  set_aside_note: "Finishing the billing fix first, then this.",
};

function setup(org = "org", sub = "owner") {
  const state = { on: true, org, me: { sub }, conversations: [] };
  const daemon = new FakeDaemon({ inbox: [request], chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state });
  const open = () => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />,
    { store, client }, { daemon: true, sessions: true }));
  return { daemon, sync, open };
}

async function openShelf() {
  const shelf = within(await screen.findByRole("region", { name: "Sent to teammates" }));
  fireEvent.click(shelf.getByRole("button", { name: /sent to teammates/i }));
  return shelf;
}

it("shows the outgoing set-aside and keeps its row after accepting the date and reopening the Inbox", async () => {
  const { open } = setup();
  const first = open();
  const shelf = await openShelf();
  const row = shelf.getByRole("button", { name: /Tidy the export docs.*Sam Ortiz/ });
  expect(row.closest("[data-alert]")).toBeTruthy();
  expect(shelf.getByText(/Finishing the billing fix/)).toBeTruthy();
  expect(within(screen.getByLabelText("Queue")).queryByText(request.detail!)).toBeNull();
  fireEvent.click(shelf.getByRole("button", { name: /is fine/ }));
  expect(document.activeElement).toBe(row);
  expect(row.closest("[data-alert]")).toBeNull();
  first.unmount();
  const second = setup().open();
  const reopened = await openShelf();
  expect(reopened.getByRole("button", { name: /Tidy the export docs/ }).closest("[data-alert]")).toBeNull();
  second.unmount();

  const otherOrg = setup("other-org").open();
  const otherOrgShelf = await openShelf();
  expect(otherOrgShelf.getByRole("button", { name: /Tidy the export docs/ }).closest("[data-alert]")).toBeTruthy();
  otherOrg.unmount();

  setup("org", "other-owner").open();
  const otherOwnerShelf = await openShelf();
  expect(otherOwnerShelf.getByRole("button", { name: /Tidy the export docs/ }).closest("[data-alert]")).toBeTruthy();
});

it("alerts on a new set-aside with the same note and date", async () => {
  const { daemon, sync, open } = setup();
  open();
  const shelf = await openShelf();
  fireEvent.click(shelf.getByRole("button", { name: /is fine/ }));
  daemon.data.inbox = [{ ...request, set_aside_at: "2026-12-26T13:00:00Z" }];
  await act(() => sync.refresh());
  expect(shelf.getByRole("button", { name: /Tidy the export docs/ }).closest("[data-alert]")).toBeTruthy();
});
