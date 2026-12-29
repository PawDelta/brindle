import { BLEND_PICTURE, CAFE_PICTURE, CUPPING_PICTURE, DELIVERY_PICTURE, GIFT_PICTURE } from "./art";
import type { MediaAccount, SourcesData, TodayData } from "./types";

/* Fixture data for the three Media views: Fernhill Coffee, a made-up roaster. Until the views are wired to
   the daemon this is all they show. */

export const TODAY: TodayData = {
  dateLabel: "Monday 14 December",
  now: "10:05",
  sentToday: 1,
  quietUntil: "08:00",
  posts: [
    {
      id: "p0", title: "Winter Blend arrives today", kind: "text", sent: true,
      body: "Fresh from the roaster this morning.",
      url: "https://x.com/fernhillcoffee/status/1867866400113000448",
      slots: [{ platform: "x", time: "09:00" }],
    },
    {
      id: "p1", title: "Winter Blend is back", kind: "image", image: BLEND_PICTURE,
      body: "Dark chocolate, roasted hazelnut and a little orange peel. Here from Thursday, until it's gone.",
      slots: [{ platform: "x", time: "10:30" }, { platform: "bluesky", time: "11:00" }, { platform: "linkedin", time: "12:00" }],
    },
    {
      id: "p2", title: "Cupping night, Friday", kind: "thread", parts: 4, image: CUPPING_PICTURE,
      body: "Come and taste four coffees with our roasters. Free, 6pm at the roastery.",
      slots: [{ platform: "x", time: "13:00" }, { platform: "bluesky", time: "13:00" }],
    },
    {
      id: "p3", title: "Meet the Nightjar Café", kind: "image", image: CAFE_PICTURE,
      body: "Three years of mornings on our beans. Owner Mo Daley on why they never switched.",
      slots: [{ platform: "linkedin", time: "15:30" }],
    },
    {
      id: "p4", title: "Holiday delivery dates", kind: "text", image: DELIVERY_PICTURE,
      body: "Order by 18 December and your coffee arrives before the holidays.",
      slots: [{ platform: "x", time: "17:00" }],
    },
    {
      id: "p5", title: "Gift boxes are in", kind: "link", held: true, image: GIFT_PICTURE,
      body: "Three coffees, a mug and a card, wrapped and ready to send.",
      slots: [{ platform: "x", time: "" }],
    },
  ],
  replies: [
    { id: "r1", when: "by 12:00", title: "3 replies drafted", count: 3, body: "Questions about the Winter Blend and holiday delivery.", platforms: ["x", "bluesky"] },
    { id: "r2", when: "You send", title: "2 for you to send", count: 2, body: "A direct message and a shared post, from your account.", platforms: ["x"] },
  ],
  events: [
    { id: "e0", postId: "p0", time: "09:00", title: "Winter Blend arrives today", done: true, stat: "1.4k views", slots: [{ platform: "x", time: "" }], url: "https://x.com/fernhillcoffee/status/1867866400113000448" },
    { id: "e1", postId: "p1", time: "10:30", title: "Winter Blend is back", slots: [{ platform: "x", time: "10:30" }, { platform: "bluesky", time: "11:00" }, { platform: "linkedin", time: "12:00" }] },
    { id: "e2", postId: "p2", time: "13:00", title: "Cupping night, Friday", extra: "Thread", slots: [{ platform: "x", time: "13:00" }, { platform: "bluesky", time: "13:00" }] },
    { id: "e3", postId: "p3", time: "15:30", title: "Meet the Nightjar Café", slots: [{ platform: "linkedin", time: "" }] },
    { id: "e4", postId: "p4", time: "17:00", title: "Holiday delivery dates", slots: [{ platform: "x", time: "" }] },
  ],
};

/* What Media's sidebar counts: the day's posts and replies. (The drafts it counts are the calendar's own.) */
export const NAV_COUNTS = {
  today: TODAY.posts.length + TODAY.replies.reduce((n, r) => n + r.count, 0),
};

