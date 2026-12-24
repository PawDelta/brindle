import { useState } from "react";
import type { LaunchActions } from "./LaunchesPage";
import { fromInput, type LaunchFields, type LaunchOffer, type MadeLaunch, type MadePost, type MovePreview, type TellReply } from "./made";

/* Demo launches for the offline demo and the shot harness: Fernhill Coffee's winter, in the person's own time. */

const at = (day: number, hour: number, minute = 0, month = 12, year = 2026) =>
  fromInput(`${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}T${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`);

const post = (id: string, phase: MadePost["phase"], when: string, title: string, text: string, platforms: MadePost["platforms"],
  status: MadePost["status"], flags: string[] = []): MadePost =>
  ({ id, revision: 1, phase, at: when, title, text, platforms, status, locked: status === "sent", flags });

export const WINTER: MadeLaunch = {
  id: "winter-blend", revision: 3, name: "Winter Blend", launchAt: at(17, 9), dateLabel: "Thursday 17 December",
  about: "Our winter coffee is back: dark chocolate, hazelnut and orange peel. Order by 18 December to get it before the holidays.",
  pageUrl: "https://fernhill.coffee/winter-blend", hold: "page", holdUntil: null, pageLive: false,
  networks: ["x", "bluesky", "linkedin", "email"], state: "running", endedAt: null, origin: "made", holding: true, nextCheckAt: at(15, 9, 10),
  posts: [
    post("teaser", "before", at(14, 10), "Something dark and nutty is on its way", "Something dark and nutty is on its way. Thursday.", ["x", "bluesky"], "sent"),
    post("eve", "before", at(16, 12), "Tomorrow: the Winter Blend", "Tomorrow: the Winter Blend.\nDark chocolate, hazelnut, orange peel.", ["x", "bluesky", "linkedin"], "draft"),
    post("day", "day", at(17, 9), "Winter Blend is here", "Winter Blend is here. Order by 18 December to get it before the holidays.", ["x", "bluesky"], "waiting"),
    post("evening", "day", at(17, 9, 15), "A blend for long evenings", "A blend for long evenings.\nWhat we look for in a winter coffee, and why this one.", ["linkedin"], "draft"),
    post("week", "after", at(21, 10), "A week of Winter Blend", "A week of Winter Blend. Thank you for all the kind words.", ["x", "bluesky"], "waiting"),
  ],
  emails: [{ id: "winter-email", postId: "day", subject: "The Winter Blend is here", at: at(17, 9, 30), status: "scheduled" }],
};

export const OPEN_DAY: MadeLaunch = {
  ...WINTER, id: "open-day", revision: 1, name: "January open day", launchAt: at(16, 10, 0, 1, 2027), dateLabel: "Saturday 16 January",
  about: "Come and cup with us at the roastery.", pageUrl: null, hold: "time", holdUntil: at(16, 8, 0, 1, 2027), holding: false, nextCheckAt: null,
  networks: ["x", "bluesky", "linkedin"], origin: "sentence",
  posts: [
    post("od-1", "before", at(13, 10, 0, 1, 2027), "Open day on Saturday", "Our doors are open on Saturday. Come and cup with us.", ["x", "bluesky", "linkedin"], "draft"),
    post("od-2", "day", at(16, 10, 0, 1, 2027), "We're open", "We're open. The kettle is on.", ["x", "bluesky"], "draft"),
  ],
  emails: [],
};

export const GIFT: MadeLaunch = {
  ...WINTER, id: "gift-boxes", revision: 5, name: "Gift boxes", launchAt: at(4, 9), dateLabel: "Friday 4 December", hold: "none",
  about: "Three Fernhill coffees packed for gifting. We ended the launch once the boxes sold out.",
  pageUrl: null, holding: false, nextCheckAt: null, state: "ended", endedAt: at(9, 18), origin: "offer",
  networks: ["x", "bluesky"],
  posts: [
    post("g-1", "day", at(4, 9), "Gift boxes are here", "Gift boxes are here.", ["x", "bluesky"], "sent"),
    post("g-2", "after", at(8, 10), "Last week for gift boxes", "Last week for gift boxes.", ["x"], "sent"),
  ],
  emails: [],
};

export const MADE_LAUNCHES = [WINTER, OPEN_DAY, GIFT];

