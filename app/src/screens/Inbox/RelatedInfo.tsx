import type { InboxRelatedDTO } from "../../api/schema";
import type { QueueContext } from "./InboxQueue";

export interface RelatedInfoProps {
  /** Targets include local plan reader IDs and Library plan document IDs. */
  results?: readonly InboxRelatedDTO[];
  onNavigate: QueueContext["onNavigate"];
}

/** Local search results in an open question or comment, with navigation owned by the screen. */
export function RelatedInfo(_props: RelatedInfoProps) {
  return null;
}
