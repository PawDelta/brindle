/* The design doc's side column (PlanReader.tsx), four tabs with one job each:
   - Comments: the threads as cards, numbered (the same number sits beside their text in the doc)
     and dated, each saying its place in plain words: a comment with its replies, or a suggestion
     carrying its before and after so it can be judged from the card. What was answered follows,
     under Resolved. A comment or suggestion being written sits on top, numbered as it will be.
   - Decisions: what is left to decide as a checklist; once the doc is in sign-off, the sign-off
     sheet under it (who signed this version, who is waiting, what changed since you last read).
   - Tasks: the split, then the tracker's work items.
   The column collapses to a slim strip at the window's edge that keeps the two counts (open
   comments, decisions still to take) and opens it again. */

import { dateTimeTitle, useTimeFormat } from "../../../lib/timeFormat";
import { useContext, useState, type FormEvent, type ReactNode } from "react";
import { useReplyDraft, type ReplyDraft } from "./planDrafts";
import type { Plan, PlanAnchor } from "../../../api/client";
import type { PlanThreadDTO } from "../../../api/schema";
import { NoteStatus, NoteText, PendingNote, PendingReplies, usePendingNotes } from "./PlanDelivery";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { ago } from "../../../components/ProviderConnect";
import { ChevronRightIcon, CommentIcon } from "../../../components/icons";
import { StateMark } from "../../../components/StateMark";
import { shortcut } from "../../../lib/platform";
import { button, field, label, main, quiet } from "../../../components/ui";
import { WorkItems, type WorkItem } from "./DocHistory";
import { Avatar, Tasks, personName } from "./PlanCards";
import { WorkPanel, type Work } from "./WorkPanel";
import { BrindleSeesReplies, MentionBox, MentionText, Mentions, brindleInThread, brindleSeesReplies, isBrindleAuthor, type MentionScope, type PickedMention } from "./Mentions";
import { visualLink } from "./client";
import { VISUAL_LINK, VisualLinkContext } from "./link";

export type ReviewTab = "comments" | "decisions" | "tasks";

/* What the person is writing: a comment on an anchor (a question for brindle when it says
   @brindle), or a suggested replacement for a range of a section. `where` names the place, as its
   card will. */
export type Draft =
  | { kind: "comment"; anchor: PlanAnchor; where: string; rail?: boolean }
  | { kind: "suggest"; section: string; start: number; before: string; where: string };

export interface TodoItem {
  id: string;
  title: string;
  state: "done" | "current" | "todo";
  /* The option it was decided for, short ("A"). */
  pick?: string;
}

export interface ThreadActions {
  reply(thread: number, draft: ReplyDraft): Promise<boolean>;
  resolve(thread: number, resolved: boolean): Promise<boolean>;
  accept(thread: number): Promise<boolean>;
  reject(thread: number): Promise<boolean>;
}

/* What someone reviewing another person's design may do to a thread, as the Library says.
   Absent for the doc's author: everything. */
export interface ThreadLimits {
  reply: boolean;
  resolve(thread: PlanThreadDTO): boolean;
}

const card = "grid min-w-0 [overflow-wrap:anywhere] gap-1.5 border-b border-line px-3.5 py-3 text-ink-2";
const onLine = "flex items-center gap-1.5 text-[11.5px] text-ink-3";
/* A thread's number, as it sits beside its text in the doc. */
export function ThreadNumber({ n, draft = false }: { n: number; draft?: boolean }) {
  return <span className={`inline-grid size-[15px] flex-none place-items-center rounded-full font-mono text-[9px] font-semibold ${draft ? "bg-here text-ink" : "bg-surface-2 text-ink-2"}`}>{n}</span>;
}
const act = "cursor-pointer text-xs text-ink-3 hover:text-ink disabled:cursor-not-allowed disabled:opacity-45";
const clip = (text: string, most = 120) => (text.length > most ? `${text.slice(0, most - 1)}…` : text);

