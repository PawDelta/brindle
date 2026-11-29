import type { DaemonClient } from "./client";

export interface ActivePingStatus {
  notice_seen: boolean;
  enabled: boolean;
  policy_url: string;
  policy_version: string;
}

type ActivePingUpdate = { notice_seen?: true; enabled?: boolean };

export function activePing(
  get: (path: string) => Promise<ActivePingStatus>,
  post: (path: string, body?: ActivePingUpdate) => Promise<unknown>,
) {
  return {
    read: () => get("/active-ping"),
    update: (body: ActivePingUpdate) => post("/active-ping", body),
    send: () => post("/active-ping/send"),
  };
}

// Strict Mode can replay the startup effect. Share the request with the notice.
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

export async function recordActivePingNotice(client: DaemonClient): Promise<void> {
  // Let the daemon check the prior notice state for this launch's send.
  await launches.get(client);
  await client.activePing().update({ notice_seen: true });
}
