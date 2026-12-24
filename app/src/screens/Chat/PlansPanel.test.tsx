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

function mount(otherPlanInFirst = false) {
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
  const to = (channel: ChatConvDTO) => {
    const linked = channel !== first ? [secondPlan] : otherPlanInFirst ? [firstPlan, secondPlan] : [firstPlan];
    return inTestStore(
      <PlansPanel client={client} channel={channel} messages={[{ seq: 1, library: linked.map(({ id }) => ({ doc: id, access: true })) }]}
        folded={false} onClose={() => {}} navigate={() => {}} />,
      store,
    );
  };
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

it("shows a comment's recorded time and attachments and the files behind a possible clash", async () => {
  const { sharedDesign } = mount(true);
  const sharedFile = "segment/writer.py";
  const at = 1_800_000_000;
  sharedDesign.mockImplementation(async (id) => ({
    lede: "",
    split: [{ id: "step", title: "Update the writer", files: [sharedFile, `${id}/only-here.py`] }],
    threads: id === firstPlan.id ? [{
      id: 1, author: "reviewer", author_name: "Maya", kind: "comment", status: "open", at,
      text: "Can we keep the old index?", attachments: ["index-notes.txt"],
      anchor: { kind: "section" }, rev: 1,
    }] : [],
  }) as unknown as SharedDesign);

  fireEvent.click(await screen.findByRole("button", { name: firstPlan.title }));
  const comments = within(await screen.findByRole("region", { name: "Open comments" }));
  const author = comments.getByText("Maya").parentElement;
  expect(author?.querySelector("time")?.dateTime).toBe(new Date(at * 1000).toISOString());
  expect(comments.getByText("index-notes.txt")).toBeTruthy();
  const clashes = within(await screen.findByRole("region", { name: "Could clash with" }));
  expect(clashes.getByRole("button", { name: secondPlan.title })).toBeTruthy();
  expect(clashes.getByText(sharedFile)).toBeTruthy();
  expect(clashes.queryByText(`${secondPlan.id}/only-here.py`)).toBeNull();
});

it("names only the reviewer who still owes an approval after a plan is sent back", async () => {
  const { client, sharedDesign } = mount(true);
  const at = Date.now() / 1000 - 3 * 86_400;
  vi.mocked(client.doc).mockImplementation(async (id) => ({
    ...(id === secondPlan.id ? secondPlan : firstPlan), files: [], mentions: [], shared_with: [],
    design: id === secondPlan.id ? { rev: 2, reviewers: [{ sub: "u_tomas" }, { sub: "u_wei" }] } : undefined,
  }));
  vi.spyOn(client, "sharedDesignHistory").mockResolvedValue({
    events: [{ id: "changes", kind: "changes", actor: "u_tomas", at, rev: 2, version: 2 }],
  });
  sharedDesign.mockResolvedValue({ lede: "Clean up old records.", split: [], threads: [],
    teammate_names: { u_tomas: "Tomás", u_wei: "Wei Chen" } } as unknown as SharedDesign);

  const stuck = await screen.findByRole("heading", { name: "Stuck" });
  fireEvent.click(within(stuck.parentElement!).getByRole("button", { name: secondPlan.title }));
  expect(await screen.findByText("Wei Chen hasn't approved it yet.")).toBeTruthy();
});
