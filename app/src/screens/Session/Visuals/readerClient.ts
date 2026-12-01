/* Everything the doc reader (PlanReader.tsx, SharedDesignReader.tsx, SharedLinkReader.tsx and what
   they render: the share panel, the toolbar, history, export) asks of a server, as one interface.
   The reader takes it through its props and ReaderClientContext and never reaches for the daemon
   itself, so another host can render the same reader against its own server: the app hands it the
   daemon's client (appReaderClient), a web page would hand it calls to the brindle server.

   Each call is the daemon client's own signature (DaemonClient[name]), so the app's implementation
   is checked against this list at compile time. Most groups are optional: a reader shows what its
   host offers. The app-only capabilities (Build and Send back, Keep, the session's workers, live
   co-editing) are optional too; a host without them offers "Open in brindle" (`openInApp`) where
   the app would act. Freeze and the frozen version's approval are not app-only: they come with
   the live review channel (`visualLive`), with or without co-editing (`liveReviewOnly`). */

import { createContext, useContext } from "react";
import type { DaemonClient } from "../../../api/client";

type Call<K extends keyof DaemonClient> = DaemonClient[K];

/* The author's own plan: read it and its revisions, and write comments, suggestions, direct edits
   and picks on it (brindle/plans.py, brindle/plan_docs.py). Required to open the author's plan. */
export interface PlanCalls {
  plan: Call<"plan">;
  commentPlan: Call<"commentPlan">;
  replyPlan: Call<"replyPlan">;
  resolvePlanThread: Call<"resolvePlanThread">;
  suggestPlan: Call<"suggestPlan">;
  acceptPlanSuggestion: Call<"acceptPlanSuggestion">;
  rejectPlanSuggestion: Call<"rejectPlanSuggestion">;
  editPlan: Call<"editPlan">;
  confirmPlan: Call<"confirmPlan">;
}

/* A design someone else shared, read and written through the Library (brindle/pro/shared_reader.py).
   Required to open someone else's design. */
export interface SharedDesignCalls {
  sharedDesign: Call<"sharedDesign">;
  writeSharedDesign: Call<"writeSharedDesign">;
  libraryPeople: Call<"libraryPeople">;
}

export interface ReaderClient extends Partial<PlanCalls>, Partial<SharedDesignCalls> {
  /* Revisions: the History menu and what changed between two. */
  planHistory?: Call<"planHistory">;
  planRevisionChanges?: Call<"planRevisionChanges">;
  sharedDesignHistory?: Call<"sharedDesignHistory">;
  sharedDesignRevisionChanges?: Call<"sharedDesignRevisionChanges">;
  /* Own answers on a decision. */
  addPlanAnswer?: Call<"addPlanAnswer">;
  changePlanAnswer?: Call<"changePlanAnswer">;
  /* A shared design's delivered changes, acknowledged. */
  acknowledgeDesignReceipts?: Call<"acknowledgeDesignReceipts">;

