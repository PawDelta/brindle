import type { CalendarData, CalPost, CalSlot } from "./types";
import { ACCOUNTS } from "../fixtures";

/* Fixture data for Calendar, Drafts and Write a post: Fernhill Coffee on Monday 14 December, 10:05,
   the week Winter Blend comes back. */

export function calendarFixture(): CalendarData {
  return {
    ...CALENDAR,
    posts: CALENDAR.posts.map((post) => ({
      ...post, revision: 1,
      accountSlots: post.slots.flatMap(({ platform, time }) => {
        const account = ACCOUNTS.find((a) => a.platform === platform);
        if (!account) return [];
        return [{ accountId: account.id, dueAt: time ? new Date(`${post.date}T${time}`).toISOString() : undefined }];
      }),
    })),
  };
}

const X = (time: string): CalSlot => ({ platform: "x", time });
const BS = (time: string): CalSlot => ({ platform: "bluesky", time });
const LI = (time: string): CalSlot => ({ platform: "linkedin", time });

/* A sent post's live address on each network, made up from the post's own id so each one is its own. */
const LIVE: Partial<Record<CalSlot["platform"], (n: string) => string>> = {
  x: (n) => `https://x.com/fernhillcoffee/status/18678664001130${n}`,
  bluesky: (n) => `https://bsky.app/profile/fernhill.bsky.social/post/3lcz7k2m9q${n}`,
  linkedin: (n) => `https://www.linkedin.com/feed/update/urn:li:share:72714481902637${n}`,
};

const post = (p: Omit<CalPost, "text"> & { text?: string }): CalPost => ({
  text: p.summary, ...p,
  slots: p.status === "sent" ? p.slots.map((s) => ({ ...s, state: "sent" as const, url:LIVE[s.platform]?.(p.id.slice(1).padStart(2, "0")) })) : p.slots,
});

