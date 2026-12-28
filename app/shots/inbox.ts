/* Demo data and scene setup for the real Inbox screen. */

import { flushSync } from "react-dom";
import type { DaemonClient } from "../src/api/client";
import type { InboxItemDTO, SharedDesignDTO } from "../src/api/schema";
import type { ChatRequestDTO } from "../src/store/chat";
import { dismissChatHint } from "../src/store/storage";
import { seenAt } from "../src/screens/Inbox/items";
import type { FakeDaemon } from "../src/test/fakeDaemon";
import { REPO } from "./fixtures";
import { need, press, type Step } from "./sceneReady";
import { typeInto } from "./sceneSteps";
import { teamChatScene } from "./teamChat";

const person = (sub: string, name: string) => ({ sub, name });
const ana = person("u_ana", "Ana Ruiz");
const chen = person("u_chen", "Chen Wei");
const sam = person("u_sam", "Sam Ortiz");

const question = (agent: string, ws: string, detail: string, id: string): InboxItemDTO =>
  ({ kind: "question", reason: "has a question", agent_id: agent, workspace_id: ws, root_id: "sup-42", detail, request_id: id, inbox_group: "needs_you" });
const review = (doc: string, detail: string, from = ana): InboxItemDTO =>
  ({ kind: "review_requested", reason: "Review requested", doc, detail, from_person: from, item_key: `review:${doc}`, read: false, inbox_group: "needs_you" });
const thread = (id: number, from: { sub: string; name: string }, reason: string, excerpt: string, doc = "d_hooks", detail = "Webhook delivery with retries"): InboxItemDTO =>
  ({ kind: "shared_doc_comment", reason, doc, detail, from_person: from, item_key: `comment:${doc}:${id}`, read: false, thread_id: id, excerpt, inbox_group: "from_team" });
const signoffs = (doc: string, detail: string, signed: number, required: number, by: { sub: string; name: string }, waiting: { sub: string; name: string }[], read: boolean): InboxItemDTO =>
  ({ kind: "signoff_progress", reason: `${signed} of ${required} signed off`, doc, detail, from_person: by, item_key: `signoffs:${doc}`, read, signoff: { rev: 2, signed, required, waiting }, inbox_group: "from_team" });
const notice = (id: string, reason: string): InboxItemDTO => ({ kind: "org_notice", reason, detail: "admin", notice_id: id, inbox_group: "from_team" });

const invite: InboxItemDTO = {
  ...question("a7aaa807", "pawdelta/desktop-ux-revamp", "Should an invite to someone who already has an account add them right away, or still send the email?", "3"),
  choices: [{ id: "add", label: "Add them right away" }, { id: "email", label: "Still send the email" }],
  related: [
    { kind: "document", title: "Privacy notes, Consent", snippet: "People choose which teams they join.",
      target: { kind: "document", id: 12, repo: REPO, section: "Team invitations" } },
    { kind: "document", title: "Workspace invitation guide", snippet: "Existing accounts receive the same invitation email.",
      target: { kind: "document", id: 13, repo: REPO, section: "Existing accounts" } },
  ],
};
const prReady: InboxItemDTO = { kind: "pr_ready", reason: "PR ready for your approval", agent_id: "sup-42", workspace_id: "pawdelta", root_id: "sup-42", detail: "Saved filters on the search page" };
const retries = [thread(31, chen, "3 comments", "Then we need a separate cap, or one bad endpoint retries forever."), thread(32, sam, "Commented", "Dead letters after the fifth try?")];
const billing = notice("n-21", "Plans that change billing now need two reviewers.");
const rateLimits = signoffs("d_rates", "Rate limits for the public API", 2, 3, chen, [sam], true);

