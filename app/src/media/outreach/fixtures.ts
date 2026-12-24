import type { AutomationData, AutomationOffer, Draft, OutreachData, Who } from "./types";

/* Fixture data for the shot harness and demo: Fernhill Coffee, a made-up roaster. */

const mina: Who = { name: "Mina Ito", handle: "@minaito.bsky.social", platform: "bluesky", tone: 1 };
const tomas: Who = { name: "Tomás Ruiz", handle: "@truiz", platform: "x", tone: 2 };
const lena: Who = { name: "Lena Brooks", handle: "@lenabrooks", platform: "x", tone: 0 };
const ilse: Who = { name: "Ilse Varga", handle: "@ilse.bsky.social", platform: "bluesky", tone: 3 };
const jo: Who = { name: "Jo Park", handle: "@jopark", platform: "x", tone: 4 };
const ruth: Who = { name: "Ruth Okafor", handle: "@ruthokafor", platform: "x", tone: 4 };
const kwame: Who = { name: "Kwame Asante", handle: "@kwame.bsky.social", platform: "bluesky", tone: 0 };
const dara: Who = { name: "Dara Nolan", handle: "@daranolan", platform: "x", tone: 1 };
const ade: Who = { name: "Ade Bankole", handle: "@adebankole.bsky.social", platform: "bluesky", tone: 2 };
const lin: Who = { name: "Lin Haugen", handle: "@linhaugen.bsky.social", platform: "bluesky", tone: 3 };
const jonas: Who = { name: "Jonas Weber", handle: "@jweber", platform: "x", tone: 5 };
const noor: Who = { name: "Noor Haddad", handle: "Co-founder", platform: "linkedin", tone: 1 };
const sol: Who = { name: "Sol Mercer", handle: "@solmercer", platform: "x", tone: 2 };

/* The same post turns up in more than one tab (a mention is both a waiting reply and a find), so each is one target
   with one draft: dealing with it in one tab deals with it in every tab. */
const MINA_POST = "My Winter Blend order arrived, but it's ground, not whole bean. Can you swap it?";
const MINA_DRAFT: Draft = { channel: "reply", text: "Sorry about that! Send us your order number in a message and we'll post a whole bean bag today. Keep the ground one, on us." };
const TOMAS_POST = "do you ship the Winter Blend outside the UK?";
const TOMAS_DRAFT: Draft = { channel: "reply", text: "We do, to most of Europe. Order by 11 December to have it before the holidays." };
const ILSE_POST = "A decaf that actually tastes of something would make my evenings.";
const ILSE_DRAFT: Draft = { channel: "reply", text: "Ours is a Colombian decaf with notes of chocolate and plum. It might be just your evening cup." };
const LENA_POST = "anyone know a roaster that sends a gift box in time for the holidays?";
/* A cold reply on X: the person sends it, under her post. */
const LENA_DRAFT: Draft = {
  channel: "reply",
  text: "We do: three coffees, a mug and a card, wrapped. Order by 18 December and it arrives in time.",
  url: "https://x.com/lenabrooks/status/1859204417719328021",
};

