import type { ReactElement, ReactNode } from "react";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import { button } from "../../components/ui";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES, signOffs } from "../Library/libraryStages";
import type { useRequestAccess } from "../Library/useRequestAccess";
import { LockIcon } from "../Session/Visuals/DocFreeze";
import { attachmentDetails, attachmentLabel, attachmentLine, attachmentLink, attachmentTitle } from "./attachmentStyles";

function kindLabel(kind: string | undefined, plan: boolean) {
  if (kind === "decision") return "Decision";
  if (kind === "backlog_item") return "Task";
  if (kind === "plan" || plan) return "Plan";
  if (kind === "design") return "Design";
  return "Doc";
}

export interface LibraryCardProps {
  link: ChatLibraryLinkDTO;
  postedPlan: boolean;
  inChannel?: boolean;
  share?: ReactNode;
  review?: ChatLibraryReviewDTO | null;
  me?: string;
  request: ReturnType<typeof useRequestAccess>;
  onOpen(): void;
}

export function LibraryCard({ link, postedPlan, inChannel, share, review, me, request, onOpen }: LibraryCardProps): ReactElement {
  const closed = link.access === false;
  const title = link.title || "Untitled";
  const label = kindLabel(link.kind, postedPlan || !!(link.stage || review));
  const stage = !closed ? BOARD_STAGES.find((s) => s.id === link.stage)?.label : undefined;
  const approvals = stage && link.stage === "in-review" ? signOffs(review) : null;
  const canSign = review?.can_sign_off;
  const needsReview = (canSign === undefined || canSign === true)
    && approvals?.people.some((p) => p.sub === me && p.required && !p.signed);
  const canAsk = request.available && (label === "Plan" || label === "Design");
  return (
    <div className={attachmentLine} data-testid="chat-library-card" data-doc={link.doc}
      data-access={closed ? "closed" : link.access ? "open" : "unknown"}>
      <span className={attachmentLabel}>{inChannel && label === "Plan" ? "Linked plan" : label}</span>
      <div>
        {closed ? <span className={attachmentTitle}>{title}</span>
          : <button type="button" data-action="library-open" className={`${attachmentTitle} ${attachmentLink}`} onClick={onOpen}>{title}</button>}
        {stage && <div className={`${attachmentDetails} flex flex-wrap items-center gap-x-3 gap-y-1`} data-stage={link.stage}>
          <span>{needsReview ? "Needs your approval" : stage}{!!approvals?.required && ` · ${approvals.signed} of ${approvals.required} approvals`}</span>
          {needsReview && <button type="button" data-action="library-review" className={`${button} h-6 shrink-0 px-2 text-xs`} onClick={onOpen}>Review</button>}
        </div>}
        {closed && <div className={`${attachmentDetails} flex flex-wrap items-center gap-x-3 gap-y-1`}>
          <span className="inline-flex items-center gap-1.5"><LockIcon />Not shared with you</span>
          {canAsk && (request.state === "sent"
            ? <span role="status" data-state="sent">Access requested</span>
            : <button type="button" className={attachmentLink} disabled={request.state === "sending"}
              onClick={() => void request.ask()}>Ask for access</button>)}
          {canAsk && request.state === "failed" && <span role="alert">Couldn’t request access.</span>}
        </div>}
        {!closed && label === "Plan" && share}
      </div>
    </div>
  );
}
