import { useEffect } from "react";
import type { DaemonClient, Plan, SharedDesign } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import type { PlanDecisionDTO } from "../../../api/schema";
import { planReviewMessage } from "../../../api/wording";
import { message } from "./chrome";

export function useAcknowledgeDesignReceipts(
  client: Partial<Pick<DaemonClient, "acknowledgeDesignReceipts">>, doc: SharedDesign | null, id: string, repo?: string,
) {
  useEffect(() => {
    if (doc?.id !== id || !doc.me) return;
    const sent = doc.outbox?.filter(entry => entry.state === "sent").map(entry => entry.client_id);
    if (sent?.length) void client.acknowledgeDesignReceipts?.(id, doc.me, sent, repo).catch(() => {});
  }, [client, doc, id, repo]);
}

export function reviewMoved(error: unknown): boolean {
  return error instanceof DaemonError && error.status === 409 &&
    ["stale", "decided", "conflict", "withdrawn"].includes(error.code);
}

export function reviewRefusal(error: unknown): string {
  const why = planReviewMessage(message(error));
  if (!(error instanceof DaemonError)) return `Couldn't send: ${why}`;
  if (error.code === "gate_unverified") return why;
  if (reviewMoved(error)) return "This plan changed since you opened it (a new revision, or it was already decided). It is being read again.";
  if (error.status === 403 && error.code !== "locked") return `The Library refused this for your account: ${why}`;
  return `Couldn't send: ${why}`;
}

export function sharedReviewRights(plan: SharedDesign) {
  return { comment: plan.can_comment === true, suggest: plan.can_suggest === true, signOff: plan.can_sign_off === true };
}

export function validOption(decision: PlanDecisionDTO, option: string | null | undefined) {
  return option && (decision.options.some(o => o.id === option) || decision.answers?.some(a => a.id === option)) ? option : undefined;
}

export function authorChoice(decision: PlanDecisionDTO, author: string | null | undefined) {
  const option = author && Object.keys(decision.votes ?? {}).find(id => decision.votes?.[id]?.includes(author));
  return validOption(decision, option);
}

export function ownRequestState(plan: Plan, rev: number) {
  const active = plan.gate?.change_request_threads;
  if (plan.threads?.some(t => t.author === "person" && active?.includes(t.id))) return "changes_requested";
  if (plan.outbox?.some(item => item.tail === "/comments" && item.body.request_changes && item.body.rev === rev &&
      (item.state === "waiting" || item.state === "sending" || item.state === "waiting_on_text"))) return "pending";
}

export function hasRequestedChanges(plan: Plan, viewer: string | undefined, request: ReturnType<typeof ownRequestState>) {
  return request === "changes_requested" || !!viewer && !!plan.gate?.reviewers?.some(row =>
    row.sub === viewer && row.status === "changes_requested");
}

export function decisionDelivery(doc: SharedDesign, id: string) {
  return doc.outbox?.filter(item => item.tail === "/votes" && item.body.rev === doc.rev && item.body.decision === id).at(-1);
}

export function reviewDecisions(doc: SharedDesign) {
  return doc.decisions.map(decision => {
    const pick = decisionDelivery(doc, decision.id);
    if (!pick || pick.state === "sent" || pick.state === "unconfirmed") return decision;
    return { ...decision, confirmed: pick.state === "refused" ? null : pick.body.option };
  });
}
