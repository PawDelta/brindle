import { createContext, lazy, Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { DaemonClient, SharedDesign } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { liveReviewGate } from "../../api/liveReview";
import type { InboxItemDTO } from "../../api/schema";
import { Diagram } from "../Session/Visuals/DocDiagram";
import type { LiveCapability, LiveReviewState } from "../Session/Visuals/DocPresence";
import { DocText } from "../Session/Visuals/DocText";
import { LibraryNetworkNote, libraryNetwork } from "../Session/Visuals/LibraryNetwork";
import { useDoc } from "../Session/Visuals/PlanReader";
import { planAfterWrite, sharedPlanUnavailable, sharedSource } from "../Session/Visuals/docSource";
import { authorChoice, decisionDelivery, hasRequestedChanges, ownRequestState, reviewDecisions, reviewMoved, reviewRefusal, sharedReviewRights, useAcknowledgeDesignReceipts, validOption } from "../Session/Visuals/planReview";
import { useInboxDraft } from "./inboxDrafts";
import { itemKey } from "./items";
import { useInboxDesignRepo } from "./useInboxDesignRepo";

const DocPresence = lazy(() => import("../Session/Visuals/DocPresence").then(m => ({ default: m.DocPresence })));
const button = "btn btn-secondary text-xs";
const quiet = "btn btn-quiet text-xs";
const primary = "btn btn-primary text-xs";
const SUMMARY_SECTIONS = new Set(["goals", "proposed-design", "risks"]);
type Verdict = "approved" | "changes_requested";

export interface PlanReviewBodyProps {
  items: readonly InboxItemDTO[];
  senderName: string;
  client: Pick<DaemonClient, "sharedDesign" | "writeSharedDesign"> & Partial<Pick<DaemonClient, "visualLive" | "onBus" | "doc" | "libraryFolders" | "acknowledgeDesignReceipts">>;
  repoOf?(item: InboxItemDTO): string | null;
  sessionRootOf?(item: InboxItemDTO): string | null;
  onOpen?(item: InboxItemDTO): void;
  onSelect?(item: string | undefined): void;
  onReviewed(verdict: Verdict): void;
  triage: ReactNode;
  inactive?: boolean;
}

export function decisionCount(item: InboxItemDTO) {
  return item.decision_count != null && <span data-decision-count={item.decision_count}>{item.decision_count} {item.decision_count === 1 ? "decision" : "decisions"}</span>;
}

export function PlanReviewBody({ items, repoOf, sessionRootOf, onSelect, ...props }: PlanReviewBodyProps) {
  const [selected, setSelected] = useState(() => items.length === 1 ? itemKey(items[0]) : undefined);
  const item = items.length === 1 ? items[0] : items.find(i => itemKey(i) === selected);
  const current = item && itemKey(item);
  useEffect(() => {
    onSelect?.(current);
    if (items.length === 1) setSelected(current);
  }, [current, items.length, onSelect]);
  return <>
    {items.length > 1 && <div className="iq-people">{items.map(i => <div key={itemKey(i)}>
      {i.detail || "Plan"} {decisionCount(i)}
      <button type="button" className={quiet} disabled={i.doc == null} aria-expanded={i === item}
        onClick={() => setSelected(i === item ? undefined : itemKey(i))}>Review</button>
    </div>)}</div>}
    {item?.doc != null
      ? <ScopedPlanReview key={JSON.stringify([itemKey(item), item.doc])} item={item}
          repo={repoOf?.(item) ?? undefined} sessionRoot={sessionRootOf?.(item) ?? undefined} {...props} />
      : <div className="iq-acts">{item && decisionCount(item)}{props.triage}</div>}
  </>;
}

type Point = { title: string; text: string };
type Notes = Record<string, Point>;
type EditNotes = (notes: Notes) => Notes;
const EMPTY_NOTES: Notes = {};
const ReviewNotesContext = createContext<{
  drafts: Record<string, Notes>;
  update(key: string, edit: EditNotes): void;
} | null>(null);

/** Added notes belong to the open Inbox, including while its editor is collapsed. */
export function ReviewNotesProvider({ account, children }: { account: string | null; children: ReactNode }) {
  const [stored, setStored] = useState<{ account: string; drafts: Record<string, Notes> }>();
  const value = account ? {
    drafts: stored?.account === account ? stored.drafts : {},
    update(key: string, edit: EditNotes) {
      setStored(old => {
        const drafts = { ...(old?.account === account ? old.drafts : {}) };
        const updated = edit(drafts[key] ?? EMPTY_NOTES);
        if (Object.keys(updated).length) drafts[key] = updated;
        else delete drafts[key];
        return { account, drafts };
      });
    },
  } : null;
  useEffect(() => {
    setStored(old => old?.account === account ? old : undefined);
  }, [account]);
  return <ReviewNotesContext.Provider value={value}>{children}</ReviewNotesContext.Provider>;
}

type Submission = { id: string; rev: number; me: string; verdict: Verdict };

type ReviewProps = Omit<PlanReviewBodyProps, "items" | "repoOf" | "sessionRootOf" | "onSelect"> & {
  item: InboxItemDTO; repo?: string;
};

function ReviewHeading({ item, doc, reviewRev, onOpen }: Pick<ReviewProps, "item" | "onOpen"> & { doc?: SharedDesign | null; reviewRev?: number }) {
  return <header className="iq-plan-heading">
    <div className="min-w-0">
      <h3 className="m-0 text-sm font-semibold">{doc?.title || item.detail || "Plan"}</h3>
      <div className="iq-facts">{decisionCount(item)}{reviewRev != null && <span>Version {reviewRev}</span>}</div>
    </div>
    {onOpen && <button type="button" className={quiet} onClick={() => onOpen(item)}>Review in Library</button>}
  </header>;
}

function ScopedPlanReview({ sessionRoot, ...props }: ReviewProps & { sessionRoot?: string }) {
  const { client, item, repo, onOpen, triage } = props;
  const [orgVersion, setOrgVersion] = useState(0);
  const result = useInboxDesignRepo(client, String(item.doc), { repo, sessionRoot, orgVersion });
  if (result?.kind === "ready") return <InlinePlanReview {...props} repo={result.repo} />;
  return <div className="iq-plan-review">
    <ReviewHeading item={item} onOpen={onOpen} />
    {result?.kind === "failed"
      ? <p role="alert">{result.error} <button type="button" className={quiet} onClick={() => setOrgVersion(n => n + 1)}>Read again</button></p>
      : <p role="status">Opening plan…</p>}
    <div className="iq-acts">{triage}</div>
  </div>;
}

function InlinePlanReview({ item, client, repo, senderName, onOpen, onReviewed, triage, inactive }: ReviewProps) {
  const id = String(item.doc);
  const source = useMemo(() => sharedSource(client, id, repo), [client, id, repo]);
  const [readFailure, setReadFailure] = useState<unknown>(null);
  const observe = useCallback((read: () => void) => {
    const stop = client.onBus?.(event => {
      if (event.kind === "inbox.changed" || event.kind === "resnapshot") read();
    });
    window.addEventListener("online", read);
    return () => { stop?.(); window.removeEventListener("online", read); };
  }, [client]);
  const { doc, error: readError, writes } = useDoc(source, `${item.plan_version ?? ""}:${item.request_id ?? ""}:${inactive}`, setReadFailure, observe);
  const lastDoc = useRef<SharedDesign | null>(null);
  if (doc) lastDoc.current = doc;
  const [liveRead, setLiveRead] = useState<{ rev: number; me: string; review: LiveReviewState } | null>(null);
  const [liveCapability, setLiveCapability] = useState<LiveCapability>("unknown");
  const docRev = doc?.rev;
  const viewer = doc?.me;
  const onLive = useCallback((review: LiveReviewState | null) => {
    setLiveRead(review && docRev != null && viewer ? { rev: docRev, me: viewer, review } : null);
  }, [docRev, viewer]);
  const live = liveRead && liveRead.rev === docRev && liveRead.me === viewer ? liveRead.review : null;
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [pending, setPending] = useState<Submission | null>(null);
  const [confirmed, setConfirmed] = useState<Submission | null>(null);
  const [denied, setDenied] = useState<Submission | null>(null);
  const settled = useRef<string | null>(null);
  const attempt = useRef<{ payload: string; submission: Submission } | null>(null);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const connectLive = !!client.visualLive && !!(doc?.gate?.live || doc?.live || live);
  const needsFrozen = connectLive && liveCapability !== "unsupported";
  const frozen = live?.state.lock === "sign_off" && live.frozenTexts ? live.state.version : null;
  const reviewRev = frozen?.id ?? doc?.rev;
  const reviewPlan = doc && needsFrozen ? { ...doc, gate: liveReviewGate(doc.gate, live?.state ?? null) } : doc;
  // The relay owns sign-off totals, while the HTTP view carries explicit feedback threads.
  const request = doc && reviewRev != null ? ownRequestState(doc, reviewRev) : undefined;
  const signed = needsFrozen ? !!doc && !!frozen?.signOffs.includes(doc.me) : doc?.signed_off === true;
  const requestedChanges = !!reviewPlan && hasRequestedChanges(reviewPlan, reviewPlan.me, request);
  const approved = signed && !requestedChanges;
  const receipt = pending && doc?.me === pending.me && doc.outbox?.find(entry => entry.client_id === pending.id);
  const queuedApproval = doc?.outbox?.some(entry => entry.body.rev === reviewRev && entry.tail === "/sign-offs" &&
    (entry.state === "waiting" || entry.state === "sending" || entry.state === "waiting_on_text" || entry.state === "unconfirmed"));
  const queuedRequest = request === "pending" || doc?.outbox?.some(entry => entry.body.rev === reviewRev &&
    entry.tail === "/comments" && entry.body.request_changes && entry.state === "unconfirmed");
  const previousReview = useRef<{ me: string; rev: number } | null>(null);
  const [changed, setChanged] = useState(false);
  useEffect(() => {
    if (!doc || reviewRev == null) return;
    if (previousReview.current?.me === doc.me && previousReview.current.rev !== reviewRev) setChanged(true);
    previousReview.current = { me: doc.me, rev: reviewRev };
  }, [doc, reviewRev]);
  useEffect(() => {
    if (!pending || !doc || doc.me !== pending.me || reviewRev !== pending.rev || confirmed?.id === pending.id) return;
    if (receipt ? receipt.state === "sent" : pending.verdict === "approved" ? approved : request === "changes_requested") {
      setPending(null);
      setConfirmed(pending);
    }
  }, [approved, confirmed, doc, pending, receipt, request, reviewRev]);
  useEffect(() => {
    if (!confirmed || confirmed.id === settled.current || confirmed.rev !== reviewRev || confirmed.me !== doc?.me) return;
    settled.current = confirmed.id;
    onReviewed(confirmed.verdict);
  }, [confirmed, doc?.me, onReviewed, reviewRev]);
  useAcknowledgeDesignReceipts(client, doc, id, repo);

  async function write(send: () => Promise<SharedDesign>, submission?: Submission) {
    if (!doc || readError || checking || !writes.begin()) return;
    setBusy(true);
    setError(null);
    try {
      const result = await send();
      const next = planAfterWrite(doc, result, doc.me) as SharedDesign | null;
      writes.end(next);
      if (!mounted.current) return;
      if (!next) {
        setError(new Error("The Library did not confirm this for your account. Your draft is kept."));
        return;
      }
      if (submission) setPending(submission);
    } catch (e) {
      writes.end(null, ok => { if (mounted.current && ok) setChecking(false); });
      if (mounted.current) {
        setError(e);
        setChecking(true);
        if (submission && e instanceof DaemonError && e.status === 403) setDenied(submission);
      }
    } finally {
      if (mounted.current) setBusy(false);
    }
  }

  const net = libraryNetwork(readError ? readFailure : error);
  const failedDelivery = receipt && receipt.state === "refused";
  const refused = denied?.rev === reviewRev && denied?.me === doc?.me ? denied?.verdict
    : failedDelivery && receipt.code === "forbidden" && pending && pending.rev === reviewRev ? pending.verdict : undefined;
  const stillPending = !!pending && !failedDelivery && doc?.me === pending.me && reviewRev === pending.rev;
  const done = confirmed?.rev === reviewRev && confirmed?.me === doc?.me &&
    (confirmed?.verdict !== "approved" || !requestedChanges) ? confirmed?.verdict : null;
  const state = doc?.state === "cancelled" || doc?.state === "superseded" ? "Review withdrawn"
    : doc && (doc.state !== "open" || reviewPlan?.gate?.state === "closed") ? "Review closed"
    : approved || done === "approved" ? "Approved"
    : inactive ? "This review is no longer waiting on you."
    : doc && needsFrozen && !frozen ? "Waiting for a version to review"
    : stillPending || queuedApproval ? "Waiting for the Library to confirm your review"
    : null;
  const writable = !!doc && !readError && !state && !checking;
  const content = doc ?? lastDoc.current;

  return <div className="iq-plan-review">
    <ReviewHeading item={item} doc={doc} reviewRev={reviewRev} onOpen={onOpen} />
    {doc && connectLive && <Suspense fallback={null}>
      <DocPresence client={client as Required<Pick<DaemonClient, "visualLive">>} visual={id} isAuthor={false}
        name={doc.teammate_names?.[doc.me] ?? "Reviewer"} mode="viewing" stripHost={null} onState={onLive} onCapability={setLiveCapability} />
    </Suspense>}
    {net ? <LibraryNetworkNote state={net} className="iq-acts text-xs text-ink-2" buttonClassName={quiet} onTryAgain={writes.readAgain} />
      : readError ? <p role="alert">{sharedPlanUnavailable(readFailure) ?? readError} <button type="button" className={quiet} onClick={writes.readAgain}>Read again</button></p>
      : error && (!reviewMoved(error) || checking) ? <p role="alert">{reviewRefusal(error)}</p> : null}
    {(changed || (!!error && reviewMoved(error) && !checking)) && <p role="status">The review changed. Check the plan before sending your feedback.</p>}
    {failedDelivery && <p role="alert">{receipt.code === "forbidden" ? "The Library refused this for your account." : "The Library refused this review."} Your draft is kept.</p>}
    {state && <p role="status" data-state={inactive ? "inactive" : undefined}>{state}</p>}
    {request === "changes_requested" && !approved && <p role="status">Changes requested</p>}
    {queuedRequest && !inactive && !stillPending && <p role="status" data-state="request-pending">Waiting for the Library to confirm your change request</p>}
    {(stillPending || queuedApproval || queuedRequest) &&
      <button type="button" className={quiet} onClick={writes.readAgain}>Check delivery</button>}
    {busy && <p role="status">Sending…</p>}
    {!doc && !readError && <p role="status">Loading plan…</p>}
    {content && <ReviewContent key={content.me} visible={!!doc} plan={content} reviewRev={reviewRev ?? content.rev}
      frozenTexts={frozen ? live?.frozenTexts : null} senderName={senderName}
      item={item} busy={busy} writable={writable} requestActive={!!queuedRequest || request === "changes_requested" || done === "changes_requested"}
      triage={triage} confirmed={done} refused={refused}
      onVote={(decision, option) => { if (doc && writable) void write(() => source.vote(doc.rev, decision, option)); }}
      onVerdict={(verdict, text) => {
        if (!doc || !writable || reviewRev == null) return;
        const payload = JSON.stringify([doc.me, reviewRev, verdict, text]);
        const submissionId = !failedDelivery && attempt.current?.payload === payload ? attempt.current.submission.id : crypto.randomUUID();
        const submission = { id: submissionId, rev: reviewRev, me: doc.me, verdict };
        attempt.current = { payload, submission };
        void write(() => verdict === "approved"
          ? source.signOff!(doc.rev, frozen?.id, submissionId)
          : source.requestChanges!(reviewRev, { kind: "section", section: "lede" }, text, submissionId), submission);
      }} />}
    {!doc && <div className="iq-acts">{triage}</div>}
  </div>;
}

function ReviewContent({ visible, plan, reviewRev, frozenTexts, senderName, item, busy, writable, requestActive, triage, confirmed, refused, onVote, onVerdict }: {
  visible: boolean;
  plan: SharedDesign; reviewRev: number; frozenTexts?: Map<string, string> | null; senderName: string; item: InboxItemDTO;
  busy: boolean; writable: boolean; requestActive: boolean; triage: ReactNode; confirmed: Verdict | null | undefined; refused?: Verdict;
  onVote(decision: string, option: string): void; onVerdict(verdict: Verdict, text: string): void;
}) {
  const [editing, setEditing] = useState<{ section: string; title: string; rev: number } | null>(null);
  const [localNotes, setLocalNotes] = useState<Notes>(EMPTY_NOTES);
  const [requesting, setRequesting] = useState(false);
  const [warning, setWarning] = useState(false);
  const messageBox = useRef<HTMLDivElement>(null);
  const draftRevision = useRef(reviewRev);
  const noteKey = JSON.stringify([itemKey(item), plan.me]);
  const sharedNotes = useContext(ReviewNotesContext);
  const comments = sharedNotes ? sharedNotes.drafts[noteKey] ?? EMPTY_NOTES : localNotes;
  const setComments = (edit: EditNotes) => sharedNotes ? sharedNotes.update(noteKey, edit) : setLocalNotes(edit);
  const cleared = useRef<Verdict | null>(null);
  const message = useInboxDraft({ item: JSON.stringify([itemKey(item), plan.me, "review"]), revision: draftRevision.current });
  const rights = sharedReviewRights(plan);
  const canComment = writable && rights.comment && !busy;
  useEffect(() => {
    if (requesting) messageBox.current?.querySelector("textarea")?.focus();
  }, [requesting]);
  useEffect(() => {
    if (!confirmed) { cleared.current = null; return; }
    if (cleared.current === confirmed) return;
    cleared.current = confirmed;
    if (confirmed === "changes_requested") message.clear();
    setComments(() => EMPTY_NOTES);
    setRequesting(false);
  });
  if (!visible) return null;
  const decisions = reviewDecisions(plan);
  const points = [
    ...decisions.flatMap(decision => {
      const vote = validOption(decision, decision.confirmed);
      const option = decision.options.find(o => o.id === vote)?.label ?? decision.answers?.find(a => a.id === vote)?.text;
      return option ? [{ title: decision.title, text: `Your vote: ${option}` }] : [];
    }),
    ...Object.values(comments),
  ];
  const earlier = plan.threads?.filter(t => t.author === "person" && !t.question && t.rev < reviewRev) ?? [];
  const earlierApprovals = plan.sign_offs?.filter(s => s.sub === plan.me && s.rev < reviewRev) ?? [];
  const previous = Math.max(0, ...earlierApprovals.map(s => s.rev), ...earlier.map(t => t.rev));
  const change = [...new Set(plan.revisions?.filter(r => r.rev > previous && r.rev <= reviewRev).flatMap(r => r.changed ?? []))]
    .map(id => plan.sections.find(s => s.id === id)?.title ?? id);
  const heading = (section: string, title: string) => <div className="iq-plan-section-heading">
    <h4>{title}</h4>
    {rights.comment && writable && editing?.section !== section && <button type="button" className={quiet}
      disabled={!!editing || busy} onClick={() => setEditing({ section, title, rev: reviewRev })}>{comments[section] ? "Edit comment" : "Comment"}</button>}
  </div>;
  const note = (section: string, title: string) => <>
    {editing?.section === section && <ReviewComment key={section} previous={comments[section]?.text}
      draftKey={{ item: JSON.stringify([itemKey(item), plan.me, section]), revision: editing.rev }}
      onAdd={text => { setComments(old => ({ ...old, [section]: { title, text } })); setEditing(null); }}
      onCancel={() => setEditing(null)} />}
    {comments[section] && <div className="iq-plan-point">
      <p className="whitespace-pre-wrap">{comments[section].text}</p>
      {canComment && !editing && <button type="button" className={quiet} onClick={() => setComments(old => {
        const next = { ...old };
        delete next[section];
        return next;
      })}>Remove</button>}
    </div>}
  </>;
  const section = (id: string, title: string, content: ReactNode) => <section key={id} className="iq-plan-section">
    {heading(id, title)}{content}{note(id, title)}
  </section>;
  const textOf = (id: string, text: string) => frozenTexts?.get(id) ?? text;
  const drawSection = (part: SharedDesign["sections"][number], i: number) => section(part.id, part.title,
    part.kind === "svg" || part.kind === "mermaid"
      ? <Diagram section={{ ...part, markdown: textOf(part.id, part.markdown) }} figure={i + 1} source={{ title: plan.title, rev: reviewRev }} />
      : <DocText body={textOf(part.id, part.markdown)} />);
  const removed = editing && !((editing.section === "lede" && (textOf("lede", plan.lede) || !plan.sections.length)) ||
    (editing.section === "ask" && plan.ask) ||
    plan.sections.some(part => part.id === editing.section) || plan.decisions.some(decision => `decision:${decision.id}` === editing.section));
  return <>
    <div className="iq-plan-content">
      {previous > 0 && (!!change?.length || !!earlier.length) && <section className="iq-plan-section iq-plan-point">
        <h4>What changed since version {previous}</h4>
        {!!change?.length && <ul>{change.map((text, i) => <li key={i}>{text}</li>)}</ul>}
        {!!earlier.length && <><h5>Your earlier points</h5>{earlier.map(t => <p className="whitespace-pre-wrap" key={t.id}>{t.text}</p>)}</>}
      </section>}
      {decisions.map(decision => {
        const id = `decision:${decision.id}`;
        const author = authorChoice(decision, plan.author) ?? validOption(decision, decision.mine);
        const vote = validOption(decision, decision.confirmed);
        const delivery = decisionDelivery(plan, decision.id);
        const options = [...decision.options, ...(decision.answers ?? []).map(a => ({ id: a.id, label: a.text, detail: null }))];
        return section(id, decision.title, <>
          {decision.challenge && <p>{decision.challenge}</p>}
          <div className="iq-plan-options" role="radiogroup" aria-label={decision.title}>
            {options.map(option => <label key={option.id} className="iq-plan-option" data-voted={(vote ?? author) === option.id || undefined}>
              <input type="radio" name={JSON.stringify([itemKey(item), id])} checked={vote === option.id} disabled={!canComment}
                onChange={() => onVote(decision.id, option.id)} />
              <span>{option.label}{option.detail && <small className="block">{option.detail}</small>}</span>
              {author === option.id && <small>{senderName}’s pick</small>}
              {vote === option.id && <small>Your vote</small>}
            </label>)}
          </div>
          {delivery && delivery.state !== "sent" && <p role={delivery.state === "refused" ? "alert" : "status"} data-state={delivery.state}>
            {delivery.state === "refused" ? "The Library refused your vote." : "Waiting for the Library to confirm your vote."}
          </p>}
        </>);
      })}
      {textOf("lede", plan.lede) && section("lede", "Overview", <DocText body={textOf("lede", plan.lede)} />)}
      {plan.sections.map((part, i) => SUMMARY_SECTIONS.has(part.id) ? drawSection(part, i) : null)}
      <details>
        <summary>Plan details</summary>
        {plan.ask && section("ask", "The brief", <DocText body={plan.ask} />)}
        {plan.sections.map((part, i) => !SUMMARY_SECTIONS.has(part.id) ? drawSection(part, i) : null)}
        {!plan.lede && !plan.sections.length && section("lede", "Plan", <DocText body={plan.markdown} />)}
      </details>
      {removed && section(editing.section, editing.title, <p>This section was removed from the plan.</p>)}
      {requesting && !confirmed && <section className="iq-plan-draft">
        <h4>To {senderName}</h4>
        {points.map(({ title, text }, i) => <div key={i} className="iq-plan-point">
          <small>{title}</small><p className="whitespace-pre-wrap">{text}</p>
        </div>)}
        <div className="iq-box" ref={messageBox}><textarea {...message.textarea} aria-label="Review message"
          placeholder={points.length ? "Add a message (optional)" : "What should change?"} /></div>
        {warning && <p role="alert">There’s nothing to send. Add a message, vote, or comment first.</p>}
      </section>}
    </div>
    <div className="iq-acts iq-plan-actions">
      {requesting && !confirmed ? <>
        <button type="button" className={primary} data-primary disabled={!canComment || requestActive || !!editing || refused === "changes_requested"} onClick={() => {
          const text = [...points.map(p => `${p.title}\n${p.text}`), message.text.trim()].filter(Boolean).join("\n\n");
          if (!text) {
            setWarning(true);
            messageBox.current?.querySelector("textarea")?.focus();
          } else {
            setWarning(false);
            onVerdict("changes_requested", text);
          }
        }}>Send</button>
        <button type="button" className={quiet} disabled={busy} onClick={() => setRequesting(false)}>Cancel</button>
      </> : <>
        {rights.signOff && <button type="button" className={primary} disabled={!writable || busy || !!editing || refused === "approved"}
          onClick={() => onVerdict("approved", "")}>Approve</button>}
        {rights.comment && <button type="button" className={button} disabled={!canComment || requestActive || !!editing} onClick={() => setRequesting(true)}>Request changes</button>}
      </>}
      {editing && <span className="text-xs text-ink-3">Add or cancel your comment first.</span>}
      {triage}
    </div>
  </>;
}

function ReviewComment({ draftKey, previous, onAdd, onCancel }: {
  draftKey: Parameters<typeof useInboxDraft>[0]; previous?: string; onAdd(text: string): void; onCancel(): void;
}) {
  const draft = useInboxDraft(draftKey);
  const [edited, setEdited] = useState(false);
  const text = edited || draft.text ? draft.text : previous ?? "";
  const editor = useRef<HTMLDivElement>(null);
  useEffect(() => { editor.current?.querySelector("textarea")?.focus(); }, []);
  return <form onSubmit={event => {
    event.preventDefault();
    if (text.trim()) {
      onAdd(text.trim());
      draft.clear();
    }
  }}>
    <div className="iq-box" ref={editor}><textarea {...draft.textarea} aria-label="Your comment" value={text}
      onChange={event => { setEdited(true); draft.textarea.onChange?.(event); }} /></div>
    <div className="iq-acts">
      <button type="submit" className={button} disabled={!text.trim()}>Add comment</button>
      <button type="button" className={quiet} onClick={() => { draft.clear(); onCancel(); }}>Cancel</button>
    </div>
  </form>;
}
