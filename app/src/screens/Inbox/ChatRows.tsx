/* Chat Inbox rows show the message first and mark it read when opened. Followed threads
   reveal both opening the conversation and managing the follow in their expanded row. */

import { useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { PersonAvatar, type PersonAvatarProps } from "../../components/PersonAvatar";
import { StateMark } from "../../components/StateMark";
import type { Route } from "../../routes";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import type { ChatPostDTO } from "../../store/chat";
import { PendingRow } from "../Chat/Pending";
import { RuleSuggestion } from "../Chat/RuleSuggestion";
import { AiBadge, useChatFeature } from "../Chat/people";
import { seenAt } from "./items";
import { ageOf, teamKeys, unread, type Row } from "./queue";

export interface ChatRowsProps {
  row: Row;
  client: DaemonClient;
  open: boolean;
  stacked: boolean;
  onToggle(): void;
  navigate(route: Route): void;
  onRead(keys: string[]): void;
}

function senderName(item: InboxItemDTO): string {
  const sender = item.chat?.sender;
  if (sender?.kind === "brindle") return "brindle";
  return item.from_person?.name || (sender?.handle ? `@${sender.handle}` : "");
}

/* Who sent it, as the row names them: a person, their session, or brindle. */
export function senderOf(item: InboxItemDTO): string {
  const name = senderName(item);
  if (item.chat?.sender?.kind === "supervisor") return name ? `${name}'s session` : "A session";
  return name || "Someone";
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

export function ChatSenderAvatar({ item }: { item: InboxItemDTO }): ReactElement {
  const sender = item.chat?.sender;
  const kind = sender?.kind && AVATAR.has(sender.kind) ? sender.kind as PersonAvatarProps["kind"] : "person";
  return <PersonAvatar name={senderName(item) || senderOf(item)} sub={sender?.sub ?? undefined} kind={kind} quiet />;
}

/* The Inbox feed carries excerpts without mention spans. Match stand-alone handles outside links and email addresses. */
function excerptWithMentions(text: string) {
  const tokens = /\b(?:https?:\/\/|www\.)[^\s<>]+|(?<![\p{L}\p{N}_@+.-])(@[\p{L}\p{N}_][\p{L}\p{N}_.-]*)(?![\p{L}\p{N}_.@-])/giu;
  const parts = [];
  let last = 0;
  for (const match of text.matchAll(tokens)) {
    if (!match[1]) continue;
    const handle = match[1].replace(/\.+$/, "");
    parts.push(text.slice(last, match.index), <span className="font-medium text-pass" data-mention key={match.index}>{handle}</span>);
    last = match.index + handle.length;
  }
  return last ? [...parts, text.slice(last)] : text;
}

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

function MessageRow({ row, client, open, stacked, onToggle, navigate, onRead }: ChatRowsProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  const isUnread = unread(row);
  const waiting = row.items.some((i) => i.chat?.waiting);
  const who = senderOf(item);
  const where = chat.conv_name ? `#${chat.conv_name}` : item.kind === "chat_direct" ? "a direct message" : "";
  const read = () => {
    const keys = teamKeys(row);
    if (isUnread && keys.length) onRead(keys);
  };
  const go = routeOf(item);
  const count = chat.count && chat.count > 1 ? chat.count : 0;
  const passed = useChatFeature("brindle") && chat.via === "brindle";
  // A rule suggestion is decided on its row, or on the card it opens.
  const rule = item.kind === "chat_rule_suggestion";
  const followed = item.kind === "chat_thread_reply" && !!chat.root;
  const openMessage = go && (
    <button type="button" className="btn btn-secondary iq-go text-xs" data-testid="row-go" data-primary={open || undefined}
      onClick={() => { read(); navigate(go); }}>{item.kind === "chat_mention" ? "Reply" : "Open"}</button>
  );
  return (
    <div className={`iq-item${isUnread ? " new" : " read"}${open ? " open" : ""}`} data-testid="chat-row" data-kind={item.kind} data-key={row.key}
      data-part={row.part} data-state={waiting ? "waiting" : isUnread ? "unread" : "read"} data-from={chat.sender_kind ?? "person"}
      data-layout={stacked ? "stacked" : "inline"} data-open={open || undefined} data-new={isUnread || undefined}
      aria-label={`${who}${where ? ` in ${where}` : ""}`}>
      <div className="iq-r" onClick={rule ? undefined : (event) => {
        if (!(event.target as HTMLElement).closest("button")) onToggle();
      }}>
        <span className="iq-u">{(waiting || isUnread) && <StateMark mark="waiting" label={waiting ? "Waiting on you" : "Unread"} />}</span>
        <ChatSenderAvatar item={item} />
        <div className="iq-tx">
          {rule ? <>
            <div className="iq-t" data-field="title">Rule suggestion: {item.excerpt}</div>
            {where && <div className="iq-m truncate">{where}</div>}
          </> : <>
            <button type="button" className="iq-t text-left" data-field="title" aria-expanded={open} onClick={onToggle}>
              {item.excerpt ? excerptWithMentions(item.excerpt) : item.reason}
            </button>
            <div className="iq-m">
              <b>{who}</b> {chat.sender?.kind === "brindle" && <><AiBadge /> </>}<span>{item.reason.toLowerCase()}{passed && <span data-via="brindle"> · via <span className="font-medium text-pass">@brindle</span></span>}</span>{where && <> in <b>{where}</b></>}
              {count > 0 && <span className="ml-1 text-ink-3" data-field="count">· {count}</span>}
            </div>
          </>}
        </div>
        <div className="iq-end">
          <span className="iq-age">{ageOf(Date.now() - seenAt(item))}</span>
          {followed ? (
            <button type="button" className="btn btn-secondary iq-go text-xs" aria-expanded={open} data-testid="chat-row-show"
              onClick={onToggle}>{open ? "Hide" : "Show"}</button>
          ) : (!open || rule) && openMessage}
        </div>
      </div>
      {open && !rule && <div className="iq-body" data-field="body">
        <div className="iq-acts">{openMessage}{followed && <Unfollow client={client} chat={chat} read={read} />}</div>
      </div>}
      {rule && chat.suggestion && (
        <div className="iq-body">
          <RuleSuggestion message={{ seq: chat.seq, rule: { suggestion: chat.suggestion } } as ChatPostDTO} conv={chat.conv} client={client}
            navigate={navigate} inbox={{ decided: read }} />
        </div>
      )}
    </div>
  );
}
