/* Where each design stands, for the Library's list, board and sidebar counts. A design reaches
   five stages in turn (the board's columns): Drafting, In review (shared or awaiting review),
   Approved (it has a sign-off and its review is complete, or its plan was approved), Building (a task
   of its plan has started) and Shipped (marked so: merged tasks alone don't ship it). Building is
   read from the plan's tasks (GET /analysis-docs/{id} `tasks`, the plan's board on this machine).
   "Needs you" is not a stage but a mark over one: the person's own queue (the Inbox's
   review_requested / changes_requested cards, service/inbox.py) says what waits on them. The
   server's list carries none of this, so each design's detail is read once (loadRecords); the
   filter, the rows, the cards and the sidebar's counts all use these same functions. */

import type { AnalysisDoc, AnalysisDocDetail, DaemonClient, DesignVersion, DocScope, FolderGroup, LibraryFolder, TrackerLink, WorkItemLink } from "../../api/client";
import type { DesignTaskDTO, InboxItemDTO, RepoDTO } from "../../api/schema";
import type { LibraryStage, Route } from "../../routes";
import { speaksOwnership } from "../../api/engine";
import { DaemonError } from "../../api/errors";
import { sharedDoc, sharedWorkItems } from "../../api/libraryReads";
import type { ChatConvDTO, ChatOrderDTO } from "../../store/chat";

export type DesignReview = NonNullable<AnalysisDocDetail["design"]>;
/* What the Library reads from a design's detail. */
export type DesignRecord = Pick<AnalysisDocDetail, "design" | "tasks" | "threads" | "decisions" | "verdict" | "work_item" | "can_edit" | "can_comment">
  & Partial<Pick<AnalysisDocDetail, "scope" | "shared_with" | "plan_phase" | "as_built">>
  & { local_versions?: AnalysisDoc["local_versions"] | null }
  /* A never-shared plan being built or marked shipped, from its listed draft (it has no detail) or saved copy. */
  & { local?: "building" | "shipped"; /* Its last read failed for now: this is what the one before said. */ stale?: boolean };
/* The five stages a design reaches, in order: the board's columns. */
export type DesignStage = Exclude<LibraryStage, "needs-you">;
export const BOARD_STAGES: { id: DesignStage; label: string }[] = [
  { id: "drafting", label: "Drafting" },
  { id: "in-review", label: "In review" },
  { id: "approved", label: "Approved" },
  { id: "building", label: "Building" },
  { id: "shipped", label: "Shipped" },
];

/* What the person's own queue says of a design: asked to review it, asked for changes on it
   (its author), or told it was signed off. */
export type QueueMark = "review" | "changes" | "signed";
export type Queue = Map<string, QueueMark>;

/* The designs the person's own queue names, by library doc id. */
export function docQueue(inbox: InboxItemDTO[]): Queue {
  const queue: Queue = new Map();
  for (const item of inbox) {
    if (item.doc == null) continue;
    const id = String(item.doc);
    if (item.kind === "review_requested") queue.set(id, "review");
    else if (item.kind === "changes_requested" && queue.get(id) !== "review") queue.set(id, "changes");
    else if (item.kind === "signed_off" && !queue.has(id)) queue.set(id, "signed");
  }
  return queue;
}

/* What waits on the person in a design, or null: its review, or the changes asked of its author. */
export function needsYou(id: string, queue: Queue): "review" | "changes" | null {
  const mark = queue.get(id);
  return mark === "review" || mark === "changes" ? mark : null;
}

const live = (tasks?: DesignTaskDTO[] | null) => (tasks ?? []).filter((t) => t.state !== "cancelled");

/* The plan is as the code has it: this machine's copy says so, or the Library where there is none. */
export const isAsBuilt = (record?: Pick<DesignRecord, "as_built" | "design"> | null): boolean => !!(record?.as_built || record?.design?.as_built);

function approved(record?: DesignRecord | null): boolean {
  const design = record?.design;
  if (design?.as_built) return true;     // nobody signs an as-built version
  // The Library's ready flag says the required review is satisfied, even if no one had to sign.
  return !!(record?.verdict?.approved || (design?.ready && design.rev != null
    && design.sign_offs?.some((signer) => signer.rev === design.rev)));
}

/* ---------- Plan versions ---------- */

/* The plan a document belongs to: its source's ref when that is a plan id (v_…), else none. */
const planOf = (doc: AnalysisDoc): string | null => (doc.source?.ref?.startsWith("v_") ? doc.source.ref : null);

/* Whether a document is a plan, which has versions (a Draft before its first), as opposed to a
   written analysis that has none. */
