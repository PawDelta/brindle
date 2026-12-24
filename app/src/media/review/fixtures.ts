import { BLEND_PICTURE, CAFE_PICTURE, CUPPING_PICTURE, DELIVERY_PICTURE, GIFT_PICTURE } from "../art";
import type { Attached } from "../composer/rules";
import type { Platform } from "../types";

/* Fixture data for the morning review: the posts drafted overnight, the replies drafted, and the held post.
   The ids of the stories match the posts on Today (media/fixtures.ts), which is how a post row opens its
   story in the demo and shot harness. */

export interface Tile {
  big: string;
  lines: string[];
  tag: string;
  /* A photograph shown in place of the drawn tile. */
  photo?: { url: string; alt: string };
}

export interface Version {
  platform: Platform;
  time: string;
  limit: number;
  text: string;
  media?: Attached[];
}

export interface SourceNote {
  kind: "file" | "tag" | "check";
  title: string;
  detail: string;
}

export interface Story {
  id: string;
  title: string;
  /* "Thread · 4 posts": the first post is what each version shows. */
  shape?: string;
  tile?: Tile;
  versions: Version[];
  sources: SourceNote[];
}

const picture = (url: string, alt: string): Attached[] => [{ kind: "image", url, width: 1200, height: 630, seconds: 0, alt }];
const BLEND = picture(BLEND_PICTURE, "Beans, ground coffee and a latte on a wooden board");
const CUPPING = picture(CUPPING_PICTURE, "Cups along the tasting bar");
const CAFE = picture(CAFE_PICTURE, "Inside Nightjar Café");
const DELIVERY = picture(DELIVERY_PICTURE, "Bags of beans packed beside the tasting cups");

const note = (title: string, detail: string): SourceNote[] => [{ kind: "file", title, detail }, { kind: "check", title: "Facts checked", detail: "Against the source" }];

/* Ask Media without an engine: a shorter version is the first sentence, anything else gets a closing line. */
export const demoAsk = async (text: string, request: string): Promise<string> =>
  request === "Make it shorter" ? (/^[\s\S]*?[.!?](?=\s)/.exec(text)?.[0] ?? text) : `${text}\n\nCome and see us this week.`;

export const STORIES: Story[] = [
  {
    id: "p1",
    title: "Winter Blend is back",
    sources: note("Your blog post", "fernhill.coffee · read 08:12"),
    versions: [
      {
        platform: "x", time: "10:30", limit: 280, media: BLEND,
        text: "Winter Blend is back on Thursday.\n\nDark chocolate, roasted hazelnut and a little orange peel, here until it's gone.\n\nfernhill.coffee/winter-blend",
      },
      {
        platform: "bluesky", time: "11:00", limit: 300, media: BLEND,
        text: "Winter Blend is back on Thursday. Dark chocolate, roasted hazelnut and a little orange peel. We roast it in small batches every Monday, so the bag you open was in our roaster that same week. Order by 18 December and it lands before the holidays. #WinterBlend",
      },
      {
        platform: "linkedin", time: "12:00", limit: 3000, media: BLEND,
        text: "Winter Blend is back on Thursday, and it's our favourite month for it.\n\nDark chocolate, roasted hazelnut and a little orange peel. We roast it in small batches every Monday, so the bag you open was in our roaster that same week.\n\nfernhill.coffee/winter-blend",
      },
    ],
  },
  {
    id: "p2",
    title: "Cupping night, Friday",
    shape: "Thread · 4 posts",
    sources: note("Your event page", "fernhill.coffee/events · read 08:12"),
    versions: [
      { platform: "x", time: "13:00", limit: 280, media: CUPPING, text: "Cupping night is this Friday at 6pm. Come and taste four coffees with our roasters, free of charge. What's on the table and how to join, below." },
      { platform: "bluesky", time: "13:00", limit: 300, media: CUPPING, text: "Cupping night is this Friday at 6pm. Come and taste four coffees with our roasters, free of charge. What's on the table and how to join, below." },
    ],
  },
  {
    id: "p3",
    title: "Meet the Nightjar Café",
    sources: note("Your customer story","fernhill.coffee/blog · read 08:12"),
    versions: [
      {
        platform: "linkedin", time: "15:30", limit: 3000, media: CAFE,
        text: "Mo Daley opened Nightjar Café with one grinder and our House Blend. Three years later the grinder has changed, the beans haven't.\n\nRead why Mo never switched, and pop in for a cup.",
      },
    ],
  },
  {
    id: "p4",
    title: "Holiday delivery dates",
    sources: note("Your product updates","fernhill.coffee/updates · read 08:12"),
    versions: [
      { platform: "x", time: "17:00", limit: 280, media: DELIVERY, text: "Order by 18 December and your coffee arrives before the holidays. After that, it ships from 2 January." },
    ],
  },
];

