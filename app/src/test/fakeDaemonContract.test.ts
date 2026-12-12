/* The fake daemon's answers to every Team chat route the app's client uses, for the contract test
   (tests/test_fake_daemon_contract.py compares their shapes with the real daemon's, which
   scripts/record_daemon_contract.py records). This file only calls the fake and keeps what it answered in
   tests/fixtures/fake_daemon_contract/fake.json: a change to the fake that changes an answer fails here until
   `npx vitest run src/test/fakeDaemonContract.test.ts -u` writes the file again, and then the contract test
   compares the new answers.

   The fake is seeded with the rows the chat screens' tests give it (Chat.test.tsx's message() and
   channelRow(), its PEOPLE), and called in the recorder's order: each route once or more, named by its
   client.ts method as ROUTES in the recorder names it. */

import { expect, it } from "vitest";
import type { ChatConvDTO, ChatPostDTO, ChatPrincipalDTO, ChatStateDTO } from "../store/chat";
import { threadKey } from "../store/chat";
import { BASE_URL, FakeDaemon, TOKEN } from "./fakeDaemon";
import { REPO } from "./fixtures";

const message = (seq: number, text: string, extra: Partial<ChatPostDTO> = {}): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: 1765238400 + seq, by: { kind: "person", sub: "u_maya", handle: "maya" }, text, kind: "message", ...extra });
const channelRow = (conv: string, fields: Partial<ChatConvDTO> = {}): ChatConvDTO =>
  ({ conv, type: "channel", name: conv.slice(2), visibility: "open", state: "active", head: 0, read_seq: 0, version: 1, links: [], ...fields });
const PEOPLE: ChatPrincipalDTO[] = [
  { kind: "person", sub: "u_maya", handle: "maya", name: "Maya" },
  { kind: "person", sub: "u_jon", handle: "jon", name: "Jon" },
  { kind: "team", sub: "t_search", name: "Search", size: 1 },
];

type Answer = { status: number; content_type: string; body: unknown };

function seeded(): FakeDaemon {
  const state: ChatStateDTO = { on: true, link: "live", org: "o_acme", me: { sub: "u_me", handle: "me" },
    conversations: [channelRow("c_general", { head: 3 }), { conv: "c_dm1", type: "dm", name: "", state: "active", head: 0, read_seq: 0, version: 1, links: [] }] };
  return new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], inbox: [],
    chat: {
      state,
      messages: { c_general: [message(1, "the first message", { replies: 2 }), message(3, "the third")], c_dm1: [] },
      threads: { [threadKey("c_general", 1)]: [message(2, "a reply", { root: 1 })] },
      pending: [],
      members: { c_general: [{ kind: "person", sub: "u_me", handle: "me", member: true }, { kind: "person", sub: "u_maya", handle: "maya", member: true }] },
      people: PEOPLE,
      teams: { t_search: ["u_jon"] },
      work: { c_general: { people: [{ sub: "u_maya", handle: "maya", name: "Maya", sessions: [
        { session: "s_cache", tag: "cache", goal: "Cache the search index", state: "working", branch: "feat/cache",
          repo: "github.com/acme/search", mine: false, sub: "u_maya", device: "d_maya", since: 1765238400 }] }], finished: [] } },
      logs: { "u_maya/d_maya/s_cache": [{ seq: 1, type: "assistant", content: "Warming." }] },
    } });
}

