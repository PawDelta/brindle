import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { useCaptureMediaAction } from "../serverSignIn";
import type { EmailDraft } from "../email/types";
import type { TodayData } from "../types";
import { ReviewHead } from "./chrome";
import { ReviewView } from "./ReviewView";
import { useReview, type ReviewAction, type ReviewDispatch } from "./state";
import type { MediaReviewData, ReviewData, ReviewDecision, ReviewDecisionResult, ReviewStory } from "./types";

/* The editor holds one set of words, one picture and one time per network. Where a story was drafted for two
   accounts on the same network, each account after the first gets a card of its own, so none overwrites another. */
function perAccount(story: MediaReviewData["stories"][number]): (MediaReviewData["stories"][number] & { group: string })[] {
  const cards: MediaReviewData["stories"][number]["versions"][] = [];
  for (const version of story.versions) {
    const free = cards.find((card) => card.every((other) => other.platform !== version.platform));
    if (free) free.push(version);
    else cards.push([version]);
  }
  return cards.map((versions, i) => ({ ...story, email: i === 0 ? story.email : undefined, group: story.id, id:i ? `${story.id}:${i}` : story.id, versions }));
}

function loadBatch(batch: MediaReviewData) {
  const revisions = new Map<string, number>();
  for (const story of batch.stories) {
    for (const version of story.versions) revisions.set(version.draftId, version.revision);
  }
  for (const draft of [...batch.replies, ...batch.held]) revisions.set(draft.id, draft.revision);
  const data: ReviewData = {
    stories: batch.stories.flatMap(perAccount),
    accounts: batch.accounts?.map((a) => ({ ...a, name: a.name ?? a.handle })),
    replies: batch.replies,
    omissions: batch.omissions,
    // ready ones and held ones: a held email's step says why, and is where its words get changed
    emails: batch.emails ?? [],
    held: batch.held.map((item) => ({
      id: item.id, title: item.title ?? "Draft", draft: item.text, platform: item.platform, limit: item.limit, handle: item.handle, own: item.own,
      reason: { title: item.reasons[0] ?? "Held for review", detail: item.reasons.slice(1).join(" ") },
      options: [{ id: "hold", title: "Keep holding", detail: "", post: "" }],
      time: "", sources: [], publicPost: undefined,
    })),
  };
  return { data, revisions };
}

function decisions(action: Exclude<ReviewAction, { type: "copy" | "email" }>): [string | undefined, ReviewDecision[]] {
  switch (action.type) {
    case "text": return [action.version.draftId, [{ action: "edit", text: action.text }]];
    case "approve": return [action.version.draftId, [action.at ? { action: "approve", at: action.at } : { action: "approve" }]];
    case "skip": return [action.version.draftId, [{ action: "skip" }]];
    case "plan": return [action.version.draftId, [{ action: "plan", at: action.at, off: action.off, accountId: action.accountId, media: action.media, title: action.title }]];
    case "replyText": return [action.id, [{ action: "edit", text: action.text }]];
    case "reply": return [action.id, [{ action: action.status === "approved" ? "approve" : "skip" }]];
    case "held": return [action.id, action.text !== undefined
      ? [{ action: "edit", text: action.text }, { action: "approve" }]
      : [{ action: action.skip ? "skip" : "hold" }]];
  }
}

