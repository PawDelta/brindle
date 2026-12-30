import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useState } from "react";
import type { AnalysisDocDetail, DaemonClient, SharedDesign } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { InboxItemDTO } from "../../api/schema";
import { LibraryRail } from "../../components/LibraryRail";
import type { Route } from "../../routes";
import type { ChatConvDTO } from "../../store/chat";
import { libraryChanged } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { DocsView } from "../Knowledge/DocsView";
import { PlansPanel } from "./PlansPanel";

afterEach(cleanup);

const first = { conv: "first", type: "channel" };
const second = { conv: "second", type: "channel" };
const scope = { kind: "org", id: "acme" };
const firstPlan = { id: "first-plan", title: "Rebuild indexes", scope, kind: "plan", created_by: "me",
  source: { kind: "goal", ref: "v_first", session: "first-agent" } };
const secondPlan = { id: "second-plan", title: "Clean up old records", scope, kind: "plan" };
const team = { id: "search", name: "Search" };
const teamPlan = { id: "team-plan", title: "Library plan title", scope: { kind: "group", id: team.id }, kind: "plan" };
const titleOnly = { id: "locked-plan", title: "Title for channel members", can_open: false } as const;
const staleTeamPlan = { ...teamPlan, id: titleOnly.id, title: "Old Library title" };
const question: InboxItemDTO = {
  kind: "question", agent_id: "first-agent", root_id: "first-agent", reason: "Waiting for you",
  detail: "Which index should we keep?", request_id: "question-1",
  choices: [{ id: "1", label: "Keep the new index" }],
};

function mount({ otherPlanInFirst = false, sameSession = false, withTeam = false, prepare }: {
  otherPlanInFirst?: boolean; sameSession?: boolean; withTeam?: boolean; prepare?: (client: DaemonClient) => void;
} = {}) {
  const state = { on: true, org: "acme", me: { sub: "me" }, conversations: [first, second] };
  const daemon = new FakeDaemon({ inbox: [question], chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [],
    ...(withTeam && { channelTeams: { first: [team] }, channelPlans: { first: [
      { id: teamPlan.id, title: "Server plan title", stage: "building", can_open: true }, titleOnly,
    ] } }),
  } });
  const client = daemon.client();
  const other = sameSession ? { ...secondPlan, created_by: firstPlan.created_by,
    source: { ...firstPlan.source, ref: "v_second" } } : secondPlan;
  const docs = [firstPlan, other, teamPlan, ...(withTeam ? [staleTeamPlan] : [])];
  vi.spyOn(client, "docs").mockResolvedValue({ docs });
  vi.spyOn(client, "doc").mockImplementation(async (id): Promise<AnalysisDocDetail> => ({
    ...docs.find((doc) => doc.id === id)!, files: [], mentions: [], shared_with: [],
    ...([teamPlan.id, staleTeamPlan.id].includes(id) && { verdict: { approved: true } }),
  }));
  const sharedDesign = vi.spyOn(client, "sharedDesign").mockResolvedValue({ lede: "Build a smaller index.", split: [], threads: [] } as unknown as SharedDesign);
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state });
  store.dispatch({ type: "snapshot", workspaces: [], inbox: [question] });
  const to = (channel: ChatConvDTO) => {
    const linked = channel.conv !== first.conv ? [secondPlan] : otherPlanInFirst ? [firstPlan, secondPlan] : [firstPlan];
    return inTestStore(
      <PlansPanel client={client} channel={channel} messages={[{ seq: 1, library: linked.map(({ id }) => ({ doc: id, access: true })) }]}
        folded={false} onClose={() => {}} navigate={() => {}} />,
      store,
    );
  };
  prepare?.(client);
  const view = render(to(first));
  const showChannel = (channel: ChatConvDTO) => {
    store.dispatch({ type: "chat_conv", conv: channel.conv, row: channel });
    view.rerender(to(channel));
  };
  return { client, daemon, sharedDesign, store, showChannel, view };
}

it("places the handover picker between Build and Release for an owned plan in the panel", async () => {
  mount({ prepare(client) {
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), api_version: "1.1" }));
    vi.spyOn(client, "account").mockResolvedValue({ subject: "me", org_id: "acme" } as Awaited<ReturnType<DaemonClient["account"]>>);
    vi.mocked(client.doc).mockResolvedValue({ ...firstPlan, files: [], mentions: [], shared_with: [],
      verdict: { approved: true }, design: { rev: 1, ownership: {
        author: { id: "me" }, owner: { id: "me" }, can: { build: true, assign: true, release: true },
      } } });
  } });
  const panel = within(screen.getByTestId("plans-panel"));
  fireEvent.click(await panel.findByRole("button", { name: firstPlan.title }));
  await panel.findByRole("button", { name: "Build" });
  const controls = screen.getByTestId("plans-panel").querySelector<HTMLElement>('[data-field="ownership-actions"]')!;
  expect(within(controls).getAllByRole("button").map((control) => control.textContent))
    .toEqual(["Build", "Ask a teammate", "Release"]);
});

