import { useEffect, useRef, useState } from "react";
import type { ActivePingStatus } from "../../api/activePing";
import type { DaemonClient } from "../../api/client";
import { PrivacyPolicyLink } from "../../components/PrivacyPolicyLink";
import { button, card, h2 } from "../../components/ui";

export function Privacy({ client }: { client: DaemonClient }) {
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
      await client.activePing().update({ enabled });
      if (generation.current === current) setStatus({ ...status, enabled });
    } catch {
      if (generation.current === current) setError("Couldn’t save privacy settings.");
    } finally {
      if (generation.current === current) setSaving(false);
    }
  }

  return (
    <section aria-labelledby="privacy-title" className="flex flex-col gap-s1">
      <h2 id="privacy-title" className={h2}>Privacy</h2>
      {status && (
        <div className={`${card} flex flex-col gap-s1 px-s2 py-s2`}>
          <div className="flex items-center justify-between gap-s3">
            <div>
              <div className="text-sm font-medium">Anonymous usage ping</div>
              <p className="text-sm text-ink-3" id="active-ping-description">Sends an anonymous random install id, once a day.</p>
            </div>
            <button type="button" role="switch" aria-label="Anonymous usage ping" aria-describedby="active-ping-description"
              aria-checked={status.enabled} disabled={saving} className={button} onClick={() => void toggle()}>
              {status.enabled ? "On" : "Off"}
            </button>
          </div>
          <p className="text-sm"><PrivacyPolicyLink url={status.policy_url}>Privacy policy</PrivacyPolicyLink></p>
        </div>
      )}
      {!status && !error && <p className="text-sm text-ink-3">Loading…</p>}
      {error && <p role="alert" className="text-sm text-sap">{error}</p>}
    </section>
  );
}
