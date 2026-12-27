import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonError, type AnalysisDocDetail, type Plan } from "../../api/client";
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
  return { client, daemon, store };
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
  expect(document.activeElement).toBe(box);
  fireEvent.change(box, { target: { value: "Please read" } });
  await act(async () => { fireEvent.keyDown(box, { key: "Enter" }); });
  await waitFor(() => expect(daemon.chatSent[0]?.library).toBe("second"));
});

it("doc finder resolves a pasted link outside the selected kind", async () => {
  open();
  const input = await picker();
  fireEvent.click(screen.getAllByRole("tab")[1]);
  fireEvent.change(input, { target: { value: "brindle://doc/first" } });
  fireEvent.keyDown(input, { key: "Enter" });
  expect(screen.getByTestId("library-linked").getAttribute("data-doc")).toBe("first");
});

it("doc finder keeps keyboard selection visible and exposes the active option", async () => {
  open();
  const input = await picker();
  const options = screen.getAllByRole("option");
  const next = options[1];
  const list = screen.getByRole("listbox");
  Object.defineProperty(next, "scrollIntoView", { configurable: true, value: () => { list.scrollTop = 40; } });
  fireEvent.keyDown(input, { key: "ArrowDown" });
  expect(list.scrollTop).toBe(40);
  expect(input.getAttribute("aria-activedescendant")).toBe(next.id);
  expect(next.getAttribute("aria-selected")).toBe("true");
});

it("doc finder previews local plan content and discards it after moving away", async () => {
  const { client } = open();
  let answer!: (plan: Plan) => void;
  const held = new Promise<Plan>((resolve) => { answer = resolve; });
  vi.spyOn(client, "plan").mockResolvedValueOnce({ id: "v_local", markdown: "Local plan first lines", sections: [] } as unknown as Plan).mockReturnValueOnce(held);
  const input = await picker();
  fireEvent.change(input, { target: { value: "Local draft" } });
  await screen.findByText("Local plan first lines");
  fireEvent.change(input, { target: { value: "Beta" } });
  fireEvent.change(input, { target: { value: "Local draft" } });
  fireEvent.change(input, { target: { value: "Beta" } });
  await act(async () => answer({ id: "v_local", markdown: "Old local preview", sections: [] } as unknown as Plan));
  expect(screen.queryByText("Local plan first lines")).toBeNull();
  expect(screen.queryByText("Old local preview")).toBeNull();
});

