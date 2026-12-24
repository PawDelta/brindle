import { BLEND_PICTURE } from "../art";
import type { DigestData, LaunchData, ReceiptsData, ResultsData } from "./model";

/* Fixture data for the Launches and Results views: Fernhill Coffee, a made-up roaster. Until the views are wired
   to the engine this is all they show. */

/* The launch as it stands at `now`: the engine last looked a minute ago and looks again in nine. */
export const launchAt = (now: number): LaunchData => ({ ...LAUNCH, release: { ...LAUNCH.release, checkedAt: now - 60_000, nextCheckAt: now + 9 * 60_000 } });

const CARD = {
  name: "Fernhill Coffee", big: "Winter", lines: ["Dark chocolate", "Roasted hazelnut", "A little orange peel"],
  photo: { url: BLEND_PICTURE, alt: "Beans, ground coffee and a latte on a wooden board" },
};

export const LAUNCH: LaunchData = {
  title: "Winter Blend launch",
  dateLabel: "Thursday 17 December",
  pinnedBy: "Sam Ortiz",
  pinnedOn: "Fri 11 Dec",
  rule: "Nothing about the Winter Blend goes out until the shop page is live.",
  brand: "Fernhill Coffee",
  handles: { x: "@fernhillcoffee", bluesky: "@fernhill.bsky.social", linkedin: "Fernhill Coffee" },
  release: { repo: "Shop page", tag: "winter-blend", state: "waiting", checkedAt: 0, nextCheckAt: 0 },
  posts: [
    {
      id: "l1", time: "09:00", title: "Winter Blend is here", kind: "thread", parts: 2, status: "held", from: "From your launch plan",
      body: "Dark chocolate, roasted hazelnut and a little orange peel.",
      slots: [
        { platform: "x", summary: "Two posts, with a picture", length: 212, limit: 280 },
        { platform: "bluesky", summary: "Two posts, picture and description", length: 288, limit: 300 },
      ],
      previews: [
        {
          platform: "x",
          posts: [
            "Winter Blend is here.\n\nDark chocolate, roasted hazelnut and a little orange peel, roasted in small batches.",
            "Here until it's gone. Order by 18 December and it arrives before the holidays.",
          ],
          card: CARD,
          link: "fernhill.coffee/winter-blend",
        },
        {
          platform: "bluesky",
          posts: [
            "Winter Blend is here.\n\nDark chocolate, roasted hazelnut and a little orange peel, roasted in small batches every Monday.",
            "Here until it's gone. Order by 18 December and it arrives before the holidays.",
          ],
          card: CARD,
          link: "fernhill.coffee/winter-blend",
        },
      ],
    },
    {
      id: "l2", time: "09:15", title: "A blend for long evenings", kind: "image", status: "draft", from: "From your blog post",
      body: "Our head roaster on what makes the Winter Blend taste of December.",
      slots: [{ platform: "linkedin", summary: "Page post with a picture", length: 412, limit: 3000 }],
      previews: [
        {
          platform: "linkedin",
          posts: ["A blend for long evenings.\n\nOur head roaster Ivo on what makes the Winter Blend taste of December."],
          card: CARD,
        },
      ],
    },
    {
      id: "l3", time: "10:00", title: "Gift boxes, ready to send", kind: "text", status: "held", from: "From your product updates",
      body: "Three coffees, a mug and a card, wrapped for you.",
      slots: [
        { platform: "x", summary: "One post", length: 143, limit: 280 },
        { platform: "bluesky", summary: "One post", length: 143, limit: 300 },
      ],
      previews: [
        { platform: "x", posts: ["Gift boxes are ready: three coffees, a mug and a card, wrapped for you. Order by 18 December."] },
        { platform: "bluesky", posts: ["Gift boxes are ready: three coffees, a mug and a card, wrapped for you. Order by 18 December."] },
      ],
    },
  ],
};

