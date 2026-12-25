/* @brindle in Team chat: the AI badge, an answer's sources, what a server without them
   hides, and a work request @brindle passed on. */

import { cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient, OrgSettings } from "../../api/client";
import type { ChatConvDTO, ChatPostDTO, ChatRequestDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { Organization } from "../Settings/Organization";
import { useMentionPeople } from "./ChannelView";
import { MessageRow } from "./MessageRow";
import { Members } from "./Members";
import { SourcesLink } from "./Sources";
import { WorkRequest } from "./WorkRequest";

afterEach(cleanup);

const channel: ChatConvDTO = { conv: "c_general", type: "channel", name: "general", version: 1, links: [] };
const client = {} as DaemonClient;

function chatStore(features: string[], me = "u_me") {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: { on: true, link: "live", org: "o_acme", me: { sub: me }, features,
    conversations: [channel, { conv: "c_dm", type: "dm" }] } });
  return store;
}
const within_ = (store: ReturnType<typeof createAppStore>) => ({ children }: { children: ReactNode }) =>
  <StoreContext.Provider value={store}>{children}</StoreContext.Provider>;

it("@brindle's message is an ordinary row marked AI; an old supervisor's is their session, with no link", () => {
  const row = (seq: number, by: ChatPostDTO["by"]) =>
    <MessageRow message={{ seq, at: 1, by, kind: "message", text: "the index is warm" }} me="u_me" client={client} navigate={vi.fn()} />;
  render(<>{row(1, { kind: "brindle" })}{row(2, { kind: "supervisor", sub: "u_maya", session: "s_cache", handle: "maya", name: "Maya" })}</>);
  const [ai, session] = screen.getAllByTestId("message-row");
  expect(within(ai).getByTestId("ai-badge")).toBeTruthy();
  expect(within(session).queryByTestId("ai-badge")).toBeNull();
  expect(session.textContent).toContain("Maya's session");
  expect(within(session).queryByRole("button", { name: /Maya/ })).toBeNull();
});

it("a passed-on message still says which session got it and how (UC-23)", () => {
  render(<MessageRow me="u_maya" client={client} navigate={vi.fn()} message={{ seq: 4, text: "keep the old doc ids?", kind: "message",
    by: { kind: "person", sub: "u_jon", handle: "jon" }, passed: [{ handle: "me", tag: "index", session: "s_index", as: "instruction" }] }} />);
  expect(document.querySelector("[data-passed=instruction]")?.textContent).toContain("@me.index");
});

it("inline sources open what the reader may see and link nothing else", () => {
  const navigate = vi.fn();
  const request = { kind: "request", id: "req_1", title: "Rebuild the index", detail: "Sent to @maya", linked: true };
  const unlinked = { kind: "request", id: "req_2", title: "Check the rollout", detail: "Restricted request", linked: false };
  const doc = { kind: "doc", id: "adoc_3", title: "Index guide", linked: true };
  render(<SourcesLink conv="c_general" navigate={navigate} sources={[
    request,
    unlinked,
    { kind: "plan", id: "adoc_1", title: "Index rebuild", detail: "Building", linked: true },
    { kind: "plan", id: "adoc_2", title: "Cut-over runbook", detail: "", linked: false },
    doc,
    { kind: "rule", id: "rule_1", title: "Keep stable IDs", linked: true },
    { kind: "learning", id: "learning_1", title: "Index migration notes", linked: true },
    { kind: "message", id: "c_general:7:2", title: "Maya in # general", detail: "Lock work", linked: true },
    { kind: "a_later_kind", id: "x", title: "Unknown", detail: "", linked: true },
  ]} />);
  const sources = within(screen.getByTestId("sources"));
  const requestLink = sources.getByRole("button", { name: request.title });
  expect(requestLink.parentElement?.textContent).toContain(request.detail);
  expect(requestLink.parentElement?.nextElementSibling?.textContent).toContain(unlinked.title);
  fireEvent.click(requestLink);
  expect(navigate).toHaveBeenLastCalledWith({ screen: "chat-request", request: request.id });
  expect(sources.getByText(unlinked.title).closest("button, a")).toBeNull();
  expect(sources.queryByText(unlinked.detail)).toBeNull();
  fireEvent.click(sources.getByRole("button", { name: doc.title }));
  expect(navigate).toHaveBeenLastCalledWith({ screen: "shared-design", doc: doc.id, title: doc.title });
  fireEvent.click(sources.getByRole("button", { name: "Keep stable IDs" }));
  expect(navigate).toHaveBeenLastCalledWith({ screen: "knowledge", view: "rules" });
  expect(sources.getByText("Index migration notes").closest("button, a")).toBeNull();
  expect(sources.getByText("Cut-over runbook").closest("button, a")).toBeNull();
  expect(sources.queryByText("Unknown")).toBeNull();
  fireEvent.click(sources.getByRole("button", { name: /Maya/ }));
  expect(navigate).toHaveBeenLastCalledWith({ screen: "chat", conv: "c_general", thread: 7, at: 2 });
  fireEvent.click(sources.getByRole("button", { name: /Index rebuild/ }));
  expect(navigate).toHaveBeenLastCalledWith({ screen: "knowledge", view: "docs", conv: "c_general", card: "adoc_1" });
});

