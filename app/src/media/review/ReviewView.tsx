import { useState } from "react";
import type { DaemonClient } from "../../api/client";
import { StoryComposer } from "../composer/ReviewComposer";
import { EmailEditor } from "../email/EmailEditor";
import type { EmailDraft } from "../email/types";
import type { TodayData } from "../types";
import type { ReviewData, ReviewStory } from "./types";
import { DoneView, HeldStep, RepliesStep } from "./steps";
import { FIXTURE_REVIEW, nextStep, reviewSteps, startStep, type ReviewDispatch, type ReviewState } from "./state";

/* The morning review, one story at a time: each story opens in the post editor with a tab for every network's version,
   to read, edit and approve. After the stories come the replies, the post that is held, and the all-clear. */

/* `open` is the post a row opened; without it the review picks up where the person left off. `today` is Today as it
   stands, for the all-clear's list. */
export function ReviewView({ open, state, dispatch, today, onClose, data = FIXTURE_REVIEW, busy = false, error, client, onAccounts, onDraftEmail, onEmailChanged }: {
  open?: string; state: ReviewState; dispatch: ReviewDispatch; today: TodayData; onClose: () => void;
  data?: ReviewData; busy?: boolean; error?: string; client?: DaemonClient | null; onAccounts?: () => void;
  onDraftEmail?(story: ReviewStory, account: string): Promise<EmailDraft>;
  onEmailChanged?(story: ReviewStory, email: EmailDraft): void;
}) {
  const steps = reviewSteps(data);
  const [at, setAt] = useState(() => startStep(steps, data, state, open));
  const step = steps[at];
  const live = data !== FIXTURE_REVIEW;
  const next = () => setAt((i) => nextStep(steps, data, state, i));
  const omissions = data.omissions?.filter((item) =>
    step.kind === "story" ? item.storyId === step.story.id :
    step.kind === "done" && !data.stories.some((story) => story.id === item.storyId));
  return (
    <fieldset data-review disabled={busy} className="flex min-h-0 min-w-0 flex-1 flex-col">
      {error && <p role="alert" className="px-10 py-2 text-sm text-fail">{error}</p>}
      {step.kind === "done" && !!omissions?.length && (
        <ul aria-label="Networks left off" className="mx-auto max-h-24 w-full max-w-[680px] overflow-y-auto px-4 py-2 text-sm text-ink-2">
          {omissions.map((item) => <li key={item.id}>{item.title} · {item.reason}</li>)}
        </ul>
      )}
      {step.kind === "story" && (
        <StoryComposer key={step.story.id} client={client} story={step.story} accounts={data.accounts} index={at} total={data.stories.length} state={state} dispatch={dispatch} onBack={onClose} onNext={next} onAccounts={onAccounts}
          onDraftEmail={onDraftEmail} onEmailChanged={onEmailChanged}
          omissionNote={omissions?.map((item) => item.reason).join(" ")} />
      )}
      {step.kind === "replies" && <RepliesStep replies={data.replies} live={live} state={state} dispatch={dispatch} onBack={onClose} onNext={next} />}
      {step.kind === "email" && client && (
        <EmailEditor
          key={step.email.id}
          client={client}
          draft={step.email}
          backLabel="Today"
          onBack={onClose}
          onDecided={(status) => dispatch({ type: "email", id: step.email.id, status }, next)}
        />
      )}
      {step.kind === "held" && <HeldStep key={step.item.id} item={step.item} live={live} state={state} dispatch={dispatch} onBack={onClose} onNext={next} />}
      {step.kind === "done" && <DoneView today={today} live={live} onClose={onClose} />}
    </fieldset>
  );
}
