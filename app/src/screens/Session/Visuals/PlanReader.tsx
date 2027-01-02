/* A design doc (brindle/plans.py, brindle/plan_docs.py), opened over the whole window like any
   visual. Unlike a visual it isn't the agent's HTML: brindle renders it itself (DocText.tsx:
   elements only, no raw HTML, no fetched images), so it needs no frame, and every control on it
   is the app's own. One reader for every doc, wherever it was opened from.

   Top to bottom: the toolbar (DocBar.tsx: Back, the title with its one number, who else is in the
   doc, the Markdown switch, the mode, Share and the doc's actions); for a shared doc, one strip
   that says whether its text is live or locked for sign-off (DocFreeze.tsx); under it, whenever
   the person can type, the formatting toolbar (DocFormat.tsx). Then the page: the title and its
   status in one line (DocStatus.tsx), the overview, each section with its number in the margin,
   then each decision as a table of its alternatives with who voted for which. Beside it, the side
   column (DocReview.tsx): Comments, Decisions (and the sign-off sheet), Tasks. Along the
   bottom, a bar that says the next step in words, with actions to send feedback or build.

   Three modes, in the toolbar. Viewing reads. Suggesting: highlighting text and Suggest edit
   writes the change on the page as a tracked change (struck, and inserted in green), sent with a
   reason from its card. Editing: a section's own Edit control opens its text where it reads: on
   a doc in team review, the live text (DocEditor.tsx), shared with everyone writing in it as they
   type; on a personal doc, its Markdown in a box saved as a new revision. The Markdown switch
   shows the doc as its source in any mode (DocMarkdown.tsx). In any mode, highlighting text
   offers Comment and Suggest edit; what the person writes lands in the Comments tab, tied to
   that text by its number. A comment that says @brindle is a question for the supervisor
   (Mentions.tsx).

   The next decision to take is led by the bottom bar and highlighted in the doc.
   Build starts the session's queued workers, and the split's task cards stay on top as a
   live board; Send back sends the person's picks and threads back to the supervisor,
   who publishes a new revision. A write names the revision on screen: a newer one is a 409. */

import { formatTime, useTimeFormat } from "../../../lib/timeFormat";
import { Suspense, lazy, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentProps, type MouseEvent, type ReactNode, type TextareaHTMLAttributes } from "react";
import { useTopEffect } from "../../../lib/inFront";
import type { AccountInfo, DocRevisionComparison, DocScope, Job, LibraryPerson, Plan, PlanAnchor, PlanChange, PlanVersion, PlanVersionAction, SharedDesign, VisualDTO } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import { openExternal } from "../../../api/open";
import { liveReviewGate } from "../../../api/liveReview";
import type { PlanDecisionDTO, PlanSectionDTO, PlanThreadDTO } from "../../../api/schema";
import { DocReference } from "../../../components/DocReference";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { LoadingButton } from "../../../components/LoadingButton";
import { ago } from "../../../components/ProviderConnect";
import { planReviewMessage } from "../../../api/wording";
import { button, danger, field, label, main, quiet } from "../../../components/ui";
import { StateMark } from "../../../components/StateMark";
import { PRICING_URL } from "../../Account/account";
import { CloudLoginStatus, useCloudLogin } from "../../Inbox/CloudSignIn";
import type { ExportClient } from "../../Knowledge/ExportMenu";
import type { PlanAsBuiltClient, PlanSharingClient } from "./client";
import { PlanAsBuilt, type AsBuiltStep } from "./PlanAsBuilt";
import { ReaderClientContext, reviewChannel, useReaderClient, type PlanReaderClient, type ReaderClient } from "./readerClient";
import { BackButton, BackOwnsEscape, KeepButton, message, useEscBack } from "./chrome";
import { CommentsButton, Popover, ReaderBar, useCommentsHidden } from "./DocBar";
import { PlanBar, PlanLeft, QueuedItems, ReviewRail, useBarHeight, useRailWidth } from "./ReviewRail";
import { PLANNING_DOC_FOLD, PlanFooterRow, PlanLoading, PlanningDocFrame, planBodyClass, planFooterClass, planFooterStatusClass, planMarginClass, planPageClass, planPageColumns, planScrollPane, planTextColumn, planTextMeasure } from "./PlanLoading";
import { Diagram, type DiagramPin } from "./DocDiagram";
import { DiagramViewer } from "./DiagramViewer";
import { FormatBar, FormatProvider, textareaTarget, useFormatTarget } from "./DocFormat";
import { DocumentHistory, DocHistoryComparison, type WorkItem } from "./DocHistory";
import { DocMarkdown } from "./DocMarkdown";
import { useDocZoom } from "./DocZoom";
import { DraftCard, Review, ReviewStrip, SignOffSheet, Thread, isSupervisorReplying, type Draft, type ReviewTab, type SignOffRow, type ThreadActions, type TodoItem } from "./DocReview";
import { SharePanel } from "./SharePanel";
import { Policies } from "./DocPolicies";
import type { LiveClient } from "./DocEditor";
import type { LiveCapability, LiveReviewState } from "./DocPresence";
import { names } from "./DocFreeze";
import { DocStatus } from "./DocStatus";
import { DocText, changeBetween, selectedRange, toPoints, toUnits, type Mark } from "./DocText";
import { ExportButton } from "./ExportButton";
import { picturePlan, type ExportFooter } from "./planPicture";
import { ShareLinkSection, planLinkTarget, useShareLink, type ShareLinkTarget } from "./ShareLink";
import { Decision, Tasks, displayName, overlaps, personName, shortName, useAccount } from "./PlanCards";
import { Annotated, DecisionCard, type MarginItem, MarginNote, MarginNotes, ResolvedMarginNotes, type OwnAnswers, Menu, ModeMenu, SectionText, ThreadHover, decisionsInOrder, docLayout, menuRow, menuTitle, onSpine, placeDecisions, spineParts } from "./PlanDesignDoc";
import type { Work } from "./WorkPanel";
import { planAfterWrite, planSource, type DocSource } from "./docSource";
import { authorChoice, hasRequestedChanges, ownRequestState, reviewRefusal as refusal, validOption } from "./planReview";
import { LibraryNetworkNote, SlowConnectionNote, libraryNetwork, useSlowPending, type LibraryNetwork } from "./LibraryNetwork";
import { EarlierRefusals, PendingNote, PlanDeliveryProvider, QueueCount, ShowPlanChanges, SignOffDelivery, usePendingNotes } from "./PlanDelivery";
import { StoreContext } from "../../../store/useStore";
import { SessionNavigation } from "../../../store/sessions";
import { libraryChanged } from "../../../store/libraryReader";
import { PlanDraftScope, clearSentReply, subscribePlanDrafts, typedReplies, usePlanDraft, usePlanDraftScope } from "./planDrafts";
import { AsBuiltRecord, DraftButton, PausedBanner, VersionPicker, currentVersion, isFrozen, latestVersionNumber, neverBuilt, stateWords, versionName, versionPlan, type DraftControl, type ShownVersion } from "./PlanVersions";
import { Mentions, mentionName, mentionsBrindle, type MentionScope, type PickedMention } from "./Mentions";

/* The author's plan, through its host's server (readerClient.ts). */
type Client = PlanReaderClient;

// Saved forms keep their identity across edits and reader remounts. A new draft
// starts with a new identity, even when the person writes the same text again.
const draftSubmissions = new WeakMap<object, Map<string, string>>();
const MAX_DRAFT_SUBMISSIONS = 20;

async function submitDraft(draft: object, payload: string, send: (id: string) => Promise<Plan>) {
  let submissions = draftSubmissions.get(draft);
  if (!submissions) {
    submissions = new Map();
    draftSubmissions.set(draft, submissions);
  }
  const id = submissions.get(payload) ?? crypto.randomUUID();
  let keep = true;
  try {
    return await send(id);
  } catch (error) {
    keep = !(error instanceof DaemonError && (error.requestNotSent || error.status >= 300));
    throw error;
  } finally {
    // A refusal on this send leaves any earlier unconfirmed send of the same payload in place.
    if (keep) {
      submissions.delete(payload);
      submissions.set(payload, id);
      if (submissions.size > MAX_DRAFT_SUBMISSIONS) {
        const oldest = submissions.keys().next();
        if (!oldest.done) submissions.delete(oldest.value);
      }
    }
  }
}

/* How far along a plan is: its revision, then decided or not. Revisions only grow and a decided
   revision never reopens, so a response with less progress than the one on screen is stale. */
/* The live editor brings CodeMirror and Loro's WebAssembly: loaded when a section is first edited live. */
const DocEditor = lazy(() => import("./DocEditor").then((m) => ({ default: m.DocEditor })));
const SuggestEditor = lazy(() => import("./DocEditor").then((m) => ({ default: m.SuggestEditor })));
// Loro's browser entry loads and compiles WASM synchronously on import.
const DocPresence = lazy(() => import("./DocPresence").then((m) => ({ default: m.DocPresence })));

/* Revision numbers are never reused, a discarded draft's included, so the newest revision the plan
   has had counts: discarding a draft moves `rev` back to its version's, which is further along.
   Within one, the plan's own time of change says which came later (a sent-back draft discarded, or
   asked for approval after all, is open again); a source that gives none goes by the state. */
const newestRev = (p: Plan) => Math.max(p.rev, ...(p.revisions ?? []).map((r) => r.rev));
const progress = (a: Plan, b: Plan) => newestRev(a) - newestRev(b)
  || (a.updated_at != null && b.updated_at != null ? a.updated_at - b.updated_at : Number(a.state !== "open") - Number(b.state !== "open"));
const noSubscribe = () => () => {};

/* The doc's writes, kept in order by the reader: `begin` is refused while another is out, and
   `end` hands back the engine's reply (the plan as it is now), or null when the write failed. */
export interface Writes {
  begin(): boolean;
  /* `readBack`: told each time a read that follows this write settles: false for a failed one (it
     stays waiting), then true once one succeeds (the doc on screen is the Library's as of after
     the write), after which it is told nothing more. */
  end(plan: Plan | null, readBack?: (ok: boolean) => void): void;
  /* Read the doc again now (a read-back that failed, tried again). */
  readAgain?(): void;
  /* Settles once no write is out, with the doc as it then stands (null: not read yet): a write
     refused by `begin` waits for it, checks it still applies, then begins again. */
  settled?(): Promise<Plan | null>;
}

export type Mode = "viewing" | "suggesting" | "editing";
export const MODES: { id: Mode; name: string; hint: string }[] = [
  { id: "viewing", name: "Viewing", hint: "Read, comment and decide" },
  { id: "suggesting", name: "Suggesting", hint: "Your edits become suggestions to accept" },
  { id: "editing", name: "Editing", hint: "Your edits change the text, as a new revision" },
];

/* Whether the review column is collapsed: this viewer's choice, kept on this device. */
export const REVIEW_COLLAPSED_KEY = "brindle.plan.reviewCollapsed";
/* Whether a write made on `was` may still go on `now`, the doc as an earlier write left it: the
   same plan, revision and state, read as the same account. */
function stillApplies(was: Plan, now: Plan): boolean {
  const me = (p: Plan) => (p as { me?: unknown }).me;
  return now.id === was.id && now.rev === was.rev && now.state === was.state && me(now) === me(was);
}
/* A write with no check of its own (a comment, a suggestion, an edit) needs every right the
   account had when it was made: which one it used isn't known here. */
const RIGHTS = ["can_comment", "can_suggest", "can_edit", "can_sign_off"] as const;
function keepsRights(was: Plan, now: Plan): boolean {
  const before = was as Partial<Record<(typeof RIGHTS)[number], unknown>>;
  const after = now as typeof before;
  return RIGHTS.every((right) => before[right] !== true || after[right] === true);
}

