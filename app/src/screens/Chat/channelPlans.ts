import type { AnalysisDoc, DocHistoryEntry } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import type { ChatConvDTO, ChatPostDTO } from "../../store/chat";
import { isPlanDoc, latestRows, needsYou, newestFirst, signOffs, stageOf, type DesignRecord, type Queue } from "../Library/libraryStages";

interface ChannelPlanVisibility {
  channel: Pick<ChatConvDTO, "links">;
  teamIds: ReadonlySet<string>;
  linkedDocIds: ReadonlySet<string>;
  /** Linked by a message or the channel's feed, and openable. A picker may widen linkedDocIds, never this. */
  openLinkedIds?: ReadonlySet<string>;
  org: string | null;
  titleOnly?: ReadonlyMap<string, string>;
}

export interface ChannelPlansInput extends ChannelPlanVisibility {
  inaccessibleDocIds?: ReadonlySet<string>;
  docs: readonly AnalysisDoc[];
  records: ReadonlyMap<string, DesignRecord>;
  queue: Queue;
  history: ReadonlyMap<string, readonly DocHistoryEntry[]>;
  questionDocIds: ReadonlySet<string>;
  me: string;
  /** Current time, in Unix seconds. */
  now: number;
}

export interface ChannelPlanGroups {
  waiting: AnalysisDoc[];
  stuck: AnalysisDoc[];
  building: AnalysisDoc[];
  review: AnalysisDoc[];
  approved: AnalysisDoc[];
  drafting: AnalysisDoc[];
  shipped: number;
  unavailable: { id: string; title: string }[];
}

const DAY = 86_400;
const changedAt = (doc: AnalysisDoc) => doc.updated_at ?? doc.created_at;
export const planTitle = (doc: AnalysisDoc) => doc.title || "Plan";

export function channelPlanLinks(messages?: readonly ChatPostDTO[], openableIds?: ReadonlySet<string>) {
  const linkedDocIds = new Set(openableIds);
  const inaccessibleDocIds = new Set<string>();
  for (const message of messages ?? []) {
    if (message.deleted) continue;
    for (const source of message.sources ?? []) {
      if (source.kind === "plan" && source.linked) linkedDocIds.add(source.id);
    }
    for (const link of message.library ?? []) {
      linkedDocIds.add(link.doc);
      if (link.access === false) inaccessibleDocIds.add(link.doc);
      if (link.access === true) inaccessibleDocIds.delete(link.doc);
    }
  }
  // The channel's feed is read again as access changes; a loaded message keeps the answer it came with.
  for (const id of openableIds ?? []) inaccessibleDocIds.delete(id);
  const openLinkedIds = new Set([...linkedDocIds].filter((id) => !inaccessibleDocIds.has(id)));
  return { linkedDocIds, inaccessibleDocIds, openLinkedIds };
}

/* The channel's Board and Plans rail list the same plans: one linked here that the person can open, whoever else
   it is shared with, or one shared with a channel team. A repository match alone needs an organization share. */
export function showsChannelPlan(doc: AnalysisDoc, record: DesignRecord | undefined, { channel, teamIds, linkedDocIds, openLinkedIds, org, titleOnly }: ChannelPlanVisibility): boolean {
  if (titleOnly?.has(doc.id) || doc.archived || doc.local_only || doc.draft || (doc.kind !== "plan" && !isPlanDoc(doc, record))) return false;
  if (openLinkedIds?.has(doc.id)) return true;
  const scopes = [doc.scope, ...(doc.scopes ?? []), ...(record?.shared_with ?? [])];
  const linkedRepo = !!doc.plan_repo && channel.links?.some((link) => doc.plan_repo === link.address || doc.plan_repo === link.repo_root);
  return scopes.some((scope) => scope?.kind === "group" && teamIds.has(scope.id))
    || (scopes.some((scope) => scope?.kind === "org" && scope.id === org) && (linkedDocIds.has(doc.id) || !!linkedRepo));
}

export function channelPlanRows(input: ChannelPlanVisibility & Pick<ChannelPlansInput, "docs" | "records">): AnalysisDoc[] {
  return latestRows(input.docs.filter((doc) => showsChannelPlan(doc, input.records.get(doc.id), input)), input.records);
}

export function channelBoardRows(input: ChannelPlanVisibility & Pick<ChannelPlansInput, "docs" | "records" | "queue" | "now" | "inaccessibleDocIds">) {
  const visible: AnalysisDoc[] = [];
  const unavailable: { id: string; title: string }[] = [];
  for (const doc of newestFirst(channelPlanRows(input))) {
    const record = input.records.get(doc.id);
    if (stageOf(doc, input.queue, record) === "shipped") {
      const at = changedAt(doc) ?? record?.design?.ownership?.build?.last_heard;
      if (at == null || input.now - at >= 14 * DAY) continue;
    }
    if (!record || input.inaccessibleDocIds?.has(doc.id)) {
      if (doc.title) unavailable.push({ id: doc.id, title: doc.title });
    } else visible.push(doc);
  }
  for (const [id, title] of input.titleOnly ?? []) unavailable.push({ id, title });
  return { visible, unavailable };
}

