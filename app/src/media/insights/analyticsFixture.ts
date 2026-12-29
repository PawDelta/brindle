import type { MediaAnalyticsDTO, MediaAnalyticsPostDTO as Post } from "../../api/schema";
import { calendarDay, DAY, groupKey } from "./analyticsData";

const stories = [
  "Last roast before the holidays", "Winter Blend is back", "Meet the Nightjar Café",
  "Cupping night, Friday", "Gift ideas for coffee lovers", "A better French press at home",
  "Meet the farm behind our Colombia beans", "How we roast in small batches",
  "Winter Blend tasting notes", "Saturday cupping, in photos", "Hiring a weekend barista",
  "Grind size, explained", "Our farm visits, in pictures", "Decaf that tastes like coffee",
  "Subscription boxes ship Friday", "What washed means on a coffee bag",
  "Meet Ana, our head roaster", "Weekend opening hours", "Brew guide for the pour-over",
  "Ethiopia Guji is back in stock", "Why we rest beans for five days", "Our November roast schedule",
];

function sample(index: number, previous: boolean): Post {
  const platform = (["linkedin", "x", "linkedin", "bluesky", "x"] as const)[index % 5];
  const format = (["image", "image", "text", "text", "thread", "image"] as const)[index % 6];
  const sent = new Date();
  sent.setDate(sent.getDate() - (previous ? 30 + index : Math.floor(index * .83)));
  sent.setHours(index % 4 === 0 ? 14 : 9 + index % 3, 0, 0, 0);
  const reach = Math.round(
    (platform === "linkedin" ? 2200 : 820) * (format === "image" ? 1.65 : 1)
    * (0.75 + (index * 7 % 13) / 20) * (previous ? .84 : 1),
  );
  return {
    id: `${previous ? "prior" : "current"}-${index}`, platform, format,
    title: stories[(index + (previous ? 12 : 0)) % stories.length], sentAt: sent.toISOString(),
    impressions: platform === "bluesky" ? null : reach,
    likes: platform === "bluesky" ? 8 + index % 16 : Math.round(reach * .031),
    reposts: platform === "bluesky" ? 2 + index % 5 : Math.round(reach * .006),
    replies: platform === "bluesky" ? 1 + index % 5 : Math.round(reach * .004),
    clicks: platform === "linkedin" ? Math.round(reach * .024) : null,
    period: previous ? "before" : "this",
    url: null,
  };
}

const samples = [
  ...Array.from({ length: 32 }, (_, index) => sample(index, false)),
  ...Array.from({ length: 24 }, (_, index) => sample(index, true)),
];
const iso = (day: number) => new Date(day).toISOString().slice(0, 10);
const today = calendarDay(new Date().toISOString());

export function demoAnalytics(from = iso(today - 29 * DAY), to = iso(today), platform = "all"): MediaAnalyticsDTO {
  const start = Date.parse(from);
  const end = Date.parse(to);
  const prior = start - (end - start + DAY);
  const posts = samples.flatMap((post) => {
    const day = calendarDay(post.sentAt);
    if (day < prior || day > end || (platform !== "all" && post.platform !== platform)) return [];
    return [{ ...post, period: day < start ? "before" as const : "this" as const }];
  });
  const takeaways = ["network", "format", "weekday", "time of day"].flatMap((dimension) => {
    const groups = new Map<string, number[]>();
    for (const post of posts) {
      if (post.period !== "this" || post.impressions === null) continue;
      const key = groupKey(post, dimension);
      const group = groups.get(key);
      if (group) group.push(post.impressions);
      else groups.set(key, [post.impressions]);
    }
    const ranked = [...groups].filter(([, values]) => values.length >= 3)
      .map(([key, values]) => ({ key, count: values.length, mean: values.reduce((sum, value) => sum + value, 0) / values.length }))
      .sort((a, b) => b.mean - a.mean);
    if (ranked.length < 2) return [];
    const best = ranked[0];
    const worst = ranked[ranked.length - 1];
    const gap = (best.mean - worst.mean) / best.mean;
    const smallerSide = Math.min(best.count, worst.count);
    return [{
      dimension, best: best.key, worst: worst.key, gap, clear: gap >= .2, bestValue: best.mean, worstValue: worst.mean,
      smallerSide, sure: smallerSide >= 10 ? "very sure" : smallerSide >= 6 ? "fairly sure" : "early sign",
    }];
  });
  return { start: from, end: to, priorStart: iso(prior), priorEnd: iso(start - DAY), posts, takeaways };
}

export const ANALYTICS = demoAnalytics();
