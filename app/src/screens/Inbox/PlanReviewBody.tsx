import type { ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { itemKey } from "./items";

export interface PlanReviewBodyProps {
  items: readonly InboxItemDTO[];
  senderName: string;
  client: Pick<DaemonClient, "sharedDesign" | "writeSharedDesign">;
  repoOf(item: InboxItemDTO): string | null;
  onOpen?(item: InboxItemDTO): void;
  onReviewed(verdict: "approved" | "changes_requested"): void;
  triage: ReactNode;
}

export function decisionCount(item: InboxItemDTO) {
  return item.decision_count != null && <span data-decision-count={item.decision_count}>{item.decision_count} {item.decision_count === 1 ? "decision" : "decisions"}</span>;
}

/** The current review summary, with a seam for reading and reviewing a plan here. */
export function PlanReviewBody({ items, senderName, onOpen, triage }: PlanReviewBodyProps) {
  const item = items[0];
  return (
    <>
      {items.length > 1
        ? <div className="iq-people">{items.map((i) => <div key={itemKey(i)}><i>○</i>{i.detail || "Plan"} {decisionCount(i)} <button type="button" className="btn btn-quiet text-xs" disabled={i.doc == null || !onOpen} onClick={() => onOpen?.(i)}>Review</button></div>)}</div>
        : <div className="iq-facts"><span>plan</span>{decisionCount(item)}{item.from_person && <span>from {senderName}</span>}</div>}
      <div className="iq-acts">
        {items.length === 1 && <button type="button" className="btn btn-primary text-xs" data-primary disabled={item.doc == null || !onOpen} onClick={() => onOpen?.(item)}>Review <kbd>⏎</kbd></button>}
        {triage}
      </div>
    </>
  );
}