it("a web source opens in the browser for a reader without Library access", () => {
  const url = "https://example.org/guide?chapter=2";
  const opened = vi.spyOn(window, "open").mockReturnValue(null);
  const navigate = vi.fn();
  try {
    render(<MessageRow me="u_reader" client={client} navigate={navigate} message={{
      seq: 1, by: { kind: "brindle" }, kind: "message", text: "See the guide.",
      sources: [{ kind: "web", id: url, title: "Guide", detail: "Example Research" }],
    }} />, { wrapper: within_(chatStore(["brindle"], "u_reader")) });
    const sources = within(screen.getByTestId("sources"));
    const link = sources.getByRole("link", { name: "Guide" });
    expect(link.getAttribute("href")).toBe(url);
    expect(sources.getByText(/Example Research/).closest("a")).toBeNull();
    fireEvent.click(link);
    expect(opened).toHaveBeenCalledWith(url, "_blank", "noopener");
    expect(navigate).not.toHaveBeenCalled();
  } finally {
    opened.mockRestore();
  }
});

it("shows a web source with a non-HTTPS address as plain text", () => {
  render(<SourcesLink navigate={vi.fn()} sources={[
    { kind: "web", id: "http://example.org/guide", title: "Guide", detail: "Example Research", linked: true },
  ]} />);
  const sources = within(screen.getByTestId("sources"));
  expect(sources.getByText("Guide").closest("button, a")).toBeNull();
});

const PEOPLE = [
  { kind: "person" as const, sub: "u_maya", handle: "maya", member: true },
  { kind: "person" as const, sub: "brindle", handle: "brindle", member: true, ai: true },
];

it.each([
  ["a channel of a server with @brindle", ["brindle"], channel, true],
  ["a server without it", [], channel, false],
  ["a direct conversation", ["brindle"], { conv: "c_dm", type: "dm" } as ChatConvDTO, false],
])("the picker offers @brindle only where it answers: %s", async (_where, features, conv, offered) => {
  const people = { chatPeople: async () => ({ people: PEOPLE }) } as unknown as DaemonClient;
  const { result } = renderHook(() => useMentionPeople(people, conv), { wrapper: within_(chatStore(features)) });
  await waitFor(() => expect(result.current).toBeTruthy());
  expect(result.current!.people.some((p) => p.ai)).toBe(offered);
});

it("the @here count follows a member added while the channel is open", async () => {
  let members = [...PEOPLE];
  const people = { chatPeople: async () => ({ people: members }) } as unknown as DaemonClient;
  const { result, rerender } = renderHook((row: ChatConvDTO) => useMentionPeople(people, row),
    { initialProps: channel, wrapper: within_(chatStore([])) });
  await waitFor(() => expect(result.current?.notified).toBe(1));
  members = [...members, { kind: "person", sub: "u_jon", handle: "jon", member: true }];
  rerender({ ...channel, head: (channel.head ?? 0) + 1 });    // the member event in the channel's log
  await waitFor(() => expect(result.current?.notified).toBe(2));
});

