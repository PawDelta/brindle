import type { AnalysisDoc, DocHistoryEntry } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import { isPlanDoc, latestRows, needsYou, newestFirst, signOffs, stageOf, type DesignRecord, type Queue } from "../Library/libraryStages";

interface ChannelPlanVisibility {
  channel: Pick<ChatConvDTO, "links">;
  teamIds: ReadonlySet<string>;
  linkedDocIds: ReadonlySet<string>;
  org: string | null;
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
  unavailable: AnalysisDoc[];
}

const DAY = 86_400;
const changedAt = (doc: AnalysisDoc) => doc.updated_at ?? doc.created_at;
export const planTitle = (doc: AnalysisDoc) => doc.title || "Plan";

/* The channel's Board and Plans rail use the same positive sharing evidence. */
export function showsChannelPlan(doc: AnalysisDoc, record: DesignRecord | undefined, { channel, teamIds, linkedDocIds, org }: ChannelPlanVisibility): boolean {
  if (doc.archived || doc.local_only || doc.draft || (doc.kind !== "plan" && !isPlanDoc(doc, record))) return false;
  const scopes = [doc.scope, ...(doc.scopes ?? []), ...(record?.shared_with ?? [])];
  const linkedRepo = !!doc.plan_repo && channel.links?.some((link) => doc.plan_repo === link.address || doc.plan_repo === link.repo_root);
  return scopes.some((scope) => scope?.kind === "group" && teamIds.has(scope.id))
    || (scopes.some((scope) => scope?.kind === "org" && scope.id === org) && (linkedDocIds.has(doc.id) || !!linkedRepo));
}

export function channelPlanRows(input: ChannelPlanVisibility & Pick<ChannelPlansInput, "docs" | "records">): AnalysisDoc[] {
  return latestRows(input.docs.filter((doc) => showsChannelPlan(doc, input.records.get(doc.id), input)), new Map(input.records));
}

export type StuckPlan = { at: number; reason: "no change" | "no answer" | "sent back"; who?: string; name?: string | null };

export function waitingReason(doc: AnalysisDoc, queue: Queue, record: DesignRecord | undefined, me: string) {
  const queued = needsYou(doc.id, queue);
  if (queued) return queued;
  return me && stageOf(doc, queue, record) === "in-review"
    && signOffs(record?.design)?.people.some((person) => person.sub === me && person.required && !person.signed) ? "review" : null;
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
  const { records, queue, questionDocIds, now } = input;
  const groups: ChannelPlanGroups = { waiting: [], stuck: [], building: [], review: [], approved: [], drafting: [], shipped: 0, unavailable: [] };
  const stuck = new Map<string, number>();
  for (const doc of newestFirst(channelPlanRows(input))) {
    const record = records.get(doc.id);
    const stage = stageOf(doc, queue, record);
    if (!stage) continue;
    if (stage === "shipped") {
      const at = changedAt(doc) ?? record?.design?.ownership?.build?.last_heard;
      if (at == null || now - at >= 14 * DAY) continue;
    }
    if (!record || input.inaccessibleDocIds?.has(doc.id)) {
      if (doc.title) groups.unavailable.push(doc);
    } else if (stage === "shipped") {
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
