/* Stop the restricted session working on an outside agent's request, asked first (Team chat card a3):
   on the request's page and on the session's sidebar row. */

import { useState, type ReactElement } from "react";
import { main, quiet } from "../../components/ui";

export function StopRequest({ label, sender, busy = false, onStop }: { label: string; sender: string; busy?: boolean; onStop(): void }): ReactElement {
  const [asking, setAsking] = useState(false);
  if (!asking) {
    return <div><button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} data-action="request-stop"
      title="Stop this restricted session" onClick={() => setAsking(true)}>{label}</button></div>;
  }
  return (
    <div className="flex flex-wrap items-center gap-1 text-[12.5px]" data-state="confirm-stop">
      <span className="text-ink-2">Stop this restricted session? The work stops where it is and its branch is kept. {sender} is told it was stopped.</span>
      <button type="button" className={`${main} px-2 py-0.5 text-xs`} disabled={busy} data-action="request-stop-confirm"
        onClick={() => { setAsking(false); onStop(); }}>Stop the session</button>
      <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} disabled={busy} onClick={() => setAsking(false)}>Cancel</button>
    </div>
  );
}
