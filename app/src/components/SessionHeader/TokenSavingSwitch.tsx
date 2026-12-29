/* Manual Claude saving spans sessions. Automatic saving is a session choice
   shared with its workers and only relevant when the daemon reports low quota. */

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { DaemonClient, SessionTokenSaving } from "../../api/client";
import { useUsage } from "../../store/usage";
import { button } from "../ui";

export function TokenSavingSwitch({ client, root, onChanged, onFailed }: {
  client: DaemonClient;
  /* The session's supervisor: its workers' views show and set the same choice. */
  root: string;
  onChanged(scope: "manual" | "session", enabled: boolean): void;
  onFailed(error: unknown): void;
}) {
  const { usage } = useUsage();
  const [value, setValue] = useState<SessionTokenSaving | null>(null);
  const [saving, setSaving] = useState(false);
  const revision = useRef(0);
  const writing = useRef(false);

  useLayoutEffect(() => {
    setValue(null);
    setSaving(false);
    writing.current = false;
    return () => { revision.current++; };
  }, [client, root]);

  useEffect(() => {
    if (writing.current) return;
    const read = ++revision.current;
    client.sessionTokenSaving(root).then(
      (next) => { if (read === revision.current) setValue(next); },
      // The last answer stands; with none yet, no switch.
      () => {},
    );
  }, [client, root, usage]);

  if (!value) return null;
  const toggle = async (scope: "manual" | "session") => {
    if (writing.current) return;
    writing.current = true;
    const write = ++revision.current;
    setSaving(true);
    try {
      const next = scope === "manual"
        ? await client.putSessionTokenSaving(root, true, !value.manual)
        : await client.putSessionTokenSaving(root, !value.enabled);
      if (write !== revision.current) return;
      setValue(next);
      onChanged(scope, scope === "manual" ? !!next.manual : next.enabled);
    } catch (e) {
      if (write === revision.current) onFailed(e);
    } finally {
      if (write === revision.current) {
        writing.current = false;
        setSaving(false);
      }
    }
  };
  const control = (scope: "manual" | "session", on: boolean, label: string, title: string) => (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-label={scope === "manual" ? "Save Claude for all sessions" : "Token saving for this session"}
      title={title}
      className={`${button} gap-[7px] font-medium ${on ? "border-line-strong bg-here text-ink" : "bg-surface-2 text-ink-2"}`}
      data-testid={scope === "manual" ? "save-claude" : "token-saving"}
      data-state={on ? "on" : "off"}
      disabled={saving}
      onClick={() => void toggle(scope)}
    >
      <span aria-hidden className="h-3.5 w-6 rounded-full bg-current p-0.5">
        <span className={`block size-2.5 rounded-full bg-canvas ${on ? "translate-x-2.5" : ""}`} />
      </span>
      {label}
    </button>
  );
  return (
    <>
      {typeof value.manual === "boolean" && control("manual", value.manual,
        "Save Claude · all sessions",
        "Save Claude quota for new assignments across all sessions. Turn off to return to automatic saving when quota runs low.")}
      {value.low && control("session", value.enabled,
        "Auto saving · this session",
        "Allow automatic token saving for new assignments in this session when quota runs low. Running workers keep their model.")}
    </>
  );
}
