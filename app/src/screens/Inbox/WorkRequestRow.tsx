/* The Inbox row for a work request addressed to the person (Team chat card a3;
   docs/design/team-chat/spec.md, sections 5.8 and 5.9). One line like every chat row (who asks, and
   what), waiting on the person; Show opens the request in place, read from the server then, with
   Accept and Reject; Open goes to its page. */

import { useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { StateMark } from "../../components/StateMark";
import type { Route } from "../../routes";
import { useChatFeature } from "../Chat/people";
import { WorkRequest, useWorkRequest } from "../Chat/WorkRequest";
import { senderOf } from "./ChatRows";
import { seenAt } from "./items";
import { ageOf, teamKeys, unread, type Row } from "./queue";

export interface WorkRequestRowProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
  /* Opening it marks its Inbox keys read (as the other chat rows do). */
  onRead?(keys: string[]): void;
}

function Opened({ client, request, passed, navigate }: { client: DaemonClient; request: string; passed: boolean; navigate(route: Route): void }) {
  const got = useWorkRequest(client, request);
  if (got.error) return <p className="text-xs text-ink-3" role="alert">{got.error}</p>;
  if (!got.request) return <p className="text-xs text-ink-3" role="status">Reading the request…</p>;
  return <WorkRequest compact inboxShowsBrindle={passed} request={got.request} client={client} repos={got.repos} onDone={got.reload}
    onStarted={(root, repo) => navigate({ screen: "session", root, repo })} />;
}

export function WorkRequestRow({ row, client, navigate, onRead }: WorkRequestRowProps): ReactElement {
  const item = row.items[0];
  const chat = item.chat!;
  const request = chat.request ?? "";
  const [open, setOpen] = useState(false);
  const who = senderOf(item);
  // @brindle passed it on, said only where the server offers it.
  const passed = useChatFeature("brindle") && chat.via === "brindle";
  const isUnread = unread(row);
  const read = () => {
    const keys = teamKeys(row);
    if (isUnread && keys.length) onRead?.(keys);
  };
  return (
    <div className={`iq-item${isUnread ? " new" : " read"}${open ? " open" : ""}`} data-testid="chat-row" data-kind={row.kind} data-key={row.key}
      data-part={row.part} data-state="waiting" data-from={chat.sender_kind ?? "agent"} data-request={request} aria-label={`${who} asks for work`}>
      <div className="iq-r">
        <span className="iq-u"><StateMark mark="waiting" label="Waiting on you" /></span>
        <PersonAvatar name={passed ? "brindle" : chat.sender?.handle || who} sub={chat.sender?.sub ?? undefined}
          kind={passed ? "brindle" : chat.sender?.kind === "person" ? "person" : "agent"} />
        <div className="iq-tx">
          <div className="iq-t" data-field="title"><b>{who}</b> <span className="text-ink-2">asks for work{passed && <span data-via="brindle"> · via @brindle</span>}</span>{chat.conv_name && <> in <b>#{chat.conv_name}</b></>}</div>
          {!open && item.excerpt && <div className="iq-m truncate" data-field="excerpt">{item.excerpt}</div>}
          {passed && <div className="iq-m" data-field="only-you">Only you can accept it: your session would run the work</div>}
        </div>
        <div className="iq-end">
          <span className="iq-pill" data-state="waiting">waiting</span>
          <span className="iq-age">{ageOf(Date.now() - seenAt(item))}</span>
          <button type="button" className="btn btn-quiet sm iq-x text-xs" aria-expanded={open} data-testid="chat-row-show"
            onClick={() => { setOpen((o) => !o); read(); }}>{open ? "Hide" : "Show"}</button>
          <button type="button" className="btn btn-secondary iq-go text-xs" data-testid="row-go"
            onClick={() => { read(); navigate({ screen: "chat-request", request }); }}>Open</button>
        </div>
      </div>
      {open && <div className="iq-body px-[46px] pb-2" data-field="body"><Opened client={client} request={request} passed={passed} navigate={navigate} /></div>}
    </div>
  );
}
