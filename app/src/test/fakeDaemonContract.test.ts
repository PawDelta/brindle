/* The fake daemon's answers to every Team chat route the app's client uses, for the contract test
   (tests/test_fake_daemon_contract.py compares their shapes with the real daemon's, which
   scripts/record_daemon_contract.py records). This file only calls the fake and keeps what it answered in
   tests/fixtures/fake_daemon_contract/fake.json: a change to the fake that changes an answer fails here until
   `npx vitest run src/test/fakeDaemonContract.test.ts -u` writes the file again, and then the contract test
   compares the new answers.

   The fake is seeded with the rows the chat screens' tests give it (Chat.test.tsx's message() and
   channelRow(), its PEOPLE), as the real daemon has them: a message's author is a sub and a device, with no
   handle or name (F-fake-daemon-13), and called in the recorder's order: each route once or more, named by its
   client.ts method as ROUTES in the recorder names it. The recorder runs two devices, an owner and a member;
   the fake is one, so a call the recorder makes on the member's device is made here on a row seeded as that
   device has it. */

import { expect, it, onTestFinished, vi } from "vitest";
import type { ChatConvDTO, ChatPostDTO, ChatPrincipalDTO, ChatRequestDTO, ChatStateDTO } from "../store/chat";
import { threadKey } from "../store/chat";
import { BASE_URL, FakeDaemon, TOKEN } from "./fakeDaemon";
import { REPO, root } from "./fixtures";

const AT = 1765238400;
const message = (seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: AT + seq, by: { kind: "person", sub: "u_maya", device: "d_maya" }, text, ...extra });
const channelRow = (conv: string, fields: Partial<ChatConvDTO> = {}): ChatConvDTO =>
  ({ conv, type: "channel", name: conv.slice(2), visibility: "open", topic: "", state: "active", head: 0, read_seq: 0, version: 1,
    joined_at: AT, links: [], ...fields });
/* The team row: the recording's org has one (F-fake-daemon-14), with its people counted in `size`. */
const PEOPLE: ChatPrincipalDTO[] = [
  { kind: "person", sub: "u_me", handle: "me", name: "Me" },
  { kind: "person", sub: "u_maya", handle: "maya", name: "Maya" },
  { kind: "person", sub: "u_jon", handle: "jon", name: "Jon" },
  { kind: "team", sub: "t_contract", name: "Contract team", size: 1 },
];
/* An outside agent's proposals as their cards come to the channel: a Library item, and a rule. */
const PROPOSALS: ChatPostDTO[] = [
  message(4, "Fuzz the parser.", { kind: "proposal", by: { kind: "agent", sub: "ag_bot" },
    rule: { proposal: "sg_lib", area: "library", proposed_by: "contract-bot", what: "backlog_item", title: "Nightly fuzzing",
      text: "Fuzz the parser.", untrusted: true } }),
  message(5, "Pin every parser dependency.", { kind: "proposal", by: { kind: "agent", sub: "ag_bot" },
    rule: { proposal: "sg_1", area: "rules", proposed_by: "contract-bot", scope: "org", title: "Pin every parser dependency.",
      text: "Pin every parser dependency.", why: "the build broke", untrusted: true } }),
];
/* An outside agent's work request to this person, and a teammate's request to take a plan. */
const REQUESTS: ChatRequestDTO[] = [
  { request: "wr_1", kind: "work", state: "submitted", from: { kind: "agent", agent: "ag_bot" } as ChatRequestDTO["from"],
    to: { sub: "u_me" }, conv: "c_general", seq: 6, title: "Add a changelog entry", text: "Please add an entry for 0.7.",
    about: {}, created_at: AT, waited: 0, open_question: false, version: 1 },
  { request: "wr_2", kind: "work", state: "submitted", from: { kind: "person", sub: "u_maya" }, to: { sub: "u_me" },
    conv: "c_general", seq: 7, title: "Take the cache plan", text: "", about: { plan: "doc_1" }, created_at: AT, waited: 0,
    open_question: false, version: 1 },
];

type Answer = { status: number; content_type: string; body: unknown };

