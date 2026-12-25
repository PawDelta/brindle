import { useEffect, useRef, useState } from "react";
import { needsCountConsent, saveActivePingSettings, subscribeToActivePingSettings, type ActivePingStatus } from "../../api/activePing";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { OpenUrl } from "../../api/open";
import { PrivacyPolicyLink } from "../../components/PrivacyPolicyLink";
import { button, card, h2 } from "../../components/ui";
import { privacyPolicy } from "../../content/privacyPolicy";

const offReasons: Readonly<Record<string, string>> = {
  ci: "Continuous integration (CI) blocks sending.",
  environment_opt_out: "Sending is paused by an opt-out brindle detected or remembered from your environment or air-gap settings.",
  airgap: "Sending is paused by air-gap mode.",
  login_shell_unread: "Sending is paused because brindle couldn’t read your login shell profile.",
  repo_airgap: "Sending is paused by air-gap mode in a repository known to brindle.",
  repo_unreachable: "Sending is paused because a repository known to brindle isn’t answering (for example, on a network drive).",
  repo_unreadable: "Sending is paused because brindle couldn’t read the settings of a repository it knows, so whether air-gap mode is on there is unknown.",
  repo_config: "Sending is paused by repository settings.",
  unreadable: "Sending is paused because brindle couldn’t verify the settings.",
};

const serviceOnlyReasons = new Set(["login_shell_unread", "repo_airgap", "repo_unreachable", "repo_unreadable"]);

/* Why a waiting forget request can't be sent from the background service
   (active_ping.FORGET_BLOCKS), and what sends it. */
const forgetBlocks: Readonly<Record<string, string>> = {
  ci: "The forget request is waiting because this is a continuous integration (CI) job.",
  airgap: "The forget request is waiting because air-gap mode is on. It is sent once air-gap mode is off.",
  repo_unreadable: "The forget request is waiting because a repository brindle knows didn’t answer or its settings couldn’t be read, so whether air-gap mode is on there is unknown.",
  unreadable: "The forget request is waiting because brindle couldn’t read its settings, so whether air-gap mode is on is unknown.",
  login_profile_unread: "The forget request is waiting because brindle couldn’t read your login profile.",
  login_profile_off: "The forget request is waiting because reading your login profile is turned off, so a proxy it may set is unknown.",
};
const forgetInTerminal = new Set(["ci", "repo_unreadable", "login_profile_unread", "login_profile_off"]);