export type StuckPlan = { at: number; reason: "no change" | "no answer" | "sent back"; who?: string; name?: string | null };

export function waitingReason(doc: AnalysisDoc, queue: Queue, record: DesignRecord | undefined, me: string) {
  const queued = needsYou(doc.id, queue);
  if (queued) return queued;
  return me && stageOf(doc, queue, record) === "in-review"
    && signOffs(record?.design)?.people.some((person) => person.sub === me && person.required && !person.signed) ? "review" : null;
}

/* Check the whole readable Library before a view picks which answers to show. */
export function planQuestions(docs: AnalysisDoc[], records: ReadonlyMap<string, DesignRecord>, inbox: InboxItemDTO[], me: string) {
  const questions = new Map<string, InboxItemDTO>();
  for (const item of inbox) {
    if (item.kind !== "question" || item.chat) continue;
    const matches = docs.filter((doc) => {
      if (item.doc != null) return String(item.doc) === doc.id;
      if (item.visual_id) return item.visual_id === doc.source?.ref || item.visual_id === doc.local_plan_id;
      const session = item.root_id ?? item.agent_id;
      if (!session || !me) return false;
      const record = records.get(doc.id);
      const ownership = record?.design?.ownership;
      if (ownership?.build) return ownership.build.by.id === me && ownership.build.session === session;
      return (doc.kind === "plan" || isPlanDoc(doc, record)) &&
        (ownership?.author.id ?? doc.created_by) === me && doc.source?.session === session;
    });
    const candidates = matches.length > 1 ? latestRows(matches, records) : matches;
    if (candidates.length === 1 && !questions.has(candidates[0].id)) questions.set(candidates[0].id, item);
  }
  return questions;
}

export function stuckPlan(doc: AnalysisDoc, input: Pick<ChannelPlansInput, "records" | "queue" | "history" | "now">): StuckPlan | undefined {
  const { records, queue, history, now } = input;
  const record = records.get(doc.id);
  const stage = stageOf(doc, queue, record);
  const ownership = record?.design?.ownership;
  if (stage === "building") {
    const build = ownership?.build;
    const at = build?.last_heard ?? build?.at ?? changedAt(doc);
    const holder = build?.by ?? ownership?.owner;
    if (at != null && now - at >= DAY) {
      return { at, reason: "no change", who: holder?.id ?? doc.created_by, name: holder?.name };
    }
  }
  if (stage !== "in-review") return;
  const events = history.get(doc.id) ?? [];
  const changes = events.filter((event) => event.kind === "changes").reduce<DocHistoryEntry | undefined>(
    (first, event) => !first || event.at > first.at ? event : first, undefined);
  const currentRev = record?.design?.rev;
  const reviewedAt = events.reduce((at, event) => currentRev != null && event.rev != null && event.rev < currentRev
    ? at : Math.max(at, event.at), 0);
  if (changes && (record?.design?.rev == null || changes.rev == null || record.design.rev <= changes.rev)
    && !events.some((event) => event.at >= changes.at && event.id !== changes.id
      && (event.kind === "revision" || event.kind === "freeze" || event.kind === "reopen")
      && (changes.rev == null || (event.rev ?? 0) > changes.rev || (event.version ?? 0) > (changes.version ?? 0)))) {
    return { at: changes.at, reason: "sent back", who: ownership?.author.id ?? doc.created_by, name: ownership?.author.name };
  }
  const at = reviewedAt || changedAt(doc);
  const pending = record?.design?.reviewers?.filter((person) =>
    !record.design?.sign_offs?.some((sign) => sign.sub === person.sub && (sign.rev == null || sign.rev === record.design?.rev)));
  const reviewer = pending?.find((person) => person.required !== false) ?? pending?.[0];
  if (reviewer && at != null && now - at >= 3 * DAY) return { at, reason: "no answer", who: reviewer.sub };
}

export function groupChannelPlans(input: ChannelPlansInput): ChannelPlanGroups {
  const { records, queue, questionDocIds } = input;
  const groups: ChannelPlanGroups = { waiting: [], stuck: [], building: [], review: [], approved: [], drafting: [], shipped: 0, unavailable: [] };
  const stuck = new Map<string, number>();
  const { visible, unavailable } = channelBoardRows(input);
  groups.unavailable = unavailable;
  for (const doc of visible) {
    const record = records.get(doc.id);
    const stage = stageOf(doc, queue, record);
    if (!stage) continue;
    if (stage === "shipped") {
      groups.shipped++;
    } else if (waitingReason(doc, queue, record, input.me) || questionDocIds.has(doc.id)) {
      groups.waiting.push(doc);
    } else {
      const held = stuckPlan(doc, input);
      if (held?.reason === "sent back" && held.who === input.me) groups.waiting.push(doc);
      else if (held) {
        stuck.set(doc.id, held.at);
        groups.stuck.push(doc);
      } else groups[stage === "in-review" ? "review" : stage].push(doc);
    }
  }
  groups.stuck.sort((a, b) => stuck.get(a.id)! - stuck.get(b.id)!);
  return groups;
}
