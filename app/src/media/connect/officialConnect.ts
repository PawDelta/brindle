import { useEffect, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { openExternal } from "../../api/open";
import { mediaStoreChanging, waitForMediaStoreChange } from "../enabled";
import { mediaSessionRevision, signInToMediaServer, subscribeMediaSession } from "../serverSignIn";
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
type Phase = "idle" | "starting" | "signing-in" | "saving-session" | "waiting" | "finishing" | "connected" | "cancelled" | "expired" | "refused" | "unavailable" | "signed-out" | "sign-in-failed" | "failed" | ConnectProblem;
type Grant = { state: string; session: string; expires: number; revision: number };
type Attempt = {
  client: DaemonClient;
  target: ConnectTarget;
  signIn?: AbortController;
  leftView?: boolean;
  finishing?: boolean;
  grant?: Grant;
};
export type ConnectTarget = { view: "accounts" | "setup"; accountId: string; platform: Platform; visit?: number };
export type ConnectSnapshot = { phase: Phase; revision: number; target?: ConnectTarget; account?: OfficialAccount; message?: string;
  /* Every account a login connected, with the revision it connected at: a list read since then has it already. */
  confirmed: { account: OfficialAccount; revision: number }[] };

export function accountIdentity(platform: Platform, handle: string) {
  return `${platform}:${handle.replace(/^@/, "").toLowerCase()}`;
}

/* The row of the account a login connected: by the server's id alone, as two accounts can share a handle. */
export function connectedLoginAccount<A extends Pick<MediaAccount, "id" | "serverId">>(accounts: A[], account?: OfficialAccount) {
  return account && (accounts.find((a) => a.serverId === account.account_id)
    ?? accounts.find((a) => a.serverId == null && a.id === account.account_id));
}

// One browser flow per app. Pending credentials stay here, outside React state and storage.
let pending: Attempt | undefined;
// Logins still open in the browser when the person moved on to another account. Each can still finish.
let earlier: Attempt[] = [];
let snapshot: ConnectSnapshot = { phase: "idle", revision: 0, confirmed: [] };
const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function show(phase: Phase, changes: Partial<Omit<ConnectSnapshot, "phase">> = {}) {
  snapshot = { ...snapshot, ...changes, phase };
  for (const listener of listeners) listener();
}

function end(attempt: Attempt, phase: Phase, account?: OfficialAccount, message?: string) {
  if (pending !== attempt) return;
  pending = undefined;
  show(phase, { account, message });
}

/* Ends an attempt wherever it is. One the person moved on from only updates the account lists:
   what the screen says about the newer login, waiting or finished, stays. */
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
  show(snapshot.phase);
}

/* A list asked for at `revision` has answered: from here on it says what is connected, on every later visit too. */
export function officialAccountsListed(revision: number) {
  const confirmed = snapshot.confirmed.filter((c) => c.revision > revision);
  if (confirmed.length !== snapshot.confirmed.length) show(snapshot.phase, { confirmed });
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
  const same = (a: Attempt) => a.client === client && a.target.accountId === target.accountId && a.target.platform === target.platform;
  if (pending?.signIn?.signal.aborted) return;
  if (pending && same(pending)) {
    pending.target = target;
    pending.leftView = false;
    return show(snapshot.phase, { target });
  }
  if (pending && snapshot.phase !== "waiting") return;
  const live = earlier.filter((a) => a.finishing || Date.now() < (a.grant?.expires ?? 0));
  const open = live.find(same);
  earlier = [...live.filter((a) => a !== open), ...(pending ? [pending] : [])];
  if (open) {
    open.target = target;
    open.leftView = false;
    pending = open;
    return show(open.finishing ? "finishing" : "waiting", { target, account: undefined, message: undefined });
  }
  const attempt: Attempt = { client, target };
  pending = attempt;
  show("starting", { target, account: undefined, message: undefined });
  await openNetwork(attempt);
}

async function openNetwork(attempt: Attempt) {
  const { client, target } = attempt;
  const revision = mediaSessionRevision(client);
  try {
    const grant = await client.startMediaConnect(target.platform);
    if (pending !== attempt) return;
    const url = new URL(grant.authorize_url);
    const expires = grant.expires_at * 1000;
    if (url.protocol !== "https:" || url.username || url.password || typeof grant.state !== "string" || !STATE.test(grant.state) || !Number.isFinite(expires)) {
      end(attempt, "failed");
      return;
    }
    attempt.grant = { state: grant.state, expires, session: grant.session, revision };
    show("waiting");
    if (!expired()) await openExternal(url.href);
  } catch (error) {
    if (!attempt.finishing) await networkFailed(attempt, error);
  }
}

