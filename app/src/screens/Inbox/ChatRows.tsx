/* The Inbox rows for chat: mentions, direct messages, followed threads and requests to join
   (Team chat card c2; docs/design/team-chat/spec.md, sections 5.8 and 5.9). Each is one line (who, where,
   the message's words) until opened with Show; its one action opens what it is about: the message, the
   direct conversation or the thread. A row someone is stopped on (an open question, a work request, a
   permission) reads as waiting. Opening it, or Show, marks it read on every machine (`onRead`). */

import { useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { PersonAvatar, type PersonAvatarProps } from "../../components/PersonAvatar";
import type { Route } from "../../routes";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import type { ChatPostDTO } from "../../store/chat";
import { PendingRow } from "../Chat/Pending";
import { RuleSuggestion, type RuleState } from "../Chat/RuleSuggestion";
import { AiBadge, useChatFeature } from "../Chat/people";
import { seenAt } from "./items";
import { ageOf, teamKeys, unread, type Row } from "./queue";

export interface ChatRowsProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
  onRead(keys: string[]): void;
  /* Rule suggestions decided on their rows, by account and row: the queue's, so a row that moves keeps its own. */
  decided?: Map<string, RuleState>;
}

/* Who sent it, as the row names them: @handle, a teammate's session (an earlier message), or brindle. */
export function senderOf(item: InboxItemDTO): string {
  const s = item.chat?.sender;
  if (!s) return "Someone";
  if (s.kind === "brindle") return "brindle";
  if (s.kind === "supervisor") return s.handle ? `@${s.handle}'s session` : "A session";
  return s.handle ? `@${s.handle}` : "Someone";
}

/* Where the row opens (spec.md 5.9's "Opens"). A told message, a work request and a permission open the
   message until the cards that own their pages (s3, a3) add theirs. */
export function routeOf(item: InboxItemDTO): Route | null {
  const c = item.chat;
  if (!c) return null;
  switch (item.kind) {
    case "chat_direct":
      return { screen: "chat", conv: c.conv };
    case "chat_thread_reply":
      return c.root ? { screen: "chat", conv: c.conv, thread: c.root, ...(c.thread_seq ? { at: c.thread_seq } : {}) } : { screen: "chat", conv: c.conv };
    default: {
      // In a thread, `at` counts replies; the row's `seq` is the channel's.
      const at = c.root ? c.thread_seq : c.seq;
      return { screen: "chat", conv: c.conv, ...(c.root ? { thread: c.root } : {}), ...(at ? { at } : {}) };
    }
  }
}

const AVATAR = new Set(["person", "supervisor", "agent", "slack", "brindle"]);

type ThreadProps = { client: DaemonClient; chat: NonNullable<InboxItemDTO["chat"]>; read(): void };

function Unfollow(props: ThreadProps): ReactElement | null {
  const account = verifiedChatAccount(useAppState((s) => s.chat));
  if (!account || account.org !== props.chat.org) return null;
  return <AccountUnfollow key={JSON.stringify(account)} {...props} account={account} />;
}

function AccountUnfollow({ chat, client, read, account }: ThreadProps & { account: ChatAccount }): ReactElement {
  const store = useStore();
  const [follow, setFollow] = useState<"on" | "leaving" | "off">("on");
  const fresh = () => chatAccountFresh(store.getState().chat, account);
  const unfollow = async () => {
    if (!fresh() || !chat.root) return;
    setFollow("leaving");
    try {
      await client.chatPrefs(chat.conv, { follow: { root: chat.root, on: false } }, account);
    } catch {
      if (fresh()) setFollow("on");
      return;
    }
    if (!fresh()) return;
    setFollow("off");
    read();
  };
  if (follow === "off") return <span className="text-xs text-ink-3" data-state="unfollowed">Unfollowed</span>;
  return <button type="button" className="btn btn-quiet sm text-xs" data-testid="row-unfollow" disabled={follow === "leaving"}
    onClick={unfollow}>Unfollow</button>;
}

/* What was never sent in a conversation the person was removed from, shown as a refused row shows. */
function Unsent({ row, client }: ChatRowsProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  return (
    <div className="iq-item read" data-testid="chat-row" data-kind={item.kind} data-key={row.key} data-part={row.part} data-state="unsent">
      <p className="px-4 pt-2 text-[12.5px] text-ink-3">Written in a conversation you can no longer open.</p>
      <PendingRow client={client} me="" removed pending={{ client_id: item.request_id!, conv: chat.conv, root: chat.root ?? null,
        text: item.excerpt ?? "", state: "refused", code: item.detail ?? null }} />
    </div>
  );
}

