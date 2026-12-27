import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import { DaemonError } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import type { Route } from "../../routes";
import { chatDraftKey } from "../../store/chat";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { clearChatDrafts, useDraftText } from "../Session/Chat/Composer";
import { InboxScreen } from "./InboxScreen";

beforeEach(() => {
  localStorage.clear();
  clearChatDrafts();
});
afterEach(cleanup);

const request: InboxItemDTO = {
  kind: "sent_work_request", reason: "Work requested", detail: "Tidy the export docs",
  request_id: "wr_export", to_person: { sub: "sam", name: "Sam Ortiz" },
  set_aside: true, set_aside_at: "2026-12-26T12:00:00Z", set_aside_until: "2026-12-28",
  set_aside_note: "Finishing the billing fix first, then this.",
};

function setup(org = "org", sub = "owner") {
  const daniel = { kind: "person" as const, sub: "daniel", name: "Daniel Osei" };
  const ana = { kind: "person" as const, sub: "ana", name: "Ana Ruiz" };
  const state = { on: true, org, me: { sub }, conversations: [{ conv: "general", type: "channel" as const, name: "general" }] };
  const daemon = new FakeDaemon({ inbox: [request], chat: {
    state, messages: {}, threads: {}, pending: [], members: { general: [ana] }, people: [daniel, ana],
    requests: [{ request: request.request_id!, title: request.detail!, text: "Include CSV.", conv: "general",
      state: "submitted", from: { kind: "person", sub }, to: { sub: "sam", name: "Sam Ortiz" } }],
  } });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state });
  const open = (onNavigate?: (route: Route) => void) => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onNavigate={onNavigate} />,
    { store, client }, { daemon: true, sessions: true }));
  return { client, daemon, store, sync, open };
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

it("confirms a keyboard-selected replacement once and can finish a failed withdrawal after reopening", async () => {
  const { client, daemon, sync, open } = setup();
  const pending = open();
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Ask someone else" }));
  const input = await shelf.findByRole("combobox");
  await shelf.findByRole("option", { name: /Ana Ruiz/ });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(shelf.queryByRole("button", { name: /Ask Ana/ })).toBeNull();
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Enter" });
  fireEvent.click(shelf.getByRole("button", { name: /Remove Ana/ }));
  const search = shelf.getByRole("combobox");
  fireEvent.change(search, { target: { value: "dan" } });
  await shelf.findByRole("option", { name: /Daniel Osei/ });
  fireEvent.keyDown(search, { key: "Enter" });
  expect(daemon.data.chat!.requests).toHaveLength(1);
  expect(daemon.data.chat!.state.conversations).toHaveLength(1);

  const realAsk = client.chatAskTeammate.bind(client);
  vi.spyOn(client, "chatAskTeammate").mockImplementationOnce(async (...args) => {
    await realAsk(...args);
    throw new Error("The reply was lost");
  });
  vi.spyOn(client, "chatAct").mockRejectedValueOnce(new Error("Withdrawal failed"));
  fireEvent.click(shelf.getByRole("button", { name: "Ask Daniel" }));
  await shelf.findByRole("alert");
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["submitted", "submitted"]);
  expect(daemon.data.chat!.requests?.[1]).toMatchObject({ to: { sub: "daniel" }, title: request.detail, text: "Include CSV." });

  pending.unmount();
  const resumed = open();
  const checking = await openShelf();
  fireEvent.click(checking.getByRole("button", { name: "Check and finish" }));
  const finish = await checking.findByRole("button", { name: "Finish withdrawal" });
  await waitFor(() => expect((finish as HTMLButtonElement).disabled).toBe(false));
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["submitted", "submitted"]);
  daemon.data.inbox = [{ ...request, set_aside: false, set_aside_at: null }];
  await act(() => sync.refresh());
  expect(checking.getByRole("button", { name: "Finish withdrawal" })).toBeTruthy();
  resumed.unmount();
  open();
  const reopened = await openShelf();
  fireEvent.click(reopened.getByRole("button", { name: "Finish withdrawal" }));
  await waitFor(() => expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["canceled", "submitted"]));
});

it("recovers a lost ask reply after the canceled original leaves the shelf", async () => {
  const { client, daemon, sync, open } = setup();
  const realAsk = client.chatAskTeammate.bind(client);
  vi.spyOn(client, "chatAskTeammate").mockImplementationOnce(async (...args) => {
    await realAsk(...args);
    throw new Error("The reply was lost");
  });
  const first = open();
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Ask someone else" }));
  fireEvent.click(await shelf.findByRole("option", { name: /Ana Ruiz/ }));
  fireEvent.click(shelf.getByRole("button", { name: "Ask Ana" }));
  await shelf.findByRole("alert");
  first.unmount();
  daemon.data.chat!.requests![0].state = "canceled";
  daemon.data.inbox = [];
  await act(() => sync.refresh());
  for (const other of [setup("other-org"), setup("org", "other-owner")]) {
    other.daemon.data.inbox = [];
    await act(() => other.sync.refresh());
    const view = other.open();
    expect(screen.queryByText(request.detail!)).toBeNull();
    view.unmount();
  }
  const resumed = open();
  const checking = await openShelf();
  expect(checking.getByText(request.detail!)).toBeTruthy();
  fireEvent.click(checking.getByRole("button", { name: "Check and finish" }));
  fireEvent.click(await checking.findByRole("button", { name: "Dismiss" }));
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["canceled", "submitted"]);
  expect(screen.queryByText(request.detail!)).toBeNull();
  resumed.unmount();
  open();
  expect(screen.queryByText(request.detail!)).toBeNull();
});

