/* Staff-only debug logging (owner decision), the app's side. The daemon's
   GET /v1/debug says whether the account is staff and whether logging is
   on; Settings shows its one toggle to staff only (PUT /v1/debug). While it
   is on, the app's own events (a pane view that couldn't open or attach)
   go to POST /v1/debug/log, uploaded to brindle with the engine's.
   The event stream carries changes to the daemon's recording gate.
   logDebug is fire-and-forget: it never throws, never waits, and does
   nothing while logging is off or before the app knows. */

import { getVersion } from "@tauri-apps/api/app";
import { isTauri } from "@tauri-apps/api/core";
import { version } from "../../package.json";
import type { DaemonClient, DebugLevel, DebugState } from "./client";

let sink: DaemonClient | null = null;
let enabled = false;
let hasStreamState = false;
let awaitingStreamOff = false;
let appVersion: string | undefined = isTauri() ? undefined : version;

/* GET /debug still supplies the state for older daemons. */
export function debugState(client: DaemonClient, state: DebugState): void {
  if (hasStreamState) return;
  sink = client;
  enabled = state.staff && state.enabled;
}

export function debugRecording(client: DaemonClient, recording: boolean): void {
  hasStreamState = true;
  sink = client;
  enabled = recording;
  if (!recording) awaitingStreamOff = false;
}

export async function setDebugLogging(client: DaemonClient, on: boolean): Promise<DebugState> {
  const previousAwaitingStreamOff = awaitingStreamOff;
  // Stop immediately, including while a snapshot taken before the PUT is in flight.
  if (!on) awaitingStreamOff = true;
  try {
    const state = await client.setDebug(on);
    // Once the stream has confirmed off, it may already have reported a newer state.
    if (on || awaitingStreamOff) {
      awaitingStreamOff = !on;
      sink = client;
      enabled = state.staff && state.enabled;
    }
    return state;
  } catch (error) {
    if (!on && awaitingStreamOff) awaitingStreamOff = previousAwaitingStreamOff;
    throw error;
  }
}

/* Asks the daemon once whether logging is on; one without the route, or not answering, leaves it off. */
export function watchDebug(client: DaemonClient): void {
  const versionReady = isTauri() ? getVersion().catch(() => undefined) : Promise.resolve(version);
  void versionReady.then((value) => {
    appVersion = value;
    return client.debug(value);
  }).then((state) => {
    // Settings may have received a newer answer while the startup request was in flight.
    if (sink === null) debugState(client, state);
  }, () => {});
}

export function logDebug(source: string, level: DebugLevel, message: string, detail?: Record<string, unknown>): void {
  if (!sink || !enabled || awaitingStreamOff) return;
  try {
    void sink.debugLog({ source, level, message, detail, app_version: appVersion }).catch(() => {});
  } catch {
    // Never the caller's problem.
  }
}
