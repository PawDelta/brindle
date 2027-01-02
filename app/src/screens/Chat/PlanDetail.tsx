import { dateTimeTitle, useTimeFormat } from "../../lib/timeFormat";
import { useContext, useEffect, useMemo, useState } from "react";
import type { AnalysisDoc, AnalysisDocDetail, DaemonClient, DocHistoryEntry, SharedDesign } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { ArrowLeftIcon, CloseIcon } from "../../components/icons";
import { PersonAvatar } from "../../components/PersonAvatar";
import { StateMark, stateAppearance } from "../../components/StateMark";
import { SessionsContext } from "../../store/sessions";
import { useLibraryChanges, useLibraryPlanChanges, useLibrarySignIn } from "../../store/libraryReader";
import { itemDecision, itemKey } from "../Inbox/items";
import { QuestionMenu } from "../Inbox/QuestionMenu";
import type { InboxActions } from "../Inbox/useInboxActions";
import { asksTeammate, changedAgo, isAsBuilt, signOffRows, signOffs, stageOf, taskProgress, temporaryPlanReadFailure, versionLine, type DesignRecord } from "../Library/libraryStages";
import { AskTeammate, useAskTeammate } from "../Library/AskTeammate";
import { buildRevOf, OwnershipActions, partsOf, type Ownership } from "../Library/PlanOwnership";
import { PlanParts } from "../Library/PlanParts";
import { RailShell, railIconButton } from "../Session/Visuals/ReviewRail";
import { useAppState } from "../../store/useStore";
import { planTitle, type StuckPlan } from "./channelPlans";
import { datedTime } from "./messageTime";
import { MessagePerson } from "./PersonCard";

export const planTint = "bg-[color-mix(in_srgb,var(--here)_50%,var(--canvas-2))]";
const heading = "mb-2 text-xs font-semibold text-ink-3";

interface PlanDetailProps {
  client: DaemonClient;
  plan: AnalysisDoc;
  record: DesignRecord;
  source: DesignRecord;
  history?: readonly DocHistoryEntry[];
  mine: boolean;
  me: string;
  question?: InboxItemDTO;
  wait?: "review" | "changes" | null;
  actions: InboxActions;
  held?: StuckPlan;
  means: Ownership | null;
  nameOf(id?: string, known?: string | null): string;
  related: AnalysisDoc[];
  building: boolean;
  approved?: boolean;
  conversation?: string;
  onBack(): void;
  onClose(): void;
  onSelect(doc: AnalysisDoc): void;
  onOpen(): void;
  onMessage(conv: string): void;
}

