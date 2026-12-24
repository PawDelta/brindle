import { useState } from "react";
import { overBy as countOver } from "../composer/counting";
import { shortenText } from "../composer/shorten";
import type { Attached } from "../composer/rules";
import { BLEND_PICTURE } from "../art";
import { ACCOUNTS } from "../fixtures";
import { PLATFORM_NAMES, type Platform, type TodayData } from "../types";
import { HELD, REPLIES, STORIES, type Version } from "./fixtures";
import type { EmailDraft } from "../email/types";
import type { ReviewData, ReviewStory, ReviewVersion } from "./types";

/* The demo team has every network connected, one account on each for the review. */
const DEMO_ACCOUNTS = (Object.keys(PLATFORM_NAMES) as Platform[]).map((platform) => {
  const { id, handle, name } = ACCOUNTS.find((a) => a.platform === platform)!;
  return { id, platform, handle, name };
});
const PICTURE: Attached = { kind: "image", width: 1200, height: 630, seconds: 0, alt: "Beans, ground coffee and a latte on a wooden board", url: BLEND_PICTURE };
// an upright clip with no bytes behind it: the preview draws its frame
const CLIP: Attached = { kind: "video", url: "data:video/mp4,", width: 1080, height: 1920, seconds: 34 };

const demoVersion = (platform: Platform, time: string, limit: number, text: string, more: Partial<ReviewVersion> = {}): ReviewVersion => {
  const account = DEMO_ACCOUNTS.find((a) => a.platform === platform)!;
  return { platform, time, limit, text, accountId: account.id, handle: account.handle, ...more };
};
const BLEND = "Winter Blend is back on Thursday. Dark chocolate, roasted hazelnut and a little orange peel. #WinterBlend";
const ROAST = "Winter Blend, fresh out of the roaster. Back on Thursday. #WinterBlend";

/* A picture post for five networks and a video for the other two. */
const DEMO_STORIES: ReviewStory[] = [
  {
    id: "winter-blend", title: "Winter Blend, on every network", sources: [{ kind: "file", title: "Your blog post", detail: "fernhill.coffee" }],
    versions: ([["x", 280], ["bluesky", 300], ["linkedin", 3000], ["instagram", 2200], ["facebook", 63206]] as const)
      .map(([platform, limit]) => demoVersion(platform, "09:00", limit, BLEND, { media: [PICTURE] })),
  },
  {
    id: "roast", title: "Roasting the Winter Blend", sources: [{ kind: "file", title: "Roasting clip", detail: "Your video" }],
    versions: [
      demoVersion("youtube", "14:00", 5000, ROAST, { media: [CLIP], title: "Roasting the Winter Blend" }),
      demoVersion("tiktok", "14:00", 2200, ROAST, { media: [CLIP] }),
    ],
  },
];

export const FIXTURE_REVIEW: ReviewData = {
  stories: [...STORIES, ...DEMO_STORIES], replies: REPLIES, held: [HELD], accounts: DEMO_ACCOUNTS,
  /* A network Media left off, with the engine's reason. */
  omissions: [{ id: "p1-tiktok", storyId: "p1", title: "Winter Blend is back", platform: "tiktok", reason: "TikTok needs a video with every post." }],
};
export const versionKey = (version: ReviewVersion) => version.draftId ?? version.platform;

/* What the person has done in the morning review. It lives above the review (in MediaScreen), so Today can show
   the result once they go back to it. */

export type HeldChoice = "name" | "link" | "own" | "hold";

export interface ReviewState {
  /* A version's text once it was edited or shortened, per story. */
  texts: Record<string, Record<string, string>>;
  approved: Record<string, Record<string, true>>;
  skipped: Record<string, Record<string, true>>;
  replies: Record<string, "approved" | "skipped">;
  replyTexts: Record<string, string>;
  /* The latest clipboard write for a reply the person sends themselves. It lives here, not in the step, so a write that
     is still pending when they leave Review stays the one in flight when they come back, and its answer is kept. */
  copy: { id: string; status: "pending" | "done" | "failed" } | null;
  held: Record<string, { choice: HeldChoice; text?: string }>;
  /* The emails decided in the review: the engine has kept each one, so they only say which steps are done. */
  emails?: Record<string, "approved" | "skipped">;
  /* What Change decided for a version, per story: kept by the engine, and here so reopening the story shows it. */
  plans: Record<string, Record<string, PlanState>>;
  /* The stories whose words were saved since the engine sent them: its facts check was of the old ones. */
  unchecked?: Record<string, true>;
}

/* What Change and the editor decided for a version: time, on or off, account, and the picture, video and title it posts with. */
export interface PlanState { at?: string; off?: boolean; accountId?: string; media?: Attached[]; title?: string }

