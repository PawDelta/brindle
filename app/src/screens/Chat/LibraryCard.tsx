/* A Library document in a message: its title, with a link and stage for readers with access, and
   Ask for access on a plan for the others (the server takes requests for plans only). */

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
  onAsk(): void;
  /* The access request: on its way, received, or refused. */
  asked?: "sending" | "sent" | "failed";
}

export function LibraryCard({ link, review, me, onOpen, onAsk, asked }: LibraryCardProps): ReactElement {
  const access = link.access !== false;
  const canAsk = !access && (link.kind === "plan" || link.kind === "design");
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
        {canAsk && asked === "failed" && <p role="alert" className="text-xs leading-[18px] text-fail">Couldn’t request access.</p>}
      </div>
      {needsReview && <button type="button" data-action="library-review" className={`${button} h-6 shrink-0 px-2 text-xs`} onClick={onOpen}>Review</button>}
      {canAsk && <button type="button" data-action="library-ask" data-state={asked} disabled={asked === "sending" || asked === "sent"}
        className={`${button} h-6 shrink-0 px-2 text-xs`} onClick={onAsk}>{asked === "sent" ? "Access requested" : "Ask for access"}</button>}
    </div>
  );
}
