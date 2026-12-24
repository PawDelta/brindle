import type { Wants } from "../calendar/types";
import type { Attached, NetworkRules } from "./rules";

/* The shapes a post can be previewed in on each network. Which ones a network has comes from the engine's rules
   (only what its adapter can post); this file names them and says, in plain words, what a shape still needs from the
   post and where the preview differs from what would go out. */

export type FormatId = "post" | "thread" | "linkcard" | "linkshare" | "feed" | "square" | "portrait" | "reel" | "story" | "video" | "short";

export interface Format {
  id: FormatId;
  label: string;
}

export interface PreviewPost {
  media: Attached[];
  link: string;
  thread: string[];
  wants?: Wants;
}

export interface Need {
  message: string;
  /* Whether adding a picture or video would fix it. */
  attach: boolean;
}

const LABELS: Record<FormatId, string> = {
  post: "Post", thread: "Thread", linkcard: "Link card", linkshare: "Link share", feed: "Feed",
  square: "Square", portrait: "Portrait 4:5", reel: "Reel", story: "Story", video: "Video", short: "Short",
};

/* The engine's list for the network, less anything there is no drawing for yet. */
export function formatsFor(platform: string, rules: NetworkRules): Format[] {
  return (rules.formats ?? [])
    .filter((id): id is FormatId => id in LABELS)
    .map((id) => ({ id, label: platform === "youtube" && id === "video" ? "Standard" : LABELS[id] }));
}

const upright = (m?: Attached) => !!m?.width && !!m.height && m.height > m.width;

/* The shape this post would take there, until the person picks another. */
export function defaultFormat(platform: string, formats: Format[], post: PreviewPost): FormatId {
  const has = (id: FormatId) => formats.some((f) => f.id === id);
  const first = post.media[0];
  // with nothing attached yet, a draft started for a video is already a Reel
  if (platform === "instagram" && (first ? first.kind === "video" : post.wants === "video") && has("reel")) return "reel";
  if (platform === "instagram" && upright(first) && has("portrait")) return "portrait";
  if (platform === "youtube" && upright(first) && has("short")) return "short";
  if (post.thread.length > 0 && has("thread")) return "thread";
  return formats[0]?.id ?? "post";
}

const WITH_VIDEO: Partial<Record<FormatId, string>> = { reel: "as a Reel", short: "as a Short", video: "this post" };
const WITH_PICTURE: Partial<Record<FormatId, string>> = { square: "as a square post", portrait: "as a 4:5 post" };

/* What this post lacks to be shown in a shape. */
export function needFor(format: FormatId, post: PreviewPost): Need | null {
  const video = post.media.some((m) => m.kind === "video");
  if (WITH_VIDEO[format] && !video) return { message: `Add a video to preview ${WITH_VIDEO[format]}.`, attach: true };
  if (WITH_PICTURE[format]) {
    // the engine posts any video on Instagram as a Reel
    if (video) return { message: "Instagram posts a video as a Reel.", attach: false };
    if (post.media.length === 0) return { message: `Add a picture to preview ${WITH_PICTURE[format]}.`, attach: true };
  }
  if (format === "story" && post.media.length === 0) return { message: "Add a picture or video to preview as a Story.", attach: true };
  if (format === "thread" && post.thread.length === 0) return { message: "Add to a thread from the three dots to preview one.", attach: false };
  if ((format === "linkcard" || format === "linkshare") && !post.link) return { message: `Add a link to preview as a link ${format === "linkcard" ? "card" : "share"}.`, attach: false };
  // a picture goes to a Page as a photo, so a link beside it gets no card
  if (format === "linkshare" && post.media.length > 0) return { message: "With a picture, Facebook posts a photo, so there is no link card.", attach: false };
  return null;
}

const FRAME: Partial<Record<FormatId, number>> = { square: 1, portrait: 0.8 };

/* Where the preview's frame is not what would go out. */
export function formatNote(format: FormatId, post: PreviewPost): string | undefined {
  const first = post.media[0];
  if (!first?.width || !first.height) return undefined;
  const frame = FRAME[format];
  if (frame && first.kind === "image" && Math.abs(first.width / first.height - frame) > 0.05) return "Cropped here to show the shape. The picture posts in its own.";
  if (format === "short" && first.kind === "video" && !upright(first)) return "This video is wide, so YouTube would post it as a standard video.";
  return undefined;
}

/* Networks that look different on a phone and on a desktop, for shapes that are not a phone's whole screen. */
export function widthMatters(platform: string, format: FormatId): boolean {
  return ["x", "bluesky", "linkedin", "facebook", "youtube"].includes(platform) && format !== "short";
}