function storedCollapsed(): boolean {
  try {
    return localStorage.getItem(REVIEW_COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}


/* A box of Markdown the formatting toolbar writes into while it has the focus. */
function FormatTextarea({ value, onValue, ...rest }: Omit<TextareaHTMLAttributes<HTMLTextAreaElement>, "value" | "onChange"> & { value: string; onValue(value: string): void }) {
  const box = useRef<HTMLTextAreaElement>(null);
  const target = useFormatTarget({ apply: (c) => textareaTarget(box.current, onValue).apply(c) });
  return <textarea ref={box} {...rest} value={value} onChange={(e) => onValue(e.target.value)} onFocus={target.focused} onKeyDown={target.keyDown} />;
}

/* What the reader's toolbar is given by whoever opened the doc. */
export interface ReaderChrome {
  /* Back and its separator. */
  lead: ReactNode;
  /* The doc's title in the toolbar; on the planning doc, its menu of sections. */
  title?: string;
  badges?: ReactNode;
  actions?: ReactNode;
  exportPlan?(revision: Pick<Plan, "rev" | "markdown">): ReactNode;
  modes: typeof MODES;
  allowed(mode: Mode): boolean;
  onMode(mode: Mode): void;
  onSession?: () => void;
}

/* The doc from its source, kept current, with its writes kept in order. `version` changing asks
   for one more read. */
/* `failed`: told of a failed read that counts (the latest read, while this reader is still open);
   never of one a newer read or a closed reader has made obsolete. */
export function useDoc<P extends Plan>(source: DocSource<P>, version: unknown, failed?: (e: unknown) => void, observeReads?: (read: () => void) => () => void) {
  const [doc, setDoc] = useState<P | null>(null);
  const onFailed = useRef(failed);
  onFailed.current = failed;
  const open = useRef(true);
  useEffect(() => {
    open.current = true;
    return () => { open.current = false; };
  }, []);
  const [error, setError] = useState<string | null>(null);
  // Every write to the doc is followed by one more read of it.
  const [again, setAgain] = useState(0);
  const seq = useRef(0);
  const selected = useRef(source.id);
  selected.current = source.id;
  // Reads and replies to writes can land in any order: the plan on screen only ever moves forward
  // (a newer revision, or this revision decided), and only for the plan still open here. With
  // `newer`, a plan no further along than the one on screen doesn't replace it.
  const latest = useRef<P | null>(null);
  const place = useCallback((p: P, newer = false) => {
    if (p.id !== selected.current) return false;
    const now = latest.current?.id === p.id ? latest.current : null;
    if (now && (newer ? progress(p, now) <= 0 : progress(p, now) < 0)) return false;
    // Votes, permissions and sign-offs can change without a revision or thread change.
    // A Sent receipt needs a commit on each accepted read until its acknowledgment reaches the daemon.
    if (!p.outbox?.some(item => item.state === "sent") && now && now.rev === p.rev &&
        (now === p || JSON.stringify(now) === JSON.stringify(p))) return true;
    latest.current = now === p ? { ...p } : p;
    setDoc(latest.current);
    return true;
  }, []);
  // Comments, picks and replies change the plan without moving it along, so nothing in a snapshot
  // says which of two is the later. Order is kept by how they are asked for instead. Only the
  // latest read counts. Writes go one at a time (`out`), so two replies can't cross. A read shown
  // while a write is out (`passed`) may already be past it, so that write's reply then only
  // counts if it is further along. And when a write comes back, every read still out is
  // dropped (it may predate the write) and the plan is read once more.
  const write = useRef({ out: false, passed: false, access: 0 });
  // Counts the times access to the doc was lost: the reply to a write begun before that must not
  // bring the doc back. Only a read made since can.
  const access = useRef(0);
  // Writes waiting for the one out to end, in the order they were asked for: each is handed the
  // doc as that write left it, to check it still applies.
  const queued = useRef<((now: Plan | null) => void)[]>([]);
  const writes = useMemo<Writes>(() => ({
    begin: () => {
      if (write.current.out) return false;
      write.current = { out: true, passed: false, access: access.current };
      return true;
    },
    end: (p, readBack) => {
      if (p && write.current.access === access.current) place(p as P, write.current.passed);
      write.current = { out: false, passed: false, access: access.current };
      seq.current++;
      readBacks.current.push(...(readBack ? [readBack] : []));
      setAgain((n) => n + 1);
      const next = queued.current;
      queued.current = [];
      for (const go of next) go(latest.current);
    },
    readAgain: () => setAgain((n) => n + 1),
    settled: () => new Promise<Plan | null>((resolve) => {
      if (write.current.out) queued.current.push(resolve);
      else resolve(latest.current);
    }),
  }), [place]);
  // Told when a read after a write settles (the latest read, begun after that write ended). A
  // failed one leaves them waiting for the next read that succeeds.
  const readBacks = useRef<((ok: boolean) => void)[]>([]);
  const settle = (ok: boolean) => {
    const waiting = readBacks.current;
    if (ok) readBacks.current = [];
    for (const tell of waiting) tell(ok);
  };
  useEffect(() => {
    let active = true;
    const read = () => {
      const mine = ++seq.current;
      void source.read().then(
        (p) => {
          if (!active || mine !== seq.current) return;
          if (place(p) && write.current.out) write.current.passed = true;
          setError(null);
          settle(true);
        },
        (e) => {
          if (!active || mine !== seq.current) return;
          settle(false);
          setError(message(e));
          if (source.lost?.(e)) {
            access.current++;
            latest.current = null;
            setDoc(null);
          }
          if (open.current) onFailed.current?.(e);
        },
      );
    };
    read();
    const stop = observeReads?.(read);
    return () => { active = false; stop?.(); };
  }, [source, place, version, again, observeReads]);
  return { doc: doc && doc.id === source.id ? doc : null, error, writes };
}

/* The toolbar's Viewing / Suggesting / Editing control. `draft`: a version's draft control, after
   the modes. */
export function ModePicker({ modes, current, allowed, onPick, draft }: { modes: typeof MODES; current: Mode; allowed(mode: Mode): boolean; onPick(mode: Mode): void;
  draft?: { node: ReactNode } }) {
  const group = (
    <div role="radiogroup" aria-label="Mode" className="inline-flex overflow-hidden rounded-md border border-line-strong text-xs">
      {modes.map((m) => (
        <button key={m.id} type="button" role="radio" aria-checked={current === m.id} disabled={!allowed(m.id)} title={m.hint} onClick={() => onPick(m.id)}
          className={`cursor-pointer px-2.5 py-0.5 focus-visible:-outline-offset-2 disabled:cursor-not-allowed disabled:opacity-45 ${current === m.id ? "bg-here font-medium text-ink" : "text-ink-3 enabled:hover:text-ink"}`}>
          {m.name}
        </button>
      ))}
    </div>
  );
  return draft ? <span className="inline-flex items-center gap-1.5">{group}{draft.node}</span> : group;
}

export function PlanReader({ client, visual, repo, onBack, asking, onChanged, backLabel, hideSidebar = false, work, initialShare, initialVersion, buildElsewhere, shipElsewhere, onPlanState, onArchived }: {
  client: Client;
  /* The plan's state as last read (a copy that changed hands reads `taken`), and its phase and saved copy while it
     was never shared, for the Library's ownership strip. */
  onPlanState?(plan: string, state: Plan["state"], phase?: Plan["phase"], libraryDoc?: string | null, libraryRev?: number | null): void;
  /* Whether an earlier version is on screen, for the same strip: it has no actions over one. */
  onArchived?(archived: boolean): void;
  /* The plan's Build is offered elsewhere on the page (the Library's ownership strip): no Build button of its own. */
  buildElsewhere?: boolean;
  /* The Library marks this plan shipped, or undoes it, not this Mac: neither button of its own. */
  shipElsewhere?: boolean;
  /* The design's work items, when it was opened from the Library. */
  work?: Work;
  initialShare?: boolean;
  /* Open on this version, read-only (an archived version picked in the Library). */
  initialVersion?: number;
  visual: VisualDTO;
  repo?: string;
  onBack(): void;
  asking?: boolean;
  /* Where Back goes, in words ("Library"). */
  backLabel?: string;
  /* Use the full page width when the route hides the app sidebar. */
  hideSidebar?: boolean;
  /* The engine's row after a Keep, ahead of the bus. */
  onChanged(visual: VisualDTO): void;
}) {
  useEscBack(onBack);
  const returnToSession = useContext(SessionNavigation);
  const onSession = () => returnToSession(visual.session, onBack);
  const [mode, setMode] = useState<Mode>("viewing");
  const store = useContext(StoreContext);
  const currentPlan = useRef<Plan | null>(null);
  const planUpdates = useMemo(() => {
    let cursor = 0;
    let changed = 0;
    return () => {
      const state = store?.getState();
      const events = state?.recent ?? [];
      const plan = currentPlan.current?.id === visual.id ? currentPlan.current : null;
      for (let i = events.length - 1; i >= 0 && events[i].id > cursor; i--) {
        const event = events[i];
        const inSession = event.root_id === visual.session || event.payload.caller_id === visual.session;
        const changedDoc = inSession
          && (event.kind === "visual.plan_changed" || event.kind === "visual.answered" || event.kind === "visual.published")
          && (event.payload.visual == null || event.payload.visual === visual.id);
        // The plan also contains the state of its split.
        const changedTask = event.task_id != null
          && (event.kind.startsWith("task.") || event.kind === "agent.status" || event.kind === "agent.pipeline" || event.kind === "agent.result" || event.kind === "agent.closed")
          && plan?.split.some((task) => task.task_id === event.task_id);
        const changedWorker = event.agent_id != null
          && (event.kind === "agent.pipeline" || event.kind === "agent.result" || event.kind === "agent.closed")
          && plan?.split.some((task) => task.agent_id === event.agent_id);
        const newWork = inSession && (event.kind === "task.queued" || event.kind === "task.started");
        const changedChecks = inSession && event.kind === "checks.changed" && !!plan?.split.length;
        if (changedDoc || changedTask || changedWorker || newWork || changedChecks) {
          changed = event.id;
          break;
        }
      }
      // Retain the last invalidation even after its event leaves the bounded list.
      cursor = Math.max(cursor, events.at(-1)?.id ?? 0);
      return `${state?.eventLossGeneration ?? ""}:${changed}`;
    };
  }, [store, visual.session, visual.id]);
  const updates = useSyncExternalStore(store?.subscribe ?? noSubscribe, planUpdates);
  // Read again whenever the session's row says the plan changed (a revision, a verdict).
  const changed = `${visual.id}:${visual.rev}:${visual.answer?.at ?? ""}`;
  const source = useMemo(() => planSource(client, visual.id), [client, visual.id]);
  const { doc: shown, error, writes } = useDoc(source, `${changed}|${updates}`);
  currentPlan.current = shown;
  const shownState = shown?.id === visual.id ? shown.state : null;
  const shownPhase = shown?.id === visual.id && !shown.shared ? shown.phase : undefined;
  const libraryDoc = shown?.id === visual.id ? shown.library_doc : undefined;
  const libraryRev = shown?.id === visual.id ? shown.library_rev : undefined;
  useEffect(() => { if (shownState) onPlanState?.(visual.id, shownState, shownPhase, libraryDoc, libraryRev); }, [visual.id, shownState, shownPhase, libraryDoc, libraryRev, onPlanState]);
  // An earlier version, read-only (GET one version): picked in the reader, or opened from the Library.
  // The reply names its plan and version; one for a pick the reader has moved on from is dropped.
  const [viewing, setViewing] = useState<{ plan: string; version: number; doc: PlanVersion | null; error: string | null } | null>(
    initialVersion != null ? { plan: visual.id, version: initialVersion, doc: null, error: null } : null);
  const viewed = viewing?.plan === visual.id ? viewing : null;
  // Before paint, so the strip's actions are never shown over an earlier version's text.
  const archived = !!viewed;
  useLayoutEffect(() => { onArchived?.(archived); }, [archived, onArchived]);
  const pickVersion = useCallback((version: number | null) => {
    setViewing(version == null ? null : { plan: visual.id, version, doc: null, error: null });
  }, [visual.id]);
  useEffect(() => {
    if (!viewed || viewed.doc || viewed.error) return;
    const asked = { plan: viewed.plan, version: viewed.version };
    const same = (now: typeof viewing) => now?.plan === asked.plan && now.version === asked.version && !now.doc;
    if (!client.planVersion) {
      setViewing((now) => (same(now) ? { ...now!, error: "This reader can't open an earlier version." } : now));
      return;
    }
    let live = true;
    client.planVersion(asked.plan, asked.version).then(
      (v) => { if (live && v.plan_id === asked.plan && v.version === asked.version) setViewing((now) => (same(now) ? { ...now!, doc: v } : now)); },
      (e) => { if (live) setViewing((now) => (same(now) ? { ...now!, error: message(e) } : now)); },
    );
    return () => { live = false; };
  }, [client, viewed]);
  const exportClient = client.exportVisual && client.exportDoc && client.docPolicy && client.docExportConfig ? (client as ExportClient) : undefined;
  const reader = useRef<HTMLDivElement>(null);
  // The PNG is of the plan's page as it is shown: its whole scrolled content, margin notes included.
  const picture = useCallback(async (footer: ExportFooter) => {
    const page = reader.current?.querySelector<HTMLElement>("[data-testid='plan-doc']");
    if (!page) throw new Error("The plan isn't open.");
    return picturePlan(page, 2, footer);
  }, []);
  // A decided plan is read, not edited; the engine takes a suggestion until it is approved. A
  // version's text is frozen (a new draft changes it), and an earlier version is only read.
  const allowed = (m: Mode) => m === "viewing" || (!viewed && !!shown && (m === "editing" ? shown.state === "open" && !isFrozen(shown) : shown.state !== "approved"));
  const current = allowed(mode) ? mode : "viewing";
  const exportPlan = exportClient && shown ? (revision: Pick<Plan, "rev" | "markdown">) => (
    <PlanExport key={`${shown.id}:${visual.rev}:${revision.rev}`} client={exportClient} repo={repo}
      source={{ kind: "plan", id: shown.id, visualRev: visual.rev, rev: revision.rev, markdown: revision.markdown }}
      picture={picture} title={visual.title} />
  ) : undefined;
  const lead = (
    <>
      <BackButton onBack={onBack} asking={asking} label={backLabel} />
      <span className="mx-1 h-5 w-px bg-line" aria-hidden />
    </>
  );
  const passing = shown?.split.filter((w) => w.test_state === "passing").length ?? 0;
  const total = shown?.split.length ?? 0;
  const badges = shown?.state === "approved" && !neverBuilt(shown) && (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap font-mono text-xs font-medium text-ink" data-testid="plan-board-progress">
      <StateMark mark={total > 0 && passing === total ? "done" : "working"} fraction={total > 0 ? passing / total : undefined} label="Build progress" />
      <span>build started · {passing} of {total} green</span>
    </span>
  );
  const actions = (
    <div className="flex max-w-full shrink-0 items-center gap-2">
      {client.keepVisual && client.unkeepVisual && <KeepButton client={client as Required<Pick<ReaderClient, "keepVisual" | "unkeepVisual">>} visual={visual} onKept={onChanged} />}
    </div>
  );
  return (
    <ReaderClientContext.Provider value={client}>
    <div ref={reader} className={`flex min-h-0 min-w-0 flex-1 flex-col ${hideSidebar ? "w-full" : ""}`} data-testid="plan-reader">
      {shown && viewed && !viewed.doc ? (
        <>
          <ReaderBar lead={lead} title={visual.title} version={<span className="whitespace-nowrap text-xs text-ink-3" data-testid="plan-version" data-version={viewed.version} data-state="archived" data-readonly>{`Version ${viewed.version}`}</span>} actions={actions} />
          {viewed.error ? (
            <div role="alert" className="grid justify-items-start gap-2 p-s3 text-sm text-ink-3">
              <p className="m-0">{`Couldn't open Version ${viewed.version}: ${viewed.error}`}</p>
              <button type="button" className={button} data-testid="plan-version-current" onClick={() => pickVersion(null)}>Back to the latest</button>
            </div>
          ) : <p role="status" className="p-s3 text-sm text-ink-3">{`Opening Version ${viewed.version}…`}</p>}
        </>
      ) : shown ? (
        <PlanDeliveryProvider key={shown.id} rev={shown.rev} items={shown.outbox ?? []}><DesignDoc source={source} author={{ client, buildElsewhere, shipElsewhere }} plan={viewed?.doc ? versionPlan(shown, viewed.doc) : shown} mode={current} writes={writes} work={work}
          versions={{ shown: viewed?.doc ? { version: viewed.version, state: viewed.doc.state, readOnly: true } : currentVersion(shown), current: shown, onPick: pickVersion }}
          shareLink={planLinkTarget(client, shown.id, repo)} initialShare={initialShare}
          chrome={{ lead, title: visual.title, badges, actions, exportPlan, modes: MODES, allowed, onMode: setMode, onSession }}
          top={shown.state === "approved" ? (
            <section aria-label="Plan board" className="flex min-w-0 flex-col gap-3.5">
              <Tasks plan={shown} shared={overlaps(shown)} />
            </section>
          ) : null} /></PlanDeliveryProvider>
      ) : error ? (
        <>
          <ReaderBar lead={lead} title={visual.title} version={<span className="whitespace-nowrap text-xs text-ink-3" data-testid="plan-rev">{`rev ${visual.rev}`}</span>} actions={actions} />
          <p role="alert" className="p-s3 text-sm text-ink-3">{error}</p>
        </>
      ) : (
        <PlanLoading lead={lead} title={visual.title} version={visual.rev} history={!!source.history} actions={actions} />
      )}
    </div>
    </ReaderClientContext.Provider>
  );
}

function PlanExport(props: Pick<ComponentProps<typeof ExportButton>, "client" | "repo" | "source" | "picture" | "title">) {
  const [open, setOpen] = useState(false);
  return <ExportButton {...props} open={open} onOpenChange={setOpen} />;
}

const LEDE = "lede";
/* The steps of a plan's versions the reader takes, one press each: Ask for approval of the draft,
   Approve the version out for approval, Build the approved latest version, start a new draft, and
   discard the draft. "approve-build" is the one press for a plan nobody else approves. */
type Step = "ask" | "withdraw-ask" | "approve" | "build" | "approve-build" | "draft" | "discard" | AsBuiltStep;
const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const heading = "relative m-0 flex items-baseline justify-between gap-3 font-serif text-[17px] font-semibold leading-[1.3] text-ink";
const margin = "absolute -left-7 top-[0.3em] font-mono text-xs font-normal text-ink-3";
const aside = "inline-flex items-center gap-1.5 whitespace-nowrap font-sans text-xs font-normal text-ink-3";
const show = (el: Element | null | undefined, block: ScrollLogicalPosition = "start") => el?.scrollIntoView?.({ block, behavior: "smooth" });

/* What a highlight offers, where it was made: a range of a section's text, or a diagram. */
type Picked = { x: number; y: number; below: boolean } & ({ kind: "text"; section: string; start: number; quote: string; source: string } | { kind: "diagram"; section: string });

/* brindle's own sign-in, for a plan the Library can't confirm until it is renewed. */
function LibrarySignIn({ signIn, onSignedIn }: { signIn(): Promise<Job>; onSignedIn?(): void }) {
  const login = useCloudLogin(signIn);
  const done = login.job?.status === "done";
  useEffect(() => {
    if (done) onSignedIn?.();
  }, [done, onSignedIn]);
  return (
    <span className="grid justify-items-start gap-1">
      <button type="button" className={onSignedIn ? `${button} text-xs` : `${quiet} -my-0.5 text-xs`} disabled={login.busy} onClick={login.start}>
        {onSignedIn ? "Sign in with your browser" : "Sign in"}
      </button>
      <CloudLoginStatus job={login.job} compact />
    </span>
  );
}

function SwitchSharingOrg({ orgs, client, onSwitched }: {
  orgs: NonNullable<AccountInfo["orgs"]>;
  client: Required<Pick<ReaderClient, "switchOrg">>;
  onSwitched(): Promise<void>;
}) {
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const org = orgs.find((choice) => choice.id === selected) ?? orgs[0];
  const changeOrg = async () => {
    if (busy || !org) return;
    setBusy(true);
    setError(null);
    try {
      await client.switchOrg(org.id);
      await onSwitched();
    } catch (e) {
      setError(refusal(e));
    } finally {
      setBusy(false);
    }
  };
  return <>
    <div className="flex flex-wrap justify-end gap-2">
      {orgs.length > 1 && <select aria-label="Org" className={field} disabled={busy} value={org.id} onChange={(e) => setSelected(e.target.value)}>
        {orgs.map((choice) => <option key={choice.id} value={choice.id}>{choice.name || choice.id}</option>)}
      </select>}
      <LoadingButton className={`${button} text-xs`} busy={busy} onClick={() => void changeOrg()}>Switch org</LoadingButton>
    </div>
    {error && <span role="alert" className="text-fail">{error}</span>}
  </>;
}

/* Someone reviewing a design another person shared: what the Library lets them do, and who wrote it.
   No plan here, so nothing to approve or build. */
export interface Teammate {
  me?: string;
  rights: { comment: boolean; suggest: boolean; signOff: boolean };
  signOff?: SharedDesign["sign_off"];
  signOffs?: SharedDesign["sign_offs"];
  signedOff: boolean;
  author: string | null;
  directory: LibraryPerson[];
}

/* The author's plan's versions: which one is shown (the current revision, or an earlier version
   read-only), the plan as it is now, and picking another. */
export interface ReaderVersions {
  shown: ShownVersion;
  current: Plan;
  onPick(version: number | null): void;
}

export function DesignDoc({ source, author, teammate: receivedTeammate, plan: receivedPlan, mode: chosenMode, writes, liveClient, chrome, top, workItems = null, workItem = null, work, shareLink, initialShare = false, versions }: {
  versions?: ReaderVersions;
  source: DocSource;
  /* The design in the Library, for someone who may edit it: the Share menu's Copy link and Revoke link. */
  shareLink?: ShareLinkTarget;
  initialShare?: boolean;
  /* The design's work items in the tracker, from the Library: the Tasks tab, the status line, "Create work item". */
  work?: Work;
  /* The doc's author, on this machine: sharing, the verdict and the build. */
  author?: { client: Client; buildElsewhere?: boolean; shipElsewhere?: boolean };
  teammate?: Teammate;
  plan: Plan;
  mode: Mode;
  writes: Writes;
  liveClient?: LiveClient;
  /* The toolbar's parts from whoever opened the doc. */
  chrome?: ReaderChrome;
  /* Shown between the toolbar and the page (the approved plan's live board). */
  top?: ReactNode;
  /* The tracker's items under Tasks: null until they are known. */
  workItems?: WorkItem[] | null;
  /* The design's own linked work item, in its status line. */
  workItem?: WorkItem | null;
}) {
  const scope = receivedTeammate && !receivedTeammate.me ? null : JSON.stringify([receivedPlan.id, receivedTeammate?.me ?? null]);
  return (
    <PlanDraftScope.Provider key={scope} value={scope}>
      <FormatProvider>
        <DesignDocBody source={source} author={author} teammate={receivedTeammate} plan={receivedPlan} mode={chosenMode} writes={writes} liveClient={liveClient} chrome={chrome} top={top} workItems={workItems} workItem={workItem} work={work} shareLink={shareLink} initialShare={initialShare} versions={versions} />
      </FormatProvider>
    </PlanDraftScope.Provider>
  );
}

function DesignDocBody({ source, author, teammate: receivedTeammate, plan: receivedPlan, mode: chosenMode, writes, liveClient, chrome, top, workItems, workItem: receivedWorkItem, work, shareLink: linkTarget, initialShare, versions }: {
  versions?: ReaderVersions;
  work?: Work;
  shareLink?: ShareLinkTarget;
  initialShare: boolean;
  source: DocSource;
  author?: { client: Client; buildElsewhere?: boolean; shipElsewhere?: boolean };
  teammate?: Teammate;
  plan: Plan;
  mode: Mode;
  writes: Writes;
  liveClient?: LiveClient;
  chrome?: ReaderChrome;
  top?: ReactNode;
  workItems: WorkItem[] | null;
  workItem: WorkItem | null;
}) {
  useTimeFormat();
  const client = author?.client;
  const workItem = work?.state?.epic ?? (receivedWorkItem && { ...receivedWorkItem, display: receivedWorkItem.key });
  // The live review: the app's live channel, or the host's review without the text (readerClient.ts).
  // An earlier version is only read: no live text, no writes, no steps.
  const readOnly = !!versions?.shown.readOnly;
  // A draft has no gate: whether the plan is shared, and whether the Library holds a live draft of
  // it, is the plan's own (`shared`, `live`, `live_restore`), and the gate's once a version is out.
  const liveDraft = !!(receivedPlan.gate?.live || receivedPlan.live);
  const liveRestore = !!(receivedPlan.gate ? receivedPlan.gate.live_restore : receivedPlan.live_restore);
  const docLive: LiveClient | null = readOnly ? null : liveClient ?? (receivedPlan.gate || receivedPlan.shared ? reviewChannel(client) : null);
  const [liveReview, setLiveReview] = useState<LiveReviewState | null>(null);
  const liveState = liveReview?.state ?? null;
  const [liveCapability, setLiveCapability] = useState<LiveCapability>("unknown");
  // Approvals go to frozen versions only on a plan the Library holds a live draft of (the plan or its
  // gate says so, or the relay's state just did). A local live channel alone isn't one: without a draft the
  // head revision's sign-offs are the review, so nobody's approval is dropped and nobody is locked out.
  const liveText = !!docLive && liveCapability !== "unsupported";
  const useLiveReview = liveText && (liveDraft || !!liveState);
  // The host's account calls (sign in, switch org) and "Open in brindle": through the reader's
  // client (readerClient.ts), whichever server it reaches.
  const host = useReaderClient();
  const canAskBrindle = (host ?? client)?.canAskBrindle !== false;
  // A host with the live review but not the app's live channel can't co-edit: no Editing there.
  // That's the live text, not the review: it holds before any draft or relay state too.
  const noCoEditing = liveText && !(host ?? client)?.visualLive;
  // A version frozen for sign-off can't change in any view: the reader only reads (and comments).
  const locked = useLiveReview && liveState?.lock === "sign_off";
  const mode: Mode = readOnly || locked || (noCoEditing && chosenMode === "editing") ? "viewing" : chosenMode;
  const frozen = useLiveReview && liveState?.lock === "sign_off" ? liveState.version : null;
  const frozenTexts = frozen ? liveReview?.frozenTexts : null;
  // While the text is live it reads as everyone has typed it (DocPresence keeps it), not as the
  // revision: Done editing, and a Reopen, show the live text, never the older revision's.
  const [liveTexts, setLiveTexts] = useState<Map<string, string> | null>(null);
  // A new draft read here replaces the last freeze, which the relay may not have dropped yet.
  const draftOnScreen = versions?.shown.state === "draft"
    && (!!versions.current.versions?.length || receivedPlan.phase === "draft" || receivedPlan.phase === "paused");
  const shownTexts = (draftOnScreen ? null : frozenTexts) ?? (liveText && !locked ? liveTexts : null);
  // Counts this person's changes to the review while a version is frozen: each asks the live
  // channel for the version again, so its sign-offs are the Library's now.
  const [refreshes, setRefreshes] = useState(0);
  // The daemon read the frozen version before the plan recorded it here (the sync that does so reads
  // nothing again): ask for it again once the plan's version moves.
  const heldVersion = latestVersionNumber(receivedPlan);
  const unheld = frozen?.localVersion !== undefined && frozen.localVersion !== heldVersion;
  useEffect(() => { if (unheld) setRefreshes((n) => n + 1); }, [unheld, heldVersion, frozen?.id]);
  const [raw, setRaw] = useState(false);
  const account = useAccount();
  const accountKey = JSON.stringify([account?.signed_in, account?.subject ?? account?.email,
    account?.org_id ?? account?.orgs?.find((o) => o.current)?.id]);
  const shareIdentity = useMemo(() => ({ accountKey, source }), [accountKey, source]);
  const currentShareIdentity = useRef(shareIdentity);
  useLayoutEffect(() => { currentShareIdentity.current = shareIdentity; }, [shareIdentity]);
  const shareIsCurrent = useCallback(() => currentShareIdentity.current === shareIdentity, [shareIdentity]);
  const shareLink = linkTarget && { ...linkTarget, key: JSON.stringify([linkTarget.key, accountKey]) };
  const [sharingOpen, setSharingOpen] = useState(initialShare);
  const closeShare = useCallback(() => setSharingOpen(false), []);
  const [scopeReads, setScopeReads] = useState(0);
  const readScopes = useCallback(() => setScopeReads((n) => n + 1), []);
  // Asked again as the menu opens, once the plan is shared (sharing is what puts it in the Library),
  // and after Stop sharing for everyone, which turns the link off.
  const [unshared, setUnshared] = useState(0);
  // Stop sharing and build stopped sharing but built nothing: the personal doc reads differently.
  const [personalDiffers, setPersonalDiffers] = useState(false);
  const link = useShareLink(shareLink, `${!!receivedPlan.gate}:${unshared}:${scopeReads}`, sharingOpen);
  const [briefOpen, setBriefOpen] = useState(false);
  const [stripHost, setStripHost] = useState<HTMLDivElement | null>(null);
  const [asBuiltHost, setAsBuiltHost] = useState<HTMLDivElement | null>(null);
  const [historical, setHistorical] = useState<{ comparison: DocRevisionComparison; at: number; original: boolean } | null>(null);
  const plan = useLiveReview ? { ...receivedPlan, gate: liveReviewGate(receivedPlan.gate, liveState) } : receivedPlan;
  const reviewVersion = useLiveReview ? liveState?.version?.id : undefined;
  const requestRevision = reviewVersion ?? plan.rev;
  const changeRequestThreads = new Set(receivedPlan.gate?.change_request_threads);
  // A sent receipt may outlive the request, but an outstanding write still blocks a duplicate.
  const requestState = receivedTeammate && receivedPlan.state === "open" ? ownRequestState(receivedPlan, requestRevision) : undefined;
  const ownRequestActive = !!requestState;
  const pendingSignOff = receivedPlan.outbox?.some(item => item.tail === "/sign-offs" &&
    item.state === "waiting" && item.body.rev === reviewVersion);
  const requestedChanges = hasRequestedChanges(plan, receivedTeammate?.me, requestState);
  const signedOff = useLiveReview
    ? !!receivedTeammate?.me && !!liveState?.version?.signOffs.includes(receivedTeammate.me)
    : receivedTeammate?.signedOff;
  const teammate = receivedTeammate && { ...receivedTeammate, signedOff: !!pendingSignOff || (!!signedOff && !requestedChanges) };
  const reviewBlocked = useLiveReview && reviewVersion === undefined;
  const canComment = !readOnly && (!teammate || teammate.rights.comment);
  const repliesReach = canAskBrindle && source.repliesReach === true;
  const replyQuestions = canAskBrindle && canComment && (repliesReach || source.replyQuestions === true);
  const canResolve = (thread: PlanThreadDTO) => canComment && (!teammate ||
    teammate.author === "person" || (!!teammate.me && teammate.author === teammate.me) || thread.author === "person");
  const canSuggest = !readOnly && (!teammate || teammate.rights.suggest);
  // Picks are the person's to make: a teammate's is a vote, which the Library ties to commenting.
  const open = plan.state === "open";
  const canPick = open && canComment;
  const threads = useMemo(() => plan.threads ?? [], [plan.threads]);
  const sharedFiles = useMemo(() => overlaps(plan), [plan]);
  const [picks, setPicks] = useState<Record<string, string>>({});
  const [sending, setSending] = useState<"approve" | "changes" | "cancel" | "mark-shipped" | "move-back" | Step | null>(null);
  /* The plan whose discarded draft the Library (an older one) still holds open, until a new draft is started. */
  const [draftKeptThere, setDraftKeptThere] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [writeError, setError] = useState<string | { unsentCommentId: string } | null>(null);
  const error = typeof writeError === "string" ? writeError
    : writeError && plan.outbox?.some(item => item.client_id === writeError.unsentCommentId && item.state !== "sent")
      ? "Your comment hasn't been sent. Your change request wasn't made." : null;
  // Why a queued write wasn't sent: kept on screen through the writes queued after it.
  const keptError = useRef<string | null>(null);
  /* A write the network stopped: a calm note. Whether it landed can't be known (the request may
     have reached the Library before the answer timed out), so what the person drafted stays and the
     plan is read again. Try again goes through the control they used (`data-again`): it is offered
     only while that control is on screen and enabled, and clicking it runs that control with its
     own checks as the screen is now. A card's or thread's write keeps its own control instead. */
  const [net, setNet] = useState<LibraryNetwork | null>(null);
  const failedControl = useRef<string | null>(null);
  const [againName, setAgainName] = useState<string | null>(null);
  const [againControl, setAgainControl] = useState<HTMLButtonElement | null>(null);
  /* The plan was read back since the last failed write (null: no failed write is waiting on one). */
  const [readBack, setReadBack] = useState<boolean | null>(null);
  const verdict = useRef<HTMLElement | null>(null);
  const slow = useSlowPending(busy);
  const [picked, setPicked] = useState<Picked | null>(null);
  // What the person is writing belongs to the text it was started on (`source`): the doc stays
  // open across revisions, and a draft begun on one must not be sent against another's text.
  const [savedDraft, setDrafting, clearDraft] = usePlanDraft<{
    draft: Draft; source: string; text: string; replacement: string | null; pickedMentions?: PickedMention[];
  }>("comment");
  const drafting = (savedDraft?.draft.kind === "suggest" ? canSuggest : canComment) ? savedDraft : null;
  const draft = drafting?.draft ?? null;
  const [box, setEditing] = useState<{ section: string; text: string; source: string } | null>(null);
  // A section's box belongs to Suggesting and Editing: back in Viewing (or decided), it is closed.
  const editing = mode === "viewing" ? null : box;
  const [followed, setFollowed] = useState<{ thread: string } | null>(null);
  // The diagram open full-window (DiagramViewer.tsx), and the pin the pointer is on, whose comment is lit.
  const [viewing, setViewing] = useState<string | null>(null);
  const [hoveredPin, setHoveredPin] = useState<number | null>(null);
  const [tab, setTab] = useState<ReviewTab>("comments");
  const [collapsed, setCollapsed] = useState(storedCollapsed);
  // The planning doc (PlanDesignDoc.tsx): any plan on the design-doc spine, in every view of it
  // (solo, shared with reviewers, live, frozen for sign-off, or a teammate's).
  // A revision-zero draft has no sections yet. Use the same frame as its first spine proposal.
  const designDoc = receivedPlan.rev === 0 || onSpine(receivedPlan);
  // The planning doc's comment margin, hidden by the toolbar's comments button (this person's choice).
  const [commentsHidden, setCommentsHidden] = useCommentsHidden();
  const marginHidden = designDoc && commentsHidden;
  // Words clicked while the margin was hidden: held at the same height as the text re-wraps around it.
  const holdAt = useRef<{ el: Element; top: number } | null>(null);
  // A comment started while the margin was hidden: its draft is scrolled to once placed.
  const [revealDraft, setRevealDraft] = useState(false);
  const railWidth = useRailWidth(designDoc ? PLANNING_DOC_FOLD : 900);
  const docZoom = useDocZoom("plan");
  const barHeight = useBarHeight();
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyButton = useRef<HTMLButtonElement>(null);
  const [restoreHost, setRestoreHost] = useState<HTMLSpanElement | null>(null);
  useTopEffect(() => {
    if (!historyOpen) return;
    const escape = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      e.preventDefault();
      e.stopPropagation();
      setHistoryOpen(false);
      historyButton.current?.focus();
    };
    document.addEventListener("keydown", escape, true);
    return () => document.removeEventListener("keydown", escape, true);
  }, [historyOpen]);
  const pendingNotes = usePendingNotes();
  const [more, setMore] = useState<"menu" | "confirm" | null>(null);
  const doc = useRef<HTMLDivElement>(null);
  const planScroll = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (!doc.current) return;
    if (historyOpen) {
      planScroll.current ??= doc.current.scrollTop;
      if (historical && !historical.original) {
        const first = doc.current.querySelector<HTMLElement>('[data-testid="revision-body"] :is(ins, del)');
        if (first) first.scrollIntoView?.({ block: "center" });
        else doc.current.scrollTop = 0;
      }
    } else if (!historical && planScroll.current != null) {
      doc.current.scrollTop = planScroll.current;
      planScroll.current = null;
    }
  }, [historyOpen, historical?.comparison]);
  const planHeading = useRef<HTMLHeadingElement>(null);
  // The planning doc's reading column, whose words the margin's notes sit beside.
  const page = useRef<HTMLDivElement>(null);
  const alive = useRef(true);
  // The plan on screen now, for a reply that arrives after it may have moved on.
  const planNow = useRef(receivedPlan);
  planNow.current = receivedPlan;
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  // Team review: who can be asked and where the doc can be shared.
  const sharing: PlanSharingClient | undefined = client?.sharePlan && client.setPlanReviewers && client.syncPlan && client.signOffPlan && client.overridePlanPolicy && client.libraryPeople && client.docScopes ? (client as PlanSharingClient) : undefined;
  const [authorDirectory, setDirectory] = useState<LibraryPerson[]>([]);
  const directory = teammate?.directory ?? authorDirectory;
  const signIn =host?.accountLogin && (() => host.accountLogin!(false));
  // Build and Send back are the app's: a host without them opens the plan in brindle instead. An
  // earlier version is only read.
  const builds = !readOnly && !!client?.decidePlan;
  // A version's text is frozen: a suggestion is accepted only into a new draft (the engine refuses `frozen`).
  const frozenText = isFrozen(receivedPlan);
  const openInApp = host?.openInApp && (
    <button type="button" className={main} data-testid="plan-open-in-app" onClick={() => host.openInApp!()}>Open in brindle</button>
  );
  // The author on a host without the app (the website): the author's bar and Share panel, with Build's place opening the doc in brindle.
  const ownerHere = teammate?.author === "person" && !!host?.openInApp;
  const store = useContext(StoreContext);
  const [adminOrg, setAdminOrg] = useState<string | null>(null);
  const [me, setMe] = useState<string | null>(null);
  const refreshAccount = useCallback(async () => {
    const before = store?.getState().account;
    const next = await host?.account?.().catch(() => null);
    if (store && store.getState().account === before && next?.signed_in) store.dispatch({ type: "account", account: next });
    else readScopes();
  }, [host, readScopes, store]);
  const scopeIdentity = useMemo(() => ({ accountKey, sharing }), [accountKey, sharing]);
  const scopeRequest = useMemo(() => ({ identity: scopeIdentity, account, scopeReads }), [scopeIdentity, account, scopeReads]);
  const [scopeResult, setScopeResult] = useState<{
    request: typeof scopeRequest;
    scopes?: DocScope[];
    failure?: { error: unknown; signedOut: boolean };
  } | null>(null);
  useEffect(() => {
    if (!sharing) return;
    let current = true;
    setDirectory([]);
    setAdminOrg(null);
    setMe(null);
    sharing.libraryPeople().then((got) => {
      if (current) { setDirectory(got.people); setAdminOrg(got.admin_org ?? null); setMe(got.me ?? null); }
    }, () => {});
    sharing.docScopes().then((got) => {
      if (current) setScopeResult({ request: scopeRequest, scopes: got.scopes });
    }, async (error: unknown) => {
      const code = error instanceof DaemonError ? error.code : null;
      // The entitlement check can return not_entitled before the Library sees the request.
      const latest = code === "not_entitled" ? await host?.account?.().catch(() => null) : null;
      const signedOut = code === "signed_out" || (code === "not_entitled" && (latest ?? account)?.signed_in === false);
      if (current) setScopeResult({ request: scopeRequest, failure: { error, signedOut } });
    });
    return () => { current = false; };
  }, [account, host, scopeRequest, sharing]);
  // Keep the last answer while refreshing the same org so the panel can finish its writes.
  const scopeRead = scopeResult?.request.identity === scopeIdentity ? scopeResult : null;
  const scopes = scopeRead?.scopes ?? [];
  const gate = plan.gate ?? null;
  const shared = !!gate;
  // As the code has it and never built: its state is approved, but no build started or is to come.
  const unbuilt = neverBuilt(plan);
  const building = plan.state === "approved" && !unbuilt;
  const sharePeople = (!teammate || plan.can_edit) && !building ? (!teammate || ownerHere ? source.people : source.people && { ...source.people, stopAll: undefined }) : undefined;
  const wasShared = useRef(shared);
  // Opening a doc in review brings back what teammates wrote; what changed arrives as an event.
  // Failing says nothing new: the gate shows what was last heard, and an approval asks again.
  useEffect(() => {
    const syncingInPanel = !wasShared.current && sharingOpen && !historical && sharePeople?.syncAccess;
    const firstScopeSync = shared && !wasShared.current ? source.takeFirstScopeSync?.() : undefined;
    wasShared.current = shared;
    if (shared && !building && !syncingInPanel) {
      let current = true;
      const sync = () => { if (current) sharing?.syncPlan(plan.id).catch(() => {}); };
      if (firstScopeSync) {
        // A dismissed panel's write still syncs access. Older daemons omit access, and a
        // quiet draft shared earlier can open its review gate later, requiring a new sync.
        firstScopeSync.then(synced => { if (!synced) sync(); });
      } else sync();
      return () => { current = false; };
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per doc, when it is known to be shared
  }, [plan.id, shared]);
  const nameOf = (who: string) => {
    const sub = who.replace(/^teammate:/, "");
    const ownName = sub === (teammate?.me ?? me) && account?.signed_in ? displayName(account) : "";
    const member = directory.find((p) => p.sub === sub);
    const saved = plan.teammate_names?.[sub];
    // A source may hold only an email where it has no name (the Library's directory falls back to
    // it): any real name, from whichever source has one, comes before an address.
    const known = [ownName, displayName(member && { ...member, email: null }), saved !== "A teammate" ? saved : "",
      gate?.reviewers?.find(row => row.sub === sub)?.name, member?.email].filter((n): n is string => !!n);
    return known.find((n) => !n.includes("@")) ?? known[0] ?? "A teammate";
  };
  // A person in a sentence: "You", or their name's first word ("dana.okafor@…" → "Dana").
  const firstName = (who: string) => {
    if (who === "person" || (!!me && who === me) || who === teammate?.me) return "You";
    if (nameOf(who) === "A teammate") return "A teammate";
    const name = nameOf(who).split("@")[0].split(/[\s._-]+/)[0] ?? who;
    return name ? name[0].toUpperCase() + name.slice(1) : who;
  };
  const authorName = teammate ? (teammate.author ? firstName(teammate.author) : "the author") : "you";
  const approver = teammate ? (authorName === "You" || authorName === "A teammate" ? "the author" : authorName) : undefined;
  const requestStatus = requestState === "pending" ? "Change request waiting to send." : `Change request sent to ${approver}.`;
  const activeRequestDraftMessage = `${requestStatus} Your new draft is kept.`;
  const gateWhy = [...(gate?.waiting_on ?? []), ...(gate?.reviewers ?? []).flatMap((r) => r.changes_by ?? [])].reduce((text, who) => text.split(who).join(nameOf(who)), planReviewMessage(gate?.reason ?? ""));
  // Everyone the author chose has signed and only org rules are left.
  const unsigned = (gate?.reviewers ?? []).filter((r) => r.required && r.status !== "signed_off" && r.status !== "waived");
  const policyHeld = gate?.state === "waiting" && unsigned.length > 0 && unsigned.every((r) => !r.sub);
  const collapse = (to: boolean) => {
    setCollapsed(to);
    try {
      localStorage.setItem(REVIEW_COLLAPSED_KEY, to ? "1" : "0");
    } catch {
      // Not kept (storage is off or full): the column still collapses for now.
    }
  };

  // The doc's order: the overview, each section under its number, then each decision under its own.
  const numbers = new Map(plan.sections.map((s, i): [string, number] => [s.id, i + 1]));
  const figures = new Map(plan.sections.filter((s) => s.kind === "mermaid" || s.kind === "svg").map((s, i): [string, number] => [s.id, i + 1]));
  const textPlan: Plan = shownTexts ? {
    ...plan, lede: shownTexts.get(LEDE) ?? plan.lede,
    sections: plan.sections.map((s) => (s.kind === "mermaid" || s.kind === "svg" ? s : { ...s, markdown: shownTexts.get(s.id) ?? s.markdown })),
  } : plan;
  const bodyOf = (section: string) => (section === LEDE ? textPlan.lede : textPlan.sections.find((s) => s.id === section)?.markdown) ?? "";
  // What an anchor is on, as text: a draft is stale once this differs from what it was begun on.
  const decisionSource = (id: string) => {
    const d = plan.decisions.find((x) => x.id === id);
    return d ? JSON.stringify([d.title, d.mine, d.challenge, d.options]) : "";
  };
  const sourceOf = (a: PlanAnchor): string => {
    if (a.kind === "decision") return decisionSource(a.decision);
    if (a.kind === "section" && a.section.startsWith("decision:")) return decisionSource(a.section.slice(9));
    if (a.kind === "section" && a.section === "ask") return plan.ask ?? "";
    if (a.kind === "section" && a.section === "split") return JSON.stringify(plan.split.map((w) => [w.id, w.title, w.files, w.after, w.test]));
    return `${bodyOf(a.section)}\n${plan.sections.find((s) => s.id === a.section)?.caption ?? ""}`;
  };
  const anchorOf = (d: Draft): PlanAnchor => (d.kind === "suggest" ? { kind: "text", section: d.section, start: d.start, quote: d.before } : d.anchor);
  const draftStale = !!drafting && sourceOf(anchorOf(drafting.draft)) !== drafting.source;
  const editStale = !!editing && bodyOf(editing.section) !== editing.source;

  // A decision is settled for an open plan once it has a pick. On the author's plan the
  // supervisor's recommendation starts picked, and approving takes it as theirs unless they change
  // it; a teammate's vote is only the one they make. A pick is saved as it is made (`confirmed`),
  // so one made before the doc was last closed still counts; `picks` holds a pick on its way there.
  const drafted = (d: PlanDecisionDTO) => validOption(d, picks[d.id]) ?? validOption(d, d.confirmed);
  const authorPick = (d: PlanDecisionDTO) => authorChoice(d, teammate?.author);
  const preselected = (d: PlanDecisionDTO) => (teammate ? undefined : validOption(d, d.mine));
  const chosen = (d: PlanDecisionDTO) => open
    ? (canPick ? drafted(d) ?? preselected(d) : authorPick(d)) ?? null
    : plan.verdict?.picks?.[d.id] ?? d.confirmed ?? d.mine ?? null;
  const settledChoice = (d: PlanDecisionDTO) => (open ? authorPick(d) : undefined) ?? chosen(d);
  const settled = (d: PlanDecisionDTO) => !open || !!settledChoice(d);
  // The doc's reading order: a planning doc shows each decision inside its section.
  const inOrder = () => {
    if (!designDoc) return plan.decisions;
    const parts = spineParts(plan.sections);
    return decisionsInOrder(parts, placeDecisions(parts, plan.decisions));
  };
  const unpicked = canPick ? inOrder().filter((d) => !settled(d)) : [];
  const next = unpicked[0];
  const decided = plan.decisions.filter(settled).length;
  const todo: TodoItem[] = plan.decisions.map((d) => {
    const label = settled(d) ? d.options.find((o) => o.id === settledChoice(d))?.label : undefined;
    return { id: d.id, title: d.title, state: settled(d) ? "done" : d === next ? "current" : "todo", pick: label && shortName(label) !== label ? shortName(label) : undefined };
  });
  const openThreads = threads.filter((t) => t.status === "open");
  const suggestions = openThreads.filter((t) => t.kind === "suggestion").length;
  // A diagram's open comments, and those pinned to a node or a point of it, as markers.
  const diagramThreads = (section: string) => openThreads.filter((t) => t.anchor.kind === "diagram" && t.anchor.section === section && t.anchor.state !== "detached");
  const pinsOf = (section: string): DiagramPin[] => diagramThreads(section).flatMap(({ id, anchor: a }) => (a.node || a.point
    ? [{ id, node: a.node ?? undefined, point: a.point ?? undefined, removed: a.removed, changed: a.changed }] : []));
  // The thread lit beside the doc: the hovered pin's, else the one followed.
  const activeThread = hoveredPin ?? (followed ? Number(followed.thread) : null);

  // What a thread is on, as its card says it.
  const decisionName = (id: string | null | undefined) => `Decision · ${plan.decisions.find((d) => d.id === id)?.title ?? id}`;
  const partName = (section: string) => (section === "ask" ? "The brief" : section === LEDE ? "Overview" : section === "split" ? "The split"
    : section.startsWith("decision:") ? decisionName(section.slice(9)) : `§${numbers.get(section) ?? "?"} ${plan.sections.find((s) => s.id === section)?.title ?? section}`);
  // A thread's place in plain words: "§1 Summary", "Decision · Where cloud workers run", "Figure 1".
  const where = (t: PlanThreadDTO) => {
    const a = t.anchor;
    if (a.kind === "decision") return decisionName(a.decision);
    if (a.kind === "diagram") return `Figure ${figures.get(a.section ?? "") ?? "?"}`;
    return partName(a.section ?? "");
  };

  // The ranges drawn into a section's text: open comments' anchors with their numbers, open
  // suggestions' changes, and what is being written right now (the text commented on, or a
  // suggestion's change, tracked as it is typed).
  const marksOf = (section: string): Mark[] => {
    const out: Mark[] = [];
    const body = bodyOf(section);
    for (const t of openThreads) {
      const a = t.anchor;
      if (a.kind !== "text" || a.section !== section || a.state === "detached" || a.start == null || a.end == null) continue;
      // The engine's offsets count code points; the text on screen, UTF-16 units.
      const lit = followed?.thread === String(t.id);
      // The planning doc's notes sit beside their words, so the words carry no number and no colour.
      const range = designDoc ? { start: toUnits(body, a.start), end: toUnits(body, a.end), thread: t.id, lit, quiet: true }
        : { start: toUnits(body, a.start), end: toUnits(body, a.end), thread: t.id, ref: t.id, lit };
      // On the live or frozen text a range is only drawn where its words still are.
      if (shownTexts?.has(section) && a.quote != null && body.slice(range.start, range.end) !== a.quote) continue;
      out.push(t.kind === "suggestion" ? { ...range, kind: "del", ins: t.after ?? "" } : { ...range, kind: "anchor" });
    }
    // A suggestion is typed on the page in its own editor; a comment's words are lit while it is written.
    const on = draft && draft.kind !== "suggest" && !draftStale ? anchorOf(draft) : null;
    if (on?.kind === "text" && on.section === section) out.push({ start: on.start, end: on.start + on.quote.length, kind: "sel" });
    return out;
  };

  /* One write to the doc, and only one at a time: the engine answers with the plan as it is now.
     `work` answers null for a reply it drops (one for a plan or revision this reader has moved on
     from): nothing is placed, nothing is said, and the plan is read again. */
  /* `still`: whether this write still applies to the doc as an earlier write left it (its thread
     still open), checked when it had to wait for one. */
  const send = async (work: () => Promise<Plan | null>, refused?: (e: unknown) => void, still?: (now: Plan) => boolean): Promise<Plan | null> => {
    // Another write is still out (a reply sent with Enter while a comment is on its way): this one
    // goes once it is back, in order, instead of being dropped without a word. That write may have
    // changed what this one was written against: then it isn't sent, and what was written stays.
    let waited = false;
    while (!writes.begin()) {
      if (!writes.settled) {
        if (alive.current) setError("Another change is still being sent. What you wrote is kept: send it once that one is done.");
        return null;
      }
      waited = true;
      // The doc as that write left it: none once access to it was lost.
      const now = await writes.settled();
      if (!alive.current) return null;
      if (!now || !stillApplies(plan, now) || !(still ? still(now) : keepsRights(plan, now))) {
        // Said until the person next sends something: a later queued write doesn't clear it.
        keptError.current = "The plan changed while an earlier change was being sent. What you wrote is kept: check it and send it again.";
        setError(keptError.current);
        return null;
      }
    }
    // A write the person just asked for clears what earlier ones said; a queued one keeps it.
    if (!waited) keptError.current = null;
    setBusy(true);
    setError(keptError.current);
    setNet(null);
    // The footer control this write came from, if any (a card's or thread's write has none).
    const control = failedControl.current;
    failedControl.current = null;
    setAgainName(null);
    setReadBack(null);
    try {
      const result = await work();
      if (result === null) {
        writes.end(null);
        return null;
      }
      const now = planAfterWrite(plan, result, teammate?.me);
      if (!now && alive.current) setError("Couldn't confirm this was sent from the account on screen. What you wrote is kept: check the plan before sending it again.");
      writes.end(now);
      return now;
    } catch (e) {
      writes.end(null, (ok) => { if (alive.current) setReadBack(ok); });
      refused?.(e);
      if (alive.current) { setError(refusal(e)); setNet(libraryNetwork(e)); setAgainName(control); }
      return null;
    } finally {
      if (alive.current) setBusy(false);
    }
  };
  const write = async (work: () => Promise<Plan>, still?: (now: Plan) => boolean) => (await send(work, undefined, still)) !== null;
  // A reply needs only its thread open and, on a teammate's plan, comments granted (no word is no).
  const threadOpen = (thread: number) => (now: Plan) => (!teammate || (now as { can_comment?: boolean }).can_comment === true)
    && (now.threads?.some((t) => t.id === thread && t.status === "open") ?? false);
  // After every render: the control to go through, only once the plan has been read back since the
  // failure (the write may have landed) and only while that control is on screen and enabled. An
  // action confirmed in a menu (Cancel planning) goes through the menu: Try again
  // opens it, and the person confirms there.
  useEffect(() => {
    const root = verdict.current?.closest("[data-testid=\"plan-reader\"]") ?? verdict.current;
    const found = againName && net && readBack ? root?.querySelector<HTMLButtonElement>(`[data-again-menu="${againName}"]`)
      ?? root?.querySelector<HTMLButtonElement>(`[data-again="${againName}"]`) : null;
    const usable = found && !found.disabled ? found : null;
    setAgainControl((old) => (old === usable ? old : usable));
  });
  const goAgain = (control: HTMLButtonElement) => {
    if (!control.isConnected || control.disabled) return;
    if (control.dataset.againMenu && control.getAttribute("aria-expanded") === "true") return;   // already open
    control.click();
  };
  const footerNotes = (span: string) => <>
    {slow && (teammate ? <SlowConnectionNote className={`m-0 ${span} text-xs text-ink-3`} />
      : <p role="status" className={`m-0 ${span} text-xs text-ink-3`}>Sending…</p>)}
    {error && net && <LibraryNetworkNote state={net} className={`m-0 flex ${span} items-center gap-2 text-xs text-ink-2`}
      hint="It couldn't be confirmed, so it may or may not have gone through. What you wrote is kept: check the plan before sending it again."
      buttonClassName={`${quiet} px-2 text-xs`}
      onTryAgain={busy ? undefined
        // The plan couldn't be read back yet: Try again reads it, and sends nothing.
        : readBack === false && writes.readAgain ? () => { setReadBack(null); writes.readAgain!(); }
        : againControl ? () => goAgain(againControl) : undefined} />}
  </>;
  // Own answers on a decision card (brindle/plan_answers.py). Adding one picks it and removing one
  // drops its pick, so the engine's `confirmed` speaks for the card from then on.
  const ownAnswers = (decision: string): OwnAnswers | undefined => {
    const own = source.answers;
    if (!own || historical || !canComment) return undefined;
    const repick = async (work: () => Promise<Plan>) => {
      const saved = await write(work);
      if (saved && alive.current) setPicks((p) => Object.fromEntries(Object.entries(p).filter(([k]) => k !== decision)));
      return saved;
    };
    return {
      add: (text) => repick(() => own.add(plan.rev, decision, text)),
      edit: (answer, text) => write(() => own.edit(plan.rev, answer, text)),
      remove: (answer) => repick(() => own.remove(plan.rev, answer)),
    };
  };
  const actions: ThreadActions = {
    // A reply that explicitly asks @brindle goes to the person's supervisor when this reader can route it.
    reply: (thread, draft) => {
      const text = draft.text.trim();
      const question = replyQuestions && mentionsBrindle(draft.text, draft.picked);
      const payload = JSON.stringify([plan.id, thread, text, question]);
      return write(() => submitDraft(draft.identity, payload, (id) => source.reply(plan.rev, thread, text, question, id)), threadOpen(thread));
    },
    resolve: (thread, resolved) => write(() => source.resolve(plan.rev, thread, resolved)),
    accept: (thread) => (client ? write(() => client.acceptPlanSuggestion(plan.id, thread, plan.rev)) : Promise.resolve(false)),
    reject: (thread) => (client ? write(() => client.rejectPlanSuggestion(plan.id, thread)) : Promise.resolve(false)),
  };

  // A highlight in the doc: where it is in its section's own text, and where to offer the bar.
  const pick = () => {
    const root = doc.current;
    const selection = window.getSelection();
    if (!root || !selection || selection.rangeCount === 0 || selection.isCollapsed || (!canComment && !canSuggest)) return setPicked(null);
    const range = selection.getRangeAt(0);
    const host = root.getBoundingClientRect();
    const rect = Array.from(range.getClientRects?.() ?? []).find(r => r.bottom > host.top && r.top <= host.bottom);
    // Leave room for the bar above the line, or put it below at the top of the scroll pane.
    const barSpace = 40;
    const below = !rect || rect.top - host.top < barSpace;
    const lineBottom = (rect?.bottom ?? host.top) - host.top;
    const at = {
      x: root.scrollLeft + Math.max(8, Math.min((rect?.left ?? host.left) - host.left, root.clientWidth - 320)),
      y: root.scrollTop + (below ? Math.min(lineBottom + 6, Math.max(0, host.height - barSpace)) : rect.top - host.top),
      below,
    };
    const text = selectedRange(root, selection);
    if (text) {
      const source = bodyOf(text.section);
      const quote = source.slice(text.start, text.end);
      return setPicked(quote.trim() ? { ...at, kind: "text", section: text.section, start: text.start, quote, source } : null);
    }
    const node = range.commonAncestorContainer;
    const figure = (node instanceof Element ? node : node.parentElement)?.closest<HTMLElement>("[data-diagram]");
    setPicked(figure?.dataset.diagram ? { ...at, kind: "diagram", section: figure.dataset.diagram } : null);
  };
  // Carry over the text and picks of a comment when it moves to a drawing.
  const begin = (next: Draft, previous?: { text: string; pickedMentions?: PickedMention[] } | null) => {
    // Moving a note to a figure carries its text. Request changes submits a written note first.
    const unsentEdit = draftChange && (draftChange.before || draftChange.after);
    const submitted = next.kind === "comment" && next.rail && drafting?.text.trim();
    if (!previous && !submitted && (drafting?.text.trim() || unsentEdit)) {
      setPicked(null);
      setError("Send or cancel your current note before starting another.");
      return;
    }
    // A comment written on the page opens in the margin: a hidden margin comes back for it.
    // The text re-wraps as it narrows, so the draft is brought into view once the margin has placed it.
    if (marginHidden && !(next.kind === "comment" && next.rail)) {
      setCommentsHidden(false);
      setRevealDraft(true);
    }
    setDrafting({ draft: next, source: sourceOf(anchorOf(next)), text: previous?.text ?? "", pickedMentions: previous?.pickedMentions,
      replacement: next.kind === "suggest" ? bodyOf(next.section) : null });
    setPicked(null);
    setTab("comments");
    window.getSelection()?.removeAllRanges();
  };
  // Suggesting is typed on the page: the section opens in its suggestion editor, with the
  // highlighted words (or a caret) selected, and Suggesting is the mode while it is.
  const suggestAt = (section: string, start: number, quote: string) => {
    if (chrome && mode !== "suggesting" && chrome.allowed("suggesting")) chrome.onMode("suggesting");
    begin({ kind: "suggest", section, start, before: quote, where: partName(section) });
  };
  const offer = (kind: "comment" | "suggest") => {
    if (!picked) return;
    // The comment margin and inline suggestion editor live on the rendered page.
    if (raw) setRaw(false);
    if (picked.kind === "diagram") return commentOnDiagram({ kind: "diagram", section: picked.section });
    const { section, start, quote } = picked;
    if (kind === "suggest") return suggestAt(section, start, quote);
    begin({ kind: "comment", anchor: { kind: "text", section, start, quote }, where: partName(section) });
  };
  // "Create work item": an item that quotes the highlighted passage and names its section.
  const createFromPassage = () => {
    if (!picked || picked.kind !== "text" || !work) return;
    const { section, quote } = picked;
    setPicked(null);
    if (collapsed) collapse(false);
    setTab("tasks");
    void work.create({ kind: "passage", section, quote });
  };
  const comment = (anchor: PlanAnchor, on: string) => begin({ kind: "comment", anchor, where: on });
  const commentOnDiagram = (anchor: Extract<PlanAnchor, { kind: "diagram" }>) =>
    begin({ kind: "comment", anchor, where: `Figure ${figures.get(anchor.section) ?? "?"}` }, draft?.kind === "comment" ? drafting : undefined);
  const draftText = drafting?.replacement ?? null;
  const setDraftText = (replacement: string) => { if (drafting) setDrafting({ ...drafting, replacement }); };
  const setDraftReason = (text: string, pickedMentions?: PickedMention[]) => {
    if (drafting) setDrafting({ ...drafting, text, pickedMentions });
  };
  // What the suggestion being typed changes: one replaced range of its section (start in code points).
  const draftChange = draft?.kind === "suggest" && draftText !== null ? changeBetween(bodyOf(draft.section), draftText) : null;
  // A suggestion is typed only in Suggesting, on text that isn't locked; a locked version takes none.
  const suggestOpen = mode === "suggesting" && !locked;
  const suggestionReady = !locked && !!draftChange && (!!draftChange.before || !!draftChange.after);
  // The draft's offsets are the screen's (UTF-16); the engine is sent code points. A draft whose
  // text changed under it (a newer revision) isn't sent: its range no longer says what was meant.
  const saveDraft = async (onSubmission: (id: string) => void) => {
    if (!drafting || !draft) return false;
    const text = drafting.text.trim();
    // A past revision on screen takes no writes: the draft waits for the latest. Either way the
    // draft stays, and the person is told why it didn't go.
    if (historical || draftStale) {
      setError(historical ? "This is an earlier revision. What you wrote is kept: go back to the latest to send it."
        : "This part of the plan changed in a newer revision. What you wrote is kept: start again on the new text.");
      return false;
    }
    if (draft.kind === "suggest" && draftChange && (draftChange.before || draftChange.after)) {
      if (!suggestionReady) return false;
      return send(() => source.suggest(plan.rev, { section: draft.section, ...draftChange }, text));
    }
    if (!text) return false;
    const on = anchorOf(draft);
    const start = on.kind === "text" ? toPoints(bodyOf(on.section), on.start) : 0;
    const rail = draft.kind === "comment" && draft.rail;
    if (rail) {
      const request = source.requestChanges;
      if (!request || ownRequestActive) {
        setError(ownRequestActive ? activeRequestDraftMessage : "Changes can't be requested from here. What you wrote is kept.");
        return false;
      }
      const payload = JSON.stringify([plan.id, requestRevision, on, text]);
      return reviewSend(() => submitDraft(draft, payload, (id) => request(requestRevision, on, text, id)));
    }
    // A comment that says @brindle is a question for the supervisor (old drafts may say "ask").
    const question = canAskBrindle && (mentionsBrindle(drafting.text, drafting.pickedMentions) || (draft.kind as string) === "ask");
    const anchor = on.kind === "text" ? { ...on, start } : on;
    // draftStale already checks the source. A revision elsewhere is still the same submission.
    const payload = JSON.stringify([plan.id, anchor, text, question]);
    return send(() => submitDraft(draft, payload, (id) => {
      onSubmission(id);
      return source.comment(plan.rev, anchor, text, question, id);
    }));
  };
  // Only continue to a verdict if the draft wasn't edited or cancelled during the save.
  const sendDraft = async (onUnsent?: (id: string) => void) => {
    let submissionId: string | undefined;
    const saved = await saveDraft(id => { submissionId = id; });
    if (!saved) return null;
    const cleared = clearDraft();
    // A queued draft belongs to the outbox now. Its delivery status stays visible, but
    // it must arrive before requesting changes. A successful save can replay a thread already on screen.
    if (teammate && !(draft?.kind === "comment" && draft.rail)) {
      const receipt = saved.outbox?.find(item => item.client_id === submissionId);
      if (receipt && receipt.state !== "sent") {
        onUnsent?.(receipt.client_id);
        return null;
      }
    }
    return cleared ? saved : null;
  };

  // A section's box, saved: only what changed between the text it was opened on and the box is
  // sent. If that text has changed since (a newer revision), nothing is: the box's draft was
  // written against the older text and would put it back.
  const saveEdit = async () => {
    if (!editing || editStale) return;
    const change: PlanChange = { section: editing.section, ...changeBetween(editing.source, editing.text) };
    const sent = mode === "editing" && client ? () => client.editPlan(plan.id, plan.rev, change) : () => source.suggest(plan.rev, change);
    if ((await write(sent)) && alive.current) setEditing(null);
  };

  // Following a thread to its place in the doc, and an underlined anchor to its thread.
  const showThread = (t: PlanThreadDTO) => {
    setFollowed({ thread: String(t.id) });
    const a = t.anchor;
    const root = doc.current;
    show(root?.querySelector(`[data-threads~="${t.id}"]`) ?? document.getElementById(a.kind === "decision" ? `plan-decision-${a.decision}` : `plan-${a.section?.replace(/^decision:/, "decision-") ?? "ask"}`), "center");
  };
  const followAnchor = (e: MouseEvent) => {
    const at = (e.target as HTMLElement).closest<HTMLElement>("[data-thread],[data-ref]");
    const thread = at?.dataset.thread ?? at?.dataset.ref;
    if (!thread || (collapsed && !designDoc)) return;
    // Underlined words clicked while the margin is hidden bring it back, at their thread.
    if (marginHidden && at) {
      const pane = doc.current?.getBoundingClientRect().top ?? 0;
      holdAt.current = { el: at, top: at.getBoundingClientRect().top - pane };
      setCommentsHidden(false);
    }
    setTab("comments");
    setFollowed({ thread });
  };
  useLayoutEffect(() => {
    const held = holdAt.current;
    const pane = doc.current;
    holdAt.current = null;
    if (!held || !pane || !held.el.isConnected) return;
    pane.scrollTop += held.el.getBoundingClientRect().top - pane.getBoundingClientRect().top - held.top;
  }, [commentsHidden]);
  useEffect(() => {
    if (followed) show(document.querySelector(`[data-testid="thread-${followed.thread}"]`), "nearest");
  }, [followed]);
  const jump = (decision: string) => show(document.getElementById(`plan-decision-${decision}`));
  // A pick is saved as it is made (the author's on this machine, and through the Library to
  // everyone on a shared plan; a teammate's is their vote there), so closing the doc before
  // Approve loses nothing. Each pick is its own write, sent at once, and one at a time: while one
  // is out the cards take no pick, so no pick ever waits on this screen to be sent. The author's
  // shows at once (and goes back to what was there if it isn't saved); a teammate's counts as
  // decided only once the Library has it.
  const pickOption = async (decision: string, option: string) => {
    if (!canPick || historical || busy) return;
    const before = picks[decision];
    if (!teammate) setPicks((p) => ({ ...p, [decision]: option }));
    const saved = await write(() => source.vote(plan.rev, decision, option));
    if (!alive.current) return;
    if (saved) setPicks((p) => ({ ...p, [decision]: option }));
    else if (!teammate) setPicks((p) => (p[decision] === option ? { ...p, [decision]: before } : p));
  };

  // A verdict carries the person's unsent threads and replies, edits since the last proposal,
  // and any picks that differ from the supervisor's.
  const revisions = plan.revisions ?? [];
  const proposals = revisions.filter((r) => r.author === "supervisor");
  const feedback = threads.filter((t) => !t.question);
  const lastProposal = Math.max(0, ...proposals.map((r) => r.rev));
  const followUp = plan.state === "redirected" && !teammate && builds && !historical;
  // Its session ended: Send back continues that session, or starts one, with the whole verdict.
  const ended = plan.state === "closed" && plan.rev > 0 && !teammate && builds && !historical;
  const feedbackAuthor = (author: string) => author === "person" || (followUp && author.startsWith("teammate:"));
  const unsentThreads = feedback.filter((t) => feedbackAuthor(t.author) && t.status === "open" && !t.sent);
  // A reply that asked brindle went to it at once, as a question thread does: Send back never
  // carries it (one brindle couldn't take gets a note in its thread to ask again).
  const unsentReplies = feedback.flatMap((t) => t.status === "resolved" ? [] : t.replies ?? [])
    .filter((r) => feedbackAuthor(r.author) && !r.sent && !r.question && (!followUp || r.failed_question_id == null));
  const edits = revisions.filter((r) => r.author === "person" && r.rev > lastProposal);
  const changedPicks = plan.decisions.filter((d) => (drafted(d) ?? d.confirmed ?? d.mine) !== d.mine);
  const feedbackCount = unsentThreads.length + unsentReplies.length + (followUp ? 0 : edits.length + changedPicks.length);
  const typedComment = draft?.kind === "comment" && drafting?.text.trim() ? drafting : null;
  // A reply still in its box counts too (a box shows only on an open thread).
  const draftScope = usePlanDraftScope();
  const replyThreads = feedback.filter((t) => t.status === "open").map((t) => t.id);
  const typedReply = useSyncExternalStore(subscribePlanDrafts, () => typedReplies(draftScope, replyThreads)
    .some(({ draft }) => !(canAskBrindle && mentionsBrindle(draft.text, draft.picked))));
  // A stopped session may never have acted on what it was sent: Send back restarts it, with or without more.
  const sessionStopped = useSyncExternalStore(store?.subscribe ?? noSubscribe, () => !!store?.getState().workspaces
    .some((ws) => ws.agents?.some((a) => a.id === plan.session && (a.status === "paused" || a.status === "failed"))));
  const nothingNew = followUp && !sessionStopped && !feedbackCount && !typedReply && (!typedComment ||
    (canAskBrindle && mentionsBrindle(typedComment.text, typedComment.pickedMentions)));
  const drafts = Object.fromEntries(plan.decisions.flatMap((d) => (drafted(d) ? [[d.id, drafted(d)!]] : [])));
  // Something the person wrote that brindle hasn't had (a comment, reply or suggested edit): Send
  // back is the action until it is sent or resolved, so building never drops it. (While a write is
  // out nothing can be pressed, and a reply being sent is still in its box.)
  const unsent = !teammate && (unsentThreads.length + unsentReplies.length > 0 || (typedReply && !busy)
    || !!(typedComment && !(canAskBrindle && mentionsBrindle(typedComment.text, typedComment.pickedMentions)))
    || (draft?.kind === "suggest" && suggestionReady)
    || !!receivedPlan.outbox?.some((item) => (item.tail === "/comments" || item.tail === "/suggestions") && item.body.thread_item === undefined
      && !item.body.question && (item.state === "waiting" || item.state === "sending" || item.state === "waiting_on_text")));
  /* Send back: the person's picks and threads go to the supervisor, who writes the next revision.
     Approving and building are their own steps (runStep, approveAndBuild). */
  const latestVersion = latestVersionNumber(receivedPlan);
  const sendBackOn = JSON.stringify([plan.id, plan.rev, latestVersion, reviewVersion, frozen?.id, open, followUp, ended, builds, !!historical]);
  const sendBackNow = useRef(sendBackOn);
  sendBackNow.current = sendBackOn;
  const sendBackVerdict = async () => {
    if (historical || readOnly || !client?.decidePlan || (!open && !followUp && !ended) || nothingNew || busy) return;
    // The verdict collects posted threads. Finish the open comment first, only on this version.
    if (typedComment &&
        (!(await sendDraft()) || !alive.current || sendBackNow.current !== sendBackOn)) return;
    // So do the replies still in their boxes, or the verdict would leave them behind.
    for (const { thread } of typedReplies(draftScope, replyThreads)) {
      // Read each box again: while an earlier reply was sending, this one may have been cleared or rewritten.
      const [typed] = typedReplies(draftScope, [thread]);
      if (!typed) continue;
      if (!(await actions.reply(thread, typed.draft)) || !alive.current || sendBackNow.current !== sendBackOn
          || !clearSentReply(draftScope, thread, typed.draft)) return;
    }
    failedControl.current = "changes";
    setSending("changes");
    const version = reviewVersion;
    const shown = { rev: plan.rev, on_screen_version: latestVersion };
    const now = await send(async () => {
      // An approved or shipped version takes no verdict: what was written goes back on a new draft of it.
      const redraft = !followUp && !ended && (receivedPlan.phase === "approved" || receivedPlan.phase === "shipped") && !!client.startPlanDraft;
      const rev = redraft ? (await client.startPlanDraft!(plan.id, shown)).plan.rev : plan.rev;
      return client.decidePlan!(plan.id, {
        rev, approved: false, comments: [], note: "",
        ...(followUp ? { follow_up: true, picks: {} }
          : { picks: drafts, on_screen_version: shown.on_screen_version, ...(version === undefined || redraft ? {} : { version }) }),
      });
    });
    if (!alive.current) return;
    setSending(null);
    if (now) setPicks({});
  };
  /* A step of the plan's versions, one press each. The plan and revision on screen when it was
     pressed are kept: its reply names the plan and revision it answers, and one that no longer
     matches what is on screen (another plan, or a revision read in meanwhile) is dropped. */
  const runStep = async (step: Step, call: () => Promise<PlanVersionAction>) => {
    if (historical || readOnly) return false;
    const started = receivedPlan;
    failedControl.current = step;
    setSending(step);
    const done = await send(async () => {
      const reply = await call();
      const now = planNow.current;
      if (step === "withdraw-ask" && (now.phase !== started.phase || latestVersionNumber(now) !== latestVersionNumber(started))) return null;
      return reply.plan_id === started.id && reply.plan.id === started.id && now.id === started.id && now.rev === started.rev ? reply.plan : null;
    });
    if (alive.current) setSending(null);
    return !!done;
  };
  const askForApproval = client?.askPlanApproval && (() => runStep("ask", () => client.askPlanApproval!(receivedPlan.id, receivedPlan.rev)));
  const withdrawAsk = client?.withdrawPlanAsk && latestVersion != null && (() => runStep("withdraw-ask", () => client.withdrawPlanAsk!(receivedPlan.id, latestVersion)));
  // The preselected recommendations become the person's picks as they approve.
  const pickRecommended = async (rev: number) => {
    for (const d of plan.decisions) {
      const mine = preselected(d);
      if (mine && !drafted(d)) await source.vote(rev, d.id, mine);
    }
  };
  const approveVersion = client?.approvePlanVersion && latestVersion != null && (() => runStep("approve", async () => {
    await pickRecommended(plan.rev);
    return client.approvePlanVersion!(receivedPlan.id, latestVersion);
  }));
  // Nobody else to wait for: one press asks, approves and builds (POST /decide).
  const approveAndBuild = async () => {
    if (historical || readOnly || !client?.decidePlan) return;
    failedControl.current = "approve-build";
    setSending("approve-build");
    const version = reviewVersion;
    const picked = Object.fromEntries(plan.decisions.flatMap((d) => { const option = chosen(d); return option ? [[d.id, option]] : []; }));
    const now = await send(() => client.decidePlan!(plan.id, {
      rev: plan.rev, approved: true, comments: [], note: "", picks: picked,
      on_screen_version: latestVersion, ...(version === undefined ? {} : { version }),
    }));
    if (!alive.current) return;
    setSending(null);
    if (now) setPicks({});
  };
  const buildVersion = client?.buildPlanVersion && latestVersion != null && (() => runStep("build", () => client.buildPlanVersion!(receivedPlan.id, latestVersion)));
  const startDraft = client?.startPlanDraft && (() => { setDraftKeptThere(null); return runStep("draft", () => client.startPlanDraft!(receivedPlan.id)); });
  const discardDraft = client?.discardPlanDraft && (() => runStep("discard", async () => {
    const reply = await client.discardPlanDraft!(receivedPlan.id);
    // An older Library can't take its live draft back: say the discard was made here only.
    if (alive.current) setDraftKeptThere(reply.library_draft_kept ? reply.plan_id : null);
    return reply;
  }));
  /* Close the plan without approving it: nothing is built or sent to the Library, and the tasks it held wait for the supervisor. */
  const cancelPlanning = async () => {
    if (historical || readOnly || !client || !client.cancelPlan) return;
    failedControl.current = "cancel";
    setSending("cancel");
    const now = await send(() => client.cancelPlan!(plan.id, plan.rev));
    if (now) setMore(null);
    if (alive.current) setSending(null);
  };
  /* The plan becomes a personal doc, then the person's sign-off starts the build. */
  /* Built only when the personal doc it becomes reads as the text on screen (the live draft's, or a
     frozen version's). If it doesn't, nothing is built: the personal revision is shown, said so, for
     the person to read and Build. */
  const stopSharing = async () => {
    if (historical) return;
    failedControl.current = "stop";
    const read = shownTexts;
    setSending("approve");
    const now = await send(() => sharing!.stopSharingPlan!(plan.id, plan.rev));
    if (now && read && [...read].some(([id, text]) => (id === LEDE ? now.lede : now.sections.find((s) => s.id === id)?.markdown) !== text)) {
      if (alive.current) { setSending(null); setPersonalDiffers(true); }
      return;
    }
    // A personal plan's steps, each recorded on its own: ask for approval of the draft, approve that
    // version, then build it. Each goes on only from the plan its step's reply left on screen.
    let p: Plan | null = now;
    const take = async (call: ((at: Plan) => Promise<PlanVersionAction>) | false | undefined) => {
      const at = p;
      if (!at || !call) { p = null; return; }
      p = await send(async () => {
        const reply = await call(at);
        return reply.plan_id === at.id && planNow.current.id === at.id ? reply.plan : null;
      });
    };
    if (p && ["draft", "paused"].includes(p.phase ?? "draft")) await take(client?.askPlanApproval && ((at) => client.askPlanApproval!(at.id, at.rev)));
    if (p?.phase === "asking") await take(client?.approvePlanVersion && (async (at) => {
      await pickRecommended(at.rev);
      return client.approvePlanVersion!(at.id, latestVersionNumber(at) ?? 0);
    }));
    if (p?.phase === "approved" && !p.version?.as_built) await take(client?.buildPlanVersion && ((at) => client.buildPlanVersion!(at.id, latestVersionNumber(at) ?? 0)));
    if (alive.current) setSending(null);
  };
  const signOff = async () => {
    if (historical || busy || !source.signOff || reviewBlocked) return;
    failedControl.current = "signoff";
    setSending("approve");
    if (await write(() => source.signOff!(plan.rev, reviewVersion)) && frozen) setRefreshes(n => n + 1);
    if (alive.current) setSending(null);
  };
  // A write that may change the review (the Share panel's sign-off) asks for the frozen version again.
  const reviewSend = async (work: () => Promise<Plan>) => {
    if (historical) return null;
    const done = await send(work);
    if (done && frozen) setRefreshes((n) => n + 1);
    return done;
  };
  const reviewWrite = async (work: () => Promise<Plan>) => !!(await reviewSend(work));
  const signers = (gate?.reviewers ?? []).filter((r) => r.sub);
  const iAmUnsigned = signers.some((r) => (r.you || (!!teammate?.me && r.sub === teammate.me)) && r.required && r.status !== "signed_off");
  const unsignedOthers = unsigned.filter((r) => !(r.you || (!!teammate?.me && r.sub === teammate.me)));
  // A version updated to match the code: nothing on it is being built or waits for approval.
  const updated = !teammate && !!receivedPlan.version?.as_built && ["approved", "building", "shipped"].includes(receivedPlan.phase ?? "draft");
  const nothingToBuild = "There is nothing to build: the code already does this.";
  // The next step in words, not a run of counts.
  const summary = [
    plan.decisions.length - decided > 0 && `${plural(plan.decisions.length - decided, "decision")} left.`,
    gate && useLiveReview && !frozen && !updated && plan.state === "open" && (teammate ? `You can approve once ${authorName} asks for approval.` : "Ask for approval when the draft is ready."),
    gate && frozen && iAmUnsigned && unsignedOthers.length === 0 && `You are the last required reviewer.${teammate ? ` ${authorName} can start the build once you approve.` : ""}`,
    gate && frozen && unsignedOthers.length > 0 && `Waiting on ${unsignedOthers.map((r) => (r.sub ? firstName(r.sub) : r.name ?? "an org rule")).join(", ")}.`,
    gate && !useLiveReview && gate.required > 0 && `${gate.signed} of ${plural(gate.required, "required approval")}.`,
    suggestions > 0 && !teammate && `${plural(suggestions, "suggestion")} to accept.`,
    openThreads.length - suggestions > 0 && `${plural(openThreads.length - suggestions, "comment")} open.`,
    plan.queued > 0 && `${plural(plan.queued, "assigned task waits", "assigned tasks wait")} on this plan.`,
  ].filter(Boolean).slice(0, 2).join(" ");
  const reviewPrompt = reviewBlocked ? "Waiting for the author to ask for approval" : "Needs your approval";

  // A text section: its text with the threads' ranges drawn in, or, being edited, its text where
  // it reads (live) or its markdown in a box.
  const commentButton = (on: () => void, name = "Comment") => canComment && <button type="button" className={`${quiet} -my-0.5 text-xs`} onClick={on}>{name}</button>;
  // Editing opens a section where it reads; Suggesting is done on a highlight, as a tracked change.
  const editControl = (section: string, title: string) => mode === "editing" && editing?.section !== section && (
    <button type="button" className={`${quiet} -my-0.5 text-xs`} aria-label={`Edit ${title}`} disabled={!!editing} onClick={() => setEditing({ section, text: bodyOf(section), source: bodyOf(section) })}>
      Edit
    </button>
  );
  // A doc in team review, in Editing mode, is edited live with everyone writing in it: its text
  // is the daemon's live document (DocEditor), each change going out as it is typed.
  const live = mode === "editing" && liveText ? docLive : null;
  // What teammates see beside this person's caret and in the doc's presence.
  const myName = personName(teammate?.me ? nameOf(teammate.me) : me ? nameOf(me) : "Author");
  const liveEditor = (section: string, title: string, variant: "page" | "source") => live && (
    <div className="grid font-sans" data-testid="plan-live-box">
      <Suspense fallback={<p className="text-xs text-ink-3" role="status">Opening the live text…</p>}>
        <DocEditor client={live} visual={plan.id} section={section} name={myName} label={`Text of ${title}`} isAuthor={!!author} variant={variant} />
      </Suspense>
    </div>
  );
  const editBox = (title: string) => editing && (
    <div className="grid gap-2 font-sans" data-testid="plan-edit-box" data-stale={editStale || undefined}>
      <FormatTextarea className={`${field} w-full resize-y font-mono text-[12.5px] leading-[1.6]`} aria-label={`Text of ${title}`} autoFocus rows={Math.min(24, editing.text.split("\n").length + 2)}
        value={editing.text} onValue={(text) => setEditing({ ...editing, text })} />
      {editStale && <p role="alert" className="text-xs text-fail">This section changed in a newer revision, so this draft can't be saved over it. Copy what you need, cancel, and edit the new text.</p>}
      <div className="flex items-center gap-1.5">
        <LoadingButton className={`${button} text-xs`} busy={busy} disabled={busy || editStale || editing.text === editing.source} onClick={() => void saveEdit()}>
          Save
        </LoadingButton>
        <button type="button" className={`${quiet} text-xs`} onClick={() => setEditing(null)}>Cancel</button>
      </div>
    </div>
  );
  // Where a click lands in a section's text (its offset in the source), for a suggestion's caret.
  const caretIn = (section: string) => {
    const selection = window.getSelection();
    const node = selection?.anchorNode;
    const leaf = (node instanceof Element ? node : node?.parentElement)?.closest<HTMLElement>("[data-o]");
    return leaf ? Number(leaf.dataset.o) + (selection?.anchorOffset ?? 0) : bodyOf(section).length;
  };
  const opened = (section: string) => {
    if (window.getSelection()?.toString() || editing || draft) return;
    if (mode === "editing") setEditing({ section, text: bodyOf(section), source: bodyOf(section) });
    else if (mode === "suggesting" && canSuggest && plan.state !== "approved") suggestAt(section, caretIn(section), "");
  };
  const textBody = (section: string, title: string) => editing?.section === section ? (live ? liveEditor(section, title, "page") : editBox(title))
    : draft?.kind === "suggest" && draft.section === section && !draftStale && suggestOpen ? (
      <div className="grid font-sans" data-testid="plan-suggest-box">
        <Suspense fallback={<DocText body={bodyOf(section)} />}>
          <SuggestEditor key={`${drafting!.source}:${draft.start}`} source={bodyOf(section)} text={draftText ?? undefined} select={{ from: draft.start, to: draft.start + draft.before.length }}
            label={`Suggestion to ${title}`} onText={setDraftText} />
        </Suspense>
      </div>
    ) : draft?.kind === "suggest" && draft.section === section && !draftStale && draftChange ? (
      // Out of Suggesting (another mode, or the text locked for sign-off): the change, read only.
      <div data-section={section} className="grid gap-2.5" data-testid="plan-suggest-preview">
        <DocText body={bodyOf(section)} marks={[...marksOf(section), { start: toUnits(bodyOf(section), draftChange.start), end: toUnits(bodyOf(section), draftChange.start) + draftChange.before.length, kind: "del", ins: draftChange.after }]} />
      </div>
    ) : <SectionText section={section} body={bodyOf(section)} marks={marksOf(section)} layout={designDoc ? docLayout(section) : undefined} approver={approver}
      onOpen={mode === "viewing" ? undefined : opened} />;
  // A diagram in the doc: its pins as small markers, and a click opens it full-window.
  const followPin = (id: number) => { setFollowed({ thread: String(id) }); setTab("comments"); };
  const figureOf = (s: PlanSectionDTO, children?: ReactNode) => (
    <Diagram section={s} figure={figures.get(s.id) ?? 1} source={{ title: plan.title, rev: plan.rev }} pins={pinsOf(s.id)} onOpen={() => setViewing(s.id)}
      activePin={activeThread} onPinHover={setHoveredPin} onPinShow={followPin}>{children}</Diagram>
  );
  const section = (s: PlanSectionDTO): ReactNode => {
    const diagram = s.kind === "mermaid" || s.kind === "svg";
    const here = editing?.section === s.id;
    return (
      <section key={s.id} id={`plan-${s.id}`} aria-labelledby={`plan-title-${s.id}`} className={`grid gap-2.5 border-t border-line pt-4 ${here ? "bg-here-block" : ""}`}>
        <h3 className={heading}>
          <span aria-hidden className={margin}>{numbers.get(s.id)}</span>
          <span id={`plan-title-${s.id}`}>{s.title}</span>
          <span className={`${aside} ${here ? "!text-ink" : ""}`}>
            {here ? (live ? "You are writing here · live" : "You are editing") : !diagram && editControl(s.id, s.title)}
          </span>
        </h3>
        {freeFormNotes(s.id, diagram
          ? figureOf(s, commentButton(() => commentOnDiagram({ kind: "diagram", section: s.id })))
          : textBody(s.id, s.title))}
      </section>
    );
  };
  const columnOpen = !collapsed || !!draft;
  // What the person can type into, so the formatting toolbar shows: a section open for editing,
  // a suggestion's new text, or the Markdown view while Editing live.
  const typing = !locked && (mode === "editing" || (mode === "suggesting" && draft?.kind === "suggest"));
  const markdownState = locked ? "locked" : mode === "editing" && live ? "editing" : "viewing";
  // A live freeze carries its own approval number for the Library revision.
  const approvalNumber = draftOnScreen ? null : frozen ? frozen.approvalNumber
    : versions?.shown.version ?? (plan.version?.rev === plan.rev ? plan.version.version : null);
  const versionLabel = draftOnScreen || approvalNumber != null
    ? versionName({ version: approvalNumber }) : `rev ${frozen?.id ?? plan.rev}`;
  // Freeze, reopen and sign-off can add timeline entries within a revision.
  // So do teammates' picks (brindle.pro.shared_docs records each one there).
  const historyVersion = JSON.stringify([
    plan.rev, plan.state, frozen?.id, frozen?.signOffs, frozen?.optionalSignOffs, teammate?.signOffs,
    gate?.reviewers?.map((reviewer) => [reviewer.sub, reviewer.status]), plan.decisions.map((d) => d.votes),
  ]);
  // A pick on the history, as the plan on screen names it: the option (or own answer), on its decision.
  const choiceOf = (decision: string, option: string) => {
    const d = plan.decisions.find((x) => x.id === decision);
    const picked = d?.options.find((o) => o.id === option)?.label ?? d?.answers?.find((a) => a.id === option)?.text;
    return d && picked ? `“${picked}” on “${d.title}”` : undefined;
  };
  const reviewerNames = signers.filter((r) => r.required).map((r) => (r.sub ? firstName(r.sub) : r.name ?? "")).filter(Boolean);

  // The status line.
  const reviewed = !!gate || !!teammate;
  const held = gate?.approval_held?.rev === plan.rev;
  const reviewing = !!teammate?.rights.signOff && !teammate.signedOff;
  const closed = plan.state === "cancelled" || plan.state === "closed";
  const inReview = open && !held && !policyHeld && (!useLiveReview || !!frozen) && gate?.state === "waiting";
  // The author's plan says where its versions are: Draft, Building paused, Ready to build; a version
  // out for approval needs approval (decisions first). An earlier version is Archived.
  const phase = receivedPlan.phase ?? "draft";
  const versioned = !teammate && !!versions;
  const stage = readOnly ? "Archived" : plan.state === "closed" ? "Closed" : plan.state === "writing" ? "Being written" : plan.state === "superseded" ? "Superseded" : closed ? "Cancelled"
    : phase === "shipped" ? "Shipped" : plan.state === "approved" ? (updated || unbuilt ? "As built" : "Building") : !open || gate?.state === "changes_requested" || changeRequestThreads.size > 0 ? "Changes requested"
    : teammate && gate?.state === "closed" ? "As built"      // a teammate's review closes only for that (shared_reader._gate)
    : versioned && phase === "paused" ? "Building paused"
    : versioned && phase === "draft" ? "Draft"
    : versioned && phase === "approved" ? (receivedPlan.version?.as_built ? "As built" : "Ready to build")
    : plan.decisions.some(d => !(teammate ? authorPick(d) : drafted(d) ?? preselected(d))) ? "Deciding" : "Needs your approval";
  const stageStates: Partial<Record<string, string>> = {
    Cancelled: "cancelled",
    "Being written": "working",
    "Changes requested": "attention",
    "Ready to build": "attention",
    "As built": "done",
    "Needs your approval": "waiting",
    Deciding: "attention",
  };
  const stageStatus = stageStates[stage] ?? stage.toLowerCase();
  const accessLine = plan.can_edit ? "You can edit" : canComment ? "You can comment" : "You can view";
  const fullAuthorName = teammate?.author ? personName(nameOf(teammate.author)) : "The author";
  // What a comment box offers after "@": brindle, then the people on the plan other than this
  // person. Library questions go to the asker's supervisor. On the owner's Library copy, a reply
  // must ask explicitly because prior replies there do not imply the supervisor is following it.
  const mentionPeople = [...new Set([...(teammate?.author ? [teammate.author] : []), ...(gate?.reviewers ?? []).flatMap((r) => (r.sub ? [r.sub] : []))])]
    .filter((sub) => sub !== (teammate?.me ?? me))
    .map((sub) => {
      // Offered and written by name; an email (the account's id, or all the Library knows of
      // them) is kept only so a note an earlier picker wrote with it still reads as them.
      const known = personName(nameOf(sub));
      // Older reviews can use the email itself as the reviewer ID, with no directory row.
      const name = mentionName(known === "A teammate" && sub.includes("@") ? sub : known);
      return { key: sub, name, aliases: [...new Set([sub, known])].filter((a) => a.includes("@") && a !== name) };
    })
    .filter((p) => p.name !== "A teammate");
  const mentionScope: MentionScope = {
    people: mentionPeople,
    canAskBrindle,
    askInApp: !canAskBrindle && host?.openInApp ? () => host.openInApp!() : undefined,
    hint: teammate ? "Questions go to your session" : undefined,
    repliesReach,
    replyQuestions,
  };
  const buildIntent = teammate ? `${fullAuthorName} wants to build this` : "You and brindle want to build this";
  const statusLine = inReview && (!teammate || reviewing) ? buildIntent
    : teammate ? accessLine : plan.state === "writing" ? "brindle is writing this plan"
    : plan.state === "closed" ? "Closed: its session ended"
    : plan.state === "superseded" ? "You asked for a newer plan; this one is closed"
    : plan.state === "cancelled" ? "Closed before building. Its tasks wait for brindle"
    : updated ? undefined
    : !draftOnScreen && frozen && gate ? gate.required ? `${versionLabel} · ${gate.signed} of ${plural(gate.required, "approval")}` : versionLabel
    : gate && useLiveReview && open ? "Draft · approvals open once you ask for approval"
    : !open ? (phase === "shipped" ? "Marked shipped" : plan.state === "approved" ? (unbuilt ? nothingToBuild : "Its workers are building it") : "brindle is revising it")
    : gate && gate.state !== "ready" ? "The build requires approval" : undefined;
  const changedAt = Math.max(plan.created_at, ...(plan.revisions ?? []).map((r) => r.at));
  const byline = `${versionLabel} · changed ${ago(changedAt)}`;

  // The sign-off sheet, under the decisions: once a version is frozen (or for a doc reviewed without live text).
  const sheetGate = draftOnScreen ? null : gate;
  const sheetRows: SignOffRow[] = draftOnScreen ? (receivedPlan.draft_reviewers ?? []).map(({ sub, required }) => ({
    key: sub, who: nameOf(sub), name: personName(nameOf(sub)), required, state: "waiting",
  })) : signers.map((r) => ({
    key: r.sub!, who: r.you ? "person" : nameOf(r.sub!), name: r.you ? "You" : personName(nameOf(r.sub!)), required: r.required,
    state: r.status === "signed_off" ? "signed" : r.status === "changes_requested" ? "changes" : r.status === "waived" ? "waived" : "waiting",
    pickedAfter: r.picked_after != null,
  }));
  const sheetRev = frozen?.id ?? plan.rev;
  const optionalSigners = draftOnScreen ? [] : frozen?.optionalSignOffs ?? (teammate?.signOffs ?? [])
    .filter((r) => r.rev === sheetRev && r.optional).map((r) => r.sub);
  const liveSigners = frozen && new Set(frozen.signOffs);
  const listed = new Set(sheetRows.map((r) => r.key));
  for (const sub of optionalSigners) {
    if (listed.has(sub) || (liveSigners && !liveSigners.has(sub))) continue;
    const you = sub === teammate?.me;
    const name = nameOf(sub);
    sheetRows.push({ key: sub, who: you ? "person" : name, name: you ? "You" : personName(name), required: false, state: "signed" });
    listed.add(sub);
  }
  if (teammate?.me && teammate.signOff === "optional" && sheetRev === plan.rev && !listed.has(teammate.me)) {
    sheetRows.push({ key: teammate.me, who: "person", name: "You", required: false, state: teammate.signedOff ? "signed" : "waiting" });
  }
  const sheet = <SignOffSheet version={versionLabel} rows={sheetRows} count={sheetGate} />;
  const approvedWork = designDoc && plan.state === "approved" && top;
  const withdraw = held && !teammate && client?.withdrawPlanApproval && <a href="#withdraw-build" className="shrink-0 text-xs font-normal text-ink-2 underline aria-disabled:opacity-50" aria-disabled={busy || !!historical}
    onClick={e => { e.preventDefault(); if (!busy && !historical) void send(() => client.withdrawPlanApproval!(plan.id, plan.rev)); }}>Withdraw</a>;
  // A required reviewer who asked for changes still has to approve.
  const waitingRows = sheetRows.filter(r => r.required && (r.state === "waiting" || r.state === "changes"));
  const waitingNames = waitingRows.map(r => firstName(r.key));
  const signersLeft = held && gate?.approval_held?.waiting_on.length ? gate.approval_held.waiting_on.map(firstName) : waitingNames;
  const approvers = signersLeft.map(name => name === "You" ? "you" : name === "A teammate" ? "a teammate" : name);
  const whenApproved = approvers.length
    ? `when ${names(approvers)} ${approvers.length > 1 || approvers[0] === "you" ? "approve" : "approves"}`
    : "once the Library confirms approval";
  const queuedSentence = `Build queued. It starts ${whenApproved}.`;
  // The author's next step on the current revision. With nobody else to approve it, one press
  // asks, approves and builds. With reviewers or an org rule, one press each: Ask for approval of
  // a draft, Approve the version out for approval, and Build the approved latest version.
  const solo = !receivedPlan.needs_approvers && (!gate || (gate.state === "ready" && gate.required === 0));
  const oneStep = solo && !author?.buildElsewhere;
  const step: "ask" | "approve" | "build" | "approve-build" | null = readOnly || teammate || !builds || !open ? null
    : phase === "draft" || phase === "paused" ? (oneStep ? "approve-build" : askForApproval ? "ask" : null)
    : phase === "asking" ? (oneStep ? "approve-build" : approveVersion ? "approve" : null)
    : phase === "approved" ? (buildVersion && !author?.buildElsewhere && !receivedPlan.version?.as_built ? "build" : null) : null;
  // Unsent feedback keeps the step on screen, disabled, with its reason: Send back or resolve it first.
  const unsentBlocks = unsent && !!step && step !== "ask";
  const approving = step === "approve" || step === "approve-build";
  const gateShut = !!gate && gate.state !== "ready" && gate.state !== "closed";
  // The text on screen is the live freeze's, the press is for the version read here: one or the other is
  // behind until the freeze is the revision that version holds. The Library may number it differently.
  // An older daemon sends neither number (null is a number it looked for and didn't find): nothing to compare.
  const frozenNumber = frozen?.localVersion !== undefined ? frozen.localVersion : frozen?.approvalNumber;
  const behind = !draftOnScreen && frozenNumber !== undefined && frozenNumber !== latestVersion;
  const stepSentence = unsentBlocks ? `Send what you wrote back, or resolve it, before ${step === "approve" ? "approving" : "building"}.`
    : step === "ask" ? "Ask for approval when the draft is ready."
    : step && gateShut ? gateWhy || summary
    : step && behind ? "Waiting for the version on screen to reach this plan."
    : step === "approve" ? `${versionName({ version: approvalNumber ?? latestVersion })} needs your approval.`
    : step === "approve-build" ? "Ready to approve and build."
    : step === "build" ? "Ready to build." : "";
  const holding = held && step !== "ask";
  const buildSentence = holding ? <>{queuedSentence} {withdraw}</> : stepSentence;
  // The blocked step's reason, kept beside the decision link so the person can still reach it.
  const unsentReason = unsentBlocks ? <span data-unsent="" className="text-[13px] text-ink">{stepSentence}</span> : null;
  const stepBlocked = !!historical || busy || unsentBlocks || (step !== "ask" && behind) || (step === "approve" && (reviewBlocked || gateShut))
    || (step === "approve-build" && phase === "asking" && reviewBlocked) || (step === "build" && gateShut);
  // A decision with no pick yet: the button says how many there are and goes to the first.
  const picking = approving && !!next && !holding && !stepBlocked;
  const stepTitle = step !== "ask" && gateShut ? gateWhy : undefined;
  const runNext = () => {
    if (picking) return jump(next!.id);
    const run = step === "ask" ? askForApproval : step === "approve" ? approveVersion : step === "approve-build" ? approveAndBuild : buildVersion;
    if (run) void run();
  };
  const stepButton = (wrapClassName?: string) => step && (
    <LoadingButton wrapClassName={wrapClassName} className={holding || unsent ? button : main} busy={sending === step} disabled={holding || stepBlocked}
      data-testid={`plan-${step}`} data-version={draftOnScreen ? undefined : approvalNumber ?? latestVersion ?? undefined}
      data-gate={gate?.state} data-again={step} title={stepTitle}
      data-state={holding ? "queued" : sending === step ? "pressed" : stepBlocked ? "blocked" : picking ? "pick" : "ready"}
      onClick={runNext}>
      {picking ? `${plural(unpicked.length, "decision needs", "decisions need")} a pick`
        : step === "ask" ? "Ask for approval" : step === "approve" ? "Approve" : step === "approve-build" ? "Approve and build" : "Build"}
    </LoadingButton>
  );
  // A version is never edited again: choosing Editing on one starts a new draft from it (a building
  // one pauses). A redirected plan is the supervisor's next revision already, a draft with no step
  // of its own. While a draft opened after a version is open, sent back or not, Discard draft sits
  // beside Editing, so a draft started by mistake is undone at once. "Building paused" has its own
  // when the draft is on the paused version; on a later version, it is here.
  const draftsOnEdit = builds && !teammate && !!startDraft && isFrozen(receivedPlan) && plan.state !== "redirected";
  const modes = draftsOnEdit ? chrome?.modes.map((m) => (m.id === "editing" ? { ...m, hint: "Starts a new draft from this version; a building one pauses" } : m)) : chrome?.modes;
  const modeAllowed = (m: Mode) => (m === "editing" && draftsOnEdit ? !historical && !busy
    : locked ? m === "viewing" : !!chrome?.allowed(m) && !(noCoEditing && m === "editing"));
  const pickMode = (m: Mode) => {
    if (m !== "editing" || !draftsOnEdit) return chrome?.onMode(m);
    void startDraft().then((started) => { if (started && alive.current) chrome?.onMode(m); });
  };
  const pausedDraft = phase === "paused" && receivedPlan.paused?.draft_rev != null && !receivedPlan.paused.ways_out.includes("discard_draft");
  const draftAfterVersion = (phase === "draft" || pausedDraft) && receivedPlan.version && receivedPlan.version.state !== "archived";
  // A sent-back draft only where the engine dates its answers: `progress` can't tell it from the reopened plan without.
  const discardable = plan.state === "open" || (plan.state === "redirected" && plan.updated_at != null);
  const draftControl: DraftControl | undefined = builds && !teammate && !readOnly && discardDraft && draftAfterVersion && discardable
    ? { run: () => void discardDraft(), busy: sending === "discard", disabled: !!historical || busy }
    : undefined;
  const draftModes = (className: string) => draftControl && { node: <DraftButton draft={draftControl} className={className} />, again: "discard" };
  // "Building paused": a new draft holds the version that was building, with both ways out.
  const pausedBanner = builds && !teammate && receivedPlan.paused && (
    <PausedBanner paused={receivedPlan.paused} oneStep={oneStep} unsent={unsent}
      ask={!oneStep && askForApproval && <LoadingButton className={button} busy={sending === "ask"} disabled={!!historical || busy} data-testid="plan-paused-ask"
        onClick={() => void askForApproval()}>Ask for approval</LoadingButton>}
      discard={discardDraft && <LoadingButton className={button} busy={sending === "discard"} disabled={!!historical || busy} data-testid="plan-discard-draft"
        data-again="discard" onClick={() => void discardDraft()}>Discard draft</LoadingButton>} />
  );
  // Never shared: marked shipped, or moved back, from here (a shared plan's is on its ownership strip).
  const ship = async (to: "approved" | "shipped") => {
    if (historical || readOnly || !client?.shipPlan) return;
    const control = to === "shipped" ? "mark-shipped" : "move-back";
    failedControl.current = control;
    setSending(control);
    const now = await send(async () => {
      await client.shipPlan!(receivedPlan.id, to, to === "shipped" ? receivedPlan.version?.version : undefined);
      return client.plan(receivedPlan.id);
    });
    if (alive.current) setSending(null);
    if (now) libraryChanged();    // the plan's card moves too
  };
  const shippable = builds && !teammate && !author?.shipElsewhere && !receivedPlan.shared && !!client?.shipPlan;
  const shippedBanner = shippable && ["open", "approved", "closed"].includes(receivedPlan.state) && (phase === "approved" || phase === "building") ? (
    <div className="font-sans text-[12.5px]">
      <LoadingButton className={button} busy={sending === "mark-shipped"} disabled={!!historical || busy} data-testid="plan-mark-shipped"
        data-again="mark-shipped" onClick={() => void ship("shipped")}>Mark shipped</LoadingButton>
    </div>
  ) : shippable && phase === "shipped" && (
    <div className="flex flex-wrap items-center gap-2 font-sans text-[12.5px] text-ink-2">
      <span>Marked shipped.</span>
      <LoadingButton className={button} busy={sending === "move-back"} disabled={!!historical || busy} data-testid="plan-move-back"
        data-again="move-back" onClick={() => void ship("approved")}>Undo shipped</LoadingButton>
    </div>
  );
  // An earlier version, read-only: what it is, and the way back to the current revision.
  const readOnlyStatus = readOnly && versions && (
    <div role="status" className={planFooterStatusClass} data-testid="plan-next" data-state="archived" data-version={versions.shown.version ?? undefined}>
      <span className="text-[13px] text-ink">{`${versionName(versions.shown)} · ${stateWords(versions.shown.state) ?? "Draft"} · read-only`}</span>
    </div>
  );
  const backToLatest = readOnly && versions && (
    <button type="button" className={button} data-testid="plan-version-current" onClick={() => versions.onPick(null)}>Back to the latest</button>
  );
  const versionPicker = versions && !teammate && <VersionPicker plan={versions.current} shown={versions.shown} onPick={versions.onPick} />;
  const folded = historyOpen || railWidth.folded;
  const railProps = { sheet, plan, settled, chosen, jump, workItem, folded };
  // Every required approval still outstanding, people and org rules alike, for the summaries.
  const outstanding = unsigned.map(r => {
    const name = r.sub ? firstName(r.sub) : r.name ?? "an org rule";
    return r.you || name === "You" ? "you" : name === "A teammate" ? "a teammate" : name;
  });
  const compactReview = railWidth.folded && <div className="my-3 grid gap-1 border-y border-line py-2 font-sans text-xs" data-testid="review-summary">
    <span>Decisions · {decided} of {plan.decisions.length} decided</span>
    {!!gate?.required && <span data-waiting={outstanding.length}>Approvals · {gate.signed} of {gate.required} required{outstanding.length > 0 && ` · waiting on ${names(outstanding)}`}</span>}
    {approvedWork}
    {designDoc && <QueuedItems plan={plan} />}
  </div>;
  const railDraft = draft?.kind === "comment" && draft.rail;
  // The diagram open full-window, if it is still in the doc as shown. A comment begun on it is
  // written in the viewer's rail while it is open, and in the doc's once it is closed.
  const viewed = viewing && !raw && !historical ? plan.sections.find((s) => s.id === viewing && (s.kind === "mermaid" || s.kind === "svg")) : undefined;
  const draftInViewer = !!viewed && draft?.kind === "comment" && !draft.rail && draft.anchor.kind === "diagram" && draft.anchor.section === viewed.id;
  const reviewerDraft = teammate && canComment && open && railDraft && <>
    {ownRequestActive && <p role="alert" className="mb-2 text-xs text-fail">{activeRequestDraftMessage}</p>}
    <DraftCard draft={draft} number={Math.max(0, ...threads.map(t => t.id)) + 1} stale={draftStale} busy={busy || !!historical || !!ownRequestActive}
      text={drafting?.text ?? ""} onText={setDraftReason} onSend={() => void sendDraft()} onCancel={() => setDrafting(null)}
      {...(designDoc ? { className: "grid gap-1.5 font-sans text-[12.5px] leading-normal text-ink-2" } : {})} />
  </>;
  const startRequest = () => begin({ kind: "comment", rail: true, where: plan.title, anchor: { kind: "section", section: LEDE } });
  // What a request note is written against: this plan, this revision and version, while this
  // reader may still ask for changes. Kept current on every render for a request begun earlier.
  const requestOn = JSON.stringify([plan.id, plan.rev, reviewVersion ?? null, frozen?.id ?? null, teammate?.me, !!(teammate && canComment && open && !historical && !ownRequestActive)]);
  const requestNow = useRef(requestOn);
  requestNow.current = requestOn;
  const requestWithDraft = async () => {
    const request = source.requestChanges;
    if (!request || ownRequestActive || busy || historical) return;
    if (railDraft) {
      const note = doc.current?.ownerDocument.querySelector<HTMLFormElement>('[data-testid="request-changes-panel"] form');
      if (drafting?.text.trim()) note?.requestSubmit(); else note?.querySelector("textarea")?.focus();
      return;
    }
    // The save can return before the reader renders the new thread. Check both its response
    // and the review still on screen before making the second write.
    const hasDraft = drafting?.text.trim() || draftChange?.before || draftChange?.after;
    const saved = hasDraft ? await sendDraft((unsentCommentId) => {
      if (alive.current && requestNow.current === requestOn) {
        setError({ unsentCommentId });
      }
    }) : plan;
    if (!saved || !alive.current || requestNow.current !== requestOn || !stillApplies(plan, saved) ||
        !keepsRights(plan, saved) || ownRequestState(saved, requestRevision)) return;
    // A new review keeps old threads visible. Only a fresh reply on an older
    // thread can make it feedback for this round.
    const started = saved.revisions?.find(r => r.rev === requestRevision)?.at;
    const hasFeedback = saved.threads?.some(t => t.status === "open" && !t.question && (
      (t.author === "person" && (!t.rev || t.rev === requestRevision)) ||
      t.replies?.some(r => r.author === "person" && !r.question && !r.from_supervisor &&
        (!t.rev || t.rev === requestRevision || (started && r.at >= started)))
    ));
    if (!hasFeedback) return startRequest();
    await reviewSend(() => request(requestRevision, { kind: "section", section: LEDE }, "Please address my feedback on this revision."));
  };
  const requestChanges = teammate && canComment && source.requestChanges && open && gate?.state !== "closed" && (designDoc ? (
    <button type="button" className={button} disabled={busy || !!historical || !!ownRequestActive} aria-expanded={!!railDraft} data-testid="plan-request-changes"
      title={draft && !railDraft ? "The comment you are writing is sent first" : undefined} onClick={() => void requestWithDraft()}>Request changes</button>
  ) : !railDraft &&
    <button type="button" className={button} disabled={busy || !!historical || !!ownRequestActive || !!draft} onClick={() => void requestWithDraft()}>Request changes</button>);

  // The first share happens in the panel too: adding a person or a team shares the plan.
  const teamPlan = account?.plan === "team" || account?.plan === "enterprise";
  const canShare = !!gate || (!!sharing && !!sharePeople && !!scopeRead?.scopes &&
    (teamPlan || scopes.some((s) => s.kind !== "user" && s.can_share !== false)));
  const previewRules = useMemo(() => sharing?.previewPlanPolicies && (() => sharing.previewPlanPolicies!(plan.id).then((r) => r.policies)),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the client is fixed for this doc
    [plan.id]);
  // The link: Pro and up (the daemon says `available`), for whoever may edit the design.
  const scopeError = scopeRead?.failure?.error;
  const orgChoices = account?.orgs?.filter((o) => !o.current && !o.personal && (o.plan === "team" || o.plan === "enterprise")) ?? [];
  const shareReason = readOnly ? "archived" : historical ? "historical"
    : teammate && !plan.can_edit ? "viewer"
    : canShare || link.state?.available ? null
    : building ? "building"
    : scopeRead?.failure?.signedOut || (!sharing && account?.signed_in === false) ? "signed_out"
    : libraryNetwork(scopeError) || link.blocked?.network ? "library_offline"
    : link.blocked ? null
    : (sharing && !scopeRead) || (link.pending && !link.state) ? "checking"
    : scopeRead?.failure && !(scopeError instanceof DaemonError && scopeError.code === "not_entitled") ? "unavailable"
    : "personal";
  const shareReasons = {
    archived: "This is an earlier version, read-only. Go back to the latest to share this plan.",
    historical: "Return to the current revision to share this plan.",
    viewer: `Only ${approver ?? "the author"}, or someone who can edit this plan, can share it.`,
    building: "This plan is building. Only a plan that isn't built yet can be shared.",
    signed_out: "Sign in to share this plan.",
    library_offline: "brindle can't reach the Library, so it can't tell who you can share with.",
    checking: "Checking who you can share with…",
    unavailable: scopeRead?.failure ? refusal(scopeError) : "",
    personal: account?.orgs?.some((o) => o.current && o.personal)
      ? "You're working under your personal org. Sharing needs a Team or Enterprise org."
      : "Sharing a plan needs a Team or Enterprise org.",
  };
  const shareMenu = <Popover label="Share" state={shareReason} open={sharingOpen && !!shareReason} onClose={closeShare}
    trigger={<button type="button" aria-label="Share" title="Share" className={`${button} size-7 shrink-0 !p-1.5 ${sharingOpen ? "!border-transparent bg-here text-ink" : ""}`}
      aria-expanded={sharingOpen} aria-haspopup={shareReason ? "dialog" : undefined} onClick={() => setSharingOpen((o) => !o)}><svg className="size-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden><circle cx="6" cy="5" r="2.5" /><path d="M1.5 14v-2a4.5 4.5 0 019 0v2M11 3a2.5 2.5 0 010 5m2 6v-2a4 4 0 00-1-2.5" /></svg></button>}>
    <h2 className="font-semibold text-ink">Share</h2>
    {shareReason && <p className="text-ink-2" role="status">{shareReasons[shareReason]}</p>}
    {historical && <button type="button" className={`${button} justify-self-end text-xs`} onClick={() => { closeShare(); setHistoryOpen(false); }}>
      Current revision
    </button>}
    {readOnly && versions && <button type="button" className={`${button} justify-self-end text-xs`} onClick={() => { closeShare(); versions.onPick(null); }}>
      Back to the latest
    </button>}
    {shareReason === "signed_out" && signIn && store && <div className="justify-self-end"><LibrarySignIn signIn={signIn} onSignedIn={refreshAccount} /></div>}
    {(shareReason === "library_offline" || shareReason === "unavailable") &&
      <button type="button" className={`${button} justify-self-end text-xs`} disabled={!!link.blocked?.reading || (!!sharing && scopeRead?.request !== scopeRequest)}
        onClick={readScopes}>Try again</button>}
    {shareReason === "personal" && (orgChoices.length > 0 && host?.switchOrg
      ? <SwitchSharingOrg orgs={orgChoices} client={host as Required<Pick<ReaderClient, "switchOrg">>} onSwitched={refreshAccount} />
      : <button type="button" className={`${button} justify-self-end text-xs`} onClick={() => void openExternal(PRICING_URL).catch(() => {})}>Pricing ↗</button>)}
  </Popover>;
  const sharePanelOpen = sharingOpen && !shareReason;
  const ownReviewer = signers.find((r) => r.you && r.status !== "signed_off");
  const sharePanel = !shareReason && <SharePanel key={accountKey} plan={plan} target={sharePeople} isCurrent={shareIsCurrent}
    signOff={sharing && ownReviewer && plan.state !== "approved" ? { sub: ownReviewer.sub!, disabled: busy || reviewBlocked,
      run: () => void reviewWrite(() => sharing.signOffPlan(plan.id, plan.rev, reviewVersion)) } : undefined}
    nameOf={nameOf} writes={writes} onBusy={setBusy} visible={sharePanelOpen} onClose={closeShare}
    teams={scopes} owned={!teammate || ownerHere} previewRules={gate ? undefined : previewRules} onStopAll={() => setUnshared((n) => n + 1)}>
    {!!gate?.policies?.length && <section className="sec"><Policies plan={plan} client={sharing} directory={directory} adminOrg={adminOrg} me={me} busy={busy} nameOf={nameOf} write={reviewWrite} /></section>}
    {shareLink && <ShareLinkSection target={shareLink} link={link} />}
  </SharePanel>;
  const presence = docLive && (
    <Suspense fallback={null}>
      <DocPresence client={docLive} visual={plan.id} isAuthor={!!author || (teammate?.author === "person" && !!host?.openInApp)} name={myName} onState={setLiveReview} onCapability={setLiveCapability} onText={setLiveTexts} refreshes={refreshes}
        mode={mode} stripHost={stripHost} reviewers={reviewerNames} asBuilt={!!receivedPlan.version?.as_built}
        localDraft={draftOnScreen}
        onHistory={source.history ? () => setHistoryOpen(true) : undefined}
        onNewDraft={startDraft ? (draftsOnEdit ? null : () => void startDraft()) : undefined} />
    </Suspense>
  );
  // The shown version's as-built record, and comparing the latest with the code (PlanAsBuilt.tsx).
  // Only the person whose plan it is acts.
  const asBuiltClient = !teammate && receivedPlan.state !== "taken" && client?.comparePlan && client.choosePlanDifferences && client.updatePlanAsBuilt
    && client.planAsBuiltChanges && client.approvePlanAsBuilt ? (client as PlanAsBuiltClient) : undefined;
  // An updated plan waits on the person: its actions are in the bottom bar.
  const asBuiltWaits = !!asBuiltClient && !readOnly && !historical && receivedPlan.comparison?.state === "proposed" && receivedPlan.comparison.version === receivedPlan.version?.version;
  const asBuiltActions = asBuiltWaits && <div ref={setAsBuiltHost} className="contents" />;
  const asBuilt = <>
    <AsBuiltRecord version={versions && !teammate ? versions.current.versions?.find((v) => !v.draft && v.version === versions.shown.version) : undefined} nameOf={nameOf} />
    {!readOnly && <PlanAsBuilt plan={receivedPlan} client={asBuiltClient} busy={busy} actionsHost={asBuiltHost} run={runStep} />}
  </>;
  // Approval request controls and Library notices under the plan's status line.
  const gateNotes = (
    <>
      {builds && !teammate && open && !held && phase === "asking" && withdrawAsk && (
        <LoadingButton wrapClassName="justify-self-start" className={`${quiet} text-xs`} busy={sending === "withdraw-ask"}
          disabled={!!historical || busy} data-testid="plan-withdraw-ask" data-again="withdraw-ask" onClick={() => void withdrawAsk()}>
          Withdraw request
        </LoadingButton>
      )}
      {draftKeptThere === plan.id && (
        <span className="font-sans text-[12.5px] text-ink-2" role="status" data-testid="plan-draft-kept-there">
          The draft was discarded here only. This Library can't discard it yet, so teammates may still see the draft there.
        </span>
      )}
      {open && gate?.unconfirmed && (
        <div className="grid gap-1 font-sans text-[12.5px] text-ink-2" data-testid="plan-unconfirmed" data-reason={gate.unconfirmed.reason} data-held={gate.unconfirmed.approval_held || undefined}>
          <span>{gate.unconfirmed.message}</span>
          {gate.unconfirmed.approval_held && <span>Your build request is saved. The build starts once the Library confirms this revision is ready.</span>}
          {(gate.unconfirmed.reason === "sign_in" || gate.unconfirmed.reason === "other_account") && signIn && <LibrarySignIn signIn={signIn} />}
          {gate.unconfirmed.reason === "other_org" && orgChoices.length > 0 && host?.switchOrg &&
            <SwitchSharingOrg orgs={orgChoices} client={host as Required<Pick<ReaderClient, "switchOrg">>} onSwitched={refreshAccount} />}
          {gate.unconfirmed.can_stop_sharing && !next && !unsent && sharing?.stopSharingPlan && builds && !receivedPlan.version?.as_built && (
            <span>
              <button type="button" className={`${quiet} -my-0.5 text-xs`} disabled={busy} title="Your teammates lose this plan the next time brindle reaches the Library" data-again="stop" onClick={() => void stopSharing()}>Stop sharing and build</button>
            </span>
          )}
        </div>
      )}
      {open && gate?.state === "refused" && sharing && (
        <span className="font-sans text-[12.5px]">
          {/* One sync posts the revision once; the daemon leaves a send already in flight alone. */}
          <button type="button" className={`${quiet} -my-0.5 text-xs`} disabled={busy || !!historical} data-testid="plan-resend" onClick={() => void reviewWrite(() => sharing.syncPlan(plan.id))}>Retry now</button>
        </span>
      )}
      {open && gate?.approval_refused && <p className="m-0 font-sans text-[12.5px] text-fail" data-testid="plan-approval-refused">{planReviewMessage(gate.approval_refused)
        .replace(/^Your (?:held )?approval/, "Your build request")
        .replace("you approved it", "you pressed Build")
        .replace("approve again", "press Build again")
        .replace("before approving", "before pressing Build")}</p>}
      {open && !gate && personalDiffers && (
        <p role="status" className="m-0 font-sans text-[12.5px] text-ink" data-testid="plan-personal-differs">
          Sharing stopped. The local plan differs from the shared version you were reading. Read this revision, then press Build.
        </p>
      )}
    </>
  );
  // What a highlight offers, over the words.
  const highlightBar = picked && !historical && (picked.kind !== "text" || picked.source === bodyOf(picked.section)) && (
    <div role="toolbar" aria-label="For the highlighted text" className={`absolute z-10 inline-flex ${picked.below ? "" : "-translate-y-[calc(100%+6px)]"} gap-0.5 rounded-md border border-line-strong bg-canvas-2 p-[3px] font-sans text-xs shadow-lg`} style={{ left: picked.x, top: picked.y }}
      onMouseDown={(e) => e.preventDefault()} onMouseUp={(e) => e.stopPropagation()}>
      {canComment && <button type="button" data-action="comment" className="cursor-pointer rounded-[3px] bg-surface-2 px-[9px] py-0.5 font-medium text-ink" onClick={() => offer("comment")}>Comment</button>}
      {picked.kind === "text" && plan.state !== "approved" && canSuggest && !locked && !editing && <button type="button" data-action="suggest" className="cursor-pointer rounded-[3px] px-[9px] py-0.5 text-ink-2 hover:bg-surface-2" onClick={() => offer("suggest")}>Suggest edit</button>}
      {picked.kind === "text" && work && Object.values(work.state?.connected ?? {}).some(Boolean) && <button type="button" data-action="work-item" className="cursor-pointer rounded-[3px] px-[9px] py-0.5 text-ink hover:bg-surface-2" onClick={createFromPassage}>Create work item</button>}
    </div>
  );

  // The bottom bar while a suggestion is typed, while editing live, and once the plan is decided.
  const suggestingBar = (
    <>
      <div className="grid min-w-0 gap-0.5" data-testid="plan-next" data-state="suggesting">
        <span className="flex items-center gap-2.5 text-sm font-semibold text-ink">
          <span className={`${label} text-[11px]`}>Suggesting</span>
          <span className="truncate">{suggestionReady ? "1 change not sent" : "Type your change in the plan"}</span>
        </span>
        <span className="text-xs text-ink-3">{teammate ? `Your edits are suggestions. ${authorName} accepts or rejects each one.` : "Your edits are suggestions. You accept or reject each one."}</span>
      </div>
      <div className="flex items-center gap-2">
        <button type="button" className={quiet} onClick={() => setDrafting(null)}>Discard all</button>
        <button type="button" className={main} disabled={busy || draftStale || !suggestionReady || !!historical}
          onClick={() => void sendDraft()}>Send 1 suggestion</button>
      </div>
    </>
  );
  const sendBack = (
    <>
      <LoadingButton className={unsent ? main : button} busy={sending === "changes"} disabled={!builds || !!historical || busy || nothingNew}
        title={nothingNew ? "Add a new comment or reply to send back." : undefined}
        data-testid="plan-send-back" data-again="changes" onClick={sendBackVerdict}>
        Send back
      </LoadingButton>
      {feedbackCount > 0 && (
        <span className="text-[11px] text-ink-3" data-testid="footer-feedback" data-count={feedbackCount}>
          {plural(feedbackCount, "comment")} to send
        </span>
      )}
    </>
  );
  const editingBar = (
    <>
      <div className="grid min-w-0 gap-0.5" data-testid="plan-next" data-state="editing">
        <span className="flex items-center gap-2.5 text-sm font-semibold text-ink">
          <span className={`${label} text-[11px]`}>Editing</span>
          <span className="truncate">{raw ? "The Markdown" : editing ? partName(editing.section) : ""}</span>
        </span>
        <span className="text-xs text-ink-3">Reviewers can approve once the author asks for approval.</span>
      </div>
      <div className="flex items-center gap-2">
        {(followUp || ended || (open && builds && !teammate && !historical)) && sendBack}
        <button type="button" className={button} onClick={() => { setEditing(null); chrome?.onMode("viewing"); }}>Done editing</button>
      </div>
    </>
  );
  const toolbarActions = <>
    {chrome?.actions}
    {chrome?.exportPlan?.(receivedPlan)}
    {client?.cancelPlan && !readOnly && (open || plan.state === "writing" || plan.state === "redirected") && (
      <Menu label="More" buttonClass={quiet} place="down" open={more !== null} again="cancel" testid="plan-more-menu"
        onOpenChange={show => setMore(show ? "menu" : null)}>
        {more === "confirm" ? <>
          <h4 className={menuTitle}>Close this plan before building?</h4>
          <p className="m-0">Nothing is built. The tasks waiting on this plan go back to brindle, which asks you what to do with each.</p>
          <div className={menuRow}>
            <button type="button" className={quiet} onClick={() => setMore(null)}>Keep planning</button>
            <LoadingButton className={danger} busy={sending === "cancel"} disabled={!!historical || busy} data-testid="plan-cancel" onClick={() => void cancelPlanning()}>Cancel planning</LoadingButton>
          </div>
        </> : <button type="button" className={quiet} onClick={() => setMore("confirm")}>Cancel planning</button>}
      </Menu>
    )}
  </>;
  const decidedLine = plan.state === "closed" ? (ended ? "Closed: its session ended. Send back reopens it in a session." : "Closed: its session ended")
    : plan.state === "cancelled" ? "This plan closed before building. Its tasks wait for brindle's decision on each."
    : plan.state === "approved" ? (unbuilt ? nothingToBuild : `Build started for ${latestVersion != null ? versionName({ version: latestVersion }) : `r${plan.rev}`}.`)
    : plan.state === "writing" ? "brindle is writing this plan."
    : plan.state === "superseded" ? "A newer plan replaced this one."
    : "You asked for changes. brindle is revising the plan.";
  const verdictNotes = (plan.verdict?.note || !!plan.verdict?.comments?.length) && (
    <>
      {plan.verdict?.note && <p className="text-ink-2"><span className="text-ink-3">your note · </span>{plan.verdict.note}</p>}
      {plan.verdict?.comments?.map((c, i) => (
        <p key={i} className="text-ink-2">
          <span className="text-ink-3">on {partName(c.section)} · </span>
          {c.text}
        </p>
      ))}
    </>
  );
  const decidedBar = (
    <div role="status" className={designDoc ? planFooterStatusClass : "col-span-full flex min-w-0 flex-col gap-0.5 text-sm"} data-testid="plan-decided" data-state={plan.state}>
      <p className={designDoc ? "truncate text-[13px]" : undefined} title={designDoc ? decidedLine : undefined}
        data-testid={closed ? "plan-closed" : undefined}>{decidedLine}</p>
      {!designDoc && verdictNotes}
    </div>
  );
  const quoted = (id: string) => `[id=${JSON.stringify(id)}]`;
  const TITLE = "[data-plan-title]";
  function resolvedMargin(decisionSections: ReadonlyMap<string, string>): MarginItem[] {
    const shownSections = new Set(textPlan.sections.map((s) => s.id));
    const resolvedBySection = new Map<string, PlanThreadDTO[]>();
    for (const t of threads) {
      if (t.kind !== "comment" || t.status !== "resolved") continue;
      const { anchor } = t;
      const section = anchor.kind === "decision" ? decisionSections.get(anchor.decision ?? "")
        : anchor.section?.startsWith("decision:") ? decisionSections.get(anchor.section.slice(9)) : anchor.section;
      const key = section && shownSections.has(section) ? section : "";
      const group = resolvedBySection.get(key);
      if (group) group.push(t);
      else resolvedBySection.set(key, [t]);
    }
    const resolverOf = (t: PlanThreadDTO) => {
      if (t.resolved_by === "person") return "you";
      const name = t.resolved_by && nameOf(t.resolved_by);
      return name && name !== "A teammate" ? name : t.resolved_by_name ?? undefined;
    };
    return [...resolvedBySection].map(([section, resolved]) => ({
      key: `resolved:${section}`, anchor: section ? quoted(`plan-title-${section}`) : TITLE,
      node: <ResolvedMarginNotes threads={resolved} resolverOf={resolverOf} canReopen={canResolve}
        busy={busy || !!historical} onReopen={(id) => void actions.resolve(id, false)} />,
    }));
  }
  /* The planning doc (design: plan-doc-redesign.html): the outline, the serif page with each
     decision inline at its section and the comments in the margin, and one bar along the bottom. */
  const forApproval = receivedPlan.version?.as_built ? "" : " for approval";
  const restoreBlocked = locked
    ? `Locked while ${frozen ? versionLabel : "a version"} is frozen${forApproval}.`
    : liveDraft && !liveRestore ? "The Library has a live draft and cannot restore a whole revision."
    : frozenText ? `${versionName(receivedPlan.version)} is frozen${forApproval}: choose Editing to start a new draft, then restore an earlier revision.` : undefined;
  const restoreRevision = source.restore && open && !readOnly && (teammate ? plan.can_edit : !!author)
    ? { blocked: restoreBlocked, busy, run: (rev: number, from: number) => write(() => source.restore!(rev, from)) }
    : undefined;
  const older = historical && historical.comparison.revision.rev !== plan.rev;
  const readerLead = <BackOwnsEscape.Provider value={!historyOpen}>{chrome?.lead}</BackOwnsEscape.Provider>;
  const versionControl = historyOpen ? <span className="truncate text-[12.5px] text-ink-2">
    {older ? `As it was on ${formatTime(new Date(historical.at * 1000), { weekday: "long", month: "long", day: "numeric", hour: "numeric", minute: "2-digit" })}` : "Latest version"}
  </span> : versionPicker;
  const historyActions = <>
    {!historyOpen && toolbarActions}
    <span className="ml-2 inline-flex items-center gap-2 empty:hidden">
      {historyOpen && historical && chrome?.exportPlan?.(historical.comparison.revision)}
      {source.history && <>
        <span ref={setRestoreHost} className="empty:hidden" />
        <button ref={historyButton} type="button" aria-pressed={historyOpen} data-testid="plan-rev"
          className={`${button} gap-2 text-xs aria-pressed:bg-here`} onClick={() => setHistoryOpen(!historyOpen)}>
          History {historyOpen && <kbd aria-hidden className="rounded border border-line-strong px-1 font-mono text-[10px] text-ink-2">Esc</kbd>}
        </button>
      </>}
    </span>
  </>;
  const historyPanel = source.history && <DocumentHistory enabled={historyOpen} key={plan.id} client={source.history}
    planId={plan.id} latest={plan.rev} refresh={historyVersion} restoreHost={restoreHost}
    nameOf={nameOf} choiceOf={choiceOf} restore={restoreRevision}
    onCompare={(comparison, at, original) => setHistorical(comparison ? { comparison, at, original } : null)} />;
  const viewedRevision = historical && <DocHistoryComparison key={historical.comparison.revision.rev}
    comparison={historical.comparison} title={plan.revisions?.find(r => r.rev === historical.comparison.revision.rev)?.title || plan.title}
    original={historical.original} zoom={{ level: docZoom.zoom, style: docZoom.bodyStyle }} />;
  const historyLayout = historyOpen ? "flex min-h-0 flex-1 flex-col @min-[900px]/history:flex-row" : "contents";
  const readerLayout = historyOpen ? "flex min-h-0 min-w-0 flex-1 flex-col" : "contents";

  function planningDoc() {
    const parts = spineParts(textPlan.sections);
    const placed = placeDecisions(parts, plan.decisions);
    const ordered = decisionsInOrder(parts, placed);
    const waiting = (d: PlanDecisionDTO) => open && !settled(d);
    const left = canPick ? ordered.filter(waiting) : [];
    const sectionIds = new Set(plan.sections.map((s) => s.id));
    const decisionSections = new Map([...placed].flatMap(([section, decisions]) => decisions.map((d) => [d.id, section] as const)));
    // Open notes sit beside their words, their decision's card, their section's title, or the plan's title.
    const home = (a: PlanAnchor | PlanThreadDTO["anchor"], thread?: number): { anchor: string; words?: boolean } => {
      const section = "section" in a ? a.section ?? "" : "";
      if (a.kind === "decision") return { anchor: quoted(`plan-decision-${a.decision}`) };
      if (section.startsWith("decision:")) return { anchor: quoted(`plan-decision-${section.slice(9)}`) };
      const onWords = a.kind === "text" && !("state" in a && a.state === "detached");
      // A comment being written sits at the words it is on, the overview's included.
      if (onWords && thread === undefined && (sectionIds.has(section) || section === LEDE)) return { anchor: "[data-sel]", words: true };
      if (!sectionIds.has(section)) return { anchor: TITLE };
      if (onWords) return { anchor: `[data-threads~="${thread}"]`, words: true };
      return { anchor: quoted(`plan-title-${section}`) };
    };
    const draftAt = draftStale ? { anchor: TITLE }
      : draft ? (draft.kind === "suggest" ? { anchor: quoted(`plan-title-${draft.section}`) } : home(draft.anchor)) : null;
    // Older hosts only say who asked. Their latest open overview note is the best available match.
    const requesting = new Set((gate?.reviewers ?? []).flatMap(({ sub, status }) => {
      if (!sub || status !== "changes_requested") return [];
      return [teammate ? sub === teammate.me ? "person" : sub : `teammate:${sub}`];
    }));
    const requestNotes = new Map<string, PlanThreadDTO>();
    for (const t of openThreads) {
      if (!requesting.has(t.author) || t.kind !== "comment" || t.question ||
          t.anchor.kind !== "section" || (t.anchor.section && t.anchor.section !== LEDE)) continue;
      const previous = requestNotes.get(t.author);
      if (!previous || t.at > previous.at || (t.at === previous.at && t.id > previous.id)) requestNotes.set(t.author, t);
    }
    // The comments button counts every unresolved thread in the margin, the person's unsent ones
    // included, and names whoever asked for changes in one of them.
    const isRequestNote = (t: PlanThreadDTO) => receivedPlan.gate?.change_request_threads === undefined
      ? requestNotes.get(t.author) === t : changeRequestThreads.has(t.id);
    const requestAuthors = openThreads.filter(isRequestNote).map((t) => t.author);
    const commentsButton = !raw && (
      <CommentsButton count={openThreads.length + pendingNotes.length} hidden={commentsHidden} onToggle={() => setCommentsHidden(!commentsHidden)} planHeading={planHeading}
        requests={{ count: requestAuthors.length, from: names(requestAuthors.map(nameOf)) }} />
    );
    // No note sits in the reading column: every one is in the page's margin, level with what it is on.
    const marginItems: MarginItem[] = raw ? [] : [
      ...resolvedMargin(decisionSections),
      ...pendingNotes.map((item) => {
        const { body } = item;
        const section = body.section ?? body.anchor?.section ?? "";
        return {
          key: item.client_id, node: <PendingNote item={item} />,
          anchor: body.anchor?.decision ? quoted(`plan-decision-${body.anchor.decision}`) : sectionIds.has(section) ? quoted(`plan-title-${section}`) : TITLE,
        };
      }),
      ...openThreads.map((t) => ({
        key: `t${t.id}`, thread: t.id, lit: activeThread === t.id, ...home(t.anchor, t.id),
        // A teammate's suggestions are the author's to judge, and a teammate resolves only their own comments.
        node: <div onClick={() => setFollowed({ thread: String(t.id) })}>
          <MarginNote thread={t} busy={busy} canJudge={!teammate && plan.state === "open"} canAccept={!frozenText} canReply={canComment} canResolve={canResolve(t)} actions={actions} lit={activeThread === t.id}
            request={isRequestNote(t)} supervisorReplying={isSupervisorReplying(t, plan, mentionScope)} />
        </div>,
      })),
      // A comment being written opens in the margin at its words.
      ...(draft && !railDraft && !draftInViewer && draftAt ? [{
        key: "draft", lit: true, ...draftAt,
        node: <DraftCard key={`${draft.kind}:${draft.where}`} draft={draft} number={Math.max(0, ...threads.map((t) => t.id)) + 1} stale={draftStale} busy={busy}
          text={drafting?.text ?? ""} pickedMentions={drafting?.pickedMentions} onText={setDraftReason} onSend={() => void sendDraft()} onCancel={() => setDrafting(null)} change={draftChange}
          className="grid gap-1.5 border-l border-line-strong pb-0.5 pl-[13px] pt-px font-sans text-[12.5px] leading-normal text-ink-2" />,
      }] : []),
    ];
    const body = (s: PlanSectionDTO) => (s.kind === "mermaid" || s.kind === "svg" ? figureOf(s) : textBody(s.id, s.title));
    const cards = (at: string) => (placed.get(at) ?? []).map((d) => (
        <DecisionCard key={d.id} decision={d} n={ordered.indexOf(d) + 1} of={ordered.length} open={open} canPick={canPick} disabled={busy} picked={chosen(d)} authorPicked={open && !!authorPick(d)} approver={approver} nameOf={(who) => who === "person" ? "You" : nameOf(who)}
          onPick={(o) => void pickOption(d.id, o)} onComment={canComment ? () => comment({ kind: "decision", decision: d.id }, decisionName(d.id)) : undefined}
          answers={canPick ? ownAnswers(d.id) : undefined} />
    ));
    const titleAside = (s: PlanSectionDTO) => {
      const here = editing?.section === s.id;
      return (here || mode === "editing") && <span className={`${aside} ml-3`}>{here ? (live ? "You are writing here · live" : "You are editing") : s.kind !== "mermaid" && s.kind !== "svg" && editControl(s.id, s.title)}</span>;
    };
    const nextUp = left.length > 0 && <span className="text-[13px] text-ink">
      {plural(left.length, "decision")} left. Next:{" "}
      <a href={`#plan-decision-${left[0].id}`} title={left[0].title} data-testid="plan-next-decision" className="text-ink underline" onClick={e => { e.preventDefault(); jump(left[0].id); }}>{left[0].title} ↓</a>
    </span>;
    const status = <div className="mt-3.5 grid gap-1.5">
      <DocStatus stage={stage} presentation={closed ? "closed" : undefined} status={stageStatus}
        byline={byline} reference={plan.reference} state={plan.state} held={policyHeld ? "policy" : undefined}
        bare={stage !== "Changes requested"} />
      {asBuilt}
      {pausedBanner}
      {shippedBanner}
      {gateNotes}
    </div>;
    const teammateBar = teammate && (
      <PlanFooterRow status={
        <div role="status" className={planFooterStatusClass} data-testid="plan-next" data-state={requestState ?? (left.length ? "open" : teammate.signedOff ? "signed" : "ready")} data-left={left.length}>
          {ownRequestActive ? <span className="text-[13px] text-ink">{requestStatus}</span> : left.length ? nextUp : <span className="text-[13px] text-ink">{
            plan.state === "approved" ? (unbuilt ? nothingToBuild : "The build started.") : teammate.signedOff ? `You approved rev ${plan.rev}.`
              : held ? `${authorName} queued the build. It starts ${whenApproved}.`
              : reviewBlocked ? reviewPrompt : teammate.rights.signOff ? `${authorName} can build once you approve.` : accessLine
          }</span>}
        </div>
      }>
          {/* The author on a host without the app: Build is the app's, so its place opens the doc there. */}
          {teammate.author === "person" && openInApp}
          {requestChanges}
          {(teammate.rights.signOff || teammate.signedOff) && (
            <LoadingButton className={teammate.signedOff ? button : main} busy={sending === "approve"} disabled={teammate.signedOff || !!historical || busy || reviewBlocked} data-testid="plan-sign-off"
              data-again="signoff" onClick={() => void signOff()}>Approve</LoadingButton>
          )}
      </PlanFooterRow>
    );
    // Who the build waits on, at the foot of the left column.
    const approvalsSummary = sheetGate && sheetGate.required > 0 && <span className="grid min-w-0 leading-[1.35]" data-waiting={outstanding.length}>
      <b className="truncate font-medium">{outstanding.length ? `Waiting on ${names(outstanding)}` : sheetGate.signed >= sheetGate.required ? "Review requirements met" : "Required approvals pending"}</b>
      <span className="text-ink-2">{`${sheetGate.signed} of ${sheetGate.required} required`}</span>
    </span>;
    return (
      <>
        {chrome && (
          // The Markdown view and a past revision have no section anchors to go to: the title is plain there.
          <ReaderBar planningDoc lead={readerLead} title={chrome.title} sections={raw || historical || historyOpen ? undefined : parts.map((p) => p.section)} scrollPane={doc}
            zoom={docZoom.controls} onJump={(id) => show(doc.current?.querySelector(quoted(`plan-${id}`)))} version={versionControl} presence={presence} actions={historyActions} queue={<QueueCount items={plan.outbox} />} comments={!historyOpen && commentsButton}
            modes={historyOpen ? undefined : { current: mode, picker: <ModeMenu modes={modes!} current={mode} allowed={modeAllowed} onPick={pickMode} markdown={{ pressed: raw, toggle: () => setRaw(!raw) }} draft={draftModes(`${quiet} w-full justify-start px-2 py-1.5 text-left text-[12.5px]`)}
              openInApp={host?.openInApp && (() => host.openInApp!())} /> }}
            share={!historyOpen && shareMenu} />
        )}
        {!chrome && presence && <div className="hidden">{presence}</div>}
        <div className={historyLayout}><div className={readerLayout}>
        <div ref={setStripHost} className="contents" />
        {typing && !historical && <FormatBar />}
        <PlanningDocFrame setHost={railWidth.setHost} folded={folded}>
          {!folded && (
            <PlanLeft plan={plan} settled={settled} chosen={chosen} jump={jump} rows={sheetRows} version={versionLabel}
              summary={approvalsSummary} approvedWork={approvedWork} workItem={workItem} />
          )}
          <div className={planBodyClass(folded)}>
          <div ref={doc} className={planScrollPane(folded)} data-testid="plan-doc" data-revision={plan.rev} data-mode={historical ? "viewing" : mode}
            onMouseUp={historical ? undefined : pick} onKeyUp={historical ? undefined : pick} onClick={historical ? undefined : followAnchor}>
            {viewedRevision || (
              // The page ends one bar's height above the bar, so its end reads as the end.
              // The text column and its margin of notes, which narrows with the text in a narrow window.
              // Paragraphs stop at 78ch (lines of up to 98 characters) beside the comments, 86ch (109)
              // with them hidden; everything else uses the column.
              <article className={planPageClass} data-testid="plan-page" data-comments={marginHidden ? "hidden" : "shown"}
                style={barHeight.height ? { paddingBottom: barHeight.height } : undefined}>
                <ThreadHover>
                <div className={planPageColumns(marginHidden)}>
                {/* A code block or table with no note beside it (data-wide, set by MarginNotes) runs across the gap and the margin. */}
                <div ref={page} data-testid="plan-column" className={planTextColumn(marginHidden)} data-zoom={docZoom.zoom} style={{ ...planTextMeasure(marginHidden), ...docZoom.bodyStyle }}>
                  <h1 ref={planHeading} data-plan-title className="m-0 min-w-0 [overflow-wrap:anywhere] font-serif text-[31px] font-semibold leading-[1.16] tracking-[-0.012em] text-ink [text-wrap:balance]">{plan.title}</h1>
                  {status}
                  {!teammate && !open && plan.state !== "approved" && verdictNotes && (
                    <section aria-label="Verdict notes" className="mt-3.5 grid gap-1 break-words font-sans text-sm">
                      {verdictNotes}
                    </section>
                  )}
                  {compactReview}
                  {raw ? <DocMarkdown plan={textPlan} state={markdownState} editorFor={(s, title) => live ? liveEditor(s, title, "source") : editing?.section === s ? editBox(title) : null} /> : <>
                  {plan.team_ended && <p className="m-0 mt-2 font-sans text-[12.5px] text-ink-2" data-testid="plan-team-ended">Your Team plan ended, so this is now a personal plan.</p>}
                  {textPlan.lede && (
                    <div id="plan-lede" className={`mt-[26px] grid gap-2.5 text-[18.5px] leading-[1.55] text-ink ${marginHidden ? "[--measure:803px]" : ""}`}>
                      {mode === "editing" && editing?.section !== LEDE && <span className={`${aside} justify-self-end`}>{editControl(LEDE, "the overview")}</span>}
                      {textBody(LEDE, "the overview")}
                    </div>
                  )}
                  {parts.map((p) => (
                    <section key={p.section.id} id={`plan-${p.section.id}`} data-spine={p.section.id} aria-labelledby={`plan-title-${p.section.id}`} className="mt-[46px] scroll-mt-14 border-t border-line pt-7">
                      <h2 className="relative m-0 mb-3.5 flex items-baseline justify-between font-serif text-[21.5px] font-semibold leading-[1.25] tracking-[-0.005em] text-ink">
                        <span aria-hidden className="absolute -left-9 top-[0.5em] font-mono text-[11.5px] font-normal leading-none text-ink-3 max-[900px]:-left-[26px]">{p.n}</span>
                        <span id={`plan-title-${p.section.id}`}>{p.section.title}</span>
                        {titleAside(p.section)}
                      </h2>
                      {body(p.section)}
                      {cards(p.section.id)}
                      {p.subs.map((s) => (
                        <div key={s.id} id={`plan-${s.id}`} role="region" aria-labelledby={`plan-title-${s.id}`}>
                          <h3 className="m-0 mb-2 mt-7 flex items-baseline justify-between font-serif text-base font-semibold leading-[1.3] text-ink">
                            <span id={`plan-title-${s.id}`}>{s.title}</span>
                            {titleAside(s)}
                          </h3>
                          {body(s)}
                          {cards(s.id)}
                        </div>
                      ))}
                    </section>
                  ))}
                  {cards("")}
                  </>}
                </div>
                {/* Notes at most 248px, so the wider paragraphs fit beside them in a wide window. */}
                {!marginHidden && <MarginNotes page={page} items={marginItems} reveal={revealDraft && draft ? "draft" : undefined} onRevealed={() => setRevealDraft(false)} className={planMarginClass} />}
                </div>
                </ThreadHover>
              </article>
            )}
            {highlightBar}
          </div>
          {!historyOpen && sharePanel}
          </div>
          <PlanBar folded={folded} panel={reviewerDraft} barRef={barHeight.setBar}>
        {teammate && <SignOffDelivery rev={frozen?.id ?? plan.rev} />}
        {footerNotes("px-6")}
        <footer className={planFooterClass} data-testid="plan-verdict" ref={verdict}>
          {draft?.kind === "suggest" ? suggestingBar : readOnlyStatus ? <PlanFooterRow status={readOnlyStatus}>{backToLatest}</PlanFooterRow>
            : live && (editing || raw) ? editingBar : teammate && !ownerHere ? teammateBar : open ? (
            <PlanFooterRow status={
              <div role="status" className={`${planFooterStatusClass} empty:hidden`} data-testid="plan-next" data-state={left.length ? "open" : "ready"} data-left={left.length} data-phase={versioned ? phase : undefined}>
                {left.length && !holding ? <>{unsentReason}{nextUp}</> : holding ? (
                  <div className="flex min-w-0 items-center gap-1.5 text-[13px] text-ink">
                    <span className="truncate" title={queuedSentence}>{queuedSentence}</span>
                    {withdraw}
                  </div>
                ) : typeof buildSentence === "string" && buildSentence && <span className="text-[13px] text-ink" title={buildSentence}>{buildSentence}</span>}
              </div>
            }>
              {builds ? <>
                {sendBack}
                {stepButton()}
              </> : <>{ownerHere && sendBack}{openInApp}</>}
            </PlanFooterRow>
          ) : plan.state === "approved" ? (
            <PlanFooterRow stacked={asBuiltWaits} status={
              <div role="status" className={planFooterStatusClass} data-testid="plan-next" data-state={unbuilt ? "as-built" : "approved"}>
                <span className="text-[13px] text-ink">{asBuiltWaits ? "An update to match the code is waiting for your approval." : unbuilt ? nothingToBuild : "Follow the work in the session."}</span>
              </div>
            }>
              {asBuiltActions}
              {/* Last, on the bottom line: it stays put while the actions beside it load, fail or wrap. */}
              {chrome?.onSession && <button type="button" className={`${button} shrink-0 self-end`} onClick={chrome.onSession}>Back to the session</button>}
            </PlanFooterRow>
          ) : <PlanFooterRow status={decidedBar}>{(followUp || ended) && sendBack}</PlanFooterRow>}
          {error && !net && <p role="alert" className="m-0 basis-full text-right text-xs text-fail">{error}</p>}
        </footer>
          </PlanBar>
        </PlanningDocFrame>
        </div>{historyPanel}</div>
      </>
    );
  }
  const earlierRefusals = <EarlierRefusals rev={plan.rev} signOffVersion={reviewVersion ?? plan.rev} />;
  // The open diagram full-window: its comments beside it, the one being written first.
  const closeViewer = () => {
    const was = viewing;
    setViewing(null);
    setHoveredPin(null);
    requestAnimationFrame(() => show(doc.current?.querySelector(`[data-diagram=${JSON.stringify(was ?? "")}]`), "nearest"));
  };
  const diagramViewer = viewed && (
    <DiagramViewer key={viewed.id} section={viewed} figure={figures.get(viewed.id) ?? 1} pins={pinsOf(viewed.id)} onClose={closeViewer}
      onComment={canComment ? commentOnDiagram : undefined}
      active={activeThread} onPinHover={setHoveredPin} onPinShow={followPin}
      rail={<>
        {draftInViewer && draft && <DraftCard key={JSON.stringify(draft.kind === "comment" ? draft.anchor : null)} draft={draft} number={Math.max(0, ...threads.map((t) => t.id)) + 1} stale={draftStale} busy={busy}
          text={drafting?.text ?? ""} pickedMentions={drafting?.pickedMentions} onText={setDraftReason} onSend={() => void sendDraft()} onCancel={() => setDrafting(null)} />}
        {diagramThreads(viewed.id).map((t) => (
          <div key={t.id} data-pin-thread={t.id} onMouseEnter={() => setHoveredPin(t.id)} onMouseLeave={() => setHoveredPin(null)}>
            <Thread thread={t} where={where(t)} busy={busy} can={open} accepts={!frozenText} actions={actions} onShow={() => followPin(t.id)}
              limits={teammate ? { reply: canComment, resolve: canResolve } : undefined}
              active={activeThread === t.id} judge={teammate ? authorName : undefined} supervisorReplying={isSupervisorReplying(t, plan, mentionScope)} />
          </div>
        ))}
      </>} />
  );
  if (designDoc) return <Mentions.Provider value={mentionScope}><ShowPlanChanges.Provider value={() => setHistoryOpen(true)}><div {...docZoom.rootProps} className="@container/history flex min-h-0 min-w-0 flex-1 flex-col outline-none">{earlierRefusals}{planningDoc()}{diagramViewer}</div></ShowPlanChanges.Provider></Mentions.Provider>;

  const resolvedNotes = raw || historical ? [] : resolvedMargin(new Map(plan.decisions.map((d) => [d.id, d.section ?? ""])));
  const visibleSections = new Set(plan.sections.map(s => s.id));
  if (textPlan.lede) visibleSections.add(LEDE);
  const anchored = raw || historical ? [] : openThreads.filter(t => t.anchor.section && visibleSections.has(t.anchor.section) && t.anchor.state !== "detached");
  const inlineThreads = new Set(anchored.map(t => t.id));
  function freeFormNotes(sectionId: string, children: ReactNode) {
    const notes = anchored.filter(t => t.anchor.section === sectionId).map(t => ({
      key: String(t.id), anchor: t.anchor.kind === "text" ? `[data-threads~="${t.id}"]` : null,
      node: <Thread thread={t} where={where(t)} busy={busy} can={open} accepts={!frozenText} actions={actions} onShow={() => showThread(t)}
        limits={teammate ? { reply: canComment, resolve: canResolve } : undefined}
        active={activeThread === t.id} judge={teammate ? authorName : undefined} supervisorReplying={isSupervisorReplying(t, plan, mentionScope)} />,
    }));
    return <Annotated notes={notes}>{children}</Annotated>;
  }

  return (
    <Mentions.Provider value={mentionScope}>
    <ShowPlanChanges.Provider value={() => setHistoryOpen(true)}>
      <div {...docZoom.rootProps} className="@container/history flex min-h-0 min-w-0 flex-1 flex-col outline-none">
      {earlierRefusals}
      {diagramViewer}
      {chrome && (
        <ReaderBar lead={readerLead} title={chrome.title} badges={chrome.badges} zoom={docZoom.controls} actions={historyActions} queue={<QueueCount items={plan.outbox} />}
          version={versionControl}
          presence={presence}
          markdown={historyOpen ? undefined : { pressed: raw, onToggle: () => setRaw((r) => !r) }}
          modes={historyOpen ? undefined : { current: mode, picker: <ModePicker modes={modes!} current={mode} allowed={modeAllowed} onPick={pickMode} draft={draftModes(`${quiet} px-2.5 py-0.5 text-xs`)} /> }}
          share={!historyOpen && shareMenu} />
      )}
      {!chrome && presence && <div className="hidden">{presence}</div>}
      <div className={historyLayout}><div className={readerLayout}>
      {(teammate || plan.state === "approved") && top}
      <div ref={setStripHost} className="contents" />
      {typing && !historical && <FormatBar hint={raw ? "The buttons write the Markdown for you: Bold wraps the selection in **." : undefined} />}
      <div ref={railWidth.setHost} className={`flex min-h-0 flex-1 ${folded ? "flex-col" : ""}`}>
        <div ref={doc} className="relative min-h-0 min-w-0 flex-1 overflow-auto" data-testid="plan-doc" data-revision={plan.rev} data-mode={historical ? "viewing" : mode} onMouseUp={historical ? undefined : pick} onKeyUp={historical ? undefined : pick} onClick={historical ? undefined : followAnchor}>
          {viewedRevision || (
            <article data-zoom={docZoom.zoom} className={resolvedNotes.length ? "flex gap-5 pr-5 max-[600px]:gap-3 max-[600px]:pr-3" : undefined}>
            <div ref={page} className={`flex min-w-0 flex-1 flex-col gap-5 pb-10 pl-14 pt-7 font-serif text-[15px] leading-[1.65] text-ink-2 ${resolvedNotes.length ? "max-[600px]:pl-8" : "pr-12"}`}
              style={docZoom.bodyStyle}>
            <div className="grid gap-3 font-sans">
              <h1 data-plan-title className="m-0 min-w-0 [overflow-wrap:anywhere] font-serif text-[28px] font-semibold leading-[1.2] tracking-[-0.01em] text-ink">
                {plan.title} {!reviewed && <DocReference reference={plan.reference} className="ml-1 font-sans" />}
              </h1>
              {compactReview}
              <DocStatus stage={stage} presentation={closed ? "closed" : undefined} status={stageStatus} line={statusLine}
                byline={byline} reference={reviewed ? plan.reference : undefined}
                brief={!!plan.ask} briefOpen={briefOpen} onBrief={() => setBriefOpen((o) => !o)}
                state={plan.state} held={policyHeld ? "policy" : undefined} />
              {asBuilt}
              {plan.team_ended && <p className="m-0 text-[12.5px] text-ink-2" data-testid="plan-team-ended">Your Team plan ended, so this is now a personal plan.</p>}
              {pausedBanner}
              {shippedBanner}
              {gateNotes}
              {plan.ask && briefOpen && (
                <p id="plan-ask" className="m-0 flex flex-wrap items-baseline gap-x-2 border-l-2 border-line-strong pl-3 text-[12.5px] text-ink-2" data-testid="plan-ask">
                  <span className="inline-flex items-center gap-1 text-ink-3"><BrindleAvatar small />What brindle understood:</span>
                  <span className="max-w-[78ch]">{plan.ask}</span>
                  {commentButton(() => comment({ kind: "section", section: "ask" }, partName("ask")), "Correct it")}
                </p>
              )}
            </div>
            {raw ? (
              <DocMarkdown plan={textPlan} state={markdownState} version={frozen ? versionLabel : undefined}
                editorFor={(s, title) => (live ? liveEditor(s, title, "source") : editing?.section === s ? editBox(title) : null)} />
            ) : <>
            {textPlan.lede && (
              <div id="plan-lede" className="grid gap-2.5">
                {mode === "editing" && editing?.section !== LEDE && <span className={`${aside} justify-self-end`}>{editControl(LEDE, "the overview")}</span>}
                {freeFormNotes(LEDE, textBody(LEDE, "the overview"))}
              </div>
            )}
            {plan.sections.map(section)}
            {plan.decisions.map((d, i) => {
              const mine = settled(d) ? (open ? "confirmed" : null) : !canPick ? `Not decided yet · ${approver ?? "the author"} picks` : d === next ? "yours to take next" : null;
              return (
                <section key={d.id} id={`plan-decision-${d.id}`} aria-labelledby={`plan-title-decision-${d.id}`} data-next={d === next || undefined} data-state={open && !settled(d) ? "undecided" : undefined} className={`grid gap-2.5 border-t border-line pt-4 ${canPick && !settled(d) ? "bg-here-block" : ""}`}>
                  <h3 className={heading}>
                    <span aria-hidden className={margin}>{plan.sections.length + i + 1}</span>
                    <span id={`plan-title-decision-${d.id}`}>{`Decision · ${d.title}`}</span>
                    <span className={aside}>{`decision ${i + 1} of ${plan.decisions.length}${mine ? ` · ${mine}` : ""}`}</span>
                  </h3>
                  <Decision decision={d} chosen={chosen(d) ?? (canPick ? d.mine ?? null : null)} open={canPick && !busy} onPick={(o) => void pickOption(d.id, o)} nameOf={nameOf} />
                  <p className="flex max-w-[70ch] flex-wrap items-baseline gap-x-2 font-sans text-[12.5px] leading-normal text-ink-3">
                    {d.challenge && <span>{`${d.mine ? "Against its own pick: " : ""}${d.challenge}`}</span>}
                    {commentButton(() => comment({ kind: "decision", decision: d.id }, decisionName(d.id)))}
                  </p>
                </section>
              );
            })}
            </>}
            </div>
              {resolvedNotes.length > 0 && <MarginNotes page={page} items={resolvedNotes} className={planMarginClass} />}
            </article>
          )}
        {!sharePanelOpen && (columnOpen ? (
          <Review plan={plan} accepts={!frozenText} inlineThreads={inlineThreads} resolvedInMargin={resolvedNotes.length > 0} tab={draft ? "comments" : tab} onTab={setTab} todo={todo} decided={decided} onJump={jump} where={where} draft={railDraft || draftInViewer ? null : draft} draftStale={draftStale} busy={busy}
            draftText={drafting?.text ?? ""} pickedMentions={drafting?.pickedMentions} onDraftText={setDraftReason}
            onDraftSend={() => void sendDraft()} onDraftCancel={() => setDrafting(null)} draftChange={draftChange}
            actions={actions} limits={teammate ? { reply: canComment, resolve: canResolve } : undefined} onShow={showThread} shared={sharedFiles} onCollapse={() => { setDrafting(null); collapse(true); }}
            active={activeThread} judge={teammate ? authorName : undefined}
            workItems={workItems} work={work} canLink={!teammate || canComment} />
        ) : (
          <ReviewStrip comments={openThreads.length} decisions={plan.decisions.length - decided} onOpen={() => collapse(false)} />
        ))}
          {highlightBar}
        </div>
        {!historyOpen && sharePanel}
        <ReviewRail {...railProps}>
      {teammate && <SignOffDelivery rev={frozen?.id ?? plan.rev} />}
      {footerNotes("px-4")}
      <footer className="grid shrink-0 gap-2 bg-canvas-2 px-4 py-3 [&_.flex]:flex-wrap" data-testid="plan-verdict" ref={verdict}>
        {draft?.kind === "suggest" ? suggestingBar : readOnlyStatus ? <div className="flex items-center justify-between gap-2">{readOnlyStatus}{backToLatest}</div>
          : live && (editing || raw) ? editingBar : reviewerDraft || (teammate && !ownerHere ? (
          <>
            <div className="grid min-w-0 gap-0.5" data-testid="plan-next" data-state={requestState}>
              {(teammate.rights.signOff || teammate.signedOff || next) && <span className="text-xs text-ink-3">{accessLine}</span>}
              <span className="flex items-center gap-2.5 text-sm font-semibold text-ink">
                <span className={`${label} text-[11px]`}>Next</span>
                <span className="truncate">{ownRequestActive ? requestStatus : next ? <a href={`#plan-decision-${next.id}`} onClick={e => { e.preventDefault(); jump(next.id); }}>{next.title} ↓</a> : teammate.signedOff ? `You approved ${versionLabel}` : teammate.rights.signOff ? reviewPrompt : accessLine}</span>
              </span>
              <span className="text-xs text-ink-3">{summary}</span>
            </div>
            <div className="flex items-center gap-2">
              {/* The author on a host without the app: Build is the app's, so its place opens the doc there. */}
              {teammate.author === "person" && openInApp}
              {requestChanges}
              {teammate.rights.signOff && !teammate.signedOff && (
                <LoadingButton className={main} busy={sending === "approve"} disabled={!!historical || busy || reviewBlocked} data-testid="plan-sign-off" data-again="signoff" onClick={() => void signOff()}>Approve</LoadingButton>
              )}
            </div>
          </>
        ) : open ? (
          <>
            <div className="grid min-w-0 gap-0.5" data-testid="plan-next" data-phase={versioned ? phase : undefined}>
              {(next || buildSentence) && <span className="flex items-center gap-2.5 text-sm font-semibold text-ink">
                <span className={`${label} text-[11px]`}>Next</span>
                <span>{next && !holding ? <>{unsentReason}<a href={`#plan-decision-${next.id}`} onClick={e => { e.preventDefault(); jump(next.id); }}>{next.title} ↓</a></> : buildSentence}</span>
              </span>}
              <span className="text-xs text-ink-3">
                {summary}
                {sharedFiles.size > 0 && <span className="text-ink">{`${summary ? " " : ""}${plural(sharedFiles.size, "file is", "files are")} in more than one worker.`}</span>}
              </span>
            </div>
            <div className="grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-1.5">
              {builds ? sendBack : <>{ownerHere && sendBack}{openInApp}</>}
              {/* One step at a time: Ask for approval, Approve, then Build. */}
              {builds && stepButton("col-start-3")}
            </div>

          </>
        ) : <>{decidedBar}{asBuiltActions}{(followUp || ended) && <div className="flex items-center gap-2">{sendBack}</div>}</>)}
        {error && !net && error !== gate?.unconfirmed?.message && <p role="alert" className="col-span-full text-xs text-fail">{error}</p>}
      </footer>
      </ReviewRail></div>
      </div>{historyPanel}</div>
      </div>
    </ShowPlanChanges.Provider>
    </Mentions.Provider>
  );
}
