import { BLEND_PICTURE } from "../src/media/art";
import type { EmailAccount, EmailDraft, EmailProviderInfo } from "../src/media/email/types";
import { ACCOUNTS } from "../src/media/fixtures";
import { HELD, REPLIES, STORIES } from "../src/media/review/fixtures";
import type { MediaReviewData } from "../src/media/review/types";
import type { FakeDaemon } from "../src/test/fakeDaemon";

const PROVIDERS: EmailProviderInfo[] = [
  { key: "mailchimp", name: "Mailchimp", icon: "mailchimp", setupHelp: "Open your profile, then Extras, then API keys.", keyLabel: "API key", auth: "api_key", canSchedule: true, segments: true, stats: true },
  { key: "klaviyo", name: "Klaviyo", icon: "klaviyo", setupHelp: "Open Settings, then API keys.", keyLabel: "Private API key", auth: "api_key", canSchedule: false, segments: false, stats: true },
  { key: "listmonk", name: "listmonk", icon: "listmonk", setupHelp: "Create an API user.", keyLabel: "API username and token", requiresUrl: true, auth: "api_key", canSchedule: true, segments: false, stats: false },
];
const MAILCHIMP: EmailAccount = {
  id: "mailchimp", provider: "mailchimp", name: "Mailchimp", icon: "mailchimp", state: "connected", live: false,
  audienceId: "L1", audienceName: "Regulars", senderName: "Fernhill Coffee", senderEmail: "hello@fernhill.coffee",
  replyTo: "", canSchedule: true, segments: true,
};
export const DEMO_MEDIA_WORKSPACE = MAILCHIMP.senderName;

function writeVersion(text: string, account: EmailAccount, id: string): EmailDraft {
  const blend = text.startsWith("Winter Blend is back");
  const subject = text.split(/(?<=[.!?])\s|\n/)[0].replace(/[.!?]$/, "").slice(0, 100);
  const previewText = blend ? "Dark chocolate, hazelnut and a little orange peel." : "";
  return {
    id, revision: 1, state: "awaiting_approval", linked: true, accountId: account.id,
    provider: account.provider, providerName: account.name,
    sender: { name: account.senderName, email: account.senderEmail }, subject, previewText,
    blocks: blend ? [
      { type: "image", url: BLEND_PICTURE, alt: "Winter Blend beans, grounds and a latte on the bar" },
      { type: "paragraph", text: "Our Winter Blend is back on Thursday. Dark chocolate, roasted hazelnut and a little orange peel." },
      { type: "paragraph", text: "We roast it in small batches every Monday, so the bag you open was in our roaster that same week. Order by 18 December and it lands before the holidays." },
      { type: "button", label: "Order a bag", url: "https://fernhill.coffee/winter-blend" },
    ] : [{ type: "paragraph", text }],
    audienceId: account.audienceId, audienceName: account.audienceName, segmentId: null, segmentName: null,
    canSchedule: true, segments: account.segments, live: account.live,
    at: "2026-12-17T09:00:00-05:00", dueAt: null, sentAt: null, created: "2026-12-14T09:00:00-05:00",
    delivery: null, note: null, reasons: [], stats: null,
  };
}

export function seedDemoEmail(daemon: FakeDaemon, connected = true): void {
  daemon.mediaEmailData = { providers: structuredClone(PROVIDERS), accounts: connected ? [{ ...MAILCHIMP }] : [] };
  daemon.mediaEmailAudiences = { canSegment: true, audiences: [
    { id: "L1", name: "Regulars", size: 1204, kind: "list", fromName: "", fromEmail: "", segments: [{ id: "7", name: "Subscribers", size: 240 }] },
  ] };
  daemon.mediaDraftEmail = writeVersion;
}

export function demoMediaReview(): MediaReviewData {
  return structuredClone({
    stories: STORIES.slice(0, 2).map((story) => ({
      ...story,
      versions: story.versions.map((v) => ({ ...v, draftId: `${story.id}-${v.platform}`, revision: 1 })),
      ...(story.id === "p1" ? { email: writeVersion(story.versions[0].text, MAILCHIMP, "email-story-p1") } : {}),
    })),
    replies: REPLIES.map((r) => ({ ...r, revision: 1 })),
    held: [{ id: HELD.id, revision: 1, title: HELD.title, text: HELD.draft, reasons: [HELD.reason.title], platform: "x", limit: 280 }],
    accounts: ACCOUNTS.map(({ id, platform, handle, name }) => ({ id, platform, handle, name })),
  });
}
