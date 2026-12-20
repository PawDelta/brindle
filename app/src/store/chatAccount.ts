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

/* The query that names the account a daemon route must still be signed in as (no leading `?` or `&`). */
export function expectedAccountQuery(account: Pick<ChatAccount, "org" | "sub">): string {
  return `expected_org=${encodeURIComponent(account.org)}&expected_sub=${encodeURIComponent(account.sub)}`;
}
