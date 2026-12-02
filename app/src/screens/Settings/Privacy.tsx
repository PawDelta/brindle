import { useEffect, useRef, useState } from "react";
import type { ActivePingStatus } from "../../api/activePing";
import type { DaemonClient } from "../../api/client";
import type { OpenUrl } from "../../api/open";
import { button, card, h2 } from "../../components/ui";
import { PrivacyPolicy } from "./PrivacyPolicy";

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

  async function toggle(setting: "active_ping" | "usage_stats") {
    if (!status || saving) return;
    const current = generation.current;
    setSaving(true);
    setError("");
    try {
      // What the daemon says now: an opt-out it keeps can leave the ping off whatever was asked.
      const saved = await client.activePing().update(setting === "active_ping"
        ? { active_ping: !status.enabled }
        : { usage_stats: !status.usage_stats });
      if (generation.current === current) setStatus(saved);
    } catch {
      if (generation.current === current) setError("Couldn’t save privacy settings.");
    } finally {
      if (generation.current === current) setSaving(false);
    }
  }

  return (
    <section id="privacy" aria-labelledby="privacy-title" className="flex flex-col gap-s1">
      <h2 id="privacy-title" className={h2}>Privacy</h2>
      {status && (
        <div className={`${card} flex flex-col gap-s1 px-s2 py-s2`}>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Active-install count</div>
              <p className="text-sm text-ink-3" id="active-ping-description">Shares a random install ID and basic app, system and sign-in details once a day, plus one-time steps such as your first session.</p>
              {status.environment_opt_out && (
                <p className="text-sm text-ink-3" data-state="environment-opt-out">Turned off by DO_NOT_TRACK, BRINDLE_NO_ACTIVE_PING or air-gap mode. Remove the setting before turning the count back on.</p>
              )}
            </div>
            <button type="button" role="switch" aria-label="Active-install count" aria-describedby="active-ping-description"
              aria-checked={status.enabled} disabled={saving} className={button} onClick={() => void toggle("active_ping")}>
              {status.enabled ? "On" : "Off"}
            </button>
          </div>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Share usage counts</div>
              <p className="text-sm text-ink-3" id="usage-counts-description">Shares daily counts of sessions started, workers started, reviews run, branches merged, plans proposed and milestone checks run.</p>
            </div>
            <button type="button" role="switch" aria-label="Share usage counts" aria-describedby="usage-counts-description"
              aria-checked={status.enabled && status.usage_stats === true} disabled={saving || !status.enabled} className={button} onClick={() => void toggle("usage_stats")}>
              {status.enabled && status.usage_stats ? "On" : "Off"}
            </button>
          </div>
        </div>
      )}
      {!status && !error && <p className="text-sm text-ink-3">Loading…</p>}
      {error && <p role="alert" className="text-sm text-sap">{error}</p>}
      <PrivacyPolicy key={policyOpenRequest ?? "default"} initiallyOpen={policyOpenRequest !== undefined} openUrl={openUrl} />
    </section>
  );
}
