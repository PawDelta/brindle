/* Under a message that has replies: the thread's title, its reply count and latest reply time. It opens the
   panel beside the channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-13). */

import type { ReactElement } from "react";
import { datedTime } from "./messageTime";

export interface ReplyBoxProps {
  title?: string;
  count: number;
  at?: number | null;
  onOpen(trigger: HTMLButtonElement): void;
}

export function ReplyBox({ title, count, at, onOpen }: ReplyBoxProps): ReactElement {
  const last = at ? new Date(at * 1000) : undefined;
  return (
    <button type="button" data-thread-trigger data-testid="reply-box" data-count={count} onClick={(e) => onOpen(e.currentTarget)}
      className="mt-0.5 text-left text-xs leading-5 text-ink-2 hover:underline focus-visible:outline-2 focus-visible:outline-ink">
      {title && <><b className="font-semibold text-ink">{title}</b> · </>}
      <span className="font-medium">{count} {count === 1 ? "reply" : "replies"}</span>
      {last && <span className="text-ink-3">, last at <time dateTime={last.toISOString()} title={last.toLocaleString()}>{datedTime(last, true)}</time></span>}
    </button>
  );
}