export interface ReviewReply {
  id: string;
  platform: Platform;
  name: string;
  handle: string;
  tone: number;
  kind: string;
  when: string;
  text: string;
  /* The drafted answer, and how it was checked. */
  draft?: string;
  check?: string;
  /* For a reply the person sends themselves: the conversation to open, and the words to paste there. */
  url?: string | null;
  copy?: string;
}

export const REPLIES: ReviewReply[] = [
  {
    id: "c1", platform: "x", name: "Ade Bankole", handle: "@adebankole", tone: 2, kind: "Mentioned you", when: "2h",
    text: "@fernhillcoffee can I get the Winter Blend as whole beans? I grind my own",
    draft: "@adebankole Yes, whole bean or ground. Just pick the one you like at checkout.",
    check: "Matches your product page",
  },
  {
    id: "c2", platform: "bluesky", name: "Lin Haugen", handle: "@lin.bsky.social", tone: 1, kind: "Reply", when: "1h",
    text: "is there a decaf winter blend this year?",
    draft: "@lin.bsky.social Not this year, sorry. Our decaf is lovely through the same brewer, if you'd like to try it.",
    check: "Matches your product page",
  },
  {
    id: "c3", platform: "bluesky", name: "Tomás Ruiz", handle: "@tomas.bsky.social", tone: 5, kind: "Message", when: "40m",
    text: "Hi! If I order today, will it arrive before Christmas?",
    draft: "Hi Tomás! Yes. Order by 18 December and it arrives before the holidays.",
    check: "Matches your delivery page",
  },
  {
    id: "c4", platform: "x", name: "Ruth Okafor", handle: "@ruthokafor", tone: 4, kind: "Message", when: "3h",
    text: "We need coffee for a 40-person office. Which bag should we start with?",
    url: "https://x.com/messages/4821-7733",
    copy: "Hi Ruth! Start with the House Blend: it suits filter and espresso. Happy to put a sample box together for you.",
  },
  {
    id: "c5", platform: "x", name: "Jonas Weber", handle: "@jonasweber", tone: 3, kind: "Shared your post", when: "5h",
    text: "the Winter Blend made our whole kitchen smell like Christmas",
    url: "https://x.com/jonasweber/status/1337000000000000042",
    copy: "That's the best review we've had all week. Enjoy every cup!",
  },
];

const HELD_BODY = "Gift boxes are in: three coffees, a mug and a card, wrapped and ready to send. Order by 18 December.";

export const HELD = {
  id: "p5",
  title: "Gift boxes are in",
  name: "Harbour Hotel",
  tile: { big: "Gift box", lines: ["Three coffees", "A mug and a card", "Wrapped for you"], tag: "New", photo: { url: GIFT_PICTURE, alt: "A gift wrapped in kraft paper with a sprig of pine" } } satisfies Tile,
  draft: `${HELD_BODY}\n\nThanks to the Harbour Hotel team for ordering the first fifty.`,
  time: "17:30",
  reason: { title: "It names a customer from a private email", detail: "A customer's name from a private message never goes out." },
  /* `post` is the words each way out would send, which the person can change before it goes. */
  options: [
    { id: "name", title: "Post it without the name", detail: "Thanks to everyone who ordered early.", suggested: true, post: `${HELD_BODY}\n\nThanks to everyone who ordered early.` },
    { id: "link", title: "Link their own public post", detail: "Only what Harbour Hotel said in public is used.", post: `${HELD_BODY}\n\nTheir post: ` },
    { id: "hold", title: "Keep holding", detail: "Asks again on Thursday.", post: "" },
  ],
  sources: [
    { private: true, title: "Harbour Hotel", detail: "Customer email", visibility: "Private" },
    { private: false, title: "The rest", detail: "Product updates page", visibility: "Public" },
  ],
  /* The address of the customer's own public post, once a source has one. "Link their own public post" is offered only
     with it, and sends only that address; no source holds one yet, so the option waits for it. */
  publicPost: undefined as string | undefined,
};
