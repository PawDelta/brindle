/* One message in a channel, a direct conversation or a thread (Team chat card c1; docs/design/team-chat/
   spec.md, sections 2 and 5.8): who wrote it, when, and what it says in the session view's type scale
   (`Prose`); brindle's own messages sit on the shared report card. It dispatches on the message's kind:
   later cards add a case each (a Library card, a rule suggestion, a work request) with their markup in
   their own files; a kind this app does not know renders as plain text with its sender.
   Your own message can be edited in place or deleted, with the confirm in place; a reply count opens the
   thread (ReplyBox). */

import { useState, type ReactElement, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar, type PersonAvatarProps } from "../../components/PersonAvatar";
import { button, field, main, quiet } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatNotice, ChatPostDTO } from "../../store/chat";
import { ageOf } from "../Inbox/queue";
import { sessionHandle, useOwnSession } from "./ActiveWork";
import { Prose } from "../Session/Native/Prose";
import { ReportCard } from "../Session/Native/ReportCard";
import { MessageAttachments } from "./MessageAttachments";   // l2
import { byName, personName, useChatPeople, usePerson } from "./people";
import { PersonCard } from "./PersonCard";
import { SupervisorChip } from "./SupervisorChip";
import { WorkRequestCard } from "./WorkRequest";
import { RuleSuggestion } from "./RuleSuggestion";   // r2
import { ProposalCard } from "../Library/ProposalCard";   // UC-84

export interface MessageRowProps {
  message: ChatPostDTO;
  me: string;
  compact?: boolean;
  onReply?(): void;
  onEdit?(text: string): unknown;
  onDelete?(): unknown;
  /* A notice's Add (c2): resolves once the person is added. */
  onNotice?(notice: ChatNotice): unknown;
  client: DaemonClient;
  navigate(route: Route): void;
  /* Under the message: its reply box. */
  footer?: ReactNode;
}

/* The kinds a person's or a supervisor's message has (server.md's `Message.kind`); none means "message". */
const SAID = new Set(["message", "update", "question", "answer", "tell"]);   // s3: a tell is a person's message to a session
const AVATAR_KINDS = new Set<string>(["person", "supervisor", "agent", "slack", "brindle"]);

const avatarKind = (kind?: string): PersonAvatarProps["kind"] =>
  kind && AVATAR_KINDS.has(kind) ? (kind as PersonAvatarProps["kind"]) : "person";

export const when = (at?: number) => (at ? ageOf(Date.now() - at * 1000) : "");

/* Under the sender's own message (c2, UC-22): someone it mentioned is not in the conversation, so the
   server notified nobody; Add puts them in (or, for a supervisor whose owner is not in it, the owner) and
   notifies them of this message. In a private channel the line says they will see its history. */
