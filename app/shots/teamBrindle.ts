/* The @brindle preview scenes (app/e2e/team-chat-brindle.e2e.ts): an organization whose server has @brindle
   and presence. `?scene=team-brindle` is David, `?scene=team-brindle-sam` is Sam; what @brindle does with a
   message, the test delivers. The fake daemon has no organization settings, so this serves them. */

import type { DaemonClient, OrgSettings } from "../src/api/client";
import type { ChatPrincipalDTO } from "../src/store/chat";
import type { FakeDaemon } from "../src/test/fakeDaemon";
import { REPO } from "./fixtures";

const AT = Math.round(Date.now() / 1000) - 3600;
const ORG = "o_acme";

const PEOPLE: ChatPrincipalDTO[] = [
  { kind: "person", sub: "u_david", handle: "david", name: "David", presence: "active" },
  { kind: "person", sub: "u_maya", handle: "maya", name: "Maya", presence: "active" },
  { kind: "person", sub: "u_sam", handle: "sam", name: "Sam", presence: "away" },
  { kind: "person", sub: "u_ana", handle: "ana", name: "Ana", presence: "away" },
  { kind: "person", sub: "brindle", handle: "brindle", name: "brindle", member: true, ai: true },
];

export function teamBrindleScene(daemon: FakeDaemon, client: DaemonClient, as: "david" | "sam"): void {
  const me = { sub: `u_${as}`, handle: as, notify: "mentions" as const };
  Object.assign(daemon.data, {
    inbox: [],
    account: { signed_in: true, plan: "team", status: "active", role: "admin", org_id: ORG, name: `${as}@example.com`, seats: 5, features: ["team"] },
    libraryDocs: [{ doc_id: "adoc_0123456789abcdef01234567", title: "Search index rebuild", kind: "design", updated_at: AT }],
    chat: {
      state: { on: true, link: "live", org: ORG, me, features: ["l1", "brindle"],
        conversations: [{ conv: "c_general", type: "channel", name: "general", visibility: "open", state: "active",
          head: 1, read_seq: 1, mentions: 0, version: 1, links: [] }] },
      messages: { c_general: [
        { id: "c_general:1", seq: 1, at: AT, by: { kind: "person", sub: "u_maya", handle: "maya" }, text: "Lock work starts today.", kind: "message" },
      ] },
      threads: {}, pending: [],
      members: { c_general: PEOPLE.filter((p) => p.sub !== "u_ana").map((p) => ({ kind: "person", sub: p.sub!, member: true, ai: p.ai, presence: p.presence })) },
      people: PEOPLE,
      addresses: { [REPO]: "github.com/acme/search" },
      requests: [],
    },
  });

  let settings: OrgSettings = {
    org_id: ORG, actor_sub: me.sub, can_edit_org: true, can_edit_groups: true,
    policy: { switches: {}, groups: {}, share_links: "org" },
    chat: { available: true, version: 1, settings: { team_chat: true, brindle_in_channels: true, git_locations: ["github.com/acme"],
      slack: false, outside_agents: false, agent_work_requests: false, private_channels: true, create_channels: "everyone", retention_days: null } },
  } as OrgSettings;
  // The write is taken under the client's own setOrgSetting, and refused as the daemon refuses a stale one.
  type Put = (path: string, body: { name: string; value: unknown; previous: unknown }) => Promise<unknown>;
  const put = (client as unknown as { put: Put }).put.bind(client);
  Object.assign(client, {
    orgSettings: async () => settings,
    put: async (path: string, body: Parameters<Put>[1]) => {
      if (path !== "/org-settings") return put(path, body);
      const chat = settings.chat!;
      if (body.previous !== chat.version) throw new Error("These settings changed.");
      const next = body.value === "on" ? true : body.value === "off" ? false : body.value;
      settings = { ...settings, chat: { ...chat, version: chat.version + 1, settings: { ...chat.settings, [body.name]: next } } };
      return settings;
    },
  });
}