const csv: SharedDesignDTO = {
  id: "d_csv", title: "Add CSV export to reports", rev: 1, author: ana.sub, me: "u_david", state: "open",
  can_comment: true, can_sign_off: true, created_at: 0, session: "Reports", queued: 4, split: [],
  markdown: "", lede: "Every report gets a Download button. Reports over 10,000 rows are emailed as a link instead.",
  sections: [
    { id: "goals", title: "Not included", markdown: "Scheduled exports and Excel files." },
    { id: "risks", title: "Risk", markdown: "Large exports could slow the database, so they run one at a time." },
  ],
  decisions: [
    { id: "rows", title: "Should exports include archived rows?", options: [
      { id: "all", label: "Yes, with a column that marks them" }, { id: "visible", label: "No, only what's on screen" },
    ], votes: { all: [ana.sub] } },
    { id: "expiry", title: "How long does the emailed link work?", options: [
      { id: "short", label: "24 hours" }, { id: "long", label: "7 days" },
    ], votes: { long: [ana.sub] } },
  ],
};
const offeredPlan: SharedDesignDTO = {
  ...csv, id: "d_ranking", title: "Improve search ranking",
  lede: "Give exact title matches priority over descriptions. Measure the change against the existing search examples.",
  decisions: [], sections: [],
};

export const inboxMain: InboxItemDTO[] = [invite, { ...review(csv.id, csv.title), decision_count: csv.decisions.length }, prReady,
  ...retries, billing, rateLimits];

const shelfNow = Math.floor(Date.now() / 1000);
const shelfItems: InboxItemDTO[] = ["Audit log export", "Pricing page", "Webhook delivery"].map((title, index) => ({
  kind: "waiting_approval", reason: "Approval requested", detail: title, read: true, root_id: "sup-42", doc: `d_shelf_${index}`,
  waiting_approval: {
    plan: `v_demo_${index}`, version: 1, waiting_on: [index === 2 ? sam : ana], approved_by: index === 0 ? [chen] : [],
    asked_at: shelfNow - (4 - index) * 86400, holding_up: `The build, ${[6, 3, 4][index]} tasks`,
  },
}));
const revisionWait: InboxItemDTO = {
  kind: "waiting_approval", reason: "Changes requested", detail: "Archive documents", read: true, doc: "d_shelf_3",
  waiting_approval: { plan: "d_shelf_3", version: 1, needs: "revision", waiting_on: [sam], approved_by: [],
    asked_at: Date.now() / 1000 - 86400, requested: "Show how an admin can restore an archived document." },
};