function NoticeLine({ notice: n, onAdd }: { notice: ChatNotice; onAdd?(): unknown }) {
  const [state, setState] = useState<"offered" | "adding" | "added" | "failed">("offered");
  const [error, setError] = useState<string | null>(null);
  const who = n.type === "owner_not_member" ? `@${n.owner?.handle ?? "the session's owner"}` : `@${n.handle ?? n.session ?? "someone"}`;
  const add = () => {
    setState("adding");
    setError(null);
    Promise.resolve().then(onAdd).then(() => setState("added"), (e: unknown) => {
      setState("failed");
      setError(e instanceof Error ? e.message : String(e));
    });
  };
  return (
    <li role="status" data-notice={n.type} data-state={state} className="flex flex-wrap items-center gap-2 text-[12.5px] text-ink-2">
      {state === "added" ? <span>{who} was added and told about this message.</span> : (
        <>
          <span>{n.type === "owner_not_member" ? `That session's owner, ${who}, isn't in this conversation, so it wasn't told.` : `${who} isn't in this conversation and wasn't notified.`}</span>
          {n.offer && onAdd && (
            <button type="button" data-testid="notice-add" className={`${button} px-2 py-0.5 text-xs`} disabled={state === "adding"} onClick={add}>
              {n.type === "owner_not_member" ? `Add ${who}` : "Add them"}
            </button>
          )}
          {n.offer && onAdd && n.sees_history && <span className="text-ink-3" data-field="history">They will see this channel's history.</span>}
        </>
      )}
      {error && <span role="alert" className="text-sap">{error}</span>}
    </li>
  );
}

export function MessageRow({ message, me, compact = false, onReply, onEdit, onDelete, onNotice, footer, client, navigate }: MessageRowProps): ReactElement {
  const kind = message.kind ?? "message";
  const by = message.by;
  const person = usePerson(by?.sub);
  const people = useChatPeople();
  const name = byName(message, person);
  const handle = by?.handle || person?.handle;
  const [card, setCard] = useState<HTMLElement | null>(null);
  // A supervisor's name and chip open its session's transcript, read-only (UC-32); one's own session on
  // this machine opens as itself.
  const session = by?.session ?? message.session?.id;
  const ownSession = useOwnSession();
  const openLog = by?.kind === "supervisor" && people && by.sub && by.device && session
    ? () => navigate((by.sub === me ? ownSession(session) : null)
                     ?? { screen: "chat-log", owner: by.sub!, device: by.device!, session, via: people.conv,
                          ...(message.session?.tag ? { tag: message.session.tag } : {}) })
    : undefined;
  const mine = message.mine || (!!me && message.by?.sub === me);
  const [editing, setEditing] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const act = (work: () => unknown, done: () => void) => {
    setBusy(true);
    setError(null);
    Promise.resolve().then(work).then(done, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false));
  };

  const head = (
    <div className="flex flex-wrap items-baseline gap-x-2">
      {openLog ? (
        <button type="button" className="text-[13.5px] font-semibold text-ink underline decoration-ink-3 decoration-dotted underline-offset-[3px] hover:decoration-solid"
          title="Open this supervisor's transcript" onClick={openLog}>{name}</button>
      ) : by?.kind === "person" && by.sub ? (
        <button type="button" className="text-[13.5px] font-semibold text-ink hover:underline" aria-haspopup="dialog" aria-expanded={!!card}
          onClick={(e) => { const at = e.currentTarget; setCard((open) => (open ? null : at)); }}>{name}</button>
      ) : <b className="text-[13.5px] font-semibold text-ink">{name}</b>}
      {card && by?.sub && (
        <PersonCard client={client} navigate={navigate} sub={by.sub} name={name} handle={handle} anchor={card} onClose={() => setCard(null)}
          role={by.sub === me ? "you" : people?.channel && person?.member ? `member of # ${people.channel}` : undefined} />
      )}
      {message.by && !AVATAR_KINDS.has(message.by.kind) && <span className="text-xs text-ink-3" data-by-kind="other">{message.by.kind}</span>}
      {message.at && <time className="font-mono text-[11.5px] text-ink-3" dateTime={new Date(message.at * 1000).toISOString()}>{when(message.at)}</time>}
      {message.edited_at && !message.deleted && <span className="text-[11.5px] text-ink-3" data-state="edited">(edited)</span>}
      {message.via === "slack" ? <span className="text-[11.5px] text-ink-3" data-testid="via-slack" title="Written in Slack">via Slack</span>
        : message.via && <span className="text-[11.5px] text-ink-3">via {message.via}</span>}
    </div>
  );

  let body: ReactNode;
  if (message.deleted) {
    body = <p className="text-[13.5px] italic text-ink-3" data-state="deleted">Message deleted</p>;
  } else if (editing !== null) {
    body = (
      <form className="mt-1 grid gap-2" data-state="editing" onSubmit={(e) => {
        e.preventDefault();
        const text = editing.trim();
        if (!text || !onEdit) return;
        act(() => onEdit(text), () => setEditing(null));
      }}>
        <textarea className={`${field} min-h-16`} aria-label="Edit message" value={editing} autoFocus
          onChange={(e) => setEditing(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); setEditing(null); } }} />
        <div className="flex gap-2">
          <button type="submit" className={main} disabled={busy || !editing.trim()}>Save</button>
          <button type="button" className={quiet} onClick={() => setEditing(null)}>Cancel</button>
        </div>
      </form>
    );
  } else if (kind === "work_request" && message.request) {
    // a3: a work request's card, its Accept and Reject in place.
    body = <WorkRequestCard client={client} request={message.request} title={message.text ?? ""} navigate={navigate} />;
  } else if (kind === "suggestion" && message.rule?.suggestion && message.id) {
    // r2: a suggested team rule (or an outside agent's proposed one), with its scope, Add and Not now. The
    // message's id is `<conv>:<seq>` (server.md's Message), which names its conversation.
    body = <RuleSuggestion message={message} conv={message.id.split(":")[0]} client={client} navigate={navigate} />;
  } else if (kind === "suggestion" && message.rule?.proposal && message.id) {
    // UC-84 and UC-85: an outside agent's proposal, the card the server posts where it landed. A rule or a
    // learning is the rule suggestion, marked with the agent's name; a Library item is the board's card.
    const conv = message.id.split(":")[0], rule = message.rule;
    body = rule.area === "library"
      ? <ProposalCard fromChat client={client} proposal={{ proposal: rule.proposal!, conv, what: rule.what, title: rule.title, text: rule.text, proposed_by: rule.proposed_by }} />
      : <RuleSuggestion message={message} conv={conv} client={client} navigate={navigate} />;
  } else if (!SAID.has(kind)) {
    body = <p className="whitespace-pre-wrap text-[14px] leading-[22px] text-ink" data-kind="unknown">{message.text ?? ""}</p>;
  } else {
    body = <Prose text={message.text ?? ""} />;
  }

  const actions = !message.deleted && editing === null && (
    <div className="flex flex-wrap items-center gap-1 text-xs">
      {onReply && !message.root && !message.replies && <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={onReply}>Reply</button>}
      {mine && onEdit && SAID.has(kind) && <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={() => setEditing(message.text ?? "")}>Edit</button>}
      {mine && onDelete && (confirming ? (
        <span className="inline-flex items-center gap-1" data-state="confirm-delete">
          <span className="text-ink-2">Delete this message?</span>
          <button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => act(onDelete, () => setConfirming(false))}>Delete</button>
          <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={() => setConfirming(false)}>Keep</button>
        </span>
      ) : <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} onClick={() => setConfirming(true)}>Delete</button>)}
    </div>
  );

  // Where its addressee passed it on (UC-23): everyone in the conversation sees which session, and how.
  const passed = !message.deleted && (["information", "instruction"] as const).map((how) => {
    const to = (message.passed ?? []).filter((p) => p.as === how);
    return to.length ? (
      <p key={how} data-passed={how} className="text-[12.5px] text-ink-2">
        Passed to <span className="font-mono">{to.map((p) => `@${sessionHandle(p.handle, p.tag, p.session)}`).join(" and ")}</span>
        {` by @${to[0].handle} ${how === "instruction" ? "as an instruction" : "as information"}`}
      </p>
    ) : null;
  });

  const notices = (message.notices ?? []).length > 0 && (
    <ul className="mt-1 grid gap-1">
      {message.notices!.map((n, i) => <NoticeLine key={i} notice={n} onAdd={onNotice && !message.root ? () => onNotice(n) : undefined} />)}
    </ul>
  );

  if (message.by?.kind === "brindle" && !message.deleted) {
    return (
      <div className="px-4 py-1.5" data-testid="message-row" data-seq={message.seq} data-kind={kind} id={`msg-${message.root ? `${message.root}-` : ""}${message.seq}`}>
        <ReportCard title="brindle" from={message.at && <time className="font-mono text-[11.5px] text-ink-3">{when(message.at)}</time>}>
          {body}
          {footer}
        </ReportCard>
      </div>
    );
  }

  return (
    <div className={`group flex gap-3 px-4 ${compact ? "py-1" : "py-2"} hover:bg-[color-mix(in_srgb,var(--surface-2)_45%,transparent)]`}
      data-testid="message-row" data-seq={message.seq} data-kind={SAID.has(kind) || kind === "suggestion" ? kind : "unknown"} data-mine={mine || undefined}
      id={`msg-${message.root ? `${message.root}-` : ""}${message.seq}`}>
      <div className="pt-0.5"><PersonAvatar name={by?.kind === "supervisor" ? name : by?.name || person?.name || handle || name} sub={by?.sub} kind={avatarKind(by?.kind)} /></div>
      <div className="min-w-0 flex-1">
        {head}
        {message.session?.tag && message.by?.kind === "supervisor" && (
          <div><SupervisorChip tag={message.session.tag} owner={handle ?? personName(person)} goal={message.session.goal ?? undefined} onOpen={openLog} /></div>
        )}
        {body}
        {!message.deleted && editing === null && <MessageAttachments message={message} client={client} navigate={navigate} />}
        {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
        {passed}
        {notices}
        {footer}
        <div className={`h-5 transition-opacity group-focus-within:opacity-100 group-hover:opacity-100 ${confirming ? "" : "opacity-0"}`}>{actions}</div>
      </div>
    </div>
  );
}