export function Privacy({ client, openUrl }: { client: DaemonClient; openUrl?: OpenUrl }) {
  const [status, setStatus] = useState<ActivePingStatus | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const generation = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    setStatus(null);
    setSaving(false);
    setError("");
    let settingsChanged = false;
    const unsubscribe = subscribeToActivePingSettings(client, (value) => {
      settingsChanged = true;
      setStatus(value);
      setError("");
    });
    void client.activePing().read().then(
      (value) => { if (generation.current === current && !settingsChanged) setStatus(value); },
      () => { if (generation.current === current && !settingsChanged) setError("Couldn’t load privacy settings."); },
    );
    return () => { ++generation.current; unsubscribe(); };
  }, [client]);

  async function save(update: { enabled: boolean } | { usage_stats: boolean }) {
    if (!status || saving) return;
    const current = generation.current;
    setSaving(true);
    setError("");
    try {
      const notice = !status.notice_seen && status.policy_version === privacyPolicy.version
        ? { policyVersion: status.policy_version }
        : undefined;
      await saveActivePingSettings(client, update, notice);
    } catch (cause) {
      if (generation.current === current) {
        setError(cause instanceof DaemonError
          && (cause.code === "privacy_wsl_terminal_required" || cause.code === "privacy_app_unverified")
          ? cause.message
          : "Couldn’t save privacy settings.");
      }
    } finally {
      if (generation.current === current) setSaving(false);
    }
  }

  const legacy = status?.consent_required === undefined;
  const optIn = status !== null && needsCountConsent(status);
  const countOn = !optIn && (status?.active_ping ?? status?.enabled ?? false);
  const usageStats = !optIn && (status?.usage_stats_setting ?? (status?.consent_required === false));
  const unknownCountSetting = legacy && status?.active_ping === undefined;
  const canTurnOnLegacy = status && !status.enabled && !status.off_reason && !status.environment_opt_out;

  return (
    <section id="privacy" aria-labelledby="privacy-title" className="flex flex-col gap-s1">
      <h2 id="privacy-title" className={h2}>Privacy</h2>
      {status && (
        <div className={`${card} flex flex-col gap-s1 px-s2 py-s2`}>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Active-install count</div>
              <p className="text-sm text-ink-3" id="active-ping-description">Shares a random install ID and basic app, system and sign-in details once a day, plus one-time steps such as your first session.</p>
              {unknownCountSetting && (
                <p id="active-ping-legacy" className="text-sm text-ink-3">This version of the background service can’t show your saved preference.</p>
              )}
              <p id="active-ping-status" role="status" className="text-sm text-ink-3"
                data-state={status.enabled ? "enabled" : countOn ? "blocked" : "off"}>
                {optIn && "Sending off until you turn on the active-install count."}
                {!optIn && !status.enabled && status.off_reason && (
                  <span data-state={status.off_reason}>{offReasons[status.off_reason] ?? "Sending is paused by the background service."}</span>
                )}
                {status.enabled && "Sending allowed."}
                {!optIn && !status.enabled && !status.off_reason && (countOn ? "Sending paused." : "Sending off.")}
                {!optIn && !status.enabled && status.off_reason && serviceOnlyReasons.has(status.off_reason) && (
                  <> The command line can still send under its own privacy checks. Turn off the active-install count to stop both.</>
                )}
              </p>
              {status.forget_pending && status.forget_blocked ? (
                <p role="status" className="text-sm text-ink-3" data-state="forget-blocked" data-reason={status.forget_blocked}>
                  {forgetBlocks[status.forget_blocked] ?? "The forget request is waiting."}
                  {forgetInTerminal.has(status.forget_blocked) && (
                    <> Run <code>brindle privacy forget</code> in a terminal to send it.</>
                  )}
                </p>
              ) : status.forget_pending && (
                <p role="status" className="text-sm text-ink-3" data-state="forget-pending">A request to forget a previous install ID is pending.</p>
              )}
            </div>
            {unknownCountSetting ? (
              <div className="flex shrink-0 flex-col gap-s1">
                {canTurnOnLegacy && (
                  <button type="button" aria-describedby="active-ping-description active-ping-status active-ping-legacy"
                    disabled={saving} className={button} onClick={() => void save({ enabled: true })}>
                    Turn on active-install count
                  </button>
                )}
                <button type="button" aria-describedby="active-ping-description active-ping-status active-ping-legacy"
                  disabled={saving} className={button} onClick={() => void save({ enabled: false })}>
                  Turn off active-install count
                </button>
              </div>
            ) : (
              <button type="button" role="switch" aria-label="Active-install count"
                aria-describedby="active-ping-description active-ping-status"
                aria-checked={countOn} disabled={saving} className={button} onClick={() => void save({ enabled: !countOn })}>
                {countOn ? "On" : "Off"}
              </button>
            )}
          </div>
          {!legacy && <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Share usage counts</div>
              <p className="text-sm text-ink-3" id="usage-counts-description">Shares daily counts of sessions started, workers started, reviews run, branches merged, plans proposed and milestone checks run. Turning off the active-install count also stops usage reporting.</p>
            </div>
            <button type="button" role="switch" aria-label="Share usage counts" aria-describedby="usage-counts-description active-ping-status"
              aria-checked={usageStats} disabled={saving || optIn} className={button}
              onClick={() => void save({ usage_stats: !usageStats })}>
              {usageStats ? "On" : "Off"}
            </button>
          </div>}
        </div>
      )}
      {!status && !error && <p className="text-sm text-ink-3">Loading…</p>}
      {error && <p role="alert" className="text-sm text-fail">{error}</p>}
      <p className="text-sm"><PrivacyPolicyLink openUrl={openUrl}>Privacy policy</PrivacyPolicyLink> <span className="text-ink-3">getbrindle.io/privacy</span></p>
    </section>
  );
}