it("keeps an open plan's Mark shipped off what it last read once the plan can't be read again", async () => {
  const { client } = mount({ prepare(client) {
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), api_version: "1.1" }));
    vi.spyOn(client, "account").mockResolvedValue({ subject: "me", org_id: "acme" } as Awaited<ReturnType<DaemonClient["account"]>>);
    vi.mocked(client.doc).mockResolvedValue({ ...firstPlan, files: [], mentions: [], shared_with: [],
      verdict: { approved: true }, design: { rev: 1, ownership: {
        author: { id: "me" }, owner: { id: "me" }, can: { move: ["shipped"] },
      } } });
  } });
  const panel = within(screen.getByTestId("plans-panel"));
  fireEvent.click(await panel.findByRole("button", { name: firstPlan.title }));
  const mark = await panel.findByRole<HTMLButtonElement>("button", { name: "Mark shipped" });
  vi.mocked(client.doc).mockRejectedValue(new DaemonError("unavailable", "offline", 503));
  await act(async () => libraryChanged());
  await waitFor(() => expect(mark.disabled).toBe(true));
});

it("uses a channel plan link outside the loaded messages in both Plans and its Board", async () => {
  const repo = "/repo/search";
  const channel = { ...first, name: "Search", links: [{ kind: "repo", address: "example/search", repo_root: repo }] };
  const personal = { id: "personal", title: "Personal experiments", kind: "plan", scope: { kind: "user", id: "me" } };
  const plans = [firstPlan, secondPlan, teamPlan, personal];
  const messages = [{ seq: 1, text: "The recent conversation" }];
  const state = { on: true, org: "acme", me: { sub: "me" }, conversations: [channel, second] };
  const client = new FakeDaemon({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [],
    channelTeams: { first: [team] }, channelPlans: { first: [{ id: firstPlan.id, title: firstPlan.title, stage: "drafting", can_open: true }, titleOnly] },
  } }).client();
  vi.spyOn(client, "docs").mockResolvedValue({ docs: plans });
  vi.spyOn(client, "doc").mockImplementation(async (id) => {
    return { ...plans.find((plan) => plan.id === id)!, files: [], mentions: [], shared_with: [] };
  });
  vi.spyOn(client, "chatMessages").mockResolvedValue({ messages, head: 1 });
  vi.spyOn(client, "chatProposals").mockImplementation(async (conv) => ({ proposals: conv === channel.conv
    ? [{ proposal: "outside-proposal", conv, what: "backlog_item", title: "Measure query latency" }] : [] }));
  vi.spyOn(client, "sharedDesign").mockImplementation(async (id) => ({
    id, title: teamPlan.title, lede: "", markdown: "", split: [], threads: [], sections: [], decisions: [],
    me: "me", rev: 1, created_at: 0, queued: 0, session: "", state: "open", can_comment: true,
  }));
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state });

  function App() {
    const [route, navigate] = useState<Route>({ screen: "chat", conv: channel.conv });
    return route.screen === "knowledge" ? <>
      <LibraryRail route={route} navigate={navigate} onBack={() => {}} />
      <DocsView client={client} repo={repo} conv={route.conv} channelPlans={route.channelPlans}
        onPickChannel={(channelPlans) => navigate({ ...route, channelPlans })} />
    </> : <PlansPanel client={client} channel={channel} messages={messages} folded={false} onClose={() => {}} navigate={navigate} />;
  }
  render(inTestStore(<App />, store));
  const panel = screen.getByTestId("plans-panel");
  await within(panel).findByText(titleOnly.title);
  const titles = within(panel).getAllByRole("button").map((button) => button.textContent);
  expect(titles).toEqual(expect.arrayContaining([firstPlan.title, teamPlan.title]));
  expect(titles).not.toContain(secondPlan.title);
  fireEvent.click(within(panel).getByRole("button", { name: "Board" }));
  const board = await screen.findByTestId("library-board");
  await within(board).findByText(teamPlan.title);
  await within(board).findByText(firstPlan.title);
  const cards = () => [...board.querySelectorAll("[data-card]")].map((card) => card.getAttribute("data-card"));
  expect(cards().sort()).toEqual([firstPlan.id, teamPlan.id].sort());
  expect(await within(board).findByTestId("library-proposal")).toBeTruthy();
  const unavailable = within(board).getByText(titleOnly.title);
  expect(unavailable.closest("li")?.textContent).toBe(titleOnly.title);
  expect(unavailable.closest("button, a, [data-card]")).toBeNull();
  fireEvent.click(unavailable);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByTestId("library-board")).toBe(board);
  fireEvent.click(within(board).getByText(teamPlan.title).closest("button")!);
  const task = within(screen.getByRole("dialog"));
  fireEvent.change(await task.findByRole("textbox", { name: "Plan comment" }), { target: { value: "Still checking the rollout." } });
  fireEvent.click(task.getByRole("button", { name: "Close task window" }));
  const view = within(screen.getByTestId("docs"));
  fireEvent.click(view.getByRole("button", { name: "List" }));
  fireEvent.click(view.getByRole("button", { name: "Board" }));
  fireEvent.click(within(screen.getByTestId("library-board")).getByText(teamPlan.title).closest("button")!);
  const reopened = within(screen.getByRole("dialog"));
  expect((await reopened.findByRole<HTMLTextAreaElement>("textbox", { name: "Plan comment" })).value).toBe("Still checking the rollout.");
  fireEvent.click(reopened.getByRole("button", { name: "Close task window" }));
  const search = view.getByRole("searchbox");
  fireEvent.change(search, { target: { value: titleOnly.title } });
  const filteredBoard = within(screen.getByTestId("library-board"));
  expect(filteredBoard.getByText(titleOnly.title)).toBeTruthy();
  expect(filteredBoard.queryByText(teamPlan.title)).toBeNull();
  await waitFor(() => expect(view.getByRole("status").textContent).toMatch(/^1\b/));
  fireEvent.change(search, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: /← # Search/ }));
  fireEvent.click(within(screen.getByTestId("plans-panel")).getByRole("button", { name: "Board" }));
  fireEvent.click(screen.getByRole("button", { name: "All plans" }));
  const all = await screen.findByTestId("library-board");
  await within(all).findByText(personal.title);
  expect(within(all).getByText(secondPlan.title)).toBeTruthy();
  expect(within(all).getByText("# Search", { selector: "span" })).toBeTruthy();
  fireEvent.change(within(all).getByRole("combobox", { name: "Board channel" }), { target: { value: channel.conv } });
  await waitFor(() => expect(screen.getByTestId("library-board").querySelectorAll("[data-card]")).toHaveLength(2));
});