export const OUTREACH: OutreachData = {
  setAside: [
    { id: "s1", who: tomas, line: "Is anyone else's post running late this week?", note: "Not about you", when: "Tue" },
    { id: "s2", who: dara, line: "Looking for a nice mug for my desk, any tips?", note: "Too general", when: "Tue" },
    { id: "s3", who: ade, line: "Filter or French press, what would you pick?", note: "Asks for an opinion", when: "Mon" },
    { id: "s4", who: lin, line: "Why do people drink instant at all?", note: "Not a question", when: "Mon" },
  ],
  closed: [
    { id: "c1", who: noor, line: "Replied under her post about office coffee", note: "Replied, no answer", when: "Wed" },
    { id: "c2", who: kwame, line: "Thanks for the brew guide, that fixed it.", note: "Helped", when: "Wed" },
    { id: "c3", who: ruth, line: "We're happy with our supplier this year.", note: "Not interested", when: "Tue" },
    { id: "c4", who: tomas, line: "Followed up once, no answer.", note: "Went quiet", when: "Mon" },
  ],
  replies: [
    { id: "w1", target: "order-post", who: mina, when: "12m", why: "Mentioned you", post: MINA_POST, counts: { replies: 2, reposts: 1, likes: 9 }, draft: MINA_DRAFT },
    { id: "w2", target: "shipping-post", who: tomas, when: "48m", why: "Mentioned you", post: TOMAS_POST, counts: { replies: 0, reposts: 0, likes: 3 }, draft: TOMAS_DRAFT },
    { id: "w3", target: "decaf-post", who: ilse, when: "3h", why: "Under your post", post: ILSE_POST, counts: { replies: 1, reposts: 0, likes: 12 }, draft: ILSE_DRAFT },
    {
      id: "w4", who: noor, when: "Mon", why: "Under your post",
      post: "Is the cupping night open to people who have never done one?",
      draft: { channel: "reply", text: "Very much so. Come as you are, and we'll walk you through every cup." },
    },
  ],
  searches: [
    { id: "q1", platforms: ["x"], text: "@fernhillcoffee" },
    { id: "q2", platforms: ["bluesky"], text: "@fernhill.bsky.social" },
    { id: "q3", platforms: ["x", "bluesky"], text: "“gift box coffee”" },
    { id: "q4", platforms: ["x"], text: "office coffee" },
    { id: "q5", platforms: ["bluesky"], text: "decaf" },
  ],
  leads: [
    {
      id: "l1", target: "order-post", who: mina, when: "12m", found: "Mentioned you", cold: false,
      post: MINA_POST, counts: { replies: 2, reposts: 1, likes: 9 },
      signals: [{ label: "Follows you" }, { label: "Answered in", detail: "Delivery page" }],
      draft: MINA_DRAFT,
    },
    {
      id: "l2", target: "shipping-post", who: tomas, when: "48m", found: "Mentioned you", cold: false,
      post: TOMAS_POST, counts: { replies: 0, reposts: 0, likes: 3 },
      signals: [{ label: "Follows you" }],
      draft: TOMAS_DRAFT,
    },
    {
      id: "l3", target: "lena-post", who: lena, when: "1h", found: "gift box coffee", cold: true,
      post: LENA_POST, counts: { replies: 4, reposts: 2, likes: 31 },
      signals: [{ label: "Answered in", detail: "Gift boxes page" }],
      draft: LENA_DRAFT,
    },
    {
      id: "l4", target: "decaf-post", who: ilse, when: "3h", found: "decaf", cold: true,
      post: ILSE_POST, counts: { replies: 1, reposts: 0, likes: 12 },
      signals: [{ label: "Answered in", detail: "Our decaf, on the blog" }],
      draft: ILSE_DRAFT,
    },
    {
      id: "l5", who: jo, when: "5h", found: "Press", cold: false,
      post: "@fernhillcoffee we're writing about independent roasters for Kitchen Weekly. Could we ask a few questions?",
      signals: [{ label: "Press", detail: "Kitchen Weekly" }],
      held: "Press questions are always yours to answer.",
    },
  ],
  prospects: [
    {
      id: "o1", target: "lena-post", who: lena, when: "09:10", state: "found", note: "Reply written to her post about gift boxes",
      post: LENA_POST, counts: { replies: 4, reposts: 2, likes: 31 },
      draft: LENA_DRAFT,
    },
    { id: "o2", who: ruth, when: "09:48", state: "talking", cold: false, note: "Asked for a call about office coffee" },
    /* A cold message on Bluesky: the person sends it, in their message box with him. */
    {
      id: "o3", who: kwame, when: "08:31", state: "invited", note: "Asked for the brew guide by message",
      draft: {
        channel: "dm",
        text: "Here's our filter guide: 16 grams of coffee to 250 ml of water, just off the boil. If it tastes sharp, grind a touch finer.",
        url: "https://bsky.app/messages/3lbqk2vnhyc2e",
      },
    },
    /* A cold message on X, likewise. */
    {
      id: "o8", who: sol, when: "08:05", state: "invited", note: "Runs a café, asked about wholesale",
      draft: {
        channel: "dm",
        text: "We'd love to help. Wholesale starts at five kilos a week, roasted to order. Shall we send you a sample box to try first?",
        url: "https://x.com/messages/compose?recipient_id=1459302771",
      },
    },
    { id: "o4", who: dara, when: "Fri", state: "followed", waiting: true, note: "The one follow-up he agreed to" },
    { id: "o5", who: ade, when: "Fri", state: "replied", waiting: true, note: "Answer about grind size" },
    { id: "o6", who: lin, when: "Thu", state: "messaged", waiting: true, note: "First message, after she asked" },
    { id: "o7", who: jonas, when: "Thu", state: "replied", waiting: true, note: "Reply you sent on X" },
  ],
  pacing: [
    { platform: "x", handle: "@fernhillcoffee", left: "2 replies, 1 message left", next: "14:10" },
    { platform: "bluesky", handle: "@fernhill.bsky.social", left: "6 replies, 2 messages left", next: "10:40" },
  ],
};