/* A suggestion's change: what goes, then what comes. */
function Change({ before, after }: { before: string; after: string }) {
  return (
    <span className="justify-self-start whitespace-pre-wrap break-words rounded-sm bg-surface-2 px-1.5 py-[3px] font-mono text-[11.5px]" data-testid="suggestion-change">
      {before && <del className="bg-fail-soft text-fail">{clip(before)}</del>}
      {before && after && " → "}
      {after && <ins className="bg-pass-soft text-pass no-underline">{clip(after)}</ins>}
    </span>
  );
}

function Who({ who, author, supervisor = false, children }: { who: string; author: string; supervisor?: boolean; children?: ReactNode }) {
  const name = supervisor ? "brindle" : personName(who);
  return (
    <div className="flex min-w-0 items-center gap-1.5" data-author={supervisor ? "brindle" : undefined}>
      {supervisor ? <BrindleAvatar /> : <Avatar who={who} author={author} />}
      <b title={name} className="min-w-0 truncate font-medium text-ink">{name}{children}</b>
    </div>
  );
}

export function isSupervisorReplying(t: PlanThreadDTO, plan: Pick<Plan, "state" | "rev" | "verdict" | "outbox">,
                                     { repliesReach, replyQuestions }: Pick<MentionScope, "repliesReach" | "replyQuestions">): boolean {
  if (t.status !== "open" || (plan.state !== "open" && plan.state !== "redirected")) return false;
  const reply = t.replies?.at(-1);
  if (reply?.author === "person" && !isBrindleAuthor(reply)
      && ((replyQuestions && reply.question) || (repliesReach && brindleInThread(t)))) return true;
  // A thread that may be the saved copy of an undelivered question isn't being answered.
  if (t.question) return t.author === "person" && !reply && !plan.outbox?.some((item) =>
    item.state === "unconfirmed" && item.body.maybe_threads?.includes(t.id));
  const latest = reply ?? t;
  return plan.state === "redirected" && plan.verdict?.rev === plan.rev
    && latest.author === "person" && !reply?.from_supervisor && latest.sent === true;
}

export function SupervisorReplying() {
  return (
    <div className={onLine} role="status" data-state="supervisor-replying">
      <div className="flex min-w-0 items-center gap-[7px]" data-author="brindle">
        <BrindleAvatar />
        <b className="min-w-0 truncate font-medium text-ink">brindle<span className="font-normal text-ink-3"> is replying</span></b>
      </div>
      <span aria-hidden="true" className="flex shrink-0 gap-0.5">
        <span className="size-1 rounded-full bg-current motion-safe:animate-pulse" />
        <span className="size-1 rounded-full bg-current motion-safe:animate-pulse [animation-delay:150ms]" />
        <span className="size-1 rounded-full bg-current motion-safe:animate-pulse [animation-delay:300ms]" />
      </span>
    </div>
  );
}

export function ThreadReplyText({ text }: { text: string }) {
  const open = useContext(VisualLinkContext);
  const match = VISUAL_LINK.exec(text);
  const uri = match?.[0];
  const id = uri && visualLink(uri);
  if (!open || !match || !id) return <MentionText text={text} />;
  return <>
    <MentionText text={text.slice(0, match.index)} />
    <a className="underline" href={uri} onClick={(event) => { event.preventDefault(); open(id); }}>Open visual</a>
    <MentionText text={text.slice(match.index + match[0].length)} />
  </>;
}

