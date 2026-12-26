/* Team chat's preview scene (`?scene=chat`; app/e2e/chat.e2e.ts, card c2): the person (@david) is in #general,
   where Jon has just mentioned them, and #dev; the Inbox lists the mention. */

import type { InboxItemDTO } from "../src/api/schema";
import type { ChatConvDTO, ChatPostDTO } from "../src/store/chat";
import type { FakeChat } from "../src/test/fakeDaemon";

const AT = Math.round(Date.now() / 1000) - 3600;
const JON = { kind: "person" as const, sub: "u_jon", handle: "jon" };
const MAYA = { kind: "person" as const, sub: "u_maya", handle: "maya" };

const channel = (conv: string, name: string, fields: Partial<ChatConvDTO>): ChatConvDTO =>
  ({ conv, type: "channel", name, visibility: "open", state: "active", head: 0, read_seq: 0, mentions: 0, version: 1, links: [], ...fields });
const post = (seq: number, by: ChatPostDTO["by"], text: string): ChatPostDTO =>
  ({ id: `m${seq}`, seq, at: AT + seq * 60, by, text, kind: "message" });

export function teamChatScene(): { chat: FakeChat; inbox: InboxItemDTO[] } {
  const general = [
    post(1, MAYA, "Morning. The release branch is cut."),
    post(2, JON, "The cache warm-up still takes ninety seconds on a cold start."),
    post(3, MAYA, "That's the index rebuild; it can wait for the next release."),
    post(4, JON, "@david can you look at the warm-up before Thursday?"),
  ];
  return {
    chat: {
      state: { on: true, link: "live", org: "o_acme", me: { sub: "u_david", handle: "david", notify: "all" },
        conversations: [channel("c_general", "general", { head: 4, read_seq: 3, mentions: 1, unread: true }),
          channel("c_dev", "dev", { head: 2, read_seq: 2 }),
          // b2: #eng is linked to Slack's #eng; Maya's second message was written in Slack.
          channel("c_eng", "eng", { head: 2, read_seq: 2, slack: true, slack_channel: { id: "C0ENG", name: "eng" } })] },
      messages: { c_general: general, c_dev: [post(1, MAYA, "Builds are green."), post(2, JON, "Thanks.")],
        c_eng: [post(1, JON, "The deploy window is Thursday."), { ...post(2, MAYA, "Noted, I'll be on call."), via: "slack" }] },
      threads: {}, pending: [], members: {},
      people: [{ kind: "person", sub: "u_jon", handle: "jon", name: "Jon", member: true },
        { kind: "person", sub: "u_maya", handle: "maya", name: "Maya", member: true }],
    },
    inbox: [{
      kind: "chat_mention", reason: "Mentioned you", inbox_group: "from_team", read: false, item_key: "chat:c_general:4",
      excerpt: general[3].text, from_person: { sub: JON.sub, name: "Jon" },
      chat: { key: "chat:c_general:4", org: "o_acme", conv: "c_general", conv_name: "general", seq: 4, sender: JON, sender_kind: "person" },
    }],
  };
}
