/* Why a session isn't going anywhere: no subscription can take it, so the
   engine has nothing to offer and sends no Inbox item, only the
   `provider_switch.waiting` event (store.quotaWaits). The wording is the
   Inbox preview's (design/agents/agents-page-review.html): waiting once out of
   quota, and a warning while a forecast only says it will run out. A notice
   leaves at its reset, once the session has an offer or notice of its own, or,
   for a wait, once it works again. */

import { useEffect, useState } from "react";
import { PROVIDER_SWITCH_KINDS } from "../../components/ProviderSwitch/ProviderSwitch";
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
    const current = found && (wait.forecast || found.status !== "processing") && !offered && wait.reset > now;
    return current && (session === null || session === root) ? [{ root, name: found.name || found.goal || root, ...wait }] : [];
  });
  const next = Math.min(...shown.map((w) => w.reset));
  useEffect(() => {
    if (!Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setPassed((n) => n + 1), Math.max(0, next * 1000 - Date.now()));
    return () => window.clearTimeout(timer);
  }, [next]);

  return shown.map((w) => (
    <aside key={w.root} className="max-w-[920px] rounded-md bg-sap-soft px-s2 py-s1 text-sm" aria-label={w.forecast ? `${w.name} may run out of quota` : `${w.name} is waiting for quota`} data-testid="quota-wait" data-session={w.root} data-state={w.forecast ? "active" : "waiting"}>
      <span className="font-medium">{w.name}</span>: {w.forecast
        ? "At this pace the subscription will run out before reset. No eligible alternative is available yet."
        : `No eligible subscription has quota available. Waiting for a reset or another connection. Resets ${new Date(w.reset * 1000).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}.`}
    </aside>
  ));
}
