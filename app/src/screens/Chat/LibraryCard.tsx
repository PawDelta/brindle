/* A Library document in a message: its title, with a link and stage for readers with access. */

import type { ReactElement } from "react";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import { button } from "../../components/ui";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES, signOffs } from "../Library/libraryStages";

export interface LibraryCardProps {
  link: ChatLibraryLinkDTO;
  review?: ChatLibraryReviewDTO | null;
  me?: string;
  onOpen(): void;
}

export function LibraryCard({ link, review, me, onOpen }: LibraryCardProps): ReactElement {
  const access = link.access !== false;
  const title = link.title || "Untitled";
  const stage = access && link.stage ? BOARD_STAGES.find((s) => s.id === link.stage)?.label : undefined;
  const approvals = access && link.stage === "in-review" ? signOffs(review) : null;
  const canSign = review?.can_sign_off;
  const needsReview = (canSign === undefined || canSign === true)
    && approvals?.people.some((p) => p.sub === me && p.required && !p.signed);
  return (
    <div className="mt-1.5 flex items-start justify-between gap-3 text-sm leading-5 text-ink [overflow-wrap:anywhere]" data-testid="chat-library-card" data-doc={link.doc} data-access={access ? "open" : "closed"}>
      <div className="min-w-0">
        {access ? <button type="button" data-action="library-open" className="text-left font-semibold underline underline-offset-[3px]" onClick={onOpen}>{title}</button>
          : <span>{title}</span>}
        {stage && <p className="text-xs leading-[18px] text-ink-3" data-stage={link.stage}>
          {stage}{!!approvals?.required && `, ${approvals.signed} of ${approvals.required} approvals`}
        </p>}
      </div>
      {needsReview && <button type="button" data-action="library-review" className={`${button} h-6 shrink-0 px-2 text-xs`} onClick={onOpen}>Review</button>}
    </div>
  );
}