export function Thread({ thread: t, where, busy, can, accepts = true, limits, actions, onShow, active, judge, supervisorReplying }: {
  thread: PlanThreadDTO;
  where: string;
  busy: boolean;
  /* Whether a suggestion can still be accepted (the plan is open). */
  can: boolean;
  /* False on a frozen version: its text changes only in a new draft, so Accept isn't offered. */
  accepts?: boolean;
  limits?: ThreadLimits;
  actions: ThreadActions;
  onShow(): void;
  /* Followed from its text in the doc: lit, as its text is. */
  active?: boolean;
  /* Who accepts or rejects a suggestion, said where this person can't. */
  judge?: string;
  supervisorReplying: boolean;
}) {
  useTimeFormat();
  const { draft, text, picked, setText, clearDraft } = useReplyDraft(t.id);
  const [replying, setReplying] = useState(!!text);
  const open = t.status === "open";
  const canReply = open && (!limits || limits.reply);
  const suggestion = t.kind === "suggestion";
  const canJudge = !limits;
  const canResolve = !limits || limits.resolve(t);
  const seesReplies = useContext(Mentions).repliesReach && brindleSeesReplies(t);
  const send = async (e: FormEvent) => {
    e.preventDefault();
    if (!draft?.text.trim() || !(await actions.reply(t.id, draft))) return;
    clearDraft();
    setReplying(false);
  };
  return (
    <article className={`${card} ${open ? "" : "opacity-[var(--dim)]"} ${active ? "bg-here-block" : ""}`} data-testid={`thread-${t.id}`} data-status={t.status} data-kind={t.kind} data-question={t.question || undefined}>
      <button type="button" className={`${onLine} cursor-pointer text-left hover:text-ink-2`} title="Show it in the plan" onClick={onShow}>
        <ThreadNumber n={t.id} />
        <span title={where} className="min-w-0 truncate">
          {where}
          {suggestion && " · suggestion"}
          {t.question && " · question"}
          {!open && ` · ${t.status}`}
          {open && t.anchor.state === "detached" && " · that text has since changed"}
        </span>
        <span className="flex-1" />
        <time className="whitespace-nowrap" dateTime={new Date(t.at * 1000).toISOString()} title={dateTimeTitle(new Date(t.at * 1000))}>{ago(t.at)}</time>
      </button>
      <Who who={t.author_name ?? (t.author.startsWith("teammate:") ? "A teammate" : t.author)} author={t.author} supervisor={isBrindleAuthor(t)} />
      {suggestion && <NoteText id={t.id}><Change before={t.before ?? ""} after={t.after ?? ""} /></NoteText>}
      {t.text && <span className="whitespace-pre-wrap break-words"><NoteText id={t.id}><MentionText text={t.text} /></NoteText></span>}
      <NoteStatus id={t.id} />
      <PendingReplies thread={t.id} />
      {t.attachments?.map((name) => (
        <span key={name} title={name} className="max-w-full justify-self-start truncate rounded-sm border border-line px-1.5 py-px font-mono text-[11px] text-ink-2">{name}</span>
      ))}
      {(!!t.replies?.length || supervisorReplying) && (
        <div className="ml-[9px] grid gap-1.5 border-l border-line-strong pl-2.5">
          {t.replies?.map((r) => (
            <div key={r.id} className="grid gap-1.5" data-from-supervisor={r.from_supervisor || undefined}>
              <div className="flex items-center gap-1.5">
                <Who who={r.author_name ?? (r.author.startsWith("teammate:") ? "A teammate" : r.author)} author={r.author} supervisor={isBrindleAuthor(r)} />
                <span className="ml-auto text-[11.5px] text-ink-3">{ago(r.at)}</span>
              </div>
              <span className="whitespace-pre-wrap break-words"><NoteText id={r.id} parent={t.id}><ThreadReplyText text={r.text} /></NoteText></span>
              <NoteStatus id={r.id} parent={t.id} />
            </div>
          ))}
          {supervisorReplying && <SupervisorReplying />}
        </div>
      )}
      {canReply && replying && (
        <form className="flex items-center gap-2" onSubmit={(e) => void send(e)}>
          <MentionBox reply wrapClass="min-w-0 flex-1" className={`${field} w-full text-[12.5px]`} label="Reply" placeholder="Reply…" autoFocus value={text} picked={picked} onText={setText} />
          <button type="submit" className={`${button} text-xs`} disabled={busy || !text.trim()}>Send</button>
        </form>
      )}
      <div className="mt-0.5 flex items-center gap-3.5">
        {open && suggestion && canJudge && accepts && <button type="button" className={`${act} font-medium !text-ink`} disabled={busy || !can || t.anchor.state === "detached"} onClick={() => void actions.accept(t.id)}>Accept</button>}
        {open && suggestion && canJudge && <button type="button" className={act} disabled={busy} onClick={() => void actions.reject(t.id)}>Reject</button>}
        {canReply && <button type="button" className={act} onClick={() => setReplying((r) => !r)}>Reply</button>}
        {open && suggestion && !canJudge && <span className="text-xs text-ink-3">{`${judge ?? "The author"} accepts or rejects`}</span>}
        {open && !suggestion && canResolve && <button type="button" className={act} disabled={busy} onClick={() => void actions.resolve(t.id, true)}>Resolve</button>}
        {t.status === "resolved" && canResolve && <button type="button" className={act} disabled={busy} onClick={() => void actions.resolve(t.id, false)}>Reopen</button>}
        {canReply && seesReplies && <BrindleSeesReplies />}
      </div>
    </article>
  );
}