const rule = (id: string, account: string, group: string, name: string, applies: string, week: number | null, state: "on" | "asking" | "off" = "on") =>
  ({ id, account, group, name, applies, week, state });

export const AUTOMATION: AutomationData = {
  accounts: [
    { id: "a4", platform: "bluesky", name: "@fernhill.bsky.social" },
    { id: "a1", platform: "x", name: "@fernhillcoffee" },
    { id: "a6", platform: "linkedin", name: "Fernhill Coffee Page" },
  ],
  rules: [
    rule("u1", "a4", "Useful replies", "Answer delivery questions from your website", "Mentions · up to 10 a day", 24, "asking"),
    rule("u2", "a4", "Useful replies", "Answer brewing questions", "Mentions · up to 5 a day", 9),
    rule("u3", "a4", "Useful replies", "Point people to your blog", "Under your posts · up to 5 a day", 6),
    rule("u4", "a4", "Useful replies", "Answer opening hours questions", "Mentions · up to 5 a day", 4),
    rule("u5", "a4", "Useful replies", "Answer gift box questions", "Under your posts · up to 3 a day", 2),
    rule("u6", "a4", "Useful replies", "Answer decaf questions", "Mentions · up to 5 a day", null),
    rule("t1", "a4", "Thank-yous", "Thank people for praise", "Mentions · up to 10 a day", 12),
    rule("t2", "a4", "Thank-yous", "Thank people for a reshare", "Reshares · up to 5 a day", 3),
    rule("x1", "a1", "Useful replies", "Answer brewing questions", "Mentions · up to 5 a day", 7),
    rule("x2", "a1", "Useful replies", "Answer delivery questions from your website", "Mentions · up to 5 a day", 11, "asking"),
    rule("x3", "a1", "Thank-yous", "Thank people for praise", "Mentions · up to 5 a day", 5),
    rule("x4", "a1", "Posts", "Post the announcement on launch day", "On launch day · once", 1, "off"),
    rule("l1", "a6", "Posts", "Share new blog posts", "When a post is published · once", 1),
    rule("l2", "a6", "Useful replies", "Reply to comments under your posts", "Under your posts · up to 3 a day", 2, "off"),
  ],
};

export const OFFER: AutomationOffer = {
  id: "offer1",
  title: "Send Bluesky thank-yous without asking?",
  platform: "bluesky",
  handle: "@fernhill.bsky.social",
  when: "10:14",
  rule_group: "Thank-yous",
  rule_name: "Thank people who thank you",
  rule_applies: "Replies to thanks · up to 10 a day",
  more: 9,
  examples: [
    { handle: "@adebankole.bsky.social", text: "Thanks Ade, so glad the new grind setting did the trick.", when: "Fri", tone: 2 },
    { handle: "@ilse.bsky.social", text: "Thank you! That decaf is a favourite of ours too.", when: "Fri", tone: 3 },
    { handle: "@linhaugen.bsky.social", text: "Thanks Lin. See you at the next cupping night.", when: "Thu", tone: 3 },
  ],
  sends: ["Thanks for a thank-you or praise", "Up to 10 a day", "Once a week per person"],
  asks: ["Questions and complaints", "Press and pricing", "Anything you edit or skip"],
};