export function prepareInboxDesign(daemon: FakeDaemon, setAside = false, linkRequest = false): void {
  const { chat, inbox } = teamChatScene();
  const from = { kind: "person" as const, ...sam };
  const direct = { id: "dm-sam:1", seq: 1, at: Date.now() / 1000 - 900, by: from,
    text: "The release notes are ready for a look.", kind: "message" as const };
  chat.state.conversations?.push({ conv: "dm-sam", type: "dm", head: 1, read_seq: 0, unread: true });
  chat.messages["dm-sam"] = [direct];
  const exportDocs: ChatRequestDTO = {
    request: "wr_export_docs", kind: "work", state: "submitted", conv: "c_general", mine: "sender",
    from: { kind: "person", sub: "u_david" }, to: { sub: sam.sub },
    title: "Tidy the export docs", created_at: shelfNow - 2 * 86400,
    ...(linkRequest && { about: { plan: "d_export_docs" } }),
  };
  const incomingRequests: ChatRequestDTO[] = [
    { request: "wr_flag", kind: "work", state: "submitted", conv: "c_general", from, to: { sub: "u_david" },
      mine: "assignee", title: "Rename the export flag", actions: ["accept", "reject"] },
    { request: "wr_plan", kind: "work", state: "submitted", offer: "plan", conv: "c_general", from, to: { sub: "u_david" },
      mine: "assignee", title: offeredPlan.title, about: { plan: offeredPlan.id } },
  ];
  chat.requests = [...incomingRequests, exportDocs];
  chat.people.push(...[ana, sam].map((who) => ({ kind: "person" as const, ...who })));
  if (setAside) {
    chat.members.c_general = [ana, chen, sam];
    chat.members["dm-sam"] = [sam, person("u_david", "David")];
    chat.people.push(...[chen, person("u_daniel", "Daniel Osei"), person("u_joanna", "Joanna Lindqvist")]
      .map((who) => ({ kind: "person" as const, ...who })));
  }
  const monday = new Date();
  monday.setDate(monday.getDate() + ((8 - monday.getDay()) % 7 || 7));
  monday.setHours(12, 0, 0, 0);
  daemon.data.chat = chat;
  if (daemon.data.account?.signed_in) daemon.data.account = { ...daemon.data.account, org_id: "o_acme", subject: "u_david" };
  daemon.data.libraryDocs = [csv, offeredPlan].map((plan) => ({ doc_id: plan.id, title: plan.title, kind: "design" }));
  daemon.data.inbox = [
    invite, { ...review(csv.id, csv.title), decision_count: csv.decisions.length }, prReady,
    ...inbox,
    { kind: "chat_direct", reason: "Messaged you", excerpt: direct.text, item_key: direct.id, read: false,
      inbox_group: "from_team", from_person: sam,
      chat: { key: direct.id, org: "o_acme", conv: "dm-sam", seq: direct.seq, sender: from, sender_kind: "person" } },
    ...incomingRequests.map((request): InboxItemDTO => {
      const key = `chat-req:${request.request}`;
      const waiting = request.state === "submitted";
      return { kind: "chat_work_request", reason: "Asked for work", excerpt: request.title, item_key: key, read: !waiting,
        inbox_group: waiting ? "needs_you" : "from_team", from_person: sam,
        chat: { key, org: "o_acme", conv: "c_general", conv_name: "general", request: request.request, waiting,
          offer: request.offer, sender: from, sender_kind: "person" } };
    }),
    ...shelfItems.slice(0, 2),
    { kind: "sent_work_request", reason: "Work requested", detail: exportDocs.title, read: true, inbox_group: "from_team",
      request_id: exportDocs.request, item_key: `chat-req:${exportDocs.request}`, to_person: sam,
      created_at: exportDocs.created_at, set_aside: setAside,
      ...(setAside && { set_aside_at: new Date(shelfNow * 1000).toISOString(),
        set_aside_until: monday.toISOString(), set_aside_note: "Finishing the billing fix first, then this." }) },
    ...(setAside ? [] : shelfItems.slice(2)),
    revisionWait,
  ];
  const minutes = [12, 2880, 180, 28, 15, 60, 1440];
  daemon.data.inbox.forEach((item, index) => {
    if (!item.waiting_approval) seenAt(item, Date.now() - minutes[index % minutes.length] * 60_000);
  });
  dismissChatHint();
}

