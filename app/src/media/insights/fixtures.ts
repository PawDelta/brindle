import type { MediaCustomerInsightsDTO, MediaInsightPostDTO } from "../../api/schema";
import { FARM, GIFTS, PRESS, ROAST } from "./pictures";

/* Fernhill Coffee's insights, a made-up roaster's: what the demo (no engine) and the renders show. */

const post = (id: string, platform: string, sentAt: string, title: string, picture: string, more: Partial<MediaInsightPostDTO>): MediaInsightPostDTO => ({
  id, platform, sentAt, title, picture, format: "image", topicKind: "evergreen",
  ratio: null, likes: null, replies: null, usualLikes: null, ...more,
});

const ROASTING = post("roast", "linkedin", "2026-12-08T09:00:00", "How we roast in small batches", ROAST, { ratio: 2.6, url: "https://www.linkedin.com/feed/update/urn:li:share:7271448190263787520" });
const FARMING = post("farm", "x", "2026-12-10T09:00:00", "Meet the farm behind our Colombia beans", FARM, { ratio: 1.9, format: "thread", url: "https://x.com/fernhillcoffee/status/1866392014427422720" });
const PRESSING = post("press", "bluesky", "2026-12-11T14:00:00", "A better French press at home", PRESS, { likes: 34, replies: 7, url: "https://bsky.app/profile/fernhill.bsky.social/post/3lcz7k2m9qs2r" });
const GIVING = post("gifts", "x", "2026-12-12T11:00:00", "Gift ideas for coffee lovers", GIFTS, { ratio: 0.7, url: "https://x.com/fernhillcoffee/status/1867147004211130368" });

export const INSIGHTS: MediaCustomerInsightsDTO = {
  through: "2026-12-15",
  weeks: [["2026-11-16", 1.0], ["2026-11-23", 1.2], ["2026-11-30", 1.4], ["2026-12-07", 1.6]]
    .map(([start, ratio]) => ({ start: start as string, ratio: ratio as number, posts: 7 })),
  weeksAbove: 3,
  bestTime: { weekday: 1, hour: 9, ratio: 1.7, days: [1.0, 1.7, 1.1, 1.4, 1.0, 0.7, null], nextWeekday: 3, sure: "fairly sure", posts: 11 },
  networks: [
    { platform: "linkedin", measure: "reach", posts: 14, line: [1.1, 1.3, 1.6, 1.9], best: ROASTING,
      finding: { feature: "format", bucket: "image", ratio: 2.1, otherBucket: null, otherRatio: null, sure: "very sure", posts: 11 } },
    { platform: "x", measure: "reach", posts: 19, line: [0.9, 1.1, 1.2, 1.5], best: FARMING,
      finding: { feature: "format", bucket: "thread", ratio: 1.9, otherBucket: null, otherRatio: null, sure: "fairly sure", posts: 14 } },
    { platform: "bluesky", measure: "likes", posts: 8, line: [9, 11, 12, 16], best: PRESSING, finding: null },
  ],
  ideas: [
    { post: ROASTING, score: 2.6 },
    { post: FARMING, score: 1.9 },
    { post: { ...PRESSING, usualLikes: 12 }, score: 34 / 12 },
    { post: GIVING, score: 0.7 },
  ],
  ideasDidWell: 6,
  ideasJudged: 9,
  notes: [
    { feature: "topic_kind", bucket: "evergreen", ratio: 1.5, otherBucket: "trending", otherRatio: 1.0, sure: "fairly sure", posts: 21 },
    { feature: "weekday", bucket: "Sat", ratio: 0.7, otherBucket: null, otherRatio: null, sure: "early sign", posts: 6 },
    { feature: "hashtag_count", bucket: "1", ratio: 1.1, otherBucket: "0", otherRatio: 1.0, sure: "early sign", posts: 12 },
    { feature: "length", bucket: "under 100", ratio: 1.2, otherBucket: null, otherRatio: null, sure: "too early to say", posts: 3 },
  ],
};
