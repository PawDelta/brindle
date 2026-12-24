/* Email campaigns: Media writes the email and the person's own email tool sends it. These are the shapes the
   engine's /media/email routes answer with. */

export type AuthKind = "api_key" | "oauth";

/* One email tool Media can connect: the Accounts grid is drawn from these, so a tool added in the engine appears. */
export interface EmailProviderInfo {
  key: string;
  name: string;
  icon: string;
  /* One plain line: where to find the key, or what Connect does. */
  setupHelp: string;
  keyLabel: string;
  requiresUrl?: boolean;
  urlLabel?: string | null;
  auth: AuthKind;
  canSchedule: boolean;
  segments: boolean;
  stats: boolean;
}

export type EmailAccountState = "connected" | "paused" | "not-connected";

export interface EmailAccount {
  id: string;
  provider: string;
  name: string;
  icon: string;
  state: EmailAccountState;
  /* True once the person turned on real sending; until then an approval only previews. */
  live: boolean;
  audienceId: string | null;
  audienceName: string | null;
  senderName: string;
  senderEmail: string;
  replyTo: string;
  canSchedule: boolean;
  segments: boolean;
}

export interface EmailData {
  providers: EmailProviderInfo[];
  accounts: EmailAccount[];
}

export interface EmailSegment { id: string; name: string; size: number | null }

export interface EmailAudience {
  id: string;
  name: string;
  size: number | null;
  kind: "list" | "segment";
  fromName: string;
  fromEmail: string;
  segments: EmailSegment[];
}

export interface EmailAudiences { canSegment: boolean; audiences: EmailAudience[] }

export type EmailBlock =
  | { type: "heading" | "paragraph" | "quote"; text: string }
  | { type: "button"; label: string; url: string }
  | { type: "image"; url: string; alt?: string }
  | { type: "divider" };

/* awaiting_approval: ready to approve. embargoed: held back, with reasons. approved: on its way to the tool.
   scheduled: the tool has it for later (or, in a preview, would have). sent. skipped. */
export type EmailState = "awaiting_approval" | "embargoed" | "approved" | "scheduled" | "sent" | "skipped";

export interface EmailStats {
  sent: number;
  delivered: number;
  opens: number;
  clicks: number;
  unsubscribes: number;
  bounces: number;
  openRate: number;
  clickRate: number;
}

export interface EmailDraft {
  id: string;
  revision: number;
  state: EmailState;
  linked?: boolean;
  sourceChanged?: boolean;
  accountId: string;
  provider: string;
  providerName: string;
  sender: { name: string; email: string };
  subject: string;
  previewText: string;
  blocks: EmailBlock[];
  audienceId: string | null;
  audienceName: string | null;
  segmentId: string | null;
  segmentName: string | null;
  canSchedule: boolean;
  segments: boolean;
  live: boolean;
  /* When the person chose it to go, and when the tool will send it. */
  at: string | null;
  dueAt: string | null;
  sentAt: string | null;
  created: string;
  /* sending, previewed, scheduled, sent or unconfirmed. */
  delivery: string | null;
  note: string | null;
  reasons: string[];
  stats: EmailStats | null;
}

export type EmailDecision =
  | { action: "approve"; expectedLive?: boolean }
  | { action: "skip" }
  | { action: "edit"; subject?: string; previewText?: string; blocks?: EmailBlock[] }
  | { action: "plan"; at?: string | null; audienceId?: string | null; audienceName?: string; segmentId?: string | null; segmentName?: string };

export const canCancelEmail = (draft?: EmailDraft): boolean =>
  draft?.state === "scheduled" && draft.delivery === "queued";

export interface EmailAccountChanges {
  audienceId?: string | null;
  audienceName?: string;
  senderName?: string;
  senderEmail?: string;
  replyTo?: string;
  paused?: boolean;
  live?: boolean;
}