const row = (kind: string) => `[data-testid="inbox-row"][data-kind="${kind}"]`;
const openRow = (kind: string) => {
  const item = need(document.querySelector(row(kind)), kind);
  if (!item.hasAttribute("data-open")) need(item.querySelector<HTMLElement>('[data-testid="row-summary"]'), "row summary").click();
};
const positionRow = (kind: string) => need(document.querySelector(row(kind)), kind).scrollIntoView({ block: "start" });
const shelfHeading = '.inbox-shelf-heading';
const offerRow = '[data-request="wr_plan"][data-testid="chat-row"]';
const closeOpenRow = () => {
  document.querySelector<HTMLElement>('[data-open][data-key] [data-testid="row-summary"]')?.click();
};
const aside = (selector: string) => document.querySelector<HTMLElement>(`.inbox-shelf-list [data-alert] ${selector}`);
const askAside = () => flushSync(() => press("Ask someone else"));
const searchAside = (query: string, onDaniel?: (option: HTMLElement) => void) => {
  askAside();
  const field = need(aside('[role="combobox"]') as HTMLInputElement | null, "people search");
  if (onDaniel) {
    const observer = new MutationObserver(() => {
      const daniel = [...document.querySelectorAll<HTMLElement>('.inbox-shelf-ask [role="option"]')]
        .find((option) => option.textContent?.includes("Daniel Osei"));
      if (!daniel) return;
      observer.disconnect();
      onDaniel(daniel);
    });
    observer.observe(need(field.closest(".inbox-shelf-ask"), "set-aside picker"), { childList: true, subtree: true });
  }
  typeInto(field, query);
};
export const inboxDesignSteps: Record<string, Step> = {
  "inbox-rest": {
    then: closeOpenRow,
    shows: () => {
      need(document.querySelector('[data-kind="chat_work_request"]'), "Team chat work request");
      if (document.querySelector('[data-kind="chat_mention"]')) throw new Error("A mention belongs in Chat, not the Inbox");
      need(document.querySelector('[data-testid="inbox-quiet-threads"] [data-key]'), "quiet followed thread");
      if (document.querySelector('[data-open][data-key]')) throw new Error("Inbox still has an open row");
    },
  },
  "inbox-plan": {
    then: () => openRow("review_requested"),
    shows: () => {
      need(document.querySelector('[data-kind="review_requested"] [data-primary]'), "Open plan link");
      positionRow("review_requested");
    },
  },
  "inbox-related": {
    then: () => openRow("question"),
    shows: () => {
      need(document.querySelector('.iq-related li'), "related result");
      positionRow("question");
    },
  },
  "inbox-shelf": {
    open: `css:${shelfHeading}`,
    then: () => need(document.querySelector<HTMLButtonElement>('.inbox-shelf-list [data-shelf-key]'), "first shelf row").click(),
    shows: () => { need(document.querySelector('.inbox-shelf-list [data-shelf-key][aria-expanded="true"]'), "expanded shelf row"); },
  },
  "inbox-set-aside": {
    open: `css:${shelfHeading}`,
    shows: () => { need(document.querySelector('.inbox-shelf-list [data-alert="true"]'), "set-aside alert"); },
  },
  "inbox-set-aside-picker": {
    open: `css:${shelfHeading}`, then: askAside,
    shows: () => { need(aside('[role="option"]'), "people in the conversation"); },
  },
  "inbox-set-aside-search": {
    open: `css:${shelfHeading}`,
    then: () => searchAside("an", () => aside('[role="combobox"]')?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }))),
    shows: () => { need(aside('[role="option"][aria-selected="true"]'), "highlighted match"); },
  },
  "inbox-set-aside-chosen": {
    open: `css:${shelfHeading}`, then: () => searchAside("an", (daniel) => daniel.click()),
    shows: () => { need(aside(".inbox-shelf-choice"), "chosen person"); },
  },
  "inbox-set-aside-nobody": {
    open: `css:${shelfHeading}`, then: () => searchAside("mor"),
    shows: () => { need(aside('.inbox-shelf-ask [role="status"]'), "no match"); },
  },
  "inbox-set-aside-message": {
    open: `css:${shelfHeading}`, then: () => press("Message Sam"),
    shows: () => { need(document.querySelector('[data-testid="channel-view"][data-state="open"]'), "direct message"); },
  },
  "inbox-empty": {
    shows: () => { need(document.querySelector('[data-testid="all-clear"]'), "empty Inbox"); },
  },
  "inbox-offer": {
    open: `css:${offerRow} [data-testid="row-summary"]`,
    then: () => {
      const offer = need(document.querySelector(offerRow), "plan offer");
      const actions = [...offer.querySelectorAll("button")];
      need(actions.find((action) => action.textContent === "View the plan"), "View the plan").click();
    },
    shows: () => { need(document.querySelector('[data-testid="request-plan-panel"] h2'), "offered plan"); },
  },
  "inbox-chat": {
    then: () => {
      closeOpenRow();
      const threads = need(document.querySelector<HTMLDetailsElement>('[data-testid="inbox-quiet-threads"]'), "followed threads");
      threads.open = true;
    },
    shows: () => {
      const thread = need(document.querySelector('[data-testid="inbox-quiet-threads"][open] [data-key]'), "quiet followed thread");
      thread.scrollIntoView({ block: "end" });
    },
  },
};