it("@brindle's name in Members opens its card, which offers no direct message", async () => {
  const members = { repos: async () => [], chatPeople: async () => ({ people: [] }),
    chatMembers: async () => ({ members: PEOPLE }) } as unknown as DaemonClient;
  render(<Members client={members} conv={channel} onClose={vi.fn()} />, { wrapper: within_(chatStore(["brindle"])) });
  await screen.findByRole("list", { name: "Members" });
  const ai = document.querySelector<HTMLElement>('[data-kind="ai"]')!;
  fireEvent.click(within(ai).getByRole("button", { name: "brindle" }));
  expect(within(screen.getByTestId("person-card")).queryByRole("button")).toBeNull();
});

// The daemon reports no features while Team chat is off, so the settings alone decide.
it.each([
  ["a server with all settings", { team_chat: true, brindle_in_channels: true, brindle_web_search: true, brindle_restricted_plans: true }, true, true, true],
  ["a server with no optional settings", { team_chat: true }, false, false, false],
  ["an older server with @brindle off", { team_chat: true, brindle_in_channels: false }, true, false, false],
  ["a server with web search only", { team_chat: true, brindle_in_channels: true, brindle_web_search: true }, true, true, false],
  ["Team chat off, with @brindle on and both switches off", { team_chat: false, brindle_in_channels: true, brindle_web_search: false, brindle_restricted_plans: false }, true, true, true],
])("Organization shows the settings sent by %s", async (_when, chat, brindleShown, searchShown, restrictedPlansShown) => {
  const settings = { org_id: "o_acme", actor_sub: "u_me", can_edit_org: true, can_edit_groups: true, policy: { switches: {}, groups: {} },
    chat: { available: true, version: 1, settings: chat } } as unknown as OrgSettings;
  render(<Organization client={{ orgSettings: async () => settings, setOrgSetting: vi.fn() }} />, { wrapper: within_(chatStore([])) });
  await screen.findByTestId("org-setting-team_chat");
  expect(!!screen.queryByTestId("org-setting-brindle_in_channels")).toBe(brindleShown);
  const search = screen.queryByTestId("org-setting-brindle_web_search");
  expect(!!search).toBe(searchShown);
  if (search) expect((within(search).getByRole("button") as HTMLButtonElement).disabled).toBe(!chat.team_chat);
  const restrictedPlans = screen.queryByTestId("org-setting-brindle_restricted_plans");
  expect(!!restrictedPlans).toBe(restrictedPlansShown);
  if (restrictedPlans) expect((within(restrictedPlans).getByRole("button") as HTMLButtonElement).disabled).toBe(!chat.team_chat);
});

/* A request @brindle passed on is work for the person it names, whichever plan it is about. */
const passed: ChatRequestDTO = { request: "wr_1", kind: "work", state: "submitted", from: { kind: "person", sub: "u_david", handle: "david" },
  to: { sub: "u_sam" }, title: "Cap the queue", about: { plan: "adoc_1" }, exchange: [], version: 1, via: "brindle", actions: ["accept", "reject"] };

it.each([
  ["u_sam", true, ["brindle"]], ["u_david", false, ["brindle"]], ["u_maya", false, ["brindle"]],
  // A server without @brindle says nothing of it; who may accept, and in which checkout, holds all the same.
  ["u_sam", true, []], ["u_david", false, []],
])("a request passed on by @brindle offers %s Accept: %s, on a server with %j", (me, offered, features) => {
  render(<WorkRequest request={passed} client={client} repos={["/repos/search", "/repos/ui"]} onDone={vi.fn()} />, { wrapper: within_(chatStore(features, me)) });
  expect(!!document.querySelector('[data-via="brindle"]')).toBe(features.includes("brindle"));
  expect(!!screen.queryByRole("button", { name: "Accept" })).toBe(offered);
  // Accepting it starts a session, so it asks for the checkout, as a plan's answer would not.
  expect(!!screen.queryByRole("combobox")).toBe(offered);
  // Everyone sees that it waits, the assignee or not.
  expect(document.querySelector('[data-state="waiting-for"], [data-request-state="submitted"]')).toBeTruthy();
});