function seeded(): FakeDaemon {
  const state: ChatStateDTO = { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" },
    conversations: [channelRow("c_general", { head: 7 }),
      // The channel as the member's device has it: it never kept a topic, and its link has no checkout there.
      // Its version is kept once the conversation is cached (F-fake-daemon-7).
      channelRow("c_member", { head: 3, topic: undefined, links: [{ address: "github.com/acme/search" }] }),
      { conv: "c_dm1", type: "dm", name: "", topic: "", state: "active", head: 0, read_seq: 0, version: 1, joined_at: AT, links: [] }] };
  return new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], inbox: [], workspaces: [root],
    libraryDocs: [{ doc_id: "doc_1", title: "Cache decision", kind: "decision" }],
    chat: {
      state,
      messages: {
        c_general: [message(1, "the first message", { kind: "message", replies: 2, last_reply_at: AT + 2,
          mentions: [{ handle: "me", sub: "u_me" }] }), message(3, "the third", { kind: "message",
          files: [{ file: "f_notes", name: "notes.txt", type: "text/plain", size: 15 }],
          library: [{ doc: "doc_1", title: "Cache decision", kind: "decision" }] }), ...PROPOSALS],
        c_member: [message(1, "the first message"), message(3, "the third")],
        c_dm1: [] },
      threads: { [threadKey("c_general", 1)]: [message(2, "a reply", { root: 1 })] },
      pending: [],
      members: { c_general: [{ kind: "person", sub: "u_me", member: true }, { kind: "person", sub: "u_maya", member: true }] },
      channelTeams: { c_general: [] },
      people: PEOPLE,
      files: { f_notes: "contract notes\n" },
      requests: REQUESTS,
      slackChannels: { C0CONTRACT: "contract" },
      logs: { "u_me/d_me/s_cache": [{ seq: 1, ts: AT, type: "turn_start", content: "Cache it" },
        { seq: 2, ts: AT, type: "assistant", content: "Warming.", stop_reason: "end_turn" }] },
    } });
}

it("outside agent reads and changes reject a different member of the same organization", async () => {
  const client = seeded().client();
  const other = { org: "o_acme", sub: "u_maya" };
  const created = await client.chatCreateAgent({ name: "owned", grants: { chat: true } });
  const id = created.agent;
  const denied = { code: "account_changed", status: 409 };
  await expect(client.chatAgents(other)).rejects.toMatchObject(denied);
  await expect(client.chatCreateAgent({ name: "other", grants: {} }, other)).rejects.toMatchObject(denied);
  await expect(client.chatPatchAgent(id, { if_version: 1, grants: {} }, other)).rejects.toMatchObject(denied);
  await expect(client.chatRotateAgent(id, other)).rejects.toMatchObject(denied);
  await expect(client.chatRevokeAgent(id, other)).rejects.toMatchObject(denied);
});

it("waiting and refused edits and deletes return on the page with their original target", async () => {
  const daemon = seeded();
  const client = daemon.client();
  const conv = "c_general";
  const edit = await client.chatEdit(conv, 3, "updated");
  const removal = await client.chatDelete(conv, 3);
  const ids = [edit.client_id, removal.client_id];
  const mutations = async () => (await client.chatMessages(conv)).pending?.filter(p => ids.includes(p.client_id));
  expect(await mutations()).toMatchObject([{ operation: "edit", seq: 3, state: "waiting" }, { operation: "delete", seq: 3, state: "waiting" }]);
  for (const row of daemon.data.chat!.pending) if (ids.includes(row.client_id)) row.state = "refused";
  expect(await mutations()).toMatchObject([{ operation: "edit", seq: 3 }, { operation: "delete", seq: 3 }]);
});

it("sets and removes only the signed-in person's reaction on a thread reply", async () => {
  const daemon = seeded();
  const client = daemon.client();
  const conv = "c_general";
  const root = 1;
  const emoji = "👍";
  const account = { org: "o_acme", sub: "u_me" };
  const chat = daemon.data.chat!;
  chat.state.features = ["reactions"];
  chat.threads[threadKey(conv, root)][0].reactions = [{ emoji, count: 1, me: false, subs: ["u_maya"] }];
  const read = async () => (await client.chatThread(conv, root)).messages?.[0];
  const unreadBefore = (await client.chatState()).conversations?.find((row) => row.conv === conv)?.unread;

  for (const on of [true, true, false]) {
    const result = await client.chatReact(conv, 2, { emoji, on, root }, account);
    const reactions = [{ emoji, count: on ? 2 : 1, me: on, subs: on ? ["u_maya", "u_me"] : ["u_maya"] }];
    expect(result.message.reactions).toEqual(reactions);
    expect((await read())?.reactions).toEqual(reactions);
  }
  expect((await client.chatState()).conversations?.find((row) => row.conv === conv)?.unread).toBe(unreadBefore);
});

