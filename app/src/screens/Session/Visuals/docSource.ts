/* Where the doc on screen (PlanReader.tsx) gets its content and sends what the person writes: one
   interface, so the screen doesn't care which it is. Two sources today: the author's plan on this
   machine, and a design someone else shared, read from the Library by its doc id. */

import type { Plan, PlanAnchor, PlanChange, SharedDesign } from "../../../api/client";
import { DaemonError } from "../../../api/errors";
import type { ShareLinkDesignClient, SharedDesignClient } from "./client";
import type { PlanReaderClient } from "./readerClient";
import type { SharePeopleTarget } from "./SharePanel";
import type { HistoryClient } from "./DocHistory";
import type { PlanDeliveryItem as Delivery } from "../../../api/client";

export interface DocSource<P extends Plan = Plan> {
  /* The doc's own id there: a plan's, or a Library doc's. Anything kept about a doc is keyed by it. */
  readonly id: string;
  /* The local plan delivers replies in a thread where its supervisor has spoken. */
  readonly repliesReach?: boolean;
  /* The Library can send an explicit reply question to the asker's supervisor. */
  readonly replyQuestions?: boolean;
  history?: HistoryClient;
  restore?(rev: number, from: number): Promise<P>;
  people?: SharePeopleTarget;
  /* Consume the first scope share when its review gate opens, even if the panel has closed. */
  takeFirstScopeSync?(): Promise<boolean> | undefined;
  read(): Promise<P>;
  comment(rev: number, anchor: PlanAnchor, text: string, question: boolean, submissionId?: string): Promise<P>;
  requestChanges?(rev: number, anchor: PlanAnchor, text: string, submissionId?: string): Promise<P>;
  /* `question`: explicitly ask the person's supervisor with this reply. */
  reply(rev: number, thread: number, text: string, question?: boolean, submissionId?: string): Promise<P>;
  resolve(rev: number, thread: number, resolved: boolean): Promise<P>;
  suggest(rev: number, change: PlanChange, text?: string): Promise<P>;
  vote(rev: number, decision: string, option: string): Promise<P>;
  /* Own answers on a decision (brindle/plan_answers.py): add one (and pick it), reword or take back one's own. */
  answers?: {
    add(rev: number, decision: string, text: string): Promise<P>;
    edit(rev: number, answer: string, text: string): Promise<P>;
    remove(rev: number, answer: string): Promise<P>;
  };
  /* Reviewing someone else's design: this person's own sign-off. */
  signOff?(rev: number, version?: number, submissionId?: string): Promise<P>;
  /* Whether a failed read means this person can no longer open the doc, so it leaves the screen. */
  lost?(e: unknown): boolean;
}

/* The daemon can acknowledge a write before it can supply a fresh design. */
export function planAfterWrite(plan: Plan, result: Plan, viewer?: string | null): Plan | null {
  if (result.id !== plan.id || (viewer && "me" in result && result.me !== viewer)) return null;
  if (result.rev !== undefined) return result;
  return viewer && "me" in result && result.me === viewer && Array.isArray(result.outbox)
    ? { ...plan, outbox: result.outbox }
    : null;
}

export function planSource(client: PlanReaderClient, id: string): DocSource {
  let firstScopeSync: Promise<boolean> | undefined;
  return {
    id,
    repliesReach: true,
    takeFirstScopeSync: () => {
      const pending = firstScopeSync;
      firstScopeSync = undefined;
      return pending;
    },
    people: client.libraryPeople && client.planAccess && client.invitePlanPerson && client.setPlanPersonAccess && client.setPlanPersonSignOff
      && client.removePlanPerson && client.removePlanScope ? {
      members: () => client.libraryPeople!(),
      access: () => client.planAccess!(id),
      syncAccess: client.syncPlanAccess && (async () => {
        const synced = await client.syncPlanAccess!(id).catch(() => undefined);
        return synced?.access ?? client.planAccess!(id);
      }),
      invite: (sub, access, signOff) => client.invitePlanPerson!(id, sub, access, signOff),
      change: (sub, access) => client.setPlanPersonAccess!(id, sub, access),
      signOff: (sub, must) => client.setPlanPersonSignOff!(id, sub, must),
      revoke: (sub) => client.removePlanPerson!(id, sub),
      revokeScope: (scope) => client.removePlanScope!(id, scope),
      shareScope: client.sharePlan && ((scope, access, onlyIfExists, includeAccess) => {
        const request = client.sharePlan!(id, scope, undefined, access, onlyIfExists, includeAccess);
        firstScopeSync = includeAccess ? request.then(reply => !!reply.gate && "access" in reply, () => false) : undefined;
        return request;
      }),
      stopAll: client.unsharePlan && (() => client.unsharePlan!(id)),
      invites: client.planInvites && (() => client.planInvites!(id)),
      ack: client.ackPlanInvites && ((receipts) => client.ackPlanInvites!(id, receipts)),
      dismiss: client.dismissPlanInvite && ((sub, rev) => client.dismissPlanInvite!(id, sub, rev)),
    } : undefined,
    history: client.planHistory && client.planRevisionChanges ? {
      planHistory: (planId) => client.planHistory!(planId),
      planRevisionChanges: (planId, rev) => client.planRevisionChanges!(planId, rev),
    } : undefined,
    restore: client.restorePlan && ((rev, from) => client.restorePlan!(id, rev, from)),
    read: () => client.plan(id),
    comment: (rev, anchor, text, question, submissionId) => client.commentPlan(id, rev, anchor, text, question, submissionId),
    reply: (_rev, thread, text, question, submissionId) => client.replyPlan(id, thread, text, question, submissionId),
    resolve: (_rev, thread, resolved) => client.resolvePlanThread(id, thread, resolved),
    suggest: (rev, change, text) => client.suggestPlan(id, rev, change, text),
    vote: (rev, decision, option) => client.confirmPlan(id, rev, decision, option),
    answers: client.addPlanAnswer && client.changePlanAnswer ? {
      add: (rev, decision, text) => client.addPlanAnswer!(id, rev, decision, text),
      edit: (rev, answer, text) => client.changePlanAnswer!(id, rev, answer, { text }),
      remove: (rev, answer) => client.changePlanAnswer!(id, rev, answer, { remove: true }),
    } : undefined,
  };
}

