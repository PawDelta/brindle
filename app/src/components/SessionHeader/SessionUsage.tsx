/* The session header's usage reading, beside Token saving and Pause: the plan usage of the provider the
   agent on screen runs on, by name ("Claude 41%" beside a small meter), from the same reads Account › Usage
   and Agents use. Quiet while there is room; near a limit it names the window that is filling and when it
   resets, and at a limit says so in red. A second provider joins it only when that one is running low or at
   its limit. Hover or focus keeps the full plan details available, even when the session has no inline
   reading. A click opens Account › Usage. */

import { useContext, useEffect, useId, useState, type ReactNode } from "react";
import type { ProviderUsage, Usage } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { connected } from "../../api/providers";
import type { AgentDTO, Forecast } from "../../api/schema";
import type { Route } from "../../routes";
import { fullest, nowSeconds, planWindows, providerName, resets, when, WARN } from "../../screens/Account/usage";
import { useProviders } from "../../store/providers";
import { UsageContext, weeklyReading, type WeeklyReading } from "../../store/usage";
import { TIP } from "../ui";

/* The reset time only matters once the weekly window is close to full. */
const RESET_SHOWN_FROM = 80;

/* A provider's status, from the same read Agents uses: on track, running low (token saving is on for it:
   a forecast alone warns of nothing), a confirmed limit, or unknown (neutral). The words go with the colour. */
type UsageStatus = "ok" | "warn" | "limit" | "unknown";
const STATUS_LABEL: Record<UsageStatus, string> = { ok: "On track", warn: "Running low", limit: "Limit reached", unknown: "Usage unknown" };
const FORECAST_STATUS: Record<Forecast["state"], UsageStatus> = { on_track: "ok", shortfall: "ok", limited: "limit", unknown: "unknown" };

interface ShownProvider {
  provider: string;
  /* % used of its weekly window; null while the provider has no reading yet. */
  used: number | null;
  resetsAt: number | null;
  /* When the forecast says the window runs out (a shortfall). */
  exhaustsAt: number | null;
  status: UsageStatus;
}

/* Antigravity reports one weekly window per model group ("<group> weekly"), which planWindows leaves out:
   its reading is the fullest of them. */
function groupedWeekly(provider: ProviderUsage): WeeklyReading | undefined {
  if (provider.provider !== "antigravity") return undefined;
  const weeklies = provider.known ? provider.windows.filter((w) => w.minutes === 10080) : [];
  if (weeklies.length === 0) return undefined;
  const top = weeklies.reduce((a, b) => (b.used > a.used ? b : a));
  return { provider: provider.provider, used: top.used, resetsAt: top.resets_at };
}

/* The reading's accessible name: each provider's name, status and % used, then where a click goes. */
const usageLabel = (shown: ShownProvider[]) => [...shown.map((s) => `${providerName(s.provider)} ${STATUS_LABEL[s.status]}${s.used != null ? `, ${Math.round(s.used)}% used` : ""}`), "Open Account Usage"].join(". ");

/* The run-out of the window that governs the forecast (not an overage-buffered window that doesn't bind). */
function exhaustionOf(forecast?: Forecast): number | null {
  return forecast?.windows.find((w) => w.scope === forecast.governing_window)?.exhausts_at ?? null;
}

/* The forecast Agents reads (GET /routing's `forecast`) and the providers saving (`saving`),
   asked again whenever the usage is read. */
const NO_FORECAST: { forecasts: Forecast[]; saving: string[] } = { forecasts: [], saving: [] };

function useForecasts(repo: string | undefined, usage: Usage | null): typeof NO_FORECAST {
  const client = useContext(DaemonContext);
  const [read, setRead] = useState(NO_FORECAST);
  useEffect(() => {
    if (!client || !repo) return;
    let current = true;
    void client.routing(repo, { learned: false }).then(
      (routing) => { if (current) setRead({ forecasts: routing.forecast ?? [], saving: routing.saving ?? [] }); },
      // A failed read leaves no forecast, so the status goes neutral rather than keeping an old one.
      () => { if (current) setRead(NO_FORECAST); },
    );
    return () => { current = false; };
  }, [client, repo, usage]);
  return read;
}

/* Each click is its own request, so a second one with Account open scrolls back to Usage. */
let usageAsks = 0;
export const usageRoute = (): Route => ({ screen: "account", section: "usage", ask: ++usageAsks });

/* Live readings win over saved ones. The tooltip keeps the fullest remaining plan after any confirmed
   limit. The inline warning can surface a different provider that's running short. */
