/* The drawn session view's conversation: a native agent's turns in one 736px
   column (design native-view-r3, critique.md). What the person and the agent
   say is prose at 15/24; a run of tool calls is one block on a soft fill, a
   32px line per call, the verb in its own column so the targets line up, and
   colour only on outcomes. A finished turn's work folds to one line when the
   next turn starts; turns before the context was last summarised fold into
   one chip at the top, with a rule where it happened. The permission and a
   stopped endpoint are cards in the flow (sap and fail tints); a request brindle
   is sending again is one quiet line. Copy names the agent, never a vendor's product.

   Scale: radius 4 (inline code, keys) / 6 (controls, wells: rounded-ctl) / 10
   (cards: rounded-card); type 15/24, 13/20, 12.5/20 mono, 12/19; spacing
   4 / 8 / 12 / 16 (inside a turn) / 32 (between turns). */

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { CheckIcon, ChevronDownIcon, ChevronRightIcon, CloseIcon } from "../../../components/icons";
import Logo from "../../../components/Logo";
import { button, main, quiet } from "../../../components/ui";
import { hunksOf, type FileDiff } from "../../Branch/parseDiff";
import { HunkLines } from "../SessionDiffEditor";
import { noteOf, planNotes, type TurnNote, type Worker } from "./notes";
import type { PermissionChoice, PermissionPort } from "./permission";
import { Prose } from "./Prose";
import { ReportCard, soft } from "./ReportCard";
import { afterNote, CAP, didOf, diffOf, duration, type Did, outcomeOf, outputOf, stepTime, targetIsCode, targetOf, verbOf, type Outcome } from "./steps";
import { acknowledgementOf, foldOf, forPerson, isOpen, layout, pendingPermission, stopped, tidy, toldCards, type Conversation as State, type Credit, type Failure, type Item, type Message, type Role, type Said, type Step, type Told, type Turn } from "./turns";

/* Level 1: a fill a step off the page, no edge, no shadow. */
const hair = "border-[color-mix(in_srgb,var(--line)_70%,transparent)]";
const credentialsResolved = "Sign-in issue resolved";

/* The endpoint answered with an error and brindle is sending the request again. */
export interface Resending {
  /* Where the requests go: the route ("Vertex europe-west4"), as the header names it. */
  route: string;
  status?: number | string | null;
  attempt: number;
  of: number;
  /* Seconds to the next attempt, when known. */
  inSeconds?: number | null;
  /* What Retry now sends (POST /agents/{id}/resend); null when the wait can't be cut short. */
  id?: string | null;
  /* Retry now's progress for this wait: on its way, released (the request is going now, so no
     countdown), unconfirmed (brindle held no such wait: it resends when the wait ends), or not
     delivered (Retry now again). */
  release?: "sending" | "sent" | "unconfirmed" | "failed" | null;
}

export interface ConversationProps {
  conversation: State;
  /* The agent's name, as the header gives it ("developer"). */
  agent: string;
  /* Where its commands run: "ledger · fix/rollup-rounding". */
  where?: string;
  /* The time now (Unix seconds), for how long a running call has run. */
  now?: number | null;
  /* How the permission card answers (permission.permissionPort for the pending call); null when
     its request can't be answered here by its id: the card then points to the Inbox. */
  permission?: PermissionPort | null;
  resending?: Resending | null;
  onResendNow?: () => void;
  onContinue?: () => void;
  continuing?: boolean;
  /* A lead's conversation or a worker's: what brindle does behind the scenes is left out of the
     person's view (turns.forPerson). Without it, everything is drawn. */
  role?: Role;
  /* Team chat (s3, UC-25, UC-32): a teammate reading this session's log through a channel. Nothing here
     answers anything: no answer buttons on a permission, no keys, no Continue or Retry now. */
  readOnly?: boolean;
  /* Team chat (s3, UC-65): teammates' notes given from outside the log, drawn as Told-by cards that stay in
     view when their turn folds (a told prompt in the log is one already). */
  told?: Told[];
}

export function Conversation({ conversation, agent, where, now = null, permission: port = null, resending = null, onResendNow: resendNow, onContinue: carryOn, continuing, role, readOnly = false, told }: ConversationProps) {
  const scroller = useRef<HTMLDivElement>(null);
  const [atFoot, setAtFoot] = useState(true);
  // Read-only: the hold on the owner's machine is the only authority, so nothing here can answer it.
  const permission = readOnly ? null : port;
  const onResendNow = readOnly ? undefined : resendNow;
  const onContinue = readOnly ? undefined : carryOn;
  const view = useMemo(() => forPerson(conversation.turns, role), [conversation.turns, role]);
  const { folded, summary, shown } = useMemo(() => layout({ ...conversation, turns: view.turns }), [conversation, view]);
  const cards = useMemo(() => toldCards({ folded, shown }, told), [folded, shown, told]);
  const asked = pendingPermission(conversation);
  const failure = stopped(conversation);
  const lastCompleted = conversation.turns.reduce(
    (seq, turn) => turn.reason === "done" || turn.reason === "max_steps" ? turn.seq : seq, 0,
  );

  // Kept at its foot while it is there: new work scrolls into view; scrolled up, it stays put.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && atFoot) el.scrollTop = el.scrollHeight;
  }, [conversation, atFoot]);

  const onScroll = () => {
    const el = scroller.current;
    if (el) setAtFoot(el.scrollHeight - el.scrollTop - el.clientHeight < 48);
  };
  const jump = () => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
    setAtFoot(true);
  };

  const notes = useMemo(() => planNotes(conversation.turns), [conversation.turns]);
  const ctx: Ctx = { agent, where, now, asked, permission, failure, lastCompleted, onContinue, continuing, notes, role, credits: view.credits, task: view.task ?? null, readOnly, told: cards.byTurn };
  const last = shown[shown.length - 1];
  return (
    <div className="native-view relative flex min-h-0 flex-1 flex-col" data-testid="native-conversation" data-state={readOnly ? "read-only" : undefined}>
      <div ref={scroller} onScroll={onScroll} className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto flex w-full max-w-[736px] flex-col gap-8 px-6 pb-6 pt-8">
          {(folded.length > 0 || summary || cards.early.length > 0) && <History turns={folded} summary={summary} agent={agent} told={cards.early} ctx={ctx} />}
          {shown.map((turn) => (
            <TurnView key={turn.seq} turn={turn} latest={turn === last} live={turn === last ? conversation.live : ""} resending={turn === last && isOpen(turn) ? resending : null} onResendNow={onResendNow} ctx={ctx} />
          ))}
        </div>
      </div>
      {!atFoot && (
        <div className="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center">
          <button type="button" className={`${button} pointer-events-auto bg-canvas`} onClick={jump}>
            <ChevronDownIcon size={12} />
            Jump to latest
          </button>
        </div>
      )}
    </div>
  );
}