const RECEIPTS: ReceiptsData = {
  dateLabel: "Monday 14 December",
  today: "Mon",
  resetAt: "00:00",
  sends: [
    { id: "s1", day: "Mon", time: "09:00", platform: "x", account: "@fernhillcoffee", title: "Winter Blend arrives today", detail: "Confirmed by X at 09:00:01", state: "sent", url: "x.com/fernhillcoffee/status/1865", stats: { views: 1400, likes: 38, reposts: 9, replies: 4, clicks: 12 } },
    { id: "s2", day: "Mon", time: "10:30", platform: "x", account: "@fernhillcoffee", title: "Winter Blend is back", detail: "Confirmed by X at 10:30:02", state: "sent", url: "x.com/fernhillcoffee/status/1866", stats: { views: 612, likes: 21, reposts: 6, replies: 2, clicks: 7 } },
    { id: "s3", day: "Mon", time: "11:00", platform: "bluesky", account: "@fernhill.bsky.social", title: "Winter Blend is back", detail: "Bluesky said no: the picture is over its size limit", state: "failed", headline: "Bluesky said the picture was too big." },
    {
      id: "s4", day: "Mon", time: "12:00", platform: "linkedin", account: "Fernhill Coffee page", title: "Winter Blend is back", detail: "LinkedIn took the picture, then never answered", state: "unclear",
      headline: "It may be live. It wasn't sent again.",
      steps: [
        { time: "12:00:03", text: "LinkedIn took the picture" },
        { time: "12:00:33", text: "No answer about the post itself" },
        { time: "12:02", text: "Looked on the page, not there" },
        { time: "12:12", text: "Looked again, not there" },
      ],
    },
    { id: "s5", day: "Mon", time: "15:30", platform: "linkedin", account: "Fernhill Coffee page", title: "Meet the Nightjar Café", detail: "Waits until the 12:00 post is sorted out", state: "held", headline: "Waiting on the 12:00 post." },
    // earlier in the week
    { id: "s6", day: "Fri", time: "16:00", platform: "bluesky", account: "@fernhill.bsky.social", title: "Winter Blend lands Monday", detail: "Confirmed by Bluesky at 16:00:01", state: "sent", url: "bsky.app/profile/fernhill.bsky.social/post/3m8x", stats: { views: null, likes: 96, reposts: 18, replies: 7, clicks: null } },
    { id: "s7", day: "Thu", time: "10:00", platform: "x", account: "@fernhillcoffee", title: "Brewing at home, step by step", detail: "Thread of 4, confirmed by X at 10:00:02", state: "sent", url: "x.com/fernhillcoffee/status/1851", stats: { views: 1620, likes: 54, reposts: 15, replies: 6, clicks: 13 } },
    { id: "s8", day: "Tue", time: "12:00", platform: "linkedin", account: "Fernhill Coffee page", title: "Behind the roast with Ivo", detail: "Page post with pictures", state: "sent", url: "linkedin.com/feed/update/urn:li:share:7141", stats: { views: 1140, likes: 41, reposts: 3, replies: 5, clicks: 18 } },
  ],
  caps: [
    { platform: "x", what: "Posts", limit: "4 a day", left: "2 left" },
    { platform: "x", what: "Replies", limit: "20 a day", note: "4 drafts wait for 08:00", left: "Full since 11:52" },
    { platform: "bluesky", what: "Posts", limit: "3 a day", left: "2 left" },
    { platform: "linkedin", what: "Page posts", limit: "2 a day", left: "1 left" },
  ],
};

const DIGEST: DigestData = {
  range: "7–13 December",
  asOf: "Sunday 23:59",
  figures: [
    { label: "Posts", value: "12", note: "11 on time, 1 held" },
    { label: "Views on X and LinkedIn", value: "6,640", note: "18% more than last week", up: true },
    { label: "Link clicks", value: "60", note: "9 more than last week", up: true },
    { label: "Conversations", value: "17", note: "12 sent for you" },
  ],
  platforms: [
    { platform: "x", account: "@fernhillcoffee", posts: 5, views: 4380, likes: 96, reposts: 22, replies: 14, clicks: 37 },
    { platform: "bluesky", account: "@fernhill.bsky.social", posts: 4, views: null, likes: 212, reposts: 41, replies: 18, clicks: null },
    { platform: "linkedin", account: "Fernhill Coffee page", posts: 3, views: 2260, likes: 74, reposts: 6, replies: 11, clicks: 23 },
  ],
  worked: [
    { day: "Tue", platform: "linkedin", title: "Behind the roast with Ivo", detail: "Page post with pictures · 1,140 views", figure: 18, unit: "link clicks" },
    { day: "Thu", platform: "x", title: "Brewing at home, step by step", detail: "Thread of 4 · 1,620 views", figure: 13, unit: "link clicks" },
    { day: "Fri", platform: "bluesky", title: "Winter Blend lands Monday", detail: "Most liked on Bluesky", figure: 96, unit: "likes" },
  ],
  change: {
    title: "Make Thursday a how-to day",
    why: "Your two how-to posts brought half of the week's link clicks.",
    shares: [{ label: "Posts", percent: 17 }, { label: "Link clicks", percent: 52 }],
    week: [
      { day: "Mon", slots: 3 }, { day: "Tue", slots: 2 }, { day: "Wed", slots: 3 }, { day: "Thu", slots: 2, focus: true }, { day: "Fri", slots: 2 },
    ],
    proposed: { time: "10:00", platforms: ["x", "linkedin"] },
    note: "Written from your brewing guide, and checked by you like any post.",
  },
};

export const RESULTS: ResultsData = { receipts: RECEIPTS, digest: DIGEST };
