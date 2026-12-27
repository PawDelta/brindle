/* What the visuals' screens ask of the daemon: the slice of DaemonClient they use, so a test hands
   them a typed fake of just this (design/visualizer-build-plan.html §4, the wave-1 contract). */

import type { DaemonClient } from "../../../api/client";

export type VisualsClient = Pick<DaemonClient, "visuals" | "answerVisual" | "dismissVisual" | "keepVisual" | "unkeepVisual" | "markVisualRead">;

/* A planning doc's reads and the person's verdict (brindle/plans.py). */
export type PlansClient = Pick<DaemonClient, "plan" | "decidePlan"> & Partial<Pick<DaemonClient, "withdrawPlanApproval"
  | "askPlanApproval" | "withdrawPlanAsk" | "approvePlanVersion" | "buildPlanVersion" | "startPlanDraft" | "discardPlanDraft" | "planVersion">> & Partial<PlanAsBuiltClient>;
/* Comparing the plan with the code and updating it to as-built (brindle/plan_as_built.py). */
export type PlanAsBuiltClient = Pick<DaemonClient, "comparePlan" | "choosePlanDifferences" | "updatePlanAsBuilt" | "planAsBuiltChanges" | "approvePlanAsBuilt">;
/* What the person writes on the design doc (brindle/plan_docs.py): comments and replies,
   suggestions and their answers, direct edits, and their pick on a decision. */
export type PlanDocClient = Pick<DaemonClient, "commentPlan" | "replyPlan" | "resolvePlanThread" | "suggestPlan" | "acceptPlanSuggestion" | "rejectPlanSuggestion" | "editPlan" | "confirmPlan"> & Partial<Pick<DaemonClient, "planHistory" | "planRevisionChanges" | "restorePlan" | "addPlanAnswer" | "changePlanAnswer">>;

/* Team review through the Library (brindle/pro/shared_docs.py). Not every build of the screen has it. */
export type PlanSharingClient = Pick<DaemonClient, "sharePlan" | "setPlanReviewers" | "syncPlan" | "signOffPlan" | "overridePlanPolicy" | "libraryPeople" | "docScopes"> &
  Partial<Pick<DaemonClient, "askPlanPolicyAgain" | "previewPlanPolicies" | "stopSharingPlan" | "planPeople" | PlanAccessCalls>>;
/* The share panel's per-person and per-scope calls for the author's plan (brindle/pro/share_access.py). */
export type PlanAccessCalls = "planAccess" | "syncPlanAccess" | "invitePlanPerson" | "setPlanPersonAccess" | "setPlanPersonSignOff" | "removePlanPerson" | "removePlanScope" | "unsharePlan" | "planInvites" | "ackPlanInvites" | "dismissPlanInvite";

/* A design someone else shared, read and reviewed from the Library (brindle/pro/shared_reader.py). */
export type SharedDesignClient = Pick<DaemonClient, "sharedDesign" | "writeSharedDesign" | "libraryPeople"> & Partial<Pick<DaemonClient, "acknowledgeDesignReceipts" | "sharedDesignHistory" | "sharedDesignRevisionChanges" | "restoreSharedDesign" | "designPeople" | DesignAccessCalls>> & { unshareDesign?(id: string, repo?: string): Promise<import("../../../api/client").SharedDesign> };
/* The same, for an editor of a design someone else shared. */
export type DesignAccessCalls = "designAccess" | "inviteDesignPerson" | "setDesignPersonAccess" | "setDesignPersonSignOff" | "removeDesignPerson" | "removeDesignScope";

/* A design opened from its share link (lib/deeplink.ts): read only, through the link. */
export type ShareLinkDesignClient = Pick<DaemonClient, "shareLinkDesign">;

/* A design's share link, for its editors on Pro and up (brindle/pro/share_links.py). */
export type ShareLinkClient = Pick<DaemonClient, "designShareLink" | "copyDesignShareLink" | "revokeDesignShareLink"> & Partial<Pick<DaemonClient, "docScopes" | "updateDesignShareLink">>;
/* The same, for the author's plan by its id. */
export type PlanShareLinkClient = Pick<DaemonClient, "planShareLink" | "copyPlanShareLink" | "revokePlanShareLink"> & Partial<Pick<DaemonClient, "docScopes" | "updatePlanShareLink">>;

export type KeptVisualsClient = Pick<DaemonClient, "keptVisuals" | "keptVisualVersions" | "keptVisualPage">;

/* An id as the engine makes them (v_8f2c): letters, digits, _ and -, nothing a path could use. */
const ID = /^[A-Za-z0-9_-]{1,64}$/;

/* The visual a chat link names: brindle://visual/<id>, nothing after it. */
export function visualLink(uri: string): string | null {
  const m = /^brindle:\/\/visual\/([^/?#\s]+)\/?$/i.exec(uri.trim());
  return m && ID.test(m[1]) ? m[1] : null;
}
