/* The Inbox row for a work request addressed to the person. Show opens its answers in place. */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import type { Route } from "../../routes";
import { useChatFeature } from "../Chat/people";
import { WorkRequest, useWorkRequest } from "../Chat/WorkRequest";
import { routeOf, senderOf } from "./ChatRows";
import { seenAt } from "./items";
import { ageOf, teamKeys, unread, type Row } from "./queue";

export interface WorkRequestRowProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
  open: boolean;
  onToggle(): void;
  /* Opening it marks its Inbox keys read (as the other chat rows do). */
  onRead?(keys: string[]): void;
}

function Opened({ client, request, passed, onOpen, openLabel }: {
  client: DaemonClient; request: string; passed: boolean; onOpen(): void; openLabel: string;
}) {
  const got = useWorkRequest(client, request);
  if (got.error) return <p className="text-xs text-ink-3" role="alert">{got.error}</p>;
  if (!got.request) return <p className="text-xs text-ink-3" role="status">Reading the request…</p>;
  return <WorkRequest compact inboxShowsBrindle={passed} request={got.request} client={client} repos={got.repos} onDone={got.reload}
    onOpen={onOpen} openLabel={openLabel} />;
}

export function WorkRequestRow({ row, client, navigate, open, onToggle, onRead }: WorkRequestRowProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  const request = chat.request ?? "";
  const who = senderOf(item);
  // @brindle passed it on, said only where the server offers it.
  const passed = useChatFeature("brindle") && chat.via === "brindle";
  const isUnread = unread(row);
  const read = () => {
    const keys = teamKeys(row);
    if (isUnread && keys.length) onRead?.(keys);
  };
  const channel = chat.seq ? routeOf(item) : null;
  return (
    <div className={`iq-item${isUnread ? " new" : " read"}${open ? " open" : ""}`} data-testid="chat-row" data-kind={row.kind} data-key={row.key}
      data-part={row.part} data-state="waiting" data-from={chat.sender_kind ?? "agent"} data-request={request} aria-label={`${who} asks for work`}>
      <div className="iq-r">
        <span className="iq-u" />
        <PersonAvatar name={passed ? "brindle" : chat.sender?.handle || who} sub={chat.sender?.sub ?? undefined}
          kind={passed ? "brindle" : chat.sender?.kind === "person" ? "person" : "agent"} />
        <div className="iq-tx">
          <div className="iq-t" data-field="title">{item.excerpt || "Work request"}</div>
          <div className="iq-m"><b>{who}</b> asks for work{passed && <span data-via="brindle"> · via @brindle</span>}{chat.conv_name && <> in <b>#{chat.conv_name}</b></>}</div>
        </div>
        <div className="iq-end">
          <span className="iq-pill" data-state="waiting">waiting</span>
          <span className="iq-age">{ageOf(Date.now() - seenAt(item))}</span>
          <button type="button" className="btn btn-secondary iq-go text-xs" aria-expanded={open} data-testid="chat-row-show"
            onClick={() => { onToggle(); if (!open) read(); }}>{open ? "Hide" : "Show"}</button>
        </div>
      </div>
      {open && <div className="iq-body px-[46px] pb-2" data-field="body"><Opened client={client} request={request} passed={passed}
        onOpen={() => { read(); navigate(channel ?? { screen: "chat-request", request }); }}
        openLabel={channel && chat.conv_name ? `Open in #${chat.conv_name}` : "Open request"} /></div>}
    </div>
  );
}
