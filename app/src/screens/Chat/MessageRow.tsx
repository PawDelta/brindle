/* One message in a channel, a direct conversation or a thread (Team chat card c1; docs/design/team-chat/
   spec.md, sections 2 and 5.8): who wrote it, when, and what it says in the session view's type scale
   (`Prose`); brindle's own are labelled "AI · brindle". It dispatches on the message's kind:
   later cards add a case each (a Library card, a rule suggestion, a work request) with their markup in
   their own files; a kind this app does not know renders as plain text with its sender.
   Your own message can be edited in place or deleted, with the confirm in place; a reply count opens the
   thread (ReplyBox). */

import { dateTimeTitle } from "../../lib/timeFormat";
import { Fragment, useLayoutEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { PersonAvatar, type PersonAvatarProps } from "../../components/PersonAvatar";
import { button, field, main, quiet } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatMention, ChatNotice, ChatPostDTO } from "../../store/chat";
import { ageOf } from "../Inbox/queue";
import { ChatProse } from "./ChatProse";
import { EmojiText } from "../../emoji/Emoji";
import { chatBudgetLabel, chatBytesLeft } from "./chatText";
import { ExpandedKeys, isNewline } from "./FormatBar";
import { hasFileNamesAsBody, MessageAttachments } from "./MessageAttachments";   // l2
import { clockTime, datedTime } from "./messageTime";
import { hereCount } from "./Pending";
import { AiBadge, byName, sessionHandle, useChatFeature, useChatPeople, usePerson } from "./people";
import { PersonCard } from "./PersonCard";
import { SourcesLink } from "./Sources";
import { WorkRequestCard } from "./WorkRequest";
import { RuleSuggestion } from "./RuleSuggestion";   // r2
import { ProposalCard } from "../Library/ProposalCard";   // UC-84
import { useMessageReactions } from "./Reactions";

export interface MessageRowProps {
  message: ChatPostDTO;
  me: string;
  thread?: boolean;
  continued?: boolean;
  threadOpen?: boolean;
  onReply?(trigger: HTMLButtonElement): void;
  onEdit?(text: string): unknown;
  onDelete?(): unknown;
  /* A notice's Add (c2): resolves once the person is added. */
  onNotice?(notice: ChatNotice): unknown;
  client: DaemonClient;
  navigate(route: Route): void;
  /* Under the message: its reply box. */
  footer?: ReactNode;
}

/* The kinds a message written in words has (server.md's `Message.kind`); none means "message". "tell" and
   the others sessions posted are only on earlier messages. */
const SAID = new Set(["message", "update", "question", "answer", "tell", "brindle_answer"]);
const AVATAR_KINDS = new Set<string>(["person", "supervisor", "agent", "slack", "brindle"]);

const avatarKind = (kind?: string): PersonAvatarProps["kind"] =>
  kind && AVATAR_KINDS.has(kind) ? (kind as PersonAvatarProps["kind"]) : "person";

export const when = (at?: number) => (at ? ageOf(Date.now() - at * 1000) : "");

/* A name that addresses you (your own, or @here) is filled in; the rest are coloured. */
const AT = "font-medium text-pass [.underline_&]:text-ink";
const AT_YOU = "rounded-sm bg-sap-soft px-[3px] font-semibold text-sap [.underline_&]:text-ink";

function mentionText(mentions: ChatMention[] | undefined, me: string, here: boolean) {
  const people = new Map(mentions?.filter((m) => m.handle && !m.session).map((m) => [m.handle.toLowerCase(), m.sub]));
  // @here and @brindle name no person of the message's mentions.
  if (here) people.set("here", "");
  if (!people.has("brindle")) people.set("brindle", "");
  const handles = /\b(?:https?:\/\/|www\.)[^\s<>]+|(?<![\p{L}\p{N}_@])@([\p{L}\p{N}_.-]+)(?![\p{L}\p{N}_.@-])/giu;
  return (text: string, key: string, emojiSize?: number): ReactNode => {
    const parts: ReactNode[] = [];
    let last = 0;
    for (const match of text.matchAll(handles)) {
      if (!match[1]) continue;
      let handle = match[1];
      // Keep a final period when it belongs to a resolved handle.
      while (handle.endsWith(".") && !people.has(handle.toLowerCase())) handle = handle.slice(0, -1);
      const sub = people.get(handle.toLowerCase());
      if (sub === undefined) continue;
      const name = handle.toLowerCase();
      const who = !!me && sub === me ? "you" : here && name === "here" ? "here" : name === "brindle" ? "brindle" : "person";
      parts.push(<EmojiText key={`text-${last}`} text={text.slice(last, match.index)} size={emojiSize} />);
      const end = match.index + 1 + handle.length;
      parts.push(<span key={match.index} data-mention={who}
        className={who === "you" || who === "here" ? AT_YOU : AT}>{text.slice(match.index, end)}</span>);
      last = end;
    }
    return <Fragment key={key}>{parts}<EmojiText text={text.slice(last)} size={emojiSize} /></Fragment>;
  };
}