export function EngineReview({ client, open, today, onClose, onChanged, onAccounts }: {
  client: DaemonClient; open?: string; today: TodayData; onClose: () => void; onChanged: () => void; onAccounts?: () => void;
}) {
  const [batch, setBatch] = useState<ReturnType<typeof loadBatch>>();
  const [error, setError] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [review, commit] = useReview();
  const request = useRef<AbortController | null>(null);
  const saving = useRef(false);
  const captureAction = useCaptureMediaAction(client);
  useEffect(() => {
    const active = new AbortController();
    request.current = active;
    client.mediaReview().then((value) => {
      if (!active.signal.aborted) setBatch(loadBatch(value));
    }, () => {
      if (!active.signal.aborted) setError("Couldn’t load the morning review.");
    });
    return () => active.abort();
  }, [client]);

  if (!batch) return (
    <div className="flex min-h-0 flex-1 flex-col">
      <ReviewHead title="Morning review" onBack={onClose} />
      {error ? <p role="alert" className="px-10 py-2 text-fail">{error}</p> : <p role="status" className="px-10 py-2">Loading review…</p>}
    </div>
  );

  const dispatch: ReviewDispatch = (actions, done, failed, email) => {
    // an email is decided in its own editor, which the engine has already answered
    if (!Array.isArray(actions) && (actions.type === "copy" || actions.type === "email")) {
      commit(actions, done);
      return;
    }
    const active = request.current;
    if (!active || saving.current) { failed?.(); return; }
    const { canWrite, acceptReply } = captureAction();
    const keepReply = async () => !active.signal.aborted && await acceptReply() && !active.signal.aborted;
    if (active.signal.aborted || !canWrite()) { failed?.(); return; }
    saving.current = true;
    setBusy(true);
    setError(undefined);
    void (async () => {
      let changed = false;
      try {
        const storyDecisions: Extract<ReviewAction, { type: "approve" | "skip" }>[] = [];
        for (const action of Array.isArray(actions) ? actions : [actions]) {
          if (action.type === "copy" || action.type === "email") continue;
          if (email && (action.type === "approve" || action.type === "skip")) {
            storyDecisions.push(action);
            continue;
          }
          const [id, writes] = decisions(action);
          if (id === undefined) throw new Error("This draft is no longer in the review.");
          let result: ReviewDecisionResult | undefined;
          for (const write of writes) {
            if (active.signal.aborted) return;
            if (!canWrite()) throw new Error("Couldn’t save this decision.");
            const revision = batch.revisions.get(id);
            if (revision === undefined) throw new Error("This draft is no longer in the review.");
            result = await client.decideMediaReviewDraft(id, { ...write, revision });
            changed = true;
            if (!(await keepReply())) return;
            batch.revisions.set(id, result.revision);
          }
          if (result?.state === "you_send" && action.type === "reply") {
            setBatch((previous) => previous && {
              ...previous, data: { ...previous.data, replies: previous.data.replies.map((reply) => reply.id === id
                ? { ...reply, draft: undefined, copy: review.replyTexts[id] ?? reply.draft } : reply) },
            });
          }
          if (result?.state === "skipped" && action.type === "approve") commit({ ...action, type: "skip" });
          else if (result?.state === "skipped" && action.type === "reply") commit({ ...action, status: "skipped" });
          else commit(action);
        }
        if (email) {
          if (active.signal.aborted) return;
          if (!canWrite()) throw new Error("Couldn’t save this decision.");
          const writes = storyDecisions.map((action) => {
            const [id, [write]] = decisions(action);
            const revision = id === undefined ? undefined : batch.revisions.get(id);
            if (id === undefined || revision === undefined) throw new Error("This draft is no longer in the review.");
            return { ...write, id, revision };
          });
          const result = await client.decideMediaReviewStory(writes, { id: email.id, revision: email.revision });
          changed = true;
          if (!(await keepReply())) return;
          result.versions.forEach((version, index) => {
            batch.revisions.set(version.draftId, version.revision);
            const action = storyDecisions[index];
            commit(version.state === "skipped" ? { ...action, type: "skip" } : action);
          });
          commit({ type: "email", id: email.id, status: "approved" });
        }
        done?.();
      } catch (failure) {
        if (await keepReply()) {
          setError(failure instanceof Error ? failure.message : "Couldn’t save this decision.");
          failed?.();
        }
      } finally {
        const current = !active.signal.aborted && (canWrite() || await keepReply());
        if (!active.signal.aborted) {
          saving.current = false;
          setBusy(false);
          if (changed && current) onChanged();
        }
        if (!current) failed?.();
      }
    })();
  };

  const draftEmail = (story: ReviewStory, account: string) => {
    const id = story.versions[0]?.draftId;
    const revision = id && batch.revisions.get(id);
    if (!id || typeof revision !== "number") throw new Error("This story is no longer in the review.");
    return client.draftMediaEmailVersion("story", account, id, revision);
  };
  const emailChanged = (story: ReviewStory, email: EmailDraft) => {
    setBatch((current) => current && {
      ...current, data: { ...current.data, stories: current.data.stories.map((item) => item.id === story.id ? { ...item, email } : item) },
    });
    if (email.state === "skipped") {
      commit({ type: "email", id: email.id, status: "skipped" });
      onChanged();
    } else if (email.state === "awaiting_approval" || email.state === "embargoed") {
      commit({ type: "email", id: email.id, status: "pending" });
    }
  };
  return <ReviewView open={open} state={review} dispatch={dispatch} today={today} onClose={onClose} data={batch.data} busy={busy} error={error} client={client}
    onAccounts={onAccounts} onDraftEmail={draftEmail} onEmailChanged={emailChanged} />;
}
