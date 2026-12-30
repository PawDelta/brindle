import type { MediaAnalyticsPostDTO as Post } from "../../api/schema";
import { PLATFORM_NAMES, type Platform } from "../types";

export const DAY = 86_400_000;
/* Whether the engine will take these days: years it can work out, in order, and no more than a year of them. */
export const usableRange = (from: string, to: string) =>
  Boolean(from && to && from >= "1971" && to < "9999" && from <= to && Date.parse(to) - Date.parse(from) < 366 * DAY);
export const networkName = (id: string) => PLATFORM_NAMES[id as Platform] ?? id;
export const formatName = (id: string) => ({ image: "Photo", text: "Text", thread: "Thread", link: "Link", video: "Video" })[id] ?? id;
export const METRICS = [
  ["posts", "Posts"], ["impressions", "Impressions"], ["likes", "Likes"],
  ["reposts", "Reposts"], ["replies", "Replies"], ["clicks", "Clicks"], ["engagement", "Engagement"],
] as const;
export type Metric = (typeof METRICS)[number][0];
export const DIMENSIONS = [
  ["post", "Posts"], ["network", "Network"], ["format", "Format"],
  ["weekday", "Weekday"], ["time of day", "Time of day"],
] as const;
export type Dimension = (typeof DIMENSIONS)[number][0];

/* The clock time written in a timestamp, without converting it from the engine's zone to this machine's. */
const wall = (at: string) => new Date(`${at.slice(0, 19)}Z`);      // read with the UTC accessors only

export function groupKey(post: Post, dimension: string): string {
  const at = wall(post.sentAt);
  switch (dimension) {
    case "network": return post.platform;
    case "format": return post.format;
    case "weekday": return ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][at.getUTCDay()];
    case "time of day": {
      const hour = at.getUTCHours();
      if (hour < 5 || hour >= 21) return "Night";
      if (hour < 12) return "Morning";
      return hour < 17 ? "Afternoon" : "Evening";
    }
    default: return post.id;
  }
}

export function groupLabel(dimension: string, key: string): string {
  if (dimension === "network") return networkName(key);
  if (dimension === "format") return formatName(key);
  if (dimension === "weekday") {
    return ({ Mon: "Monday", Tue: "Tuesday", Wed: "Wednesday", Thu: "Thursday", Fri: "Friday", Sat: "Saturday", Sun: "Sunday" })[key] ?? key;
  }
  return key;
}

export function metricValue(posts: Post[], metric: Metric): number | null {
  if (metric === "posts") return posts.length;
  if (metric === "engagement") {
    let reach = 0;
    let interactions = 0;
    for (const post of posts) {
      if (post.impressions === null || [post.likes, post.reposts, post.replies].every((value) => value === null)) continue;
      reach += post.impressions;
      interactions += (post.likes ?? 0) + (post.reposts ?? 0) + (post.replies ?? 0);
    }
    return reach ? interactions / reach : null;
  }
  const measured = posts.flatMap((post) => post[metric] === null ? [] : [post[metric]]);
  return measured.length ? measured.reduce((sum, value) => sum + value, 0) : null;
}

export function measure(posts: Post[]) {
  return Object.fromEntries(METRICS.map(([metric]) => [metric, metricValue(posts, metric)])) as Record<Metric, number | null>;
}

export function calendarDay(at: string): number {
  const date = wall(at);
  return Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate());
}

export function periodChange(metric: Metric, now: number | null, before: number | null): number | null {
  if (now === null || before === null) return null;
  if (metric === "posts" || metric === "engagement") return now - before;
  return before ? (now - before) / before : null;
}
