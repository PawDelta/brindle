/* Who owns an approved shared plan and what this viewer may do about it, on a Library board card and
   in the plan reader (docs/design/plan-ownership/spec.md section 4; the approved mock is
   docs/design/plan-ownership/mock.html). The server's ownership block decides everything: the owner
   (or Unassigned), the build and the actions its `can` allows. Take it keeps the plan in Approved
   under the taker; Build claims it, and the column follows the server's build state. A refusal is
   said in place, on the card. Shown only by a daemon whose API has the ownership routes.

   A request's state (out, refused) and the replies applied over the records live in useOwnership,
   in the view that holds the records (DocsView), by Library document: a card that changes column,
   or a board re-listed under a scope, keeps them. */

import { Fragment, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { UNOWNED, type AnalysisDoc, type AnalysisDocDetail, type DaemonClient, type DocScope, type Job, type Plan, type PlanHandOver } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { speaksOwnership, speaksPlanParts } from "../../api/engine";
import type { DesignTaskDTO, PlanLastReleaseDTO, PlanOwnershipDTO, PlanOwnershipReplyDTO, PlanPartsDTO, SharePersonDTO } from "../../api/schema";
import { ReasonForm } from "../../components/ReasonForm";
import { button, field, main, quiet } from "../../components/ui";
import { libraryChanged, useLibraryChanges, useLibraryPlanChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { CloudLoginStatus, useCloudLogin } from "../Inbox/CloudSignIn";
import { isAsBuilt, stageOf, temporaryPlanReadFailure } from "./libraryStages";
import { Face } from "./parts";
import { givenName, useWho, type Who } from "./people";

/* A design's stage from its own detail, outside any person's queue. */
const stageOfDetail = (docId: string, detail: AnalysisDocDetail) => stageOf(docId, new Map(), detail);

/* `accountLogin`, where the client has it: brindle's own sign-in, offered by a refusal that says the person is signed out.
   The parts calls: called only for a plan the Library offers parts of (partsOf). */
export type OwnershipClient = Pick<DaemonClient, "takePlan" | "assignPlan" | "buildFromBoard" | "releasePlan" | "adminReleasePlan" | "designPeople">
  & Partial<Pick<DaemonClient, "accountLogin" | "movePlan" | "takeParts" | "putBackParts" | "offerParts">>;
type ViewerClient = Pick<DaemonClient, "meta" | "account">;
const METHODS = ["meta", "account", "takePlan", "assignPlan", "buildFromBoard", "releasePlan", "adminReleasePlan", "designPeople"] as const;

export type Viewer = { id: string | null; org: string | null };
export type Action = "take" | "assign" | "build" | "release" | "admin_release" | "move" | "take_part" | "put_back" | "offer_part";
/* What a release or an assign sent, so a refusal's choice (stop the workers, push or not) sends it again with that one change.
   `part`: the one part a request was about, whose row (PlanParts) says its refusal. */
export type Sent = PlanHandOver & { to?: string; part?: string };
/* `workers`: the ids a 409 "unpushed" named. `message`: the daemon's own text (why a push failed).
   `changedHands`: a 409 "conflict" that came with the plan's block (the owner the card showed had lost it
   by then); `holder` then names who has it now, null for nobody. `signedOut`: refused because nobody is
   signed in to brindle ("signed_out", or "not_entitled" while the account reads signed out, as the
   entitlement check refuses before the Library hears it). `takeOver`: a 409 "release_running" whose earlier
   release or assign brindle can't tell has ended, its record's token (the person may take it over). */
export type Refusal = { action: Action; code: string; holder: string | null; workers: string[]; message: string | null; sent: Sent; changedHands?: boolean; signedOut?: boolean; takeOver?: string };
/* A 409 "unpushed" answering a request that already asked to push: the push itself failed. */
const pushFailed = (r: Refusal) => r.code === "unpushed" && r.sent.push === true;
/* What a release or an assign that stopped workers did with them: the workers whose uncommitted edits
   were committed on their branch (`saved`) or went to the trash (`trashed`, with `entries`: the trash
   entry each one's went to, by worker, where the daemon named one), and the worktrees it left in place
   (`left`). Null when all three are empty. */
export type StoppedWork = { saved: string[]; trashed: string[]; entries: Record<string, string>; left: string[] };
const stoppedWork = (r: PlanOwnershipReplyDTO): StoppedWork | null => {
  const entries: Record<string, string> = {};
  for (const e of r.work_trashed_entries ?? []) if (e.worker && e.entry) entries[e.worker] = e.entry;
  const w = { saved: r.work_saved ?? [], trashed: r.work_trashed ?? [], entries, left: r.worktrees_left ?? [] };
  return w.saved.length || w.trashed.length || w.left.length ? w : null;
};
/* A card's request: the action out (its buttons disabled), the last refusal, said on the card, and
   what the last release or assign did with the workers it stopped. */
export type CardRequest = { busy: Action | null; refused: Refusal | null; stopped?: StoppedWork | null };
const IDLE: CardRequest = { busy: null, refused: null };

/* A reply applied over the record it was computed against: shown until the record itself changes
   (a fresh read of the Library), then the record speaks again. */
export type Applied = Map<string, { base: string; ownership: PlanOwnershipDTO }>;
export function effectiveOwnership(applied: Applied, docId: string, recorded?: PlanOwnershipDTO | null): PlanOwnershipDTO | null | undefined {
  const over = applied.get(docId);
  return over && over.base === recordKey(recorded) ? over.ownership : recorded;
}
/* The record a reply is applied over: its ownership and all it says of the parts, whose progress moves
   while nobody's claim does. A fresh read that differs in either speaks again. */
const recordKey = (o?: PlanOwnershipDTO | null) => o?.parts ? `${ownershipKey(o)}${JSON.stringify(o.parts)}` : ownershipKey(o);

/* The parts people may share out of a plan, or null: nothing approved yet, or a Library that doesn't offer them. */
export const partsOf = (design?: { features?: string[]; ownership?: PlanOwnershipDTO | null } | null): PlanPartsDTO | null =>
  (design?.features?.includes("plan_parts") && design.ownership?.parts) || null;

/* The board's means to act on ownership, by Library document. */
export interface Ownership {
  client: OwnershipClient;
  viewer: Viewer;
  repo?: string;
  /* The plan's block as this view shows it: a reply applied over the record it answered. */
  effective(docId: string, recorded?: PlanOwnershipDTO | null): PlanOwnershipDTO | null | undefined;
  request(docId: string): CardRequest;
  /* False when nothing was sent: another request about the plan is still out. */
  run(docId: string, action: Action, call: () => Promise<PlanOwnershipReplyDTO>, sent?: Sent): boolean;
  partsAvailable: boolean;
}

const viewerKey = (v: Viewer | null) => JSON.stringify(v ? [v.id, v.org] : null);

/* The ownership means for this client, or null: an older daemon (below the API with the routes), a
   client without the calls, or while the daemon has not said yet. `recorded` gives each document's
   block as last read, for telling a reply that arrives after the plan changed. */
export function useOwnership(client: Partial<OwnershipClient & ViewerClient>, repo?: string, recorded: (docId: string) => PlanOwnershipDTO | null | undefined = () => undefined): Ownership | null {
  const capable = METHODS.every((m) => typeof client[m] === "function");
  const full = client as OwnershipClient & ViewerClient;
  const [speaks, setSpeaks] = useState(false);
  const [partsAvailable, setPartsAvailable] = useState(false);
  const [viewer, setViewer] = useState<Viewer | null>(null);
  const [applied, setApplied] = useState<Applied>(() => new Map());
  const [requests, setRequests] = useState<Map<string, CardRequest>>(() => new Map());
  const appliedNow = useRef(applied);
  appliedNow.current = applied;
  const recordedNow = useRef(recorded);
  recordedNow.current = recorded;
  const out = useRef(new Set<string>());
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const readViewer = useCallback((): Promise<Viewer> => full.account(repo).then((a) => ({ id: a?.subject ?? null, org: a?.org_id ?? null })), [full, repo]);
  const learnViewer = useCallback((v: Viewer) => setViewer((had) => (viewerKey(had) === viewerKey(v) ? had : v)), []);

  useEffect(() => {
    setSpeaks(false);
    setPartsAvailable(false);
    if (!capable) return;
    let live = true;
    full.meta().then((meta) => { if (live) { setSpeaks(speaksOwnership(meta?.api_version)); setPartsAvailable(speaksPlanParts(meta)); } }, () => {});
    return () => { live = false; };
  }, [full, capable]);
  // Who is looking, read again with every change to the Library (an account or org switch included).
  const changes = useLibraryChanges();
  useEffect(() => {
    if (!capable) return;
    let live = true;
    readViewer().then((v) => { if (live) learnViewer(v); }, () => {});
    return () => { live = false; };
  }, [capable, readViewer, learnViewer, changes]);

  // A reply is only over the record it answered. Once another is read it is dropped, not just passed
  // over: the old record can come back (a Shipped mark undone elsewhere) and must show as read.
  useEffect(() => {
    const stale = [...applied].filter(([docId, over]) => {
      const block = recordedNow.current(docId);
      return block && ownershipKey(block) !== over.base;
    });
    if (!stale.length) return;
    setApplied((had) => {
      const next = new Map(had);
      for (const [docId, over] of stale) if (next.get(docId) === over) next.delete(docId);
      return next;
    });
  });

  const current = (docId: string) => effectiveOwnership(appliedNow.current, docId, recordedNow.current(docId));
  const setRequest = (docId: string, r: CardRequest) => setRequests((had) => new Map(had).set(docId, r));

  const run = (docId: string, action: Action, call: () => Promise<PlanOwnershipReplyDTO>, sent: Sent = {}) => {
    if (out.current.has(docId)) return false;
    out.current.add(docId);
    const base = ownershipKey(current(docId)), shown = recordKey(current(docId));
    // The answer goes over what was on screen when it was asked for: a part that moved on since then is
    // newer than the answer, and the re-read shows the rest.
    const apply = (ownership: PlanOwnershipDTO) => {
      if (recordKey(current(docId)) !== shown) return;
      const over = { base: recordKey(recordedNow.current(docId)), ownership };
      setApplied((had) => new Map(had).set(docId, over));
    };
    setRequest(docId, { busy: action, refused: null });
    // Who was signed in when the request started, and when its answer came: an unreadable one counts as someone else.
    const before = readViewer().catch(() => null);
    call().then((reply) => ({ reply, error: null as unknown }), (error: unknown) => ({ reply: null, error })).then(async ({ reply, error }) => {
      const refusedCode = error instanceof DaemonError ? error.code : null;
      const [was, now, account] = await Promise.all([before, readViewer().catch(() => null),
        refusedCode === "not_entitled" ? full.account(repo).catch(() => null) : null]);
      out.current.delete(docId);
      if (!mounted.current) return;
      if (now) learnViewer(now);
      // A lost race for a part names who won it, so it is said even when the list already shows them.
      const moved = refusedCode !== "part_taken" && ownershipKey(current(docId)) !== base;
      if (!was || !now || viewerKey(was) !== viewerKey(now) || moved) {
        setRequest(docId, IDLE);
        libraryChanged();
        return;
      }
      if (reply) {
        apply(reply.ownership);
        // Workers stopped for it: said on the card, through its own re-read, as a refusal is.
        const stopped = stoppedWork(reply);
        setRequest(docId, stopped ? { ...IDLE, stopped } : IDLE);
        if (stopped) noticeAt.current.set(docId, { read: recordedNow.current(docId), seen: null });
        libraryChanged();
        return;
      }
      const daemonError = error instanceof DaemonError ? error : null;
      const code = daemonError?.code ?? "failed";
      // The plan changed hands since the card was read: the Library sent its block as it is now. The card
      // shows it at once (and its re-read confirms it); the request is not sent again.
      const latest = code === "conflict" ? daemonError?.ownership : undefined;
      if (latest) apply(latest);
      const held = latest ? latest.owner : daemonError?.holder;
      const holder = held ? givenName(held.id, held.name) ?? "A teammate" : null;
      const signedOut = code === "signed_out" || (code === "not_entitled" && account?.signed_in === false);
      const takeOver = code === "release_running" ? daemonError?.takeOver : undefined;
      setRequest(docId, { busy: null, refused: { action, code, holder, workers: daemonError?.workers ?? [], message: daemonError?.message || null, sent, ...(latest ? { changedHands: true } : {}), ...(signedOut ? { signedOut } : {}), ...(takeOver ? { takeOver } : {}) } });
      // Show the plan as it now is. A missing checkout or unpushed work is refused on this machine before
      // any server write, so the block on screen is already its answer.
      const block = recordedNow.current(docId);
      const local = code === "not_cloned" || code === "unpushed";
      noticeAt.current.set(docId, { read: block, seen: local ? ownershipKey(current(docId)) : null });
      if (!local) libraryChanged();
    });
    return true;
  };

  /* A refusal, or what a release did with the workers it stopped, stays through its own re-read (the
     plan as the answer left it) and goes once the plan changes again: what it offered, such as Stop
     workers and release, or said, no longer applies. */
  const noticeAt = useRef(new Map<string, { read: unknown; seen: string | null }>());
  useEffect(() => {
    for (const [docId, mark] of noticeAt.current) {
      const r = requests.get(docId);
      if (!r?.refused && !r?.stopped) { noticeAt.current.delete(docId); continue; }
      const block = recordedNow.current(docId);
      const key = ownershipKey(current(docId));
      if (mark.seen === null) {
        if (block !== mark.read) mark.seen = key;
      } else if (key !== mark.seen) {
        noticeAt.current.delete(docId);
        setRequest(docId, IDLE);
      }
    }
  });

  return useMemo(() => !capable || !speaks || !viewer ? null : {
    client: full,
    viewer,
    repo,
    effective: (docId: string, rec?: PlanOwnershipDTO | null) => effectiveOwnership(applied, docId, rec),
    request: (docId: string) => requests.get(docId) ?? IDLE,
    run,
    partsAvailable,
  // `run` reads the records and replies through refs, and its viewer reads through `full` and `repo`.
  }, [capable, speaks, partsAvailable, viewer, full, repo, applied, requests]);
}

/* What a change of ownership looks like: who owns it, how they got it, the claim, the last release,
   the Shipped mark, the migration lock and who has which part. A reply computed against another of these is
   stale. Progress counts and `can` are not ownership. */
export function ownershipKey(o?: PlanOwnershipDTO | null): string {
  if (!o) return "none";
  return JSON.stringify([o.owner?.id ?? null, o.owner?.since ?? null, o.assigned?.at ?? null, o.build?.by.id ?? null, o.build?.at ?? null, o.last_release?.at ?? null, o.moved?.at ?? null, !!o.awaiting_owner_sync,
    ...(o.parts?.items ?? []).map((part) => [part.id, part.holder?.id ?? null, part.since ?? null])]);
}

/* The card's state, as the plan's table names them. */
export type OwnershipState = "awaiting-owner" | "unassigned" | "owned" | "claimed" | "building" | "shipped";
export function ownershipState(o: PlanOwnershipDTO): OwnershipState {
  if (o.moved?.stage === "shipped") return "shipped";
  if (o.build) return o.build.state;
  if (o.awaiting_owner_sync) return "awaiting-owner";
  return o.owner ? "owned" : "unassigned";
}

/* Whether anyone besides its owner has the document, as the daemon's _listed_plan_shared says it. */
export const sharedInLibrary = (d: Pick<AnalysisDoc, "scope" | "scopes"> & { shared_with?: DocScope[] }) =>
  (d.scope?.kind ?? "user") !== "user" || !!d.shared_with?.length
  || !!d.scopes?.some((s) => s.kind !== d.scope?.kind || s.id !== d.scope?.id);

/* Where a plan is marked shipped or moved back: one place at a time, for its card and its reader. `phase` is this
   Mac's, of a never-shared plan (undefined: the Library's alone; null: not read yet). No new mark anywhere while
   the plan is being updated here (a draft is open, or out for approval), which the Library can't see. The Library's own mark is undone there first; a
   mark made here is undone here; a new one is the Library's when it offers it, and never made here on a document
   others read, as they wouldn't see it, or may read (`shared`: also one not read yet). `behind`: the
   copy as read isn't the revision saved from here (`savedHere`), so the Library's mark would be refused: it isn't
   offered, and a new one is made here if it can be. `here`: the move this Mac offers, whose ownership block then offers none. */
export const behindHere = (read?: number | null, savedHere?: number | null) => savedHere == null || read !== savedHere;

export function shipsHere<O extends PlanOwnershipDTO | null | undefined>(phase: string | null | undefined, ownership: O, shared: boolean, behind = false): { here: "approved" | "shipped" | null; ownership: O } {
  const settled = phase === "approved" || phase === "building";
  const here = ownership && ownershipState(ownership) === "shipped" ? null
    : phase === "shipped" ? "approved"
    : settled && !shared && (behind || !ownership?.can?.move?.length) ? "shipped" : null;
  const move = here ? [] : (ownership?.can?.move ?? []).filter((to) => to !== "shipped" || phase === undefined || (settled && !behind));
  return { here, ownership: ownership?.can?.move && move.length !== ownership.can.move.length ? { ...ownership, can: { ...ownership.can, move } } : ownership };
}

/* The column the Library has the card in, which a move names as the one the viewer saw. */
function columnOf(o: PlanOwnershipDTO): "approved" | "building" | "shipped" {
  const state = ownershipState(o);
  if (state === "shipped") return "shipped";
  return state === "claimed" || state === "building" ? "building" : "approved";
}

export const isMine = (o: PlanOwnershipDTO | null | undefined, viewer: Viewer | undefined) =>
  !!o?.owner && !!viewer?.id && o.owner.id === viewer.id && ownershipState(o) !== "shipped";

/* Whether a card says anything about ownership beyond the actions `can` allows: only a plan that
   is approved, building or shipped (the stages that have an owner to show). */
export const showsOwner = (stage: string) => stage === "approved" || stage === "building" || stage === "shipped";

/* Whether a card needs its footer: an approved or building plan always has something to say;
   any other only an action it may take, a request out or a refusal. */
export function needsFooter(o: PlanOwnershipDTO, stage: string, request: CardRequest): boolean {
  if (request.busy || request.refused || request.stopped) return true;
  if (Object.values(o.can ?? {}).some((v) => (Array.isArray(v) ? v.length > 0 : v))) return true;
  return showsOwner(stage) && ownershipState(o) !== "shipped";
}

export const nameOf = (p: { id: string; name?: string | null } | null | undefined, viewer: Viewer | undefined, who: Who) =>
  !p ? "nobody" : viewer?.id && p.id === viewer.id ? "you" : givenName(p.id, p.name) ?? who(p.id);

const day = (at?: number | null) => (at ? new Date(at * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" }) : null);

/* "Owner: you · assigned by Sam", or Unassigned. */
export function OwnerLine({ ownership, viewer }: { ownership: PlanOwnershipDTO; viewer: Viewer }) {
  const who = useWho();
  const owner = ownership.owner;
  const state = ownershipState(ownership);
  if (!owner) {
    return (
      <span data-field="owner" data-state={state} className="flex items-center gap-1.5 text-xs text-ink-3">
        <span className="inline-grid h-4 w-4 place-items-center rounded-full bg-line text-[10px]" aria-hidden>–</span>
        <span>Unassigned</span>
      </span>
    );
  }
  const since = day(owner.since);
  return (
    <span data-field="owner" data-state={state} data-owner={owner.id} data-mine={isMine(ownership, viewer) || undefined} data-member={owner.member === false ? "false" : undefined}
      className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs text-ink-2">
      <Face sub={owner.id} name={viewer.id === owner.id ? "You" : givenName(owner.id, owner.name)} />
      <span>Owner: <b className="font-semibold text-ink">{nameOf(owner, viewer, who)}</b></span>
      {owner.member === false && <span className="text-ink-2">(no longer in the organization)</span>}
      {ownership.assigned && <span>· assigned by {nameOf(ownership.assigned.by, viewer, who)}</span>}
      {since && <span className="text-ink-3">· since {since}</span>}
    </span>
  );
}

/* Who marked the plan shipped, where someone did. */
export function ShippedBy({ ownership, viewer }: { ownership: PlanOwnershipDTO; viewer: Viewer }) {
  const who = useWho();
  const moved = ownership.moved;
  if (!moved) return null;
  return <span data-field="shipped-by" data-by={moved.by.id} className="text-xs text-ink-3">Shipped by {nameOf(moved.by, viewer, who)}</span>;
}

/* What a refusal says, by its code: who has the plan where the server named them, the checkout a
   Build needs, the running workers; every other code shares one line. */
export function refusalText(r: Refusal): string {
  const who = r.holder || "A teammate";
  if (r.signedOut) return "You're signed out of brindle. Sign in to use the Library, then try again.";
  switch (r.code) {
    case "taken": return `${who} took this a moment ago. Nothing changed for you.`;
    case "part_taken": return `${who} took this part a moment ago. Nothing changed for you.`;
    case "part_merged": return "This part is already merged.";
    case "part_unpushed": return "This part builds on merged work that isn't in the repository yet, so it can't change hands.";
    case "claimed": return `${who} is building this. Nothing changed for you.`;
    case "awaiting_owner_sync": return `Waiting for ${who}'s app to update before this plan can change hands.`;
    case "not_cloned": return "Clone this plan's repository on this machine, then press Build again.";
    case "task_running": return r.sent.part ? "This part is being worked on." : "Refused while a task is running. Stop the workers first.";
    /* The daemon's text names what holds the plan (which brindle process, since when, its last step). */
    case "release_running": return r.message || "This build is already being released or assigned. Wait for that to finish.";
    case "built_elsewhere": return r.message || "A newer version of this plan is being built from another copy of it.";
    case "not_synced": return r.message || "The Library doesn't have this version of the plan yet. Try again once it has synced.";
    case "conflict":
      if (r.action === "move") return "This card moved since you looked, so nothing was changed. Check it before trying again.";
      if (!r.changedHands) break;
      return r.holder ? `${r.holder} has this plan now, so nothing was changed. Check the card before trying again.`
        : "Nobody owns this plan now, so nothing was changed. Check the card before trying again.";
    case "not_approved":
      if (r.action !== "release") break;
      return "This plan's current revision isn't approved, so it can't be released. Get it approved first, or ask an org admin.";
    case "unpushed": {
      if (r.sent.part) return r.message || "This part's work couldn't be pushed, so it is still yours.";
      const named = r.workers.length ? r.workers.join(", ") : "Some workers";
      const them = r.workers.length === 1 ? "it" : "them";
      const verb = r.action === "assign" ? "assign" : "release";
      if (pushFailed(r)) return `${r.message || "The session branch couldn't be pushed."} ${named} still merged only on this machine. Try the push again, or ${verb} without ${them} (recorded unfinished).`;
      return `${named}: merged only on this machine's session branch, so the next builder can't see ${them}. Push the branch first, or ${verb} without ${them} (recorded unfinished).`;
    }
  }
  return "That didn't go through: the plan has changed or this isn't allowed now.";
}

/* brindle's own sign-in, from a refusal that says nobody is signed in: the browser sign-in the
   Inbox and the plan reader offer, and its progress. The person presses the action again once in. */
function OwnershipSignIn({ signIn }: { signIn(): Promise<Job> }) {
  const login = useCloudLogin(signIn);
  return (
    <span className="mt-1 grid justify-items-start gap-1">
      <button type="button" data-action="sign-in" disabled={login.busy} className={quiet} onClick={login.start}>Sign in with your browser</button>
      <CloudLoginStatus job={login.job} compact />
    </span>
  );
}

/* Whether Build takes the parts nobody has. A plan with no parts yet is built whole, as before. */
export const canBuildParts = (parts?: PlanPartsDTO | null): boolean => !!parts?.items?.length && !!parts.can?.build;

/* The revision Build sends. On a shipped plan the Library takes the newest approved one, `rev`, not the one
   that was built, which is what the parts and the build name. */
export const buildRevOf = (ownership: PlanOwnershipDTO, rev?: number | null): number | null =>
  (ownershipState(ownership) === "shipped" ? null : ownership.parts?.rev ?? ownership.build?.rev) ?? rev ?? null;

/* Build's own name: it takes only what is left once other people hold some parts. */
export const buildLabel = (parts: PlanPartsDTO | null | undefined, viewer: Viewer) =>
  parts?.items?.some(({ holder }) => holder && holder.id !== viewer.id) ? "Build the rest" : "Build";

/* The actions the server allows this viewer, each as the mock places them, and, on an approved or
   building plan, the line that says why it offers nothing. One request at a time per plan. */
export function OwnershipActions({ docId, ownership, parts, rev, asBuilt = false, means, approved, tasks, panelAsk, stale }: {
  docId: string;
  ownership: PlanOwnershipDTO;
  /* The plan's parts (partsOf), where they can be shared out: Build then takes those nobody has. */
  parts?: PlanPartsDTO | null;
  /* The plan's tasks, which name the workers a release stopped. */
  tasks?: DesignTaskDTO[] | null;
  /* The judged revision Build claims. */
  rev?: number | null;
  /* That revision records the plan as built (isAsBuilt): it has no Build. */
  asBuilt?: boolean;
  means: Ownership;
  /* The plan is approved, building or shipped: its status lines show. Otherwise only its actions. */
  approved: boolean;
  panelAsk?: ReactNode;
  /* The block is from an earlier read, being read again or that failed: no new mark on it. */
  stale?: boolean;
}) {
  const who = useWho();
  const { client, viewer, repo } = means;
  const { busy, refused: answer, stopped } = means.request(docId);
  const refused = answer?.sent.part ? null : answer;      // a part's own row says its refusal
  const store = useContext(StoreContext);      // a sign-in's progress is a job the store follows
  const [form, setForm] = useState<"assign" | "admin" | null>(null);
  const [people, setPeople] = useState<SharePersonDTO[] | "loading" | "failed" | null>(null);
  const [to, setTo] = useState("");
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  // A finished assign or admin release closes its form.
  const wasBusy = useRef(busy);
  useEffect(() => {
    if (wasBusy.current && !busy && !refused) setForm(null);
    wasBusy.current = busy;
  }, [busy, refused]);

  // A worker by its task's title, by its id only where no title is known.
  const titleOf = (id: string) => tasks?.find((t) => t.id === id)?.title || id;
  const named = (ids: string[]) => ids.map((id, i) => (
    <Fragment key={id}>{i > 0 && ", "}<span data-worker={id}>{titleOf(id)}</span></Fragment>
  ));
  // The trashed workers whose trash entry the daemon named, and those it couldn't (an older daemon).
  const restorable = stopped ? stopped.trashed.filter((id) => stopped.entries[id]) : [];
  const unnamed = stopped ? stopped.trashed.filter((id) => !stopped.entries[id]) : [];
  const can = ownership.can ?? {};
  const state = ownershipState(ownership);
  const mine = isMine(ownership, viewer);
  const buildRev = buildRevOf(ownership, rev);
  const run = (action: Action, call: () => Promise<PlanOwnershipReplyDTO>, sent?: Sent) => means.run(docId, action, call, sent);

  const take = () => run("take", () => client.takePlan(docId));
  const move = (to: "approved" | "shipped") => run("move", () => client.movePlan!(docId, to, columnOf(ownership), to === "shipped" ? rev : null));
  const movable = client.movePlan ? can.move ?? [] : [];
  const free = means.partsAvailable && canBuildParts(parts) && client.takeParts ? parts : null;
  const build = () => {
    if (buildRev == null) return;
    if (free) run("build", () => client.takeParts!(docId, buildRev));
    else run("build", () => client.buildFromBoard(docId, buildRev));
  };
  const builders = [...new Map((parts?.items ?? []).flatMap(({ holder }) => holder ? [[holder.id, holder] as const] : [])).values()];
  const otherBuilders = builders.filter((person) => person.id !== viewer.id);
  // The owner this card shows as the button is pressed: a release, an assign or an admin release names it, and
  // the Library refuses one whose plan someone else has by then (409 "conflict"). A refusal's choice sends the
  // owner its first request named, so a plan that changed hands meanwhile is refused again, never acted on.
  const shown = ownership.owner?.id ?? UNOWNED;
  // A release or an assign sends only the options it has: a refusal's choice adds one to what was sent.
  const release = (options: PlanHandOver = { expectedOwner: shown }) => run("release", () => client.releasePlan(docId, options), options);
  const assignTo = (who: string, options: PlanHandOver = { expectedOwner: shown }) =>
    run("assign", () => client.assignPlan(docId, who, options), { ...options, to: who });
  const assign = () => { if (to) assignTo(to); };
  /* Send the refused release or assign again, with `change` over what it sent. */
  const again = (r: Refusal, change: PlanHandOver) => {
    const { to: who, ...sent } = r.sent;
    if (r.action === "release") release({ ...sent, ...change });
    else if (r.action === "assign" && who) assignTo(who, { ...sent, ...change });
  };
  const handsOver = !!refused && (refused.action === "release" || (refused.action === "assign" && !!refused.sent.to));
  // A refused assign's choices go to the teammate it was refused for, named, whatever the picker shows since.
  const refusedTo = refused?.action === "assign" ? refused.sent.to : undefined;
  const refusedName = refusedTo && (viewer.id === refusedTo ? "me"
    : givenName(refusedTo, Array.isArray(people) ? people.find((p) => p.id === refusedTo)?.display_name : null) ?? "a teammate");
  const verb = refusedTo ? `assign to ${refusedName}` : "release";
  const without = `${refusedTo ? `Assign to ${refusedName}` : "Release"} without ${refused?.workers.length === 1 ? "it" : "them"}`;
  const adminRelease = (reason: string) => { if (reason) run("admin_release", () => client.adminReleasePlan(docId, reason, shown)); };
  const loadPeople = () => {
    setPeople("loading");
    client.designPeople(docId, {}, repo).then((got) => live.current && setPeople(got.people ?? []), () => live.current && setPeople("failed"));
  };
  const openAssign = () => {
    setForm("assign");
    setTo("");
    if (!Array.isArray(people) && people !== "loading") loadPeople();
  };

  const disabled = busy !== null;
  const btn = (action: Action, label: string, onClick: () => void, primary = false, name: string = action, held = false) => (
    <button type="button" data-action={name} data-busy={busy === action || undefined} disabled={disabled || held} className={primary ? main : button} onClick={onClick}>{label}</button>
  );
  const owner = ownership.owner;
  const lastRelease = ownership.last_release;
  const lines: { state: string; text: string }[] = [];
  if (approved) {
    if (state === "awaiting-owner") lines.push({ state: "awaiting-owner", text: "Waiting for the owner's app to update before it can change hands." });
    else if (state === "unassigned" && !can.take && !can.build && !can.assign) lines.push({ state: "no-actions", text: "Someone with edit access can take this, or assign it to you." });
    else if (state === "owned" && !mine && panelAsk === undefined) lines.push({ state: "owned-by-other", text: `${nameOf(owner, viewer, who)} owns this and has not started building.` });
    else if ((state === "claimed" || state === "building") && otherBuilders.length > 0) {
      const names = [...otherBuilders, ...builders.filter((person) => person.id === viewer.id)].map((person) => nameOf(person, viewer, who));
      lines.push({ state: "built-by-several", text: `${new Intl.ListFormat("en").format(names)} ${names.length === 1 ? "is" : "are"} building this.` });
    } else if ((state === "claimed" || state === "building") && !mine && !builders.length) lines.push({ state: "built-by-other", text: `${nameOf(owner, viewer, who)} is building this.` });
    else if (state === "claimed" && mine && !asBuilt) lines.push({ state: "claimed-not-started", text: "Build claimed, not started. Press Build again to pick it up." });
    if (lastRelease && !owner) {
      const done = lastRelease.done?.length ?? 0;
      const branches = lastRelease.branches?.length ?? 0;
      lines.push({ state: "released", text: `Released by ${nameOf(lastRelease.by, viewer, who)}: ${done} merged${branches ? `, ${branches} unfinished branch${branches === 1 ? "" : "es"} named for the next owner` : ""}.` });
      if (lastRelease.reason) lines.push({ state: "admin-reason", text: `An admin released it. Reason: ${lastRelease.reason}` });
      if (lastRelease.note) lines.push({ state: "release-note", text: `${lastRelease.reason ? "Note from the last holder" : "Their note"}: ${lastRelease.note}` });
    }
  }

  const others = Array.isArray(people) ? people.filter((p) => p.id !== owner?.id) : [];
  return (
    <div className={`flex flex-wrap items-center gap-1.5 text-xs text-ink-2${panelAsk !== undefined ? " w-full" : ""}`}
      data-field="ownership-actions" data-state={state} data-busy={busy ?? undefined}>
      {refused && (
        <span role="status" data-state="refused" data-code={refused.code} data-signed-out={refused.signedOut || undefined} data-workers={refused.workers.length ? refused.workers.join(" ") : undefined}
          data-push={pushFailed(refused) ? "failed" : undefined} className="basis-full text-fail">
          {refusalText(refused)}
          {refused.signedOut && client.accountLogin && store && <OwnershipSignIn signIn={() => client.accountLogin!(false)} />}
          {/* The holder of a running build may release or assign it once its workers stop: offered from the refusal itself. */}
          {handsOver && refused.code === "task_running" && (
            <button type="button" data-action={`${refused.action}-stop-workers`} disabled={disabled} className={`${quiet} ml-1`} onClick={() => again(refused, { stopWorkers: true })}>{`Stop workers and ${verb}`}</button>
          )}
          {/* An earlier release or assign brindle can't tell has ended holds the build: the person, who may know it stopped, takes it over. */}
          {handsOver && refused.code === "release_running" && refused.takeOver && (
            <button type="button" data-action={`${refused.action}-take-over`} disabled={disabled} className={`${quiet} ml-1`} onClick={() => again(refused, { takeOver: refused.takeOver })}>{`Take it over and ${verb}`}</button>
          )}
          {/* Merged work only on this machine's branch: push it first (again, after a failed push), or give the build up without it. */}
          {handsOver && refused.code === "unpushed" && (
            <>
              <button type="button" data-action={`${refused.action}-push`} disabled={disabled} className={`${quiet} ml-1`} onClick={() => again(refused, { push: true })}>{`${pushFailed(refused) ? "Push again" : "Push"} and ${verb}`}</button>
              <button type="button" data-action={`${refused.action}-without`} disabled={disabled} className={`${quiet} ml-1`} onClick={() => again(refused, { push: false })}>{without}</button>
            </>
          )}
        </span>
      )}
      {/* What the release or assign just done did with the workers it stopped. */}
      {stopped && (
        <span role="status" data-state="workers-stopped" className="grid basis-full gap-0.5">
          {stopped.saved.length > 0 && (
            <span data-field="work-saved" data-workers={stopped.saved.join(" ")}>Uncommitted edits saved on their branch: {named(stopped.saved)}.</span>
          )}
          {stopped.trashed.length > 0 && (
            <>
              <span data-field="work-trashed" data-workers={stopped.trashed.join(" ")} className="text-fail">Uncommitted edits couldn't be committed and went to the trash: {named(stopped.trashed)}.</span>
              {/* brindle keeps trashed worktrees: the CLI puts one back by its entry, named here where the daemon said it. */}
              {restorable.map((id) => (
                <span key={id} data-field="trash-restore-command" data-worker={id} className="text-ink-3">
                  To get {titleOf(id)} back, run <code data-entry={stopped.entries[id]} className="break-all">brindle trash restore {stopped.entries[id]}</code>.
                </span>
              ))}
              {unnamed.length > 0 && (
                <span data-field="trash-restore" data-workers={unnamed.join(" ")} className="text-ink-3">
                  To get them back, find them with <code>brindle trash list</code>, then run <code>brindle trash restore &lt;id&gt;</code>.
                </span>
              )}
            </>
          )}
          {stopped.left.length > 0 && (
            <span data-field="worktrees-left" className="text-fail">
              Worktrees left in place, as something was still in them:
              {stopped.left.map((path) => <code key={path} data-path={path} className="ml-1 break-all">{path}</code>)}
            </span>
          )}
        </span>
      )}
      {lines.map((l) => <span key={l.state} data-state={l.state} className="basis-full">{l.text}</span>)}
      {can.take && btn("take", "Take it", take, true)}
      {!asBuilt && (free || (can.build && buildRev != null)) && btn("build", buildLabel(free, viewer), build, mine || !can.take)}
      {movable.includes("shipped") && btn("move", "Mark shipped", () => move("shipped"), false, "move-shipped", stale)}
      {movable.includes("approved") && btn("move", "Undo shipped", () => move("approved"), false, "move-approved")}
      {panelAsk}
      {can.release && btn("release", "Release", () => release())}
      {panelAsk === undefined && can.assign && form !== "assign" && btn("assign", "Assign…", openAssign)}
      {can.admin_release && form !== "admin" && btn("admin_release", "Release as admin…", () => setForm("admin"))}
      {panelAsk === undefined && can.assign && form === "assign" && (
        <span className="flex basis-full flex-wrap items-center gap-1.5" data-field="assign-picker">
          {people === "failed" ? (
            <span role="status" data-state="people-failed" className="text-fail">
              Couldn't load your teammates.
              <button type="button" data-action="people-reload" className={`${quiet} ml-1`} onClick={loadPeople}>Try again</button>
            </span>
          ) : (
            <select aria-label="Teammate to assign this to" className={field} value={to} disabled={disabled || !Array.isArray(people)} onChange={(e) => setTo(e.target.value)}>
              <option value="">{Array.isArray(people) ? "Assign to…" : "Loading teammates…"}</option>
              {others.map((p) => <option key={p.id} value={p.id}>{viewer.id && p.id === viewer.id ? "Me" : givenName(p.id, p.display_name, p.email) ?? "A teammate"}</option>)}
            </select>
          )}
          <button type="button" data-action="assign-confirm" data-busy={busy === "assign" || undefined} disabled={disabled || !to} className={button} onClick={assign}>Assign</button>
          <button type="button" className={quiet} disabled={disabled} onClick={() => setForm(null)}>Cancel</button>
        </span>
      )}
      {can.admin_release && form === "admin" && (
        <ReasonForm label="Reason for the admin release" placeholder="Reason (required, audited)" required
          submit="Release" field="admin-release-form" action="admin-release-confirm" disabled={disabled}
          busy={busy === "admin_release"} onSubmit={adminRelease} onCancel={() => setForm(null)} />
      )}
    </div>
  );
}

const NO_ACTIONS = { take: false, assign: false, build: false, release: false, admin_release: false };

/* The plan reader's strip: "written by" and, when someone else has it, "owned by" (or "built by
   you" for a plan imported here), the banner on the author's copy once it changed hands, and the
   same actions as the board's card. Reads the design's detail for the block; nothing on a daemon
   without the routes or a plan with no ownership block. `onActive` says whether it offers its Build, so the
   author's reader offers this Build and not its own; `onShips` says whether the reader is to leave Mark and
   Undo shipped to the Library (shipsHere), as a new mark is until the document is read, and again while it is
   read anew or when that failed for now. A copy the Library refuses for good (deleted, say) leaves both here.
   `shippedOnly`: a session's reader, which has only the Library's Mark and Undo shipped of all this. */
export function ReaderOwnership({ client, docId, repo, readOnly = false, shippedOnly = false, onActive, onShips, localState, localPhase, localRev, onLastRelease }: {
  client: Partial<OwnershipClient & ViewerClient> & Pick<DaemonClient, "doc">;
  docId: string;
  repo?: string;
  /* An archived version is on screen: who has the plan is shown, with no actions on the live plan. */
  readOnly?: boolean;
  shippedOnly?: boolean;
  onActive?(active: boolean): void;
  onShips?(ships: boolean): void;
  /* The state of this machine's own copy of the plan, when it has one: the "taken" banner follows
     it (brindle closes a copy it no longer owns as `taken`). Without a copy, the server's block decides. */
  localState?: Plan["state"] | null;
  /* That copy's phase, while the plan was never shared; null until it is read. */
  localPhase?: Plan["phase"] | null;
  /* The document's revision holding that copy's version, as saved from here (shipsHere). */
  localRev?: number | null;
  /* The plan's last release as this strip shows it: the reader's timeline names an admin's reason from it. */
  onLastRelease?(release: PlanLastReleaseDTO | null): void;
}) {
  const who = useWho();
  const [read, setRead] = useState<{ docId: string; ownership: PlanOwnershipDTO | null; features?: string[]; rev: number | null; asBuilt: boolean; stage: string; tasks?: DesignTaskDTO[]; shared: boolean; asked: string } | null>(null);
  // The document and the read the Library refused for good: this person has no copy there to mark.
  const [gone, setGone] = useState<string | null>(null);
  const recorded = read?.docId === docId ? read.ownership : null;
  const means = useOwnership(client, repo, (id) => (id === docId ? recorded : null));
  // An action here asks the Library again (libraryChanged): this strip reads the plan again with it.
  const changes = useLibraryChanges();
  const planChanges = useLibraryPlanChanges(true);
  const asked = `${changes}|${planChanges}`;
  useEffect(() => {
    if (!means) return;
    let live = true;
    client.doc(docId, repo).then((d) => live && setRead({ docId, ownership: d.design?.ownership ?? null, features: d.design?.features, rev: d.design?.rev ?? null, asBuilt: isAsBuilt(d), stage: stageOfDetail(docId, d), tasks: d.tasks, shared: sharedInLibrary(d), asked }), (e) => {
      if (live && e instanceof DaemonError && e.code !== "account_changed" && !e.signIn && !temporaryPlanReadFailure(e)) setGone(`${docId}|${asked}`);
    });
    return () => { live = false; };
    // Read again when the gate opens or the Library changes, not on every new `means`.
  }, [client, docId, repo, !!means, changes, planChanges]);
  const { here, ownership } = shipsHere(localPhase, means?.effective(docId, recorded), !!read?.shared, behindHere(read?.rev, localRev));
  // Active only while this strip offers a Build itself (as OwnershipActions does): otherwise the reader keeps its own.
  const parts = means?.partsAvailable ? partsOf({ features: read?.features, ownership }) : null;
  const alone = localPhase !== undefined && gone === `${docId}|${asked}`;
  const active = !alone && !readOnly && !!means && !!ownership && !!read && !read.asBuilt
    && (canBuildParts(parts) || (!!ownership.can?.build && (ownership.build?.rev ?? read.rev) != null));
  // Before paint: the reader drops its own Build in the same commit that shows this one, never both at once.
  useLayoutEffect(() => { onActive?.(active); }, [active, onActive]);
  // An answer from before the last change can't say the plan is still nobody else's: no new mark here on it.
  const ships = alone ? false : read?.docId === docId ? !here || (here === "shipped" && read.asked !== asked) : localPhase !== "shipped";
  useLayoutEffect(() => { onShips?.(ships); }, [ships, onShips]);
  const lastRelease = (means && ownership?.last_release) || null;
  const releaseKey = lastRelease ? `${lastRelease.at}:${lastRelease.reason ?? ""}` : "";
  useEffect(() => { onLastRelease?.(lastRelease); }, [releaseKey, onLastRelease]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!means || !ownership || !read || alone) return null;
  const { viewer } = means;
  const approved = showsOwner(read.stage);
  const request = means.request(docId);
  const stale = read.asked !== asked;
  if (shippedOnly) {
    const move = ownership.can?.move ?? [];
    if (readOnly || (!move.length && !request.busy && !request.refused)) return null;
    return (
      <div data-testid="plan-ownership" data-state={ownershipState(ownership)} className="border-b border-line px-s3 py-2 text-xs text-ink-2">
        <OwnershipActions key={docId} docId={docId} ownership={{ ...ownership, can: { ...NO_ACTIONS, move } }} rev={read.rev} means={means} approved={false} stale={stale} />
      </div>
    );
  }
  const footer = !readOnly && needsFooter(ownership, read.stage, request);
  if (!approved && !footer) return null;
  const author = ownership.author;
  const owner = ownership.owner;
  const builder = ownership.build?.by;
  const builtHere = !!builder && builder.id === viewer.id && author.id !== viewer.id;
  const authorsCopy = localState != null ? localState === "taken" : author.id === viewer.id && !!owner && owner.id !== viewer.id;
  return (
    <div data-testid="plan-ownership" data-state={ownershipState(ownership)} className="flex flex-col gap-1.5 border-b border-line px-s3 py-2 text-xs text-ink-2">
      {approved && (
        <>
          <span data-field="byline" className="flex flex-wrap items-center gap-x-1.5">
            <span>written by {nameOf(author, viewer, who)}</span>
            {builtHere ? <span data-state="built-by-you">· built by you</span>
              : owner && owner.id !== author.id && <span data-state="owned-by">· owned by {nameOf(owner, viewer, who)}</span>}
          </span>
          {authorsCopy && (
            <span role="note" data-state="taken" className="text-ink-2">
              {`${owner ? `Owned by ${nameOf(owner, viewer, who)} now.` : "Released: nobody owns it now."} Your copy stays readable, with its history; it can no longer be revised or built here.`}
            </span>
          )}
          <OwnerLine ownership={ownership} viewer={viewer} />
          <ShippedBy ownership={ownership} viewer={viewer} />
        </>
      )}
      {footer && <OwnershipActions key={docId} docId={docId} ownership={ownership} parts={parts} rev={read.rev} asBuilt={read.asBuilt} means={means} approved={approved} tasks={read.tasks} stale={stale} />}
    </div>
  );
}
