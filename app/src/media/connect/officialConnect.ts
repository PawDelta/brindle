import { useEffect, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { openExternal } from "../../api/open";
import type { MediaAccount, Platform } from "../types";

export interface OfficialAccount {
  account_id: string;
  platform: Platform;
  handle: string;
  status: "connected" | "paused" | "needs_reconnect";
}

const CALLBACK = "brindle://media/connect";
const STATE = /^[A-Za-z0-9_-]{43,128}$/;
// Bluesky adds a 64-character issuer hash and a separator before the network code.
const CODE = /^[A-Za-z0-9._~+/=-]{1,2113}$/;

type ConnectProblem = "connect_forbidden" | "account_limit" | "connect_conflict" | "tokens_unavailable";
type Phase = "idle" | "starting" | "waiting" | "finishing" | "connected" | "cancelled" | "expired" | "refused" | "unavailable" | "signed-out" | "failed" | ConnectProblem;
type Attempt = { client: DaemonClient; target: ConnectTarget; finishing?: boolean; grant?: { state: string; session: string; expires: number } };
export type ConnectTarget = { view: "accounts" | "setup"; accountId: string; platform: Platform };
export type ConnectSnapshot = { phase: Phase; revision: number; sessionRevision: number; target?: ConnectTarget; account?: OfficialAccount;
  /* Every account a login connected, with the revision it connected at: a list read since then has it already. */
  confirmed: { account: OfficialAccount; revision: number }[] };

export function accountIdentity(platform: Platform, handle: string) {
  return `${platform}:${handle.replace(/^@/, "").toLowerCase()}`;
}

export function connectedLoginAccount(accounts: Pick<MediaAccount, "id" | "platform" | "handle">[], account?: OfficialAccount) {
  if (!account) return undefined;
  const identity = accountIdentity(account.platform, account.handle);
  return accounts.find((a) => a.id === account.account_id)
    ?? accounts.find((a) => accountIdentity(a.platform, a.handle) === identity);
}

// One browser flow per app. Pending credentials stay here, outside React state and storage.
let pending: Attempt | undefined;
// Logins still open in the browser when the person moved on to another account. Each can still finish.
let earlier: Attempt[] = [];
let snapshot: ConnectSnapshot = { phase: "idle", revision: 0, sessionRevision: 0, confirmed: [] };
const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function show(phase: Phase, changes: Partial<Pick<ConnectSnapshot, "target" | "account" | "sessionRevision" | "confirmed">> = {}) {
  snapshot = { ...snapshot, ...changes, phase };
  for (const listener of listeners) listener();
}

function end(attempt: Attempt, phase: Phase, account?: OfficialAccount) {
  if (pending !== attempt) return;
  pending = undefined;
  show(phase, { account });
}

/* Ends an attempt wherever it is. One the person moved on from leaves the login on screen as it is. */
function settle(attempt: Attempt, phase: Phase, account?: OfficialAccount) {
  if (pending !== attempt && !earlier.includes(attempt)) return;
  if (attempt.finishing) {
    // The server may have saved the account even when its answer was lost, so the lists are read again either way.
    const revision = snapshot.revision + 1;
    const confirmed = account ? [...snapshot.confirmed.filter((c) => c.account.account_id !== account.account_id), { account, revision }] : snapshot.confirmed;
    snapshot = { ...snapshot, revision, confirmed };
  }
  if (pending === attempt) return end(attempt, phase, account);
  earlier = earlier.filter((a) => a !== attempt);
  if (pending) show(snapshot.phase);
  else show(phase, { target: attempt.target, account });
}

/* A list asked for at `revision` has answered: from here on it says what is connected, on every later visit too, so
   a finished login it no longer holds as connected leaves the screen. */
export function officialAccountsListed(revision: number, accounts: OfficialAccount[]) {
  const confirmed = snapshot.confirmed.filter((c) => c.revision > revision);
  const id = snapshot.phase === "connected" ? snapshot.account?.account_id : undefined;
  const ended = id !== undefined && !confirmed.some((c) => c.account.account_id === id)
    && !accounts.some((a) => a.account_id === id && a.status === "connected");
  if (ended) show("idle", { target: undefined, account: undefined, confirmed });
  else if (confirmed.length !== snapshot.confirmed.length) show(snapshot.phase, { confirmed });
}

function expired() {
  if (!pending?.grant || snapshot.phase !== "waiting" || Date.now() < pending.grant.expires) return false;
  end(pending, "expired");
  return true;
}

function failure(error: unknown): Phase {
  if (error instanceof DaemonError) {
    if (error.status === 404 && error.code === "platform_unavailable") return "unavailable";
    if (error.code === "signed_out") return "signed-out";
    if (error.code === "invalid_state") return "expired";
    if (error.code === "connect_failed") return "refused";
    if (error.code === "connect_forbidden" || error.code === "account_limit" || error.code === "connect_conflict" || error.code === "tokens_unavailable") return error.code;
  }
  return "failed";
}

export async function startOfficialConnect(client: DaemonClient, target: ConnectTarget) {
  expired();
  // One login per account: asking again for one still open brings it back instead of opening a second page.
  const same = (a: Attempt) => a.target.accountId === target.accountId && a.target.platform === target.platform;
  if (pending && same(pending)) {
    pending.target = target;
    return show(snapshot.phase, { target });
  }
  if (pending && snapshot.phase !== "waiting") return;
  const live = earlier.filter((a) => a.finishing || Date.now() < (a.grant?.expires ?? 0));
  const open = live.find(same);
  earlier = [...live.filter((a) => a !== open), ...(pending ? [pending] : [])];
  if (open) {
    open.target = target;
    pending = open;
    return show(open.finishing ? "finishing" : "waiting", { target, account: undefined });
  }
  const attempt: Attempt = { client, target };
  pending = attempt;
  show("starting", { target, account: undefined });
  try {
    const grant = await client.startMediaConnect(target.platform);
    if (pending !== attempt) return;
    const url = new URL(grant.authorize_url);
    const expires = grant.expires_at * 1000;
    if (url.protocol !== "https:" || url.username || url.password || typeof grant.state !== "string" || !STATE.test(grant.state) || !Number.isFinite(expires)) {
      end(attempt, "failed");
      return;
    }
    attempt.grant = { state: grant.state, expires, session: grant.session };
    show("waiting");
    if (!expired()) await openExternal(url.href);
  } catch (error) {
    if (!attempt.finishing) settle(attempt, failure(error));
  }
}

export function cancelOfficialConnect() {
  if (pending && snapshot.phase === "waiting") end(pending, "cancelled");
}

export function officialConnectSessionChanged() {
  pending = undefined;
  earlier = [];
  show("idle", { target: undefined, account: undefined, confirmed: [], sessionRevision: snapshot.sessionRevision + 1 });
}

export function handleMediaConnectLink(raw: string): boolean {
  if (raw !== CALLBACK && !raw.startsWith(`${CALLBACK}?`)) return false;
  if (raw.includes("#")) return true;
  expired();
  const query = new URLSearchParams(raw.slice(CALLBACK.length + 1));
  const states = query.getAll("state");
  const attempt = [pending, ...earlier].find((a) => states.length === 1 && a?.grant?.state === states[0]);
  if (!attempt?.grant || attempt.finishing || Date.now() >= attempt.grant.expires) return true;
  const { state, session } = attempt.grant;
  const codes = query.getAll("code");
  const errors = query.getAll("error");
  if (codes.length === 0 && errors.length === 1 && errors[0]) {
    settle(attempt, errors[0] === "access_denied" ? "cancelled" : "refused");
  } else if (errors.length === 0 && codes.length === 1 && CODE.test(codes[0])) {
    attempt.finishing = true;
    if (attempt === pending) show("finishing");
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    void attempt.client.finishMediaConnect({ state, session, code: codes[0], timezone }).then(
      ({ account }) => account.status === "connected" ? settle(attempt, "connected", account) : settle(attempt, "failed"),
      (error: unknown) => settle(attempt, failure(error)),
    );
  }
  return true;
}

export function useOfficialConnect() {
  useEffect(() => {
    window.addEventListener("focus", expired);
    return () => window.removeEventListener("focus", expired);
  }, []);
  return useSyncExternalStore(subscribe, () => snapshot);
}
