import { dateTimeTitle, useTimeFormat } from "../../lib/timeFormat";
import { useContext, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AnalysisDoc, DaemonClient, Plan } from "../../api/client";
import { openExternal } from "../../api/open";
import type { InboxItemDTO, PlanBuildDTO, PlanWorkerDTO } from "../../api/schema";
import { CloseIcon } from "../../components/icons";
import { PersonAvatar } from "../../components/PersonAvatar";
import { StateMark, stateAppearance } from "../../components/StateMark";
import { button, main } from "../../components/ui";
import { useLibraryDocChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { planTitle, waitingReason } from "../Chat/channelPlans";
import { itemDecision, itemKey } from "../Inbox/items";
import { QuestionMenu } from "../Inbox/QuestionMenu";
import { useInboxActions } from "../Inbox/useInboxActions";
import { planAfterWrite, sharedSource, planSource, type DocSource } from "../Session/Visuals/docSource";
import { DeliveryStatus } from "../Session/Visuals/PlanDelivery";
import { useDoc } from "../Session/Visuals/PlanReader";
import type { SharedDesignClient } from "../Session/Visuals/client";
import type { PlanReaderClient } from "../Session/Visuals/readerClient";
import { BOARD_STAGES, changedAgo, signOffs, stageOf, taskProgress, type DesignRecord, type Queue } from "./libraryStages";
import { givenName, useWho } from "./people";
import type { AskTeammateProps } from "./AskTeammate";
import { buildRevOf, nameOf, partsOf, refusalText, type Ownership } from "./PlanOwnership";
import { PlanParts } from "./PlanParts";
import { TaskAttachments, type TaskAttachmentClient } from "./TaskAttachments";

export type TaskClient = TaskAttachmentClient & Partial<Pick<DaemonClient,
  "sharedDesign" | "plan" | "commentPlan" | "takePlan" | "inboxAction">>;

export type TaskDraft = { text: string; pending?: string; submission?: string; failed?: boolean; delivered?: string };
const emptyDraft: TaskDraft = { text: "" };
const noRefresh = async () => {};

function TaskQuestion({ client, question, refresh, children }: {
  client: DaemonClient; question: InboxItemDTO; refresh?: () => Promise<void>;
  children(answer: Answer | null): ReactNode;
}) {
  const actions = useInboxActions(client, refresh ?? noRefresh);
  const key = itemKey(question);
  const [open, setOpen] = useState(false);
  const note = actions.notes[key];
  if (actions.hidden.has(key)) return children(null);
  return children({
    button: <button type="button" className={main} aria-expanded={open} onClick={() => setOpen(!open)}>Answer</button>,
    prompt: open && <div className="mt-3 rounded bg-here-block p-3">
      <p className="mb-2">{question.detail || question.reason}</p>
      <QuestionMenu item={question} actions={actions} placeholder="Your answer…" inline />
      {note && <p role={note.failed ? "alert" : "status"} className="mt-2 text-xs text-ink-2">{note.text}</p>}
    </div>,
  });
}

type Answer = { button: ReactNode; prompt: ReactNode };

export function BoardTaskWindow({ client, doc, repo, record, queue, folder, means, me, ask, part, question, refresh,
  restoreFocus, draft = emptyDraft, updateDraft, onClose, onOpen, onOpenLink }: {
  client: TaskClient; doc: AnalysisDoc; repo?: string; record?: DesignRecord; queue: Queue; folder?: string;
  means?: Ownership | null; me?: string; ask?: Omit<AskTeammateProps, "docId" | "title"> | null;
  /* The part a notice opened the window for. */
  part?: string;
  question?: InboxItemDTO; refresh?: () => Promise<void>;
  restoreFocus(): void; draft?: TaskDraft;
  updateDraft(update: (draft: TaskDraft) => TaskDraft): void;
  onClose(): void; onOpen(): void; onOpenLink?(url: string): void;
}) {
  useTimeFormat();
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  const who = useWho();
  const hasStore = !!useContext(StoreContext);
  const local = doc.draft ? doc.id : doc.local_plan_id ?? (doc.local_only ? doc.kept_plan_id : undefined);
  const source = useMemo<DocSource>(() => {
    if (local && client.plan) return planSource(client as PlanReaderClient, local);
    if (client.sharedDesign) return sharedSource(client as SharedDesignClient, doc.id, repo);
    // Older clients can still open the Library reader with the card's details.
    return {
      id: doc.id, read: async () => { throw new Error("Plan details are unavailable."); },
      comment: unavailable, reply: unavailable, resolve: unavailable, suggest: unavailable, vote: unavailable,
    };
  }, [client, doc.id, local, repo]);
  const changes = useLibraryDocChanges(doc.id);
  const { doc: plan, error, writes } = useDoc(source, `${changes}:${draft.delivered ?? ""}`);
  useLayoutEffect(() => {
    const node = dialog.current!;
    if (node.showModal) node.showModal();
    else node.setAttribute("open", "");
    node.querySelector("button")?.focus();
    return () => {
      node.close?.();
      restoreFocus();
    };
  }, [restoreFocus]);

  const localRead = !!local && !!client.plan;
  const canComment = !!plan && (localRead ? !!client.commentPlan : !!client.writeSharedDesign && "can_comment" in plan && plan.can_comment === true);
  const submit = async () => {
    const text = draft.text.trim();
    if (!plan || !canComment || !text || draft.pending || !writes.begin()) return;
    const submission = draft.submission ?? crypto.randomUUID();
    updateDraft((now) => ({ ...now, pending: submission, submission, failed: false }));
    let saved: Plan | null = null;
    try {
      const result = await source.comment(plan.rev, { kind: "section", section: "lede" }, text, false, submission);
      const accepted = planAfterWrite(plan, result, "me" in plan && typeof plan.me === "string" ? plan.me : undefined);
      const receipt = accepted?.outbox?.find((item) => item.client_id === submission);
      if (receipt?.state !== "refused" && (result.rev !== undefined || receipt)) saved = accepted;
    } catch {
      // Keep both the text and its submission ID if the result was lost or refused.
    } finally {
      writes.end(saved);
      updateDraft((now) => now.pending !== submission ? now : saved
        ? { text: "", delivered: submission }
        : { ...now, pending: undefined, failed: true });
    }
  };

  const stage = stageOf(doc.id, queue, record);
  const ownership = record?.design?.ownership;
  const holder = ownership?.build?.by ?? ownership?.owner;
  const since = ownership?.build?.at ?? ownership?.owner?.since;
  const progress = taskProgress(record);
  const approval = signOffs(record?.design);
  const count = stage === "building" || stage === "shipped"
    ? progress && `${progress.merged} of ${progress.total}`
    : (stage === "in-review" || stage === "approved") && approval?.required
      ? `${approval.signed} of ${approval.required} approvals` : null;
  const mark = stateAppearance(stage, progress ? progress.merged / progress.total : undefined);
  const parts = partsOf(record?.design);
  const steps = plan?.split ?? [];
  // The wire field is optional until all servers include it.
  const build: (PlanBuildDTO & { step_status?: Pick<PlanWorkerDTO, "id" | "state">[] }) | null | undefined = ownership?.build;
  const reported = new Map(build?.step_status?.map((step) => [step.id, step.state]));
  const ownBuild = localRead && (!build || build.by.id === me);
  const comments = (plan?.threads ?? []).flatMap((thread) => [
    ...(thread.kind === "comment" ? [{ ...thread, key: String(thread.id) }] : []),
    ...(thread.replies ?? []).map((reply) => ({ ...reply, key: `${thread.id}:${reply.id}` })),
  ]).sort((a, b) => a.at - b.at);
  const queuedComments = plan?.outbox?.filter((item) => item.tail === "/comments" && item.body.parent === undefined
    && item.state !== "sent" && !(item.state === "refused" && item.client_id === draft.submission)) ?? [];
  const names = plan && "teammate_names" in plan ? plan.teammate_names as Record<string, string> | undefined : undefined;
  const review = waitingReason(doc, queue, record, me ?? "") === "review";
  const request = means?.request(doc.id);
  const actions = (answer: Answer | null) => {
    const take = client.takePlan;
    const primary = answer?.button ?? (review
      ? <button type="button" className={main} onClick={onOpen}>Review</button>
      : ownership?.can.take && means && take
        ? <button type="button" data-action="take" className={`${button} text-ink underline underline-offset-2`} disabled={!!request?.busy}
          onClick={() => void means.run(doc.id, "take", () => take.call(client, doc.id))}>Take it</button>
        : null);
    return <>
      <div className="mt-4 flex flex-wrap items-center gap-2">
        {primary}
        <button type="button" className={primary ? button : main} onClick={onOpen}>Open the plan</button>
      </div>
      {answer?.prompt}
      {request?.refused?.action === "take" && <p role="alert" className="mt-2 text-xs text-ink-2">{refusalText(request.refused)}</p>}
    </>;
  };
  const openLink = onOpenLink ?? ((url: string) => { void openExternal(url); });
  // A click reaches the dialog too when a selection is dragged out of a field: only a press there dismisses.
  const pressedBackdrop = useRef(false);
  return <dialog ref={dialog} aria-modal="true" aria-labelledby={heading} data-testid="board-task-window"
    onMouseDown={(event) => { pressedBackdrop.current = event.target === event.currentTarget; }}
    onClick={(event) => { if (pressedBackdrop.current && event.target === event.currentTarget) onClose(); }}
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onKeyDown={(event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      // Typed text stays: Escape leaves the window open while the field it comes from has some.
      const field = event.target as HTMLElement;
      if (!((field instanceof HTMLTextAreaElement || field instanceof HTMLInputElement) && field.value)) onClose();
    }}
    className="fixed inset-0 m-auto h-[min(694px,calc(100dvh_-_2rem))] w-[942px] max-w-[calc(100%_-_2rem)] overflow-hidden rounded-xl border border-line-strong bg-canvas-2 p-0 text-ink shadow-2xl backdrop:bg-(--task-backdrop)">
    <div className="relative grid h-full grid-rows-[minmax(0,1fr)_auto] px-5 py-6 sm:px-8 sm:py-7 md:grid-cols-[minmax(0,564fr)_minmax(0,264fr)] md:gap-x-12">
      <button type="button" aria-label="Close task window" className="absolute right-5 top-5 z-10 rounded p-1 text-ink-3 hover:bg-surface-2 hover:text-ink sm:right-6 sm:top-6" onClick={onClose}>
        <CloseIcon size={16} />
      </button>
      <div className="grid min-h-0 content-start gap-y-8 overflow-auto pr-3 text-sm md:col-span-2 md:grid-cols-subgrid md:pr-0">
        <div className="min-w-0">
          {folder && <p className="mb-3 text-xs text-ink-3">{folder}</p>}
          <h2 id={heading} className="pr-7 text-xl font-semibold tracking-tight">{planTitle(doc)}</h2>
          {(doc.summary || plan?.lede) && <p className="mt-2 whitespace-pre-wrap text-ink-2">{doc.summary || plan?.lede}</p>}
          {hasStore && question && client.inboxAction
            ? <TaskQuestion key={`${itemKey(question)}:${itemDecision(question)}`} client={client as DaemonClient} question={question} refresh={refresh}>{actions}</TaskQuestion>
            : actions(null)}
          {error && <p role="status" className="mt-4 text-xs text-ink-3">Couldn’t read the full plan.</p>}
          {(comments.length > 0 || queuedComments.length > 0) && <ol aria-label="Plan comments" className="mt-7 space-y-4">
            {comments.map(({ key, author, author_name, at, text }) => {
              const name = givenName(author, author_name, names?.[author]) ?? who(author);
              const when = new Date(at * 1000);
              return <li key={key} className="flex items-start gap-3">
                <PersonAvatar name={name} sub={author} size="sm" quiet />
                <div className="min-w-0">
                  <div className="flex flex-wrap items-baseline gap-x-2"><span className="font-semibold">{name}</span>
                    {at > 0 && Number.isFinite(when.getTime()) && <time dateTime={when.toISOString()} title={dateTimeTitle(when)}
                      className="text-xs text-ink-3">{changedAgo(at)}</time>}</div>
                  <p className="whitespace-pre-wrap break-words">{text}</p>
                </div>
              </li>;
            })}
            {queuedComments.map((item) => <li key={item.client_id} className="whitespace-pre-wrap break-words">
              {item.body.text}
              <div role="status">{item.state === "refused"
                ? <span data-state="refused" className="text-xs text-ink-2">Couldn’t send the comment.</span>
                : <DeliveryStatus item={item} />}</div>
            </li>)}
          </ol>}
        </div>
        <aside className="space-y-7 pr-1 md:pt-8">
          <div className="grid gap-4">
            <div className={`flex items-center gap-2 ${mark.wordClass}`}>
              {mark.mark !== "none" && <StateMark mark={mark.mark} fraction={mark.fraction} className="size-3!" />}
              <span>{BOARD_STAGES.find((column) => column.id === stage)?.label}{count && `, ${count}`}</span>
            </div>
            {holder && <div className="flex items-center gap-2.5">
              <PersonAvatar name={nameOf(holder, means?.viewer, who)} sub={holder.id} size="sm" quiet />
              <div>{nameOf(holder, means?.viewer, who)}
                {since != null && <p className="text-xs text-ink-3">Has it since {new Date(since * 1000).toLocaleDateString()}</p>}
              </div>
            </div>}
          </div>
          {parts ? <PlanParts docId={doc.id} title={planTitle(doc)} parts={parts} means={means} ask={ask} focus={part} build buildRev={ownership && buildRevOf(ownership, record?.design?.rev)} onOpen={onOpen} />
            : steps.length > 0 && <section aria-label="Steps">
            <h3 className="mb-2 flex justify-between gap-2 text-xs font-medium text-ink-3">Steps <span>{steps.length}</span></h3>
            <ul className="space-y-2">
              {steps.map((step) => {
                const state = reported.get(step.id) ?? (ownBuild ? record?.tasks?.find((task) => task.id === (step.task_id ?? step.id))?.state ?? step.state : undefined);
                const appearance = stateAppearance(state === "in review" ? "review" : state ?? "");
                return <li key={step.id} className="grid grid-cols-[12px_minmax(0,1fr)_auto] items-baseline gap-2">
                  <StateMark mark={appearance.mark} fraction={appearance.fraction} className="self-center" />
                  <span>{step.title}</span>
                  {state && <span className={`text-xs capitalize ${appearance.wordClass}`}>{state}</span>}
                </li>;
              })}
            </ul>
          </section>}
          <TaskAttachments client={client} doc={doc.id} repo={repo} item={record?.work_item ?? doc.work_item}
            texts={comments.map((comment) => comment.text)} localOnly={!!doc.draft || !!doc.local_only}
            canLink={canComment} onOpen={openLink} />
        </aside>
      </div>
      {canComment && <form className="mt-3 grid gap-1.5 md:col-start-1"
        onSubmit={(event) => { event.preventDefault(); void submit(); }}>
        {draft.failed && <p role="alert" className="text-xs text-ink-2">Couldn’t send the comment.</p>}
        <div className="flex items-end gap-1 rounded-md border border-line-strong bg-field p-1">
          <textarea aria-label="Plan comment" rows={1} placeholder="Comment, or paste a link to attach it" value={draft.text}
            disabled={!!draft.pending} className="min-w-0 flex-1 resize-y bg-transparent px-2 py-1 text-sm outline-none placeholder:text-ink-3"
            onChange={(event) => {
              const text = event.target.value;
              updateDraft((now) => ({ text, delivered: now.delivered }));
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); void submit(); }
            }} />
          <button type="submit" disabled={!!draft.pending || !draft.text.trim()} className={button}>Send</button>
        </div>
      </form>}
    </div>
  </dialog>;
}

const unavailable = async (): Promise<never> => { throw new Error("Plan details are unavailable."); };
