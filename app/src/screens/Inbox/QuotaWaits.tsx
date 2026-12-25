/* Why a session isn't going anywhere: no subscription can take it, so the
   engine has nothing to offer and sends no Inbox item, only the
   `provider_switch.waiting` event (store.quotaWaits). The wording is the
   Inbox preview's (design/agents/agents-page-review.html). A notice leaves at
   its reset, once the session has an offer or notice of its own, or once it
   works again. */

import { useEffect, useState } from "react";
import { PROVIDER_SWITCH_KINDS } from "../../components/ProviderSwitch/ProviderSwitch";
import { notice } from "../../components/ui";
import { useSessions } from "../../store/sessions";
import { useAppState } from "../../store/useStore";

export function QuotaWaits({ session }: { session: string | null }) {
  const waits = useAppState((s) => s.quotaWaits);
  const inbox = useAppState((s) => s.inbox);
  const { find } = useSessions();
  const [, setPassed] = useState(0);
  const now = Date.now() / 1000;
  const shown = Object.entries(waits).flatMap(([root, wait]) => {
    const found = find(root);
    const offered = inbox.some((i) => PROVIDER_SWITCH_KINDS.includes(i.kind) && i.root_id === root);
    const current = found && found.status !== "processing" && !offered && wait.reset > now;
    return current && (session === null || session === root) ? [{ root, name: found.name || found.goal || root, ...wait }] : [];
  });
  const next = Math.min(...shown.map((w) => w.reset));
  useEffect(() => {
    if (!Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setPassed((n) => n + 1), Math.max(0, next * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [next]);

  return shown.map((w) => (
    <aside key={w.root} className={`max-w-[920px] ${notice}`} aria-label={`${w.name} is waiting for quota`} data-testid="quota-wait" data-session={w.root} data-state="waiting">
      <span className="font-medium">{w.name}</span>: {w.stays ? "This session works on a request accepted in Team chat, so it stays on its provider and waits for the reset."
        : "No eligible subscription has quota available. Waiting for a reset or another connection."} Resets {new Date(w.reset * 1000).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}.
    </aside>
  ));
}