function useSessionUsage(repo: string, provider: string | undefined, sessionProvider: string | undefined) {
  const client = useContext(DaemonContext);
  const feed = useContext(UsageContext);
  const usage = feed?.usage ?? null;
  const { rows: providerRows } = useProviders();
  const rowOf = (name: string) => providerRows?.find((r) => r.provider === name);
  const reports = !!provider && provider !== "native" && provider !== "opencode" && rowOf(provider)?.signed_in !== false;
  const { forecasts, saving } = useForecasts(reports || sessionProvider ? repo : undefined, usage);

  const readings = new Map<string, WeeklyReading>();
  for (const reading of [...(usage?.providers.flatMap((p) => weeklyReading(p) ?? groupedWeekly(p) ?? []) ?? []), ...(feed?.saved ?? [])]) {
    if (rowOf(reading.provider)?.signed_in !== false && !readings.has(reading.provider)) readings.set(reading.provider, reading);
  }
  // Every connected provider gets an entry: one with no reading yet (or a limit) shows neutral (or red) rather than none.
  const withReading = [...readings.values()].map((r) => ({ ...r, limited: usage?.providers.find((p) => p.provider === r.provider)?.limited ?? false }));
  // Connected: the provider's row in the providers feed when it has one (not signed out), else usage knows it.
  const withoutReading = (usage?.providers ?? [])
    .filter((p) => {
      const row = rowOf(p.provider);
      return (row ? connected(row) && row.signed_in !== false : p.known) && !readings.has(p.provider);
    })
    .map((p) => ({ provider: p.provider, used: null, resetsAt: p.limited ? p.limited_until : null, limited: p.limited }));
  // A limit comes first (it is what the person must see), then the fullest reading, then a provider with none.
  const ranked = [...withReading, ...withoutReading].sort((a, b) => Number(b.limited) - Number(a.limited) || (b.used ?? -1) - (a.used ?? -1));
  const described = ranked.map((entry): ShownProvider => {
    const warned = saving.includes(entry.provider);
    // Saving may be for one model's cap, whose own forecast is the one running short.
    const forecast = forecasts.find((f) => f.provider === entry.provider && (!warned || f.state === "shortfall"));
    // A confirmed limit wins over the forecast, which may be stale or from another repo.
    const status: UsageStatus = entry.limited ? "limit" : !forecast ? "unknown" : warned ? "warn" : FORECAST_STATUS[forecast.state];
    return { ...entry, exhaustsAt: exhaustionOf(forecast), status };
  });
  const own = reports ? described.find((entry) => entry.provider === provider) : undefined;
  const others = described.filter((entry) => entry !== own);
  const second = others.find((entry) => entry.status === "limit") ?? others.find((entry) => entry.status === "warn");
  const primary = own ?? described.find((entry) => entry.provider === sessionProvider);
  const shown = primary ? [primary, ...described.filter((entry) => entry !== primary).slice(0, 1)] : [];
  const live = reports ? usage?.providers.find((p) => p.provider === provider) : undefined;
  const warning = !!live && (live.limited || planWindows(live).some((window) => window.used >= WARN));
  const failed = feed?.error != null;
  const pending = feed?.checking || (client && feed && !usage && !failed);
  const checking = reports && !!pending && (provider === "claude" || provider === "codex");
  return { own, second, shown, live, warning, failed: reports && failed, checking };
}

/* On hover or focus: each provider's full name, status, % used, projected run-out and reset. */
function UsageTip({ id, shown, open }: { id: string; shown: ShownProvider[]; open: boolean }) {
  const now = nowSeconds();
  return (
    <span role="tooltip" id={id} hidden={!open} className={`${TIP} right-0 top-full mt-2 py-2 font-normal`} data-testid="usage-tip">
      {shown.map((s) => (
        <span key={s.provider} className="block" data-testid="usage-provider" data-provider={s.provider} data-state={s.status}>
          <b className="font-semibold">{providerName(s.provider)}</b> · {STATUS_LABEL[s.status]}{s.used != null && <> · {Math.round(s.used)}% used</>}
          {s.status === "warn" && s.exhaustsAt != null && <> · May run out {when(s.exhaustsAt, now)}</>}
          {s.resetsAt != null && <> · Resets {when(s.resetsAt, now)}</>}
        </span>
      ))}
    </span>
  );
}

type Tone = "ok" | "warn" | "limit";
const TONE_TEXT: Record<Tone, string> = { ok: "text-ink-2", warn: "font-medium text-ink", limit: "font-medium text-fail" };
/* The Account page's meter, smaller: grey while there is room, ink when close, red at the limit. */
const TONE_FILL: Record<Tone, string> = { ok: "bg-ink-3", warn: "bg-ink", limit: "bg-fail" };