interface Ctx {
  agent: string;
  where?: string;
  now: number | null;
  asked: Step | null;
  permission: PermissionPort | null;
  failure: Failure | null;
  lastCompleted: number;
  onContinue?: () => void;
  continuing?: boolean;
  /* How brindle's notes are condensed (notes.ts); empty for the cards. */
  notes: Map<number, TurnNote>;
  role?: Role;
  /* The lead's words that answer a worker's report (turns.forPerson). */
  credits: Map<Said, Credit>;
  /* A worker's chat: the message that gave it its task. */
  task: Message | null;
  /* A teammate reading (Conversation's readOnly). */
  readOnly: boolean;
  /* Told-by cards given from outside the log, by the shown turn they arrived in (turns.toldCards). */
  told: Map<number, Told[]>;
}

/* ---------- earlier turns and the summary rule ---------- */

const clock = (ts: number) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

function History({ turns, summary, agent, told, ctx }: { turns: Turn[]; summary: { at: number; text: string } | null; agent: string; told: Told[]; ctx: Ctx }) {
  const [open, setOpen] = useState(false);
  const steps = turns.reduce((n, t) => n + foldOf(t).steps.length, 0);
  return (
    <div className="flex flex-col gap-3">
      {/* Teammates' notes from the folded turns stay in view above the chip (UC-65), so opened, those
          turns don't draw them again. */}
      {told.map((t, i) => <ToldCard key={`${t.at}:${i}`} told={t} pinned />)}
      {turns.length > 0 && (
        <div className="flex justify-center">
          <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className={`flex h-7 items-center gap-2 rounded-ctl ${soft} px-3 text-[12.5px] text-ink-2`} data-testid="earlier-turns">
            {open ? <ChevronDownIcon size={12} className="text-ink-3" /> : <ChevronRightIcon size={12} className="text-ink-3" />}
            {turns.length} earlier {turns.length === 1 ? "turn" : "turns"}
            <span className="text-ink-3">
              · {clock(turns[0].start)} to {clock(turns[turns.length - 1].end ?? turns[turns.length - 1].start)} · {steps} {steps === 1 ? "step" : "steps"}
            </span>
          </button>
        </div>
      )}
      {open && (
        <div className="flex flex-col gap-8 pb-3">
          {turns.map((t) => <TurnView key={t.seq} turn={t} latest={false} live="" resending={null} ctx={ctx} toldPinned />)}
        </div>
      )}
      {summary && (
        <div className="flex items-center gap-3 text-[12px] text-ink-3" role="separator" data-testid="summarised">
          <span className={`h-px flex-1 border-t ${hair}`} />
          Context summarised at {clock(summary.at)}. The turns above stay readable; {agent} works from their summary.
          <span className={`h-px flex-1 border-t ${hair}`} />
        </div>
      )}
    </div>
  );
}

/* ---------- one turn ---------- */