export const isPlanDoc = (doc: AnalysisDoc, record?: DesignRecord | null): boolean =>
  planOf(doc) !== null || !!doc.plan_repo || !!doc.draft || versionLine(doc, record).latest !== null;

/* The newest version the server's list says a document has. */
const listedVersion = (doc: AnalysisDoc) => (doc.latest_version && doc.latest_version > 0 ? doc.latest_version : undefined);

export interface VersionLine {
  /* The plan's latest version, or null while it is a Draft (no version asked for yet). */
  latest: number | null;
  /* The list says a newer version than the detail read has reached. */
  newerPending: boolean;
  /* Earlier versions, newest first: all Archived. */
  archived: DesignVersion[];
}

/* Where a plan stands in its versions: the one row's "Version N" (or "Draft"), whether a newer one
   hasn't arrived in the detail yet, and the earlier versions kept under it. */
export function versionLine(doc: AnalysisDoc, record?: DesignRecord | null): VersionLine {
  const versions = record?.design?.versions ?? [];
  const withdrawn = new Set(versions.filter(v => v.state === "withdrawn").map(v => v.version));
  const active = [record?.design?.latest_version, ...versions.map(v => v.version)]
    .filter((n): n is number => typeof n === "number" && n > 0 && !withdrawn.has(n));
  const shown = active.length ? Math.max(...active) : undefined;
  const listNumber = listedVersion(doc);
  const listed = listNumber !== undefined && !withdrawn.has(listNumber) ? listNumber : undefined;
  const latest = shown ?? listed ?? null;
  const newerPending = shown !== undefined && listed !== undefined && listed > shown;
  const ownership = record?.design?.ownership;
  const author = ownership?.author?.id;
  const owner = ownership?.owner?.id;
  const builder = ownership?.build?.by?.id;
  const handedOff = author && owner && owner !== author;
  const builtByOther = author && builder && builder !== author;
  // A read detail has the newer word on local numbers, "none" (null) too: the list's can be from a cache.
  const local = record?.local_versions === undefined ? doc.local_versions : record.local_versions;
  if (local?.length && (latest === null || (!handedOff && !builtByOther))) {
    const [current, ...earlier] = local;
    return { latest: current.version, newerPending: false, archived: earlier.map(v => ({ ...v, state: "archived" })) };
  }
  const archived = versions.filter(v => latest !== null && v.version < latest && v.state !== "withdrawn");
  // A build claim alone leaves the author's local-only archives readable. The daemon's
  // merged list can predate this detail, so require the same Library numbers and revisions.
  if (builtByOther && !handedOff && latest !== null && !newerPending && local?.[0]?.version === latest) {
    const merged = new Map(local!.map(v => [v.version, v.rev]));
    const matches = versions.every(v => v.state === "withdrawn"
      ? !merged.has(v.version) : merged.get(v.version) === v.rev);
    if (matches && versions.some(v => v.version === latest)) {
      // Local-only rows use this machine's revisions, which can coincide with Library revisions.
      const numbers = new Set(versions.map(v => v.version));
      for (const v of local!) {
        if (v.version < latest && !numbers.has(v.version)) archived.push({ ...v, state: "archived" });
      }
    }
  }
  return { latest, newerPending, archived: archived.sort((a, b) => b.version - a.version) };
}

/* The plan's documents collapsed to one, the one at its latest version (the newest when tied); a
   document that is not a plan stays as it is. Order is kept. */
export function latestRows(docs: AnalysisDoc[], records: ReadonlyMap<string, DesignRecord> = new Map()): AnalysisDoc[] {
  // Compare Library copies by their Library numbers: one numbered only on this computer counts apart, so it never
  // beats them. A local number labels the winning row.
  const rank = ({ local_versions, ...doc }: AnalysisDoc): [number, number] => {
    const record = records.get(doc.id);
    const library = versionLine(doc, record && { ...record, local_versions: null }).latest;
    return library === null ? [0, local_versions?.[0]?.version ?? 0] : [1, library];
  };
  const changed = (d: AnalysisDoc) => d.updated_at ?? d.created_at ?? 0;
  const best = new Map<string, AnalysisDoc>();
  for (const d of docs) {
    const plan = planOf(d);
    if (!plan) continue;
    const kept = best.get(plan);
    if (!kept) { best.set(plan, d); continue; }
    const [a, b] = [rank(d), rank(kept)];
    if ((a[0] - b[0] || a[1] - b[1] || changed(d) - changed(kept)) > 0) best.set(plan, d);
  }
  return docs.filter((d) => {
    const plan = planOf(d);
    return !plan || best.get(plan) === d;
  });
}