const draftWords = {
  comment: { name: "Comment", placeholder: "What should change here?", send: "Comment" },
  suggest: { name: "Why (optional)", placeholder: "Why (optional)", send: "Send suggestion" },
};

export function DraftCard({ draft, number, stale, busy, text, pickedMentions, onText, onSend, onCancel, change, className = `${card} bg-canvas-2` }: {
  draft: Draft; number: number; stale: boolean; busy: boolean;
  /* Its box: a card in the column, or (the planning doc) a note in the margin. */
  className?: string;
  text: string; pickedMentions?: PickedMention[]; onText(text: string, pickedMentions?: PickedMention[]): void;
  onSend(): void; onCancel(): void;
  /* A suggestion's change as it is typed on the page (null: nothing changed yet). */
  change?: { before: string; after: string } | null;
}) {
  const words = draft.kind === "comment" && draft.rail
    ? { name: "What needs to change?", placeholder: "What needs to change?", send: "Request changes" }
    // A draft saved before Ask left the toolbar may still say "ask": it is a comment now.
    : draftWords[draft.kind] ?? draftWords.comment;
  const mentions = draft.kind !== "suggest" && !draft.rail;
  const { canAskBrindle = true } = useContext(Mentions);
  const hasChange = !!change && (!!change.before || !!change.after);
  const asComment = draft.kind === "suggest" && !hasChange && !!text.trim();
  const ready = !stale && (draft.kind === "suggest" ? hasChange || asComment : !!text.trim());
  const send = () => {
    if (ready && !busy) onSend();
  };
  return (
    <form className={className} aria-label={draft.kind === "suggest" ? "New suggestion" : "New comment"} data-testid="thread-draft" data-stale={stale || undefined}
      onSubmit={(e) => { e.preventDefault(); send(); }}
      onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) send(); }}>
      <span className={onLine}>
        <ThreadNumber n={number} draft />
        <span className="min-w-0 truncate">{`${draft.where}${draft.kind === "suggest" ? " · your suggestion" : ""}`}</span>
        <span className="flex-1" />
        <span>not sent</span>
      </span>
      {draft.kind === "suggest" && (change && hasChange
        ? <Change before={change.before} after={change.after} />
        : <p className="font-medium text-ink">Type your change in the plan: what you delete is struck through, what you type is green.</p>)}
      {mentions
        ? <MentionBox multiline className={`${field} min-h-16 w-full text-[12.5px]`} label={words.name} placeholder={canAskBrindle ? `${words.placeholder} @brindle to ask.` : words.placeholder} autoFocus value={text} picked={pickedMentions} onText={onText} />
        : <textarea className={`${field} ${draft.kind === "suggest" ? "min-h-8" : "min-h-16"} w-full text-[12.5px]`} aria-label={words.name} placeholder={words.placeholder} autoFocus={draft.kind !== "suggest"} value={text} onChange={(e) => onText(e.target.value)} />}
      {stale && <p role="alert" className="text-xs text-fail">This part of the plan changed in a newer revision. Cancel, and start again on the new text.</p>}
      <div className="flex items-center gap-1.5">
        <button type="submit" className={`${draft.kind === "suggest" ? main : button} text-xs`} disabled={!ready || busy}>{asComment ? "Send as comment" : words.send}</button>
        <button type="button" className={`${quiet} text-xs`} onClick={onCancel}>{draft.kind === "suggest" ? "Discard" : "Cancel"}</button>
        <span className="flex-1" />
        <kbd className="rounded-sm border border-line-strong px-1 font-mono text-[10.5px] text-ink-3">{shortcut("⌘↵")}</kbd>
      </div>
    </form>
  );
}

