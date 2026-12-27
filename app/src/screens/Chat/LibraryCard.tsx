import type { ReactElement, ReactNode } from "react";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import { FileIcon } from "../../components/icons";
import { button } from "../../components/ui";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES, signOffRows, signOffs } from "../Library/libraryStages";
import type { useRequestAccess } from "../Library/useRequestAccess";
import { LockIcon } from "../Session/Visuals/DocFreeze";
import { attachmentDetails, attachmentLabel, attachmentLine, attachmentLink, attachmentTitle } from "./attachmentStyles";
import { personName, useChatPeople } from "./people";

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
  loading?: boolean;
  unavailable?: boolean;
  share?: ReactNode;
  review?: ChatLibraryReviewDTO | null;
  me?: string;
  request: ReturnType<typeof useRequestAccess>;
  onOpen(): void;
}

const planButton = `${button} h-6 shrink-0 px-2 text-xs`;
const names = new Intl.ListFormat();

function PlanCard({ link, share, review, me, request, onOpen, loading, unavailable }: LibraryCardProps): ReactElement {
  const people = useChatPeople();
  const closed = link.access === false;
  const title = link.title || "Untitled";
  const stage = link.access ? link.stage : undefined;
  const changesRequested = stage === "in-review" && review?.changes_requested;
  const name = (sub: string) => sub === me ? "you" : personName(people?.rows.get(sub)) || "a teammate";
  const reviewers = link.access ? signOffs(review)?.people ?? [] : [];
  const required = reviewers.filter((p) => p.required);
  const waiting = stage === "in-review" && !changesRequested ? required.filter((p) => !p.signed) : [];
  const yourTurn = (review?.can_sign_off === undefined || review.can_sign_off === true)
    && waiting.some((p) => p.sub === me);
  const others = waiting.filter((p) => p.sub !== me);
  const approvers = link.access ? [...new Set(signOffRows(review).filter((p) => p.signed).map((p) => p.sub))] : [];
  const authorName = link.author && personName(people?.rows.get(link.author));
  const builderName = link.builder && personName(people?.rows.get(link.builder));
  const asker = link.author && link.author === me ? "You ask" : `${authorName || "The author"} asks`;
  const myBuild = stage === "building" && !!me && link.builder === me;
  const builder = myBuild ? "You’re building it"
    : link.builder ? `${builderName || "A teammate"} is building it` : "Building";
  const head = stage === "in-review" && !changesRequested && required.length
    ? `${asker} ${names.format(required.map((p) => name(p.sub)))} to approve it`
    : stage === "building" ? builder : undefined;
  const parts = link.parts_total && link.parts_built != null ? `${link.parts_built} of ${link.parts_total} parts built` : undefined;
  const state = changesRequested ? "Changes requested" : yourTurn ? "Your approval is next"
    : others.length ? `Waiting for ${names.format(others.map((p) => name(p.sub)))}`
    : stage === "in-review" ? "In review"
    : stage && stage !== "drafting" && !myBuild ? "Nothing needed from you" : undefined;
  const approvedBy = approvers.length ? names.format(approvers.map(name)) : undefined;
  const stageLabel = BOARD_STAGES.find((s) => s.id === stage)?.label;
  const progress = [stage !== "in-review" && !head && !(stage === "approved" && approvedBy) ? stageLabel : undefined,
    approvedBy && (stage === "in-review" && approvers.length === 1 && approvers[0] !== me
      ? `${approvedBy} has approved` : `Approved by ${approvedBy}`), parts].filter(Boolean);

  return (
    <div className={`${attachmentLine} max-w-[760px] gap-x-4`} data-testid="chat-library-card" data-attachment="plan"
      data-doc={link.doc} data-access={closed ? "closed" : link.access ? "open" : "unknown"}>
      <FileIcon lined size={16} className="mt-[3px] text-ink-3" />
      <div className="min-w-0">
        <div className={`${attachmentDetails} truncate`} title={head}>
          <span className="font-semibold">Plan</span>{head && <> <span className="px-1 text-ink-3">·</span> {head}</>}
        </div>
        <div className={`${attachmentTitle} truncate ${closed ? "" : "underline decoration-line-strong underline-offset-[3px]"}`} title={title}>
          {title}
        </div>
        {(loading || (link.access && link.summary)) && <div className="mt-px h-5 truncate text-ink-2" title={link.summary ?? undefined}>
          {link.access && link.summary}
        </div>}
        <div className={`${attachmentDetails} mt-[5px] flex min-h-6 items-center gap-x-3`} data-stage={stage}>
          {closed ? <>
            <span className="inline-flex items-center gap-1.5"><LockIcon />Not shared with you yet</span>
            {request.available && (request.state === "sent"
              ? <span role="status" data-state="sent">Access requested</span>
              : <button type="button" className={planButton} disabled={request.state === "sending"}
                onClick={() => void request.ask()}>Ask for access</button>)}
            {request.available && request.state === "failed" && <span role="alert">Couldn’t request access.</span>}
          </> : <>
            {unavailable && <span>Couldn’t check the plan</span>}
            {(state || progress.length > 0) && <span className="min-w-0 truncate">
              {yourTurn && <span className="font-semibold text-sap">{state}</span>}
              {yourTurn && progress.length > 0 && " · "}
              {[...progress, yourTurn ? undefined : state].filter(Boolean).join(" · ")}
            </span>}
            <button type="button" data-action="library-open" className={planButton} onClick={onOpen}>Open plan</button>
          </>}
        </div>
        {!closed && share}
      </div>
    </div>
  );
}

export function LibraryCard(props: LibraryCardProps): ReactElement {
  const { link, postedPlan, review, onOpen, unavailable } = props;
  const closed = link.access === false;
  const title = link.title || "Untitled";
  const label = kindLabel(link.kind, postedPlan || !!(link.stage || review) || (link.kind === "design" && !link.access));
  if (label === "Plan") return <PlanCard {...props} />;
  const stage = !closed ? BOARD_STAGES.find((s) => s.id === link.stage)?.label : undefined;
  return (
    <div className={attachmentLine} data-testid="chat-library-card" data-doc={link.doc}
      data-access={closed ? "closed" : link.access ? "open" : "unknown"}>
      <span className={attachmentLabel}>{label}</span>
      <div>
        {closed ? <span className={attachmentTitle}>{title}</span>
          : <button type="button" data-action="library-open" className={`${attachmentTitle} ${attachmentLink}`} onClick={onOpen}>{title}</button>}
        {stage && <div className={attachmentDetails} data-stage={link.stage}>{stage}</div>}
        {closed && <div className={`${attachmentDetails} flex flex-wrap items-center gap-x-3 gap-y-1`}>
          <span className="inline-flex items-center gap-1.5"><LockIcon />Not shared with you</span>
        </div>}
        {unavailable && <div className={attachmentDetails}>Couldn’t check access</div>}
      </div>
    </div>
  );
}
