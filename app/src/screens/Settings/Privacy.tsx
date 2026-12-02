import { useEffect, useRef, useState } from "react";
import type { ActivePingStatus } from "../../api/activePing";
import type { DaemonClient } from "../../api/client";
import type { OpenUrl } from "../../api/open";
import { button, card, h2 } from "../../components/ui";
import { PrivacyPolicy } from "./PrivacyPolicy";

const offReasons: Readonly<Record<string, string>> = {
  ci: "Continuous integration (CI) blocks sending.",
  environment_opt_out: "Sending is paused by an opt-out brindle detected or remembered from your environment or air-gap settings.",
  airgap: "Sending is paused by air-gap mode.",
  login_shell_unread: "Sending is paused because brindle couldn’t read your login shell profile.",
  repo_airgap: "Sending is paused by air-gap mode in a repository known to brindle.",
  repo_unreachable: "Sending is paused because a repository known to brindle isn’t answering (for example, on a network drive).",
  repo_config: "Sending is paused by repository settings.",
  unreadable: "Sending is paused because brindle couldn’t verify the settings.",
};

const serviceOnlyReasons = new Set(["login_shell_unread", "repo_airgap", "repo_unreachable"]);

export function Privacy({ client, openUrl, policyOpenRequest }: { client: DaemonClient; openUrl?: OpenUrl; policyOpenRequest?: number }) {
  const [status, setStatus] = useState<ActivePingStatus | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const generation = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    setStatus(null);
    setSaving(false);
    setError("");
    void client.activePing().read().then(
      (value) => { if (generation.current === current) setStatus(value); },
      () => { if (generation.current === current) setError("Couldn’t load privacy settings."); },
    );
    return () => { ++generation.current; };
  }, [client]);

  async function save(update: { active_ping: boolean } | { usage_stats: boolean }) {
    if (!status || saving) return;
    const current = generation.current;
    setSaving(true);
    setError("");
    try {
      const saved = await client.activePing().update(update);
      if (generation.current === current) setStatus(saved);
    } catch {
      if (generation.current === current) setError("Couldn’t save privacy settings.");
    } finally {
      if (generation.current === current) setSaving(false);
    }
  }

  const usageStats = status?.usage_stats_setting ?? (status?.enabled ? status.usage_stats : undefined);

  return (
    <section id="privacy" aria-labelledby="privacy-title" className="flex flex-col gap-s1">
      <h2 id="privacy-title" className={h2}>Privacy</h2>
      {status && (
        <div className={`${card} flex flex-col gap-s1 px-s2 py-s2`}>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Active-install count</div>
              <p className="text-sm text-ink-3" id="active-ping-description">Shares a random install ID and basic app, system and sign-in details once a day, plus one-time steps such as your first session.</p>
              {status.active_ping === undefined && (
                <p id="active-ping-legacy" className="text-sm text-ink-3">This version of the background service can’t show your saved preference.</p>
              )}
              <p id="active-ping-status" role="status" className="text-sm text-ink-3"
                data-state={status.enabled ? "enabled" : status.active_ping ? "blocked" : "off"}>
                {!status.enabled && status.off_reason && (
                  <span data-state={status.off_reason}>{offReasons[status.off_reason] ?? "Sending is paused by the background service."}</span>
                )}
                {status.enabled && "Sending allowed."}
                {!status.enabled && !status.off_reason && (status.active_ping ? "Sending paused." : "Sending off.")}
                {!status.enabled && status.off_reason && serviceOnlyReasons.has(status.off_reason) && (
                  <> The command line can still send under its own privacy checks. Turn off the active-install count to stop both.</>
                )}
              </p>
              {status.forget_pending && (
                <p role="status" className="text-sm text-ink-3" data-state="forget-pending">A request to forget a previous install ID is pending.</p>
              )}
            </div>
            {status.active_ping === undefined ? (
              <button type="button" aria-describedby="active-ping-description active-ping-status active-ping-legacy"
                disabled={saving} className={button} onClick={() => void save({ active_ping: false })}>
                Turn off active-install count
              </button>
            ) : (
              <button type="button" role="switch" aria-label="Active-install count"
                aria-describedby="active-ping-description active-ping-status"
                aria-checked={status.active_ping} disabled={saving} className={button} onClick={() => void save({ active_ping: !status.active_ping })}>
                {status.active_ping ? "On" : "Off"}
              </button>
            )}
          </div>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Share usage counts</div>
              <p className="text-sm text-ink-3" id="usage-counts-description">Shares daily counts of sessions started, workers started, reviews run, branches merged, plans proposed and milestone checks run.</p>
            </div>
            {usageStats === undefined ? (
              <button type="button" aria-describedby="usage-counts-description" disabled={saving} className={button}
                onClick={() => void save({ usage_stats: false })}>
                Turn off usage counts
              </button>
            ) : (
              <button type="button" role="switch" aria-label="Share usage counts" aria-describedby="usage-counts-description active-ping-status"
                aria-checked={usageStats} disabled={saving} className={button}
                onClick={() => void save({ usage_stats: !usageStats })}>
                {usageStats ? "On" : "Off"}
              </button>
            )}
          </div>
        </div>
      )}
      {!status && !error && <p className="text-sm text-ink-3">Loading…</p>}
      {error && <p role="alert" className="text-sm text-sap">{error}</p>}
      <PrivacyPolicy key={policyOpenRequest ?? "default"} initiallyOpen={policyOpenRequest !== undefined} openUrl={openUrl} />
    </section>
  );
}
