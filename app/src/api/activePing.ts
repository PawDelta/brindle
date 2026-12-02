import { version } from "../../package.json";
import type { DaemonClient } from "./client";

export interface ActivePingStatus {
  notice_seen: boolean;
  enabled: boolean;
  usage_stats: boolean;
  /* A remembered opt-out, cleared by explicitly turning the count on. */
  environment_opt_out?: boolean;
  policy_url: string;
  policy_version: string;
}

/* notice_seen goes with the policy_version of the notice actually shown: the
   daemon refuses (409) one that isn't its current policy. */
type ActivePingUpdate = { notice_seen: true; policy_version: string } | { active_ping: boolean } | { usage_stats: boolean };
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

/* Record the notice for `policyVersion`, the policy it showed, then send.
   Rejects with the daemon's 409 when that is no longer the current policy. */
export async function recordActivePingNotice(client: DaemonClient, policyVersion: string): Promise<void> {
  await reports.get(client)?.get("opened");
  // Let the daemon check the prior notice state for this launch's send.
  await launches.get(client);
  const ping = client.activePing();
  await ping.update({ notice_seen: true, policy_version: policyVersion });
  await ping.send();
}