it("opens the assignee’s direct message with a draft about the request", async () => {
  const { daemon, store, open } = setup();
  let route: Route | undefined;
  open((next) => { route = next; });
  const shelf = await openShelf();
  fireEvent.click(shelf.getByRole("button", { name: "Message Sam" }));
  await waitFor(() => expect(route?.screen).toBe("chat"));
  if (route?.screen !== "chat") throw new Error("No direct message opened");
  const { conv } = route;
  expect(daemon.data.chat!.members[conv].map((p) => p.sub)).toEqual(["owner", "sam"]);
  const key = chatDraftKey(store.getState().chat, conv);
  function Draft() {
    const [text] = useDraftText(key);
    return <output>{text}</output>;
  }
  const draft = render(<Draft />);
  expect(within(draft.container).getByRole("status").textContent).toBe(request.detail);
  expect(daemon.chatSent).toEqual([]);
});

it("keeps the original when the selected person cannot take the plan in their conversation", async () => {
  const { daemon, open } = setup();
  Object.assign(daemon.data.chat!.requests![0], { offer: "plan", about: { plan: "d_export" } });
  open();
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Ask someone else" }));
  fireEvent.click(await shelf.findByRole("option", { name: /Ana Ruiz/ }));
  const confirm = shelf.getByRole("button", { name: "Ask Ana" });
  fireEvent.click(confirm);
  expect(await shelf.findByRole("alert")).toBeTruthy();
  expect(document.activeElement).toBe(confirm);
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["submitted"]);
});

it("lets the sender dismiss the notice if the original was taken up before withdrawal", async () => {
  const { client, daemon, sync, open } = setup();
  vi.spyOn(client, "chatAct").mockRejectedValueOnce(new Error("Withdrawal failed"));
  open();
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Ask someone else" }));
  fireEvent.click(await shelf.findByRole("option", { name: /Ana Ruiz/ }));
  fireEvent.click(shelf.getByRole("button", { name: "Ask Ana" }));
  await shelf.findByRole("alert");
  daemon.data.chat!.requests![0].state = "working";
  daemon.data.inbox = [{ ...request, set_aside: false, set_aside_at: null }];
  await act(() => sync.refresh());
  fireEvent.click(shelf.getByRole("button", { name: "Finish withdrawal" }));
  const dismiss = await shelf.findByRole("button", { name: "Dismiss" });
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["working", "submitted"]);
  fireEvent.click(dismiss);
  expect(shelf.queryByRole("button", { name: "Finish withdrawal" })).toBeNull();
  expect(shelf.queryByRole("button", { name: "Dismiss" })).toBeNull();
  // Dismissing that notice answers one set-aside, not every later one on the same request.
  daemon.data.inbox = [{ ...request, set_aside_at: "2026-12-27T09:00:00Z" }];
  await act(() => sync.refresh());
  expect(shelf.getByRole("button", { name: /Tidy the export docs/ }).closest("[data-alert]")).toBeTruthy();
});

it("keeps the original while queued and restores its actions after a definitive refusal", async () => {
  const { client, daemon, open } = setup();
  vi.spyOn(client, "chatAskTeammate")
    .mockImplementationOnce(async (conv, ask) => ({ conv, client_id: ask.client_id, state: "waiting" }))
    .mockRejectedValueOnce(new DaemonError("replacement_refused", "That teammate left the conversation.", 403));
  open();
  const shelf = await openShelf();
  fireEvent.click(await shelf.findByRole("button", { name: "Ask someone else" }));
  fireEvent.click(await shelf.findByRole("option", { name: /Ana Ruiz/ }));
  fireEvent.click(shelf.getByRole("button", { name: "Ask Ana" }));
  await shelf.findByRole("alert");
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["submitted"]);
  fireEvent.click(shelf.getByRole("button", { name: "Check and finish" }));
  expect(await shelf.findByRole("button", { name: "Ask someone else" })).toBeTruthy();
  expect(shelf.queryByRole("button", { name: "Check and finish" })).toBeNull();
  expect(daemon.data.chat!.requests?.map((r) => r.state)).toEqual(["submitted"]);
});
