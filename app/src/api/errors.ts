/* A server's refusal, as the app's screens read it: the engine's (or the Library's) error code and
   HTTP status. Its own module, so a screen that only reads errors (the doc reader, readerClient.ts)
   loads without the daemon's client; api/client.ts re-exports it. */

import type { PreflightDTO, SessionConflict } from "./client";
import type { PlanOwnershipDTO } from "./schema";

/* The daemon's reads were all taken for as long as this request could wait (a 503 "busy": its read
   lane, routes_read.LocalReadLane, or its heavy read lane). Nothing is wrong: the reader keeps what it
   showed and says nothing, and reads again once the events stream says its lane has room
   (a "reads_free" resnapshot naming it: store.ts, BusyReads). */
export function isBusy(e: unknown): boolean {
  return e instanceof DaemonError && e.status === 503 && e.code === "busy";
}

/* The lane (kind of read: "one", "render", "list") a busy answer waits on; "" when it names none
   (any lane freeing will do); null when `e` isn't busy. */
export function busyLane(e: unknown): string | null {
  return isBusy(e) ? ((e as DaemonError).lane ?? "") : null;
}

export class DaemonError extends Error {
  refusedChanges?: { client_id: string; tail: string; rev: number }[];
  unconfirmedChanges?: DaemonError["refusedChanges"];
  /* The engine's ServiceError code ("not_found", "conflict", ...), "unreachable"
     when no response came back, or "http" for a response without an error body. */
  readonly code: string;
  readonly status: number;
  /* The transport confirmed that it failed before sending the request. */
  requestNotSent?: boolean;
  /* Set on a 409 that lists choices instead of an error (code "conflict"). */
  readonly conflict?: SessionConflict;
  /* Set on a 409 "preflight": what the provider needs before it can be launched. */
  readonly preflight?: PreflightDTO;
  /* Set on a 409 "not_ready": what keeps the session from a PR (session_review.NotReady). */
  readonly reasons?: string[];
  /* Set on a 409 "preflight" of POST /demo: the practice repo kept for that launch. */
  repo?: string;
  /* Set on a 503 "busy" from the read lane: the kind of read it waits to free (busyLane). */
  lane?: string;
  /* Set on a plan ownership refusal (taken, claimed, awaiting_owner_sync): who has the plan. */
  holder?: { id: string; name: string | null };
  /* Set on a plan ownership 409 "unpushed": the split workers whose merge is only on this machine's session branch. */
  workers?: string[];
  /* Set on a plan ownership 409 "release_running" whose earlier release or assign can't be told to have
     ended: its record's token, which a press sends back (`take_over`) to take that record over. */
  takeOver?: string;
  /* Set on a Library refusal that a sign-in may lift (signed out, or one to renew): it says nothing of the document. */
  signIn?: boolean;
  /* Set on a plan ownership 409 "conflict" whose request named an owner who no longer has the plan: its block now. */
  ownership?: PlanOwnershipDTO;
  /* Set on a Team chat 409 "conflict" (a rename or links that lost to another member's change): the
     conversation as it is now, a ChatConvDTO (routes_chat._change). */
  conversation?: Record<string, unknown>;
  /* Set on a Team chat 409 "tag_taken" (s3): a tag the session can have instead. */
  suggest?: string;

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

/* Refuses a comparison baseline that isn't a revision number, as the daemon does (routes_visuals._against).
   Only `undefined` means none was named: a null is refused, not read as the default comparison. */
export function checkBaseline(against: unknown): void {
  if (against !== undefined && !(Number.isSafeInteger(against) && (against as number) > 0)) {
    throw new DaemonError("invalid", "Choose an earlier revision to compare with.", 400);
  }
}
