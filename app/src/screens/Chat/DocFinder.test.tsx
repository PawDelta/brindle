import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { AnalysisDocDetail } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, inTestStore } from "../../test/harness";
import { libraryChanged } from "../../store/libraryReader";
import { clearChatDrafts } from "../Session/Chat/Composer";
import { ChannelView } from "./ChannelView";
import { useLinkableDocs } from "./LibraryLink";

afterEach(() => { cleanup(); clearChatDrafts(); });

function open(probe = false, direct = false) {
  const conv = "c_finder";
  const state = { on: true, link: "live" as const, org: "acme", me: { sub: "u_me", handle: "me" }, conversations: [{ conv, type: direct ? "dm" : "channel", name: "finder", head: 0 }] };
  const daemon = new FakeDaemon({ libraryDocs: [
    { doc_id: "first", title: "Alpha architecture", kind: "analysis" },
    { doc_id: "second", title: "Beta rollout", kind: "plan" },
    { doc_id: "v_local", title: "Local draft", kind: "design", draft: { repo: "/repo", session: "s1" } },
  ], chat: { state, threads: {}, pending: [], members: {}, people: [], messages: {} } });
  const { client, store } = connectDaemon(daemon);
  store.dispatch({ type: "chat_state", state });
  function ListProbe() {
    const { docs } = useLinkableDocs(client, conv, true);
    return <div data-testid="list-state" data-state={Array.isArray(docs) ? "ready" : docs} />;
  }
  render(inTestStore(probe ? <ListProbe /> : <ChannelView client={client} conv={conv} navigate={() => undefined} />, store));
  return { client, daemon };
}

async function picker() {
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  const input = screen.getByRole("combobox", { name: "Library document to link" });
  await screen.findByRole("option", { name: /Beta rollout/ });
  return input;
}

it("doc finder searches, links and sends the selected document", async () => {
  const { daemon } = open();
  const input = await picker();
  expect(screen.getByRole("button", { name: "Add to message" }).getAttribute("aria-expanded")).toBe("false");
  const tabs = screen.getAllByRole("tab");
  expect(tabs).toHaveLength(5);
  fireEvent.click(tabs[1]);
  expect(screen.queryByRole("option", { name: /Alpha architecture/ })).toBeNull();
  fireEvent.click(tabs[0]);
  fireEvent.change(input, { target: { value: "brindle://doc/second" } });
  fireEvent.keyDown(input, { key: "Enter" });
  const composer = within(screen.getByTestId("composer"));
  expect(composer.getByTestId("library-linked").getAttribute("data-doc")).toBe("second");
  const box = composer.getByRole("textbox");
  fireEvent.change(box, { target: { value: "Please read" } });
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(daemon.chatSent[0]?.library).toBe("second"));
});

it("doc finder opens and closes from the keyboard", async () => {
  open();
  const box = within(screen.getByTestId("composer")).getByRole("textbox");
  fireEvent.keyDown(box, { key: "L", metaKey: true, shiftKey: true });
  const input = await screen.findByRole("combobox", { name: "Library document to link" });
  fireEvent.keyDown(input, { key: "Escape" });
  expect(screen.queryByRole("dialog", { name: "Find a Library document" })).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Add to message" }));
});

it("doc finder discards a preview answer after moving to another row", async () => {
  const { client } = open();
  let answer!: (detail: AnalysisDocDetail) => void;
  const held = new Promise<AnalysisDocDetail>((resolve) => { answer = resolve; });
  vi.spyOn(client, "doc").mockImplementation((id) => id === "first" ? held : Promise.resolve({ id, files: [{ name: "body", md: "Beta preview content" }], mentions: [], shared_with: [] }));
  const input = await picker();
  fireEvent.change(input, { target: { value: "Alpha" } });
  fireEvent.change(input, { target: { value: "Beta" } });
  await screen.findByText("Beta preview content");
  await act(async () => { answer({ id: "first", files: [{ name: "body", md: "Alpha preview content" }], mentions: [], shared_with: [] }); });
  expect(screen.getByText("Beta preview content")).toBeTruthy();
  expect(screen.queryByText("Alpha preview content")).toBeNull();
});

it("doc finder keeps the Library list during a change", async () => {
  const { client } = open(true);
  const list = screen.getByTestId("list-state");
  await waitFor(() => expect(list.getAttribute("data-state")).toBe("ready"));
  let release!: () => void;
  const pending = new Promise<{ docs: [] }>((resolve) => { release = () => resolve({ docs: [] }); });
  vi.spyOn(client, "docs").mockReturnValue(pending);
  act(() => libraryChanged());
  expect(list.getAttribute("data-state")).toBe("ready");
  await act(async () => release());
});

it("doc finder warns when a direct-message recipient cannot open a note", async () => {
  const { client } = open(false, true);
  const members = client.chatMembers.bind(client);
  vi.spyOn(client, "chatMembers").mockImplementation((conv, account, doc) => doc === "first"
    ? Promise.resolve({ members: [{ sub: "u_other", can_open_plan: false }] }) : members(conv, account, doc));
  const input = await picker();
  fireEvent.change(input, { target: { value: "Alpha" } });
  fireEvent.keyDown(input, { key: "Enter" });
  const composer = within(screen.getByTestId("composer"));
  expect(composer.getByTestId("library-linked").getAttribute("data-doc")).toBe("first");
  await waitFor(() => expect(composer.getByTestId("chat-composer").querySelector('[data-action="share-linked-doc"]')).toBeTruthy());
});

it("doc finder leaves access unknown when the member list is empty", async () => {
  const { client } = open();
  const members = client.chatMembers.bind(client);
  let release!: () => void;
  const held = new Promise<{ members: [] }>((resolve) => { release = () => resolve({ members: [] }); });
  vi.spyOn(client, "chatMembers").mockImplementation((conv, account, doc) => doc ? held : members(conv, account, doc));
  const input = await picker();
  fireEvent.change(input, { target: { value: "Alpha" } });
  await act(async () => release());
  expect(screen.getByTestId("doc-finder-access").getAttribute("data-access")).toBe("unknown");
  fireEvent.keyDown(input, { key: "Enter" });
  await act(async () => {});
  expect(screen.getByTestId("linked-doc-access").getAttribute("data-access")).toBe("unknown");
});

it("doc finder opens the existing share flow for a local plan without losing the draft", async () => {
  open();
  const composer = within(screen.getByTestId("composer"));
  const box = composer.getByRole("textbox");
  fireEvent.change(box, { target: { value: "Draft message" } });
  const input = await picker();
  fireEvent.change(input, { target: { value: "Local draft" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(screen.getByRole("dialog", { name: "Share plan" })).toBeTruthy();
  expect((box as HTMLTextAreaElement).value).toBe("Draft message");
  expect(composer.queryByTestId("library-linked")).toBeNull();
});

it("doc finder offers a local plan from a mention without attaching it", async () => {
  open();
  const composer = within(screen.getByTestId("composer"));
  const box = composer.getByRole("textbox");
  box.focus();
  fireEvent.change(box, { target: { value: "@Local" } });
  fireEvent.click(await composer.findByRole("option", { name: "Local draft" }));
  expect(screen.getByRole("dialog", { name: "Share plan" })).toBeTruthy();
  expect(composer.queryByTestId("library-linked")).toBeNull();
});