export const INITIAL_REVIEW: ReviewState = { texts: {}, approved: {}, skipped: {}, replies: {}, replyTexts: {}, copy: null, held: {}, plans: {} };

export type ReviewAction =
  | { type: "text"; story: ReviewStory; version: ReviewVersion; text: string }
  | { type: "approve"; story: ReviewStory; version: ReviewVersion; at?: string }
  | { type: "skip"; story: ReviewStory; version: ReviewVersion }
  | ({ type: "plan"; story: ReviewStory; version: ReviewVersion } & PlanState)
  | { type: "reply"; id: string; status: "approved" | "skipped" }
  | { type: "replyText"; id: string; text: string; original?: string }
  | { type: "copy"; id: string; status: "pending" | "done" | "failed" }
  | { type: "email"; id: string; status: "approved" | "skipped" | "pending" }
  | { type: "held"; id: string; choice: HeldChoice; text?: string; skip?: boolean };

/* `done` is called once the decisions are kept; `failed` where they could not be (the review shows why). */
export type ReviewDispatch = (action: ReviewAction | ReviewAction[], done?: () => void, failed?: () => void, email?: EmailDraft) => void;

export function reviewReducer(s: ReviewState, a: ReviewAction): ReviewState {
  switch (a.type) {
    case "text": {
      const id = a.story.id;
      const key = versionKey(a.version);
      const was = textOf(a.story, a.version, s);
      const approved = { ...s.approved[id] };
      // An approval is of the words that were read: changing them takes it back.
      if (a.text !== was) delete approved[key];
      const unchecked = { ...s.unchecked, [a.story.group ?? id]: true as const };
      return { ...s, texts: { ...s.texts, [id]: { ...s.texts[id], [key]: a.text } }, approved: { ...s.approved, [id]: approved }, unchecked };
    }
    case "plan": {
      const { type: _type, story, version, ...plan } = a;
      void _type;
      // a picture or title the action does not carry stays as it was kept
      const kept = planOf(story, version, s);
      const next = { ...plan, media: plan.media ?? kept.media, title: plan.title ?? kept.title };
      return { ...s, plans: { ...s.plans, [story.id]: { ...s.plans[story.id], [versionKey(version)]: next } } };
    }
    case "approve":
    case "skip":
      return a.type === "approve"
        ? { ...s, approved: { ...s.approved, [a.story.id]: { ...s.approved[a.story.id], [versionKey(a.version)]: true } } }
        : { ...s, skipped: { ...s.skipped, [a.story.id]: { ...s.skipped[a.story.id], [versionKey(a.version)]: true } } };
    case "reply":
      return { ...s, replies: { ...s.replies, [a.id]: a.status } };
    case "replyText": {
      const replies = { ...s.replies };
      // As with a post, an approval is of the words that were read: changed words have to be approved again.
      if (a.text !== (s.replyTexts[a.id] ?? a.original)) delete replies[a.id];
      return { ...s, replies, replyTexts: { ...s.replyTexts, [a.id]: a.text } };
    }
    case "copy":
      // one write at a time: a new one cannot start while another is pending
      return a.status === "pending" && s.copy?.status === "pending" ? s : { ...s, copy: { id: a.id, status: a.status } };
    case "email": {
      const emails = { ...s.emails };
      if (a.status === "pending") delete emails[a.id];
      else emails[a.id] = a.status;
      return { ...s, emails };
    }
    case "held":
      return { ...s, held: { ...s.held, [a.id]: { choice: a.choice, text: a.text } } };
  }
}

export function useReview(): [ReviewState, ReviewDispatch] {
  const [state, setState] = useState(INITIAL_REVIEW);
  return [state, (action, done) => {
    setState((current) => Array.isArray(action) ? action.reduce(reviewReducer, current) : reviewReducer(current, action));
    done?.();
  }];
}

export const textOf = (story: ReviewStory, version: ReviewVersion, s: ReviewState): string => s.texts[story.id]?.[versionKey(version)] ?? version.text;

/* What Change decided for a version: this session's, else the one the engine kept. */
export const planOf = (story: ReviewStory, version: ReviewVersion, s: ReviewState): PlanState =>
  s.plans[story.id]?.[versionKey(version)] ?? { ...version.plan, accountId: version.accountId, media: version.media ?? [], title: version.title ?? "" };

/* How far a version is over its network's limit, by the editor's one counter. */
export const overBy = (version: Pick<Version, "platform" | "limit">, text: string): number => countOver(version.platform, text, "", version.limit);

/* Shorten: the text as it stands, cut back to a sentence, clause or word that fits, with a trailing command kept
   while it leaves room. Null where nothing is over. */
export function shorten(version: Pick<Version, "platform" | "limit">, text: string): { text: string; cut: string } | null {
  return shortenText(version.platform, text, version.limit);
}