function TurnView({ turn, latest, live, resending, onResendNow, ctx, toldPinned = false }: { turn: Turn; latest: boolean; live: string; resending: Resending | null; onResendNow?: () => void; ctx: Ctx; /* its Told-by card is drawn above the chip */ toldPinned?: boolean }) {
  const [unfolded, setUnfolded] = useState(false);
  const note = noteOf(ctx.notes, turn);
  // A teammate's note that started the turn, or arrived while it ran: its card stays above the fold, and
  // the folded line says the work came after it (UC-65).
  const toldActivity = turn.prompt?.activity?.kind === "told" ? turn.prompt.activity : null;
  const given = ctx.told.get(turn.seq) ?? [];
  const toldBy = toldActivity?.by ?? given[0]?.by ?? null;
  const givenCards = given.map((t, i) => <ToldCard key={`${t.at}:${i}`} told={t} />);
  if (toldActivity && toldPinned && turn.items.length === 0) return null;
  // A finished turn's work folds when the next turn starts; the latest stays open. A turn
  // whose fold carries its note or its workers' state folds as soon as it ends.
  const fold = (!latest || !!note.label || !!note.workers) && !isOpen(turn);
  const { answer, work, steps } = foldOf(turn);
  const resolved = turn.seq < ctx.lastCompleted
    ? work.find((item) => item.kind === "error" && item.error === "CredentialError")
    : undefined;
  const acknowledgement = turn.prompt?.activity ? acknowledgementOf(turn) : null;
  if (note.hide) return null;
  if (note.line && (turn.items.length === 0 || acknowledgement) && !isOpen(turn)) {
    return (
      <div data-activity="" className="[&+[data-activity]]:-mt-5">
        <WorkerLine worker={note.line} now={ctx.now} />
      </div>
    );
  }
  if (!note.label && turn.prompt?.activity && turn.reason === "done" && !turn.summarised && (turn.items.length === 0 || acknowledgement)) {
    return (
      <div data-activity="" className="[&+[data-activity]]:-mt-5">
        {!(toldActivity && toldPinned) && <MessageOf message={turn.prompt} acknowledgement={acknowledgement?.text} ctx={ctx} />}
        {givenCards}
      </div>
    );
  }
  // Steps that only read the note aren't drawn, nor is a bare "Noted." under a note's own fold.
  const drawn = (list: Item[]) => list.filter((i) => !(note.quietSteps && i.kind === "steps") && i !== acknowledgement);
  const items = fold && !unfolded ? null : drawn(turn.items);
  const said = answer && answer !== acknowledgement ? answer : null;
  const folds = fold && (drawn(work).length > 0 || unfolded || !!note.label);
  return (
    <section className="flex flex-col gap-4" data-testid="turn" data-state={isOpen(turn) ? "open" : "done"}>
      {note.line ? <WorkerLine worker={note.line} now={ctx.now} /> : turn.prompt && !note.bare && !(toldActivity && toldPinned) && <MessageOf message={turn.prompt} ctx={ctx} />}
      {givenCards}
      {folds && <Folded turn={turn} steps={steps} work={work} resolved={!!resolved} open={unfolded} onToggle={() => setUnfolded(!unfolded)} note={note} now={ctx.now} light={ctx.role === "worker"} toldBy={toldBy} />}
      {folds && unfolded && note.label && turn.prompt && <MessageOf message={turn.prompt} ctx={ctx} />}
      {items ? items.map((item, i) => <ItemView key={i} item={item} resolved={item === resolved} ctx={ctx} />) : said && <Words reply={said} ctx={ctx} />}
      {folds && unfolded && note.workers?.map((w) => w.report && <MessageView key={w.branch ?? w.who} message={w.report} />)}
      {live && <Prose text={live} tail={<Caret />} />}
      {resending && <Retrying resending={resending} onResendNow={onResendNow} />}
    </section>
  );
}

/* What the agent said; in a lead's view, words that answer a worker's report carry its credit line. */
function Words({ reply, ctx }: { reply: Said; ctx: Ctx }) {
  const credit = ctx.credits.get(reply);
  if (!credit) return <ReplyText reply={reply} />;
  return (
    <div className="flex flex-col gap-3.5">
      <CreditLine credit={credit} />
      <ReplyText reply={reply} />
    </div>
  );
}

/* Who did the work the words report: a dot, the worker's profile, its branch, how long it took. */
function CreditLine({ credit }: { credit: Credit }) {
  return (
    <div className="flex items-center gap-1.5 text-[12px] leading-[19px] text-ink-3" data-testid="credit">
      <span className="size-1.5 shrink-0 rounded-full bg-pass" aria-hidden />
      <span className="text-ink-2">{credit.who}</span>
      <span className="min-w-0 truncate">
        {credit.branch && `on ${credit.branch}`}
        {credit.branch && credit.seconds !== null && " · "}
        {credit.seconds !== null && duration(credit.seconds)}
      </span>
    </div>
  );
}

/* A message in the flow: in a worker's chat, every message brindle sends it is one soft pill (WorkerNote). */
function MessageOf({ message, acknowledgement, ctx }: { message: Message; acknowledgement?: string; ctx: Ctx }) {
  if (message.activity?.kind === "told") return <ToldCard told={{ by: message.activity.by, text: message.activity.text, at: message.at }} />;
  if (ctx.role === "worker" && message.from !== null) return <WorkerNote message={message} task={message === ctx.task} />;
  return <MessageView message={message} acknowledgement={acknowledgement} />;
}

/* What a message from brindle says, in a few words: its task's first sentence (and how long the
   task is), a review's verdict, else brindle's one-line summary of it. */
function workerSummary(message: Message, task: boolean): { text: string; lines: number | null } {
  const a = message.activity;
  if (a?.kind === "notice" && a.about === "review") {
    if (a.verdict === "approved") return { text: a.merged ? "Approved and merged" : "Approved", lines: null };
    const n = a.changes;
    return { text: n == null ? "Review asked for changes" : `Review asked for ${n} ${n === 1 ? "change" : "changes"}`, lines: null };
  }
  const lines = message.text.split("\n").filter((l) => l.trim());
  const first = lines[0]?.trim() ?? "";
  if (task) return { text: `Task: ${/^(.+?)[.!?](?:\s|$)/.exec(first)?.[1] ?? first}`, lines: lines.length > 1 ? lines.length : null };
  return { text: a?.kind === "notice" ? a.text : first, lines: null };
}

/* A pill's fill: a little firmer than a block's, as it is the only shape a round of a worker's chat fills. */
const bubble = "bg-[color-mix(in_srgb,var(--surface-2)_72%,transparent)]";

/* A message brindle sent a worker (its task, a review's findings, the verdict): a soft pill hugging
   the braid and what it says in a few words; the braid says whose it is. It opens in place into a
   card on the same fill: an open task is headed "Task · N lines", the whole text under it. */
