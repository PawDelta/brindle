import type { Attached } from "../composer/rules";
import type { EmailDraft } from "../email/types";
import type { Platform } from "../types";
import type { HELD, ReviewReply, Story, Version } from "./fixtures";

/* What Change decided for a version and the engine kept: when it goes, whether it goes at all, the account it posts from. */
export interface ReviewPlan { at?: string; off?: boolean }

export type ReviewVersion = Version & {
  draftId?: string; revision?: number; handle?: string | null; media?: Attached[]; title?: string;
  accountId?: string; plan?: ReviewPlan;
  /* The person saved these words themselves. */
  own?: boolean;
};
/* `link` is the story's own page, which its title names. `group` is the story a card was split from. */
export type ReviewStory = Omit<Story, "versions"> & { versions: ReviewVersion[]; link?: string; group?: string; email?: EmailDraft };
interface ReviewOmission { id: string; storyId: string; title: string; reason: string; platform: Platform }
export type ReviewHeld = Omit<typeof HELD, "tile" | "name"> & {
  tile?: typeof HELD.tile;
  name?: string;
  platform?: Platform;
  limit?: number;
  handle?: string | null;
  own?: boolean;
};

export interface ReviewData {
  stories: ReviewStory[];
  replies: ReviewReply[];
  /* Emails waiting for the person, each its own step beside the stories. */
  emails?: EmailDraft[];
  held: ReviewHeld[];
  omissions?: ReviewOmission[];
  accounts?: { id: string; platform: Platform; handle: string; name?: string }[];
}

export interface MediaReviewData {
  stories: (Omit<ReviewStory, "versions"> & { versions: (ReviewVersion & { draftId: string; revision: number })[] })[];
  replies: (ReviewReply & { revision: number })[];
  emails?: EmailDraft[];
  held: { id: string; revision: number; text: string; reasons: string[]; title?: string; platform?: Platform; limit?: number; handle?: string | null; own?: boolean }[];
  omissions?: ReviewOmission[];
  /* The accounts a version can be moved to in Change. */
  accounts?: ReviewData["accounts"];
}

/* `at` is a time chosen for an approval, with its offset: the engine sends no earlier than it. */
export type ReviewDecision =
  | { action: "edit"; text: string }
  | { action: "approve"; at?: string }
  | { action: "plan"; at?: string; off?: boolean; accountId?: string; media?: Attached[]; title?: string }
  | { action: "skip" | "hold" };

export interface ReviewDecisionResult {
  draftId: string;
  revision: number;
  state: string;
  deliveryId: string | null;
}