/* Over its limit with words the person changed or saved: Media's own untouched drafts are never warned about. */
export const isOver = (story: ReviewStory, version: ReviewVersion, s: ReviewState): boolean => {
  const text = textOf(story, version, s);
  return (!!version.own || text !== version.text) && overBy(version, text) > 0;
};

/* A version can be approved while it fits. */
export const pendingVersions = (story: ReviewStory, s: ReviewState) => story.versions.filter((v) =>
  !s.approved[story.id]?.[versionKey(v)] && !s.skipped[story.id]?.[versionKey(v)]);
const storyApproved = (story: ReviewStory, s: ReviewState): boolean => story.versions.every((v) => s.approved[story.id]?.[versionKey(v)]);

/* The steps of the review, in order: each story, the replies, the held post, then the all-clear. */
export type Step = { kind: "story"; story: ReviewStory } | { kind: "replies" } | { kind: "email"; email: EmailDraft } | { kind: "held"; item: ReviewData["held"][number] } | { kind: "done" };
export const reviewSteps = (data: ReviewData): Step[] => [
  ...data.stories.map((story): Step => ({ kind: "story", story })),
  ...(data.replies.length ? [{ kind: "replies" } as const] : []),
  ...(data.emails ?? []).map((email): Step => ({ kind: "email", email })),
  ...data.held.map((item): Step => ({ kind: "held", item })),
  { kind: "done" },
];

const handled = (step: Step, s: ReviewState, data: ReviewData): boolean => {
  if (step.kind === "story") return pendingVersions(step.story, s).length === 0
    && (!step.story.email || !!s.emails?.[step.story.email.id]);
  if (step.kind === "replies") {
    const pending = data.replies.filter((r) => r.draft);
    return pending.length > 0 && pending.every((r) => s.replies[r.id]);
  }
  if (step.kind === "held") return !!s.held[step.item.id];
  if (step.kind === "email") return !!s.emails?.[step.email.id];
  return true;
};

/* The step after `from`: the next one still waiting, looking past the end and then from the start (the person may
   have come in at a later row), and the all-clear only once nothing is. The step they are on is never its own
   answer, since what they just did there may not be in `s` yet. */
export function nextStep(steps: Step[], data: ReviewData, s: ReviewState, from: number): number {
  const last = steps.length - 1;
  for (let i = 1; i < last; i++) {
    const at = (from + i) % last;
    if (at !== from && !handled(steps[at], s, data)) return at;
  }
  return last;
}

/* Where the Review button opens: the post that was clicked, else the first step still waiting. */
export function startStep(steps: Step[], data: ReviewData, s: ReviewState, post?: string): number {
  if (post) {
    const i = steps.findIndex((st) => (st.kind === "story" && (st.story.id === post || st.story.email?.id === post || st.story.versions.some((v) => v.draftId === post)))
      || (st.kind === "held" && st.item.id === post) || (st.kind === "email" && st.email.id === post) || (st.kind === "replies" && data.replies.some((r) => r.id === post)));
    if (i >= 0) return i;
  }
  const i = steps.findIndex((st) => !handled(st, s, data));
  return i < 0 ? steps.length - 1 : i;
}

/* Today with the review applied: a post whose versions are all approved is scheduled, a version that now fits
   loses its flag, and a held post the person released is scheduled at its time. */
export function withReview(today: TodayData, s: ReviewState): TodayData {
  const flagged = (title: string, platform: Platform, was?: boolean): boolean | undefined => {
    const story = STORIES.find((st) => st.title === title);
    const version = story?.versions.find((v) => v.platform === platform);
    return story && version ? isOver(story, version, s) || undefined : was;
  };
  const posts = today.posts.map((p) => {
    const story = STORIES.find((st) => st.id === p.id);
    if (story) {
      const slots = p.slots.map((slot) => ({ ...slot, flagged: flagged(p.title, slot.platform, slot.flagged) }));
      const scheduled = storyApproved(story, s);
      const stillOver = story.versions.some((v) => isOver(story, v, s));
      return { ...p, slots, scheduled, note: scheduled || !stillOver ? undefined : p.note };
    }
    const held = s.held[p.id];
    if (p.id === HELD.id && held && held.choice !== "hold") {
      // it goes out with the words the person approved, not the draft that was held
      return { ...p, held: false, scheduled: true, body: held.text ?? p.body, slots: [{ ...p.slots[0], time: HELD.time }], note: undefined };
    }
    return p;
  });
  const events = today.events.map((e) => ({ ...e, slots: e.slots.map((slot) => ({ ...slot, flagged: flagged(e.title, slot.platform, slot.flagged) })) }));
  return { ...today, posts, events };
}
