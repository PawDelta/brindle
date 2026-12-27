import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Route } from "../../routes";
import type { SharedDesign } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestStore } from "../../test/harness";
import { savePlansPanelOpen } from "../../store/storage";
import { clearChatDrafts } from "../Session/Chat/Composer";
import { DocsView } from "../Knowledge/DocsView";
import { ChannelView } from "./ChannelView";

beforeEach(() => {
  localStorage.clear();
  clearChatDrafts();
  savePlansPanelOpen(true);
  vi.stubGlobal("innerWidth", 1280);   // wide enough for the panel beside the conversation
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const conv = "c_search";
const mine = { kind: "user", id: "u_me" };
const notes = { doc_id: "notes", title: "Latency notes", kind: "analysis", scope: mine };
const plan = { doc_id: "my-plan", title: "Rebuild indexes", kind: "plan", scope: mine };
const older = { doc_id: "older-plan", title: "Clean up old records", kind: "plan", scope: mine };
const unlinked = { doc_id: "unlinked-plan", title: "Personal experiments", kind: "plan", scope: mine };
const draft = { doc_id: "v_draft", title: "Split the writer", kind: "design", draft: { repo: "/repo/search", session: "s1" } };

function open(thread = false, failFirstRead = false) {
  const channel = { conv, type: "channel", name: "search", head: 1 };
  const state = { on: true, link: "live" as const, org: "acme", me: { sub: "u_me", handle: "me" }, conversations: [channel] };
  const daemon = new FakeDaemon({
    libraryDocs: [notes, draft, plan, older, unlinked],
    chat: { state, threads: {}, pending: [], members: {}, people: [],
      // This message was read before the person could open its plan; the feed has the newer answer.
      messages: { [conv]: [{ seq: 1, text: "An earlier plan", by: { kind: "person", sub: "u_maya" },
        library: [{ doc: older.doc_id, title: older.title, access: false }] }] },
      channelPlans: { [conv]: [{ id: older.doc_id, title: older.title, stage: "drafting", can_open: true }] } },
  });
  const { client, store } = connectDaemon(daemon);
  if (failFirstRead) vi.spyOn(client, "docs").mockRejectedValueOnce(new Error("Library unavailable"));
  store.dispatch({ type: "chat_state", state });
  function App() {
    const [route, navigate] = useState<Route>({ screen: "chat", conv, thread: thread ? 1 : undefined });
    return route.screen === "knowledge"
      ? <DocsView client={client} conv={route.conv} channelPlans={route.channelPlans} />
      : <ChannelView client={client} conv={conv} thread={route.screen === "chat" ? route.thread : undefined} navigate={navigate} />;
  }
  const access = new Set<string>();
  const absentMembers = new Set<string>(["u_former", "u_new"]);
  const members = client.chatMembers.bind(client);
  vi.spyOn(client, "chatMembers").mockImplementation((channel, account, doc) => doc === plan.doc_id
    ? Promise.resolve({ members: [
      { sub: "u_me", can_open_plan: true },
      { sub: "u_maya", can_open_plan: access.has("u_maya") },
      { sub: "u_chris", can_open_plan: access.has("u_chris") },
      ...["u_leaving", "u_former", "u_new"].map((sub) => ({ sub, member: !absentMembers.has(sub), can_open_plan: access.has(sub) })),
    ] })
    : members(channel, account, doc));
  vi.spyOn(client, "inviteDesignPerson").mockImplementation(async (_, sub) => {
    access.add(sub);
    return {} as SharedDesign;
  });
  render(inTestStore(<App />, store));
  return { client, daemon, store, access, absentMembers };
}

async function openPicker(failFirstRead = false) {
  const app = open(false, failFirstRead);
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  if (failFirstRead) {
    await act(async () => {});
    fireEvent.blur(screen.getByRole("combobox", { name: "Library document to link" }));
    fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  }
  const picker = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Library document to link" });
  await waitFor(() => expect(picker.disabled).toBe(false));
  return { ...app, picker };
}

it("lists a plan attached to a message in the channel's Plans panel and Board, whatever its share scope", async () => {
  savePlansPanelOpen(false);
  const { client, daemon, picker } = await openPicker();
  const post = vi.spyOn(client, "chatPost");
  fireEvent.change(picker, { target: { value: plan.doc_id } });
  const box = screen.getByTestId("composer").querySelector("textarea")!;
  fireEvent.change(box, { target: { value: "Here is the plan" } });
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(daemon.chatSent[0]?.library).toBe(plan.doc_id));
  await act(async () => {
    daemon.chatArrive(conv, { seq: 2, text: "Here is the plan", by: { kind: "person", sub: "u_me" }, mine: true,
      client_id: post.mock.calls[0][1].client_id, library: [{ doc: plan.doc_id, title: plan.title, access: true }] });
  });

  const posted = within((await screen.findByText("Here is the plan")).closest<HTMLElement>('[data-testid="message-row"]')!);
  const planCard = posted.getByTestId("chat-library-card");
  expect(planCard.dataset.doc).toBe(plan.doc_id);
  expect(await within(planCard).findByRole("button", { name: "Open plan" })).toBeTruthy();
  expect(screen.queryByTestId("plans-panel")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Plans" }));
  const panel = within(await screen.findByTestId("plans-panel"));
  // Drafts are all this channel has: the panel lists them without a click.
  expect(await panel.findByRole("button", { name: plan.title })).toBeTruthy();
  expect(panel.getByRole("button", { name: older.title })).toBeTruthy();
  fireEvent.click(panel.getByRole("button", { name: "Board" }));
  const board = await screen.findByTestId("library-board");
  await waitFor(() => expect([...board.querySelectorAll("[data-card]")].map((card) => card.getAttribute("data-card")).sort())
    .toEqual([plan.doc_id, older.doc_id].sort()));
});

it("offers plans before other documents after reopening an unavailable Library list", async () => {
  savePlansPanelOpen(false);
  const { picker } = await openPicker(true);
  const options = [...picker.options].slice(1);
  expect(options.filter((option) => !option.disabled).map((option) => option.value))
    .toEqual([plan.doc_id, older.doc_id, unlinked.doc_id, notes.doc_id]);
  const unshared = options.filter((option) => option.disabled);
  expect(unshared.map((option) => option.value)).toEqual([draft.doc_id]);
  expect(unshared[0].text).toContain(draft.title);
});

it("offers a document added to the Library while the channel was open", async () => {
  savePlansPanelOpen(false);
  const { daemon } = open();
  await act(async () => {});
  daemon.data.libraryDocs = [...daemon.data.libraryDocs!, { ...plan, doc_id: "added-later", title: "Added later" }];
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  const picker = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Library document to link" });
  await waitFor(() => expect([...picker.options].map((option) => option.value)).toContain("added-later"));
});

it("offers a readable private plan in the panel's own picker", async () => {
  open();
  const panel = within(await screen.findByTestId("plans-panel"));
  await panel.findByRole("button", { name: "1 drafting" });
  fireEvent.click(panel.getByRole("button", { name: "Link a plan" }));
  const offered = [...panel.getByRole<HTMLSelectElement>("combobox", { name: "Plan to link" }).options].map((option) => option.value);
  expect(offered).toContain(older.doc_id);
  expect(offered).toContain(unlinked.doc_id);
  expect(offered).not.toContain(notes.doc_id);
});

it("sends a loose plan mention as text and attaches only the picked plan in a thread reply", async () => {
  const { daemon } = open(true);
  const composer = within(await screen.findByTestId("thread-composer"));
  const box = composer.getByRole("textbox");
  fireEvent.change(box, { target: { value: "@indexes" } });
  await composer.findByRole("option", { name: plan.title });
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(daemon.chatSent[0]?.text).toBe("@indexes"));
  expect(daemon.chatSent[0]?.library).toBeFalsy();

  fireEvent.change(box, { target: { value: "Reply about @indexes" } });
  fireEvent.click(await composer.findByRole("option", { name: plan.title }));
  expect(composer.getByTestId("library-linked").getAttribute("data-doc")).toBe(plan.doc_id);
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(daemon.chatSent[1]?.library).toBe(plan.doc_id));
  expect(daemon.data.chat?.pending.at(-1)?.root).toBe(1);
});

