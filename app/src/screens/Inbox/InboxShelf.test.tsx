import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import { teamNews, waitingCount } from "../../store/appUpdates";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";
import { InboxShelf } from "./InboxShelf";
import type { ShelfItem } from "./ShelfDetail";

afterEach(cleanup);

it("opens the selected approval from the waiting shelf", () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
    waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana" }], approved_by: [] },
  };
  render(<InboxShelf items={[item]} renderDetail={(selected, mode) => <output data-testid="shelf-detail">{selected.waiting_approval.plan}:{mode}</output>} />);

  fireEvent.click(screen.getByRole("button", { name: /Audit log export/ }));

  expect(screen.getByTestId("shelf-detail").textContent).toBe("audit:details");
});

it("shows three previews and restores the expanded shelf's scroll position", () => {
  const items: ShelfItem[] = [1, 2, 3, 4, 5].map((plan) => ({
    kind: "waiting_approval", reason: "Approval requested", detail: `Plan ${plan}`,
    waiting_approval: { plan, version: 1, waiting_on: [{ sub: "ana" }], approved_by: [] },
  }));
  render(<InboxShelf items={items} renderDetail={() => null} />);
  const shelf = within(screen.getByRole("region", { name: /waiting on/i }));
  const toggle = shelf.getByRole("button", { name: /waiting on/i });
  const body = document.getElementById(toggle.getAttribute("aria-controls")!)!;
  expect(within(body).getAllByRole("button", { name: /Plan/ })).toHaveLength(3);
  fireEvent.click(shelf.getByRole("button", { name: "Show 2 more" }));
  expect(within(body).getAllByRole("button", { name: /Plan/ })).toHaveLength(5);
  body.scrollTop = 80;
  fireEvent.click(toggle);
  body.scrollTop = 0;
  fireEvent.click(toggle);
  expect(body.scrollTop).toBe(80);
});

it("shows the withdrawal receipt when the last wait disappears before the action resolves", async () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
    waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana" }], approved_by: [] },
  };
  let confirm!: () => void;
  const action = new Promise<void>((resolve) => { confirm = resolve; });
  function Detail({ item: shown, onClose }: { item: ShelfItem; onClose(): void }) {
    const [confirmed, setConfirmed] = useState(false);
    return confirmed ? <div role="status" data-plan={shown.waiting_approval.plan}>
      <button type="button" onClick={onClose}>Close receipt</button>
    </div> : <button type="button" onClick={async () => { await action; setConfirmed(true); }}>Withdraw</button>;
  }
  const draw = (items: ShelfItem[]) => <InboxShelf items={items}
    renderDetail={(selected, _mode, onClose) => <Detail item={selected} onClose={onClose} />} />;
  const { rerender } = render(draw([item]));
  fireEvent.click(screen.getByRole("button", { name: /Audit log export/ }));
  fireEvent.click(screen.getByRole("button", { name: "Withdraw" }));

  rerender(draw([]));
  await act(async () => confirm());

  const receipt = screen.getByRole("status");
  expect(receipt.dataset.plan).toBe("audit");
  const shelf = screen.getByRole("region", { name: "You're waiting on" });
  expect(shelf.querySelector(".inbox-shelf-count")?.textContent).toBe("0");
  fireEvent.click(within(receipt).getByRole("button"));
  expect(screen.queryByRole("region", { name: "You're waiting on" })).toBeNull();
});

it("moves a handed-off plan out of the queue, keeps it on a failed read, and shows the reply as new", async () => {
  const plan: InboxItemDTO = { kind: "visual", visual_kind: "plan", visual_id: "v_audit", reason: "Plan ready", detail: "Audit log" };
  const approval: ShelfItem = { kind: "waiting_approval", inbox_group: "from_team", reason: "Approval requested", detail: plan.detail,
    doc: "audit", waiting_approval: { plan: "v_audit", version: 1, waiting_on: [{ sub: "ana" }], approved_by: [] } };
  const daemon = new FakeDaemon({ inbox: [plan] });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { store, client }, { daemon: true, sessions: true }));
  const source = within(await screen.findByTestId("inbox-row")).getByTestId("row-summary");
  const queue = screen.getByLabelText("Queue");
  let finishFlight!: () => void;
  const animation = new Promise<void>((resolve) => { finishFlight = resolve; });
  const original = Object.getOwnPropertyDescriptor(Element.prototype, "animate");
  Object.defineProperty(Element.prototype, "animate", { configurable: true, value: () => ({ finished: animation, cancel: finishFlight }) });
  onTestFinished(() => {
    if (original) Object.defineProperty(Element.prototype, "animate", original);
    else Reflect.deleteProperty(Element.prototype, "animate");
  });
  vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
  onTestFinished(() => { vi.unstubAllGlobals(); });
  const bounds = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this === source) return new DOMRect(20, 30, 300, 45);
    if (this === queue) return new DOMRect(20, 0, 400, 400);
    if (this.hasAttribute("data-shelf-body")) return new DOMRect(20, 500, 400, 100);
    if (this.hasAttribute("data-shelf-key")) return new DOMRect(20, 510, 160, 45);
    return new DOMRect();
  });
  onTestFinished(() => bounds.mockRestore());

  daemon.data.inbox = [approval];
  await act(() => sync.refresh());
  const shelf = screen.getByRole("region", { name: /waiting on/i });
  expect(within(shelf).getByRole("button", { name: /Audit log/ }).dataset.arrived).toBe("true");
  expect(document.querySelector(".inbox-shelf-flight")?.getAttribute("aria-hidden")).toBe("true");
  await act(async () => finishFlight());
  expect(document.querySelector(".inbox-shelf-flight")).toBeNull();
  expect(screen.queryByTestId("inbox-team")).toBeNull();
  expect(waitingCount(store.getState())).toBe(0);
  expect(teamNews(store.getState())).toBe(false);

  queue.scrollTop = 75;
  const toggle = within(shelf).getByRole("button", { name: /waiting on/i });
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  expect(queue.scrollTop).toBe(75);

  vi.spyOn(client, "inbox").mockRejectedValueOnce(new Error("Read failed"));
  await act(() => sync.refresh());
  expect(within(shelf).getByRole("button", { name: /Audit log/ })).toBeTruthy();

  daemon.data.inbox = [{ kind: "signed_off", reason: "Signed off", doc: "audit", detail: plan.detail }];
  await act(() => sync.refresh());
  expect(screen.queryByRole("region", { name: "You're waiting on" })).toBeNull();
  expect(screen.getByTestId("inbox-row").dataset.new).toBe("true");
});