it("the fake daemon's answers to the Team chat routes", async () => {
  // The fake stamps what it changes with the clock: a fixed one keeps fake.json the same from run to run.
  vi.useFakeTimers({ toFake: ["Date"], now: (AT + 100) * 1000 });
  onTestFinished(() => { vi.useRealTimers(); });
  const daemon = seeded();
  const answers: Record<string, Answer[]> = {};
  async function call(route: string, method: string, path: string, body?: unknown, query: Record<string, string> = {}) {
    const url = new URL(`${BASE_URL}/v1${path}`);
    for (const [k, v] of Object.entries(query)) url.searchParams.set(k, v);
    const response = await daemon.fetch(url, { method, headers: { Authorization: `Bearer ${TOKEN}` },
      body: method === "GET" ? undefined : JSON.stringify(body ?? {}) });
    const contentType = response.headers.get("content-type") ?? "";
    const got = contentType.includes("json") ? await response.json() : null;
    (answers[route] ??= []).push({ status: response.status, content_type: contentType, body: got });
    return got as Record<string, unknown>;
  }
  const conv = "c_general";
  const member = "c_member";
  // A checkout the recorder makes for the run: this machine has done nothing in it yet.
  const search = "/work/search";

  // conversations
  await call("chatMe", "PUT", "/chat/me", { notify: "all", pause_until: null });
  const made = await call("chatCreate", "POST", "/chat/conversations", { type: "channel", name: "contract", visibility: "open", members: [] });
  await call("chatPatch", "PATCH", `/chat/conversations/${made.conv}`, { topic: "the contract run", if_version: made.version });
  await call("chatLinks", "PUT", `/chat/conversations/${conv}/links`, { repos: [search] });
  await call("chatPresence", "POST", "/chat/presence", {});
  await call("chatMembers", "GET", `/chat/conversations/${conv}/members`);
  await call("chatChannelPlans", "GET", `/chat/conversations/${conv}/plans`);
  await call("chatAddMembers", "POST", `/chat/conversations/${conv}/members`, { add: [{ kind: "person", id: "u_jon" }] });
  await call("chatCreate", "POST", "/chat/conversations", { type: "dm", members: [{ kind: "person", id: "u_maya" }] });
  daemon.chatJoin();

  // messages
  await call("chatPost", "POST", `/chat/conversations/${conv}/messages`,
    { text: "@maya the first message", client_id: "k1", mentions: [{ handle: "maya", sub: "u_maya" }] });
  await call("chatPost", "POST", `/chat/conversations/${conv}/messages`, { text: "a reply", client_id: "k2", root: 1 });
  await call("chatMessages", "GET", `/chat/conversations/${conv}/messages`);
  await call("chatMessages", "GET", `/chat/conversations/${conv}/messages`, undefined, { limit: "2" });
  await call("chatThread", "GET", `/chat/conversations/${conv}/threads/1`);
  await call("chatSearch", "GET", "/chat/search", undefined, { q: "first" });
  await call("chatPeople", "GET", "/chat/people", undefined, { q: "", conv });
  await call("chatRepos", "GET", "/chat/repos");
  await call("chatRead", "PUT", `/chat/conversations/${member}/read`, { seq: 1 });
  await call("chatPrefs", "PUT", `/chat/conversations/${member}/prefs`, { muted: true });
  await call("chatPrefs", "PUT", `/chat/conversations/${member}/prefs`, { muted: false, follow: { root: 1, on: true } });
  await call("chatEdit", "PATCH", `/chat/conversations/${conv}/messages/3`, { text: "edited" });
  await call("chatDelete", "DELETE", `/chat/conversations/${conv}/messages/3`);
  await call("chatDiscard", "DELETE", "/chat/outbox/k_missing");
  await call("chatSendAgain", "POST", "/chat/outbox/k_missing/send");

  // files and the Library
  await call("chatUpload", "POST", `/chat/conversations/${conv}/files`, { name: "notes.txt", data_base64: "Y29udHJhY3Qgbm90ZXMK" });
  await call("chatFileBytes", "GET", "/chat/files/f_notes");
  await call("chatLibraryLinks", "GET", "/chat/library/doc_1/links");

  // the board and the rules
  await call("chatOrder", "GET", `/chat/conversations/${conv}/order`);
  await call("chatPutOrder", "PUT", `/chat/conversations/${conv}/order`, { columns: { drafting: ["a"], in_review: [], approved: ["b"] }, version: 0 });
  await call("chatPutRule", "PUT", "/chat/rules/contract-rule", { text: "Validate every outbound request.", scope: { kind: "org" } });
  await call("chatPutRule", "PUT", "/chat/rules/contract-rule-repos",
    { text: "Pin every dependency.", scope: { kind: "repos", repos: ["github.com/acme/search"] } });
  await call("chatRules", "GET", "/chat/rules");
  await call("chatDeleteRule", "DELETE", "/chat/rules/contract-rule-repos");

  // outside agents and requests
  const grants = { channels: [conv], chat: true, work_requests: true, library: "propose", rules: "propose", learnings: "none" };
  const agent = await call("chatCreateAgent", "POST", "/chat/agents", { name: "contract-bot", grants });
  await call("chatAgents", "GET", "/chat/agents");
  const agentId = String(agent?.agent ?? "ag_1");
  await call("chatPatchAgent", "PATCH", `/chat/agents/${agentId}`, { grants, callback_url: null, if_version: 1 });
  await call("chatRotateAgent", "POST", `/chat/agents/${agentId}/rotate`);
  await call("chatRequests", "GET", "/chat/requests", undefined, { role: "assignee" });
  await call("chatRequest", "GET", "/chat/requests/wr_1");
  await call("chatAct", "POST", "/chat/requests/wr_1/act", { action: "reject", expect: "submitted", reason: "Not this sprint" });
  await call("chatAskTeammate", "POST", `/chat/conversations/${conv}/ask-teammate`, { to: "u_maya", doc: "doc_1", title: "Take the cache plan", client_id: "k3_contract" });
  await call("chatProposals", "GET", "/chat/proposals", undefined, { conv });
  await call("chatDecide", "POST", "/chat/suggestions/sg_1/decide", { action: "add", conv });
  await call("chatRevokeAgent", "DELETE", `/chat/agents/${agentId}`);

  // The person's own session log, and the private switch (their session is the fixture workspace's supervisor).
  await call("chatSessionLog", "GET", "/chat/sessions/u_me/d_me/s_cache/log", undefined, { via: conv });
  await call("chatSessionPrivate", "PUT", "/chat/sessions/sup1/private", { private: true });

  // Slack. The recorder has made a decision in its checkout by now, so this machine knows it; and it finishes
  // Slack's sign-in in between, which a test does by seeding the connection.
  daemon.data.repos!.push({ repo_root: search, name: "search" });
  await call("chatSlack", "GET", "/chat/slack");
  await call("chatSlackConnect", "POST", "/chat/slack/connect");
  daemon.data.chat!.slack = { connected: true, team: { id: "T0CONTRACT", name: "Acme" }, connected_by: "u_me", connected_at: AT };
  await call("chatSlack", "GET", "/chat/slack");
  await call("chatSlackLink", "PUT", `/chat/conversations/${conv}/slack`, { slack_channel: "C0CONTRACT" });
  await call("chatState", "GET", "/chat");
  await call("chatSlackLinkUser", "POST", "/chat/slack/users/link");
  daemon.data.chat!.slack.user_linked = true;
  await call("chatSlack", "GET", "/chat/slack");
  await call("chatSlackUnlinkUser", "DELETE", "/chat/slack/users/me");
  await call("chatSlackUnlink", "DELETE", `/chat/conversations/${conv}/slack`);
  await call("chatSlackDisconnect", "DELETE", "/chat/slack");

  // leaving
  await call("chatRemoveMember", "DELETE", `/chat/conversations/${conv}/members/u_maya`);

  const sorted = Object.fromEntries(Object.keys(answers).sort().map((k) => [k, answers[k]]));
  await expect(JSON.stringify(sorted, null, 1) + "\n").toMatchFileSnapshot("../../../tests/fixtures/fake_daemon_contract/fake.json");
});