it("does not match a question by session when another readable plan is outside the current view", async () => {
  const { client, store, view } = mount({ sameSession: true });
  const panel = within(screen.getByTestId("plans-panel"));
  await waitFor(() => {
    expect(panel.queryByRole("button", { name: /drafting/ }) ?? panel.queryByRole("button", { name: firstPlan.title })).toBeTruthy();
  });
  fireEvent.click(await panel.findByRole("button", { name: firstPlan.title }));
  await panel.findByText("Build a smaller index.");
  expect.soft(panel.queryByText(question.detail!)).toBeNull();
  view.unmount();

  render(inTestStore(<DocsView client={client} conv={first.conv} />, store));
  const board = within(await screen.findByTestId("library-board"));
  await board.findByText(secondPlan.title);
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: firstPlan.title } });
  expect(board.queryByText(secondPlan.title)).toBeNull();
  fireEvent.click(board.getByText(firstPlan.title).closest("button")!);
  const task = within(screen.getByTestId("board-task-window"));
  expect(task.queryByRole("button", { name: "Answer" })).toBeNull();
});

it("keeps a drafted Board answer while refreshed Library records are pending", async () => {
  const { client, store, view } = mount();
  view.unmount();
  render(inTestStore(<DocsView client={client} conv={first.conv} />, store));
  const board = within(await screen.findByTestId("library-board"));
  fireEvent.click((await board.findByText(firstPlan.title)).closest("button")!);
  const task = within(screen.getByTestId("board-task-window"));
  fireEvent.click(await task.findByRole("button", { name: "Answer" }));
  fireEvent.click(task.getByTestId("question-other"));
  const answer = task.getByRole<HTMLTextAreaElement>("textbox", { name: "Your answer" });
  fireEvent.change(answer, { target: { value: "Keep both indexes during rollout." } });

  const record = await client.doc(firstPlan.id);
  let finish!: () => void;
  vi.mocked(client.doc).mockImplementationOnce(() => new Promise((resolve) => { finish = () => resolve(record); }));
  const updated = { ...secondPlan, title: "Remove old records once verified" };
  vi.mocked(client.docs).mockResolvedValue({ docs: [firstPlan, updated, teamPlan] });
  await act(async () => libraryChanged());
  try {
    expect(board.getByText(updated.title)).toBeTruthy();
    expect(task.getByRole("textbox", { name: "Your answer" })).toBe(answer);
    expect(answer.value).toBe("Keep both indexes during rollout.");
  } finally {
    await act(async () => finish());
  }
});

