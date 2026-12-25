/* The Inbox row for a work request addressed to the person, with its answers in place; and for news of
   one of their requests, or a question about it. */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { StateMark } from "../../components/StateMark";
import type { Route } from "../../routes";
import { useChatFeature } from "../Chat/people";
import { WorkRequest, useWorkRequest, type WorkRequestProps } from "../Chat/WorkRequest";
import { ChatSenderAvatar, routeOf, senderOf } from "./ChatRows";
import { seenAt } from "./items";
import { ageOf, teamKeys, unread, type Row } from "./queue";

export interface WorkRequestRowProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
  open: boolean;
  offerListed?: boolean;
  onToggle(): void;
  hold?: WorkRequestProps["holdInboxRow"];
  /* Opening it marks its Inbox keys read (as the other chat rows do). */
  onRead?(keys: string[]): void;
}

function Opened({ client, got, passed, title, onOpen, openLabel, navigate, hold }: {
  client: DaemonClient; got: ReturnType<typeof useWorkRequest>; passed: boolean; title: string; onOpen(): void; openLabel: string;
  navigate(route: Route): void; hold?: WorkRequestProps["holdInboxRow"];
}) {
  if (got.error) return <p className="text-xs text-ink-3" role="alert">{got.error}</p>;
  if (!got.request) return <p className="text-xs text-ink-3" role="status">Reading the request…</p>;
  return <WorkRequest compact inboxShowsBrindle={passed} inboxTitle={title} request={got.request} client={client} repos={got.repos} onDone={got.reload}
    onOpen={onOpen} openLabel={openLabel} holdInboxRow={hold} navigate={navigate} onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />;
}

export function WorkRequestRow({ row, client, navigate, open, offerListed, onToggle, onRead, hold }: WorkRequestRowProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  const request = chat.request ?? "";
  const who = senderOf(item);
  const title = item.excerpt || "Work request";
  // @brindle passed it on, said only where the server offers it.
  const passed = useChatFeature("brindle") && chat.via === "brindle";
  const got = useWorkRequest(client, open ? request : null, open);
  // Their own request: news of it, or a question about it waiting on them. Never an offer to them.
  const own = chat.request_role === "sender";
  const plan = !own && !chat.via && (got.request ? got.request.offer === "plan" && !got.request.via : chat.offer === "plan" || offerListed);
  // Not waiting: news of a settled request, their own or one sent to them.
  const waiting = !!chat.waiting;
  const asking = !waiting ? undefined : own ? "question" : "work";
  const asks = plan ? "asks you to take this plan"
    : asking === "question" ? "asked you a question" : asking ? "asks for work" : "· a work request";
  const isUnread = unread(row);
  const read = () => {
    const keys = teamKeys(row);
    if (isUnread && keys.length) onRead?.(keys);
  };
  const channel = chat.seq || chat.conv_name ? routeOf(item) : null;
  const toggle = () => { onToggle(); if (!open && row.part !== "team") read(); };
  const name = <><b>{who}</b>{chat.conv_name && <> in <b>#{chat.conv_name}</b></>}</>;
  return (
    <div className={`iq-item${isUnread ? " new" : " read"}${open ? " open" : ""}`} data-testid="chat-row" data-kind={row.kind} data-key={row.key}
      data-part={row.part} data-state={waiting ? "waiting" : plan ? "settled" : isUnread ? "unread" : "read"} data-asks={asking} data-offer={plan ? "plan" : undefined}
      data-from={chat.sender_kind ?? "agent"} data-request={request} aria-label={`${who} ${asks}`}>
      <div className="iq-r">
        <span className="iq-u">{!plan && (waiting || isUnread) && <StateMark mark="waiting" label={waiting ? "Waiting on you" : "Unread"} />}</span>
        <ChatSenderAvatar item={item} />
        <div className="iq-tx">
          {(!plan || !open) && <div className="iq-t" data-field="title">
            <button type="button" className="block w-full text-left" aria-expanded={open}
              onClick={toggle}>{title}</button>
          </div>}
          {plan && open
            ? <button type="button" className="iq-m block max-w-full text-left" aria-expanded={open} onClick={toggle}>{name}</button>
            : <div className="iq-m"><b>{who}</b> {asks}{passed && <span data-via="brindle"> · via <span className="font-medium text-pass">@brindle</span></span>}{chat.conv_name && <> in <b>#{chat.conv_name}</b></>}</div>}
        </div>
        <div className="iq-end">
          <span className="iq-age">{ageOf(Date.now() - seenAt(item))}</span>
          {plan && !open && <button type="button" className="btn btn-secondary iq-go text-xs" data-testid="row-go"
            aria-expanded={false} onClick={toggle}>Open</button>}
        </div>
      </div>
      {open && <div className="iq-body" data-field="body"><Opened client={client} got={got} passed={passed} title={title} navigate={navigate}
        hold={hold}
        onOpen={() => { read(); navigate(channel ?? { screen: "chat-request", request }); }}
        openLabel={channel && chat.conv_name ? `Open in #${chat.conv_name}` : "Open request"} /></div>}
    </div>
  );
}
