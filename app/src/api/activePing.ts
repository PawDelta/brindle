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
    void sendActivePingAfterConsent(client).catch(() => undefined);
  }
  return status;
}
export type FunnelStep = "opened" | "sign_in_shown" | "signed_in" | "first_session";
type ActivePingBody = ActivePingUpdate | { surface: "app"; version: string } | { step: FunnelStep };

export function activePing(
  get: (path: string) => Promise<ActivePingStatus>,
  post: <T>(path: string, body: ActivePingBody) => Promise<T>,
) {
  return {
    read: () => get("/active-ping"),
    /* The daemon's status after the change, which can differ from what was asked (an opt-out it keeps). */
    update: (body: ActivePingUpdate) => post<ActivePingStatus>("/active-ping", body),
    send: () => post<unknown>("/active-ping/send", { surface: "app", version }),
    funnel: (step: FunnelStep) => post<{ recorded: boolean }>("/active-ping/funnel", { step }),
  };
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

// Strict Mode can replay the startup effect. Send only once on open per client.
const launches = new WeakMap<DaemonClient, Promise<void>>();

export function sendActivePingOnOpen(client: DaemonClient): Promise<void> {
  const started = launches.get(client);
  if (started) return started;
  const sent = client.activePing().send().then(() => undefined, () => {
    launches.delete(client);
  });
  launches.set(client, sent);
  return sent;
}

export async function sendActivePingWhenReady(client: DaemonClient): Promise<void> {
  // The account can answer while the original launch request is still in flight.
  await launches.get(client);
  await sendActivePingOnOpen(client);
}

async function sendActivePingAfterConsent(client: DaemonClient): Promise<void> {
  // The launch's send may have been blocked before consent was granted.
  await launches.get(client);
  await client.activePing().send();
}

/* Record the notice for `policyVersion`, the policy it showed, then send
   (`send` false: where the count waits for an opt-in, seeing it is no consent).
   Rejects with the daemon's 409 when that is no longer the current policy. */
export async function recordActivePingNotice(client: DaemonClient, policyVersion: string, send = true): Promise<void> {
  await reports.get(client)?.get("opened");
  // Let the daemon check the prior notice state for this launch's send.
  await launches.get(client);
  const ping = client.activePing();
  await ping.update({ notice_seen: true, policy_version: policyVersion });
  if (send) await ping.send();
}
