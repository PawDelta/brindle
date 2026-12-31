/* Team chat's preview scene (`?scene=chat`; app/e2e/chat.e2e.ts, card c2): the person (@david) is in #general,
   where Jon has just mentioned them, and #dev; the Inbox lists the mention. */

import type { DaemonClient } from "../src/api/client";
import type { ChatLibraryReviewDTO, InboxItemDTO } from "../src/api/schema";
import type { ChatConvDTO, ChatPostDTO } from "../src/store/chat";
import type { FakeChat, FakeDaemon } from "../src/test/fakeDaemon";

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
    { ...post(2, JON, "The cache warm-up still takes ninety seconds on a cold start."), reactions: [
      { emoji: "👍", count: 2, me: true, subs: [MAYA.sub, "u_david"] },
      { emoji: "👀", count: 1, me: false, subs: [JON.sub] },
    ] },
    post(3, MAYA, "👍 🎉"),
    { ...post(4, JON, "@david 👋 can you look at the [warm-up notes](https://example.com/warm-up) before Thursday?"),
      mentions: [{ handle: "david", sub: "u_david" }] },
  ];
  return {
    chat: {
      state: { on: true, link: "live", org: "o_acme", features: ["reactions"], me: { sub: "u_david", handle: "david", notify: "all" },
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

export function sharedPlanScene(daemon: FakeDaemon, client: DaemonClient) {
  const { chat } = teamChatScene();
  const david = { sub: "u_david", name: "David Rivera", handle: "david" };
  chat.state.me = { ...chat.state.me, ...david };
  chat.members.c_general = [...(chat.people ?? []), { ...david, kind: "person", member: true }];
  const general = chat.state.conversations?.find((conv) => conv.conv === "c_general");
  if (general) Object.assign(general, { head: 5, read_seq: 0, mentions: 0, unread: false });
  const posts = [
    { ...post(1, MAYA, "@david @jon this needs both of you before I start building."),
      library: [{ doc: "d_warm", title: "Incremental index rebuild on cold start", kind: "design" }] },
    { ...post(2, MAYA, "Jon, could you check the release notes before we send them?"),
      library: [{ doc: "d_release_notes", title: "Release notes for the desktop update", kind: "design" }] },
    { ...post(3, JON, "Related, already under way:"),
      library: [{ doc: "d_uploads", title: "Retry failed uploads in the background", kind: "design" }] },
    { ...post(4, MAYA, "Also the pricing one from last week, for whoever has access."),
      library: [{ doc: "d_secret", title: "Seat pricing for annual plans", kind: "design" }] },
    { ...post(5, JON, "Here’s the rollout plan we discussed."),
      library: [{ doc: "d_rollout", title: "Roll out the new search index", kind: "design" }] },
  ];
  chat.messages.c_general = posts;
  daemon.data.chat = chat;
  const review = (people: string[], signed: string[], canSign = false): ChatLibraryReviewDTO => ({
    rev: 2, reviewers: people.map((sub) => ({ sub, required: true })),
    sign_offs: signed.map((sub) => ({ sub, rev: 2 })), can_sign_off: canSign,
  });
  const lookup = client.chatLibraryLinks.bind(client);
  client.chatLibraryLinks = async (doc, account) => {
    const snapshot = posts.flatMap((message) => message.library).find((link) => link.doc === doc);
    if (!snapshot) return lookup(doc, account);
    const plan = { ...snapshot, kind: "plan", access: true };
    switch (doc) {
      case "d_warm":
        return { links: [{ ...plan, stage: "in-review", author: MAYA.sub,
          summary: "Rebuilds only the part of the index that changed, so a cold start takes about 8 seconds instead of 90." }],
        review: review([david.sub, JON.sub], [JON.sub], true) };
      case "d_release_notes":
        return { links: [{ ...plan, stage: "in-review", author: MAYA.sub,
          summary: "Collects the desktop changes and explains how to enable them." }],
        review: review([JON.sub], []) };
      case "d_uploads":
        return { links: [{ ...plan, stage: "building", author: JON.sub, builder: JON.sub, parts_built: 4, parts_total: 6,
          summary: "Uploads that fail on a weak connection are tried again quietly, up to five times, before anyone is told." }],
        review: review([david.sub, MAYA.sub], [david.sub, MAYA.sub]) };
      case "d_secret":
        return { links: [{ ...plan, access: false }] };
      default:
        return { links: [] };
    }
  };
  // Cards that mount together ask together.
  client.chatLibraryLinksMany = async (docs, account) => {
    const answers = await Promise.all(docs.map(async (doc) => [doc, await client.chatLibraryLinks(doc, account)] as const));
    return { ...answers[0]![1], docs: Object.fromEntries(answers) };
  };
}