export function stageOf(id: string, queue: Queue, record?: DesignRecord | null): DesignStage;
export function stageOf(doc: AnalysisDoc, queue: Queue, record?: DesignRecord | null): DesignStage | null;
export function stageOf(doc: string | AnalysisDoc, queue: Queue, record?: DesignRecord | null): DesignStage | null {
  if (typeof doc !== "string" && doc.archived) return null;
  const id = typeof doc === "string" ? doc : doc.id;
  // Marked shipped by hand: on a shared plan's block, or this machine's own for a never-shared one.
  if (record?.design?.ownership?.moved?.stage === "shipped" || record?.local === "shipped") return "shipped";
  if (record?.local === "building") return "building";
  // A shared plan's build, as the Library says: taking it leaves it Approved, Build moves it on.
  const build = record?.design?.ownership?.build;
  if (record?.plan_phase === "shipped" || build?.state === "shipped") return "shipped";
  if (build) return "building";
  // As the code has it and never built: a held task the session started by hand is no build of it.
  if (record?.as_built) return "approved";
  const tasks = live(record?.tasks);
  if (tasks.some((t) => t.state !== "queued")) return "building";
  const design = record?.design;
  if (queue.get(id) === "changes" && !record?.verdict?.approved) return "in-review";
  if (approved(record) || (!design && queue.get(id) === "signed")) return "approved";
  if (needsYou(id, queue) || record?.shared_with?.length || design?.reviewers?.length
    || design?.pending_reviewers?.length || design?.pending_policies?.length) return "in-review";
  return "drafting";
}

/* Whether a design is at the stage the sidebar picked ("needs-you" being the person's queue). */
export function atStage(stage: LibraryStage, doc: AnalysisDoc, queue: Queue, record?: DesignRecord | null): boolean {
  return stage === "needs-you" ? !doc.archived && needsYou(doc.id, queue) !== null : stageOf(doc, queue, record) === stage;
}

/* The count of designs at each stage (and waiting on the person), over the documents given. */
export function stageCounts(docs: AnalysisDoc[], queue: Queue, records: Map<string, DesignRecord>): Record<LibraryStage, number> {
  const counts: Record<LibraryStage, number> = { "needs-you": 0, drafting: 0, "in-review": 0, approved: 0, building: 0, shipped: 0 };
  for (const d of latestRows(docs.filter((doc) => !doc.archived), records)) {
    counts[stageOf(d.id, queue, records.get(d.id))]++;
    if (needsYou(d.id, queue)) counts["needs-you"]++;
  }
  return counts;
}

/* Whether each client's daemon last said it has the ownership routes. */
const spoke = new WeakMap<object, boolean>();

/* Each listed design's record (from its detail). A failed read is skipped: the design shows as Drafting.
   A shared plan's ownership block is kept only from a daemon whose API has the ownership routes
   (api/engine.ts speaksOwnership): below it the daemon still passes the server's block on, and the
   board, its columns and its counts behave as before. */
/* `generation`: read each design's record and work items once for the views that ask at it (api/libraryReads). */
export function temporaryPlanReadFailure(error: unknown): boolean {
  return error instanceof DaemonError && error.code !== "account_changed" &&
    (error.status === 0 || error.status === 429 || error.status >= 500);
}

export async function loadRecords(client: Pick<DaemonClient, "doc"> & Partial<Pick<DaemonClient, "libraryWorkItems" | "meta">>, docs: AnalysisDoc[], repo?: string, generation?: string,
  unavailable?: (id: string) => void): Promise<Map<string, DesignRecord>> {
  const saved = docs.filter((d) => !d.draft);
  const readDoc = (id: string) => generation === undefined ? client.doc(id, repo) : sharedDoc(client, id, repo, generation);
  const workItems = client.libraryWorkItems;
  const readWork = workItems && (generation === undefined ? workItems.bind(client)
    : (ids: string[], r?: string) => sharedWorkItems(client as Pick<DaemonClient, "libraryWorkItems">, ids, r, generation));
  // A failed read of the daemon's API keeps the last answer from this client, so cards don't jump column.
  const ownership = client.meta
    ? client.meta().then((m) => { const yes = speaksOwnership(m?.api_version); spoke.set(client, yes); return yes; }, () => spoke.get(client) ?? false)
    : Promise.resolve(false);
  const design = async (x: AnalysisDocDetail) => {
    if (!x.design?.ownership || await ownership) return x.design;
    const { ownership: _dropped, ...rest } = x.design;
    return rest;
  };
  const [got, work] = await Promise.all([
    Promise.all(saved.map((d) => readDoc(d.id).then(async (x): Promise<DesignRecord> => ({
      design: await design(x), tasks: x.tasks, plan_phase: x.plan_phase, as_built: x.as_built,
      threads: x.threads, decisions: x.decisions, verdict: x.verdict, work_item: x.work_item,
      can_edit: x.can_edit, can_comment: x.can_comment, scope: x.scope, shared_with: x.shared_with,
      local_versions: x.local_versions ?? null,
    }), (error) => {
      if (temporaryPlanReadFailure(error)) unavailable?.(d.id);
      return null;
    }))),
    // The linked work item is a nicety: a failed or refused read leaves the column empty, never the list.
    readWork ? loadWorkItems(readWork, saved.map((d) => d.id), repo) : Promise.resolve({}),
  ]);
  const records = new Map<string, DesignRecord>();
  for (const d of docs) {
    const phase = d.draft?.phase ?? d.plan_phase;
    if (phase === "building" || phase === "shipped") records.set(d.id, { local: phase });
  }
  saved.forEach((d, i) => {
    if (!got[i]) return;
    const record = { ...got[i], local: records.get(d.id)?.local };
    const mine = (work as Record<string, WorkSummary>)[d.id];
    records.set(d.id, mine?.epic ? { ...record, work_item: epicLink(mine.epic, mine.done, mine.total) } : record);
  });
  return records;
}