  /* Team review of the author's plan: share it and with whom (scopes), its reviewers, approve
     (sign off), the org rules and asking them again, and stop sharing. */
  sharePlan?: Call<"sharePlan">;
  docScopes?: Call<"docScopes">;
  setPlanReviewers?: Call<"setPlanReviewers">;
  syncPlan?: Call<"syncPlan">;
  signOffPlan?: Call<"signOffPlan">;
  overridePlanPolicy?: Call<"overridePlanPolicy">;
  askPlanPolicyAgain?: Call<"askPlanPolicyAgain">;
  previewPlanPolicies?: Call<"previewPlanPolicies">;
  stopSharingPlan?: Call<"stopSharingPlan">;
  planPeople?: Call<"planPeople">;
  /* The share panel's people and scopes on the author's plan. */
  planAccess?: Call<"planAccess">;
  syncPlanAccess?: Call<"syncPlanAccess">;
  invitePlanPerson?: Call<"invitePlanPerson">;
  setPlanPersonAccess?: Call<"setPlanPersonAccess">;
  setPlanPersonSignOff?: Call<"setPlanPersonSignOff">;
  removePlanPerson?: Call<"removePlanPerson">;
  removePlanScope?: Call<"removePlanScope">;
  unsharePlan?: Call<"unsharePlan">;
  planInvites?: Call<"planInvites">;
  ackPlanInvites?: Call<"ackPlanInvites">;
  dismissPlanInvite?: Call<"dismissPlanInvite">;
  /* The same, for an editor of someone else's design. */
  designPeople?: Call<"designPeople">;
  designAccess?: Call<"designAccess">;
  inviteDesignPerson?: Call<"inviteDesignPerson">;
  setDesignPersonAccess?: Call<"setDesignPersonAccess">;
  setDesignPersonSignOff?: Call<"setDesignPersonSignOff">;
  removeDesignPerson?: Call<"removeDesignPerson">;
  removeDesignScope?: Call<"removeDesignScope">;
  /* Share links: the author's plan's, a design's, and a design read through its link. */
  planShareLink?: Call<"planShareLink">;
  copyPlanShareLink?: Call<"copyPlanShareLink">;
  revokePlanShareLink?: Call<"revokePlanShareLink">;
  updatePlanShareLink?: Call<"updatePlanShareLink">;
  designShareLink?: Call<"designShareLink">;
  copyDesignShareLink?: Call<"copyDesignShareLink">;
  revokeDesignShareLink?: Call<"revokeDesignShareLink">;
  updateDesignShareLink?: Call<"updateDesignShareLink">;
  shareLinkDesign?: Call<"shareLinkDesign">;

  /* Export. */
  exportDoc?: Call<"exportDoc">;
  exportVisual?: Call<"exportVisual">;
  docPolicy?: Call<"docPolicy">;
  docExportConfig?: Call<"docExportConfig">;

  /* The account the reader acts as: who it is, the org it works under, signing in again. */
  account?: Call<"account">;
  switchOrg?: Call<"switchOrg">;
  accountLogin?: Call<"accountLogin">;

  /* The live review of a shared doc: its state (the version frozen for sign-off, who signed it,
     its gate), Freeze and Reopen (the channel's freeze() and reopen(), the Library's POST /freeze),
     and who is in the doc. Approve then names the frozen version (signOffPlan's `version`). In
     the app the same channel also carries the co-edited text. */
  visualLive?: Call<"visualLive">;

  /* App-only. Build and Send back (the verdict to the session's supervisor), closing or
     withdrawing a build, the session's workers alongside the plan, and Keep. */
  decidePlan?: Call<"decidePlan">;
  cancelPlan?: Call<"cancelPlan">;
  withdrawPlanApproval?: Call<"withdrawPlanApproval">;
  stopAlongside?: Call<"stopAlongside">;
  keepVisual?: Call<"keepVisual">;
  unkeepVisual?: Call<"unkeepVisual">;
  /* Co-editing (typing in the live text with everyone) is the app's too: a host whose live
     channel carries the review only sets this, and Editing a doc under live review isn't offered
     there. Freeze, Reopen and approving the frozen version still are. */
  liveReviewOnly?: boolean;
  /* A host without the app opens the doc there instead: where Build would be, and in the
     Viewing menu. The app itself has no such action. */
  openInApp?(): void;
}

/* The reader on the author's own plan; on someone else's design. */
export type PlanReaderClient = ReaderClient & PlanCalls;
export type DesignReaderClient = ReaderClient & SharedDesignCalls;

/* The app's implementation: today's daemon calls, every one of them. */
export function appReaderClient(daemon: DaemonClient): ReaderClient & PlanCalls & SharedDesignCalls {
  return daemon;
}

/* The host's client, for the parts of the reader that act on the account rather than the doc
   (sign in, switch org) and for "Open in brindle". Provided by each reader around its doc. */
export const ReaderClientContext = createContext<ReaderClient | null>(null);

export function useReaderClient(): ReaderClient | null {
  return useContext(ReaderClientContext);
}