function WorkerNote({ message, task }: { message: Message; task: boolean }) {
  const { text, lines } = workerSummary(message, task);
  return (
    <details className={`group w-fit max-w-full rounded-[15px] text-[12.5px] leading-[20px] text-ink-2 open:w-auto open:rounded-[12px] ${bubble}`} data-testid="brindle-line" data-state={task ? "task" : "note"}>
      <summary className="flex cursor-pointer list-none items-center gap-[7px] rounded-[15px] py-[5px] pl-[11px] pr-[13px] [&::-webkit-details-marker]:hidden">
        <Logo mark className="shrink-0 text-ink-3 [&_path]:stroke-current! [&_svg]:h-[10.5px]! [&_svg]:w-[15px]!" />
        <span className={`min-w-0 truncate ${task ? "group-open:hidden" : ""}`}>{text}</span>
        {task && <span className="hidden shrink-0 group-open:inline">Task</span>}
        {lines !== null && <span className="-ml-px shrink-0 text-ink-3">· {lines} lines</span>}
      </summary>
      <p className="whitespace-pre-wrap break-words pb-[11px] pl-[33px] pr-4 pt-px text-[13px]">{message.text}</p>
    </details>
  );
}

function ReplyText({ reply }: { reply: Said }) {
  if (!reply.stopped) return <Prose text={reply.text} />;
  return (
    <div className="flex flex-col gap-2" data-testid="stopped-reply">
      <Prose text={reply.text} />
      <p className="text-[12px] leading-[19px] text-ink-3">Stopped by you</p>
    </div>
  );
}

function ItemView({ item, resolved, ctx }: { item: Item; resolved: boolean; ctx: Ctx }) {
  switch (item.kind) {
    case "said":
      return <Words reply={item} ctx={ctx} />;
    case "message":
      return <MessageOf message={item} ctx={ctx} />;
    case "note":
      return <p className="text-[12px] leading-[19px] text-ink-3">{item.text}</p>;
    case "error":
      if (resolved) {
        return (
          <div className="flex items-center gap-2 rounded-card bg-canvas-2 p-3 text-[13px] text-ink" data-testid="stopped" data-state="resolved">
            <CheckIcon size={13} className="text-pass" />
            {credentialsResolved}
          </div>
        );
      }
      return item === ctx.failure ? <Stopped failure={item} onContinue={ctx.onContinue} continuing={ctx.continuing} /> : <p className="text-[13px] text-fail">{item.message}</p>;
    case "steps": {
      const held = ctx.asked && item.steps.includes(ctx.asked) ? ctx.asked : null;
      const rows = held ? item.steps.filter((s) => s !== held) : item.steps;
      return (
        <>
          {rows.length > 0 && <StepsBlock steps={rows} now={ctx.now} />}
          {held && (ctx.readOnly
            ? <ReadOnlyPermission step={held} agent={ctx.agent} where={ctx.where} />
            : <Permission step={held} agent={ctx.agent} where={ctx.where} port={ctx.permission} />)}
        </>
      );
    }
  }
}

/* A teammate's note (Team chat, UC-65): "Told by @maya", what they wrote, and when. Information from a named
   teammate, never the person's instruction; it stays in view when its turn folds. */
function ToldCard({ told, pinned = false }: { told: Told; pinned?: boolean }) {
  return (
    <ReportCard testId="told" tone="info" pinned={pinned} title={<>Told by <span className="font-mono text-[12.5px]">@{told.by}</span></>}
      from={<span className="shrink-0 text-ink-3">· {clock(told.at)} · information, not an instruction</span>}>
      <Prose text={told.text} />
    </ReportCard>
  );
}

function MessageView({ message, acknowledgement }: { message: Message; acknowledgement?: string }) {
  const activity = message.activity;
  const time = <span className="shrink-0 text-ink-3">· {clock(message.at)}</span>;
  if (activity?.kind === "told") return <ToldCard told={{ by: activity.by, text: activity.text, at: message.at }} />;
  if (activity?.kind === "notice") {
    return (
      <details className="group px-1 py-1 text-[12px] leading-[19px] text-ink-2" data-testid="notice">
        <summary className="flex cursor-pointer list-none items-baseline gap-1.5 rounded-ctl [&::-webkit-details-marker]:hidden">
          <span className="size-1.5 shrink-0 -translate-y-px rounded-full bg-ink-3" aria-hidden />
          <span className="line-clamp-2 min-w-0 break-words">{activity.text}</span>
          {time}
          <span className="ml-auto shrink-0 pl-2 text-ink-3 group-hover:text-ink">
            <span className="group-open:hidden">Show raw</span>
            <span className="hidden group-open:inline">Hide raw</span>
          </span>
        </summary>
        <pre className={`mt-1 overflow-x-auto whitespace-pre-wrap break-words rounded-ctl ${soft} p-2 text-ink-2`}>{activity.raw}</pre>
        {acknowledgement && <p className="px-2 pt-1 text-ink-3">{acknowledgement}</p>}
      </details>
    );
  }
  if (activity?.kind === "report") {
    const { summary, branch } = activity;
    const long = summary.length > 240 || summary.split("\n").length > 4;
    // Ids are dropped from the preview only; opened, the report reads as the worker wrote it.
    const preview = tidy(summary.split("\n")[0]).slice(0, 160).trimEnd();
    const summaryClass = "whitespace-pre-wrap break-words text-ink-2";
    return (
      <ReportCard testId="worker-report" tone="done" title={`${message.from} finished`}
        from={<>{branch && <span className="min-w-0 break-words text-ink-2">on {branch}</span>}{time}</>}>
        {long ? (
          <details className="group">
            <summary className="cursor-pointer list-none rounded-ctl text-ink-3 [&::-webkit-details-marker]:hidden">
              <span className="group-open:hidden">
                <span className={`${summaryClass} mb-1 block`}>{preview}…</span>
                Show full report
              </span>
              <span className="hidden group-open:inline">Collapse report</span>
            </summary>
            <p className={summaryClass}>{summary}</p>
          </details>
        ) : <p className={summaryClass}>{summary}</p>}
      </ReportCard>
    );
  }
  return (
    <div className="flex flex-col items-end" data-testid="message" data-from="you">
      <div className="max-w-[82%] rounded-card bg-surface-2 px-3.5 py-2">
        <Prose text={message.text} />
      </div>
    </div>
  );
}