export function ChatRows(props: ChatRowsProps): ReactElement {
  return props.row.items[0].kind === "chat_unsent" ? <Unsent {...props} /> : <MessageRow {...props} />;
}

function MessageRow({ row, client, navigate, onRead, decided }: ChatRowsProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  const me = verifiedChatAccount(useAppState((s) => s.chat))?.sub;
  const decisionKey = JSON.stringify([me, chat.org, chat.key]);
  const kept = decided?.get(decisionKey);
  const [open, setOpen] = useState(false);
  const isUnread = unread(row);
  const waiting = row.items.some((i) => i.chat?.waiting);
  const who = senderOf(item);
  const where = chat.conv_name ? `#${chat.conv_name}` : item.kind === "chat_direct" ? "a direct message" : "";
  const read = () => {
    const keys = teamKeys(row);
    if (isUnread && keys.length) onRead(keys);
  };
  const go = routeOf(item);
  const kind = (chat.sender?.kind && AVATAR.has(chat.sender.kind) ? chat.sender.kind : "person") as PersonAvatarProps["kind"];
  const count = chat.count && chat.count > 1 ? chat.count : 0;
  const passed = useChatFeature("brindle") && chat.via === "brindle";
  // A rule suggestion is decided on its row, or on the card it opens.
  const rule = item.kind === "chat_rule_suggestion";
  return (
    <div className={`iq-item${isUnread ? " new" : " read"}${open ? " open" : ""}`} data-testid="chat-row" data-kind={item.kind} data-key={row.key}
      data-part={row.part} data-state={waiting ? "waiting" : isUnread ? "unread" : "read"} data-from={chat.sender_kind ?? "person"}
      aria-label={`${who}${where ? ` in ${where}` : ""}`}>
      <div className="iq-r">
        <span className="iq-u" />
        <PersonAvatar name={chat.sender?.handle || who} sub={chat.sender?.sub ?? undefined} kind={kind} />
        <div className="iq-tx">
          <div className="iq-t" data-field="title">
            {rule ? <>Rule suggestion: {item.excerpt}</> : <>
              <b>{who}</b> {chat.sender?.kind === "brindle" && <><AiBadge /> </>}<span className="text-ink-2">{item.reason.toLowerCase()}{passed && <span data-via="brindle"> · via @brindle</span>}</span>{where && <> in <b>{where}</b></>}
              {count > 0 && <span className="ml-1 text-ink-3" data-field="count">· {count}</span>}
            </>}
          </div>
          {rule ? where && <div className="iq-m truncate">{where}</div>
            : !open && item.excerpt && <div className="iq-m truncate" data-field="excerpt">{item.excerpt}</div>}
        </div>
        <div className="iq-end">
          {waiting && <span className="iq-pill" data-state="waiting">waiting</span>}
          <span className="iq-age">{ageOf(Date.now() - seenAt(item))}</span>
          {item.excerpt && !rule && (
            <button type="button" className="btn btn-quiet sm iq-x text-xs" aria-expanded={open} data-testid="chat-row-show"
              onClick={() => { setOpen((o) => !o); read(); }}>{open ? "Hide" : "Show"}</button>
          )}
          {item.kind === "chat_thread_reply" && chat.root && <Unfollow client={client} chat={chat} read={read} />}
          {go && (
            <button type="button" className="btn btn-secondary iq-go text-xs" data-testid="row-go"
              onClick={() => { read(); navigate(go); }}>{item.kind === "chat_mention" && chat.conv_name ? `Answer in # ${chat.conv_name}` : "Open"}</button>
          )}
        </div>
      </div>
      {open && item.excerpt && <p className="iq-body whitespace-pre-wrap px-[46px] pb-2 text-[13.5px] text-ink" data-field="body">{item.excerpt}</p>}
      {rule && (waiting || kept) && chat.suggestion && (
        <div className="iq-body">
          <RuleSuggestion message={{ seq: chat.seq, rule: { suggestion: chat.suggestion } } as ChatPostDTO} conv={chat.conv} client={client}
            navigate={navigate} inbox={{ decided: read, state: kept, keep: (state) => decided?.set(decisionKey, state) }} />
        </div>
      )}
    </div>
  );
}
