/* The Team chat account a request is made for: the organization and person the daemon verified (GET /v1/chat
   answered with `org` and `me.sub`), and the slice's `gen` at that moment. A write that must not land on
   another account (a team rule, a message passed on to a session) captures it before it begins, sends its
   org and sub with the request (the daemon refuses with `account_changed` if its own account differs), and
   applies the answer only while `chatAccountFresh` still holds. */

import type { ChatState } from "./chat";

export interface ChatAccount {
  org: string;
  sub: string;
  gen: number;
}

type AccountView = Pick<ChatState, "on" | "org" | "me" | "gen">;

/* Whether Team chat's own controls are offered: chat is on, and the server has Team chat at all (one that
   doesn't answers `unavailable` while `on` stays true). */
export function chatServed(chat: Pick<ChatState, "on" | "link">): boolean {
  return chat.on && chat.link !== "unavailable";
}

export function chatOffForOrg(chat: Pick<ChatState, "on" | "whyOff" | "org">): boolean {
  return !chat.on && chat.whyOff === "chat_off" && !!chat.org;
}

/* Chat can show cached conversations on older servers or setup guidance when turned off for the organization. */
export function chatListed(chat: Pick<ChatState, "on" | "link" | "order" | "convs" | "whyOff" | "org">): boolean {
  return chat.on ? chat.link !== "unavailable" || chat.order.some((c) => chat.convs[c]) : chatOffForOrg(chat);
}

/* The verified account now, or null while chat is off or the daemon has not yet said who is signed in. */
export function verifiedChatAccount(chat: AccountView): ChatAccount | null {
  const sub = chat.me?.sub;
  if (!chat.on || !chat.org || !sub) return null;
  return { org: chat.org, sub, gen: chat.gen };
}

/* True while `account` is still the one signed in: chat on, the same organization and person, and no reset
   (`gen` is bumped on sign-out, chat off and every switch, even one that comes back to the same person). */
export function chatAccountFresh(chat: AccountView, account: ChatAccount): boolean {
  const now = verifiedChatAccount(chat);
  return now !== null && now.org === account.org && now.sub === account.sub && now.gen === account.gen;
}

// The destination is unknown until create answers. Within the same account, a late
// result must neither undo a removal nor replace the row from a later rejoin.
export function chatCreationFresh(chat: ChatState, before: ChatState["rejoins"], conv: string): boolean {
  return chat.org !== null && !chat.removed.get(chat.org)?.has(conv) && chat.rejoins.get(conv) === before.get(conv);
}
