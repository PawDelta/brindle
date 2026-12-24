import type { MediaOfferDTO } from "../../api/schema";
import type { Platform } from "../types";

/* The person on the other end. */
export interface Who {
  name: string;
  handle: string;
  platform: Platform;
  /* Which of the faces' colourings they wear (PersonFace). */
  tone?: number;
}

/* A reply goes under someone's post; a message goes to their inbox. LinkedIn has no messages in brindle. */
export type Channel = "reply" | "dm";

export interface Counts {
  replies: number;
  reposts: number;
  likes: number;
}

/* A reply or message brindle has written and is waiting on the person for. */
export interface Draft {
  text: string;
  channel: Channel;
  /* The engine's revision, when this draft comes from the daemon. */
  revision?: number;
  youSend?: boolean;
  accountHandle?: string;
  /* Where the person sends it from when it is theirs to send: the post to reply under, or the recipient's message
     box. Without it the hand-off falls back to the platform's own page. */
  url?: string;
}

/* One thing to do, as the tabs may each show it: the same post answered under Replies and found again by Listening is
   one `target`, and dealing with it in one tab deals with it in every tab. Without a target an item is its own. */
export interface Targeted {
  id: string;
  target?: string;
}

/* A row the person has finished with, kept in a tab's folded line. */
export interface Past {
  id: string;
  who: Who;
  /* What they wrote or what brindle sent. */
  line: string;
  /* Why it is here: "Not relevant", "Not interested". */
  note: string;
  when: string;
}

/* Someone wrote to the brand's account (a mention, a comment under a post): the Replies tab. */
export interface WaitingReply extends Targeted {
  id: string;
  who: Who;
  /* "12m", "09:52". */
  when: string;
  /* Why it is here: "Mentioned you", "Under your post". */
  why: string;
  /* What they wrote. */
  post: string;
  draft: Draft;
  counts?: Counts;
}

/* Something found by a search (Listening): a post worth a reply. */
export interface Lead extends Targeted {
  id: string;
  who: Who;
  when: string;
  /* "Mentioned you", or the search that found it ("per-host metrics"). */
  found: string;
  /* A search found it, they did not write to the brand: a cold reply. */
  cold: boolean;
  post: string;
  counts?: Counts;
  /* The things worth knowing before answering: "Follows you", "Answered in Release notes 2.14". */
  signals: { label: string; detail?: string }[];
  /* Missing: brindle holds it back for the person to answer (press, security). */
  draft?: Draft;
  held?: string;
}

export interface Search {
  id: string;
  platforms: Platform[];
  text: string;
}

export type ProspectState = "found" | "talking" | "invited" | "followed" | "messaged" | "replied";

/* Someone brindle is getting to know, one by one: the Outreach tab's pipeline. */
export interface Prospect extends Targeted {
  id: string;
  who: Who;
  /* They have not written to the brand, so a reply or message to them is a cold one. False: they have written back. */
  cold?: boolean;
  /* One line on where it stands: "Reply written to her post on per-host metrics". */
  note: string;
  state: ProspectState;
  when: string;
  /* Waiting on them rather than on the person. */
  waiting?: boolean;
  /* Their post the draft answers. */
  post?: string;
  counts?: Counts;
  draft?: Draft;
}

/* An account's outreach policy and next queued send. */
export interface Pace {
  platform: Platform;
  handle: string;
  left: string;
  next?: string;
}

export interface OutreachData {
  replies: WaitingReply[];
  searches: Search[];
  leads: Lead[];
  prospects: Prospect[];
  pacing: Pace[];
  /* What sits under the folded lines: "Set aside" in Listening, "Closed this week" in the pipeline. */
  setAside: Past[];
  closed: Past[];
}

export type RuleState = "on" | "asking" | "off";

export interface AutomationRule {
  id: string;
  /* The account it belongs to (AutomationAccount.id). */
  account: string;
  /* The rule's family: "Useful replies", "Thank-yous". */
  group: string;
  name: string;
  /* "Mentions · up to 10 a day". */
  applies: string;
  /* What it did in the last 7 days; none yet is null. */
  week: number | null;
  /* "asking": it fell back to asking before each one. */
  state: RuleState;
}

export interface AutomationAccount {
  id: string;
  platform: Platform;
  /* A person's profile or a brand's page: the page wears the brand's logo. */
  name: string;
}

export interface AutomationData {
  accounts: AutomationAccount[];
  rules: AutomationRule[];
}

export type OutreachDecision =
  | { action: "edit"; revision: number; text: string }
  | { action: "approve"; revision: number }
  | { action: "sent"; revision: number; text?: string }
  | { action: "skip"; revision?: number };

/* An offer to stop asking: it shows in the Inbox under Media until it is accepted or declined (the engine's
   MediaOfferDTO). Accepting adds its rule to the list. */
export type AutomationOffer = MediaOfferDTO;