export function PlanDetail({ client, plan, record, source, mine, me, question, wait, actions, held, history, means, nameOf, related,
  building, approved, conversation, onBack, onClose, onOpen, onSelect, onMessage }: PlanDetailProps) {
  useTimeFormat();
  const id = plan.id;
  const repo = plan.plan_repo;
  const scope = useMemo(() => ({ client, id, repo }), [client, id, repo]);
  const [read, setRead] = useState<{ scope: typeof scope; design: SharedDesign | null }>();
  const design = read?.scope === scope ? read.design : undefined;
  const peerIds = JSON.stringify(related.filter((doc) => doc.id !== plan.id && (!repo || !doc.plan_repo || doc.plan_repo === repo)).map((doc) => doc.id).sort());
  const [matches, setMatches] = useState<{ design: SharedDesign; ids: string; files: ReadonlyMap<string, readonly string[]> }>();
  useEffect(() => {
    let live = true;
    void client.sharedDesign(id, repo).then((design) => {
      if (live) setRead({ scope, design });
    }, (error) => {
      if (live) setRead((prior) => temporaryPlanReadFailure(error) && prior?.scope === scope ? prior : { scope, design: null });
    });
    return () => { live = false; };
  }, [client, id, repo, scope, source]);
  useEffect(() => {
    if (!design) return;
    const files = new Set(design.split.flatMap((step) => step.files ?? []));
    const ids: string[] = JSON.parse(peerIds);
    if (!ids.length || !files.size) return;
    let live = true;
    void Promise.all(ids.map(async (other) => {
      const plan = await client.sharedDesign(other).catch(() => null);
      const common = new Set(plan?.split.flatMap((step) => (step.files ?? []).filter((file) => files.has(file))));
      return [other, [...common]] as const;
    })).then((got) => {
      if (live) setMatches({ design, ids: peerIds, files: new Map(got.filter(([, common]) => common.length > 0)) });
    });
    return () => { live = false; };
  }, [client, design, peerIds]);

  const ownership = record.design?.ownership;
  const parts = partsOf(record.design);
  const ask = useAskTeammate(client);
  const owner = ownership?.owner;
  const canOffer = ask && approved && !building && (!owner || owner.id === ask.account.sub)
    && (!conversation || ask.convs.some((conv) => conv.conv === conversation))
    && asksTeammate(plan, "approved", record);
  const askAction = canOffer ? <AskTeammate {...ask} docId={id} title={planTitle(plan)} conversation={conversation} panel onShare={onOpen} /> : null;
  const sessions = useContext(SessionsContext);
  const buildSession = ownership?.build?.session ?? plan.source?.session ?? design?.session;
  const session = mine && building && buildSession
    ? Object.values(sessions?.sessions ?? {}).flat().find(({ id }) => id === buildSession) : undefined;
  const sessionName = session?.name || session?.goal;
  const version = versionLine(plan, record).latest;
  const statusLine = sessionName ? `Yours, building in ${sessionName}`
    : approved ? ["Approved", version !== null ? `version ${version}` : null,
      ownership ? owner ? owner.id === me ? "yours" : `with ${nameOf(owner.id, owner.name)}` : "nobody has it" : null].filter(Boolean).join(", ")
      : [building ? "Building" : null, version !== null ? `Version ${version}` : null].filter(Boolean).join(" · ");
  const progress = taskProgress(record);
  const threads = (design?.threads ?? []).filter((thread) => thread.status === "open");
  const approvers = [...new Set(signOffRows(record.design).filter((person) => person.signed).map((person) => person.sub))];
  const named = (who: string, known?: string | null) => nameOf(who, known || design?.teammate_names?.[who]);
  const steps = design?.split.length ? design.split : mine ? record.tasks ?? [] : [];
  const clashes = design && matches?.design === design && matches.ids === peerIds
    ? related.flatMap((doc) => {
      const files = matches.files.get(doc.id);
      return files ? [{ doc, files }] : [];
    }) : [];
  const changeActor = history?.find((event) => event.kind === "changes" && event.at === held?.at)?.actor;
  const changeComment = changeActor && threads.find((thread) => thread.author === changeActor && thread.sent);
  const otherComments = changeComment && held && !question ? threads.filter((thread) => thread.id !== changeComment.id) : threads;
  const sentBack = new Set(history?.filter((event) => event.kind === "changes"
    && (event.rev == null || record.design?.rev == null || event.rev === record.design.rev)).map((event) => event.actor));
  const gateReviewers = design?.gate?.reviewers;
  const waiting = gateReviewers?.length
    ? gateReviewers.filter((person) => person.required && person.status === "waiting")
    : (signOffs(record.design)?.people ?? []).filter((person) => person.required && !person.signed);
  const waitingReviewers = waiting.flatMap((person) => {
    if (!person.sub || sentBack.has(person.sub)) return [];
    const name = named(person.sub, "name" in person ? person.name : null);
    return name === "Someone" ? [] : [name];
  });
  const note = question && actions.notes[itemKey(question)];
  const prompt = question && <div className={`space-y-2 rounded-md p-2 ${planTint}`}>
    <p className="whitespace-pre-wrap text-ink">{question.detail || question.reason}</p>
    <QuestionMenu key={`${itemKey(question)}:${itemDecision(question)}`} item={question} actions={actions} placeholder="Your answer…" inline />
    {note && <p role="alert" className="text-xs">{note.text}</p>}
  </div>;
  return <>
    <header className="flex min-h-[52px] shrink-0 items-center gap-2 pl-4 pr-2">
      <button type="button" className="mr-auto inline-flex items-center gap-2 text-sm text-ink-2 hover:underline" onClick={onBack}>
        <ArrowLeftIcon size={14} /> Plans
      </button>
      <button type="button" className="text-xs text-ink-3 hover:text-ink hover:underline" onClick={onOpen}>Open the plan</button>
      <button type="button" className={railIconButton} aria-label="Hide plans" onClick={onClose}><CloseIcon size={13} /></button>
    </header>
    <article className="min-h-0 flex-1 overflow-y-auto break-words px-4 pb-6 pt-2 text-sm text-ink-2">
      <h2 className="text-base font-semibold text-ink">{planTitle(plan)}</h2>
      {statusLine && <p className="text-xs text-ink-3">{statusLine}</p>}
      {approved && !held && (canOffer || (means && ownership)) && <div className="mt-3 flex flex-wrap items-start gap-1.5">
        {means && ownership ? <OwnershipActions docId={id} ownership={ownership} parts={parts} means={means}
          rev={record.design?.rev} asBuilt={isAsBuilt(record)} tasks={mine ? record.tasks : undefined} approved panelAsk={askAction} stale={record.stale} /> : askAction}
      </div>}
      {held && !question && <div className={`-mx-2 mt-4 space-y-2 rounded-md p-2 ${planTint}`}>
        <div className="flex items-center gap-2">
          {held.who && <PersonAvatar size="sm" quiet sub={held.who} name={named(held.who, held.name)} />}
          <HeldLine held={held} name={nameOf(held.who, held.name || (held.who && design?.teammate_names?.[held.who]))} me={me} />
        </div>
        {changeComment && <p className="text-xs">{named(changeComment.author, changeComment.author_name)}: “{changeComment.text}”</p>}
        <div className="flex flex-wrap items-start gap-1.5 [&_.text-sap]:text-ink-2">
          {held.who && held.who !== me && <MessagePerson key={held.who} client={client} sub={held.who}
            label={`Message ${named(held.who, held.name).split(/\s+/)[0]}`} onOpen={onMessage} />}
          {means && ownership && <OwnershipActions docId={id} ownership={ownership} parts={parts} means={means}
            rev={record.design?.rev} asBuilt={isAsBuilt(record)} tasks={mine ? record.tasks : undefined} approved={false} stale={record.stale} />}
        </div>
      </div>}
      {prompt && <div className="-mx-2 mt-4">{prompt}</div>}
      {wait && !question && !held && <div className={`-mx-2 mt-4 flex items-center justify-between gap-2 rounded-md p-2 ${planTint}`}>
        <p className="text-ink">{wait === "review" ? "Your approval is needed" : "Sent back for changes"}</p>
        <button type="button" className="btn btn-secondary text-xs" onClick={onOpen}>{wait === "review" ? "Review" : "Open"}</button>
      </div>}
      {(design?.lede || plan.summary) && <p className="mt-4 whitespace-pre-wrap">{design?.lede || plan.summary}</p>}
      {design === null && <p role="status" className="mt-4 text-xs text-ink-3">Couldn't read the full plan.</p>}
      {parts ? <PlanParts className="mt-6" docId={id} title={planTitle(plan)} parts={parts} means={means} ask={ask} conversation={conversation}
        asking={question?.agent_id ? design?.split.find((step) => step.agent_id === question.agent_id)?.id : undefined}
        build={!approved && !held} buildRev={ownership && buildRevOf(ownership, record.design?.rev)} onOpen={onOpen} />
        : (steps.length > 0 || progress) && <section className="mt-6" aria-label="Steps">
        <h3 className={`flex items-center justify-between gap-2 ${heading}`}>
          <span className="flex items-center gap-2">{!mine && building && <PlanMark record={record} building />}Steps</span>
          {progress && <span className="font-normal">{progress.merged} of {progress.total} merged</span>}
        </h3>
        <ul className={mine ? "space-y-2" : "space-y-1.5"}>
          {steps.map((step) => {
            const taskId = "task_id" in step ? step.task_id : step.id;
            const state = mine ? record.tasks?.find((task) => task.id === taskId)?.state ?? step.state : undefined;
            const waits = state === "working" && question?.agent_id && "agent_id" in step && step.agent_id === question.agent_id;
            const mark = stateAppearance(waits ? "waiting" : state === "in review" ? "review" : state ?? "");
            return <li key={step.id} className={mine ? "grid grid-cols-[16px_minmax(0,1fr)_auto] items-baseline gap-2.5" : undefined}>
              {mine && <StateMark mark={mark.mark} fraction={mark.fraction} className="self-center" />}
              <span>{step.title}</span>
              {state && <span className={`text-xs ${waits ? "" : "capitalize"} ${mark.wordClass}`}>{waits ? "Needs you" : state}</span>}
            </li>;
          })}
        </ul>
      </section>}
      {otherComments.length > 0 && <section className="mt-6" aria-label="Open comments">
        <h3 className={heading}>Open comments</h3>
        <ul className="space-y-3">
          {otherComments.map((thread) => {
            const at = new Date(thread.at * 1000);
            return <li key={thread.id}>
              <div className="flex items-baseline justify-between gap-2">
                <span className="text-ink">{named(thread.author, thread.author_name)}</span>
                {thread.at > 0 && Number.isFinite(at.getTime()) && <time className="shrink-0 font-mono text-[11px] text-ink-3"
                  dateTime={at.toISOString()} title={dateTimeTitle(at)}>{datedTime(at)}</time>}
              </div>
              <p className="whitespace-pre-wrap">{thread.text}</p>
              {!!thread.attachments?.length && <ul aria-label="Attached files" className="mt-1 flex flex-wrap gap-x-2 gap-y-1 text-xs text-ink-3">
                {[...new Set(thread.attachments)].map((file) => <li key={file}><code>{file}</code></li>)}
              </ul>}
            </li>;
          })}
        </ul>
      </section>}
      {clashes.length > 0 && <section className="mt-6" aria-label="Could clash with">
        <h3 className={heading}>Could clash with</h3>
        <ul className="space-y-1">
          {clashes.map(({ doc, files }) => <li key={doc.id}>
            <button type="button" className="text-left underline underline-offset-2" onClick={() => onSelect(doc)}>{planTitle(doc)}</button>
            <p className="text-xs text-ink-3">Both change <code>{files.join(", ")}</code></p>
          </li>)}
        </ul>
      </section>}
      {(approvers.length > 0 || (held && waitingReviewers.length > 0)) && <div className="mt-6 space-y-2 text-xs text-ink-3">
        {approvers.length > 0 && <p>Approved by {approvers.map((person) => named(person)).join(", ")}.</p>}
        {held && waitingReviewers.length > 0 && <p>
          {new Intl.ListFormat().format(waitingReviewers)} {waitingReviewers.length === 1 ? "hasn't" : "haven't"} approved it yet.
        </p>}
      </div>}
    </article>
  </>;
}

/* A request can link to a plan outside the channel's board. Read it with the same
   Library access as the full plan and keep the request in view alongside it. */
export function RequestPlanPanel({ client, doc, folded = false, backLabel, onClose, onOpen }: {
  client: DaemonClient; doc: string; folded?: boolean; backLabel?: string; onClose(): void; onOpen(): void;
}) {
  const signIn = useLibrarySignIn();
  const changes = useLibraryChanges();
  const planChanges = useLibraryPlanChanges(true);
  const [attempt, setAttempt] = useState(0);      // "Try again" reads afresh
  const scope = useMemo(() => ({ client, doc, signIn, attempt }), [client, doc, signIn, attempt]);
  const [result, setResult] = useState<{ scope: typeof scope; data: { plan: SharedDesign; detail?: AnalysisDocDetail } | null }>();
  const read = result?.scope === scope ? result.data : undefined;
  const plan = read?.plan;
  const account = useAppState((s) => s.chat.me?.sub);
  useEffect(() => {
    let live = true;
    const current = () => live && signIn.current();
    const planRead = client.sharedDesign(doc);
    const detailRead = client.doc(doc).then(
      (detail) => ({ detail, keepPrevious: false }),
      (error: unknown) => ({ detail: undefined, keepPrevious: temporaryPlanReadFailure(error) }),
    );
    void Promise.all([planRead, detailRead]).then(
      ([plan, { detail, keepPrevious }]) => {
        if (!current()) return;
        setResult((prior) => ({
          scope,
          data: { plan, detail: keepPrevious && prior?.scope === scope ? prior.data?.detail : detail },
        }));
      },
      (error: unknown) => {
        if (!current()) return;
        setResult((prior) => temporaryPlanReadFailure(error) && prior?.scope === scope ? prior : { scope, data: null });
      },
    );
    return () => { live = false; };
  }, [client, doc, signIn, scope, changes, planChanges]);
  const version = (read?.detail && versionLine(read.detail, read.detail).latest)
    ?? (plan?.version && plan.version.rev === plan.rev && !plan.version.draft ? plan.version.version : null);
  const ownership = read?.detail?.design?.ownership;
  const owner = ownership?.owner;
  const phase = plan?.phase ?? (read?.detail && stageOf(read.detail, new Map(), read.detail));
  const ownerLine = ownership ? owner ? (owner.id === account ? "yours" : `with ${owner.name || "a teammate"}`) : "nobody has it" : null;
  const approved = [...new Set(plan?.sign_offs?.filter((row) => row.rev === plan.rev).map((row) => row.sub) ?? [])];
  return <RailShell label="Plan" testId="request-plan-panel" folded={folded} replaceWhenFolded railStyle="w-[300px] bg-canvas-2">
    <header className="flex min-h-[52px] shrink-0 items-center justify-end gap-2 pl-4 pr-2">
      {folded && backLabel && <button type="button" className="btn btn-quiet mr-auto text-xs" onClick={onClose}>{backLabel}</button>}
      {plan && <button type="button" className="text-xs text-ink-3 hover:underline" onClick={onOpen}>Open the plan</button>}
      {(!folded || !backLabel) && <button type="button" className={railIconButton} aria-label="Hide plan" onClick={onClose}><CloseIcon size={13} /></button>}
    </header>
    <article className="min-h-0 flex-1 overflow-y-auto break-words px-4 pb-6 pt-2 text-sm text-ink-2">
      {!plan ? <>
        <p role="status">{read === null ? "Couldn't open the plan." : "Opening the plan…"}</p>
        {read === null && <button type="button" className="mt-2 text-xs text-ink underline underline-offset-2" onClick={() => setAttempt((now) => now + 1)}>Try again</button>}
      </> : <>
        <h2 className="text-base font-semibold text-ink">{plan.title}</h2>
        <p className="text-xs text-ink-3">{[phase === "approved" ? "Approved" : null,
          version != null ? `version ${version}` : null, ownerLine].filter(Boolean).join(", ")}</p>
        {plan.lede && <p className="mt-4 whitespace-pre-wrap">{plan.lede}</p>}
        {!!plan.split.length && <section className="mt-6" aria-label="Steps">
          <h3 className={heading}>Steps</h3>
          <ul className="space-y-1.5">{plan.split.map((step) => <li key={step.id}>{step.title}</li>)}</ul>
        </section>}
        {(plan.author || approved.length > 0) && <p className="mt-6 text-xs text-ink-3">
          {plan.author && <>Written by {plan.teammate_names?.[plan.author] || "a teammate"}. </>}
          {approved.length > 0 && <>Approved by {new Intl.ListFormat().format(approved.map((sub) => plan.teammate_names?.[sub] || "a teammate"))}.</>}
        </p>}
      </>}
    </article>
  </RailShell>;
}

export function PlanMark({ record, building, waiting, className = "" }: { record?: DesignRecord; building: boolean; waiting?: boolean; className?: string }) {
  const progress = taskProgress(record);
  const review = signOffs(record?.design);
  const fraction = building && progress ? progress.merged / progress.total : review?.required ? review.signed / review.required : 0;
  return <StateMark mark="working" fraction={fraction} className={`size-3.5! ${waiting || !building ? "!text-pass" : ""} ${className}`}
    label={progressText(record, building) || (waiting ? "Needs you" : building ? "Building" : "In review")} />;
}

export function progressText(record: DesignRecord | undefined, building: boolean) {
  const progress = taskProgress(record);
  const review = signOffs(record?.design);
  return building ? progress && `${progress.merged} of ${progress.total}` : review?.required ? `${review.signed} of ${review.required} approvals` : null;
}

export function HeldLine({ held, name, me, now = Date.now() / 1000, className = "" }: {
  held: StuckPlan; name: string; me: string; now?: number; className?: string;
}) {
  const days = Math.max(0, Math.floor((now - held.at) / 86_400));
  const age = days ? `${days} ${days === 1 ? "day" : "days"}` : changedAgo(held.at, now);
  const weekday = new Date(held.at * 1000).toLocaleDateString(undefined, { weekday: "short" });
  return <span className={`text-xs leading-[18px] text-ink-3 ${className}`}>
    <span className="text-ink">{age}</span>{held.who && ` with ${held.who === me ? "you" : name}`}, {held.reason === "no change" ? `no change since ${weekday}` : held.reason}
  </span>;
}
