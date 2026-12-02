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

  async function toggle() {
    if (!status || saving) return;
    const current = generation.current;
    const enabled = !status.enabled;
    setSaving(true);
    setError("");
    try {
      // What the daemon says now: an opt-out it keeps can leave the ping off whatever was asked.
      const saved = await client.activePing().update({ enabled });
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
              <div className="text-sm font-medium">Anonymous usage ping</div>
              <p className="text-sm text-ink-3" id="active-ping-description">Sends an anonymous random install id, once a day. An install signed in to a brindle staff account also sends that it is staff.</p>
              {status.environment_opt_out && (
                <p className="text-sm text-ink-3" data-state="environment-opt-out">Turned off by DO_NOT_TRACK, BRINDLE_NO_ACTIVE_PING or air-gap mode. To turn it back on, run <code>brindle privacy on</code> in a terminal.</p>
              )}
            </div>
            <button type="button" role="switch" aria-label="Anonymous usage ping" aria-describedby="active-ping-description"
              aria-checked={status.enabled} disabled={saving || status.environment_opt_out === true} className={button} onClick={() => void toggle()}>
              {status.enabled ? "On" : "Off"}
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