function Counts({ add, del }: { add: number; del: number }) {
  return (
    <span className="ml-1 font-mono text-[12px]">
      <span className="text-pass">+{add}</span> <span className="text-fail">−{del}</span>
    </span>
  );
}

/* One thing a folded turn's work did, in a few words. */
function DidView({ did }: { did: Did }) {
  switch (did.kind) {
    case "merge":
      return (
        <>
          merged {did.branch}
          {did.add !== null && did.del !== null && <Counts add={did.add} del={did.del} />}
        </>
      );
    case "assign":
      return <>assigned {did.who}{did.branch && ` on ${did.branch}`}</>;
    case "edit":
      return (
        <>
          edited {did.files} {did.files === 1 ? "file" : "files"}
          <Counts add={did.add} del={did.del} />
        </>
      );
    case "failed":
      return <span className="text-fail">{did.n} failed</span>;
    case "told":
      return <span data-testid="after-note">after @{did.by}'s note</span>;
  }
}

/* A finished turn's work on one line: how many steps, what they did, how long. On a soft card; in a
   worker's chat (light), a quiet line with no card over the worker's own words, as that work is
   theirs, so a round there reads as two voices: brindle's pill, then the worker. */
function Folded({ turn, steps, work, resolved, open, onToggle, note, now, light = false, toldBy = null }: { turn: Turn; steps: Step[]; work: Item[]; resolved: boolean; open: boolean; onToggle(): void; note: TurnNote; now: number | null; light?: boolean; toldBy?: string | null }) {
  const did = afterNote(toldBy, didOf(steps));
  const n = steps.length;
  const said = work.filter((i) => i.kind !== "steps").length;
  const count = n > 0 ? `${n} ${n === 1 ? "step" : "steps"}` : `${said} ${said === 1 ? "message" : "messages"}`;
  const label = note.label;
  // One worker's state sits on the fold's own row, in place of the turn's time; more get a row each.
  const workers = note.workers ?? [];
  const only = workers.length === 1 ? workers[0] : null;
  return (
    <div className={light ? "-mb-3 -mt-0.5 flex flex-col" : `flex flex-col rounded-card ${soft} p-1`} data-look={light ? "line" : "card"}>
      <button type="button" aria-expanded={open} onClick={onToggle} className={light ? "flex h-[22px] w-fit max-w-full items-center gap-1.5 rounded-ctl pl-px text-left text-[12.5px]" : "flex h-8 items-center gap-2 rounded-ctl pl-2 pr-2.5 text-left text-[13px]"} data-testid="folded-work" data-state={resolved ? "resolved" : undefined}>
        <span className="text-ink-3">{open ? <ChevronDownIcon size={12} /> : <ChevronRightIcon size={12} />}</span>
        <span className={`${light ? "shrink-0 text-ink-2" : "font-medium text-ink"} ${label ? "min-w-0 truncate" : ""}`}>{resolved ? credentialsResolved : label ? label.strong : count}</span>
        <span className={`min-w-0 truncate text-ink-2 ${light ? "" : "flex-1"}`}>
          {label?.rest}
          {label && n > 0 && <span className="text-ink-3">{label.rest && <span className="mx-1.5">·</span>}{count}</span>}
          {did.map((d, i) => (
            <span key={i} data-did={d.kind}>
              {(i > 0 || !!label) && <span className="mx-1.5 text-ink-3">·</span>}
              <DidView did={d} />
            </span>
          ))}
        </span>
        {only ? <WorkerState worker={only} now={now} /> : turn.end !== null && (
          <span className="shrink-0 font-mono text-[12px] text-ink-3">{light && <span className="mr-2">·</span>}{duration(turn.end - turn.start)}</span>
        )}
      </button>
      {workers.length > 1 && workers.map((w) => (
        <div key={w.branch ?? w.who} className="flex h-8 items-center gap-2 pl-7 pr-2.5 text-[13px]" data-testid="worker-row">
          <span className="min-w-0 flex-1 truncate text-ink-2">{w.who}{w.branch && ` on ${w.branch}`}</span>
          <WorkerState worker={w} now={now} />
        </div>
      ))}
    </div>
  );
}

/* ---------- a worker, condensed (notes.ts) ---------- */

const workerTime = (w: Worker, now: number | null) => {
  const end = w.finished ?? now;
  return w.started !== null && end !== null && end > w.started ? duration(end - w.started) : null;
};

/* How far a worker got, as a step's outcome reads: the mark carries the colour, then the time it took. */
function WorkerState({ worker, now }: { worker: Worker; now: number | null }) {
  const done = worker.finished !== null;
  const time = workerTime(worker, now);
  return (
    <span className="flex shrink-0 items-center gap-1.5 text-[12.5px] text-ink-2" data-testid="worker-state" data-state={done ? "finished" : "working"}>
      {done ? <CheckIcon size={13} className="text-pass" /> : <span className="size-1.5 rounded-full bg-branch" />}
      {done ? "finished" : "working"}
      {time && <span className="ml-1.5 min-w-[38px] text-right font-mono text-[12px] text-ink-3">{time}</span>}
    </span>
  );
}