it("doc finder preserves a channel plan stage in mentions and the picked chip", async () => {
  const { daemon } = open();
  daemon.data.chat!.channelPlans = { c_finder: [{ id: "second", title: "Beta rollout", stage: "approved", can_open: true }] };
  act(() => libraryChanged());
  const composer = within(screen.getByTestId("composer"));
  const box = composer.getByRole("textbox");
  box.focus();
  fireEvent.change(box, { target: { value: "@Beta" } });
  const row = await composer.findByRole("option", { name: "Beta rollout" });
  await waitFor(() => expect(row.getAttribute("data-stage")).toBeTruthy());
  const stage = row.getAttribute("data-stage");
  fireEvent.click(row);
  expect(composer.getByTestId("library-linked").getAttribute("data-stage")).toBe(stage);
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

it("doc finder ranks nearby names for a transposed search", async () => {
  const { daemon } = open();
  daemon.data.libraryDocs = [
    { doc_id: "cold", title: "Cold-start cache warm-up", kind: "plan" },
    { doc_id: "budget", title: "Warm-up budget per region", kind: "plan" },
    { doc_id: "tuning", title: "Warm-up tuning", kind: "plan" },
    { doc_id: "schedule", title: "Warm-up schedule", kind: "plan" },
    { doc_id: "screens", title: "First-run screens", kind: "design" },
    { doc_id: "release", title: "Release checklist", kind: "plan" },
  ];
  fireEvent.click(screen.getByRole("button", { name: "Add to message" }));
  fireEvent.click(screen.getByRole("button", { name: "Link a Library document" }));
  const input = screen.getByRole("combobox", { name: "Library document to link" });
  await screen.findByRole("option", { name: /Cold-start cache warm-up/ });
  fireEvent.change(input, { target: { value: "wram-up" } });
  const options = screen.getAllByRole("option");
  expect(options.map((row) => row.getAttribute("data-doc"))).toEqual(["cold", "budget", "tuning"]);
  expect(screen.getByRole("listbox").querySelector("[data-group-heading]")).toBeNull();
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

it("doc finder drops its list and delayed preview on an account change", async () => {
  const { client, store } = open();
  let answer!: (detail: AnalysisDocDetail) => void;
  let requested = false;
  const held = new Promise<AnalysisDocDetail>((resolve) => { answer = resolve; });
  const read = client.doc.bind(client);
  vi.spyOn(client, "doc").mockImplementation((id, ...args) => {
    if (id !== "first") return read(id, ...args);
    requested = true;
    return held;
  });
  const input = await picker();
  fireEvent.change(input, { target: { value: "Alpha" } });
  await waitFor(() => expect(requested).toBe(true));
  act(() => store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "other", me: { sub: "u_other", handle: "other" }, conversations: [{ conv: "c_finder", type: "channel", name: "finder", head: 0 }] } }));
  expect(screen.queryByRole("dialog", { name: "Find a Library document" })).toBeNull();
  await act(async () => answer({ id: "first", files: [{ name: "body", md: "Old private preview" }], mentions: [], shared_with: [] }));
  expect(screen.queryByText("Old private preview")).toBeNull();
  expect(screen.queryByRole("option", { name: /Alpha architecture/ })).toBeNull();
});

it("doc finder drops its list when the channel feed detects an account change", async () => {
  const { client } = open();
  await picker();
  let release!: () => void;
  const held = new Promise<{ docs: [] }>((resolve) => { release = () => resolve({ docs: [] }); });
  vi.spyOn(client, "docs").mockReturnValue(held);
  vi.spyOn(client, "chatChannelPlans").mockRejectedValue(new DaemonError("account_changed", "changed", 409));
  act(() => libraryChanged());
  const finder = screen.getByRole("dialog", { name: "Find a Library document" });
  await within(finder).findByRole("alert");
  await act(async () => release());
  expect(within(finder).getByRole("alert")).toBeTruthy();
  expect(within(finder).queryByRole("option")).toBeNull();
});

it("doc finder drops its list when the preview access read detects an account change", async () => {
  const { client } = open();
  const input = await picker();
  fireEvent.change(input, { target: { value: "Beta" } });
  const members = client.chatMembers.bind(client);
  vi.spyOn(client, "chatMembers").mockImplementation((conv, account, doc) => doc === "first"
    ? Promise.reject(new DaemonError("account_changed", "changed", 409)) : members(conv, account, doc));
  fireEvent.change(input, { target: { value: "Alpha" } });
  const finder = screen.getByRole("dialog", { name: "Find a Library document" });
  await within(finder).findByRole("alert");
  expect(within(finder).queryByRole("option")).toBeNull();
});

it.each(["detail", "link"])("doc finder drops its list when the %s read detects an account change", async (source) => {
  const { client } = open();
  const input = await picker();
  fireEvent.change(input, { target: { value: "Beta" } });
  const error = new DaemonError("account_changed", "changed", 409);
  if (source === "detail") {
    vi.spyOn(client, "doc").mockRejectedValue(error);
    fireEvent.change(input, { target: { value: "Alpha" } });
  } else {
    vi.spyOn(client, "shareLinkDesign").mockRejectedValue(error);
    fireEvent.change(input, { target: { value: `brindle://plan/b/dsl_${"a".repeat(43)}` } });
  }
  const finder = screen.getByRole("dialog", { name: "Find a Library document" });
  await within(finder).findByRole("alert");
  expect(within(finder).queryByRole("option")).toBeNull();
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