/** Share the attached plan; while the first grant is still being saved, one member leaves and another joins. */
async function shareWhileMembersChange() {
  const opened = await openPicker();
  const { client, daemon, store, access, absentMembers, picker } = opened;
  const grant = vi.mocked(client.inviteDesignPerson).getMockImplementation()!;
  let release!: () => void;
  const hold = new Promise<void>((resolve) => { release = resolve; });
  vi.mocked(client.inviteDesignPerson).mockImplementation(async (...args) => {
    const result = await grant(...args);
    if (args[1] === "u_maya") await hold;
    return result;
  });
  fireEvent.change(picker, { target: { value: plan.doc_id } });
  const share = await screen.findByRole("button", { name: "Share with channel" });
  expect(access.size).toBe(0);
  fireEvent.click(share);
  await waitFor(() => expect([...access]).toEqual(["u_maya"]));
  absentMembers.add("u_leaving");
  absentMembers.delete("u_new");
  await act(async () => { daemon.chatArrive(conv, { seq: 2, text: "Another message" }); });
  await waitFor(() => expect(store.getState().chat.convs[conv].head).toBe(2));
  return { ...opened, release };
}

it("offers to share again with someone who joined while the plan was being shared", async () => {
  const { access, release } = await shareWhileMembersChange();
  await act(async () => { release(); });
  await waitFor(() => expect([...access]).toEqual(["u_maya", "u_chris"]));
  const again = await screen.findByRole("button", { name: "Share with channel" });
  await waitFor(() => expect((again as HTMLButtonElement).disabled).toBe(false));
  expect(access.has("u_new")).toBe(false);
  fireEvent.click(again);
  await waitFor(() => expect(access.has("u_new")).toBe(true));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Share with channel" })).toBeNull());
});

it("shares an attached plan only after the click and only with current members who lack access", async () => {
  const { access, release } = await shareWhileMembersChange();
  const composer = within(screen.getByTestId("composer"));
  const box = composer.getByRole("textbox");
  fireEvent.change(box, { target: { value: "Here is the plan" } });
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(composer.queryByTestId("library-linked")).toBeNull());
  await act(async () => { release(); });
  await waitFor(() => expect([...access]).toEqual(["u_maya", "u_chris"]));
});
