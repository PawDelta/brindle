import type { MediaCustomerInsightsDTO, MediaFindingDTO, MediaInsightPostDTO, MediaNetworkInsightDTO } from "../../api/schema";

/* The Insights page's sentences: what the engine measured, in the person's words. */

export const USUAL_NOTE = "“Usual” means your typical post on that network over the last month, counted a day after it goes out.";

export const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const COUNTS = ["", "one", "two", "three", "four"];

export const times = (ratio: number) => `${ratio.toFixed(1)}×`;
export const posts = (n: number) => `${n} ${n === 1 ? "post" : "posts"}`;
export const sureLine = (finding: { sure: string; posts: number }) => `${finding.sure} · ${posts(finding.posts)}`;

/* "2026-11-16" as "16 Nov", read as a date on this machine rather than as midnight UTC. */
export function shortDate(iso: string): string {
  const [, month, day] = iso.slice(0, 10).split("-").map(Number);
  return `${day} ${MONTHS[month - 1]}`;
}

/* A stamp as "Tue 8 Dec". */
export function postDay(stamp: string): string {
  const at = new Date(stamp);
  return `${DAY_NAMES[(at.getDay() + 6) % 7].slice(0, 3)} ${at.getDate()} ${MONTHS[at.getMonth()]}`;
}

export function hourWords(hour: number): string {
  if (hour === 0) return "midnight";
  if (hour === 12) return "noon";
  if (hour < 12) return `${hour} in the morning`;
  if (hour < 18) return `${hour - 12} in the afternoon`;
  return `${hour - 12} ${hour < 22 ? "in the evening" : "at night"}`;
}

/* The page's one headline: the lead, what is marked in green, and what follows it. */
export function headline({ weeks, weeksAbove }: MediaCustomerInsightsDTO): [string, string, string] {
  if (weeksAbove >= 2) return ["Your posts have beaten your usual reach ", `${COUNTS[weeksAbove] ?? weeksAbove} weeks running`, "."];
  if (weeksAbove === 1) return ["Your posts beat your usual reach ", "last week", "."];
  const last = weeks[weeks.length - 1]?.ratio;
  if (last != null) return [last >= 0.9 ? "Last week your posts reached about your usual." : "Last week your posts were quieter than usual.", "", ""];
  return [weeks.some((w) => w.ratio != null) ? "Nothing to compare for last week yet." : "Not enough posts yet to compare with your usual reach.", "", ""];
}

const SUBJECTS: Record<string, Record<string, string>> = {
  format: { image: "Posts with a photo", video: "Videos", thread: "Threads", link: "Posts with a link", text: "Text-only posts" },
  topic_kind: { evergreen: "Posts about your own work", trending: "Posts on the news of the day" },
  length: {
    "under 100": "Short posts under 100 characters", "100–199": "Posts of 100 to 199 characters",
    "200–279": "Posts of 200 to 279 characters", "280+": "Posts over 280 characters",
  },
  hashtag_count: { "0": "Posts with no hashtag", "1": "Posts with one hashtag", "2": "Posts with two hashtags", "3+": "Posts with three or more hashtags" },
};
const COMPARED: Record<string, string> = { evergreen: "Your own work", trending: "News of the day" };
const TAGS: Record<string, string> = { "1": "One hashtag does", "2": "Two hashtags do", "3+": "Three or more hashtags do" };

const subject = (feature: string, bucket: string) => SUBJECTS[feature]?.[bucket] ?? "These posts";

export function findingSentence(finding: MediaFindingDTO): string {
  const { feature, bucket, ratio, otherBucket, otherRatio, sure } = finding;
  if (ratio == null || (sure === "too early to say" && finding.posts < 5)) return `${subject(feature, bucket)}. Post a few more and we will know.`;
  if (feature === "weekday") {
    const day = DAY_NAMES[["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(bucket)] ?? bucket;
    return `${day}s are ${ratio < 1 ? "quieter" : "busier"}, about ${times(ratio)} your usual reach.`;
  }
  if (feature === "hashtag_count" && otherBucket === "0" && otherRatio) {
    const lift = ratio / otherRatio;
    const how = lift > 1.15 ? "better than" : lift > 1.02 ? "a little better than" : lift >= 0.98 ? "about the same as" : "a little worse than";
    return `${TAGS[bucket] ?? "Hashtags do"} ${how} none.`;
  }
  const first = `${subject(feature, bucket)} get about ${times(ratio)} your usual reach.`;
  if (!otherBucket || otherRatio == null) return first;
  const other = otherRatio >= 0.9 && otherRatio < 1.1 ? "about usual" : `about ${times(otherRatio)}`;
  return `${first} ${COMPARED[otherBucket] ?? subject(feature, otherBucket)} does ${other}.`;
}

/* A network card's headline and the line under it. */
export function networkSays({ measure, finding, best, posts: count }: MediaNetworkInsightDTO): { say: string; sure: string } {
  const none = "Not enough posts yet to say what works here";
  if (measure === "likes") return { say: best ? `“${best.title}” got the most likes and replies` : none, sure: `out of ${posts(count)}` };
  if (finding?.ratio != null) return { say: `${subject(finding.feature, finding.bucket)} get about ${times(finding.ratio)} your usual reach`, sure: sureLine(finding) };
  return { say: best ? `“${best.title}” reached furthest` : none, sure: `too early to say · ${posts(count)}` };
}

export function bestHere(post: MediaInsightPostDTO, measure: "reach" | "likes"): string {
  if (measure === "likes") return `Best here: ${post.likes ?? 0} likes, ${post.replies ?? 0} replies`;
  return post.ratio == null ? "" : `Best here: about ${times(post.ratio)} usual`;
}

export function ideaResult(post: MediaInsightPostDTO, score: number | null): string {
  if (post.ratio == null && post.likes != null) {
    return post.usualLikes != null ? `${post.likes} likes, usually about ${Math.round(post.usualLikes)}` : `${post.likes} likes`;
  }
  if (score == null) return "Still being counted";
  if (score > 1.1) return `About ${times(score)} your usual reach`;
  return score < 0.9 ? "Quieter than usual" : "About your usual reach";
}

/* What "Post more like this" asks Media for: a new post on the best one's topic, in its shape. */
export function moreRequest(post: MediaInsightPostDTO): string {
  const shape: Record<string, string> = {
    text: "as a short text post", image: "to go with a photo", video: "to go with a video",
    link: "with a link to read more", thread: "as a short thread, with a blank line between its posts",
  };
  const news = post.topicKind === "trending" ? " about what is in the news on it now" : "";
  return `Write a new post on this topic${news}, ${shape[post.format]}`;
}