/* Under the sender's own message (c2, UC-22): someone it mentioned is not in the conversation, so the
   server notified nobody; Add puts them in and notifies them of this message. In a private channel the line
   says they will see its history. */
function NoticeLine({ notice: n, onAdd }: { notice: ChatNotice; onAdd?(): unknown }) {
  const [state, setState] = useState<"offered" | "adding" | "added" | "failed">("offered");
  const [error, setError] = useState<string | null>(null);
  const who = `@${n.handle ?? "someone"}`;
  // Stored from when a session could be mentioned: it names no person to add.
  const offered = n.offer && n.type !== "owner_not_member";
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
          <span>{who} isn't in this conversation and wasn't notified.</span>
          {offered && onAdd && (
            <button type="button" data-testid="notice-add" className={`${button} px-2 py-0.5 text-xs`} disabled={state === "adding"} onClick={add}>
              Add them
            </button>
          )}
          {offered && onAdd && n.sees_history &&<span className="text-ink-3" data-field="history">They will see this channel's history.</span>}
        </>
      )}
      {error && <span role="alert" className="text-sap">{error}</span>}
    </li>
  );
}

export function MessageRow({ message, me, thread = false, continued = false, threadOpen = false, onReply, onEdit, onDelete, onNotice, footer, client, navigate }: MessageRowProps): ReactElement {
  const kind = message.kind ?? "message";
  const by = message.by;
  const person = usePerson(by?.sub);
  const people = useChatPeople();
  const name = byName(message, person);
  const handle = by?.handle || person?.handle;
  const [card, setCard] = useState<HTMLElement | null>(null);
  if (continued && card) setCard(null);
  const ai = by?.kind === "brindle";
  const brindle = useChatFeature("brindle");
  // A person's card; @brindle's too, once the server has @brindle as a member.
  const carded = (by?.kind === "person" && !!by.sub) || (ai && brindle);
  const mine = message.mine || (!!me && message.by?.sub === me);
  const [editing, setEditing] = useState<string | null>(null);
  const [editExpanded, setEditExpanded] = useState(false);
  const editField = useRef<HTMLTextAreaElement>(null);
  const openingScrollTop = useRef<number | undefined>(undefined);
  const editOpen = editing !== null;
  useLayoutEffect(() => {
    const el = editField.current;
    if (!el || !editExpanded) return;
    const log = el.closest<HTMLElement>('[role="log"]');
    const scrollTop = openingScrollTop.current ?? log?.scrollTop ?? 0;
    openingScrollTop.current = undefined;
    // Measuring at the natural height can briefly shrink the log and clamp its scroll offset.
    el.style.height = "auto";
    const { scrollHeight, offsetHeight, clientHeight } = el;
    if (scrollHeight) el.style.height = `${scrollHeight + offsetHeight - clientHeight}px`;
    if (log && log.scrollTop !== scrollTop) log.scrollTop = scrollTop;
  }, [editing, editExpanded]);
  // Focus the fitted field without moving the log, and place the caret at its end.
  useLayoutEffect(() => {
    const el = editField.current;
    if (!editOpen || !el) return;
    el.focus({ preventScroll: editExpanded });
    el.setSelectionRange(el.value.length, el.value.length);
  }, [editOpen, editExpanded]);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const deleteTrigger = useRef<HTMLButtonElement>(null);
  const at = message.at ? new Date(message.at * 1000) : undefined;
  const text = message.text ?? "";
  const renderText = mentionText(message.mentions, me, !!message.to?.some((t) => t.here));

  const act = (work: () => unknown, done: () => void) => {
    setBusy(true);
    setError(null);
    Promise.resolve().then(work).then(done, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
      .finally(() => setBusy(false));
  };

  const head = (
    <div className="flex flex-wrap items-baseline gap-x-2">
      {continued ? <span className="sr-only">{name}</span> : carded ? (
        <button type="button" className="text-left text-sm font-semibold text-ink hover:underline" aria-haspopup="dialog" aria-expanded={!!card}
          onClick={(e) => { const at = e.currentTarget; setCard((open) => (open ? null : at)); }}>{name}</button>
      ) : <b className="text-sm font-semibold text-ink">{name}</b>}
      {ai && !continued && <AiBadge />}
      {card && !continued && carded && (ai ? (
        <PersonCard client={client} navigate={navigate} sub="brindle" name="brindle" handle="brindle" anchor={card} onClose={() => setCard(null)} ai />
      ) : (
        <PersonCard client={client} navigate={navigate} sub={by!.sub!} name={name} handle={handle} anchor={card} onClose={() => setCard(null)}
          conv={people?.conv}
          role={by!.sub === me ? "you" : people?.channel && person?.member ? `member of # ${people.channel}` : undefined} />
      ))}
      {message.by && !AVATAR_KINDS.has(message.by.kind) && <span className="text-xs text-ink-3" data-by-kind="other">{message.by.kind}</span>}
      {message.via === "slack" ? <span className="rounded-sm bg-surface-2 px-1.5 font-mono text-[11px] font-medium text-ink-2" data-testid="via-slack" title="Written in Slack">via Slack</span>
        : message.via && <span className="text-[11.5px] text-ink-3">via {message.via}</span>}
      {at && <time className={continued ? "sr-only" : "font-mono text-[11px] text-ink-3"} dateTime={at.toISOString()} title={dateTimeTitle(at)}>{thread ? datedTime(at) : clockTime(at)}</time>}
      {message.edited_at && !message.deleted && <span className="text-[11.5px] text-ink-3" data-state="edited">(edited)</span>}
    </div>
  );

  let body: ReactNode;
  if (message.deleted) {
    body = <p className="text-[13.5px] italic text-ink-3" data-state="deleted">Message deleted</p>;
  } else if (editing !== null) {
    const remaining = chatBytesLeft(editing.trim());
    body = (
      <form className="mt-1 grid gap-2" data-state="editing" onSubmit={(e) => {
        e.preventDefault();
        const text = editing.trim();
        if (busy || !text || !onEdit || remaining < 0) return;
        act(() => onEdit(text), () => setEditing(null));
      }}>
        <textarea className={`${field} ${editExpanded ? "min-h-[min(170px,48vh)] max-h-[48vh] overflow-y-auto" : "min-h-16"}`}
          aria-label="Edit message" value={editing} ref={editField}
          onChange={(e) => setEditing(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") { e.stopPropagation(); setEditing(null); return; }
            if (e.key !== "Enter" || e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (isNewline(e, editExpanded)) return;
            e.preventDefault();
            if (!busy) e.currentTarget.form?.requestSubmit();
          }} />
        {remaining <= 1024 && <p role={remaining < 0 ? "alert" : undefined} className={`text-xs ${remaining < 0 ? "text-fail" : "text-ink-3"}`}>
          {chatBudgetLabel(remaining)}
        </p>}
        <div className="flex flex-wrap items-center gap-2">
          <button type="submit" className={main} disabled={busy || !editing.trim() || remaining < 0}>Save</button>
          <button type="button" className={quiet} onClick={() => setEditing(null)}>Cancel</button>
          {editExpanded && <ExpandedKeys action="save" />}
        </div>
      </form>
    );
  } else if (kind === "work_request" && message.request) {
    // a3: a work request's card, its Accept and Reject in place.
    body = <WorkRequestCard client={client} request={message.request} title={message.text ?? ""} navigate={navigate} />;
  } else if (kind === "suggestion" && message.rule?.proposal && message.id) {
    // UC-84 and UC-85: an outside agent's proposal, the card the server posts where it landed. A rule or a
    // learning is the rule suggestion, marked with the agent's name; a Library item is the board's card.
    const conv = message.id.split(":")[0], rule = message.rule;
    body = rule.area === "library"
      ? <ProposalCard fromChat client={client} proposal={{ proposal: rule.proposal!, conv, what: rule.what, title: rule.title, text: rule.text, proposed_by: rule.proposed_by }} />
      : <RuleSuggestion message={message} conv={conv} client={client} navigate={navigate} />;
  } else if (!SAID.has(kind)) {
    body = <p className="whitespace-pre-wrap text-sm leading-[21px] text-ink [overflow-wrap:anywhere]" data-kind="unknown">{renderText(text, "body")}</p>;
  } else {
    body = <ChatProse text={text} renderText={renderText} />;
  }

  const reply = onReply && !message.root && !message.replies ? onReply : undefined;
  const { quickActions, reactionFooter } = useMessageReactions(message, me);
  const edit = mine && onEdit && SAID.has(kind);
  const remove = mine && onDelete;
  const actions = !message.deleted && editing === null && (quickActions || reply || edit || remove) && (
    <div className={`absolute right-0 -top-3.5 z-10 flex max-w-full flex-wrap items-center gap-1 rounded-ctl border border-line-strong bg-surface p-[3px] text-xs shadow-md ${confirming ? "" : "pointer-events-none opacity-0 group-hover/message:pointer-events-auto group-hover/message:opacity-100 group-focus-within/message:pointer-events-auto group-focus-within/message:opacity-100"}`}>
      {quickActions}
      {reply && <button type="button" data-thread-trigger className={`${quiet} min-h-5 px-1.5 py-0.5 text-xs`} onClick={(e) => reply(e.currentTarget)}>Reply</button>}
      {edit && <button type="button" className={`${quiet} min-h-5 px-1.5 py-0.5 text-xs`} onClick={(e) => {
        const text = message.text ?? "";
        const expanded = /\n[^\S\n]*\n/.test(text);
        openingScrollTop.current = expanded ? e.currentTarget.closest('[role="log"]')?.scrollTop : undefined;
        setEditExpanded(expanded);
        setEditing(text);
      }}>Edit</button>}
      {remove && <>
        <span className="inline-flex flex-wrap items-center gap-1" data-state={confirming ? "confirm-delete" : undefined}>
          {confirming && <span className="text-ink-2">Delete this message?</span>}
          <button type="button" ref={deleteTrigger} className={`${confirming ? button : quiet} min-h-5 px-1.5 py-0.5 text-xs`} disabled={busy}
            onClick={() => confirming ? act(remove, () => setConfirming(false)) : setConfirming(true)}>Delete</button>
          {confirming &&
          <button type="button" className={`${quiet} min-h-5 px-1.5 py-0.5 text-xs`} autoFocus onClick={() => {
            setConfirming(false);
            deleteTrigger.current?.focus();
          }}>Keep</button>}
        </span>
      </>}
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

  // Under your own @here: who it reached, with the count where this window knew it when sending.
  const count = hereCount(message.client_id);
  const announced = mine && !message.deleted && people?.channel && message.to?.some((t) => t.here) && (
    <p data-note="here" data-count={count} className="text-[12.5px] text-ink-2">
      @here · notified {count === undefined ? "everyone" : count === 1 ? "1 person" : `all ${count} people`} in # {people.channel}
    </p>
  );

  return (
    <div className={`group/message relative grid grid-cols-[28px_minmax(0,1fr)] items-start gap-x-3 ${threadOpen ? "isolate before:pointer-events-none before:absolute before:-inset-x-3 before:-inset-y-0.5 before:-z-10 before:rounded-md before:bg-[var(--here-block,var(--surface-2))]" : ""}`}
      data-testid="message-row" data-seq={message.seq} data-kind={SAID.has(kind) || kind === "suggestion" ? kind : "unknown"} data-mine={mine || undefined}
      data-thread-open={threadOpen || undefined}
      title={continued && at ? dateTimeTitle(at) : undefined}
      id={`msg-${message.root ? `${message.root}-` : ""}${message.seq}`}>
      {!continued && <PersonAvatar name={name} sub={by?.sub} kind={avatarKind(by?.kind)} quiet you={mine} />}
      <div className="col-start-2 row-start-1 min-w-0 max-w-[960px]">
        {head}
        {(editing !== null || message.deleted || !hasFileNamesAsBody(message)) && body}
        {brindle && !message.deleted && <SourcesLink sources={message.sources} conv={message.id?.split(":")[0] ?? people?.conv} navigate={navigate} />}
        {!message.deleted && editing === null && <MessageAttachments message={message} client={client} navigate={navigate} />}
        {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
        {passed}
        {announced}
        {notices}
        {reactionFooter}
        {footer}
      </div>
      {actions}
    </div>
  );
}
