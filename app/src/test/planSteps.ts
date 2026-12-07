/* A plan's versions as the engine sends them (docs/design/plan-versions.md), for the reader's
   tests: a plan at a phase with its latest version, and the version steps' replies. */

import { DaemonError, type Plan, type PlanVersionAction, type PlanVersionSummary } from "../api/client";

type Phase = NonNullable<Plan["phase"]>;

/* The plan at `phase`, its latest version Version `version` (frozen at the plan's revision). A
   draft has no gate, and none of its versions out yet unless `version` is given. */
export function atPhase(plan: Plan, phase: Phase, version = 1): Plan {
  const latest: PlanVersionSummary = { version, rev: plan.rev, latest: true, draft: false,
    state: phase === "draft" || phase === "paused" ? (phase === "paused" ? "paused" : "approved") : phase };
  if (phase === "draft") return { ...plan, phase, version: null, versions: [{ version: null, rev: plan.rev, state: "draft", draft: true }] };
  if (phase === "paused") {
    const held: PlanVersionSummary = { ...latest, rev: plan.rev - 1, state: "paused" };
    return { ...plan, phase, version: held, versions: [{ version: null, rev: plan.rev, state: "draft", draft: true }, held],
      paused: { draft_rev: plan.rev, version, ways_out: ["build_next", "discard_draft"] } };
  }
  return { ...plan, phase, version: latest, versions: [latest] };
}

/* A version step's reply, carrying the plan as it is now. */
export const versionReply = (plan: Plan): PlanVersionAction => ({
  plan_id: plan.id, rev: plan.rev, version: plan.version?.version ?? null, phase: plan.phase ?? "draft", changed: true, plan,
});

/* As plans.GATE_SHUT: a gate that keeps a version from being approved or built. */
const shut = (plan: Plan) => !!plan.gate && ["waiting", "changes_requested", "conflict", "refused"].includes(plan.gate.state);
const refuse = (code: string, why: string): never => { throw new DaemonError(code, why, 409); };

/* The version steps, each recorded in `calls` as the reader sent it (its name and the version or
   revision it was given) and answering with the plan `now` gives, or refused as the engine refuses
   it in the state `now` gives (plans.ask_for_approval, approve_version, build, start_draft,
   discard_draft). A step already taken stands, as the engine's does. */
export function versionSteps(now: () => Plan, calls: string[] = []) {
  return {
    askPlanApproval: async (_id: string, rev: number) => {
      calls.push(`ask ${rev}`);
      const p = now();
      if (p.phase && p.phase !== "draft" && p.phase !== "paused") refuse("no_draft", "There is no draft to ask about");
      if (rev !== p.rev) refuse("stale", "The plan revision changed");
      return versionReply(p);
    },
    approvePlanVersion: async (_id: string, version: number) => {
      calls.push(`approve ${version}`);
      const p = now();
      const latest = p.version;
      if (!latest || latest.version !== version) refuse("not_latest", "Only the latest version can be approved");
      if (latest!.state !== "approved") {
        if (latest!.state !== "asking") refuse("decided", `version ${version} is already ${latest!.state}`);
        if (shut(p)) refuse("gate_closed", "The version still needs sign-offs");
      }
      return versionReply(p);
    },
    buildPlanVersion: async (_id: string, version: number) => {
      calls.push(`build ${version}`);
      const p = now();
      const latest = p.version;
      if (!latest || latest.version !== version) refuse("not_latest", "Only the latest version can be built");
      if (latest!.state !== "building") {
        if (p.versions?.[0]?.draft) refuse("draft_open", "A new draft is open: ask for approval of it, or discard it, first");
        if (latest!.state !== "approved") refuse("not_approved", "Approve this version before building it");
        if (shut(p)) refuse("gate_closed", "The version still needs sign-offs");
      }
      return versionReply(p);
    },
    startPlanDraft: async () => {
      calls.push("draft");
      const p = now();
      if (!["open", "redirected", "approved"].includes(p.state)) refuse("decided", "This plan is closed; a new draft can't be started on it");
      return versionReply(p);
    },
    discardPlanDraft: async () => {
      calls.push("discard");
      const p = now();
      if (!p.versions?.some((v) => v.draft)) refuse("no_draft", "There is no draft to discard");
      return versionReply(p);
    },
  };
}