const TABS: [ReviewTab, string][] = [["comments", "Comments"], ["decisions", "Decisions"], ["tasks", "Tasks"]];

export function Review({ plan, tab, onTab, todo, decided, onJump, where, draft, draftStale, busy, draftText, pickedMentions, onDraftText, onDraftSend, onDraftCancel, draftChange, actions, limits, accepts, onShow, shared, onCollapse, active, judge, workItems, work, canLink, inlineThreads, resolvedInMargin }: {
  /* False on a frozen version (Thread). */
  accepts?: boolean;
  plan: Plan;
  /* The design's items in the tracker, with what can be done to them (WorkPanel); replaces `workItems`. */
  work?: Work;
  /* Whether this person may link and create items (the Library checks too). */
  canLink?: boolean;
  limits?: ThreadLimits;
  tab: ReviewTab;
  onTab(tab: ReviewTab): void;
  todo: TodoItem[];
  decided: number;
  onJump(decision: string): void;
  /* A thread's place in the doc, in words. */
  where(thread: PlanThreadDTO): string;
  draft: Draft | null;
  draftText: string;
  pickedMentions?: PickedMention[];
  onDraftText(text: string, pickedMentions?: PickedMention[]): void;
  /* What the draft is on changed in a newer revision: it can't be sent. */
  draftStale: boolean;
  busy: boolean;
  onDraftSend(): void;
  onDraftCancel(): void;
  /* A suggestion's change, typed on the page. */
  draftChange?: { before: string; after: string } | null;
  actions: ThreadActions;
  /* Bring a thread's place in the doc into view. */
  onShow(thread: PlanThreadDTO): void;
  shared: Map<string, string[]>;
  onCollapse(): void;
  /* The thread followed from its text in the doc. */
  active?: number | null;
  /* Who accepts or rejects suggestions, for someone who can't. */
  judge?: string;
  workItems?: WorkItem[] | null;
  inlineThreads: ReadonlySet<number>;
  resolvedInMargin: boolean;
}) {
  const threads = plan.threads ?? [];
  const pendingNotes = usePendingNotes();
  const open = threads.filter((t) => t.status === "open");
  const answered = threads.filter((t) => t.status !== "open" && (t.kind === "suggestion" || !resolvedInMargin));
  const counts: Record<ReviewTab, string | null> = { comments: String(open.length), decisions: todo.length ? `${decided}/${todo.length}` : null, tasks: null };
  const nextNumber = Math.max(0, ...threads.map((t) => t.id)) + 1;
  const mentions = useContext(Mentions);
  const thread = (t: PlanThreadDTO) => <Thread key={t.id} thread={t} where={where(t)} busy={busy} can={plan.state === "open"} accepts={accepts} limits={limits} actions={actions} onShow={() => onShow(t)} active={active === t.id} judge={judge} supervisorReplying={isSupervisorReplying(t, plan, mentions)} />;
  let body: ReactNode;
  if (tab === "tasks") {
    body = (
      <>
        <div className="flex flex-col gap-2.5 px-3.5 py-3" data-testid="plan-tasks">
          {plan.split.length === 0 ? <p className="text-ink-3">This plan has no split yet.</p>
            : plan.state === "approved" ? <p className="text-ink-3">Its tasks are the live board above.</p>
            : work ? null : <Tasks plan={plan} shared={shared} />}
        </div>
        {work ? <WorkPanel work={work} split={plan.split} can={canLink ?? true} /> : <WorkItems items={workItems ?? null} />}
      </>
    );
  } else if (tab === "decisions") {
    body = (
      <>
        {todo.length > 0 ? (
          <div className="grid gap-1.5 border-b border-line px-3.5 py-3" data-testid="plan-todo">
            <div className="mb-0.5 flex items-center justify-between">
              <span className={`${label} text-[11px]`}>{decided === todo.length ? `Decided · ${decided} of ${todo.length}` : `To decide · ${decided} of ${todo.length}`}</span>
              <StateMark mark={decided === todo.length ? "done" : "waiting"} label={decided === todo.length ? "Decided" : "Pending decisions"} />
            </div>
            {todo.map((d) => (
              <button key={d.id} type="button" data-state={d.state} aria-current={d.state === "current" ? "step" : undefined} onClick={() => onJump(d.id)}
                className={`flex cursor-pointer items-center gap-2 text-left hover:text-ink ${d.state === "current" ? "font-semibold text-ink" : d.state === "done" ? "text-ink-3 line-through" : "text-ink-2"}`}>
                <StateMark mark={d.state === "done" ? "done" : "waiting"} label={d.state === "done" ? "Decided" : "Pending"} />
                {d.pick ? `${d.title} · ${d.pick}` : d.title}
              </button>
            ))}
          </div>
        ) : <p className="px-3.5 py-3 text-ink-3">This plan has no decisions to take.</p>}
      </>
    );
  } else {
    body = (
      <>
        {draft && <DraftCard key={`${draft.kind}:${draft.where}`} draft={draft} number={nextNumber} stale={draftStale} busy={busy} text={draftText} pickedMentions={pickedMentions} onText={onDraftText} onSend={onDraftSend} onCancel={onDraftCancel} change={draftChange} />}
        {open.filter(t => !inlineThreads.has(t.id)).map(thread)}
        {pendingNotes.map(item => <PendingNote key={item.client_id} item={item} />)}
        {open.length === 0 && !pendingNotes.length && !draft && <p className="px-3.5 py-3 text-ink-3">No open comments. Highlight any text in the plan to comment on it.</p>}
        {answered.length > 0 && (
          <div data-testid="plan-resolved">
            <p className={`${label} border-b border-line px-3.5 pb-1.5 pt-3 text-[11px]`}>{`Resolved · ${answered.length}`}</p>
            {answered.map(thread)}
          </div>
        )}
      </>
    );
  }
  return (
    <aside aria-label="Review details" className="mx-auto flex w-full max-w-[740px] flex-col border-t border-line text-[12.5px]" data-testid="plan-review">
      <div className="flex items-center gap-4 border-b border-line pl-3.5 pr-1.5 text-ink-3">
        <div role="tablist" aria-label="Review column" className="flex min-w-0 flex-1 gap-4">
          {TABS.map(([id, name]) => (
            <button key={id} type="button" role="tab" aria-selected={tab === id} className={`-mb-px cursor-pointer whitespace-nowrap border-b-2 pb-2 pt-2.5 ${tab === id ? "border-line-strong bg-here font-semibold text-ink" : "border-transparent hover:text-ink-2"}`} onClick={() => onTab(id)}>
              {name}
              {counts[id] !== null && <small className="ml-1 font-mono text-[11px] font-normal text-ink-2">{counts[id]}</small>}
            </button>
          ))}
        </div>
        <button type="button" className={`${quiet} px-1`} aria-label="Collapse the review column" aria-expanded title="Collapse the review column" data-testid="plan-review-collapse" onClick={onCollapse}>
          <ChevronRightIcon size={14} />
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-auto">{body}</div>
    </aside>
  );
}