/* One line for a worker, where its latest news arrived: working since, then finished in. It opens on the report. */
function WorkerLine({ worker, now }: { worker: Worker; now: number | null }) {
  const done = worker.finished !== null;
  const time = workerTime(worker, now);
  const summary = worker.report?.activity?.kind === "report" ? worker.report.activity.summary : null;
  return (
    <details className="group px-1 text-[13px] leading-[20px] text-ink-2" data-testid="worker-line" data-state={done ? "finished" : "working"}>
      <summary className={`flex list-none items-center gap-2 rounded-ctl [&::-webkit-details-marker]:hidden ${summary ? "cursor-pointer" : "cursor-default"}`} onClick={(e) => !summary && e.preventDefault()}>
        {done ? <CheckIcon size={13} className="shrink-0 text-pass" /> : <span className="mx-[3.5px] size-1.5 shrink-0 rounded-full bg-branch" aria-hidden />}
        <span className="min-w-0 truncate">
          <span className="text-ink">{worker.who} {done ? "finished" : "working"}</span>
          {worker.branch && ` on ${worker.branch}`}
        </span>
        {time && <span className="shrink-0 font-mono text-[12px] text-ink-3">{time}</span>}
        {summary && <span className="shrink-0 text-ink-3"><ChevronRightIcon size={12} className="group-open:hidden" /><ChevronDownIcon size={12} className="hidden group-open:block" /></span>}
      </summary>
      {summary && <p className={`mt-2 whitespace-pre-wrap break-words rounded-ctl ${soft} px-3 py-2`}>{summary}</p>}
    </details>
  );
}

/* ---------- tool calls ---------- */

/* Rows of the block: a call each, except that reads in a row which all went through read as one. */
type Row = { kind: "step"; step: Step } | { kind: "reads"; steps: Step[] };

function rowsOf(steps: Step[]): Row[] {
  const rows: Row[] = [];
  for (const step of steps) {
    const read = step.name === "Read" && step.result && !step.result.isError;
    const prev = rows[rows.length - 1];
    if (read && prev?.kind === "reads") prev.steps.push(step);
    else if (read && prev?.kind === "step" && prev.step.name === "Read" && prev.step.result && !prev.step.result.isError) rows[rows.length - 1] = { kind: "reads", steps: [prev.step, step] };
    else rows.push({ kind: "step", step });
  }
  return rows;
}

function StepsBlock({ steps, now }: { steps: Step[]; now: number | null }) {
  return (
    <div className={`flex flex-col rounded-card ${soft} p-1`} data-testid="steps">
      {rowsOf(steps).map((row) => (row.kind === "reads" ? <Reads key={row.steps[0].id} steps={row.steps} now={now} /> : <StepRow key={row.step.id} step={row.step} now={now} />))}
    </div>
  );
}

const rowClass = "flex h-8 w-full items-center gap-2 rounded-ctl pl-2 pr-2.5 text-left text-[13px]";

/* Reads in a row on one line; opened, a row per read, each opening on what it read. */
function Reads({ steps, now }: { steps: Step[]; now: number | null }) {
  const [open, setOpen] = useState(false);
  const paths = steps.map(targetOf);
  return (
    <div data-testid="reads" data-state="done">
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className={rowClass}>
        <span className="text-ink-3">{open ? <ChevronDownIcon size={12} /> : <ChevronRightIcon size={12} />}</span>
        <span className="w-[46px] shrink-0 font-medium text-ink">Read</span>
        <span className="min-w-0 flex-1 truncate font-mono text-[12.5px] text-ink-2">
          <span className="mr-2 font-sans text-[13px]">{steps.length} files</span>
          {paths.slice(0, 3).join(", ")}
          {paths.length > 3 && ` +${paths.length - 3}`}
        </span>
      </button>
      {open && (
        <div className="flex flex-col pl-4">
          {steps.map((s) => <StepRow key={s.id} step={s} now={now} />)}
        </div>
      )}
    </div>
  );
}

function StepRow({ step, now }: { step: Step; now: number | null }) {
  const outcome = outcomeOf(step);
  const failed = outcome?.kind === "fail";
  // A call opens on what came back when it fails, whether it was drawn failed or
  // failed while running; the rest open on a click. Closed by hand, it stays closed.
  const [open, setOpen] = useState(failed);
  const [wasFailed, setWasFailed] = useState(failed);
  if (failed !== wasFailed) {
    setWasFailed(failed);
    if (failed) setOpen(true);
  }
  const diff = step.result && !step.result.isError ? diffOf(step) : null;
  const output = diff ? [] : outputOf(step);
  const time = stepTime(step, now);
  const opens = !!diff || output.length > 0;
  const state = outcome?.kind === "running" ? "running" : outcome?.kind === "fail" ? "failed" : "done";
  return (
    <div data-testid="step" data-state={state}>
      <button type="button" aria-expanded={open} onClick={() => opens && setOpen(!open)} className={`${rowClass} ${opens ? "" : "cursor-default"}`}>
        <span className="text-ink-3">{open ? <ChevronDownIcon size={12} /> : <ChevronRightIcon size={12} />}</span>
        <span className="w-[46px] shrink-0 truncate font-medium text-ink">{verbOf(step.name)}</span>
        <span className={`min-w-0 flex-1 truncate ${targetIsCode(step) ? "font-mono text-[12.5px] text-ink-2" : "text-ink-2"}`}>{targetOf(step)}</span>
        <OutcomeView outcome={outcome} />
        {time && <span className="w-[38px] shrink-0 text-right font-mono text-[12px] text-ink-3">{time}</span>}
      </button>
      {open && opens && (
        <div className="px-1 pb-1 pt-0.5">{diff ? <DiffWell lines={diff.lines} start={diff.start} /> : <Output lines={output} failed={step.result?.isError} />}</div>
      )}
    </div>
  );
}

