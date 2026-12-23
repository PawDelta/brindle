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
type NoticeAcknowledgment = { notice_seen: true; policy_version: string };
type LegacyDecline = { enabled: false; unless_consent_granted: true };
type ActivePingUpdate = NoticeAcknowledgment | ActivePingSettings | LegacyDecline | ({ enabled: true } & NoticeAcknowledgment);

export function needsCountConsent(status: ActivePingStatus): boolean {
  return status.consent_required === true && status.consent !== "granted";
}

type SettingsListener = (status: ActivePingStatus) => void;
const settingsListeners = new WeakMap<DaemonClient, Set<SettingsListener>>();
// Earlier builds wrote the first key before sending anything to the daemon.
const LEGACY_DECLINE = "brindle.privacy.declinedPolicy";
const SAVED_DECLINE = "brindle.privacy.savedDeclinedPolicy";
const pendingDeclines = new WeakMap<DaemonClient, Promise<ActivePingStatus>>();
const pendingCountSaves = new WeakMap<DaemonClient, Promise<ActivePingStatus>>();

export class ActivePingDeclineReadError extends Error {}
export class ActivePingDeclineUpgradeRequired extends Error {}

export function hasSavedActivePingDecline(policyVersion: string): boolean {
  return localStorage.getItem(SAVED_DECLINE) === policyVersion;
}

export function subscribeToActivePingSettings(client: DaemonClient, listener: SettingsListener): () => void {
  const listeners = settingsListeners.get(client) ?? new Set<SettingsListener>();
  settingsListeners.set(client, listeners);
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function publishSettings(client: DaemonClient, status: ActivePingStatus): void {
  settingsListeners.get(client)?.forEach((listener) => listener(status));
}

function rememberDecline(policyVersion: string): void {
  localStorage.setItem(SAVED_DECLINE, policyVersion);
  localStorage.removeItem(LEGACY_DECLINE);
}

async function persistDecline(client: DaemonClient, policyVersion: string, migrating = false): Promise<ActivePingStatus> {
  const status = await client.activePing().update(migrating
    ? { enabled: false, unless_consent_granted: true }
    : { enabled: false });
  if (!(migrating && status.consent === "granted") && (status.enabled || status.active_ping === true)) {
    throw new Error("Active-install count is still on");
  }
  rememberDecline(policyVersion);
  publishSettings(client, status);
  return status;
}

function trackDecline(client: DaemonClient, pending: Promise<ActivePingStatus>): Promise<ActivePingStatus> {
  const tracked = pending.finally(() => pendingDeclines.delete(client));
  pendingDeclines.set(client, tracked);
  return tracked;
}

export function declineActivePingNotice(client: DaemonClient, policyVersion: string): Promise<ActivePingStatus> {
  const save = pendingCountSaves.get(client);
  return pendingDeclines.get(client) ?? trackDecline(client, save
    ? save.catch(() => undefined).then(() => persistDecline(client, policyVersion))
    : persistDecline(client, policyVersion));
}

export function migrateActivePingDecline(client: DaemonClient): Promise<ActivePingStatus> | undefined {
  const legacy = globalThis.localStorage?.getItem(LEGACY_DECLINE);
  const pending = (legacy ? pendingCountSaves.get(client) : undefined) ?? pendingDeclines.get(client);
  if (pending) return pending;
  if (!legacy) return undefined;
  return trackDecline(client, client.activePing().read().then((status) => {
    // An explicit turn-on grants consent even in a region that defaults to on.
    if (status.consent === "granted") {
      rememberDecline(legacy);
      return status;
    }
    if (status.supports_legacy_decline !== true) throw new ActivePingDeclineUpgradeRequired();
    return persistDecline(client, legacy, true);
  }, (cause: unknown) => {
    throw new ActivePingDeclineReadError("Could not load the active-install count setting", { cause });
  }));
}

export function saveActivePingSettings(
  client: DaemonClient, update: ActivePingSettings, notice?: { policyVersion: string; shown?: true },
): Promise<ActivePingStatus> {
  // Let an explicit Settings change take effect after any in-flight decline.
  const changesCount = "enabled" in update;
  const migration = pendingDeclines.get(client) ?? pendingCountSaves.get(client) ?? migrateActivePingDecline(client);
  // Reports started after this save may themselves wait for the save.
  const opening = reports.get(client)?.get("opened");
  const save = async () => {
    if (changesCount || update.usage_stats === false) await migration?.catch(() => undefined);
    else await migration;
    const turnOn = changesCount && update.enabled;
    const legacy = changesCount ? localStorage.getItem(LEGACY_DECLINE) : null;
    const acknowledgedPolicy = turnOn && notice && (notice.shown || legacy === notice.policyVersion
      || hasSavedActivePingDecline(notice.policyVersion)) ? notice.policyVersion : undefined;
    if (acknowledgedPolicy) await opening;
    const status = await client.activePing().update(acknowledgedPolicy
      ? { enabled: true, notice_seen: true, policy_version: acknowledgedPolicy }
      : update);
    if (legacy && (turnOn ? status.consent === "granted" : !status.enabled && status.active_ping !== true)) {
      rememberDecline(legacy);
    }
    publishSettings(client, status);
    if (turnOn && (status.consent_required || acknowledgedPolicy)
      && status.notice_seen && status.enabled && !needsCountConsent(status)) {
      void sendActivePingAfterConsent(client);
    }
    return status;
  };
  if (!changesCount) return save();
  const pending = save().finally(() => {
    if (pendingCountSaves.get(client) === pending) pendingCountSaves.delete(client);
  });
  pendingCountSaves.set(client, pending);
  return pending;
}
export type FunnelStep = "opened" | "sign_in_shown" | "signed_in" | "first_session";
type ActivePingBody = ActivePingUpdate | { surface: "app"; version: string; privacy_only?: true } | { step: FunnelStep };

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
    funnel: (step: FunnelStep) => post<{ recorded: boolean }>("/active-ping/funnel", { step }),
  };
}

// The daemon owns the persisted claims and checks whether collection is allowed.
// Coalesce duplicate in-flight reports (including React's effect replay).
const reports = new WeakMap<DaemonClient, Map<FunnelStep, Promise<void>>>();

function afterDeclineMigration<T>(client: DaemonClient, send: () => Promise<T>): Promise<T> {
  // The region can now default to on. Let the engine keep the old choice
  // before the app starts reporting activity, including its launch.
  const pending = migrateActivePingDecline(client);
  return pending ? pending.then(send) : send();
}

export function reportFunnelStep(client: DaemonClient, step: FunnelStep): Promise<void> {
  let steps = reports.get(client);
  if (!steps) {
    steps = new Map();
    reports.set(client, steps);
  }
  const pending = steps.get(step);
  if (pending) return pending;
  const report = afterDeclineMigration(client, () => client.activePing().funnel(step))
    .then(() => undefined, () => undefined).finally(() => steps.delete(step));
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
  const send = afterDeclineMigration(client, () => client.activePing().sendPrivacy()).then(() => undefined, () => {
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
  return use.send ??= afterDeclineMigration(client, () => client.activePing().send()).then(() => undefined, () => {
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
