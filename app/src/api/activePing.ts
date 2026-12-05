import { version } from "../../package.json";
import type { DaemonClient } from "./client";
import type { ActivePingStatusDTO } from "./schema";

// A daemon found on PATH can predate the saved settings and blocker fields.
type OptionalStatusFields = "active_ping" | "environment_opt_out" | "usage_stats_setting" | "forget_pending";
export type ActivePingStatus = Omit<ActivePingStatusDTO, OptionalStatusFields> &
  Partial<Pick<ActivePingStatusDTO, Exclude<OptionalStatusFields, "usage_stats_setting">>> & {
    consent_required?: boolean;
    consent?: "granted" | null;
    usage_stats_setting?: boolean | null;
    forget_blocked?: "ci" | "airgap" | "repo_unreadable" | "unreadable" | "login_profile_unread" | "login_profile_off" | null;
  };

/* notice_seen goes with the policy_version of the notice actually shown: the
   daemon refuses (409) one that isn't its current policy. */
type ActivePingSettings = { enabled: boolean } | { usage_stats: boolean };
type ActivePingUpdate = { notice_seen: true; policy_version: string } | ActivePingSettings;

export function needsCountConsent(status: ActivePingStatus): boolean {
  return status.consent_required === true && status.consent !== "granted";
}

type SettingsListener = (status: ActivePingStatus) => void;
const settingsListeners = new WeakMap<DaemonClient, Set<SettingsListener>>();

export function subscribeToActivePingSettings(client: DaemonClient, listener: SettingsListener): () => void {
  const listeners = settingsListeners.get(client) ?? new Set<SettingsListener>();
  settingsListeners.set(client, listeners);
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export async function saveActivePingSettings(client: DaemonClient, update: ActivePingSettings): Promise<ActivePingStatus> {
  const status = await client.activePing().update(update);
  settingsListeners.get(client)?.forEach((listener) => listener(status));
  if ("enabled" in update && update.enabled && status.consent_required && status.consent === "granted"
    && status.notice_seen && status.enabled) {
    void sendActivePingAfterConsent(client);
  }
  return status;
}
export type FunnelStep = "opened" | "sign_in_shown" | "signed_in" | "first_session";
type DesktopPrompt = { agent: string; pane: string; digest: string; expires_at: number };
type ActivePingBody = ActivePingUpdate | { surface: "app"; version: string; privacy_only?: true } |
  { step: FunnelStep } | DesktopPrompt;

export function activePing(
  get: (path: string) => Promise<ActivePingStatus>,
  post: <T>(path: string, body: ActivePingBody) => Promise<T>,
) {
  return {
    read: () => get("/active-ping"),
    /* The daemon's status after the change, which can differ from what was asked (an opt-out it keeps). */
    update: (body: ActivePingUpdate) => post<ActivePingStatus>("/active-ping", body),
    send: () => post<unknown>("/active-ping/send", { surface: "app", version }),
    sendPrivacy: () => post<unknown>("/active-ping/send", { surface: "app", version, privacy_only: true }),
    notePrompt: (prompt: DesktopPrompt) => post<unknown>("/active-ping/prompt", prompt),
    funnel: (step: FunnelStep) => post<{ recorded: boolean }>("/active-ping/funnel", { step }),
  };
}

export async function noteDesktopPrompt(client: DaemonClient, agent: string, pane: string, draft: string, expiresAt: number) {
  const bytes = new TextEncoder().encode(draft.replace(/\r\n?/g, "\n").trim());
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const digest = Array.from(hash, (byte) => byte.toString(16).padStart(2, "0")).join("");
  await client.activePing().notePrompt({ agent, pane, digest, expires_at: expiresAt });
}

// The daemon owns the persisted claims and checks whether collection is allowed.
// Coalesce duplicate in-flight reports (including React's effect replay).
const reports = new WeakMap<DaemonClient, Map<FunnelStep, Promise<void>>>();

export function reportFunnelStep(client: DaemonClient, step: FunnelStep): Promise<void> {
  let steps = reports.get(client);
  if (!steps) {
    steps = new Map();
    reports.set(client, steps);
  }
  const pending = steps.get(step);
  if (pending) return pending;
  const report = client.activePing().funnel(step).then(() => undefined, () => undefined).finally(() => steps.delete(step));
  steps.set(step, report);
  return report;
}

// Match the daemon's local day. The daemon owns the persisted deduplication.
const activeDay = () => new Date().toDateString();
type DailyUse = { day: string; send?: Promise<void> };
const uses = new WeakMap<DaemonClient, DailyUse>();
const opened = new WeakMap<DaemonClient, Promise<void>>();

export function sendActivePingOnOpen(client: DaemonClient): Promise<void> {
  const pending = opened.get(client);
  if (pending) return pending;
  const send = client.activePing().sendPrivacy().then(() => undefined, () => {
    opened.delete(client);
  });
  opened.set(client, send);
  return send;
}

export function sendActivePingOnUse(client: DaemonClient): Promise<void> {
  const day = activeDay();
  const previous = uses.get(client);
  const use: DailyUse = previous?.day === day ? previous : { day };
  uses.set(client, use);
  return use.send ??= client.activePing().send().then(() => undefined, () => {
    delete use.send;
  });
}

async function sendActivePingAfterConsent(client: DaemonClient): Promise<void> {
  const use = uses.get(client);
  if (!use || use.day !== activeDay()) return;
  // A send requested before the privacy update may have been blocked.
  const before = use.send;
  await before;
  if (use.day !== activeDay()) return;
  if (use.send === before) delete use.send;
  await sendActivePingOnUse(client);
}

/* Record the notice for `policyVersion`, the policy it showed.
   Rejects with the daemon's 409 when that is no longer the current policy. */
export async function recordActivePingNotice(client: DaemonClient, policyVersion: string): Promise<void> {
  await reports.get(client)?.get("opened");
  const status = await client.activePing().update({ notice_seen: true, policy_version: policyVersion });
  if (status.notice_seen && status.enabled && !needsCountConsent(status)) await sendActivePingAfterConsent(client);
}