type WorkSummary = { epic: TrackerLink | null; done: number; total: number };
const WORK_BATCH = 50;
const WORK_ROUNDS = 20;

/* Every listed design's own item, 50 designs a request: the daemon reads only a few uncached ones per
   answer and names the rest, which are asked for again while that makes progress. A batch that fails
   leaves only its own designs without one. */
export async function loadWorkItems(read: NonNullable<DaemonClient["libraryWorkItems"]>, ids: string[], repo?: string): Promise<Record<string, WorkSummary>> {
  const out: Record<string, WorkSummary> = {};
  const batch = async (first: string[]) => {
    let ask = first;
    for (let round = 0; round < WORK_ROUNDS && ask.length; round++) {
      let got: Awaited<ReturnType<typeof read>> | undefined;
      try { got = await read(ask, repo); } catch { return; }
      if (!got) return;
      // This answer is authoritative for every design it was asked about: one it no longer lists (refused
      // or gone since an earlier page) must not keep the value an earlier page gave it.
      for (const id of ask) delete out[id];
      Object.assign(out, got.items ?? {});
      const next = got.remaining ?? [];
      if (next.length >= ask.length) return;
      ask = next;
    }
  };
  const batches: string[][] = [];
  for (let i = 0; i < ids.length; i += WORK_BATCH) batches.push(ids.slice(i, i + WORK_BATCH));
  await Promise.all(batches.map(batch));
  return out;
}

/* A design's own item as the list's and board's chip shows it: its key and the tracker's word for its state. */
export function epicLink(epic: TrackerLink, done: number, total: number): WorkItemLink {
  return {
    key: epic.display,
    state: epic.state ?? null,
    tone: epic.done ? "done" : epic.state ? "active" : null,
    title: total ? `${epic.display}: ${done} of its ${total} items done` : epic.display,
  };
}

/* The plan's progress once it is building: tasks merged, in review, and in all (cancelled ones left
   out). A plan built on another machine has no tasks here: its builder's published counts stand in. */
export function taskProgress(record?: DesignRecord | null): { merged: number; review: number; total: number } | null {
  const tasks = live(record?.tasks);
  const build = record?.design?.ownership?.build;
  if (tasks.length === 0 && build?.total) return { merged: build.merged ?? 0, review: 0, total: build.total };
  if (tasks.length === 0) return null;
  return { merged: tasks.filter((t) => t.state === "merged").length, review: tasks.filter((t) => t.state === "in review").length, total: tasks.length };
}

/* The record's sign-off rows: everyone who recorded a sign-off (with its revision), even if not
   on the reviewer list, then the listed reviewers who have not signed. `signed` is for the revision on screen. */
export function signOffRows(design?: DesignReview | null): { sub: string; role: string; rev?: number; signed: boolean }[] {
  if (!design) return [];
  const role = (sub: string) => { const r = design.reviewers?.find((x) => x.sub === sub); return r ? (r.required === false ? "optional" : "required") : "reviewer"; };
  const rows = (design.sign_offs ?? []).map((s) => ({ sub: s.sub, role: role(s.sub), rev: s.rev, signed: s.rev === undefined || s.rev === design.rev }));
  for (const r of design.reviewers ?? []) if (!rows.some((x) => x.sub === r.sub && x.signed)) rows.push({ sub: r.sub, role: role(r.sub), rev: undefined, signed: false });
  return rows;
}

