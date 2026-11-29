import { useEffect, useRef, useState } from "react";
import { sendActivePingOnOpen, type ActivePingStatus } from "../api/activePing";
import type { DaemonClient } from "../api/client";
import { PrivacyPolicyLink } from "./PrivacyPolicyLink";

export function PrivacyNotice({ client }: { client: DaemonClient }) {
  const [notice, setNotice] = useState<{ client: DaemonClient; status: ActivePingStatus } | null>(null);
  const displayed = useRef<typeof notice>(null);

  useEffect(() => {
    let live = true;
    setNotice(null);
    void client.activePing().read().then((status) => {
      if (live) setNotice(status.notice_seen ? null : { client, status });
    }, () => undefined);
    return () => { live = false; };
  }, [client]);

  useEffect(() => {
    if (!notice || notice.client !== client || displayed.current === notice) return;
    displayed.current = notice;
    // Let the daemon check the prior notice state for this launch's send.
    void sendActivePingOnOpen(client).then(() => client.activePing().update({ notice_seen: true })).catch(() => undefined);
  }, [client, notice]);

  if (!notice || notice.client !== client) return null;
  return (
    <p className="shrink-0 border-b border-line px-s3 py-s1 text-xs text-ink-2" role="status">
      We've updated our privacy policy. <PrivacyPolicyLink url={notice.status.policy_url}>Read it</PrivacyPolicyLink>
    </p>
  );
}