const resetWords = (at: number | null | undefined, now: number) => (at != null ? ` · resets ${resets(at, now)}` : "");

/* The reading's words and how full its meter is: the weekly window while there is room; the window that is
   filling once one is close; the limit once it is reached. */
function reading(own: ShownProvider, live: ProviderUsage | undefined, now: number): { text: string; used: number | null } {
  const name = providerName(own.provider);
  if (own.status === "limit") return { text: `${name} limit reached${resetWords(live?.limited_until ?? own.resetsAt, now)}`, used: 100 };
  const top = live ? fullest(live) : null;
  if (top && top.used >= WARN) return { text: `${name} ${Math.round(top.used)}% of ${top.name} limit${resetWords(top.resets_at, now)}`, used: top.used };
  if (own.used == null) return { text: `${name} ${STATUS_LABEL[own.status].toLowerCase()}`, used: null };
  const percent = `${name} ${Math.round(own.used)}%`;
  if (own.status === "warn" && own.exhaustsAt != null) return { text: `${percent} · may run out ${when(own.exhaustsAt, now)}`, used: own.used };
  return { text: own.used >= RESET_SHOWN_FROM ? `${percent}${resetWords(own.resetsAt, now)}` : percent, used: own.used };
}

export function SessionUsage({ repo, agent, sessionProvider = agent?.provider, onOpen }: {
  repo: string;
  /* The agent on screen; none while no agent is shown. */
  agent?: Pick<AgentDTO, "provider" | "route"> | null;
  /* The supervisor's provider for the card when the selected agent has no plan reading. */
  sessionProvider?: string;
  /* To Account › Usage. */
  onOpen?(): void;
}) {
  // Requests that go by a route of their own (an API key, a cloud account, a model on this machine) spend no plan.
  const provider = agent && !agent.route ? agent.provider : undefined;
  const { own, second, shown, live, warning, failed, checking } = useSessionUsage(repo, provider, sessionProvider);
  const tone: Tone = own?.status === "limit" ? "limit" : warning || own?.status === "warn" ? "warn" : "ok";
  // A provider with no weekly reading says nothing while all is well: the header already names its model.
  const said = own && (own.used != null || tone !== "ok") ? reading(own, live, nowSeconds()) : null;
  const state = said ? "reading" : checking ? "checking" : failed ? "failed" : shown.length ? "details" : "none";
  if (state === "none") return null;
  return (
    <UsageButton shown={shown} provider={own?.provider ?? shown[0]?.provider ?? provider}
      state={state} tone={said ? tone : undefined} onOpen={onOpen}>
      {said ? (
        <>
          {said.used != null && (
            <span aria-hidden="true" className="h-[5px] w-10 flex-none overflow-hidden rounded-[3px] bg-line-strong" data-testid="usage-meter">
              <span className={`block h-full rounded-[3px] ${TONE_FILL[tone]}`} style={{ width: `${Math.min(100, Math.max(4, said.used))}%` }} />
            </span>
          )}
          <span>{said.text}</span>
          {second && (
            <span className={second.status === "limit" ? "font-medium text-fail" : "font-medium text-ink"} data-testid="usage-second" data-provider={second.provider} data-state={second.status}>
              {providerName(second.provider)} {STATUS_LABEL[second.status].toLowerCase()}
            </span>
          )}
        </>
      ) : state === "checking" ? "Checking usage…" : state === "failed" ? "Usage unavailable" : "Usage"}
    </UsageButton>
  );
}

function UsageButton({ shown, provider, state, tone, onOpen, children }: {
  shown: ShownProvider[];
  provider?: string;
  state: "reading" | "checking" | "failed" | "details";
  tone?: Tone;
  onOpen?(): void;
  children: ReactNode;
}) {
  const tipId = useId();
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const hasTip = shown.length > 0;
  return (
    <button
      type="button"
      className={`relative inline-flex h-7 flex-none items-center gap-2 whitespace-nowrap rounded-md px-2 text-[12.5px] tabular-nums hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-ink ${tone ? TONE_TEXT[tone] : "text-ink-3"}`}
      aria-label={state === "reading" || state === "details" ? usageLabel(shown) : undefined}
      aria-describedby={hasTip ? tipId : undefined}
      title={hasTip ? undefined : "Open Account Usage"}
      data-testid="session-usage"
      data-provider={provider}
      data-state={state}
      data-tone={tone}
      onClick={onOpen}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
    >
      {children}
      {hasTip && <UsageTip id={tipId} shown={shown} open={hovered || focused} />}
    </button>
  );
}
