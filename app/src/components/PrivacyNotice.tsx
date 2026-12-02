import { useEffect, useRef, useState } from "react";
import { recordActivePingNotice } from "../api/activePing";
import type { DaemonClient } from "../api/client";
import { quiet } from "./ui";

export function PrivacyNotice({ client, onOpenPolicy }: { client: DaemonClient; onOpenPolicy: () => void }) {
  const [notice, setNotice] = useState<{ client: DaemonClient } | null>(null);
  const displayed = useRef<typeof notice>(null);

  useEffect(() => {
    let live = true;
    setNotice(null);
    void client.activePing().read().then((status) => {
      if (live) setNotice(status.notice_seen ? null : { client });
    }, () => undefined);
    return () => { live = false; };
  }, [client]);

  useEffect(() => {
    if (!notice || notice.client !== client || displayed.current === notice) return;
    displayed.current = notice;
    void recordActivePingNotice(client).catch(() => undefined);
  }, [client, notice]);

  if (!notice || notice.client !== client) return null;
  const dismiss = () => setNotice(null);
  return (
    <p className="flex shrink-0 items-center justify-between gap-s2 border-b border-line px-s3 py-s1 text-xs text-ink-2" role="status">
      <span>
        We've updated our{" "}
        <a
          href="#privacy-policy"
          className="text-pass underline underline-offset-2"
          onClick={(event) => {
            event.preventDefault();
            dismiss();
            onOpenPolicy();
          }}
        >
          privacy policy
        </a>: brindle sends an anonymous daily install count. Turn it off in Settings › Privacy.
      </span>
      <button
        type="button"
        aria-label="Dismiss"
        className={`${quiet} inline-flex size-6 shrink-0 items-center justify-center p-0`}
        onClick={dismiss}
      >
        ×
      </button>
    </p>
  );
}