/* A row's sign-offs: each reviewer once (signed on the revision on screen or not), and how many of
   the required ones have signed. Null for a design with no reviewers. */
export function signOffs(design?: Pick<DesignReview, "rev" | "reviewers" | "sign_offs"> | null): { people: { sub: string; signed: boolean; required: boolean }[]; signed: number; required: number } | null {
  const reviewers = design?.reviewers ?? [];
  if (!design || reviewers.length === 0) return null;
  const signedNow = (sub: string) => (design.sign_offs ?? []).some((s) => s.sub === sub && (s.rev === undefined || s.rev === design.rev));
  const people = reviewers.map((r) => ({ sub: r.sub, signed: signedNow(r.sub), required: r.required !== false }));
  const required = people.filter((p) => p.required);
  return { people, signed: required.filter((p) => p.signed).length, required: required.length };
}

/* Structured decisions drive the count. Extracted questions can restate decisions without identifying them. */
export function openItems(doc: AnalysisDoc, record?: DesignRecord | null): { threads: number; decide: number; questions: number } {
  const threads = (record?.design?.threads ?? record?.threads ?? []).filter((t) => t.status !== "resolved").length;
  const sharedDecisions = record?.design?.decisions;
  const decisions = sharedDecisions ?? record?.decisions ?? [];
  const questions = decisions.length ? 0 : doc.open_questions?.length ?? 0;
  if (approved(record)) return { threads, decide: 0, questions };
  const author = doc.created_by;
  const decide = sharedDecisions
    ? sharedDecisions.filter((d) => {
      if (!d.votes) return !d.confirmed;
      return !author || !Object.values(d.votes).some((voters) => voters.includes(author));
    }).length
    : decisions.filter((d) => !d.confirmed).length;
  return { threads, decide, questions };
}

/* ---------- Folders ---------- */

/* A scope as the daemon takes it: user, team:<id> or org:<id>. */
export const scopeSpec = (s: DocScope) => (s.kind === "user" ? "user" : `${s.kind === "org" ? "org" : "team"}:${s.id}`);

/* The Mine listing already belongs to the viewer. Team and org boards use the full Library. */
export function inBoardScope(scope: string, doc: AnalysisDoc, record?: DesignRecord): boolean {
  const shares = record?.shared_with ?? [];
  if (scope === "user") return !shares.some((s) => s.kind === "group" || s.kind === "org");
  return (doc.scope && scopeSpec(doc.scope) === scope) || shares.some((s) => scopeSpec(s) === scope);
}

/* A scope known only from a doc is told apart by the start of its id. */
export function scopeName(s: DocScope): string {
  if (s.kind === "user") return "Mine";
  return s.name || (s.kind === "org" ? "Enterprise" : `Team ${s.id.slice(0, 8)}`);
}

/* Add scopes in order, preferring names from the scopes list over bare IDs. */
export function withScopes(had: DocScope[], more: DocScope[]): DocScope[] {
  const seen = new Map(had.map((s) => [scopeSpec(s), s]));
  let changed = false;
  for (const s of more) {
    const was = seen.get(scopeSpec(s));
    if (!was || (s.name && !was.name)) {
      seen.set(scopeSpec(s), was ? { ...s, ...was, name: s.name, can_share: s.can_share ?? was.can_share } : s);
      changed = true;
    }
  }
  return changed ? [...seen.values()] : had;
}
/* A folder's key, as the route and the filter name it: its scope and its id. */
export const folderKey = (scope: DocScope, id: string) => `${scope.kind}:${scope.id}/${id}`;

/* A folder as the Library shows it: its key, name, the scope's spelling (to move a design into it),
   its repo (null when not known here) and whether only its creator sees it. */
export interface PlacedFolder {
  key: string;
  id: string;
  name: string;
  scope: DocScope;
  spec: string;
  repo: string | null;
  /* The account's default Designs folder, opened within this repo. */
  repoView?: boolean;
  private: boolean;
  created_at?: number | null;
}

export function placedFolders(groups: FolderGroup[]): PlacedFolder[] {
  return groups.flatMap(({ scope, folders }) => (folders ?? []).map((f: LibraryFolder) => ({ key: folderKey(scope, f.id), id: f.id, name: f.name, scope, spec: scopeSpec(scope), repo: f.repo ?? null, private: f.visibility === "private", created_at: f.created_at })));
}

/* The folder a design is in (its key), or null. */
export const folderOf = (record?: Pick<DesignRecord, "design"> | null): string | null => {
  const f = record?.design?.folder;
  return f && f.scope && f.id ? folderKey(f.scope, f.id) : null;
};

