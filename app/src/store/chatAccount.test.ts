import { describe, expect, it } from "vitest";
import { initialChat, reduceChat, type ChatState } from "./chat";
import { chatAccountFresh, verifiedChatAccount } from "./chatAccount";

const signIn = (chat: ChatState, sub: string) =>
  reduceChat(chat, { type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub }, conversations: [] } });

describe("chatAccount", () => {
  it("stays fresh for the same sign-in and goes stale after a switch away and back", () => {
    expect(verifiedChatAccount(initialChat)).toBeNull();
    const me = signIn(initialChat, "usr_me");
    const account = verifiedChatAccount(me)!;
    expect(chatAccountFresh(signIn(me, "usr_me"), account)).toBe(true);
    const back = signIn(signIn(me, "usr_other"), "usr_me");
    expect(chatAccountFresh(back, account)).toBe(false);
  });
});
