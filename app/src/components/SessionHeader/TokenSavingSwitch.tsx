/* The usage menu's switches (SessionUsage). Save capacity spans sessions. Automatic saving is a session
   choice shared with its workers and only relevant when the daemon reports low quota. */

import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { SessionTokenSavingDTO } from "../../api/schema";
import { useUsage } from "../../store/usage";
export function TokenSavingSwitch({ client, root, onChanged, onFailed, onSaving }: {
  client: DaemonClient;
  /* The session's supervisor: its workers' views show and set the same choice. */
  root: string;
  onChanged(scope: "manual" | "session", enabled: boolean): void;
  onFailed(error: unknown): void;
  /* Whether Save capacity is on, for the meter's mark; false while unknown. */
  onSaving?(on: boolean): void;
}) {
  const { usage } = useUsage();
  const [value, setValue] = useState<SessionTokenSavingDTO | null>(null);
  const [saving, setSaving] = useState(false);
  const ids = useId();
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

  const manual = value?.manual === true;
  useEffect(() => { onSaving?.(manual); }, [manual, onSaving]);

  if (!value) return null;
  const toggle = async (scope: "manual" | "session") => {
    if (writing.current) return;
    writing.current = true;
    const write = ++revision.current;
    setSaving(true);
    try {
      const change = scope === "manual" ? { manual: !value.manual } : { enabled: !value.enabled };
      const next = await client.putSessionTokenSaving(root, change);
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
  const control = (scope: "manual" | "session", on: boolean, label: string, detail: string) => (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      aria-labelledby={`${ids}${scope}-label`}
      aria-describedby={`${ids}${scope}-detail`}
      className="flex w-full items-center gap-3 rounded-[10px] px-2.5 py-2 text-left outline-none hover:bg-surface-2 focus-visible:bg-surface-2 disabled:opacity-60"
      data-testid={scope === "manual" ? "save-claude" : "token-saving"}
      data-state={on ? "on" : "off"}
      disabled={saving}
      onClick={() => void toggle(scope)}
    >
      <span className="min-w-0 flex-1">
        <span id={`${ids}${scope}-label`} className="block text-[13px] font-medium leading-5 text-ink">{label}</span>
        <span id={`${ids}${scope}-detail`} className="block text-[12px] leading-[17px] text-ink-2">{detail}</span>
      </span>
      <span aria-hidden className={`h-[15px] w-[26px] flex-none rounded-full p-0.5 ${on ? "bg-pass" : "bg-line-strong"}`}>
        <span className={`block size-[11px] rounded-full bg-canvas transition-transform ${on ? "translate-x-[11px]" : ""}`} />
      </span>
    </button>
  );
  return (
    <>
      {typeof value.manual === "boolean" && control("manual", value.manual,
        "Save capacity",
        "New work in every session goes to other providers where it can. Running agents keep their model.")}
      {value.low && control("session", value.enabled,
        "Save when low",
        "This session saves automatically while quota runs low.")}
    </>
  );
}
