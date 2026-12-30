/* Everything the doc reader (PlanReader.tsx, SharedDesignReader.tsx, SharedLinkReader.tsx and what
   they render: the share panel, the toolbar, history, export) asks of a server, as one interface.
   The reader takes it through its props and ReaderClientContext and never reaches for the daemon
   itself, so another host can render the same reader against its own server: the app hands it the
   daemon's client (appReaderClient), a web page would hand it calls to the brindle server.

   Each call is the daemon client's own signature (DaemonClient[name]), so the app's implementation
   is checked against this list at compile time. Most groups are optional: a reader shows what its
   host offers. The app-only capabilities (Build and Send back, Keep, the session's workers, live
   co-editing) are optional too; a host without them offers "Open in brindle" (`openInApp`) where
   the app would act. Freeze and the frozen version's approval are not app-only: a host gives them
   with `liveReview`, without co-editing; the app's live channel carries them with the text. */

import { createContext, useContext } from "react";
import type { DaemonClient, LiveDocState, LiveRefusal, SharedDesign } from "../../../api/client";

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
  restorePlan?: Call<"restorePlan">;
  sharedDesignHistory?: Call<"sharedDesignHistory">;
  sharedDesignRevisionChanges?: Call<"sharedDesignRevisionChanges">;
  restoreSharedDesign?: Call<"restoreSharedDesign">;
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
  /* Stop sharing a design with everyone (the owner's): a host that can take every person and scope off it. */
  unshareDesign?(id: string, repo?: string): Promise<SharedDesign>;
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

  /* The live review of a shared doc, without its text: the review's state as it changes (the
     version frozen for sign-off, who signed it, its gate) and Freeze and Reopen (the Library's
     POST /freeze). Approve then names the frozen version (signOffPlan's `version`). A host with
     the app's live channel (`visualLive`) needs none: that channel carries the review too
     (reviewChannel below). */
  liveReview?(id: string, handlers: LiveReviewHandlers): LiveReview;

  /* App-only. Build and Send back (the verdict to the session's supervisor), closing or
     withdrawing a build, Keep, and the live channel
     the daemon relays: co-editing (Editing a doc under live review), who is in the doc, and the
     review with it. */
  decidePlan?: Call<"decidePlan">;
  cancelPlan?: Call<"cancelPlan">;
  /* Drafts and versions (docs/design/plan-versions.md): Ask for approval of the draft, Approve the
     version out for approval, Build the latest approved one, start or discard a draft, and read the
     versions (an earlier one opens read-only). */
  askPlanApproval?: Call<"askPlanApproval">;
  withdrawPlanAsk?: Call<"withdrawPlanAsk">;
  approvePlanVersion?: Call<"approvePlanVersion">;
  buildPlanVersion?: Call<"buildPlanVersion">;
  startPlanDraft?: Call<"startPlanDraft">;
  discardPlanDraft?: Call<"discardPlanDraft">;
  planVersion?: Call<"planVersion">;
  /* Mark a never-shared plan shipped, or move it back. */
  shipPlan?: Call<"shipPlan">;
  /* Compare the latest version with the code, and update the plan to as-built. */
  comparePlan?: Call<"comparePlan">;
  choosePlanDifferences?: Call<"choosePlanDifferences">;
  updatePlanAsBuilt?: Call<"updatePlanAsBuilt">;
  planAsBuiltChanges?: Call<"planAsBuiltChanges">;
  approvePlanAsBuilt?: Call<"approvePlanAsBuilt">;
  withdrawPlanApproval?: Call<"withdrawPlanApproval">;
  keepVisual?: Call<"keepVisual">;
  unkeepVisual?: Call<"unkeepVisual">;
  visualLive?: Call<"visualLive">;
  /* Whether this reader can route questions to a supervisor. Defaults to enabled. */
  canAskBrindle?: boolean;
  /* A host without the app opens the doc there instead: where Build would be, and in the
     Viewing menu. The app itself has no such action. */
  openInApp?(): void;
}

/* What the review tells the reader: its state each time it changes, a Freeze or Reopen that
   didn't happen and why, and the end of it (4404: the doc has no live review). */
export interface LiveReviewHandlers {
  onState(state: LiveDocState): void;
  onRefused?(refused: LiveRefusal): void;
  onClose?(code: number): void;
}
/* An open review: the author's Freeze and Reopen, and `refresh` after this person's sign-off
   (the review's state is sent again, its sign-offs as the Library has them now). */
export interface LiveReview {
  freeze(): void;
  reopen(): void;
  refresh(): void;
  close(): void;
}

/* The channel the reader's review runs on (DocPresence): the app's live channel, which carries the
   review with the text, or else the host's review alone, as a channel with no text: no updates,
   no presence, nothing to type in. The same object for the same client, so the review stays open
   across renders. null: the host has no live review. */
type ReviewChannel = Pick<DaemonClient, "visualLive">;
const adapted = new WeakMap<ReaderClient, ReviewChannel>();
export function reviewChannel(client: ReaderClient | null | undefined): ReviewChannel | null {
  if (!client) return null;
  if (client.visualLive) return client as ReviewChannel;
  if (!client.liveReview) return null;
  let channel = adapted.get(client);
  if (!channel) {
    channel = {
      visualLive: (id, handlers) => {
        const review = client.liveReview!(id, {
          onState: (state) => handlers.onState?.(state),
          onRefused: (refused) => handlers.onRefused?.(refused),
          onClose: (code) => handlers.onClose?.(code),
        });
        return {
          sendUpdate: () => {},
          sendAwareness: () => {},
          freeze: () => review.freeze(),
          reopen: () => review.reopen(),
          refresh: () => review.refresh(),
          close: () => review.close(),
        };
      },
    };
    adapted.set(client, channel);
  }
  return channel;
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
