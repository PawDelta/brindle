import type { InboxItemDTO, WaitingApprovalDTO } from "../../api/schema";
import type { QueueContext } from "./InboxQueue";

export type ShelfItem = InboxItemDTO & { waiting_approval: WaitingApprovalDTO };

export interface ShelfDetailProps {
  item: ShelfItem;
  items: readonly ShelfItem[];
  mode: "details" | "follow-up";
  onClose(): void;
  ctx: Pick<QueueContext, "goTo" | "repo" | "sessionTitle" | "onNavigate" | "openUrl">;
}

/** The open shelf row owns its follow-up composer and uses the screen's navigation. */
export function ShelfDetail(_props: ShelfDetailProps) {
  return null;
}
