/* Under a message that has replies: its thread's title, reply count and latest reply time. It opens the
   panel beside the channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-13). */

import type { ReactElement } from "react";
import type { ChatPostDTO } from "../../store/chat";
import { clockTime } from "./MessageRow";

export interface ReplyBoxProps {
  title?: string;
  count: number;
  at?: number | null;
  onOpen(): void;
}

/* The message schema carries no separate thread title. */
export const threadTitle = (root?: ChatPostDTO) =>
  root?.deleted ? undefined : root?.text?.trim().split(/\s+/, 5).join(" ");

export function ReplyBox({ title, count, at, onOpen }: ReplyBoxProps): ReactElement {
  const last = at ? new Date(at * 1000) : undefined;
  return (
    <button type="button" data-testid="reply-box" data-count={count} onClick={onOpen}
      className="mt-1.5 inline-flex max-w-full items-baseline gap-1.5 rounded-ctl text-left text-xs text-ink-2 hover:underline focus-visible:outline-2 focus-visible:outline-branch">
      {title && <><span className="min-w-0 truncate font-medium text-branch" title={title}>{title}</span><span>·</span></>}
      <span className="shrink-0">{count} {count === 1 ? "reply" : "replies"}</span>
      {last && <span className="shrink-0 text-ink-3">· last reply <time dateTime={last.toISOString()} title={last.toLocaleString()}>{clockTime(last)}</time></span>}
    </button>
  );
}
