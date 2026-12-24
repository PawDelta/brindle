/* Under a message that has replies: its thread's title, reply count and latest reply time. It opens the
   panel beside the channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-13). */

import { Children, isValidElement, type ReactElement, type ReactNode } from "react";
import type { ChatPostDTO } from "../../store/chat";
import { HEADING, inline } from "../Knowledge/Markdown";
import { datedTime } from "./messageTime";

export interface ReplyBoxProps {
  title?: string;
  count: number;
  at?: number | null;
  onOpen(trigger: HTMLButtonElement): void;
}

function plainText(nodes: ReactNode): string {
  return Children.toArray(nodes).map((node) => {
    if (typeof node === "string") return node;
    return isValidElement<{ children?: ReactNode }>(node) ? plainText(node.props.children) : "";
  }).join("");
}

/* The message schema carries no separate thread title. */
export function threadTitle(root?: ChatPostDTO): string | undefined {
  if (!root?.text || root.deleted) return;
  const text = root.text.split(/\r?\n/).map((line) => HEADING.exec(line)?.[2] ?? line).join(" ");
  return plainText(inline(text)).trim().split(/\s+/, 5).join(" ");
}

export function ReplyBox({ title, count, at, onOpen }: ReplyBoxProps): ReactElement {
  const last = at ? new Date(at * 1000) : undefined;
  return (
    <button type="button" data-thread-trigger data-testid="reply-box" data-count={count} onClick={(e) => onOpen(e.currentTarget)}
      className="mt-1.5 inline-flex max-w-full items-baseline gap-1.5 rounded-ctl text-left text-xs text-ink-2 hover:underline focus-visible:outline-2 focus-visible:outline-branch">
      {title && <><span className="min-w-0 truncate font-medium text-branch" title={title}>{title}</span><span>·</span></>}
      <span className="shrink-0">{count} {count === 1 ? "reply" : "replies"}</span>
      {last && <span className="shrink-0 text-ink-3">· last reply <time dateTime={last.toISOString()} title={last.toLocaleString()}>{datedTime(last, true)}</time></span>}
    </button>
  );
}
