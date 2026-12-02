/* A server's refusal, as the app's screens read it: the engine's (or the Library's) error code and
   HTTP status. Its own module, so a screen that only reads errors (the doc reader, readerClient.ts)
   loads without the daemon's client; api/client.ts re-exports it. */

import type { PreflightDTO, SessionConflict } from "./client";

export class DaemonError extends Error {
  refusedChanges?: { client_id: string; tail: string; rev: number }[];
  unconfirmedChanges?: DaemonError["refusedChanges"];
  /* The engine's ServiceError code ("not_found", "conflict", ...), "unreachable"
     when no response came back, or "http" for a response without an error body. */
  readonly code: string;
  readonly status: number;
  /* Set on a 409 that lists choices instead of an error (code "conflict"). */
  readonly conflict?: SessionConflict;
  /* Set on a 409 "preflight": what the provider needs before it can be launched. */
  readonly preflight?: PreflightDTO;
  /* Set on a 409 "not_ready": what keeps the session from a PR (session_review.NotReady). */
  readonly reasons?: string[];
  /* Set on a 409 "preflight" of POST /demo: the practice repo kept for that launch. */
  repo?: string;

  constructor(code: string, message: string, status: number, conflict?: SessionConflict, preflight?: PreflightDTO, reasons?: string[]) {
    super(message);
    this.name = "DaemonError";
    this.code = code;
    this.status = status;
    this.conflict = conflict;
    this.preflight = preflight;
    this.reasons = reasons;
  }
}
