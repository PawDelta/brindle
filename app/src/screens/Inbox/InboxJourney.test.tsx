import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import { question } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";
import { resetTriage } from "./queue";

afterEach(cleanup);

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
