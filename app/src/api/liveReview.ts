import type { LiveDocState, Plan } from "./client";

/* A stale HTTP read cannot restore sign-offs withdrawn on the live channel. The daemon's
   gate includes org policy checks; without one, only explicit current signers can count. */
export function liveReviewGate(gate: Plan["gate"], state: LiveDocState | null): Plan["gate"] {
  if (!gate) return gate;
  // A pick changed after approving, as the daemon read it: only on the version shown (the HTTP read
  // and the live channel can be on different ones), and only for someone who approved that version.
  const version = state?.version?.id;
  const repickedHere = (sub: string | null | undefined) => !!sub && version != null
    && gate.reviewers?.some((row) => row.sub === sub && row.picked_after === version);
  // The relay's gate says who approved the frozen version. What only the daemon knows still shows:
  // a reviewer who changed a pick after approving, and why this account can't confirm the review.
  if (state?.version && state.gate) {
    return { ...state.gate, approval_held: gate.approval_held,
      can_hold_approval: gate.can_hold_approval && state.gate.state === "waiting",
      reviewers: state.gate.reviewers?.map((row) => ({ ...row,
        picked_after: row.status === "signed_off" && repickedHere(row.sub) ? version : null })),
      unconfirmed: gate.unconfirmed ? { ...gate.unconfirmed, approval_held: false } : state.gate.unconfirmed };
  }
  const signed = new Set(state?.version?.signOffs ?? []);
  const reviewers = gate.reviewers?.map((row) => {
    if (row.status === "changes_requested") return row;
    const met_by = row.met_by?.filter((sub) => signed.has(sub));
    const met = row.sub ? signed.has(row.sub) : !!met_by?.length && met_by.length === row.met_by?.length;
    return { ...row, met_by, status: row.status === "waived" ? row.status : met ? "signed_off" as const : "waiting" as const, changes_by: [],
      picked_after: met && repickedHere(row.sub) ? version : null };
  });
  const policies = gate.policies?.map((row) => {
    if (row.status === "changes_requested") return row;
    const met_by = row.met_by?.filter((sub) => signed.has(sub)) ?? [];
    return { ...row, met_by, changes_by: [], status: row.status === "waived" ? row.status : met_by.length >= row.approvals ? "signed_off" as const : "waiting" as const };
  });
  const required = reviewers?.filter((row) => row.required) ?? [];
  const waiting = required.filter((row) => row.status !== "signed_off" && row.status !== "waived");
  const changesRequested = gate.state === "changes_requested";
  const ready = !changesRequested && !!state?.version && required.length >= gate.required && !waiting.length && !policies?.some((row) => row.status !== "signed_off" && row.status !== "waived");
  return { ...gate, reviewers, policies, signed: required.length - waiting.length,
    state: changesRequested || gate.state === "closed" || gate.state === "conflict" || gate.state === "refused" ? gate.state : ready ? "ready" : "waiting",
    waiting_on: waiting.map((row) => row.sub ?? row.name ?? ""), reason: changesRequested ? gate.reason : ready ? null : state?.version ? "Waiting for approvals on this version" : "Freeze a version before approval",
    unconfirmed: gate.unconfirmed ? { ...gate.unconfirmed, approval_held: false } : gate.unconfirmed,
  };
}
