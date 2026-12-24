/* The session header's token saving switch (design/agents/session-usage.html),
   beside Pause in the supervisor's view and its workers'. The engine keeps the
   choice for the whole session and says whether saving applies now, a plan
   being at its limit (`low`): without that there is no switch. Read on opening and again with
   each new usage reading, so it comes and goes as quota does. */

import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { SessionTokenSavingDTO } from "../../api/schema";
import { useUsage } from "../../store/usage";
import { button } from "../ui";

export function TokenSavingSwitch({ client, root, onChanged, onFailed }: {
  client: DaemonClient;
  /* The session's supervisor: its workers' views show and set the same choice. */
  root: string;
  onChanged(enabled: boolean): void;
  onFailed(error: unknown): void;
}) {
  const { usage } = useUsage();
  const [value, setValue] = useState<SessionTokenSavingDTO | null>(null);
  const [saving, setSaving] = useState(false);
  const reads = useRef(0);
  /* Bumped as a write starts and as it ends: a read that overlapped one is dropped. */
  const writes = useRef(0);
  const writing = useRef(false);

  useEffect(() => {
    const read = ++reads.current;
    const written = writes.current;
    client.sessionTokenSaving(root).then(
      (next) => { if (read === reads.current && written === writes.current && !writing.current) setValue(next); },
      // The last answer stands; with none yet, no switch.
      () => {},
    );
  }, [client, root, usage]);

  if (!value?.low) return null;
  const on = value.enabled;
  const toggle = async () => {
    if (writing.current) return;
    writing.current = true;
    writes.current++;
    setSaving(true);
    try {
      const next = await client.putSessionTokenSaving(root, !on);
      setValue(next);
      onChanged(next.enabled);
    } catch (e) {
      onFailed(e);
    } finally {
      writes.current++;
      writing.current = false;
      setSaving(false);
    }
  };
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label="Token saving for this session"
      title="Use token saving for new assignments in this session. Running workers keep their model."
      className={`${button} gap-[7px] font-medium ${on ? "border-transparent bg-sap-soft text-sap hover:border-current" : "bg-surface-2 text-ink-2"}`}
      data-testid="token-saving"
      data-state={on ? "on" : "off"}
      disabled={saving}
      onClick={() => void toggle()}
    >
      <span aria-hidden className="h-3.5 w-6 rounded-full bg-current p-0.5">
        <span className={`block size-2.5 rounded-full bg-canvas ${on ? "translate-x-2.5" : ""}`} />
      </span>
      {on ? "Token saving on" : "Token saving off"}
    </button>
  );
}