export function folderPlacement(folders: PlacedFolder[]) {
  const byKey = new Map(folders.map((folder) => [folder.key, folder]));
  // A first share goes into the owner's Designs folder. Prefer the repo's folder when it is known here.
  const defaults = new Map(folders.filter((folder) => folder.scope.kind === "user" && folder.name === "Designs")
    .map((folder) => [folder.repo, folder]));
  const personalDefault = defaults.get(null);
  return (doc: AnalysisDoc, record?: DesignRecord): PlacedFolder | undefined => {
    const filed = folderOf(record);
    const repo = doc.draft?.repo ?? doc.plan_repo;
    const folder = filed ? byKey.get(filed) : repo ? defaults.get(repo) ?? personalDefault : undefined;
    return folder && folder === personalDefault && repo ? { ...folder, repo, repoView: true } : folder;
  };
}

const folderGroupKey = (folder: PlacedFolder) => folder.repoView ? JSON.stringify([folder.key, folder.repo]) : folder.key;

/* The repo's name as the app knows it, else its folder's last part. */
export function repoName(root: string, repos?: Pick<RepoDTO, "name" | "repo_root">[] | null): string {
  return repos?.find((r) => r.repo_root === root)?.name ?? (root.replace(/\/+$/, "").split("/").pop() || root);
}

const changed = (d: AnalysisDoc) => d.updated_at ?? d.created_at ?? 0;
export const newestFirst = (docs: AnalysisDoc[]) => [...docs].sort((a, b) => changed(b) - changed(a));

/* Team chat r2 (spec.md 2 and 5.6): the order people gave the first three columns, kept by the server for the
   channel and saved whole. Building and Shipped follow the plan's tasks, so they keep newest first. */
export type OrderColumn = "drafting" | "in_review" | "approved";
export const ORDER_COLUMNS: Partial<Record<DesignStage, OrderColumn>> = { drafting: "drafting", "in-review": "in_review", approved: "approved" };

/* A column's cards in the stored order. A card the order doesn't name yet (new since the last move) comes first,
   newest first, so nothing new hides at the bottom. */
export function orderedColumn(docs: AnalysisDoc[], ids: string[]): AnalysisDoc[] {
  const at = new Map(ids.map((id, i) => [id, i]));
  const placed = docs.filter((d) => at.has(d.id)).sort((a, b) => at.get(a.id)! - at.get(b.id)!);
  return [...newestFirst(docs.filter((d) => !at.has(d.id))), ...placed];
}

/* One card's move within its column, as the person made it on the board as drawn: the card now sits just after
   ``after`` (null: first) and just before ``before`` (null: last) among the cards ``shown``. A move is kept as these
   neighbours rather than as a whole column, so it lands the same on an order that changed since (another member's
   move, a save of the person's own still on its way) and leaves alone every card it doesn't name, including the
   cards a filter hides from the board. */
export type CardMove = { column: OrderColumn; id: string; after: string | null; before: string | null; shown: string[]; local?: ReadonlySet<string> };

/* The move of a card to ``index`` in its own column as drawn (``shown``, or the stored column without it); null for a
   drop on another column, which the board refuses (a card changes column only by its stage). */
export function cardMove(order: ChatOrderDTO, id: string, from: string, to: string, index: number, shown?: string[]): CardMove | null {
  if (from !== to || !["drafting", "in_review", "approved"].includes(from)) return null;
  const column = from as OrderColumn;
  const drawn = shown ?? order.columns?.[column] ?? [];
  const rest = drawn.filter((x) => x !== id);
  const at = Math.min(Math.max(0, index), rest.length);
  return { column, id, after: rest[at - 1] ?? null, before: rest[at] ?? null, shown: drawn };
}

/* ``order`` with ``move`` made on it. The column is the stored one with the cards shown that it doesn't name yet in
   front, where the board drew them (so a new card keeps the place it was shown at); the moved card goes just after
   its neighbour above, else just before its neighbour below, and every other card keeps its place. The version
   stays the one ``order`` has: the save sends it as if_version. */
export function applyMove(order: ChatOrderDTO, move: CardMove): ChatOrderDTO {
  const stored = order.columns?.[move.column] ?? [];
  const named = new Set(stored);
  const ids = [...move.shown.filter((x) => !named.has(x)), ...stored].filter((x) => x !== move.id);
  const after = move.after === null ? -1 : ids.indexOf(move.after);
  const before = move.before === null ? -1 : ids.indexOf(move.before);
  const at = after >= 0 ? after + 1 : before >= 0 ? before : move.after === null ? 0 : ids.length;
  ids.splice(at, 0, move.id);
  const columns = { drafting: [], in_review: [], approved: [], ...order.columns, [move.column]: ids };
  // A whole-order save (including after a conflict) mustn't repeat previously leaked local IDs.
  const local = move.local;
  if (local?.size) {
    for (const column of ["drafting", "in_review", "approved"] as const) {
      columns[column] = columns[column].filter((id) => !local.has(id));
    }
  }
  return { ...order, columns };
}