it("keeps an open plan and its typed answer through a failed re-read, and says when the plans can't be read at all", async () => {
  const { client, sharedDesign, view } = mount();
  sharedDesign.mockRejectedValueOnce(new DaemonError("rate_limited", "busy", 429));
  fireEvent.click(await screen.findByRole("button", { name: firstPlan.title }));
  expect(await within(screen.getByTestId("plans-panel")).findByRole("status")).toBeTruthy();
  fireEvent.click(await screen.findByTestId("question-other"));
  const answer = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Your answer" });
  fireEvent.change(answer, { target: { value: "Keep both indexes during rollout." } });
  vi.mocked(client.docs).mockRejectedValue(new DaemonError("unreachable", "Offline", 0));
  await act(async () => libraryChanged());
  expect(screen.getByRole("textbox", { name: "Your answer" })).toBe(answer);
  expect(answer.value).toBe("Keep both indexes during rollout.");
  view.unmount();
  mount({ prepare: (client) => { vi.mocked(client.docs).mockRejectedValue(new DaemonError("unreachable", "Offline", 0)); } });
  expect(await within(screen.getByTestId("plans-panel")).findByRole("alert")).toBeTruthy();
});

it("groups an unlinked team plan from the Library and puts the unavailable title last without an action", async () => {
  mount({ withTeam: true });
  const card = await screen.findByRole("button", { name: teamPlan.title });
  const title = await screen.findByText(titleOnly.title);
  expect(within(screen.getByRole("region", { name: "Next" })).getByRole("button", { name: teamPlan.title })).toBe(card);
  expect(card.compareDocumentPosition(title)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  expect(title.closest("a, button, [role=link]")).toBeNull();
  expect(screen.queryByText("Server plan title")).toBeNull();
  expect(screen.queryByText(staleTeamPlan.title)).toBeNull();
});

it("keeps the last listing during a failed refresh and drops its titles when access ends", async () => {
  const { client, store, showChannel } = mount({ withTeam: true });
  const title = await screen.findByText(titleOnly.title);
  vi.spyOn(client, "chatChannelPlans").mockRejectedValueOnce(new DaemonError("unreachable", "Offline", 0));
  await act(async () => showChannel({ ...first, head: 2 }));
  expect(screen.getByText(titleOnly.title)).toBe(title);
  vi.mocked(client.chatChannelPlans).mockRejectedValueOnce(new DaemonError("http", "Not found", 404));
  await act(async () => showChannel({ ...first, head: 3 }));
  expect(screen.getByText(titleOnly.title)).toBe(title);
  await act(async () => store.dispatch({ type: "chat_conv", conv: first.conv, row: null }));
  expect(screen.queryByText(titleOnly.title)).toBeNull();
  expect(screen.queryByRole("button", { name: teamPlan.title })).toBeNull();
});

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
  let reveal!: (listing: Awaited<ReturnType<DaemonClient["chatChannelPlans"]>>) => void;
  const { client, sharedDesign, showChannel } = mount({ prepare: (client) => {
    vi.spyOn(client, "chatChannelPlans").mockImplementationOnce(() => new Promise((resolve) => { reveal = resolve; }));
  } });
  let read!: (design: SharedDesign) => void;
  let reject!: (error: Error) => void;
  sharedDesign.mockImplementationOnce(() => new Promise((resolve) => { read = resolve; }));
  vi.spyOn(client, "inboxAction").mockImplementation(() => new Promise((_, fail) => { reject = fail; }));
  fireEvent.click(await screen.findByRole("button", { name: firstPlan.title }));
  fireEvent.click(await screen.findByRole("menuitem", { name: question.choices![0].label }));
  showChannel(second);
  const panel = screen.getByTestId("plans-panel");
  await act(async () => {
    read({ lede: "Old plan details", split: [] } as unknown as SharedDesign);
    reject(new Error("Old question failed"));
    reveal({ plans: [titleOnly] });
  });
  expect(within(panel).queryByText(firstPlan.title)).toBeNull();
  expect(within(panel).queryByText("Old plan details")).toBeNull();
  expect(within(panel).queryByText(titleOnly.title)).toBeNull();
  expect(within(panel).queryByRole("alert")).toBeNull();
  expect(await within(panel).findByRole("button", { name: secondPlan.title })).toBeTruthy();
});

it("shows a comment's recorded time and attachments and the files behind a possible clash", async () => {
  const { sharedDesign } = mount({ otherPlanInFirst: true });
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
  const { client, sharedDesign } = mount({ otherPlanInFirst: true });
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

  const stuck = await screen.findByRole("region", { name: "Stuck" });
  fireEvent.click(within(stuck).getByRole("button", { name: /Clean up old records/ }));
  expect(await screen.findByText("Wei Chen hasn't approved it yet.")).toBeTruthy();
});
