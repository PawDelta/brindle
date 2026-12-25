import type { ReactNode } from "react";
import type { ShelfDetailProps, ShelfItem } from "./ShelfDetail";

export interface InboxShelfProps {
  items: readonly ShelfItem[];
  renderDetail(item: ShelfItem, mode: ShelfDetailProps["mode"], onClose: () => void): ReactNode;
}

/** The bottom shelf owns expansion and selection. The screen supplies session-scoped rows. */
export function InboxShelf(_props: InboxShelfProps) {
  return null;
}
