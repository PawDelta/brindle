import type { MediaAccount, SourcesData, TodayData } from "./types";

/* Fixture data for the three Media views, matching the approved mockups. Until the views are wired to
   the daemon this is all they show. */

export const TODAY: TodayData = {
  dateLabel: "Monday 14 December",
  now: "10:05",
  sentToday: 2,
  quietUntil: "08:00",
  posts: [
    {
      id: "p1", title: "Coldframe 2.14 is out", kind: "image", note: "18 over on Bluesky",
      body: "Metrics per host, wildcard certificates first, and a fallback for try_files when no file matches.",
      slots: [{ platform: "x", time: "10:30" }, { platform: "bluesky", time: "11:00", flagged: true }, { platform: "linkedin", time: "12:00" }],
    },
    {
      id: "p2", title: "Health checks, your way", kind: "thread", parts: 4,
      body: "Pick the method, the upstream and the request body that active health checks send.",
      slots: [{ platform: "x", time: "13:00" }, { platform: "bluesky", time: "13:00" }],
    },
    {
      id: "p3", title: "Metrics, per host", kind: "image",
      body: "Request metrics now split by host, with Go and process collectors alongside.",
      slots: [{ platform: "linkedin", time: "15:30" }],
    },
    {
      id: "p4", title: "rate_limit and burst are gone", kind: "text",
      body: "Both were deprecated and are now removed. Check your TLS config before you upgrade.",
      slots: [{ platform: "x", time: "17:00" }],
    },
    {
      id: "p5", title: "2.14.1: the fixes", kind: "link", held: true,
      body: "HTTP/3 is off on unix sockets, FastCGI requests are buffered, and a second TERM stops the server.",
      slots: [{ platform: "x", time: "" }],
    },
  ],
  replies: [
    { id: "r1", when: "by 12:00", title: "3 replies drafted", count: 3, body: "Questions on wildcard certificates and on the removed rate_limit option.", platforms: ["x", "bluesky"] },
    { id: "r2", when: "You send", title: "2 for you to send", count: 2, body: "A direct message and a quote post, from your account.", platforms: ["x"] },
  ],
  events: [
    { id: "e0", time: "09:00", title: "2.14 lands today", done: true, stat: "1.4k views", slots: [{ platform: "x", time: "" }] },
    { id: "e1", time: "10:30", title: "Coldframe 2.14 is out", slots: [{ platform: "x", time: "10:30" }, { platform: "bluesky", time: "11:00", flagged: true }, { platform: "linkedin", time: "12:00" }] },
    { id: "e2", time: "13:00", title: "Health checks, your way", extra: "Thread", slots: [{ platform: "x", time: "13:00" }, { platform: "bluesky", time: "13:00" }] },
    { id: "e3", time: "15:30", title: "Metrics, per host", slots: [{ platform: "linkedin", time: "" }] },
    { id: "e4", time: "17:00", title: "rate_limit and burst are gone", slots: [{ platform: "x", time: "" }] },
  ],
};

/* What Media's sidebar counts: the day's posts and replies, and the drafts waiting. */
export const NAV_COUNTS = {
  today: TODAY.posts.length + TODAY.replies.reduce((n, r) => n + r.count, 0),
  drafts: 3,
};

export const SOURCES: SourcesData = {
  suggestions: ["Quote freely", "Once a release ships…", "Background only", "Ask me each time"],
  neverUsed: ["Code", "Secrets", "File paths", "Customer names", "Internal links"],
  sources: [
    { id: "s1", name: "coldframe.dev", detail: "Docs and blog", kind: "site", visibility: "public", rule: "Quote freely" },
    { id: "s2", name: "Changelog", detail: "2.14.1 notes, read 09:12", kind: "feed", visibility: "public", rule: "Quote freely" },
    { id: "s3", name: "coldframe/coldframe", detail: "Releases and merged pull requests", kind: "github", visibility: "public", rule: "Quote freely" },
    {
      id: "s4", name: "coldframe/next", detail: "2 waiting for 2.15", kind: "github", visibility: "private", rule: "Once 2.15 ships",
      waiting: [
        { id: "w1", text: "Encrypted ClientHello, keys rotated for you.", ref: "#1184" },
        { id: "w2", text: "Post-quantum key exchange, on by default.", ref: "#1201" },
      ],
    },
    { id: "s5", name: "Launch plan", detail: "Notion, updated yesterday", kind: "notion", visibility: "private", rule: "Background only" },
    { id: "s6", name: "Support inbox", detail: "Forwarded mail, 23 this week", kind: "mail", visibility: "private", rule: "Numbers only, no names" },
    { id: "s7", name: "Uploads", detail: "2.15 deck and 2 voice memos", kind: "upload", visibility: "private", rule: "Quotes from the deck, not the memos" },
  ],
};

/* How brindle reads a rule back to the person. Only the rules the fixtures and chips use are known;
   anything else is read as "asks each time" until the daemon does the reading. */
const ASKS = "Asks you before any post uses it";
const READINGS = new Map<string, string>([
  ["Quote freely", "Quotes it in posts, with a link back"],
  ["Once a release ships…", "Waits for a release to publish"],
  ["Once 2.15 ships", "Waits for coldframe/coldframe to publish 2.15"],
  ["Background only", "Learns from it, never quotes it"],
  ["Ask me each time", ASKS],
  ["Numbers only, no names", "Uses counts, never names"],
  ["Quotes from the deck, not the memos", "Quotes the deck, learns from the memos"],
]);

/* A Map, so a rule typed as "constructor" or "__proto__" is just an unknown rule. */
export function readingOf(rule: string): string {
  return READINGS.get(rule.trim()) ?? ASKS;
}

const settings = (posts: string, postsNote: string): MediaAccount["settings"] => [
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
  acct("a1", "x", "X", "Coldframe", "@coldframehq", 9306),
  acct("a2", "x", "X", "Coldframe Status", "@coldframestatus", 2140),
  acct("a3", "x", "X", "Coldframe Dev", "@coldframedev", 1877, "reconnect"),
  acct("a4", "bluesky", "Bluesky", "Coldframe", "@coldframehq.bsky.social", 3215),
  acct("a5", "bluesky", "Bluesky", "Coldframe Status", "@coldframestatus.bsky.social", 611),
  acct("a6", "linkedin", "LinkedIn pages", "Coldframe", "Page", 4812),
  acct("a7", "linkedin", "LinkedIn pages", "Coldframe Engineering", "Showcase page", undefined, "not-connected"),
  acct("a8", "linkedin", "LinkedIn profiles", "Sam Ortiz", "Developer relations", 1930, "connected", 0),
  acct("a9", "linkedin", "LinkedIn profiles", "Noor Haddad", "Co-founder", 3402, "connected", 1),
  acct("a10", "linkedin", "LinkedIn profiles", "Kasia Wróbel", "Community", 860, "connected", 2),
  acct("a11", "linkedin", "LinkedIn profiles", "Ivo Petrov", "Staff engineer", 1115, "connected", 3),
  acct("a12", "linkedin", "LinkedIn profiles", "Haruka Mori", "Engineering lead", undefined, "invited", 4),
];