async function networkFailed(attempt: Attempt, error: unknown) {
  const phase = failure(error);
  if (phase !== "signed-out" || pending !== attempt || attempt.signIn || attempt.leftView) {
    settle(attempt, phase);
    return;
  }

  const signIn = new AbortController();
  attempt.signIn = signIn;
  attempt.grant = undefined;
  attempt.finishing = false;
  show("signing-in");
  try {
    const { session, switchState } = await signInToMediaServer(attempt.client, signIn.signal, {
      onExchange: () => show("saving-session"),
    });
    if (pending !== attempt || signIn.signal.aborted) return;
    if (switchState === "off") {
      end(attempt, "cancelled");
      return;
    }
    if (switchState === "failed") {
      // The app's switch notice remains visible even if Encore closes.
      end(attempt, "idle");
      return;
    }
    if (!session.connected || switchState !== "on") {
      end(attempt, "sign-in-failed");
      return;
    }
    show("starting");
    await openNetwork(attempt);
  } catch (failure) {
    if (!signIn.signal.aborted) {
      const message = failure instanceof DaemonError && failure.status !== 0 ? failure.message : undefined;
      end(attempt, "sign-in-failed", undefined, message);
    }
  } finally {
    if (signIn.signal.aborted) end(attempt, "cancelled");
  }
}

export function cancelOfficialConnect() {
  if (!pending) return;
  if (snapshot.phase === "signing-in") {
    pending.signIn?.abort();
    show("cancelled");
  } else if (snapshot.phase === "starting" || snapshot.phase === "waiting") {
    end(pending, "cancelled");
  }
}

export function enterOfficialConnectView(client: DaemonClient | undefined, view: ConnectTarget["view"], visit: number) {
  if (!pending?.leftView || pending.client !== client || pending.target.view !== view) return;
  pending.leftView = false;
  pending.target = { ...pending.target, visit };
  show(snapshot.phase, { target: pending.target });
}

export function leaveOfficialConnectView(client: DaemonClient | undefined, view: ConnectTarget["view"]) {
  if (!pending || pending.client !== client || pending.target.view !== view) return;
  // An already-open network login can still finish, but a late signed-out answer won't open a new browser page.
  pending.leftView = true;
  if (snapshot.phase === "starting" || snapshot.phase === "signing-in") cancelOfficialConnect();
  // The session exchange can finish after navigation, but it must not open the network page.
  if (snapshot.phase === "saving-session") pending.signIn?.abort();
}

export function resetOfficialConnect() {
  pending?.signIn?.abort();
  pending = undefined;
  earlier = [];
  show("idle", { target: undefined, account: undefined, message: undefined, confirmed: [] });
}

subscribeMediaSession((client, origin) => {
  if (origin && pending?.signIn?.signal === origin) {
    // This attempt can continue with the saved session. Its old grants and account confirmations cannot.
    earlier = [];
    show(snapshot.phase, { confirmed: [] });
  } else if (!pending || pending.client === client) {
    resetOfficialConnect();
  }
});

async function finishNetwork(attempt: Attempt, grant: Grant, code: string) {
  const { client } = attempt;
  while (mediaStoreChanging(client)) await waitForMediaStoreChange(client);
  if (pending !== attempt && !earlier.includes(attempt)) return;
  const { state, session, revision, expires } = grant;
  if (revision !== mediaSessionRevision(client) || Date.now() >= expires) {
    attempt.finishing = false;
    settle(attempt, "expired");
    return;
  }
  try {
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
    const { account } = await client.finishMediaConnect({ state, session, code, timezone });
    if (account.status === "connected") settle(attempt, "connected", account);
    else settle(attempt, "failed");
  } catch (error) {
    await networkFailed(attempt, error);
  }
}

export function handleMediaConnectLink(raw: string): boolean {
  if (raw !== CALLBACK && !raw.startsWith(`${CALLBACK}?`)) return false;
  if (raw.includes("#")) return true;
  expired();
  const query = new URLSearchParams(raw.slice(CALLBACK.length + 1));
  const states = query.getAll("state");
  const attempt = [pending, ...earlier].find((a) => states.length === 1 && a?.grant?.state === states[0]);
  if (!attempt?.grant || attempt.finishing || Date.now() >= attempt.grant.expires) return true;
  const codes = query.getAll("code");
  const errors = query.getAll("error");
  if (codes.length === 0 && errors.length === 1 && errors[0]) {
    settle(attempt, errors[0] === "access_denied" ? "cancelled" : "refused");
  } else if (errors.length === 0 && codes.length === 1 && CODE.test(codes[0])) {
    attempt.finishing = true;
    if (attempt === pending) show("finishing");
    void finishNetwork(attempt, attempt.grant, codes[0]);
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