export const SOURCES: SourcesData = {
  suggestions: ["Quote freely", "Once it's announced…", "Background only", "Ask me each time"],
  neverUsed: ["Passwords", "Prices not yet announced", "Customer names", "Staff details", "Private links"],
  sources: [
    { id: "s1", name: "Blog", detail: "fernhill.coffee/blog", kind: "site", visibility: "public", rule: "Quote freely" },
    { id: "s2", name: "Product updates", detail: "New gift boxes, read 09:12", kind: "feed", visibility: "public", rule: "Quote freely" },
    { id: "s3", name: "Newsroom", detail: "fernhill.coffee/news", kind: "feed", visibility: "public", rule: "Quote freely" },
    {
      id: "s4", name: "Spring launch page", detail: "GitHub, 2 waiting for the launch", kind: "github", visibility: "private", rule: "Once it's announced",
      waiting: [
        { id: "w1", text: "A new decaf, roasted without chemicals.", ref: "Draft page" },
        { id: "w2", text: "Refill tins you can send back to us.", ref: "Draft page" },
      ],
    },
    { id: "s5", name: "Launch plan", detail: "Notion, updated yesterday", kind: "notion", visibility: "private", rule: "Background only" },
    { id: "s6", name: "Customer email", detail: "Forwarded mail, 23 this week", kind: "mail", visibility: "private", rule: "Numbers only, no names" },
    { id: "s7", name: "Uploads", detail: "Spring deck and 2 voice memos", kind: "upload", visibility: "private", rule: "Quotes from the deck, not the memos" },
  ],
};

/* How brindle reads a rule back to the person. Only the rules the fixtures and chips use are known;
   anything else is read as "asks each time" until the daemon does the reading. */
const ASKS = "Asks you before any post uses it";
const READINGS = new Map<string, string>([
  ["Quote freely", "Quotes it in posts, with a link back"],
  ["Once it's announced…", "Waits until it has been announced"],
  ["Once it's announced", "Waits for the spring launch to be announced"],
  ["Background only", "Learns from it, never quotes it"],
  ["Ask me each time", ASKS],
  ["Numbers only, no names", "Uses counts, never names"],
  ["Quotes from the deck, not the memos", "Quotes the deck, learns from the memos"],
]);

/* A Map, so a rule typed as "constructor" or "__proto__" is just an unknown rule. */
export function readingOf(rule: string): string {
  return READINGS.get(rule.trim()) ?? ASKS;
}

export const settings = (posts: string, postsNote: string): MediaAccount["settings"] => [
  { label: "Posts", value: posts, note: postsNote },
  { label: "Replies", value: "You send", note: "Until X approves AI replies" },
  { label: "Messages", value: "After your OK", note: "Invited only. Cold: you send" },
  { label: "Listening", value: "On", note: "Last 7 days" },
  { label: "Stats", value: "On", note: "Views, likes, link clicks" },
  { label: "Each day", value: "1 post, 2 messages", note: "Rises after a clean week" },
  { label: "Voice", value: "Plain" },
];

const acct = (id: string, platform: MediaAccount["platform"], group: string, name: string, handle: string, followers: number | undefined, state: MediaAccount["state"] = "connected", tone?: number): MediaAccount =>
  ({ id, platform, group, name, handle, followers, state, person: group === "LinkedIn profiles", tone, settings: settings("After your OK", "Threads, images, video") });

export const ACCOUNTS: MediaAccount[] = [
  acct("a1", "x", "X", "Fernhill Coffee", "@fernhillcoffee", 9306),
  acct("a2", "x", "X", "Fernhill Wholesale", "@fernhillwholesale", 2140),
  acct("a3", "x", "X", "Fernhill Events", "@fernhillevents", 1877, "reconnect"),
  acct("a4", "bluesky", "Bluesky", "Fernhill Coffee", "@fernhill.bsky.social", 3215),
  acct("a5", "bluesky", "Bluesky", "Fernhill Events", "@fernhillevents.bsky.social", 611),
  acct("a6", "linkedin", "LinkedIn pages", "Fernhill Coffee", "Page", 4812),
  acct("a7", "linkedin", "LinkedIn pages", "Fernhill Roastery", "Showcase page", undefined, "not-connected"),
  acct("a8", "linkedin", "LinkedIn profiles", "Sam Ortiz", "Social media manager", 1930, "connected", 0),
  acct("a9", "linkedin", "LinkedIn profiles", "Noor Haddad", "Co-founder", 3402, "connected", 1),
  acct("a10", "linkedin", "LinkedIn profiles", "Kasia Wróbel", "Community", 860, "connected", 2),
  acct("a11", "linkedin", "LinkedIn profiles", "Ivo Petrov", "Head roaster", 1115, "connected", 3),
  acct("a12", "linkedin", "LinkedIn profiles", "Haruka Mori", "Café lead", undefined, "invited", 4),
  acct("a13", "instagram", "Instagram", "Fernhill Coffee", "@fernhill.coffee", 5120),
  acct("a14", "facebook", "Facebook pages", "Fernhill Coffee", "Page", 2390),
  acct("a15", "youtube", "YouTube", "Fernhill Coffee", "@fernhillcoffee", 1480),
  acct("a16", "tiktok", "TikTok", "Fernhill Coffee", "@fernhill.coffee", 760),
];