/* Refused outright, signed out, or the org's key revoked: the Library won't show it any more. */
const accessGone = (e: unknown) => e instanceof DaemonError && ([401, 402, 403, 404].includes(e.status) || e.code === "key_unavailable");

export function sharedPlanUnavailable(error: unknown): string | null {
  if (!(error instanceof DaemonError)) return null;
  if (error.status === 403 && error.code !== "not_entitled") return "This plan isn't shared with you.";
  if (error.status === 404) return "This plan isn't shared with you, or it was deleted.";
  return null;
}

/* A design opened from its share link (lib/deeplink.ts): read through the link, as the web page reads it,
   and read only. Its id is the daemon's (a hash of the token, never the token). */
export function linkSource(client: ShareLinkDesignClient, token: string, id: string): DocSource<SharedDesign> {
  const readOnly = () => Promise.reject(new Error("A plan opened from a link is read only here."));
  return {
    id,
    read: () => client.shareLinkDesign(token),
    comment: readOnly,
    reply: readOnly,
    resolve: readOnly,
    suggest: readOnly,
    vote: readOnly,
    lost: accessGone,
  };
}

type SharedSourceClient = Omit<SharedDesignClient, "libraryPeople"> & Partial<Pick<SharedDesignClient, "libraryPeople">>;

export function sharedSource(client: SharedSourceClient, id: string, repo?: string,
                             sending?: (item: Delivery | null) => void): DocSource<SharedDesign> {
  const send = async (tail: string, body: Record<string, unknown>, submissionId?: string) => {
    const payload = repo ? { ...body, repo } : body;
    if (!["comments", "suggestions", "votes", "sign-offs"].includes(tail))
      return client.writeSharedDesign(id, tail, payload);
    const client_id = submissionId ?? crypto.randomUUID();
    const target = tail === "sign-offs" && typeof body.version === "number" ? { ...body, rev: body.version } : body;
    sending?.({ client_id, tail: "/" + tail, body: target, state: "waiting" });
    try {
      return await client.writeSharedDesign(id, tail, { ...payload, client_id });
    } finally {
      sending?.(null);
    }
  };
  return {
    id,
    replyQuestions: true,
    people: client.libraryPeople && client.designAccess && client.inviteDesignPerson && client.setDesignPersonAccess && client.setDesignPersonSignOff
      && client.removeDesignPerson && client.removeDesignScope ? {
      members: () => client.libraryPeople!(repo),
      access: () => client.designAccess!(id, repo),
      invite: (sub, access, signOff) => client.inviteDesignPerson!(id, sub, access, signOff, repo),
      change: (sub, access) => client.setDesignPersonAccess!(id, sub, access, repo),
      signOff: (sub, must) => client.setDesignPersonSignOff!(id, sub, must, repo),
      revoke: (sub) => client.removeDesignPerson!(id, sub, repo),
      revokeScope: (scope) => client.removeDesignScope!(id, scope, repo),
      stopAll: client.unshareDesign && (() => client.unshareDesign!(id, repo)),
    } : undefined,
    history: client.sharedDesignHistory && client.sharedDesignRevisionChanges ? {
      planHistory: (docId) => client.sharedDesignHistory!(docId, repo),
      planRevisionChanges: (docId, rev) => client.sharedDesignRevisionChanges!(docId, rev, repo),
    } : undefined,
    restore: client.restoreSharedDesign && ((rev, from) => client.restoreSharedDesign!(id, rev, from, repo)),
    read: () => client.sharedDesign(id, repo),
    comment: (rev, anchor, text, question, submissionId) => send("comments", { rev, anchor, text, ...(question ? { question } : {}) }, submissionId),
    requestChanges: (rev, anchor, text, submissionId) => send("comments", { rev, anchor, text, request_changes: true }, submissionId),
    reply: (rev, thread, text, question, submissionId) => send("comments", { rev, parent: thread, text, ...(question ? { question } : {}) }, submissionId),
    resolve: (rev, thread, resolved) => send(`threads/${thread}`, { rev, action: resolved ? "resolve" : "reopen" }),
    suggest: (rev, change, text = "") => send("suggestions", { rev, ...change, text }),
    vote: (rev, decision, option) => send("votes", { rev, decision, option }),
    answers: {
      add: (rev, decision, text) => send("answers", { rev, decision, text }),
      edit: (rev, answer, text) => send(`answers/${encodeURIComponent(answer)}`, { rev, text }),
      remove: (rev, answer) => send(`answers/${encodeURIComponent(answer)}`, { rev, remove: true }),
    },
    signOff: (rev, version, submissionId) => send("sign-offs", { rev, ...(version === undefined ? {} : { version }) }, submissionId),
    lost: accessGone,
  };
}