/* The order after a card moves to ``index`` in its own column as drawn (``shown``); null for a drop on another
   column. See cardMove and applyMove. */
export function moveCard(order: ChatOrderDTO, id: string, from: string, to: string, index: number, shown?: string[]): ChatOrderDTO | null {
  const move = cardMove(order, id, from, to, index, shown);
  return move && applyMove(order, move);
}

/* The Library board with one plan's card lit, in a channel's order where the plan was named (a source of
   @brindle's answer). */
export const planCardRoute = (conv: string | undefined, plan: string): Route => ({ screen: "knowledge", view: "docs", ...(conv ? { conv } : {}), card: plan });

/* r2 (UC-46): the board's order is a channel's. The channels a board can show the order of: the person's live
   channels that link this Library's repository (`repo`, its root on this machine), in the sidebar's order. With
   no repository, none: a channel linking some other repository's work has no claim on this board (a channel
   the board was opened from still shows its order). */
export type BoardChannel = { conv: string; name: string };
export function boardChannels(convs: Record<string, ChatConvDTO>, order: string[], repo?: string | null): BoardChannel[] {
  if (!repo) return [];
  return order.map((id) => convs[id]).filter((c): c is ChatConvDTO => !!c && c.type === "channel" && !c.ended_at
    && c.state !== "archived" && (c.links ?? []).some((l) => l.repo_root === repo))
    .map((c) => ({ conv: c.conv, name: c.name || c.conv }));
}

/* Which channel's order the board shows (`channels`: those linking this Library's repository): the person's
   pick in the switcher while it is one of them (a pick made for another repository no longer counts), else the
   channel the board was opened from (`opened`, shown whatever it links), else the
   last channel opened on this device when it is one of them, else the first; null when there is none (the board
   then has no order: no arrows, no note). */
export function boardChannel(picked: string | null | undefined, opened: string | null | undefined, last: string | null,
  channels: BoardChannel[]): string | null {
  const among = (conv: string | null | undefined) => !!conv && channels.some((c) => c.conv === conv);
  if (among(picked)) return picked!;
  if (opened) return opened;
  if (among(last)) return last;
  return channels[0]?.conv ?? null;
}

/* Team chat l2 (UC-48): whether a board card offers Ask a teammate, a request to take the plan. Only a shared
   plan with no build yet: before approval there is nothing to take, and once building someone has it; a draft
   kept on this Mac is one a teammate could never open. */
export const asksTeammate = (doc: AnalysisDoc, stage: DesignStage, record?: DesignRecord | null): boolean =>
  stage === "approved" && !doc.draft && !doc.local_only && isPlanDoc(doc, record);

/* The sidebar's folders, grouped by repo: each repo with its folders, newest first (a folder by the
   last change to a design in it, else when it was made; a repo by its newest folder). Folders
   whose repo this machine doesn't know are grouped under their scope's name. */
export interface FolderTree {
  /* A repo's root, or the scope's spelling for folders without one. */
  key: string;
  label: string;
  repo: string | null;
  count: number;
  folders: (PlacedFolder & { count: number })[];
}

export function folderTree(folders: PlacedFolder[], docs: AnalysisDoc[], records: Map<string, DesignRecord>, repos?: Pick<RepoDTO, "name" | "repo_root">[] | null, repoViews = true): FolderTree[] {
  const inFolder = new Map<string, AnalysisDoc[]>();
  const trees = new Map<string, FolderTree & { latest: number }>();
  const place = folderPlacement(folders);
  const repoFolders = new Map<string, PlacedFolder>();
  const countIn = (key: string, doc: AnalysisDoc) => inFolder.set(key, [...(inFolder.get(key) ?? []), doc]);
  for (const d of docs) {
    const folder = place(d, records.get(d.id));
    if (folder) {
      countIn(folder.key, d);
      if (repoViews && folder.repoView) {
        const key = folderGroupKey(folder);
        repoFolders.set(key, folder);
        countIn(key, d);
      }
    }
    const repo = d.draft?.repo ?? d.plan_repo;
    if (repo && !folder?.repo) {
      const tree = trees.get(repo) ?? { key: repo, label: repoName(repo, repos), repo, count: 0, folders: [], latest: 0 };
      tree.count++;
      tree.latest = Math.max(tree.latest, changed(d));
      trees.set(repo, tree);
    }
  }
  const latest = (f: PlacedFolder) => Math.max(f.created_at ?? 0, ...(inFolder.get(folderGroupKey(f)) ?? []).map(changed));
  for (const f of [...folders, ...repoFolders.values()]) {
    const key = f.repo ?? f.spec;
    const label = f.repo ? repoName(f.repo, repos) : f.scope.kind === "user" ? "My folders" : f.scope.name || (f.scope.kind === "org" ? "Organization" : "Team");
    const tree = trees.get(key) ?? { key, label, repo: f.repo, count: 0, folders: [], latest: 0 };
    const count = inFolder.get(folderGroupKey(f))?.length ?? 0;
    tree.folders.push({ ...f, count });
    tree.count += count;
    tree.latest = Math.max(tree.latest, latest(f));
    trees.set(key, tree);
  }
  return [...trees.values()]
    .sort((a, b) => Number(!a.repo) - Number(!b.repo) || b.latest - a.latest)
    .map(({ latest: _latest, ...tree }) => ({ ...tree, folders: [...tree.folders].sort((a, b) => latest(b) - latest(a)) }));
}

