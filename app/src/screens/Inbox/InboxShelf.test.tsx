import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { waitingCount } from "../../store/appUpdates";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestContext } from "../../test/harness";
import { atPhase } from "../../test/planSteps";
import { InboxScreen } from "./InboxScreen";
import { InboxShelf } from "./InboxShelf";
import type { ShelfItem } from "./ShelfDetail";

afterEach(cleanup);

it("opens the selected approval from the waiting shelf", () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Approval requested", detail: "Audit log export",
    waiting_approval: { plan: "audit", version: 2, waiting_on: [{ sub: "ana" }], approved_by: [] },
  };
  render(<InboxShelf items={[item]} renderDetail={(selected) => <output data-testid="shelf-detail">{selected.waiting_approval.plan}</output>} />);

  fireEvent.click(screen.getByRole("button", { name: /Audit log export/ }));

  expect(screen.getByTestId("shelf-detail").textContent).toBe("audit");
});

it("opens a revision request with the plan and note, without author actions", async () => {
  const item: ShelfItem = {
    kind: "waiting_approval", reason: "Changes requested", detail: "Audit log export", doc: "ad_audit",
    waiting_approval: { plan: "ad_audit", version: 2, needs: "revision", requested: "Cover rollback.",
      waiting_on: [{ sub: "ana", name: "Ana" }], approved_by: [] },
  };
  const work: InboxItemDTO = {
    kind: "sent_work_request", reason: "Work requested", detail: "Check the export",
    request_id: "wr_export", to_person: { sub: "ana", name: "Ana" },
    created_at: Math.floor(Date.now() / 1000) - 2 * 86400, set_aside: true, set_aside_note: "After close",
  };
  const navigate = vi.fn();
  const daemon = new FakeDaemon({ inbox: [item, work] });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  const { rerender } = render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onNavigate={navigate} />,
    { store, client }, { daemon: true, sessions: true }));
  const shelf = within(await screen.findByRole("region", { name: "Sent to teammates" }));
  fireEvent.click(shelf.getByRole("button", { name: /Audit log export/ }));
  expect(shelf.queryByRole("button", { name: /Change approver|Withdraw/ })).toBeNull();
  expect(shelf.getByText("Cover rollback.")).toBeTruthy();
  expect(shelf.getByTestId("row-go")).toBeTruthy();
  const workRow = shelf.getByRole("button", { name: /Check the export.*Ana to do\s*· asked 2d ago/ });
  expect(waitingCount(store.getState())).toBe(0);
  expect(workRow.closest("[data-remind-state]")).toBeNull();
  expect(shelf.queryByText("After close")).toBeNull();
  fireEvent.click(workRow);
  expect(navigate).toHaveBeenCalledWith({ screen: "chat-request", request: "wr_export" });

  daemon.data.inbox = [{ kind: "team_waits_unavailable", reason: "Can't reach Team chat right now", read: true }];
  await act(() => sync.refresh());
  rerender(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onNavigate={navigate} session="session" />,
    { store, client }, { daemon: true, sessions: true }));
  expect(screen.queryByRole("region", { name: "Sent to teammates" })).toBeNull();
  expect(screen.getByText("Can't reach Team chat right now").getAttribute("role")).toBe("status");
  expect(screen.queryByText("Nothing sent to teammates right now")).toBeNull();
});

it("shows three previews and restores the expanded shelf's scroll position", () => {
  const items: ShelfItem[] = [1, 2, 3, 4, 5].map((plan) => ({
    kind: "waiting_approval", reason: "Approval requested", detail: `Plan ${plan}`,
    waiting_approval: { plan, version: 1, waiting_on: [{ sub: "ana" }], approved_by: [] },
  }));
  render(<InboxShelf items={items} renderDetail={() => null} />);
  const shelf = within(screen.getByRole("region", { name: /sent to teammates/i }));
  const toggle = shelf.getByRole("button", { name: /sent to teammates/i });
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
  const plan = atPhase({
    id: "audit", session: "session", title: "Audit log export", rev: 4, state: "open",
    markdown: "", lede: "", queued: 0, created_at: 1, split: [], decisions: [], sections: [],
    gate: { state: "waiting", required: 1, signed: 0, reviewers: [{ sub: "ana", required: true, status: "waiting" }] },
  }, "asking", 2);
  const daemon = new FakeDaemon({ inbox: [item] });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  onTestFinished(() => sync.stop());
  store.dispatch({ type: "account", account: { signed_in: true, subject: "owner", org_id: "org" } });
  vi.spyOn(client, "syncPlan").mockResolvedValue(plan);
  type Withdrawal = Awaited<ReturnType<DaemonClient["withdrawPlanAsk"]>>;
  let confirm!: (result: Withdrawal) => void;
  const response = new Promise<Withdrawal>((resolve) => { confirm = resolve; });
  let started!: () => void;
  const dispatched = new Promise<void>((resolve) => { started = resolve; });
  vi.spyOn(client, "withdrawPlanAsk").mockImplementation(() => {
    started();
    return response;
  });
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} />, { store, client }, { daemon: true, sessions: true }));
  const shelf = await screen.findByRole("region", { name: "Sent to teammates" });
  fireEvent.click(within(shelf).getByRole("button", { name: /Audit log export/ }));
  await act(async () => {
    fireEvent.click(within(shelf).getByRole("button", { name: "Withdraw" }));
    await dispatched;
  });

  daemon.data.inbox = [];
  await act(() => sync.refresh());
  expect(shelf.querySelector(".inbox-shelf-count")?.textContent).toBe("0");
  expect(within(shelf).queryByRole("status")).toBeNull();
  await act(async () => confirm({ plan_id: plan.id, rev: plan.rev, version: 2, phase: "draft", changed: true, plan: atPhase(plan, "draft") }));
  expect(within(shelf).getByRole("status")).toBeTruthy();
  expect(within(shelf).queryByRole("button", { name: "Withdraw" })).toBeNull();
  fireEvent.click(within(shelf).getByRole("button", { name: /Audit log export/ }));
  expect(screen.queryByRole("region", { name: "Sent to teammates" })).toBeNull();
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
  const shelf = screen.getByRole("region", { name: /sent to teammates/i });
  expect(within(shelf).getByRole("button", { name: /Audit log/ }).dataset.arrived).toBe("true");
  expect(document.querySelector(".inbox-shelf-flight")?.getAttribute("aria-hidden")).toBe("true");
  await act(async () => finishFlight());
  expect(document.querySelector(".inbox-shelf-flight")).toBeNull();
  expect(screen.queryByTestId("inbox-team")).toBeNull();
  expect(waitingCount(store.getState())).toBe(0);

  queue.scrollTop = 75;
  const toggle = within(shelf).getByRole("button", { name: /sent to teammates/i });
  fireEvent.click(toggle);
  fireEvent.click(toggle);
  expect(queue.scrollTop).toBe(75);

  vi.spyOn(client, "inbox").mockRejectedValueOnce(new Error("Read failed"));
  await act(() => sync.refresh());
  expect(within(shelf).getByRole("button", { name: /Audit log/ })).toBeTruthy();

  daemon.data.inbox = [{ kind: "signed_off", reason: "Signed off", doc: "audit", detail: plan.detail }];
  await act(() => sync.refresh());
  expect(screen.queryByRole("region", { name: "Sent to teammates" })).toBeNull();
  expect(screen.getByTestId("inbox-row").dataset.new).toBe("true");
});