function OutcomeView({ outcome }: { outcome: Outcome }) {
  if (!outcome) return null;
  switch (outcome.kind) {
    case "pass":
      return (
        <span className="flex shrink-0 items-center gap-1.5 text-[12.5px] text-ink-2">
          <CheckIcon size={13} className="text-pass" />
          {outcome.text}
        </span>
      );
    case "fail":
      return (
        <span className="flex shrink-0 items-center gap-1.5 text-[12.5px] text-fail" data-outcome="fail">
          <CloseIcon size={12} />
          {outcome.text}
        </span>
      );
    case "running":
      return (
        <span className="flex shrink-0 items-center gap-1.5 text-[12.5px] text-ink-2" data-outcome="running">
          <span className="size-1.5 rounded-full bg-branch" />
          running
        </span>
      );
    case "asked":
      return (
        <span className="flex shrink-0 items-center gap-1.5 text-[12.5px] text-sap">
          <span className="size-1.5 rounded-full bg-sap" />
          waiting
        </span>
      );
    case "diff":
      return (
        <span className="shrink-0 font-mono text-[12px]">
          <span className="text-pass">+{outcome.add}</span> <span className="text-fail">−{outcome.del}</span>
        </span>
      );
  }
}

/* A well inside its block: the field's ground, 4px in, so its 6px corners sit inside the block's 10. */
const well = "rounded-ctl bg-field";

/* Lines past CAP wait behind "Show N more". */
function useCap(lines: string[]): [string[], ReactNode] {
  const [all, setAll] = useState(false);
  const more = lines.length - CAP;
  if (all || more <= 0) return [lines, null];
  return [
    lines.slice(0, CAP),
    <button type="button" className="mt-1 text-[12px] text-ink-2 underline decoration-line-strong underline-offset-2 hover:text-ink" onClick={() => setAll(true)}>
      Show {more} more
    </button>,
  ];
}

function Output({ lines, failed = false }: { lines: string[]; failed?: boolean }) {
  const [shown, more] = useCap(lines);
  return (
    <div className={`${well} overflow-x-auto px-3 py-2 font-mono text-[12px] leading-[19px] ${failed ? "text-ink" : "text-ink-2"}`} data-testid="output">
      {shown.map((l, i) => <div key={i} className="whitespace-pre">{l || " "}</div>)}
      {more}
    </div>
  );
}

/* An Edit's or a Write's change in a well, drawn by the review sheet's hunk renderer
   as an outcome: the file's line numbers (when known), removed lines on the fail tint. */
function DiffWell({ lines, start }: { lines: string[]; start: number | null }) {
  const [shown, more] = useCap(lines);
  const old = shown.filter((l) => l[0] !== "+").length;
  const neu = shown.filter((l) => l[0] !== "-").length;
  const file: FileDiff = { path: "", oldPath: null, status: "modified", added: 0, removed: 0, binary: false, lines: [`@@ -${start ?? 1},${old} +${start ?? 1},${neu} @@`, ...shown], blob: null };
  return (
    <div className={`${well} overflow-x-auto py-1.5`} data-testid="diff">
      <HunkLines file={file} hunk={hunksOf(file)[0]} split={false} gutter={start !== null} tone="outcome" font="font-mono text-[12.5px]" />
      {more && <div className="px-3">{more}</div>}
    </div>
  );
}

/* The reply still arriving: a soft caret after its text. */
function Caret() {
  return <span className="ml-0.5 inline-block h-[14px] w-[7px] translate-y-[2px] rounded-[2px] bg-branch/70" aria-hidden />;
}

/* ---------- the permission ---------- */

function asking(step: Step, agent: string): string {
  if (step.name === "Bash") return `${agent} wants to run a command`;
  if (step.name === "Edit") return `${agent} wants to edit a file`;
  if (step.name === "Write") return `${agent} wants to write a file`;
  return `${agent} wants to use ${step.name}`;
}

/* In the flow on a warm tint, no edge and no shadow. What "always" would allow is in that button's own
   words; enter allows once and esc denies, unless the person is typing somewhere. */
