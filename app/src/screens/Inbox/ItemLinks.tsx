import type { InboxItemDTO } from "../../api/schema";
import type { QueueContext } from "./InboxQueue";

export interface ItemLinksProps {
  item: InboxItemDTO;
  ctx: Pick<QueueContext, "goTo" | "review" | "repo" | "sessionTitle" | "onNavigate" | "openUrl">;
}

/** Context links at the start of an open row, using the screen's navigation. */
export function ItemLinks(_props: ItemLinksProps) {
  return null;
}

/** Context links already shown alongside the row's actions. */
export function ItemActionLink({ label, onOpen, testId }: { label: string; onOpen(): void; testId?: string }) {
  return <button type="button" className="btn btn-quiet text-xs" data-testid={testId} onClick={onOpen}>{label} ↗</button>;
}
