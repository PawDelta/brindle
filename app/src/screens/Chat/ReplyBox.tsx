/* Under a message that has replies: how many, who wrote the last and when; it opens the thread in the
   panel beside the channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-13). */

import type { ReactElement } from "react";
import { PersonAvatar } from "../../components/PersonAvatar";
import type { ChatPostDTO } from "../../store/chat";
import { ageOf } from "../Inbox/queue";
import { AiBadge, byName, usePerson } from "./people";

export interface ReplyBoxProps {
  count: number;
  last?: ChatPostDTO;
  onOpen(): void;
}

export function ReplyBox({ count, last, onOpen }: ReplyBoxProps): ReactElement {
  const person = usePerson(last?.by?.sub);
  return (
    <button type="button" data-testid="reply-box" data-count={count} onClick={onOpen}
      className="mt-1.5 inline-flex max-w-full items-center gap-2 rounded-md border border-line bg-surface-2 px-2 py-1 text-left text-[12.5px] text-ink-2 hover:border-line-strong hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">
      {last?.by && <PersonAvatar name={byName(last, person)} sub={last.by.sub} size="sm" kind={last.by.kind === "brindle" ? "brindle" : "person"} />}
      {last?.by?.kind === "brindle" && <AiBadge />}
      <span className="font-medium text-branch">{count} {count === 1 ? "reply" : "replies"}</span>
      {last?.at && <span className="truncate text-ink-3">last reply {ageOf(Date.now() - last.at * 1000)}</span>}
    </button>
  );
}