/* ---------- The list's groups ---------- */

export type GroupBy = "folder" | "stage" | "none";
export interface DocGroup {
  key: string;
  label: string;
  /* "need": the pinned Needs you group; "folder": a folder's (`folder` set); "other". */
  kind: "need" | "folder" | "other";
  folder?: PlacedFolder;
  docs: AnalysisDoc[];
  /* How many of the group's designs are shown above it, in Needs you. */
  above: number;
}

/* The list's rows in groups, newest first everywhere: "Needs you" pinned on top whatever the
   grouping, then the rest by folder (each labelled repo / folder), by stage, or in one run. A
   group is placed by its newest design; a design in Needs you is not repeated below, but its
   group says how many of its designs are above. */
export function groupDocs(docs: AnalysisDoc[], by: GroupBy, queue: Queue, records: Map<string, DesignRecord>, folders: PlacedFolder[], repos?: Pick<RepoDTO, "name" | "repo_root">[] | null): DocGroup[] {
  const sorted = newestFirst(latestRows(docs, records));
  const need = sorted.filter((d) => !d.archived && needsYou(d.id, queue));
  const out: DocGroup[] = need.length ? [{ key: "needs-you", label: "Needs you", kind: "need", docs: need, above: 0 }] : [];
  const pinned = new Set(need.map((d) => d.id));
  if (by === "none") {
    const rest = sorted.filter((d) => !pinned.has(d.id));
    if (rest.length) out.push({ key: "all", label: need.length ? "Everything else" : "", kind: "other", docs: rest, above: 0 });
    return out;
  }
  const groups = new Map<string, DocGroup & { all: number }>();
  const place = folderPlacement(folders);
  for (const d of sorted) {
    const record = records.get(d.id);
    let key: string;
    let label: string;
    let folder: PlacedFolder | undefined;
    let kind: DocGroup["kind"] = "other";
    if (by === "stage") {
      const stage = stageOf(d, queue, record);
      if (!stage) continue;
      key = stage;
      label = BOARD_STAGES.find((s) => s.id === stage)!.label;
    } else {
      folder = place(d, record);
      const repo = folder ? folder.repo : d.draft?.repo ?? d.plan_repo;
      key = folder ? folderGroupKey(folder) : repo ? `repo:${repo}` : "none";
      label = [repo && repoName(repo, repos), folder?.name].filter(Boolean).join(" / ") || "Not in a folder";
      if (folder || repo) kind = "folder";
    }
    const group = groups.get(key) ?? { key, label, kind, folder, docs: [], above: 0, all: 0 };
    group.all++;
    if (pinned.has(d.id)) group.above++;
    else group.docs.push(d);
    groups.set(key, group);
  }
  // Groups follow their newest design (sorted above), with designs in no folder last.
  const ordered = [...groups.values()].filter((g) => g.docs.length > 0).sort((a, b) => Number(a.key === "none") - Number(b.key === "none"));
  return [...out, ...ordered.map(({ all: _all, ...g }) => g)];
}

/* "5h", "3d", "Nov 5": when a design last changed, short. */
export function changedAgo(at: number | undefined, now = Date.now() / 1000): string {
  if (!at) return "—";
  const age = Math.max(0, now - at);
  if (age < 3600) return `${Math.max(1, Math.round(age / 60))}m`;
  if (age < 86400) return `${Math.round(age / 3600)}h`;
  if (age < 7 * 86400) return `${Math.floor(age / 86400)}d`;
  return new Date(at * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}
