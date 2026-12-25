import { PlatformMark, quiet } from "../parts";
import { PLATFORM_NAMES } from "../types";
import { cancelOfficialConnect, type ConnectSnapshot } from "./officialConnect";

export function ConnectStatus({ login, compact, inline, handle }: { login: ConnectSnapshot; compact?: boolean; inline?: boolean; handle?: string }) {
  const { phase, target } = login;
  if (phase === "idle" || !target) return null;
  const network = PLATFORM_NAMES[target.platform];
  const copy = {
    starting: `Opening ${network}'s login page…`,
    "signing-in": "Signing you in to Encore…",
    "saving-session": "Signing you in to Encore…",
    waiting: inline ? "Waiting for your browser" : `Finish logging in on ${network}'s page in your browser.`,
    finishing: `Confirming your ${network} login…`,
    connected: `${network} is connected.`,
    cancelled: `${network} login cancelled.`,
    expired: `${network} login expired. Connect again.`,
    refused: `${network} refused the login.`,
    unavailable: `${network} can't be connected yet.`,
    "signed-out": "Encore couldn't confirm your server sign-in. Connect again.",
    "sign-in-failed": "Couldn't sign you in to Encore.",
    connect_forbidden: `An owner or admin must connect ${network}.`,
    account_limit: `Your team has reached its account limit for connecting ${network}.`,
    connect_conflict: `The ${network} account changed or your team reached its account limit.`,
    tokens_unavailable: `Encore can't store your ${network} login right now.`,
    failed: `Couldn't confirm your ${network} login.`,
  };
  const canCancel = phase === "signing-in" || phase === "waiting";
  const alert = !canCancel && !["starting", "saving-session", "finishing", "connected", "cancelled"].includes(phase);
  const layout = inline ? "max-w-max flex-[1_1_130px] text-[13px]"
    : compact ? "flex-1 bg-surface-2 px-2 py-1 text-xs leading-4"
    : "basis-full bg-surface-2 px-s2 py-2 text-sm";
  return (
    <div className={`flex min-w-0 items-center gap-s1 rounded-xl text-ink-2 ${layout}`}>
      {!compact && !inline && <PlatformMark platform={target.platform} />}
      <div className="min-w-0 flex-1">
        {handle && <span className="block wrap-anywhere font-medium text-ink">{handle}</span>}
        <p role={alert ? "alert" : "status"} data-connect-state={phase}>{login.message ?? copy[phase]}</p>
      </div>
      {canCancel && <button type="button" className={`${quiet} shrink-0`} onClick={cancelOfficialConnect}>Cancel</button>}
    </div>
  );
}
