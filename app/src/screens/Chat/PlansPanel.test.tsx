import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AnalysisDocDetail, SharedDesign } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import type { ChatConvDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { PlansPanel } from "./PlansPanel";

afterEach(cleanup);

const first = { conv: "first", type: "channel" };
const second = { conv: "second", type: "channel" };
const scope = { kind: "org", id: "acme" };
const firstPlan = { id: "first-plan", title: "Rebuild indexes", scope, kind: "plan", created_by: "me",
  source: { kind: "goal", ref: "v_first", session: "first-agent" } };
const secondPlan = { id: "second-plan", title: "Clean up old records", scope, kind: "plan" };
const question: InboxItemDTO = {
  kind: "question", agent_id: "first-agent", root_id: "first-agent", reason: "Waiting for you",
  detail: "Which index should we keep?", request_id: "question-1",
  choices: [{ id: "1", label: "Keep the new index" }],
};

function mount() {
  const daemon = new FakeDaemon({ inbox: [question] });
  const client = daemon.client();
  vi.spyOn(client, "docs").mockResolvedValue({ docs: [firstPlan, secondPlan] });
  vi.spyOn(client, "doc").mockImplementation(async (id): Promise<AnalysisDocDetail> => ({
    ...(id === firstPlan.id ? firstPlan : secondPlan), files: [], mentions: [], shared_with: [],
  }));
  const sharedDesign = vi.spyOn(client, "sharedDesign").mockResolvedValue({ lede: "Build a smaller index.", split: [], threads: [] } as unknown as SharedDesign);
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, org: "acme", me: { sub: "me" }, conversations: [first, second] } });
  store.dispatch({ type: "snapshot", workspaces: [], inbox: [question] });
  const to = (channel: ChatConvDTO) => inTestStore(
    <PlansPanel client={client} channel={channel} messages={[{ seq: 1, library: [{ doc: channel === first ? firstPlan.id : secondPlan.id, access: true }] }]}
      folded={false} onClose={() => {}} navigate={() => {}} />,
    store,
  );
  const view = render(to(first));
  return { client, daemon, sharedDesign, switchChannel: () => view.rerender(to(second)) };
}

it("answers a plan question once through the Inbox action when clicked twice", async () => {
  const { daemon } = mount();
  fireEvent.click(await screen.findByRole("button", { name: firstPlan.title }));
  const choice = await screen.findByRole("menuitem", { name: question.choices![0].label });
  act(() => {
    choice.click();
    choice.click();
  });
  await screen.findByText("Build a smaller index.");
  expect(daemon.requests.filter((request) => request.method === "POST" && request.path === "/inbox/first-agent/choose")).toHaveLength(1);
  await waitFor(() => expect(screen.queryByTestId("question-card")).toBeNull());
});

it("drops the old plan read and question failure after switching channels", async () => {
  const { client, sharedDesign, switchChannel } = mount();
  let read!: (design: SharedDesign) => void;
  let reject!: (error: Error) => void;
  sharedDesign.mockImplementationOnce(() => new Promise((resolve) => { read = resolve; }));
  vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((_, fail) => { reject = fail; }));
  fireEvent.click(await screen.findByRole("button", { name: firstPlan.title }));
  fireEvent.click(await screen.findByRole("menuitem", { name: question.choices![0].label }));
  switchChannel();
  const panel = screen.getByTestId("plans-panel");
  await act(async () => {
    read({ lede: "Old plan details", split: [] } as unknown as SharedDesign);
    reject(new Error("Old question failed"));
  });
  expect(within(panel).queryByText(firstPlan.title)).toBeNull();
  expect(within(panel).queryByText("Old plan details")).toBeNull();
  expect(within(panel).queryByRole("alert")).toBeNull();
  fireEvent.click(await within(panel).findByRole("button", { name: "1 drafting" }));
  expect(within(panel).getByRole("button", { name: secondPlan.title })).toBeTruthy();
});
