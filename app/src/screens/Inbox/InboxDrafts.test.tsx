import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { DaemonError } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { question, paneEscalation } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { useInboxDraft } from "./inboxDrafts";
import { InboxScreen } from "./InboxScreen";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

function Editor({ revision }: { revision: number }) {
  const draft = useInboxDraft({ item: "review:csv", revision });
  return <textarea aria-label="Review note" {...draft.textarea} />;
}

it("restores a draft and its selection when reopening the same item and revision", () => {
  const { rerender } = render(<Editor revision={2} />);
  const box = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(box, { target: { value: "Keep the totals column" } });
  box.focus();
  box.setSelectionRange(9, 15);
  fireEvent.select(box);

  rerender(null);
  rerender(<Editor revision={2} />);

  const reopened = screen.getByRole<HTMLTextAreaElement>("textbox");
  expect(reopened.value).toBe("Keep the totals column");
  expect([reopened.selectionStart, reopened.selectionEnd]).toEqual([9, 15]);

  rerender(<Editor revision={3} />);
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
});

it("returns to the open Inbox row, scroll position and draft when the screen remounts", async () => {
  const second = { ...question, agent_id: "second", request_id: "second", detail: "Pick a release date" };
  const third = { ...question, agent_id: "third", request_id: "third", detail: "Pick a branch" };
  const daemon = new FakeDaemon({ inbox: [question, second, third] });
  const { client, store, sync } = connectDaemon(daemon);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state: { on: false } });
  const view = () => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { client, store }, { daemon: true, sessions: true }));
  const first = view();
  await act(() => sync.refresh());
  const row = screen.getAllByTestId("inbox-row")[1];
  const key = row.dataset.key;
  fireEvent.click(within(row).getByTestId("row-summary"));

  const box = within(row).getByTestId<HTMLTextAreaElement>("answer-box");
  box.focus();
  fireEvent.change(box, { target: { value: "Release next Tuesday" } });
  box.setSelectionRange(8, 12, "backward");
  fireEvent.select(box);
  screen.getByLabelText("Queue").scrollTop = 147;
  first.unmount();

  const returned = view();
  const reopened = screen.getByTestId<HTMLTextAreaElement>("answer-box");
  expect(reopened.closest("[data-testid=inbox-row]")?.getAttribute("data-key")).toBe(key);
  expect(reopened.value).toBe("Release next Tuesday");
  expect([reopened.selectionStart, reopened.selectionEnd, reopened.selectionDirection]).toEqual([8, 12, "backward"]);
  expect(screen.getByLabelText("Queue").scrollTop).toBe(147);

  returned.unmount();
  daemon.data.inbox = [question, third];
  await act(() => sync.refresh());
  view();
  expect(screen.getAllByTestId("inbox-row")[1].dataset.open).toBe("true");
});

it("keeps the focused draft through an arrival outside the session filter and returns after deciding", async () => {
  const asked = { ...question, root_id: "sup1" };
  const arrival = { ...paneEscalation, root_id: "another-session" };
  const daemon = new FakeDaemon({ inbox: [asked] });
  const { client, store, sync } = connectDaemon(daemon);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state: { on: false } });
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} session="sup1" />, { client, store }, { daemon: true, sessions: true }));
  await act(() => sync.refresh());

  const box = screen.getByTestId<HTMLTextAreaElement>("answer-box");
  box.focus();
  fireEvent.change(box, { target: { value: "Use the later snapshot" } });
  box.setSelectionRange(8, 13, "backward");
  fireEvent.select(box);

  daemon.data.inbox = [arrival, asked];
  await act(() => sync.refresh());
  const notice = screen.getByTestId("permission-notice");
  expect(document.activeElement).toBe(box);
  expect([box.selectionStart, box.selectionEnd, box.selectionDirection]).toEqual([8, 13, "backward"]);
  expect(screen.queryByTestId("permission-card")).toBeNull();

  let confirm!: () => void;
  vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((resolve) => { confirm = () => resolve({}); }));
  fireEvent.click(notice);
  const card = screen.getByTestId("permission-card");
  expect(document.activeElement).toBe(card);
  fireEvent.click(within(card).getByRole("button", { name: "Allow once" }));
  expect(screen.getByTestId("permission-card")).toBe(card);
  daemon.data.inbox = [asked];
  await act(async () => confirm());
  expect(screen.queryByTestId("permission-card")).toBeNull();
  expect(document.activeElement).toBe(box);
  expect(box.value).toBe("Use the later snapshot");
  expect([box.selectionStart, box.selectionEnd, box.selectionDirection]).toEqual([8, 13, "backward"]);
});

it("keeps a pending answer visible until a conflict and shows the saved draft when handled elsewhere", async () => {
  const daemon = new FakeDaemon({ inbox: [question] });
  const { client, store, sync } = connectDaemon(daemon);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state: { on: false } });
  const view = () => render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { client, store }, { daemon: true, sessions: true }));
  const { unmount } = view();
  await act(() => sync.refresh());

  let reject!: (reason: Error) => void;
  vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((_, fail) => { reject = fail; }));
  const box = screen.getByTestId<HTMLTextAreaElement>("answer-box");
  fireEvent.change(box, { target: { value: "Use the current revision" } });
  fireEvent.keyDown(box, { key: "Enter" });
  daemon.data.inbox = [];
  await act(() => sync.refresh());
  expect(screen.getByTestId("answer-box")).toBe(box);

  unmount();
  await act(async () => reject(new DaemonError("conflict", "that question is no longer waiting for this answer", 409)));
  view();
  expect(screen.queryByTestId("answer-box")).toBeNull();
  expect(screen.queryByTestId("inbox-line")).toBeNull();
  const notice = screen.getByRole("status");
  expect(notice.textContent).toContain("Use the current revision");
  fireEvent.click(within(notice).getByRole("button", { name: "Dismiss" }));
  expect(notice.isConnected).toBe(false);
});

it("holds a pending question in its place when the feed drops it before confirmation", async () => {
  const second = { ...question, agent_id: "second", request_id: "second" };
  const third = { ...question, agent_id: "third", request_id: "third" };
  const daemon = new FakeDaemon({ inbox: [question, second, third] });
  const { client, store, sync } = connectDaemon(daemon);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "chat_state", state: { on: false } });
  let confirm!: () => void;
  vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((resolve) => { confirm = () => resolve({}); }));
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { client, store }, { daemon: true, sessions: true }));
  await act(() => sync.refresh());
  const [first, sending, next] = screen.getAllByTestId("inbox-row");
  fireEvent.click(within(sending).getByTestId("row-summary"));
  const box = within(sending).getByTestId<HTMLTextAreaElement>("answer-box");
  fireEvent.change(box, { target: { value: "Ship on Tuesday" } });
  fireEvent.keyDown(box, { key: "Enter" });
  expect(within(sending).getByTestId<HTMLButtonElement>("row-later").disabled).toBe(true);
  fireEvent.keyDown(window, { key: "h" });
  expect(screen.queryByTestId("later-menu")).toBeNull();
  daemon.data.inbox = [question, third];
  await act(() => sync.refresh());
  expect(screen.getAllByTestId("inbox-row").map((row) => row.dataset.key)).toEqual([first.dataset.key, sending.dataset.key, next.dataset.key]);
  expect(box.isConnected).toBe(true);

  await act(async () => confirm());
  expect(sending.isConnected).toBe(false);
  expect(next.dataset.open).toBe("true");
});
