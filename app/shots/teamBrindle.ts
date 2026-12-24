/* The @brindle preview scenes (app/e2e/team-chat-brindle.e2e.ts): an organization whose server has @brindle
   and presence. `?scene=team-brindle` is David, who asked @brindle to pass a work request to Sam;
   `?scene=team-brindle-sam` is Sam, whose Inbox holds it. The fake daemon has no organization settings,
   so this serves them. */

import type { DaemonClient, OrgSettings } from "../src/api/client";
import type { InboxItemDTO } from "../src/api/schema";
import type { ChatPostDTO, ChatPrincipalDTO } from "../src/store/chat";
import type { FakeDaemon } from "../src/test/fakeDaemon";
import { REPO } from "./fixtures";

const AT = Math.round(Date.now() / 1000) - 3600;
const ORG = "o_acme";
const REQUEST = "wr_billing";
const TITLE = "Cap the billing exporter's queue";

const PEOPLE: ChatPrincipalDTO[] = [
  { kind: "person", sub: "u_david", handle: "david", name: "David", presence: "active" },
  { kind: "person", sub: "u_maya", handle: "maya", name: "Maya", presence: "active" },
  { kind: "person", sub: "u_sam", handle: "sam", name: "Sam", presence: "away" },
  { kind: "person", sub: "u_ana", handle: "ana", name: "Ana", presence: "away" },
  { kind: "person", sub: "brindle", handle: "brindle", name: "brindle", member: true, ai: true },
];

export function teamBrindleScene(daemon: FakeDaemon, client: DaemonClient, as: "david" | "sam"): void {
  const me = { sub: `u_${as}`, handle: as, notify: "mentions" as const };
  const card: ChatPostDTO = { id: "c_general:2", seq: 2, at: AT + 60, by: { kind: "brindle" }, kind: "work_request", request: REQUEST, text: TITLE };
  const inbox: InboxItemDTO[] = as !== "sam" ? [] : [{
    kind: "chat_work_request", reason: "Asks for work", inbox_group: "needs_you", read: false, item_key: `chat-req:${REQUEST}`,
    excerpt: TITLE, from_person: true,
    chat: { key: `chat-req:${REQUEST}`, org: ORG, conv: "c_general", conv_name: "general", seq: 2, request: REQUEST, waiting: true,
      sender: { kind: "person", sub: "u_david", handle: "david" }, sender_kind: "person", via: "brindle" },
  } as InboxItemDTO];
  Object.assign(daemon.data, {
    inbox,
    account: { signed_in: true, plan: "team", status: "active", role: "admin", org_id: ORG, name: `${as}@example.com`, seats: 5, features: ["team"] },
    libraryDocs: [{ doc_id: "adoc_0123456789abcdef01234567", title: "Search index rebuild", kind: "design", updated_at: AT }],
    chat: {
      state: { on: true, link: "live", org: ORG, me, features: ["l1", "brindle"],
        conversations: [{ conv: "c_general", type: "channel", name: "general", visibility: "open", state: "active",
          head: 2, read_seq: 2, mentions: 0, version: 1, links: [] }] },
      messages: { c_general: [
        { id: "c_general:1", seq: 1, at: AT, by: { kind: "person", sub: "u_maya", handle: "maya" }, text: "Lock work starts today.", kind: "message" },
        card,
      ] },
      threads: {}, pending: [],
      members: { c_general: PEOPLE.filter((p) => p.sub !== "u_ana").map((p) => ({ kind: "person", sub: p.sub!, member: true, ai: p.ai, presence: p.presence })) },
      people: PEOPLE,
      addresses: { [REPO]: "github.com/acme/search" },
      requests: [{ request: REQUEST, kind: "work", state: "submitted", from: { kind: "person", sub: "u_david", handle: "david" },
        to: { sub: "u_sam" }, conv: "c_general", seq: 2, title: TITLE, text: "Hold at most a thousand rows while the index is down.",
        about: { repo: "github.com/acme/search" }, allow: { write_files: false }, created_at: AT + 60, waited: 0, open_question: false,
        exchange: [], version: 1, via: "brindle" }],
    },
  });

  let settings: OrgSettings = {
    org_id: ORG, actor_sub: me.sub, can_edit_org: true, can_edit_groups: true,
    policy: { switches: {}, groups: {}, share_links: "org" },
    chat: { available: true, version: 1, settings: { team_chat: true, brindle_in_channels: true, git_locations: ["github.com/acme"],
      slack: false, outside_agents: false, agent_work_requests: false, private_channels: true, create_channels: "everyone", retention_days: null } },
  } as OrgSettings;
  Object.assign(client, {
    orgSettings: async () => settings,
    setOrgSetting: async (_state: OrgSettings, name: string, value: unknown) => {
      const chat = settings.chat!;
      const next = value === "on" ? true : value === "off" ? false : value;
      settings = { ...settings, chat: { ...chat, version: chat.version + 1, settings: { ...chat.settings, [name]: next } } };
      return settings;
    },
  });
}
