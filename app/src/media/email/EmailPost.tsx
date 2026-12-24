import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { EmailEditor } from "./EmailEditor";
import type { EmailDraft } from "./types";

/* An email opened from the Calendar: read from the engine, then in the same editor the morning review uses. */
export function EmailPost({ client, id, onClose, onChanged }: { client: DaemonClient; id: string; onClose(): void; onChanged?(): void }) {
  const [draft, setDraft] = useState<EmailDraft | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let current = true;
    setDraft(null);
    setFailed(false);
    client.mediaEmailDraft(id).then((d) => { if (current) setDraft(d); }, () => { if (current) setFailed(true); });
    return () => { current = false; };
  }, [client, id]);
  if (failed) return <p role="alert" className="p-s3">Couldn’t open this email.</p>;
  if (!draft) return <p role="status" className="p-s3">Loading…</p>;
  return (
    <EmailEditor
      client={client}
      draft={draft}
      backLabel="Calendar"
      onBack={onClose}
      onChanged={() => onChanged?.()}
      onDecided={(outcome) => { if (outcome === "skipped") onClose(); }}
    />
  );
}
