import type { AnalysisDoc, DocHistoryEntry } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import type { DesignRecord, Queue } from "../Library/libraryStages";

export interface ChannelPlansInput {
  channel: Pick<ChatConvDTO, "links">;
  teamIds: ReadonlySet<string>;
  linkedDocIds: ReadonlySet<string>;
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
}

export type GroupChannelPlans = (input: ChannelPlansInput) => ChannelPlanGroups;
