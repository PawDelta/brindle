import { useEffect, useRef, useState } from "react";
import { recordActivePingNotice } from "../api/activePing";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { quiet } from "./ui";

/* The one-line notice before the daily install count's first send, and again
   after each policy change. It shows only while the count is on. It counts as
   seen, and the send goes, only once it is actually in view: never while the
   first-run walkthrough or an overlay (`covered`) lies over it. */
export function PrivacyNotice({ client, onOpenPolicy, covered = false }: { client: DaemonClient; onOpenPolicy: () => void; covered?: boolean }) {
  // The policy version is the one this notice shows: it is what gets recorded as seen.
  const [notice, setNotice] = useState<{ client: DaemonClient; version: string } | null>(null);
  const displayed = useRef<typeof notice>(null);

  useEffect(() => {
    let live = true;
    setNotice(null);
    void client.activePing().read().then((status) => {
      if (live) setNotice(status.notice_seen || !status.enabled ? null : { client, version: status.policy_version });
    }, () => undefined);
    return () => { live = false; };
  }, [client]);

  useEffect(() => {
    if (!notice || covered || notice.client !== client || displayed.current === notice) return;
    displayed.current = notice;
    void recordActivePingNotice(client, notice.version).catch((e: unknown) => {
      // The engine's policy changed since this notice was read: show the newer one.
      if (!(e instanceof DaemonError && e.status === 409)) return;
      void client.activePing().read().then((status) => {
        setNotice((shown) => shown === notice && !status.notice_seen && status.enabled
          ? { client, version: status.policy_version } : shown);
      }, () => undefined);
    });
  }, [client, notice, covered]);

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
        </a>: brindle sends a daily install count. Turn it off in Settings › Privacy.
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