it("the fake daemon's answers to the Team chat routes", async () => {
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

  // conversations
  await call("chatMe", "PUT", "/chat/me", { notify: "all", pause_until: null });
  const made = await call("chatCreate", "POST", "/chat/conversations", { type: "channel", name: "contract", visibility: "open", members: [] });
  await call("chatPatch", "PATCH", `/chat/conversations/${made.conv}`, { topic: "the contract run", if_version: made.version });
  await call("chatLinks", "PUT", `/chat/conversations/${conv}/links`, { repos: [REPO] });
  await call("chatMembers", "GET", `/chat/conversations/${conv}/members`);
  await call("chatAddMembers", "POST", `/chat/conversations/${conv}/members`, { add: [{ kind: "person", id: "u_jon" }] });
  await call("chatCreate", "POST", "/chat/conversations", { type: "dm", members: [{ kind: "person", id: "u_maya" }] });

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
  await call("chatRead", "PUT", `/chat/conversations/${conv}/read`, { seq: 1 });
  await call("chatPrefs", "PUT", `/chat/conversations/${conv}/prefs`, { muted: true });
  await call("chatPrefs", "PUT", `/chat/conversations/${conv}/prefs`, { muted: false, follow: { root: 1, on: true } });
  await call("chatEdit", "PATCH", `/chat/conversations/${conv}/messages/3`, { text: "edited" });
  await call("chatDelete", "DELETE", `/chat/conversations/${conv}/messages/3`);
  await call("chatDiscard", "DELETE", "/chat/outbox/k_missing");
  await call("chatSendAgain", "POST", "/chat/outbox/k_missing/send");

  // files and the Library
  const staged = await call("chatUpload", "POST", `/chat/conversations/${conv}/files`, { name: "notes.txt", data_base64: "bm90ZXMK" });
  await call("chatFileBytes", "GET", `/chat/files/${String(staged?.file ?? "f_1")}`);
  await call("chatLibraryLinks", "GET", "/chat/library/doc_1/links");

  // the board and the rules
  await call("chatOrder", "GET", `/chat/conversations/${conv}/order`);
  await call("chatPutOrder", "PUT", `/chat/conversations/${conv}/order`, { columns: { drafting: ["a"], in_review: [], approved: ["b"] }, version: 0 });
  await call("chatPutRule", "PUT", "/chat/rules/contract-rule", { text: "Validate every outbound request.", scope: { kind: "org" } });
  await call("chatRules", "GET", "/chat/rules");
  await call("chatDeleteRule", "DELETE", "/chat/rules/contract-rule");

  // outside agents and requests
  const agent = await call("chatCreateAgent", "POST", "/chat/agents", { name: "contract-bot", grants: { channels: [conv], chat: true, work_requests: true } });
  await call("chatAgents", "GET", "/chat/agents");
  const agentId = String(agent?.agent ?? "ag_1");
  await call("chatPatchAgent", "PATCH", `/chat/agents/${agentId}`, { grants: { chat: true }, callback_url: null, if_version: 1 });
  await call("chatRotateAgent", "POST", `/chat/agents/${agentId}/rotate`);
  await call("chatRequests", "GET", "/chat/requests", undefined, { role: "assignee" });
  await call("chatRequest", "GET", "/chat/requests/wr_1");
  await call("chatAct", "POST", "/chat/requests/wr_1/act", { action: "reject", expect: "submitted", reason: "Not this sprint" });
  await call("chatAskTeammate", "POST", `/chat/conversations/${conv}/ask-teammate`, { to: "u_maya", doc: "doc_1", title: "Take the cache plan", client_id: "k3" });
  await call("chatProposals", "GET", "/chat/proposals", undefined, { conv });
  await call("chatDecide", "POST", "/chat/suggestions/sg_1/decide", { action: "add", conv });
  await call("chatRevokeAgent", "DELETE", `/chat/agents/${agentId}`);

  // Active work and sessions
  await call("chatWork", "GET", `/chat/conversations/${conv}/work`);
  await call("chatSessionLog", "GET", "/chat/sessions/u_maya/d_maya/s_cache/log", undefined, { via: conv });
  await call("chatSessionTag", "PATCH", "/chat/sessions/root1/tag", { tag: "contract" });
  await call("chatSessionPrivate", "PUT", "/chat/sessions/root1/private", { private: true });
  await call("chatSessionTell", "POST", "/chat/sessions/root1/tell", { conv, seq: 1 });

  // Slack
  await call("chatSlack", "GET", "/chat/slack");
  await call("chatSlackConnect", "POST", "/chat/slack/connect");
  await call("chatSlackLink", "PUT", `/chat/conversations/${conv}/slack`, { slack_channel: "C0CONTRACT" });
  await call("chatState", "GET", "/chat");
  await call("chatSlackLinkUser", "POST", "/chat/slack/users/link");
  await call("chatSlackUnlinkUser", "DELETE", "/chat/slack/users/me");
  await call("chatSlackUnlink", "DELETE", `/chat/conversations/${conv}/slack`);
  await call("chatSlackDisconnect", "DELETE", "/chat/slack");

  // leaving
  await call("chatRemoveMember", "DELETE", `/chat/conversations/${conv}/members/u_maya`);

  const sorted = Object.fromEntries(Object.keys(answers).sort().map((k) => [k, answers[k]]));
  await expect(JSON.stringify(sorted, null, 1) + "\n").toMatchFileSnapshot("../../../tests/fixtures/fake_daemon_contract/fake.json");
});