export const OFFER: LaunchOffer = {
  id: "story-cupping", name: "Holiday cupping night", launchAt: at(18, 18), dateLabel: "Friday 18 December",
  about: "A cupping night at the roastery, with three winter coffees.", pageUrl: "",
};

export const READ_BACK: TellReply = {
  kind: "new", sentence: "Winter Blend is out Thursday 9am. Don't say anything before the shop page is up.",
  launch: {
    name: "Winter Blend", launchAt: at(17, 9), dateLabel: "Thursday 17 December", about: "Our winter coffee is back.",
    pageUrl: "https://fernhill.coffee/winter-blend", hold: "page", holdUntil: null, networks: ["x", "bluesky", "linkedin", "email"],
  },
};

export const MOVE: MovePreview = {
  from: WINTER.launchAt, to: at(18, 9), dateLabel: "Friday 18 December", days: 1, posts: 4, emails: 1,
  flagged: [{ postId: "day", line: "Order by 18 December to get it before the holidays." }],
};

export const CHANGE: TellReply = {
  kind: "change", sentence: "The shop page slipped. We're launching Friday now.", launchId: WINTER.id, name: WINTER.name,
  changes: { launchAt: MOVE.to }, launch: { ...READ_BACK.launch, launchAt: MOVE.to, dateLabel: MOVE.dateLabel }, preview: MOVE,
};

const DAY = 86_400_000;

/* The engine's answers, drawn in the browser: enough to try every control offline. */
export function useFixtureMadeLaunches(initial: MadeLaunch[] = MADE_LAUNCHES) {
  const [launches, setLaunches] = useState(initial);
  const saved = (launch: MadeLaunch) => setLaunches((all) => all.some((l) => l.id === launch.id) ? all.map((l) => l.id === launch.id ? launch : l) : [...all, launch]);
  const bump = (launch: MadeLaunch, patch: Partial<MadeLaunch>): MadeLaunch => ({ ...launch, ...patch, revision: launch.revision + 1 });
  const held = (launch: MadeLaunch) => launch.state === "running" && (launch.hold === "page" ? !launch.pageLive : launch.hold === "time");
  const actions: LaunchActions = {
    create: async (fields: LaunchFields, origin) => ({
      ...WINTER, ...fields, id: `made-${Date.now()}`, revision: 1, pageUrl: fields.pageUrl || null, origin: origin ?? "made",
      dateLabel: new Date(fields.launchAt).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" }),
      pageLive: false, holding: false, emails: [],
      posts: [post("new-day", "day", fields.launchAt, `${fields.name} is here`, `${fields.name} is here.`, fields.networks.filter((n) => n !== "email"), "draft")],
    }),
    update: async (launch, fields) => {
      const shift = fields.launchAt ? new Date(fields.launchAt).getTime() - new Date(launch.launchAt).getTime() : 0;
      return bump(launch, { ...fields, pageUrl: fields.pageUrl ?? launch.pageUrl,
        posts: launch.posts.map((p) => p.locked ? p : { ...p, at: new Date(new Date(p.at).getTime() + shift).toISOString() }) });
    },
    preview: async (launch, launchAt) => ({ ...MOVE, from: launch.launchAt, to: launchAt, days: Math.round((new Date(launchAt).getTime() - new Date(launch.launchAt).getTime()) / DAY) }),
    end: async (launch) => bump(launch, { state: "ended", endedAt: new Date().toISOString(), posts: launch.posts.filter((p) => p.locked) }),
    live: async (launch) => bump(launch, { pageLive: true, holding: false, posts: launch.posts.map((p) => p.status === "waiting" ? { ...p, status: "scheduled" } : p) }),
    post: async (launch, target, action) => bump(launch, {
      posts: launch.posts.map((p) => p.id !== target.id ? p : action === "send-now"
        ? { ...p, status: "scheduled", at: new Date().toISOString() }
        : { ...p, status: p.phase !== "before" && held(launch) ? "waiting" : "scheduled", flags: [] }),
    }),
    move: async (launch, target, when) => bump(launch, { posts: launch.posts.map((p) => p.id === target.id ? { ...p, at: when } : p) }),
    tell: async (sentence) => ({ ...READ_BACK, sentence }),
  };
  return { launches, actions, saved };
}
