import { BLEND_PICTURE } from "../art";
import type { PauseInfo, SetupData, TeamData } from "./types";

/* Fixture data for Set up, Team and Pause: Fernhill Coffee, a made-up roaster. */

export const SETUP: SetupData = {
  accounts: [
    { id: "x", platform: "x", name: "Fernhill Coffee", handle: "@fernhillcoffee", group: "X" },
    { id: "bluesky", platform: "bluesky", name: "Fernhill Coffee", handle: "@fernhill.bsky.social", group: "Bluesky" },
    { id: "linkedin", platform: "linkedin", name: "Fernhill Coffee", handle: "LinkedIn page", group: "LinkedIn pages" },
  ],
  sources: [
    { id: "site", kind: "site", name: "fernhill.coffee", detail: "Blog and newsroom" },
    { id: "repo", kind: "github", name: "fernhill/website", detail: "Product updates, for teams that use GitHub" },
  ],
  samples: [
    { id: "v1", text: "Our roaster runs every Monday, so your beans are never more than a week old.", platform: "x", date: "9 Dec" },
    { id: "v2", text: "Cupping night is this Friday. Bring a friend and your best nose.", platform: "bluesky", date: "2 Dec" },
    { id: "v3", text: "Some of last week's parcels went out a day late. Sorry about that one.", platform: "x", date: "28 Nov" },
  ],
  neverSay: ["blazing fast", "game-changer", "seamless", "revolutionary"],
  preview: {
    brand: "Fernhill Coffee",
    handle: "@fernhillcoffee",
    when: "Monday 10:30",
    text: {
      Plain: "Winter Blend is back. Dark chocolate, roasted hazelnut and a little orange peel.\n\nfernhill.coffee/winter-blend",
      Warm: "It's Winter Blend time, and we couldn't be happier. Dark chocolate, roasted hazelnut and a little orange peel for the long evenings.\n\nfernhill.coffee/winter-blend",
      Technical: "Winter Blend: a medium-dark roast with dark chocolate, hazelnut and orange peel. Roasted to order every Monday.\n\nfernhill.coffee/winter-blend",
    },
    card: {
      kicker: "New", big: "Winter", lines: ["Dark chocolate", "Roasted hazelnut", "A little orange peel"],
      photo: { url: BLEND_PICTURE, alt: "Beans, ground coffee and a latte on a wooden board" },
    },
  },
};

export const TEAM: TeamData = {
  people: [
    { id: "p1", name: "Sam Ortiz", note: "Owner", role: "Owner", away: "Thu 17 – Fri 18", tone: 0 },
    { id: "p2", name: "Noor Haddad", note: "Backup approver for Sam", role: "Approver", tone: 1 },
    { id: "p3", name: "Kasia Wróbel", note: "Takes over conversations", role: "Outreach", tone: 2 },
    { id: "p4", name: "Café leads", note: "6 people", role: "Viewer", tone: 3, group: true },
  ],
  away: { personId: "p1", range: "Thursday 17 – Friday 18 December" },
  jobs: [
    { id: "j1", label: "Public posts and replies", needs: "posts" },
    { id: "j2", label: "Handoffs and conversations", needs: "handoffs" },
    { id: "j3", label: "Posts from private sources", needs: "private" },
  ],
  launch: { id: "l1", title: "Winter Blend launch", detail: "3 posts from your private launch plan", when: "Thu 09:00" },
  choices: [
    { id: "approver", personId: "p2", label: "Let Noor approve this launch", detail: "Noor sees the launch plan and nothing else private, until Friday night.", suggested: true },
    { id: "phone", personId: "p1", label: "Sam approves from the phone", detail: "One notification, when the launch is live." },
    { id: "hold", personId: null, label: "Hold it until Sam is back", detail: "The posts move to Monday 21 December." },
  ],
  coverage: null,
};

export const PAUSES: Record<string, PauseInfo> = {
  a6: {
    accountId: "a6",
    kind: "sign-in",
    date: "Wednesday 16 December",
    reason: "LinkedIn stopped accepting the sign-in",
    at: "11:08",
    canReconnect: "Sam Ortiz",
    maybeSent: { time: "11:07", title: "Meet the Nightjar Café", note: "Looked for on the page first, never posted twice" },
    held: [
      { id: "h1", when: "14:00", title: "Reply to Ade Bankole", note: "A comment on the Winter Blend post" },
      { id: "h2", when: "Thu 09:15", title: "A blend for long evenings", note: "Image post, also waiting for the launch" },
      { id: "h3", when: "Thu 16:00", title: "Brewing at home, step by step", note: "Page post with a document" },
    ],
    more: [
      { id: "h4", when: "Fri 09:30", title: "Holiday opening hours", note: "Text post" },
      { id: "h5", when: "Fri 11:00", title: "Reply to Mara Lindqvist", note: "A comment on the cupping night post" },
      { id: "h6", when: "Fri 15:00", title: "Gift boxes, last orders", note: "Page post with a link" },
    ],
    told: [
      { id: "t1", at: "11:08", name: "Sam Ortiz", note: "Desktop and phone", tone: 0 },
      { id: "t2", at: "11:38", name: "Noor Haddad", note: "Backup, 30 minutes later", tone: 1 },
      { id: "t3", at: "13:08", name: "Both again", note: "If it's still paused", both: true },
    ],
  },
};

/* What a pause the person starts themselves looks like: nothing held yet, nobody told. */
export function manualPause(accountId: string, who: string): PauseInfo {
  return {
    accountId, kind: "manual", date: "Today", reason: "You paused it", at: "now", canReconnect: who,
    held: [], more: [], told: [],
  };
}
