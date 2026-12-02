import type { DaemonClient } from "./client";

export interface ActivePingStatus {
  notice_seen: boolean;
  enabled: boolean;
  /* Turned off by DO_NOT_TRACK or BRINDLE_NO_ACTIVE_PING, kept until `brindle privacy on`. */
  environment_opt_out?: boolean;
  policy_url: string;
  policy_version: string;
}

/* notice_seen goes with the policy_version of the notice actually shown: the
   daemon refuses (409) one that isn't its current policy. */
type ActivePingUpdate = { notice_seen: true; policy_version: string } | { enabled: boolean };

export function activePing(
  get: (path: string) => Promise<ActivePingStatus>,
  post: <T>(path: string, body?: ActivePingUpdate) => Promise<T>,
) {
  return {
    read: () => get("/active-ping"),
    /* The daemon's status after the change, which can differ from what was asked (an opt-out it keeps). */
    update: (body: ActivePingUpdate) => post<ActivePingStatus>("/active-ping", body),
    send: () => post<unknown>("/active-ping/send"),
  };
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
  // Let the daemon check the prior notice state for this launch's send.
  await launches.get(client);
  const ping = client.activePing();
  await ping.update({ notice_seen: true, policy_version: policyVersion });
  await ping.send();
}