/* The sign-off sheet (the Decisions tab, once a version is in sign-off): who signs this version and
   where each stands, then what changed since this person last read the doc. */
export interface SignOffRow {
  key: string;
  who: string;
  name: string;
  required: boolean;
  state: "signed" | "waiting" | "changes" | "waived" | "earlier";
  /* "6 min ago", or the earlier version they signed. */
  note?: string;
  /* Approved, then changed a decision pick on this revision: the approval stands, so the row says so only on hover. */
  pickedAfter?: boolean;
}

export const pickedAfterHint = (r: SignOffRow) => r.pickedAfter ? "Changed a pick after approving. The approval still counts." : undefined;

/* What a row says beside its name. */
export function signOffText(r: SignOffRow) {
  return r.state === "signed" ? `✓ approved${r.note ? ` ${r.note}` : ""}`
    : r.state === "changes" ? "changes requested" : r.state === "waived" ? "waived" : r.state === "earlier" ? r.note ?? "approved earlier" : r.required ? "waiting" : "not approved";
}

export function SignOffSheet({ version, rows, count }: {
  version: string;
  rows: SignOffRow[];
  count?: { signed: number; required: number } | null;
}) {
  return (
    <>
      <div className="grid gap-2.5" data-testid="plan-signoffs">
        <h3 className="m-0 flex items-baseline justify-between gap-2">
          <span className={`${label} text-[11px]`}>{`Approvals on ${version}`}</span>
          {count && <small className="text-[11px] text-ink-3">{count.signed} of {count.required} required</small>}
        </h3>
        {rows.length === 0 && <span className="text-ink-3">Nobody has been asked to approve yet.</span>}
        {(["required", "optional"] as const).map(group => <div key={group} data-group={group} className="grid gap-2">
          <div className="text-[11.5px]"><b>{group === "required" ? "Required" : "Optional"}</b><span className="text-ink-3"> · {group === "required" ? "the build waits for them" : "recorded, never hold the build"}</span></div>
        {rows.filter(r => r.required === (group === "required")).map((r) => (
          <span key={r.key} className="flex items-center gap-2 text-ink-2" title={pickedAfterHint(r)} data-testid={`signoff-${r.key}`} data-state={r.state} data-sign-off={r.required ? "required" : "optional"} data-picked-after={r.pickedAfter || undefined}>
            <Avatar who={r.who} />
            <span className="min-w-0 truncate font-medium text-ink">{r.name}</span>
            <span className="flex-1" />
            <span className={`flex-none whitespace-nowrap ${r.state === "signed" ? "text-pass" : r.state === "changes" ? "text-ink" : "text-ink-3"}`}>
              {signOffText(r)}
            </span>
          </span>
        ))}</div>)}
      </div>
    </>
  );
}