export const CALENDAR: CalendarData = {
  today: "2026-12-14",
  now: "10:05",
  quiet: { from: "2026-12-24", to: "2027-01-01", until: "2 January" },
  posts: [
    post({ id: "c1", date: "2026-11-30", title: "Autumn blend, last week", kind: "text", status: "sent", slots: [X("10:00")], stat: "980 views", summary: "Last chance for the autumn blend before it goes until next year." }),
    post({ id: "c2", date: "2026-12-01", title: "Cupping night", kind: "text", status: "sent", slots: [X("11:00"), BS("11:00")], stat: "1.1k views", summary: "Cupping nights are back every other Friday." }),
    post({ id: "c3", date: "2026-12-03", title: "Open day at the roastery", kind: "link", status: "sent", slots: [LI("16:00")], stat: "23 reactions", summary: "Come and see the roaster at work, and ask us anything." }),
    post({ id: "c4", date: "2026-12-04", title: "Brew tip: bloom first", kind: "text", status: "sent", slots: [X("10:00")], stat: "1.6k views", summary: "Pour a little water, wait half a minute, then carry on." }),
    post({ id: "c5", date: "2026-12-07", title: "Winter Blend teaser", kind: "text", status: "sent", slots: [X("10:00"), BS("10:00")], stat: "3.2k views", summary: "Something dark and nutty is on its way." }),
    post({ id: "c6", date: "2026-12-07", title: "Your favourite mornings", kind: "text", status: "sent", slots: [X("15:00")], stat: "740 views", summary: "You told us how you drink it. Here are our favourites." }),
    post({ id: "c7", date: "2026-12-08", title: "Behind the roast", short: "Behind the roast", kind: "image", status: "sent", slots: [LI("12:00")], stat: "58 reactions", summary: "A morning with Ivo, our head roaster." }),
    post({ id: "c8", date: "2026-12-10", title: "Winter Blend tasting", kind: "text", status: "sent", slots: [X("11:00"), BS("11:00")], stat: "2.0k views", summary: "The first cups are poured. Come and try it before anyone else." }),
    post({
      id: "c9", date: "2026-12-11", title: "How to keep your beans fresh", short: "Storing beans", kind: "text", status: "sent",
      slots: [X("10:00"), BS("10:00")], stat: "2.3k views", summary: "Cool, dark and sealed. And never in the fridge.",
    }),
    post({
      id: "c10", date: "2026-12-11", title: "Holiday opening hours", short: "Opening hours", kind: "link", status: "sent",
      slots: [LI("16:00")], stat: "41 reactions", summary: "When the café is open over the holidays.",
    }),
    post({ id: "c11", date: "2026-12-14", title: "Winter Blend arrives today", kind: "text", status: "sent", slots: [X("09:00")], stat: "1.4k views", summary: "Fresh from the roaster this morning." }),
    post({
      id: "c12", date: "2026-12-14", title: "Winter Blend is back", kind: "image", status: "scheduled", slots: [X("10:30"), BS("11:00"), LI("12:00")],
      summary: "Dark chocolate, roasted hazelnut and a little orange peel.",
      text: "Winter Blend is back. Dark chocolate, roasted hazelnut and a little orange peel, here until it's gone.",
    }),
    post({ id: "c13", date: "2026-12-14", title: "Cupping night, Friday", short: "Cupping night", kind: "thread", parts: 4, status: "scheduled", slots: [X("13:00"), BS("13:00")], summary: "Taste four coffees with our roasters, free of charge." }),
    post({ id: "c14", date: "2026-12-14", title: "Meet the Nightjar Café", kind: "image", status: "scheduled", slots: [LI("15:30")], summary: "Mo Daley on three years of pouring our coffee." }),
    post({ id: "c15", date: "2026-12-14", title: "Holiday delivery dates", kind: "text", status: "scheduled", slots: [X("17:00")], summary: "Order by 18 December to have it before the holidays." }),
    post({
      id: "c16", date: "2026-12-15", title: "Gift boxes are in", kind: "link", status: "held", slots: [X("10:30"), BS("11:00"), LI("12:00")],
      summary: "Three coffees, a mug and a card, wrapped and ready to send.",
      text: "Gift boxes are in: three coffees, a mug and a card, wrapped and ready to send. Order by 18 December and it arrives before the holidays.",
      link: "fernhill.coffee/gift-boxes",
      openings: ["Gift boxes are in.", "The present is sorted.", "For the coffee lover in your life."],
      opening: 0,
      claims: [
        { text: "Three coffees, a mug and a card", source: "Product updates page" },
        { text: "Wrapped and ready to send", source: "Product updates page" },
        { text: "Order by 18 December", source: "Delivery page" },
        { text: "Our best-selling gift", source: "Left out", left: true },
      ],
    }),
    post({ id: "c17", date: "2026-12-15", title: "Refill tins, a first look", short: "Refill tins", kind: "image", status: "draft", slots: [X("11:00"), BS("11:00")], summary: "Bring your tin back and we'll fill it for less." }),
    post({ id: "c18", date: "2026-12-17", title: "Open day: save the date", short: "Open day", kind: "link", status: "draft", slots: [X("16:00"), LI("16:00")], summary: "The roastery opens its doors in January, with tastings all afternoon.", link: "fernhill.coffee/open-day" }),
    post({ id: "c19", date: "2026-12-21", title: "A week of Winter Blend", kind: "text", status: "draft", slots: [X("10:00"), BS("10:00")], summary: "How people are brewing it, one week in.",
      // words the person wrote for Bluesky, too long for it: the one place the warning and Shorten still show
      edits: { bluesky: "One week of Winter Blend. You brewed it in pour-overs, presses, moka pots and one very patient cold brew. The hazelnut shows up most in a press, the orange peel in a pour-over, and the chocolate turns up everywhere. Tell us how you take yours and we'll try it at the roastery on Friday, then share what we find." } }),
    post({ id: "c20", date: "2026-12-23", title: "A year of Fernhill", kind: "text", status: "scheduled", slots: [LI("12:00")], summary: "Twelve months, forty coffees and a new café friend or two." }),
  ],
};