export function installInboxThreads(client: DaemonClient): void {
  client.chatThreads = async () => ({ threads: [{
    conv: "c_general", conv_name: "general", root: 1, excerpt: "Morning. The release branch is cut.",
    replies: 0,
  }] });
}

/* Nothing waiting, news only. */
export const inboxNews: InboxItemDTO[] = [...retries, billing, rateLimits];

/* Many items: more than eight, so tabs by kind; one teammate's three review requests are one row, two notices one. */
export const inboxMany: InboxItemDTO[] = [
  question("c58d1e77", "pawdelta/docs-readme", "Which currency should the totals round in: the invoice's or the account's?", "4"),
  invite,
  question("sup-42", "pawdelta", "The staging key is read-only. Use the sandbox account for the delivery test instead?", "5"),
  review("d_csv", "Add CSV export to reports"), review("d_audit", "Audit log retention"), review("d_share", "Report sharing links"),
  review("d_prorate", "Proration rules for plan changes", sam), review("d_dlq", "Dead-letter queue for failed webhooks", chen),
  prReady,
  ...retries,
  thread(41, ana, "Commented", "Email is fine, but say so before the click.", "d_csv", "Add CSV export to reports"),
  signoffs("d_auditx", "Audit log export", 1, 2, sam, [ana], false),
  billing, notice("n-22", "Codex is off for acme-api until Friday."),
  rateLimits,
];

/* The day so far, as Done today lists it. */
export function seedDoneToday(): void {
  const at = (h: number, m: number) => new Date(new Date().setHours(h, m, 0, 0)).getTime();
  localStorage.setItem("brindle.inbox.triage", JSON.stringify({
    day: new Date().toDateString(),
    later: { "proposed_checks:sup-0:x": { until: at(23, 59) } },
    cleared: {},
    done: [
      { key: "q:1", what: "Answered", text: "Round in the invoice's currency, not the account's.", where: "Checkout totals", at: at(10, 42), back: false },
      { key: "pr:1", what: "Opened PR", text: "Totals rounding fix", where: "acme-web", at: at(10, 31), back: false },
      { key: "q:2", what: "Answered", text: "Yes, drop it. Nothing calls it since March.", where: "Webhook delivery with retries", at: at(9, 58), back: false },
      { key: "proposed_checks:sup-0:x", what: "Set aside", text: "Proposed checks for acme-api", where: "acme-api", at: at(9, 40), back: true },
    ],
  }));
}

/* The Library's threads for the comment rows, when one is opened. */
export function installThreads(client: DaemonClient): void {
  const design = {
    id: "d_hooks", rev: 2, title: "Webhook delivery with retries",
    threads: [
      { id: 31, rev: 2, kind: "comment", status: "open", at: Date.now() / 1000 - 35 * 60, author: "Chen Wei", text: "Should the resend budget count against the org limit?", anchor: { kind: "text", quote: "Resend up to 5 times with backoff, inside the org's request budget." },
        replies: [
          { id: 1, at: Date.now() / 1000 - 31 * 60, author: "Sam Ortiz", text: "I'd say no. A resend is our delivery failing, not their traffic." },
          { id: 2, at: Date.now() / 1000 - 28 * 60, author: "Chen Wei", text: "Then we need a separate cap, or one bad endpoint retries forever. Which do you want?" },
        ] },
    ],
  } as unknown as SharedDesignDTO;
  Object.assign(client, { sharedDesign: async (id: string) => [csv, offeredPlan].find((plan) => plan.id === id) ?? design });
}