/* The column, collapsed: its two counts down a slim strip, and the way back. */
export function ReviewStrip({ comments, decisions, onOpen }: { comments: number; decisions: number; onOpen(): void }) {
  const said = `${comments} open ${comments === 1 ? "comment" : "comments"}, ${decisions} ${decisions === 1 ? "decision" : "decisions"} to take`;
  return (
    <button type="button" aria-label={`Open the review column: ${said}`} aria-expanded={false} title={`Open the review column (${said})`} data-testid="plan-review-strip" onClick={onOpen}
      className="flex w-10 shrink-0 cursor-pointer flex-col items-center gap-3 border-l border-line pt-2.5 text-ink-3 hover:bg-surface-2 hover:text-ink-2 focus-visible:-outline-offset-2">
      <ChevronRightIcon size={14} className="rotate-180" />
      <span className="grid justify-items-center gap-1" data-count="comments">
        <CommentIcon size={14} />
        <span className={`font-mono text-[11px] ${comments ? "text-ink" : ""}`}>{comments}</span>
      </span>
      <span className="grid justify-items-center gap-1" data-count="decisions">
        <StateMark mark={decisions ? "waiting" : "done"} label={decisions ? "Pending decisions" : "Decided"} />
        <span className={`font-mono text-[11px] ${decisions ? "text-ink" : ""}`}>{decisions}</span>
      </span>
    </button>
  );
}
