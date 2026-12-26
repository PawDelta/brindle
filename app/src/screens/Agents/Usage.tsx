/* What the Brindle plan and the provider subscriptions mean for new tasks:
   the model learning banner and the Token use card. */

import type { Forecast, RoutingPlanDTO, WindowForecast } from "../../api/schema";
import { StateMark } from "../../components/StateMark";
import { card, h2 } from "../../components/ui";
import { productName } from "./agents";
import { Mark } from "./Mark";
import { External, link } from "./shared";

const PRICING = "https://getbrindle.io/pricing/";

export function PlanBanner({ status }: { status: RoutingPlanDTO }) {
  const on = status.learning_entitled;
  const plan = status.plan.charAt(0).toUpperCase() + status.plan.slice(1);
  return (
    <section className={`${card} flex gap-s1 py-s1 text-sm`} aria-label="Model learning" data-testid="plan" data-state={on ? "on" : "off"}>
      <span className={`mt-1.5 size-2 shrink-0 rounded-full ${on ? "bg-pass" : "bg-ink-3"}`} aria-hidden />
      <div>
        <b className="font-semibold">Model learning</b> · {on ? `Included with ${plan}` : "Available on all paid plans"}
        <div>{on ? "Brindle model learning is selecting the best model for each of your tasks." : "Save tokens on everyday tasks and keep your best models available for the hard stuff."}</div>
        {!on && (
          <div className="text-xs text-ink-2">
            Free uses Brindle’s built-in rankings.{" "}
            <External href={PRICING} className={link}>
              Upgrade to Pro to start saving $ on your tokens
            </External>
          </div>
        )}
      </div>
    </section>
  );
}

const duration = (seconds: number): string => {
  const hours = Math.max(0, Math.round(seconds / 3600));
  return hours < 48 ? `${hours} hours` : `${Math.round(hours / 24)} days`;
};

interface Account {
  forecast: Forecast;
  /* The window the forecast is judged on. */
  window: WindowForecast | undefined;
  name: string;
  /* Its subscription can't run any model here, so routing leaves it out. */
  excluded: boolean;
}

/* `warn`: the account runs short and saving is on for it. A shortfall short of that says nothing. */
function accountNote({ forecast, window, excluded }: Account, warn: boolean, now: number): string {
  if (excluded) return "outside routing";
  const resets = window?.resets_at ? `resets in about ${duration(window.resets_at - now)}` : "";
  const state =
    forecast.state === "limited"
      ? "limit reached"
      : forecast.state === "shortfall"
        ? !warn
          ? ""
          : window?.exhausts_at
            ? `may run out in about ${duration(window.exhausts_at - now)}`
            : "may run out before it resets"
        : forecast.state === "on_track"
          ? "on track"
          : "not enough history to forecast yet";
  return [state, resets].filter(Boolean).join(" · ");
}

export function TokenUse({ forecast, excluded, saving }: {
  forecast: Forecast[];
  /* The providers routing leaves out. */
  excluded: Set<string>;
  /* The providers token saving moves new work off now, as the daemon gates it. */
  saving: Set<string>;
}) {
  const now = Date.now() / 1000;
  const accounts: Account[] = forecast.map((f) => ({
    forecast: f,
    window: f.windows.find((w) => w.scope === f.governing_window) ?? f.windows[0],
    name: [productName(f.provider), f.model].filter(Boolean).join(" · "),
    excluded: excluded.has(f.provider),
  }));
  const routed = accounts.filter((a) => !a.excluded);
  const open = routed.filter((a) => a.forecast.state !== "limited");
  const left = (a: Account) => a.window?.remaining_per_day ?? 0;
  const short = (a: Account) => a.forecast.state === "shortfall" && saving.has(a.forecast.provider);
  const low = routed.filter(short).sort((a, b) => left(b) - left(a));
  return (
    <section className={`${card} py-3.5`} aria-labelledby="tokens-title" data-testid="tokens">
      <div className="flex flex-wrap items-baseline justify-between gap-x-s2">
        <h2 id="tokens-title" className={h2}>
          Token use
        </h2>
        <span className="text-xs text-ink-3">Saving affects new automatic assignments only.</span>
      </div>
      <ul className="flex flex-col gap-1.5 py-s1">
        {accounts.map((a, i) => {
          const used = a.window?.used ?? null;
          const pace = a.window?.projected_percent;
          const limited = a.forecast.state === "limited";
          const out = short(a) || limited;
          const note = accountNote(a, short(a), now);
          return (
            <li key={`${a.name}:${i}`} className="grid grid-cols-[10rem_minmax(4rem,1fr)_minmax(0,1.4fr)] items-center gap-s2 text-sm max-sm:grid-cols-1" data-provider={a.forecast.provider} data-state={a.excluded ? "excluded" : a.forecast.state} data-warning={out && !a.excluded} data-resets={a.window?.resets_at ?? ""}>
              <span className="flex items-center gap-1.5">
                <Mark provider={a.forecast.provider} />
                {a.name}
                {a.excluded && " · excluded"}
              </span>
              <span className="relative h-1.5 rounded-full bg-surface-2" aria-hidden>
                <i className={`absolute inset-y-0 left-0 rounded-full ${limited ? "bg-fail" : out ? "bg-ink" : "bg-ink-3"}`} style={{ width: `${Math.min(used ?? 0, 100)}%` }} />
                {pace != null && <em className={`absolute -top-0.5 h-2.5 w-0.5 ${limited ? "bg-fail" : out ? "bg-ink" : "bg-ink-2"}`} style={{ left: `${Math.min(pace, 100)}%` }} title="At this pace by the reset" />}
              </span>
              <span className={`text-xs ${limited ? "text-fail" : out ? "font-semibold text-ink" : "text-ink-3"}`}>
                {[used != null && `${Math.round(used)}% used`, note].filter(Boolean).join(" · ")}
              </span>
            </li>
          );
        })}
      </ul>
      {open.length > 0 && (
        <details className="text-xs text-ink-3">
          <summary className="cursor-pointer">How the forecast works</summary>
          Brindle starts saving once a plan is nearly used up and, at your average pace so far, you’d use more than 100% before reset.
          {open.map(
            (a, i) =>
              a.window?.projected_percent != null && (
                <div key={`${a.name}:${i}`}>
                  {a.name} · {Math.round(a.window.projected_percent)}% projected by reset
                  {a.window.remaining_per_day != null && ` · ${a.window.remaining_per_day.toFixed(1)}% of the plan available per day`}
                </div>
              ),
          )}
        </details>
      )}
      {open.length === 0 ? (
        <p className="pt-s1 text-sm" data-testid="quota" data-state={routed.length > 0 ? "limited" : "none"}>
          {routed.length > 0 ? "Subscription limits reached. Brindle will use other eligible models or wait for a reset." : "No eligible subscription to forecast."}
        </p>
      ) : (
        low.length > 0 && (
          <div className="mt-s1 flex gap-s1 rounded-md bg-here-block px-s2 py-s1 text-sm" data-testid="quota" data-state="saving">
            <StateMark mark="waiting" className="mt-1.5" />
            <div>
              <b className="font-semibold">Saving {low.map((a) => a.name).join(" and ")} quota</b>
              <div className="text-xs text-ink-2">
                Brindle favors subscriptions on track, then lower-cost models.{" "}
                {low.length > 1 && `${low[0].name} has more quota left per day, so it comes first among plans running low. `}
                Pins and Always rules still apply. You can turn saving off in each session’s header.
              </div>
            </div>
          </div>
        )
      )}
    </section>
  );
}
