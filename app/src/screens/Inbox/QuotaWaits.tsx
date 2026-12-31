/* Why a session isn't going anywhere: no subscription can take it, so the
   engine has nothing to offer and sends no Inbox item. It says so on the
   session itself (`quota_wait`) until that changes. The wording is the Inbox
   preview's (design/agents/agents-page-review.html). A notice also leaves at
   its reset (0: not known), once the session has an offer or notice of its
   own, or while it works. */

import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { useEffect, useState } from "react";
import { PROVIDER_SWITCH_KINDS } from "../../components/ProviderSwitch/ProviderSwitch";
import { notice } from "../../components/ui";
import { useSessions } from "../../store/sessions";
import { useAppState } from "../../store/useStore";

export function QuotaWaits({ session, sessionName }: { session: string | null; sessionName(root: string): string | null }) {
  useTimeFormat();
  const inbox = useAppState((s) => s.inbox);
  const { sessions } = useSessions();
  const [, setPassed] = useState(0);
  const now = Date.now() / 1000;
  const shown = Object.values(sessions).flat().flatMap((found) => {
    const wait = found.quota_wait;
    if (!wait || found.status === "processing" || (session !== null && session !== found.id)) return [];
    const offered = inbox.some((i) => PROVIDER_SWITCH_KINDS.includes(i.kind) && i.root_id === found.id);
    const current = !offered && (wait.reset === 0 || wait.reset > now);
    return current ? [{ root: found.id, name: sessionName(found.id) ?? "Session", ...wait }] : [];
  });
  const next = Math.min(...shown.filter((w) => w.reset > 0).map((w) => w.reset));
  useEffect(() => {
    if (!Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setPassed((n) => n + 1), Math.max(0, next * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [next]);

  return shown.map((w) => (
    <aside key={w.root} className={notice} aria-label={`${w.name} is waiting for quota`} data-testid="quota-wait" data-session={w.root} data-state="waiting">
      <span className="font-medium">{w.name}</span>: {w.stays ? "This session works on a request accepted in Team chat, so it stays on its provider and waits for the reset."
        : "No eligible subscription has quota available. Waiting for a reset or another connection."} {w.reset === 0 ? "The reset time isn't known."
        : `Resets ${formatTime(new Date(w.reset * 1000), { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}.`}
    </aside>
  ));
}
