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

it("Sources groups what an answer came from, opens what the reader may see and links nothing else", () => {
  const navigate = vi.fn();
  render(<SourcesLink conv="c_general" navigate={navigate} sources={[
    { kind: "plan", id: "adoc_1", title: "Index rebuild", detail: "Building", linked: true },
    { kind: "plan", id: "adoc_2", title: "Cut-over runbook", detail: "", linked: false },
    { kind: "message", id: "c_general:7:2", title: "Maya in # general", detail: "Lock work", linked: true },
    { kind: "a_later_kind", id: "x", title: "Unknown", detail: "", linked: true },
    { kind: "doc", id: "adoc_3", title: "Search design", detail: "Design", linked: true },
    { kind: "rule", id: "rule_1", title: "Lock before merge", detail: "", linked: true },
    { kind: "learning", id: "l_1", title: "Merges race", detail: "Seen twice", linked: true },
    { kind: "request", id: "wr_1", title: "Add a changelog entry", detail: "", linked: true },
  ]} />);
  const open = () => {
    fireEvent.click(screen.getByTestId("sources-link"));
    return screen.getByTestId("sources");
  };
  const sheet = open();
  expect([...sheet.querySelectorAll<HTMLElement>("[data-source-kind]")].map((s) => s.dataset.sourceKind)).toEqual(["plan", "message", "doc", "rule", "learning", "request"]);
  expect(within(sheet).getAllByTestId("source")).toHaveLength(7);
  expect(within(sheet.querySelector<HTMLElement>('[data-linked="false"]')!).queryByRole("button")).toBeNull();
  expect(within(sheet.querySelector<HTMLElement>('[data-source-kind="learning"]')!).queryByRole("button")).toBeNull();
  fireEvent.click(within(sheet).getByRole("button", { name: /Maya/ }));
  expect(navigate).toHaveBeenLastCalledWith({ screen: "chat", conv: "c_general", thread: 7, at: 2 });
  for (const [title, route] of [
    [/Index rebuild/, { screen: "knowledge", view: "docs", conv: "c_general", card: "adoc_1" }],
    [/Search design/, { screen: "knowledge", view: "docs", doc: "adoc_3" }],
    [/Lock before merge/, { screen: "knowledge", view: "rules" }],
    [/changelog/, { screen: "chat-request", request: "wr_1" }],
  ] as const) {
    fireEvent.click(within(open()).getByRole("button", { name: title }));
    expect(navigate).toHaveBeenLastCalledWith(route);
  }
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
  ["a server with @brindle", { team_chat: true, brindle_in_channels: true }, true],
  ["a server without it", { team_chat: true }, false],
  ["switched off, so an admin can switch it on again", { team_chat: true, brindle_in_channels: false }, true],
  ["Team chat off, with @brindle still on", { team_chat: false, brindle_in_channels: true }, true],
])("Organization has @brindle's row for %s", async (_when, chat, shown) => {
  const settings = { org_id: "o_acme", actor_sub: "u_me", can_edit_org: true, can_edit_groups: true, policy: { switches: {}, groups: {} },
    chat: { available: true, version: 1, settings: chat } } as unknown as OrgSettings;
  render(<Organization client={{ orgSettings: async () => settings, setOrgSetting: vi.fn() }} />, { wrapper: within_(chatStore([])) });
  await screen.findByTestId("org-setting-team_chat");
  expect(!!screen.queryByTestId("org-setting-brindle_in_channels")).toBe(shown);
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
