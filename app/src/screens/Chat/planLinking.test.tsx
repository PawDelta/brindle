import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Route } from "../../routes";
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

async function open() {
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
  store.dispatch({ type: "chat_state", state });
  function App() {
    const [route, navigate] = useState<Route>({ screen: "chat", conv });
    return route.screen === "knowledge"
      ? <DocsView client={client} conv={route.conv} channelPlans={route.channelPlans} />
      : <ChannelView client={client} conv={conv} navigate={navigate} />;
  }
  render(inTestStore(<App />, store));
  await screen.findByTestId("plans-panel");
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  const picker = await screen.findByRole<HTMLSelectElement>("combobox", { name: "Library document to link" });
  await waitFor(() => expect(picker.disabled).toBe(false));
  return { client, daemon, picker };
}

it("lists a plan attached to a message in the channel's Plans panel and Board, whatever its share scope", async () => {
  const { client, daemon, picker } = await open();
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

  const panel = within(screen.getByTestId("plans-panel"));
  fireEvent.click(await panel.findByRole("button", { name: "2 drafting" }));
  expect(panel.getByRole("button", { name: plan.title })).toBeTruthy();
  expect(panel.getByRole("button", { name: older.title })).toBeTruthy();
  fireEvent.click(panel.getByRole("button", { name: "Board" }));
  const board = await screen.findByTestId("library-board");
  await waitFor(() => expect([...board.querySelectorAll("[data-card]")].map((card) => card.getAttribute("data-card")).sort())
    .toEqual([plan.doc_id, older.doc_id].sort()));
});

it("offers plans before other documents, and an unshared draft only as one to share first", async () => {
  const { picker } = await open();
  const options = [...picker.options].slice(1);
  expect(options.filter((option) => !option.disabled).map((option) => option.value))
    .toEqual([plan.doc_id, older.doc_id, unlinked.doc_id, notes.doc_id]);
  const unshared = options.filter((option) => option.disabled);
  expect(unshared.map((option) => option.value)).toEqual([draft.doc_id]);
  expect(unshared[0].text).toContain(draft.title);
});

it("keeps a private plan nobody linked out of the panel's own picker", async () => {
  await open();
  const panel = within(screen.getByTestId("plans-panel"));
  await panel.findByRole("button", { name: "1 drafting" });
  fireEvent.click(panel.getByRole("button", { name: "Link a plan" }));
  const offered = [...panel.getByRole<HTMLSelectElement>("combobox", { name: "Plan to link" }).options].map((option) => option.value);
  expect(offered).toContain(older.doc_id);
  expect(offered).not.toContain(unlinked.doc_id);
});