function Permission({ step, agent, where, port }: { step: Step; agent: string; where?: string; port: PermissionPort | null }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const answer = async (choice: PermissionChoice) => {
    if (!port || busy) return;
    setBusy(true);
    setError(null);
    try {
      await port.answer(choice);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };
  const answerRef = useRef(answer);
  answerRef.current = answer;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
      const t = e.target as HTMLElement | null;
      if (t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT", "BUTTON"].includes(t.tagName))) return;
      if (e.key === "Enter") {
        e.preventDefault();
        void answerRef.current("allow_once");
      } else if (e.key === "Escape") {
        e.preventDefault();
        void answerRef.current("deny");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const diff = diffOf(step);
  const off = !port || busy;
  return (
    <div className="rounded-card bg-sap-soft p-3" data-testid="permission" data-state="waiting">
      <div className="flex items-center gap-2 px-1 text-[13px]">
        <span className="size-1.5 shrink-0 rounded-full bg-sap" />
        <span className="font-medium text-ink">{asking(step, agent)}</span>
        <span className="flex-1" />
        {where && <span className="truncate text-[12px] text-ink-2">in {where}</span>}
      </div>
      {step.name === "Bash" ? (
        <div className={`mt-2.5 ${well} overflow-x-auto px-3 py-2 font-mono text-[12.5px] leading-[20px] text-ink`}>
          <span className="select-none text-ink-3">$ </span>
          {targetOf(step)}
        </div>
      ) : (
        <div className="mt-2.5 flex flex-col gap-1">
          <div className="px-1 font-mono text-[12.5px] text-ink">{targetOf(step)}</div>
          {diff && <DiffWell lines={diff.lines} start={diff.start} />}
        </div>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button type="button" className={main} disabled={off} onClick={() => void answer("allow_once")}>
          Allow once
        </button>
        {port?.always != null && (
          <button type="button" className={button} disabled={off} onClick={() => void answer("allow_always")}>
            Always allow{port.always && <span className="font-mono text-[12px] font-normal">{port.always}</span>}
          </button>
        )}
        <button type="button" className={quiet} disabled={off} onClick={() => void answer("deny")}>
          Deny
        </button>
        <span className="flex-1" />
        <span className="pr-1 text-[12px] text-ink-2">
          <Key>enter</Key> allow <span className="mx-1 text-ink-3">·</span> <Key>esc</Key> deny
        </span>
      </div>
      {!port && <p className="mt-2 px-1 text-[12px] text-ink-2" data-testid="permission-elsewhere">Answer it from its card in the Inbox.</p>}
      {error && <p className="mt-2 px-1 text-[12px] text-fail" role="alert">{error}</p>}
    </div>
  );
}

/* The same request as a teammate reads it in the session's log (UC-25): what is asked and that it waits on
   the session's owner, with no buttons and no keys. The hold on the owner's machine is the only authority. */
function ReadOnlyPermission({ step, agent, where }: { step: Step; agent: string; where?: string }) {
  return (
    <div className="rounded-card bg-sap-soft p-3" data-testid="permission" data-state="waiting-owner">
      <div className="flex items-center gap-2 px-1 text-[13px]">
        <span className="size-1.5 shrink-0 rounded-full bg-sap" />
        <span className="font-medium text-ink">{asking(step, agent)}</span>
        <span className="flex-1" />
        {where && <span className="truncate text-[12px] text-ink-2">in {where}</span>}
      </div>
      <div className={`mt-2.5 ${well} overflow-x-auto px-3 py-2 font-mono text-[12.5px] leading-[20px] text-ink`}>
        {step.name === "Bash" && <span className="select-none text-ink-3">$ </span>}
        {targetOf(step)}
      </div>
      <p className="mt-2 px-1 text-[12px] text-ink-2">Waiting on the session's owner to answer.</p>
    </div>
  );
}

function Key({ children }: { children: ReactNode }) {
  return <span className="rounded-[4px] bg-field px-1.5 py-px font-mono text-[11px] text-ink-2">{children}</span>;
}

/* ---------- the endpoint ---------- */

/* brindle is sending it again: nothing for the person to do yet, so no tint, one line, and the way to hurry it. */
function Retrying({ resending, onResendNow }: { resending: Resending; onResendNow?: () => void }) {
  const limited = String(resending.status ?? "") === "429";
  const release = resending.release ?? null;
  const attempt = `attempt ${resending.attempt} of ${resending.of}.`;
  const when =
    release === "sent" ? `Resending now, ${attempt}`
    : resending.inSeconds != null ? `Resending in ${Math.ceil(resending.inSeconds)}s, ${attempt}`
    : `Resending, ${attempt}`;
  return (
    <div className={`flex items-center gap-2.5 rounded-card ${soft} py-1.5 pl-3.5 pr-1.5 text-[13px]`} data-testid="resending" data-state={release ?? "resending"}>
      <span className="size-1.5 shrink-0 rounded-full bg-sap" />
      <span className="min-w-0 flex-1 truncate">
        <span className="text-ink">{resending.route} {limited ? "is rate limiting requests" : "answered with an error"}</span>
        {resending.status != null && <span className="ml-2 font-mono text-[12px] text-ink-3">{resending.status}</span>}
        <span className="ml-2 text-ink-2">{when}</span>
        {release === "failed" && <span className="ml-2 text-fail" role="alert">Retry now didn't reach brindle.</span>}
        {release === "unconfirmed" && <span className="ml-2 text-ink-3" role="status">Couldn't cut the wait short; it resends when the wait ends.</span>}
      </span>
      {onResendNow && resending.id !== null && release !== "sent" && release !== "unconfirmed" && (
        <button type="button" className={button} onClick={onResendNow} disabled={release === "sending"}>
          Retry now
        </button>
      )}
    </div>
  );
}

const ENDPOINT = /ClientError|LocalMemoryError|HTTPError|URLError|Timeout|Connection/;

/* The retries ran out: now it needs the person, so the fail tint, what happened, what came back, and one action. */
function Stopped({ failure, onContinue, continuing }: { failure: Failure; onContinue?: () => void; continuing?: boolean }) {
  const credentials = failure.error === "CredentialError";
  const signIn = failure.credential === "aws" ? "AWS" : failure.credential === "google" ? "Google" : null;
  const endpoint = ENDPOINT.test(failure.error);
  const title = credentials ? (signIn ? `Sign in to ${signIn}` : "Check your API key")
    : endpoint ? "The endpoint stopped answering" : "The turn stopped";
  return (
    <div className="rounded-card bg-fail-soft p-3" data-testid="stopped" data-state={credentials ? "credentials" : "stopped"}>
      <div className="flex items-center gap-2 px-1 text-[13px]">
        <CloseIcon size={12} className="text-fail" />
        <span className="font-medium text-ink">{title}</span>
      </div>
      {credentials ? (
        <p className="mt-1.5 px-1 text-[13px] leading-[20px] text-ink-2">
          {signIn ? <>Run <code>brindle login</code>, then continue the session.</>
            : failure.keyEnv ? <>Set <code>{failure.keyEnv}</code>, then continue the session.</>
            : "Check the provider’s API key, then continue the session."}
        </p>
      ) : (
        <>
          <p className="mt-1.5 px-1 text-[13px] leading-[20px] text-ink-2">The turn is paused where it stopped, and nothing done so far is lost.</p>
          <div className={`mt-2.5 ${well} overflow-x-auto px-3 py-2 font-mono text-[12px] leading-[19px] text-ink-2`}>
            <div>{failure.error}</div>
            <div className="whitespace-pre-wrap text-fail">{failure.message}</div>
          </div>
        </>
      )}
      {onContinue && (
        <div className="mt-3 flex items-center gap-2">
          <button type="button" className={main} onClick={onContinue} disabled={continuing}>
            Continue
          </button>
        </div>
      )}
    </div>
  );
}
